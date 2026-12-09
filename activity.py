#!/usr/bin/env python3
"""Private structured stream capture and dependency-free activity digests.

Providers keep their existing clean stdout contract. AGENT_ACTIVITY_FILE opts into
an append-only, redacted sidecar; callers without that variable are unaffected.
"""
import argparse
from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

TAIL_BYTES = 65536
TOKEN = re.compile(r"(?<![\w])(?:[A-Za-z0-9_+/=-]{32,})(?![\w])")
AUTH = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+|basic\s+)?[^\s,;\"}]+")
SECRET = re.compile(r"(?i)([\"']?(?:api[_-]?key|access[_-]?token|password|secret|token)[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'}]+")
SECRET_KEYS = re.compile(r"(?i)^(?:authorization|api[_-]?key|access[_-]?token|password|secret|token)$")
_DIFF_HUNK_MARKER = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


PATH_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _path_like(candidate):
    """A long run of path segments (`Git/runs/hotd-webgl-20261118/fork-export`) is not a credential.

    The opaque-token pattern accepts '/', so every forward-slash path over 32 characters used to be
    masked (`$w='D:[REDACTED]'` in peek/status), hiding exactly what an orchestrator reads.
    Base64/JWT-like secrets carry '+'/'=' or long unbroken segments; paths split into short readable ones.
    """
    if "/" not in candidate or "+" in candidate or "=" in candidate:
        return False
    parts = [part for part in candidate.split("/") if part]
    return len(parts) >= 2 and all(PATH_SEGMENT.match(part) for part in parts)


def redact(text, *, preserve_diff_markers=False):
    """Mask headers, named credentials, and long opaque credential-like strings."""
    value = str(text)
    preserve_markers = preserve_diff_markers and _DIFF_HUNK_MARKER.search(value)

    def mask_span(source, start, end):
        if not preserve_markers:
            return "[REDACTED]"

        def mask_line(part):
            offset = start + part.start()
            marker = source[offset] if (source[offset] in "+-" and
                                        (not offset or source[offset - 1] == "\n")) else ""
            return marker + "[REDACTED]"

        # A credential matcher may span lines or consume a leading +/- as part of the secret.
        return re.sub(r"[^\r\n]+", mask_line, source[start:end])

    def mask_named(match):
        return match.group(1) + mask_span(match.string, match.end(1), match.end())

    def mask_opaque(match):
        token = match.group(0)
        if _path_like(token):
            return token
        # WHY: a standalone 40-char hex string is a git object id (commit ids pasted into
        # journals and handoffs); 64-char hex stays masked because 256-bit keys look the same.
        # Named secrets (token=/api_key=...) are masked above regardless.
        if len(token) == 40 and all(c in "0123456789abcdefABCDEF" for c in token):
            return token
        return mask_span(match.string, match.start(), match.end())

    value = AUTH.sub(mask_named, value)
    value = SECRET.sub(mask_named, value)
    return TOKEN.sub(mask_opaque, value)


SHELL_WRAPPER = re.compile(
    r'^\s*"?(?:[A-Za-z]:)?[^"\s]*?(?:powershell|pwsh|cmd|bash|sh|zsh)(?:\.exe)?"?'
    r'(?:\s+-(?:NoProfile|NoLogo|NonInteractive|ExecutionPolicy\s+\S+|lc?))*'
    r'\s+(?:-Command|-c|/c|/C|-lc)\s+(?P<inner>.+)$', re.S)


def inner_command(command):
    """Strip the shell launcher codex/opencode wrap around every command.

    Codex on Windows reports `"C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command
    '...'`, so every LAST ACTIVITY cell showed the same launcher path and none of the command.
    """
    if not isinstance(command, str):
        return command
    match = SHELL_WRAPPER.match(command)
    if not match:
        return command
    inner = match.group("inner").strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in "'\"":
        inner = inner[1:-1]
    return inner


def safe_event(value):
    if isinstance(value, dict):
        result = {}
        thinking = value.get("type") in ("reasoning", "thinking", "thinking_delta", "reasoning_delta")
        for key, item in value.items():
            if SECRET_KEYS.match(key):
                result[key] = "[REDACTED]"
            elif thinking and key in ("text", "thinking", "delta", "summary", "content"):
                result[key] = "thinking"
            else:
                result[key] = safe_event(item)
        return result
    if isinstance(value, list):
        return [safe_event(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def native_path(value):
    # Native Windows Python receives environment values without Git Bash argv conversion.
    if os.name == "nt" and re.match(r"^/[a-zA-Z]/", value):
        return value[1].upper() + ":" + value[2:]
    return value


def _open_append(path):
    """Append fd kept open for the writer's lifetime.

    On Windows, open with FILE_SHARE_DELETE so a state dir can still be
    unlinked (temp cleanup, clean) while the fd is open; plain os.open
    would block every later delete of the activity file.
    """
    target = native_path(path)
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateFileW.restype = ctypes.c_void_p
            kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                             ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
            handle = kernel32.CreateFileW(target, 0x40000000, 0x00000001 | 0x00000002 | 0x00000004,
                                          None, 4, 0x80, None)
            if handle and handle != ctypes.c_void_p(-1).value:
                return msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_APPEND)
        except Exception:
            pass
    return os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)


class ActivityWriter:
    """One kept-open append fd per activity file, with digest coalescing.

    Digest rows are written immediately on a kind change, and at most once
    per second while the same kind keeps arriving (deltas). Raw event rows
    (record_event) are never coalesced away, only their open/close churn is.
    """

    def __init__(self, path):
        self.path = str(path)
        self._fd = None
        self._lock = threading.RLock()
        self._last_kind = None
        self._last_detail = None
        self._last_write = 0.0

    def _stream(self):
        if self._fd is not None and not Path(self.path).exists():
            # The file was unlinked under us (e.g. a fresh state dir reused
            # the path): reopen so writes land in the live file.
            self.close()
        if self._fd is None:
            self._fd = _open_append(self.path)
        return self._fd

    def write_line(self, text):
        with self._lock:
            payload = text.encode("utf-8")
            fd = self._stream()
            while payload:
                payload = payload[os.write(fd, payload):]

    def write_digest(self, kind, detail, engine="", stamp=None):
        now = time.monotonic()
        text = compact(detail, 240)
        with self._lock:
            # Coalesce only identical consecutive same-kind deltas; distinct
            # commands/reads within 1s each still get their own row.
            if kind == self._last_kind and text == self._last_detail and now - self._last_write < 1.0:
                return False
            row = dict(recorded_at=stamp or time.time(), engine=engine, kind=kind,
                       detail=text)
            self.write_line(json.dumps(row, ensure_ascii=False) + "\n")
            self._last_kind, self._last_detail, self._last_write = kind, text, now
            return True

    def close(self):
        with self._lock:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            self._last_kind, self._last_detail, self._last_write = None, None, 0.0


_WRITERS = {}
_WRITERS_LOCK = threading.Lock()


def activity_writer(path):
    key = str(path)
    with _WRITERS_LOCK:
        writer = _WRITERS.get(key)
        if writer is None:
            writer = ActivityWriter(path)
            _WRITERS[key] = writer
        return writer


def close_activity_writers(path=None):
    with _WRITERS_LOCK:
        writers = ([_WRITERS.pop(str(path))] if path is not None and str(path) in _WRITERS
                   else list(_WRITERS.values()))
        if path is None:
            _WRITERS.clear()
    for writer in writers:
        writer.close()


def record_event(event, engine):
    target = os.environ.get("AGENT_ACTIVITY_FILE")
    if not target or not isinstance(event, dict):
        return
    data = json.dumps({"recorded_at": time.time(), "engine": engine,
                       "event": safe_event(event)}, ensure_ascii=False) + "\n"
    try:
        activity_writer(target).write_line(data)
    except OSError:
        # Optional diagnostic capture must never invalidate the provider's answer.
        pass


def compact(value, limit=200):
    if isinstance(value, (dict, list)):
        value = json.dumps(safe_event(value), ensure_ascii=False, separators=(",", ":"))
    text = " ".join(redact(value).split())
    return text[:limit] + ("..." if len(text) > limit else "")


def tool_entry(name, args, result=None):
    args = args if isinstance(args, dict) else {"args": args}
    lower = name.lower()
    command = args.get("command") or args.get("cmd")
    path = args.get("file_path") or args.get("filePath") or args.get("path") or args.get("filename")
    if command or lower in ("bash", "shell", "exec_command", "command_execution"):
        detail = compact(inner_command(command) if command else args)
        exit_code = None
        if isinstance(result, dict):
            exit_code = result.get("exit_code", result.get("exitCode"))
            metadata = result.get("metadata") or {}
            if exit_code is None and isinstance(metadata, dict):
                exit_code = metadata.get("exit", metadata.get("exit_code"))
        if exit_code is not None:
            detail += " (exit %s)" % exit_code
        return "command", detail
    if path and any(word in lower for word in ("read", "edit", "write", "create", "patch")):
        kind = "read" if "read" in lower else "created" if any(word in lower for word in ("write", "create")) else "edited"
        return kind, compact(path)
    return "tool", compact(name + " " + compact(args))


def digest(event):
    """Yield (kind, short description) for supported engine events; never reasoning text."""
    if not isinstance(event, dict):
        return
    tag = event.get("type") or event.get("role") or ""
    if tag == "system" and event.get("subtype") == "api_retry":
        # Claude Code's own backoff notice: progress, not an error.
        yield "retry", compact("api retry %s/%s %s" % (event.get("attempt"), event.get("max_retries"),
                                                      event.get("error_status") or event.get("error") or ""))
        return
    if tag in ("error", "turn.failed", "retry", "retrying") or "error" in event:
        err = event.get("error") or event.get("message") or event.get("part") or tag
        yield "retry" if "retry" in tag else "error", compact(err)
        return
    if tag in ("turn.completed", "step_finish", "result"):
        part = event.get("part") or {}
        usage = event.get("usage") or part.get("tokens") or part.get("usage")
        if event.get("is_error"):
            yield "error", compact(event.get("result") or event.get("subtype"))
        yield "end", "turn ended" + (" usage=" + compact(usage) if usage else "")
        return
    if tag in ("item.started", "item.updated", "item.completed"):
        item = event.get("item") or {}
        itype = item.get("type", "")
        if itype == "command_execution":
            yield tool_entry(itype, item, item)
        elif itype == "file_change":
            for change in item.get("changes") or []:
                action = change.get("kind", "edited")
                yield "created" if action in ("add", "create") else "edited", compact(change.get("path", ""))
        elif itype == "agent_message":
            yield "text", compact(item.get("text", ""))
        elif itype in ("reasoning", "thinking"):
            yield "thinking", "thinking"
        elif "tool" in itype:
            yield tool_entry(item.get("tool", itype), item.get("arguments") or item.get("input") or {}, item)
        return
    if tag == "tool_use":
        part = event.get("part") or {}
        state = part.get("state") or {}
        yield tool_entry(part.get("tool", "tool"), state.get("input") or {}, state)
        return
    if tag in ("reasoning", "thinking"):
        yield "thinking", "thinking"
        return
    if tag == "text":
        yield "text", compact((event.get("part") or {}).get("text", event.get("text", "")))
        return
    if tag == "stream_event":
        nested = event.get("event") or {}
        block = nested.get("content_block") or nested.get("delta") or {}
        btype = block.get("type", "")
        if btype in ("thinking", "thinking_delta", "reasoning_delta"):
            yield "thinking", "thinking"
        elif btype == "text_delta":
            yield "text", compact(block.get("text", ""))
        elif btype == "tool_use":
            yield tool_entry(block.get("name", "tool"), block.get("input") or {})
        return
    if tag in ("assistant", "user") or event.get("role") in ("assistant", "tool"):
        message = event.get("message") or event
        content = message.get("content") or []
        if isinstance(content, str):
            if event.get("role") == "tool":
                yield "tool", compact(event.get("name", "tool") + " " + content)
            elif not message.get("tool_calls"):
                yield "text", compact(content)
        else:
            for block in content:
                btype = block.get("type", "") if isinstance(block, dict) else ""
                if btype == "text":
                    yield "text", compact(block.get("text", ""))
                elif btype in ("thinking", "reasoning"):
                    yield "thinking", "thinking"
                elif btype == "tool_use":
                    yield tool_entry(block.get("name", "tool"), block.get("input") or {})
                elif btype == "tool_result":
                    yield "error" if block.get("is_error") else "tool", compact("tool result " + str(block.get("content", "")))
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or call
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    pass
            yield tool_entry(fn.get("name", "tool"), args)


def event_time(record, fallback):
    value = record.get("recorded_at") or record.get("timestamp") or record.get("time")
    if isinstance(value, (int, float)):
        return value / 1000 if value > 100000000000 else value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return fallback


def source_path(log):
    sidecar = log.with_suffix(".activity.jsonl")
    return sidecar if sidecar.exists() else log


def read_tail_snapshot(path, size=TAIL_BYTES):
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            end = handle.tell()
            start = max(0, end - size)
            handle.seek(start)
            if start:
                handle.readline()
            return handle.read(max(0, end - handle.tell())).decode("utf-8", "replace").splitlines(), path.stat().st_mtime, end
    except OSError:
        return [], time.time(), 0


def read_tail(path, size=TAIL_BYTES):
    lines, stamp, _offset = read_tail_snapshot(path, size)
    return lines, stamp


def entries(lines, fallback, raw=False):
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            if line.strip():
                kind = "retry" if "RETRY" in line else "error" if "ERROR" in line else "text"
                yield fallback, kind, compact(line) if not raw else redact(line), False
            continue
        if not isinstance(record, dict):
            continue
        stamp = event_time(record, fallback)
        if "kind" in record and "detail" in record:
            yield stamp, record["kind"], redact(record["detail"]), True
            continue
        event = record.get("event") if "recorded_at" in record else record
        if raw:
            yield stamp, "raw", json.dumps(safe_event(event), ensure_ascii=False), True
        else:
            for kind, detail in digest(event):
                yield stamp, kind, detail, True


def settled(log):
    try:
        meta = dict(line.split("=", 1) for line in log.with_suffix(".meta").read_text(encoding="utf-8").splitlines() if "=" in line)
    except OSError:
        return True
    return meta.get("state", "") not in ("running", "idle")


def summary(log_path):
    """Cheap import API for the GUI: {'kind': str, 'age_sec': int}, or {}."""
    path = source_path(Path(log_path))
    lines, fallback = read_tail(path)
    for line in reversed(lines):
        recent = list(entries((line,), fallback))
        if recent:
            stamp, kind, _detail, _structured = recent[-1]
            return {"kind": kind, "age_sec": max(0, int(time.time() - stamp))}
    try:
        if path.stat().st_size:
            return {"kind": "activity", "age_sec": max(0, int(time.time() - fallback))}
    except OSError:
        pass
    return {}


def render(entry):
    stamp, kind, detail, _structured = entry
    age = max(0, int(time.time() - stamp))
    return "[-%ss] %-8s %s" % (age, kind, detail)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Readable, redacted CLI-agent activity")
    parser.add_argument("log", type=Path)
    parser.add_argument("-n", type=int, default=25)
    parser.add_argument("-f", "--follow", action="store_true")
    parser.add_argument("--raw", action="store_true", help="redacted structured events")
    parser.add_argument("--summary", action="store_true", help="cheap tail: kind|age in seconds")
    opts = parser.parse_args(argv)
    if opts.n < 1:
        parser.error("-n must be positive")
    source = source_path(opts.log)
    if opts.summary:
        latest = summary(opts.log)
        if latest:
            print("%s|%s" % (latest["kind"], latest["age_sec"]))
        return 0
    lines, fallback, offset = read_tail_snapshot(source, 524288)
    recent = deque(entries(lines, fallback, opts.raw), maxlen=opts.n)
    if recent and not any(entry[3] for entry in recent):
        print("[plain-text provider log; structured activity unavailable]")
    for entry in recent:
        print(render(entry), flush=True)
    if not opts.follow:
        return 0
    pending = b""
    while True:
        newest = source_path(opts.log)
        if newest != source:
            source, offset, pending = newest, 0, b""
        try:
            with source.open("rb") as handle:
                if source.stat().st_size < offset:
                    offset, pending = 0, b""
                handle.seek(offset)
                chunk = handle.read()
                offset = handle.tell()
            combined = pending + chunk
            pieces = combined.split(b"\n")
            pending = pieces.pop()
            for entry in entries((part.decode("utf-8", "replace") for part in pieces), time.time(), opts.raw):
                print(render(entry), flush=True)
        except OSError:
            pass
        if settled(opts.log):
            # Drain once more after the state changes, covering a final append before finish.
            try:
                with source.open("rb") as handle:
                    handle.seek(offset)
                    final = pending + handle.read()
                for entry in entries(final.decode("utf-8", "replace").splitlines(), time.time(), opts.raw):
                    print(render(entry), flush=True)
            except OSError:
                pass
            return 0
        time.sleep(0.2)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
