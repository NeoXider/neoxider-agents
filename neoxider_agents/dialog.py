"""Append-only per-task dialog journal (contract C1): NAME.dialog.jsonl.

One JSON record per line, written by the owning runtime as the provider
streams. Assistant text is coalesced per contiguous block, thinking text is
never stored (marker with a char count only), tool inputs/outputs are never
stored (a <=300-char one-line arg summary only), and every stored string
passes through the activity redactor.
"""
import json
import re
import time
from pathlib import Path

try:  # top-level module, as used throughout the runtime (activity.py:41-70)
    from activity import compact, redact
except Exception:  # pragma: no cover - fallback when repo root is not on sys.path
    compact = None

    def redact(text):  # minimal local copy of the activity.py redactor
        value = str(text)
        value = re.sub(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+|basic\s+)?[^\s,;\"}]+", r"\1[REDACTED]", value)
        value = re.sub(r"(?i)([\"']?(?:api[_-]?key|access[_-]?token|password|secret|token)[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'}]+", r"\1[REDACTED]", value)
        value = re.sub(r"(?<![\w])[A-Za-z0-9_+/=-]{32,}(?![\w])", "[REDACTED]", value)
        return value


def _local_compact(value, limit=300):
    if compact is not None:
        return compact(value, limit)[:limit]
    text = " ".join(redact(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)).split())
    return text[:limit]


def _strip_suffix(text):
    """strip_neoxider_suffix from .transcript (read-only), local fallback copy."""
    try:
        from .transcript import strip_neoxider_suffix
        return strip_neoxider_suffix(text)
    except Exception:
        text = re.sub(r"\n*\[Progress(?: protocol)?\] [^\n]*\Z", "", text)
        return re.sub(r"\n*\n\[Style\] Work token-efficiently:.*\Z", "", text, flags=re.S)


_MESSAGE = re.compile(r"(?:^|\n\n+)Message #(\d+):\n")
_RUNNING = ("in_progress", "in-progress", "running", "pending", "started", "start", "queued")
_OK = ("completed", "complete", "success", "succeeded", "done", "ok", "finished")


def _map_status(raw, hint=None):
    value = str(raw or "").strip().lower()
    if value in ("failed", "failure", "error", "cancelled", "canceled"):
        return "error"
    if value in _RUNNING:
        return "running"
    if value in _OK:
        return "ok"
    if "fail" in value or "error" in value:
        return "error"
    if hint:
        return hint
    return "running"


def _len_text(value):
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_len_text(v) for v in value)
    if isinstance(value, dict):
        return sum(_len_text(value.get(k)) for k in ("text", "thinking", "thought", "content", "summary", "delta"))
    return 0


def _exit_of(*sources):
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("exit_code", "exitCode", "exit"):
            value = src.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        meta = src.get("metadata")
        if isinstance(meta, dict):
            found = _exit_of(meta)
            if found is not None:
                return found
    return None


class DialogJournal:
    """Append-only NAME.dialog.jsonl writer for one task (C1)."""

    def __init__(self, store, name, source=None):
        self.store, self.name = store, name
        self.path = store.path(name, ".dialog.jsonl")
        self._seq = 0
        self._turn = 0
        self._turn_active = False
        self._has_user = False
        self._default_source = source
        self._tool_ids = set()
        self._tool_names = {}
        self._tool_started = {}
        self._pending = []
        self._pending_key = None
        self._thinking_chars = 0
        self._saw_text_delta = False
        self._user_sequences = set()
        self._last_user = None  # (turn, text) of the newest user record
        self._load()

    # -- persistence ---------------------------------------------------
    def _load(self):
        try:
            lines = Path(self.path).read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        last_turn_end = None
        last_turn = 0
        last_kind = None
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue  # torn tail line: skip, seq continues from valid records
            if not isinstance(record, dict):
                continue
            if isinstance(record.get("seq"), int):
                self._seq = max(self._seq, record["seq"])
            if isinstance(record.get("turn"), int):
                last_turn = record["turn"]
            last_kind = record.get("kind")
            if record.get("kind") == "turn_end":
                last_turn_end = record.get("turn")
            elif record.get("kind") == "user":
                self._has_user = True
                if isinstance(record.get("sequence"), int):
                    self._user_sequences.add(record["sequence"])
                self._last_user = (record.get("turn"), record.get("text"))
            elif record.get("kind") == "tool" and record.get("id"):
                self._tool_ids.add(record["id"])
                if record.get("name"):
                    self._tool_names[record["id"]] = record["name"]
        if last_kind is None:
            self._turn = 0
        elif last_kind == "turn_end":
            self._turn = (last_turn_end + 1) if isinstance(last_turn_end, int) else last_turn
        else:
            # A killed owner left no turn_end: the next turn must not reuse
            # the number of the unfinished turn.
            self._turn = last_turn + 1

    def records(self):
        try:
            lines = Path(self.path).read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                out.append(record)
        return out

    def _write(self, kind, fields):
        self._seq += 1
        record = {"seq": self._seq, "at": time.time(), "turn": self._turn, "kind": kind}
        record.update(fields)
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            with Path(self.path).open("a", encoding="utf-8", newline="\n") as out:
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                out.flush()
        except OSError:
            pass
        return record

    # -- turn lifecycle -------------------------------------------------
    def begin_turn(self, prompt=None, source=None, sequence=None):
        """Start a turn; journal the user prompt (envelope/suffix stripped)."""
        if self._turn_active:
            self.flush()
            self._turn += 1
        self._turn_active = True
        if prompt is None:
            return
        text = _strip_suffix(str(prompt))
        resolved = source or self._default_source or ("send" if self._has_user else "run")
        matches = list(_MESSAGE.finditer(text))
        enveloped = matches and not text[:matches[0].start()].strip()
        if enveloped:
            for i, match in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
                body = text[match.end():end].strip("\n")
                # the separator blanks belong to the next envelope, not the text
                body = re.sub(r"\n+\Z", "", body) if i + 1 < len(matches) else body
                self._user(body, resolved, int(match.group(1)))
        else:
            self._user(text, resolved, sequence)

    def _user(self, text, source, sequence):
        redacted = redact(text)
        # Dedupe retries/interrupt replays: same inbox sequence, or the
        # identical text replayed into the same turn, is journaled once.
        if sequence is not None and int(sequence) in self._user_sequences:
            return
        if self._last_user == (self._turn, redacted):
            return
        fields = {"text": redacted, "source": source}
        if sequence is not None:
            fields["sequence"] = int(sequence)
            self._user_sequences.add(int(sequence))
        self._write("user", fields)
        self._has_user = True
        self._last_user = (self._turn, redacted)

    def user(self, text, source=None, sequence=None):
        self._user(_strip_suffix(str(text)), source or self._default_source or "run", sequence)

    def turn_end(self, state, exit_code=None, reason=""):
        self._flush_assistant(final=True)
        self._flush_thinking()
        record = self._write("turn_end", {"state": str(state),
                                           "exit": int(exit_code) if isinstance(exit_code, int) else None,
                                           "reason": redact(" ".join(str(reason or "").split()))})
        self._turn += 1
        self._turn_active = False
        self._saw_text_delta = False
        return record

    def system(self, text):
        if not str(text or "").strip():
            return
        self._flush_assistant()
        self._flush_thinking()
        self._write("system", {"text": redact(" ".join(str(text).split()))[:500]})

    # -- coalescing buffers ---------------------------------------------
    def _flush_assistant(self, final=False):
        if not self._pending:
            return
        text = "".join(self._pending)
        self._pending, self._pending_key = [], None
        if text:
            self._write("assistant", {"text": redact(text), "final": bool(final)})

    def _flush_thinking(self):
        if self._thinking_chars:
            chars, self._thinking_chars = self._thinking_chars, 0
            self._write("thinking", {"chars": int(chars)})

    def flush(self):
        self._flush_assistant(final=False)
        self._flush_thinking()

    def _assistant_delta(self, text, key=None):
        if not text:
            return
        self._flush_thinking()
        if self._pending and key is not None and self._pending_key is not None and key != self._pending_key:
            self._flush_assistant()
        if self._pending_key is None:
            self._pending_key = key
        self._pending.append(str(text))

    def _assistant_set(self, text, key=None):
        if text is None:
            return
        self._flush_thinking()
        if self._pending and key is not None and self._pending_key is not None and key != self._pending_key:
            self._flush_assistant()
            self._pending = [str(text)]
        elif self._pending:
            self._pending = [str(text)]
        else:
            self._pending = [str(text)]
        self._pending_key = key

    def _add_thinking(self, chars):
        if not chars:
            return
        self._flush_assistant()
        self._thinking_chars += int(chars)

    # -- tool records -----------------------------------------------------
    def _tool(self, name, arg_value, tid=None, status_raw=None, status_hint=None,
              exit_code=None, duration=None, explicit_update=False):
        self._flush_assistant()
        self._flush_thinking()
        status = _map_status(status_raw, status_hint)
        seq_hint = self._seq + 1
        tool_id = str(tid) if tid else "t%d" % seq_hint
        update = bool(explicit_update or tool_id in self._tool_ids)
        now = time.monotonic()
        if status == "running" and tool_id not in self._tool_started:
            self._tool_started[tool_id] = now
        if duration is None and status != "running" and tool_id in self._tool_started:
            duration = round(max(0.0, now - self._tool_started.pop(tool_id)), 3)
        elif status != "running":
            self._tool_started.pop(tool_id, None)
        arg = _local_compact(arg_value, 300) if arg_value is not None else ""
        self._write("tool", {"id": tool_id, "name": redact(str(name or "tool")), "arg": arg,
                              "status": status,
                              "exit": int(exit_code) if isinstance(exit_code, int) else None,
                              "duration": duration if isinstance(duration, (int, float)) else None,
                              "update": update})
        self._tool_ids.add(tool_id)
        if name:
            self._tool_names[tool_id] = str(name)

    # -- provider event feeding -------------------------------------------
    def feed(self, event, line=""):
        """Journal one provider line. `event` is the parsed JSON object (or None)."""
        if not isinstance(event, dict):
            self._feed_plain(line)
            return
        tag = event.get("type") or ""
        # ACP-emitted thinking marker and generic thinking tags.
        if tag == "thinking" and "part" not in event and event.get("role") != "assistant":
            self._add_thinking(event.get("chars") if isinstance(event.get("chars"), int)
                               else _len_text(event.get("content")) or _len_text(event.get("text")))
            return
        if tag in ("item.started", "item.updated", "item.completed"):
            self._feed_codex_item(tag, event.get("item") or {})
            return
        if tag == "stream_event":
            self._feed_stream_event(event.get("event") or {})
            return
        if tag == "assistant":
            self._feed_claude_assistant(event)
            return
        if tag == "user":
            self._feed_claude_user(event)
            return
        if tag == "tool_use":
            part = event.get("part") or {}
            state = part.get("state") or {}
            tid = (event.get("toolCallId") or part.get("toolCallId") or part.get("callID")
                   or part.get("id") or event.get("id"))
            self._tool(part.get("tool") or event.get("name") or "tool",
                       state.get("input") if isinstance(state, dict) else None,
                       tid=tid, status_raw=state.get("status") if isinstance(state, dict) else None,
                       status_hint="running",
                       exit_code=_exit_of(state if isinstance(state, dict) else {}, event),
                       explicit_update=bool(event.get("update") or part.get("update")
                                            or event.get("toolCallUpdate") or part.get("toolCallUpdate")))
            return
        if event.get("role") == "assistant" and isinstance(event.get("content"), str):
            text = event["content"]
            if tag == "acp.delta":
                self._assistant_delta(text)
            elif tag in ("acp.partial", "acp.final"):
                self._assistant_set(text)
            elif tag == "message":
                self._assistant_delta(text)
            else:
                self._assistant_delta(text)
            return
        if tag == "text":
            part = event.get("part") or {}
            ptype = part.get("type", "")
            if ptype in ("reasoning", "thinking"):
                self._add_thinking(_len_text(part.get("text")))
            elif ptype == "tool":
                state = part.get("state") or {}
                self._tool(part.get("tool") or "tool", state.get("input") if isinstance(state, dict) else None,
                           tid=part.get("callID") or part.get("id"),
                           status_raw=state.get("status") if isinstance(state, dict) else None,
                           exit_code=_exit_of(state if isinstance(state, dict) else {}))
            elif part.get("text") is not None:
                self._assistant_set(str(part["text"]), key=part.get("id"))
            return
        if tag in ("reasoning", "thinking", "reasoning_delta", "thinking_delta"):
            chars = (event.get("chars") if isinstance(event.get("chars"), int)
                     else _len_text(event.get("text")) + _len_text(event.get("thinking"))
                     + _len_text(event.get("content")) + _len_text(event.get("delta")))
            self._add_thinking(chars)
            return
        if tag in ("error", "turn.failed") or "error" in event:
            self.system(event.get("error") or event.get("message") or tag)
            return
        if tag == "result" and event.get("is_error"):
            self.system(event.get("result") or event.get("subtype") or "error")
            return
        if tag == "api_retry" or (tag == "system" and event.get("subtype") == "api_retry"):
            self.system("api retry %s/%s" % (event.get("attempt"), event.get("max_retries")))
            return
        # session/thread/result notices carry no dialog record.

    def _feed_plain(self, line):
        text = str(line or "")
        stripped = text.strip()
        if not stripped or stripped.startswith(("[", "session id:", "AGENT_PROVIDER_ERROR:", "---------- output ----------", "!!")):
            if stripped.startswith("AGENT_PROVIDER_ERROR:"):
                self.system(stripped)
            elif stripped.startswith("!!"):
                self.system(stripped)
            return
        self._assistant_delta(text.rstrip("\r\n") + "\n" if not text.endswith("\n") else text.rstrip("\r\n") + "\n")

    def _feed_codex_item(self, tag, item):
        itype = item.get("type", "")
        hint = {"item.started": "running", "item.updated": "running"}.get(tag)
        if tag == "item.completed" and itype == "agent_message":
            hint = None
        if itype in ("reasoning", "thinking"):
            chars = _len_text(item.get("text")) + _len_text(item.get("summary")) + _len_text(item.get("content"))
            self._add_thinking(chars)
            return
        if itype == "agent_message":
            if item.get("text") is not None:
                self._assistant_set(str(item["text"]), key=item.get("id"))
            return
        if itype == "command_execution":
            status = item.get("status") or hint or ("ok" if tag == "item.completed" else "running")
            self._tool("command_execution", item.get("command", ""),
                       tid=item.get("id"), status_raw=status,
                       exit_code=_exit_of(item),
                       duration=item.get("duration") if isinstance(item.get("duration"), (int, float)) else None,
                       explicit_update=(tag == "item.updated"))
            return
        if itype == "file_change":
            changes = item.get("changes") or []
            arg = ", ".join(str(c.get("path", "")) for c in changes if isinstance(c, dict))
            self._tool("file_change", arg, tid=item.get("id"),
                       status_raw=item.get("status") or hint or "ok",
                       explicit_update=(tag == "item.updated"))
            return
        if itype:
            self._tool(item.get("tool") or itype,
                       item.get("arguments") if item.get("arguments") is not None else item.get("input"),
                       tid=item.get("id"), status_raw=item.get("status") or hint,
                       exit_code=_exit_of(item), explicit_update=(tag == "item.updated"))

    def _feed_stream_event(self, nested):
        ntype = nested.get("type", "")
        if ntype == "message_start":
            self._saw_text_delta = False
        elif ntype == "content_block_delta":
            delta = nested.get("delta") or {}
            dtype = delta.get("type", "")
            if dtype == "text_delta" and delta.get("text"):
                self._saw_text_delta = True
                self._assistant_delta(delta["text"], key="claude:%s" % nested.get("index", ""))
            elif dtype in ("thinking_delta", "reasoning_delta"):
                self._add_thinking(_len_text(delta.get("thinking")) + _len_text(delta.get("text")))
        elif ntype == "content_block_start":
            block = nested.get("content_block") or {}
            btype = block.get("type", "")
            if btype == "tool_use":
                self._tool(block.get("name") or "tool", block.get("input"),
                           tid=block.get("id"), status_hint="running")
            elif btype in ("thinking", "reasoning"):
                self._add_thinking(_len_text(block.get("thinking")) + _len_text(block.get("text")))

    def _feed_claude_assistant(self, event):
        blocks = (event.get("message") or {}).get("content") or []
        streamed = self._saw_text_delta
        self._saw_text_delta = False
        seen_text = False
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype == "text" and block.get("text") is not None:
                if streamed and not seen_text:
                    # streamed deltas already hold this block: replace, don't append
                    self._assistant_set(str(block["text"]))
                else:
                    if seen_text and self._pending:
                        self._flush_assistant()
                    self._assistant_delta(str(block["text"]))
                seen_text = True
            elif btype in ("thinking", "reasoning"):
                self._add_thinking(_len_text(block.get("thinking")) + _len_text(block.get("text")))
            elif btype == "tool_use":
                self._tool(block.get("name") or "tool", block.get("input"),
                           tid=block.get("id"), status_hint="running")

    def _feed_claude_user(self, event):
        blocks = (event.get("message") or {}).get("content") or event.get("content") or []
        if isinstance(blocks, str):
            return
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tid = block.get("tool_use_id")
                # tool outputs are NOT stored; only the outcome of the call
                self._tool(self._tool_names.get(tid, "tool"), "",
                           tid=tid, status_raw="error" if block.get("is_error") else "completed",
                           explicit_update=True)
