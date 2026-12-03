"""List and search sessions: neoxider tasks, Claude Code transcripts and Codex rollouts.

Read-only and lock-free like `transcript`, whose extractors decide what counts as a
message: human user text and assistant text, never tool output, thinking or injected
wrappers. Files older than --since are skipped by mtime before opening. A search reads
each file in large chunks and skips a chunk without a raw hit whole; a hit's line is
parsed only when `transcript.classify` calls it a message line, and the hit is confirmed
on the extracted text. Sessions are searched newest first and the scan stops at N
matching sessions, because reading every byte in scope (gigabytes) takes minutes.
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from . import transcript as tx
from .state import NAME, read_meta

ENGINES = ("neoxider", "claude", "codex")
UUID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)
CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x1f\x7f]")
TASK_FILES = (".meta", ".log", ".answer", ".activity.jsonl", ".original.prompt", ".inbox")
CHUNK = 16 << 20
SNIPPET = 60
TAIL_BYTES = 1 << 20


def clean(text, limit=0):
    """One terminal-safe line: no control characters or escape sequences, whitespace collapsed."""
    text = " ".join(CONTROL.sub(" ", str(text or "")).split())
    return text if not limit or len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _when(epoch):
    try:
        return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")
    except (TypeError, OverflowError, OSError, ValueError):
        return "?"


class Matcher:
    """Case-insensitive QUERY (literal, or a regex with --regex) for raw file chunks and extracted text."""

    def __init__(self, query, regex=False):
        self.regex = regex
        try:
            self.pattern = re.compile(query if regex else re.escape(query), re.I)
        except re.error as error:
            raise ValueError("sessions: invalid --regex pattern: %s" % error)
        if not regex:
            # Raw JSONL holds text JSON-escaped (quotes, backslashes, newlines; \uXXXX for some writers).
            forms = sorted({query, json.dumps(query, ensure_ascii=False)[1:-1], json.dumps(query)[1:-1]}, key=len, reverse=True)
            # Chunks are searched after bytes.lower(), which folds ASCII only: other letters match in either case.
            self.literals = [form.lower().encode("utf-8") for form in forms] if all(ord(c) < 128 for c in query) else None
            self.raw_re = re.compile(b"|".join(_byte_form(form) for form in forms))

    def next_hit(self, low, position):
        """Offset of the next raw hit at or after POSITION in an ASCII-lowered chunk, else -1."""
        if self.literals is None:
            match = self.raw_re.search(low, position)
            return match.start() if match else -1
        found = [index for index in (low.find(literal, position) for literal in self.literals) if index >= 0]
        return min(found) if found else -1

    def found_in(self, data):
        """Whether raw bytes DATA hold a hit anywhere (whole plain-text files)."""
        if self.regex:
            return self.pattern.search(data.decode("utf-8", "replace")) is not None
        return self.next_hit(data.lower(), 0) >= 0


def _byte_form(text):
    parts = []
    for char in text:
        if ord(char) < 128:
            parts.append(re.escape(char.lower().encode("ascii")))
        else:
            variants = sorted({char, char.lower(), char.upper()})
            parts.append(b"(?:" + b"|".join(re.escape(variant.encode("utf-8")) for variant in variants) + b")")
    return b"".join(parts)


def _line_spans(data, find):
    position = find(0)
    while position >= 0:
        start = data.rfind(b"\n", 0, position) + 1
        end = data.find(b"\n", position)
        end = len(data) if end < 0 else end
        yield start, end
        position = find(end + 1)


def hit_lines(path, matcher, lines):
    """Raw message lines of PATH that may hold a hit.

    A literal query skips whole chunks without a raw hit (no line split, no decode). A
    regex cannot run on raw bytes, so it runs only on lines LINES classifies as messages.
    """
    if matcher.regex:
        with open(path, "rb") as source:
            for raw in source:
                if tx.classify(raw, lines) == "message" and matcher.pattern.search(raw.decode("utf-8", "replace")):
                    yield raw
        return
    carry = b""
    with open(path, "rb") as source:
        while True:
            block = source.read(CHUNK)
            data = carry + block
            carry = b""
            if block:
                cut = data.rfind(b"\n") + 1
                if not cut:
                    carry = data  # one line longer than the chunk: keep reading it
                    continue
                data, carry = data[:cut], data[cut:]
            if data:
                low = data.lower()
                for start, end in _line_spans(data, lambda at: matcher.next_hit(low, at)):
                    yield data[start:end]
            if not block:
                return


def snippet(text, match):
    left, right = max(0, match.start() - SNIPPET), min(len(text), match.end() + SNIPPET)
    return ("…" if left else "") + clean(text[left:right]) + ("…" if right < len(text) else "")


# ---------- candidates (cheap: names, mtimes, folder names) ----------

def task_candidates(store, cutoff):
    newest, files = {}, {}
    try:
        with os.scandir(str(store.root)) as entries:
            for entry in entries:
                for suffix in TASK_FILES:
                    if entry.name.endswith(suffix):
                        name = entry.name[:-len(suffix)]
                        if NAME.fullmatch(name):
                            try:
                                newest[name] = max(newest.get(name, 0), entry.stat().st_mtime)
                            except OSError:
                                pass
                            files.setdefault(name, set()).add(suffix)
                        break
    except OSError:
        return []
    return [dict(engine="neoxider", id=name, last=newest[name], hint="", files=files[name])
            for name in files if ".meta" in files[name] and newest.get(name, 0) >= cutoff]


def claude_candidates(cutoff):
    result = []
    try:
        folders = [entry for entry in os.scandir(str(tx.claude_home() / "projects")) if entry.is_dir()]
    except OSError:
        return result
    for folder in folders:
        try:
            with os.scandir(folder.path) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl") and entry.is_file():
                        mtime = entry.stat().st_mtime
                        if mtime >= cutoff:
                            result.append(dict(engine="claude", id=entry.name[:-6], path=entry.path, last=mtime, hint=folder.name))
        except OSError:
            continue
    return result


def codex_candidates(cutoff):
    result = []
    for path in tx._codex_files():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff:
            match = UUID.search(path.stem)
            result.append(dict(engine="codex", id=match.group(1) if match else str(path), path=str(path), last=mtime, hint=""))
    return result


# ---------- cheap per-session details (head/tail reads only) ----------

def _json_lines(data):
    for raw in data.split(b"\n"):
        try:
            record = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def peek(candidate, store=None):
    """Fill title and cwd from a task's meta/prompt, a Claude file's head and tail, or a rollout's first line."""
    if "cwd" in candidate:
        return candidate
    title = cwd = ""
    if candidate["engine"] == "neoxider":
        meta = read_meta(store.path(candidate["id"], ".meta"))
        cwd = meta.get("dir", "")
        prompt = tx._read(store.path(candidate["id"], ".original.prompt")) or ""
        title = next((line.lstrip("#").strip() for line in prompt.splitlines() if line.strip()), "")
    else:
        try:
            with open(candidate["path"], "rb") as source:
                head = source.read(256 << 10)
                if candidate["engine"] == "claude":
                    source.seek(0, 2)
                    size = source.tell()
                    source.seek(max(len(head), size - TAIL_BYTES))
                    tail = source.read()
                else:
                    tail = b""
        except OSError:
            head = tail = b""
        info = tx.new_info(candidate["engine"])
        extract = tx.codex_record if candidate["engine"] == "codex" else tx.claude_record
        for chunk in (head, tail):
            for record in _json_lines(chunk):
                if candidate["engine"] == "claude" and record.get("type") in ("user", "assistant"):
                    info["cwd"] = info["cwd"] or record.get("cwd") or ""
                elif record.get("type") in ("custom-title", "summary", "session_meta", "turn_context"):
                    extract(record, info, set())
        title, cwd = info["title_text"], info["cwd"]
    candidate.update(title=title, cwd=cwd)
    return candidate


def project_match(candidate, text, store):
    wanted = text.lower()
    folded = re.sub(r"[^a-z0-9]", "-", wanted)
    if folded and folded in candidate.get("hint", "").lower():
        return True  # Claude names a project folder after its path with every other character as '-'
    cwd = peek(candidate, store).get("cwd", "").lower()
    return wanted in cwd or (folded and folded in re.sub(r"[^a-z0-9]", "-", cwd))


# ---------- full reads ----------

def task_items(store, name):
    try:
        items, info = tx.task_transcript(store, name)
    except ValueError:
        return [], {}
    return items, info


def task_has(store, candidate, matcher):
    """Prefilter over the plain-text files a task transcript is built from (the log holds every answer)."""
    files, name = candidate.get("files", set()), candidate["id"]
    paths = [store.path(name, ".original.prompt")] if ".original.prompt" in files else []
    if ".log" in files or ".answer" in files:
        paths.append(store.path(name, ".log" if ".log" in files else ".answer"))
    if ".inbox" in files:
        paths += store.inbox(name)
    for path in paths:
        try:
            if matcher.found_in(Path(path).read_bytes()):
                return True
        except OSError:
            continue
    return False


def pieces_of(candidate, store):
    """(role, text, epoch) messages of one whole session, as transcript shows them, and its info."""
    if candidate["engine"] == "neoxider":
        items, info = task_items(store, candidate["id"])
        return [(item["role"], item["text"], item.get("at")) for item in items], info
    info = tx.new_info(candidate["engine"])
    merged = []
    try:
        for role, text, at in tx.session_messages(candidate["path"], candidate["engine"], info):
            if role == "assistant" and merged and merged[-1][0] == "assistant":
                merged[-1] = ("assistant", merged[-1][1] + "\n\n" + text, at)
            else:
                merged.append((role, text, at))
    except OSError:
        pass
    return merged, info


def hit_pieces(candidate, store, matcher):
    """Messages of one session that may hold a hit; only raw lines with a hit are parsed."""
    if candidate["engine"] == "neoxider":
        if not task_has(store, candidate, matcher):
            return [], {}
        return pieces_of(candidate, store)
    lines, extract = tx.reader(candidate["engine"])
    info, seen, pieces = tx.new_info(candidate["engine"]), set(), []
    try:
        for raw in hit_lines(candidate["path"], matcher, lines):
            if tx.classify(raw, lines) == "message":
                record = tx.parse_line(raw)
                piece = extract(record, info, seen) if record is not None else None
                if piece:
                    pieces.append(piece)
    except OSError:
        pass
    return pieces, info


def follow_up(candidate):
    if candidate["engine"] == "neoxider":
        return "neoxider transcript %s -n 40" % candidate["id"]
    return "neoxider transcript --session %s -e %s -n 40" % (candidate["id"], candidate["engine"])


def describe(candidate, info, store):
    title, cwd = (info or {}).get("title_text") or "", (info or {}).get("cwd") or ""
    if not title or not cwd:
        details = peek(candidate, store)
        title, cwd = title or details.get("title", ""), cwd or details.get("cwd", "")
    return dict(engine=candidate["engine"], id=candidate["id"], title=clean(title), cwd=clean(cwd),
                last=candidate["last"], command=follow_up(candidate))


def search(candidate, store, matcher, role):
    pieces, info = hit_pieces(candidate, store, matcher)
    hits, found = 0, []
    for who, text, at in pieces:
        if role != "all" and who != role:
            continue
        matches = list(matcher.pattern.finditer(text))
        if matches:
            hits += len(matches)
            found.append(dict(role=who, at=at, text=snippet(text, matches[0])))
    if not hits:
        return None
    row = describe(candidate, info, store)
    row.update(hits=hits, snippets=found[-2:])
    return row


# ---------- command ----------

def command(opts, args):
    from .cli import integer
    from .selection import parse_duration
    query = " ".join(args).strip()
    count = integer(opts.get("count"), "sessions: -n", 20)
    role = opts.get("role", "all")
    if role not in tx.ROLES:
        raise ValueError("sessions: --role must be all, user or assistant")
    engine = opts.get("engine", "all")
    if engine not in ENGINES + ("all",):
        raise ValueError("sessions: -e must be neoxider, claude, codex or all")
    since = opts.get("since", "30d")
    cutoff = 0 if since.lower() == "all" else time.time() - parse_duration(since, "sessions: --since")
    if opts.get("--regex") and not query:
        raise ValueError("sessions: --regex needs a QUERY")
    matcher = Matcher(query, bool(opts.get("--regex"))) if query else None
    engines = ENGINES if engine == "all" else (engine,)
    store = None
    candidates = []
    if "neoxider" in engines:
        from .state import Store
        store = Store()
        candidates += task_candidates(store, cutoff)
    if "claude" in engines:
        candidates += claude_candidates(cutoff)
    if "codex" in engines:
        candidates += codex_candidates(cutoff)
    if opts.get("project"):
        candidates = [candidate for candidate in candidates if project_match(candidate, opts["project"], store)]
    candidates.sort(key=lambda candidate: -candidate["last"])
    rows = []
    if matcher is None:
        total = len(candidates)
        for candidate in candidates[:count or None]:
            pieces, info = pieces_of(candidate, store)
            row = describe(candidate, info, store)
            row["messages"] = sum(1 for who, _, _ in pieces if role == "all" or who == role)
            rows.append(row)
    else:
        # Newest first, stopping at N matching sessions: a full scan reads every byte in scope.
        stopped = False
        for candidate in candidates:
            row = search(candidate, store, matcher, role)
            if row:
                rows.append(row)
                if count and len(rows) >= count:
                    stopped = True
                    break
        rows.sort(key=lambda row: (-row["hits"], -row["last"]))
        total = None if stopped else len(rows)
    scope = "%s, since %s%s%s" % ("all engines" if engine == "all" else engine, since,
                                  ", project %s" % opts["project"] if opts.get("project") else "",
                                  "" if role == "all" else ", %s messages" % role)
    if opts.get("--json"):
        for row in rows:
            row["last"] = tx._iso(row["last"])
            for item in row.get("snippets", []):
                item["at"] = tx._iso(item.get("at"))
        sys.stdout.write(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        return 0
    sys.stdout.write(render(rows, total, query, scope))
    return 0


def render(rows, total, query, scope):
    if query:
        quoted = json.dumps(clean(query), ensure_ascii=False)
        if total is None:
            lines = ["The %d newest sessions matching %s (%s), most hits first; the scan stopped there (-n 0 searches all):"
                     % (len(rows), quoted, scope)]
        else:
            lines = ["%d session(s) matching %s (%s), most hits first:" % (len(rows), quoted, scope)]
        for row in rows:
            lines += ["", "%s · %s · %d hit%s%s" % (row["engine"], _when(row["last"]), row["hits"], "" if row["hits"] == 1 else "s",
                                                     " · " + clean(row["title"], 80) if row["title"] else ""),
                      "  id: %s%s" % (row["id"], "   cwd: " + row["cwd"] if row["cwd"] else "")]
            lines += ["  %s %s: %s" % (item["role"], _when(item["at"]) if item.get("at") else "", item["text"]) for item in row["snippets"]]
            lines.append("  > " + row["command"])
        if not rows:
            lines.append("No session in this scope mentions it; widen --since (e.g. 90d or all) or -e all.")
        return "\n".join(lines) + "\n"
    lines = ["Recent sessions (%s): %d shown of %d" % (scope, len(rows), total)]
    if rows:
        width = max(len(row["id"]) for row in rows)
        lines.append("%-8s  %-16s  %5s  %-*s  %s" % ("ENGINE", "LAST", "MSGS", width, "ID", "TITLE · CWD"))
        for row in rows:
            label = " · ".join(part for part in (clean(row["title"], 60), row["cwd"]) if part)
            lines.append("%-8s  %-16s  %5d  %-*s  %s" % (row["engine"], _when(row["last"]), row["messages"], width, row["id"], label))
        lines.append("Read one: neoxider transcript NAME -n 40 (neoxider task) or neoxider transcript --session ID -e claude|codex -n 40")
    return "\n".join(lines) + "\n"
