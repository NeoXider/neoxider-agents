"""Ordered user/assistant transcript of a neoxider task or of a Claude Code / Codex session.

Read-only: task state is read with `read_meta` and plain file reads, never through
`Store.read`/`resolve`/`scan`, because those prune expired raw logs, and this command
exists to read them. Nothing here takes a lock or writes outside the `--out` file.

A task transcript is rebuilt from what neoxider already keeps:
* `NAME.original.prompt` - the launch prompt, exactly as given;
* `NAME.log` - one section per provider turn: a `========== [run|reply] ...` header, the
  prompt that turn received (follow-ups appear as `Message #N:` blocks), the provider
  stream, then `---------- output ----------` and the answer the output filter parsed;
* `NAME.receipts.jsonl` / `NAME.inbox` / `NAME.history.jsonl` - each follow-up's delivery
  state, time and (while undelivered) its text;
* `NAME.answer` - the latest finished turn's answer;
* `NAME.activity.jsonl` - `end` rows, the closest record of when a turn finished.
The raw log is a bounded tail and is pruned after AGENT_LOG_TTL_HOURS, so older turns can
lose their text; the header says so instead of inventing it.
"""
import json
import os
import re
import sys
import time
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .state import MARK, read_meta, valid_name

ROLES = ("all", "user", "assistant")
HEADER = re.compile(r"^========== \[([A-Za-z0-9_.-]+)\] (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \| (.*) ==========$")
MESSAGE = re.compile(r"(?:^|\n\n+)Message #(\d+):\n")
# Lines a provider stream writes between the prompt and the answer markers.
STREAM = re.compile(r"^(?:\[[a-z][a-z0-9-]*\] |session id: |AGENT_PROVIDER_ERROR: |!! |\{\")")
REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{3,127}$")
# Wrappers harnesses inject into user turns; their content is never the human's words.
INJECTED = ("system-reminder", "local-command-caveat", "local-command-stdout", "local-command-stderr",
            "bash-stdout", "bash-stderr", "task-notification", "user-prompt-submit-hook",
            "environment_context", "user_instructions", "INSTRUCTIONS", "permissions instructions",
            "turn_aborted", "collaboration_mode", "skills_instructions", "multi_agent_role")
INTERRUPTED = re.compile(r"^\[Request interrupted by user[^\]]*\]\s*$", re.M)


# ---------- small helpers ----------

def _epoch_text(value):
    """`YYYY-MM-DD HH:MM:SS` local time (neoxider's `now()`) -> epoch, else None."""
    try:
        return time.mktime(time.strptime(value, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return None


def _epoch_iso(value):
    """ISO 8601 with `Z` or an offset (Claude/Codex record timestamps) -> epoch, else None."""
    match = re.match(r"^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", str(value or "").strip())
    if not match:
        return None
    try:
        moment = datetime.strptime(match.group(1) + " " + match.group(2), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    zone = match.group(4) or "Z"
    if zone == "Z":
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        moment = moment.replace(tzinfo=timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))))
    fraction = float("0." + match.group(3)) if match.group(3) else 0.0
    return moment.timestamp() + fraction


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _read(path):
    """Whole text file with CRLF folded to LF (prompts typed on Windows), or None."""
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as source:
            return source.read()
    except OSError:
        return None


def _mtime(path):
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def _local(epoch, pattern):
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch).strftime(pattern)
    except (OverflowError, OSError, ValueError):
        return None


def _iso(epoch):
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _unescape(lines):
    """Undo the marker escape the log writer applies to prompt and answer text."""
    return [MARK if line == MARK + " " else line for line in lines]


_NAME_SENTINEL = "NEOXIDERNAMETOKEN"
_suffix_patterns_cache = None


def _suffix_patterns():
    """Exact generated-suffix patterns (anchored at end), built from the literal generators.

    Current forms come from calling lifecycle.progress/scratch_note with a sentinel task
    name, replaced by a name token; old forms are the pre-wave literal wording with the
    same token. Nothing else is ever stripped (AUDIT_R2 N11: a broad bracket regex once
    ate human text like "Read the brief [.neoxider_agents/briefs/t1.md] first.").
    """
    global _suffix_patterns_cache
    if _suffix_patterns_cache is not None:
        return _suffix_patterns_cache
    from .lifecycle import legacy_scratch_note, prior_scratch_note, progress, scratch_note
    name = _NAME_SENTINEL
    old_resume = ("\n\n[Progress] Keep PROGRESS.%s.md current as you continue "
                  "(summary, checklist, log, conclusions)." % name)
    old_protocol = ("\n\n[Progress protocol] Maintain a Markdown checkpoint file named EXACTLY PROGRESS.%s.md "
                    "in the working directory — one file PER TASK, never a shared PROGRESS.md. "
                    "If it already exists, READ IT FIRST and continue where it left off — do not redo finished steps. "
                    "Sections: 1. Summary (TL;DR) — goal, status, conclusion. 2. Checklist — [x]/[ ]/[~]. "
                    "3. Log — meaningful steps, outcomes, findings. 4. Conclusions / next steps. "
                    "Update BEFORE and AFTER each significant step. Keep it concise. Do NOT git commit." % name)
    templates = [progress(name), progress(name, True), scratch_note(name), prior_scratch_note(name), legacy_scratch_note(name),
                 old_protocol, old_resume]
    patterns = []
    for template in templates:
        body = template.lstrip("\n")
        pattern = re.escape(body).replace(re.escape(name), r"[A-Za-z0-9._-]+")
        patterns.append(re.compile(r"\n*" + pattern + r"\Z"))
    _suffix_patterns_cache = patterns
    return patterns


def strip_neoxider_suffix(text):
    """Remove ONLY the exact suffixes neoxider appends to a launch prompt, anchored at the end.

    Loop until stable because they are appended in a fixed order (progress, style,
    workspace note) but any subset may be present. Mid-text mentions of PROGRESS files,
    .neoxider_agents paths or bracketed tokens are the human's words and stay.
    """
    from .lifecycle import TERSE
    patterns = _suffix_patterns()
    while True:
        before = text
        if text.endswith(TERSE):
            text = text[:-len(TERSE)]
        for pattern in patterns:
            text = pattern.sub("", text)
        if text == before:
            break
    return text


def strip_injected(text):
    """Keep only the human's words: drop harness wrappers, render slash commands as `/name args`."""
    text = str(text or "")
    for tag in INJECTED:
        text = re.sub(r"<%s(?:\s[^>]*)?>.*?</%s>" % (re.escape(tag), re.escape(tag)), "", text, flags=re.S)
    command = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if command:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        rest = re.sub(r"<command-(name|message|args)>.*?</command-\1>", "", text, flags=re.S).strip()
        name = command.group(1).strip()
        line = (name if name.startswith("/") else "/" + name) + (" " + args.group(1).strip() if args and args.group(1).strip() else "")
        text = line + ("\n\n" + rest if rest else "")
    text = re.sub(r"<bash-input>(.*?)</bash-input>", lambda match: "! " + match.group(1).strip(), text, flags=re.S)
    text = INTERRUPTED.sub("", text)
    # Codex prefixes AGENTS.md with a heading and wraps desktop mentions around the request.
    text = re.sub(r"^# AGENTS\.md instructions[^\n]*\n?", "", text.lstrip())
    if text.startswith("# Files mentioned by the user") and "## My request for Codex:" in text:
        text = text.split("## My request for Codex:", 1)[1]
    return text.strip()


def _add_assistant(items, text, at):
    """Consecutive assistant texts of one turn (tool calls dropped between them) form one message."""
    text = text.strip()
    if not text:
        return
    if items and items[-1]["role"] == "assistant":
        items[-1]["text"] += "\n\n" + text
        items[-1]["at"] = at if at is not None else items[-1]["at"]
    else:
        items.append(dict(role="assistant", at=at, text=text))


# ---------- neoxider tasks ----------

def parse_log(text):
    """Split a raw task log into (fragment, sections). The fragment precedes the first header."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    fragment, sections, current = [], [], None
    for line in lines:
        match = HEADER.match(line)
        if match:
            current = dict(kind=match.group(1), at=_epoch_text(match.group(2)), detail=match.group(3), lines=[])
            sections.append(current)
        elif current is None:
            fragment.append(line)
        else:
            current["lines"].append(line)
    for section in sections:
        body = section.pop("lines")
        if body and body[0] in ("> PROMPT:", "> ANSWER:"):
            section["run"] = body[0] == "> PROMPT:"
            body = body[1:]
        else:
            section["run"] = section["kind"] == "run"
        marks = [index for index, line in enumerate(body) if line == MARK]
        end = marks[0] if marks else len(body)
        section["prompt"] = "\n".join(_unescape(body[:end]))
        section["answer"] = _answer(body[marks[-1] + 1:]) if len(marks) > 1 else None
    return fragment, sections


def _answer(lines):
    text = "\n".join(line for line in _unescape(lines) if not line.startswith("[agent-activity] "))
    return text.strip("\n") if text.strip() else None


def fragment_answer(lines):
    """Answer at the end of a trimmed log's leading fragment, when it is clearly one."""
    marks = [index for index, line in enumerate(lines) if line == MARK]
    if not marks:
        return None
    after = lines[marks[-1] + 1:]
    # One marker followed by provider stream is the prompt marker of a turn with no answer yet.
    if len(marks) == 1 and any(STREAM.match(line) for line in after):
        return None
    return _answer(after)


def split_messages(prompt, name):
    """`Message #N:` blocks of a follow-up turn -> [(N, text)]."""
    from .lifecycle import progress
    suffix = progress(name, True)
    if prompt.endswith(suffix):
        prompt = prompt[:-len(suffix)]
    found = list(MESSAGE.finditer(prompt))
    result = []
    for index, match in enumerate(found):
        stop = found[index + 1].start() if index + 1 < len(found) else len(prompt)
        result.append((int(match.group(1)), prompt[match.end():stop].strip("\n")))
    return result


def receipt_rows(store, name):
    """Latest durable receipt snapshot per message sequence; a torn final line is ignored."""
    latest = {}
    text = _read(store.path(name, ".receipts.jsonl")) or ""
    lines = text.split("\n")
    if not text.endswith("\n"):
        lines.pop()  # a snapshot counts only once its line is complete
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or not isinstance(row.get("sequence"), int):
            continue
        old = latest.get(row["sequence"])
        if old is None or (row.get("rev") or 0, row.get("updated_epoch") or 0) >= (old.get("rev") or 0, old.get("updated_epoch") or 0):
            latest[row["sequence"]] = row
    return latest


def history_rows(store, name):
    rows = []
    for line in (_read(store.path(name, ".history.jsonl")) or "").split("\n"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def end_epochs(store, name):
    """When turns ended, from the compact activity journal's `end` rows (sorted)."""
    result = []
    for line in (_read(store.path(name, ".activity.jsonl")) or "").split("\n"):
        if '"end"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == "end" and _number(row.get("recorded_at")):
            result.append(float(row["recorded_at"]))
    return sorted(result)


def delivery_state(row, queued_file):
    """Receipt vocabulary: delivered, acknowledged, queued, attempting, unknown; "" = not accepted."""
    if row is None:
        return "queued" if queued_file else ""
    if row.get("state") in ("rolled_back", "intent"):
        return "queued" if queued_file and row.get("state") == "intent" else ""
    if row.get("state") == "acknowledged":
        return "acknowledged"
    status = row.get("delivery_status")
    return {"delivered": "delivered", "pending": "queued", "attempting": "attempting", "unknown": "unknown"}.get(status, status or "queued")


def find_task(store, ref):
    """Exact task name, else the task whose recorded session id is REF; never prunes."""
    try:
        name = valid_name(ref)
    except ValueError:
        name = ""
    if name and any(store.path(name, suffix).is_file() for suffix in (".meta", ".log", ".original.prompt", ".answer")):
        return name
    try:
        with os.scandir(str(store.root)) as entries:
            for entry in entries:
                if entry.name.endswith(".meta") and entry.is_file() and read_meta(entry.path).get("session") == ref:
                    return entry.name[:-5]
    except OSError:
        pass
    raise ValueError("no such task '%s' in %s; list tasks with neoxider list, or use --session PATH_OR_ID for a Claude Code/Codex session"
                     % (ref, store.root))


def task_transcript(store, ref):
    from .lifecycle import effective
    name = find_task(store, ref)
    meta = read_meta(store.path(name, ".meta"))
    notes = []
    receipts = receipt_rows(store, name)
    history = history_rows(store, name)
    inbox = {}
    for path in store.inbox(name):
        if path.stem.isdigit():
            inbox[int(path.stem)] = path
    sent_at = {row.get("sequence"): _number(row.get("at_epoch")) for row in history if row.get("kind") == "send"}
    run_at = [_number(row.get("at_epoch")) for row in history if row.get("kind") in ("run", "restart")]
    run_at = [epoch for epoch in run_at if epoch]
    original = _read(store.path(name, ".original.prompt"))
    if original is None and meta.get("original_prompt"):
        original = _read(meta["original_prompt"])
    log_path = store.path(name, ".log")
    log = _read(log_path)
    fragment, sections = parse_log(log) if log else ([], [])
    ends = end_epochs(store, name)
    state = effective(store, name, meta) if meta else "unknown"

    def finished():
        if state not in ("running", "idle"):
            return _number(meta.get("finished_epoch")) or _mtime(store.path(name, ".answer"))
        return _mtime(store.path(name, ".answer"))

    def answered_at(index):
        start = sections[index]["at"]
        following = sections[index + 1]["at"] if index + 1 < len(sections) else None
        if start is not None:
            position = bisect_left(ends, start)
            if position < len(ends) and (following is None or ends[position] < following):
                return ends[position]
        if following is not None:
            return following
        return finished() or start

    def message_at(sequence, fallback):
        row = receipts.get(sequence) or {}
        return _number(row.get("queued_epoch")) or _number(row.get("intent_epoch")) or sent_at.get(sequence) or fallback

    items, seen = [], set()
    if log is None:
        if store.path(name, ".meta").is_file() and (receipts or original is not None):
            notes.append("raw log is gone (pruned after AGENT_LOG_TTL_HOURS, default 24 h): only the prompt, "
                         "follow-up delivery records, queued text and the final answer remain")
    elif (sections and not sections[0]["run"]) or (not sections and any(line.strip() for line in fragment)):
        notes.append("raw log starts at a later turn (trimmed by AGENT_LOG_MAX_BYTES, or pruned and resumed): "
                     "earlier answers are not available")
        answer = fragment_answer(fragment)
        if answer:
            before = [epoch for epoch in ends if sections and sections[0]["at"] is not None and epoch < sections[0]["at"]]
            # Answers the newest follow-up the log no longer shows; those are inserted before it.
            items.append(dict(role="assistant", at=before[-1] if before else None, text=answer, fragment=True))
    for index, section in enumerate(sections):
        if section["run"]:
            text = original if original is not None else strip_neoxider_suffix(section["prompt"])
            text = text.strip("\n")
            previous = items[-1] if items else None
            # A retried launch turn repeats the same prompt; one copy is the conversation.
            if not (previous and previous["role"] == "user" and previous["text"] == text):
                items.append(dict(role="user", at=section["at"], text=text, state="original"))
        else:
            for sequence, text in split_messages(section["prompt"], name):
                if sequence in seen:
                    continue
                seen.add(sequence)
                status = delivery_state(receipts.get(sequence), sequence in inbox)
                if not status:
                    status = "delivered" if any(other["answer"] for other in sections[index:]) else "attempted"
                items.append(dict(role="user", at=message_at(sequence, section["at"]), text=text,
                                  state=status, sequence=sequence))
        if section["answer"]:
            items.append(dict(role="assistant", at=answered_at(index), text=section["answer"]))
    if not any(section["run"] for section in sections) and original is not None:
        launched = run_at[0] if run_at else (_number(meta.get("task_started_epoch")) or _mtime(store.path(name, ".original.prompt")))
        items.insert(0, dict(role="user", at=launched, text=original.strip("\n"), state="original"))
    missing_later = []
    for sequence in sorted(set(receipts) | set(inbox)):
        if sequence in seen:
            continue
        status = delivery_state(receipts.get(sequence), sequence in inbox)
        if not status:
            continue
        text = (_read(inbox[sequence]) if sequence in inbox else None)
        if text is None:
            text = "[message text not retained: the raw log no longer holds this turn]"
        item = dict(role="user", at=message_at(sequence, None), text=text.strip("\n"), state=status, sequence=sequence)
        if status not in ("delivered", "acknowledged"):
            missing_later.append(item)
            continue
        later = [position for position, other in enumerate(items)
                 if other.get("fragment") or (other.get("sequence") or 0) > sequence]
        items.insert(later[0] if later else len(items), item)
    final = _read(store.path(name, ".answer"))
    if final is not None and final.strip():
        # NAME.answer is the complete copy of the newest finished turn's answer.
        replaced = False
        for item in reversed(items):
            if item["role"] == "assistant":
                if item["text"].strip() == final.strip() or final.strip().endswith(item["text"].strip()):
                    item["text"] = final.strip("\n")
                    replaced = True
                    break
        if not replaced:
            items.append(dict(role="assistant", at=finished(), text=final.strip("\n")))
    items.extend(missing_later)
    if not items:
        raise ValueError("task '%s' has no prompt, log or answer to read; check neoxider status %s" % (name, name))
    info = dict(title="neoxider task " + name, source="neoxider task %s (%s)" % (name, store.root),
                engine=meta.get("engine", ""), model=meta.get("model") or meta.get("resolved_model", ""),
                cwd=meta.get("dir", ""), session=meta.get("session", ""), state=state, notes=notes)
    return items, info


# ---------- Claude Code and Codex sessions ----------

def claude_home():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"))


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))


def glm_home():
    """GLM's own Claude config dir (providers/glm/provider.py config_dir): Claude-format transcripts."""
    if os.environ.get("AGENT_GLM_CLAUDE_CONFIG_DIR"):
        return Path(os.environ["AGENT_GLM_CLAUDE_CONFIG_DIR"])
    root = os.environ.get("AGENT_CLI_LOGS") or str(Path.home() / ".claude/agent-cli-logs")
    return Path(root) / "glm-claude-config"


def junie_home():
    return Path(os.environ.get("JUNIE_HOME") or str(Path.home() / ".junie"))


def opencode_db():
    """OpenCode's SQLite store: $OPENCODE_DB, else XDG_DATA_HOME/opencode, else ~/.local/share/opencode."""
    if os.environ.get("OPENCODE_DB"):
        return Path(os.environ["OPENCODE_DB"])
    data = os.environ.get("XDG_DATA_HOME")
    if data:
        return Path(data) / "opencode" / "opencode.db"
    return Path.home() / ".local/share/opencode/opencode.db"


# Byte-level line classes: most of a session file is tool output, images and request blobs.
# HEAD markers are tested on a line's first bytes only, so those lines are never decoded or
# scanned; a JSON key never matches message text, where its quotes are escaped. A layout
# these markers do not recognise falls through to the full parse, never to a skip.
CLAUDE_LINES = dict(
    needles=(b'"user"', b'"assistant"'), meta=(b'"custom-title"', b'"type":"summary"'),
    head=(b'"tool_use_id"', b'"isSidechain":true', b'{"type":"api-request', b'{"type":"data-flow',
          b'{"type":"file-history', b'{"type":"queue-operation', b'"content":[{"type":"tool_use"'),
    skip=(b'"toolUseResult":',))
CODEX_LINES = dict(
    needles=(b'"message"',), meta=(b'"type":"session_meta"', b'"type":"turn_context"'),
    head=(b'"type":"event_msg"', b'"type":"token_usage_record"', b'"type":"world_state"', b'"type":"reasoning"',
          b'"type":"custom_tool_call', b'"type":"function_call', b'"type":"local_shell_call"', b'"type":"additional_tools"'),
    skip=())
HEAD_BYTES = 640


def _alternation(markers):
    return re.compile(b"|".join(re.escape(marker) for marker in markers)) if markers else None


for _lines in (CLAUDE_LINES, CODEX_LINES):
    _lines.update({key + "_re": _alternation(_lines[key]) for key in ("needles", "meta", "head", "skip")})
del _lines


def classify(raw, lines):
    """"skip", "meta" (always parsed) or "message" for one raw JSONL line."""
    if lines["head_re"].search(raw, 0, HEAD_BYTES):
        return "skip"
    if lines["meta_re"].search(raw):
        return "meta"
    if not lines["needles_re"].search(raw) or (lines["skip_re"] and lines["skip_re"].search(raw)):
        return "skip"
    return "message"


def parse_line(raw):
    try:
        record = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _records(path, lines):
    """JSON objects of a JSONL session file's metadata and message lines (see CLAUDE_LINES)."""
    with Path(path).open("rb") as source:
        for raw in source:
            if classify(raw, lines) != "skip":
                record = parse_line(raw)
                if record is not None:
                    yield record


def _user_text(content):
    """Human text of a user turn; None for a tool-result turn."""
    if isinstance(content, str):
        return strip_injected(content)
    parts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("tool_result", "function_call_output", "custom_tool_call_output"):
            return None
        if kind in ("text", "input_text"):
            parts.append(strip_injected(block.get("text", "")))
        elif kind in ("image", "input_image"):
            parts.append("[image]")
        elif kind == "document":
            parts.append("[document]")
    return "\n\n".join(part for part in parts if part)


def new_info(engine):
    return dict(engine=engine, model="", cwd="", session="", title_text="")


def claude_record(record, info, seen):
    """One Claude Code record -> (role, text, epoch) when it carries human or assistant text; fills INFO."""
    kind = record.get("type")
    if kind == "custom-title":
        info["title_text"] = record.get("customTitle") or info["title_text"]
        return None
    if kind == "summary":
        info["title_text"] = info["title_text"] or record.get("summary") or ""
        return None
    if kind not in ("user", "assistant") or record.get("isSidechain"):
        return None
    info["cwd"] = record.get("cwd") or info["cwd"]
    info["session"] = record.get("sessionId") or info["session"]
    message = record.get("message") or {}
    content = message.get("content")
    at = _epoch_iso(record.get("timestamp"))
    if kind == "assistant":
        if message.get("model") == "<synthetic>":
            return None
        info["model"] = message.get("model") or info["model"]
        blocks = content if isinstance(content, list) else [dict(type="text", text=content)] if isinstance(content, str) else []
        text = "\n\n".join(block.get("text") or "" for block in blocks
                           if isinstance(block, dict) and block.get("type") == "text" and (block.get("text") or "").strip())
        key = (message.get("id"), text)
        if not text.strip() or key in seen:
            return None
        seen.add(key)
        return "assistant", text, at
    if record.get("isMeta") or record.get("isCompactSummary") or record.get("toolUseResult") is not None:
        return None
    origin = (record.get("origin") or {}).get("kind") if isinstance(record.get("origin"), dict) else None
    origin = origin or record.get("turnOrigin")
    if origin and origin != "human":
        return None  # task notifications, peer sessions, scheduled check-ins, hooks
    text = _user_text(content)
    return ("user", text, at) if text else None


def codex_record(record, info, seen=None):
    """One Codex rollout record -> (role, text, epoch) when it carries user or assistant text; fills INFO."""
    kind = record.get("type")
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if kind == "session_meta":
        info["session"] = payload.get("id") or payload.get("session_id") or info["session"]
        info["cwd"] = payload.get("cwd") or info["cwd"]
        return None
    if kind == "turn_context":
        info["model"] = payload.get("model") or info["model"]
        info["cwd"] = payload.get("cwd") or info["cwd"]
        return None
    if kind == "message" and "role" in record:
        payload = record  # early rollouts stored response items unwrapped
    elif kind != "response_item" or payload.get("type") != "message":
        return None
    at = _epoch_iso(record.get("timestamp"))
    content = payload.get("content") or []
    if payload.get("role") == "assistant":
        text = "\n\n".join(block.get("text") or "" for block in content
                           if isinstance(block, dict) and block.get("type") in ("output_text", "text"))
        return ("assistant", text, at) if text.strip() else None
    if payload.get("role") == "user":
        text = _user_text(content)
        text = strip_neoxider_suffix(text).strip() if text else ""
        return ("user", text, at) if text else None
    return None


def reader(engine):
    """(line classes, record extractor) for a session engine."""
    return (CODEX_LINES, codex_record) if engine == "codex" else (CLAUDE_LINES, claude_record)


def session_messages(path, engine, info):
    """(role, text, epoch) pieces of a Claude/Codex session in file order; INFO is filled as read."""
    lines, extract = reader(engine)
    seen = set()
    for record in _records(path, lines):
        piece = extract(record, info, seen)
        if piece:
            yield piece


def _session_items(path, engine):
    info = new_info(engine)
    items = []
    for role, text, at in session_messages(path, engine, info):
        if role == "assistant":
            _add_assistant(items, text, at)
        else:
            items.append(dict(role="user", at=at, text=text))
    return items, info


def claude_transcript(path):
    return _session_items(path, "claude")


def codex_transcript(path):
    return _session_items(path, "codex")


def sniff(path):
    """Which harness wrote PATH, from its first records."""
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as source:
            for index, line in enumerate(source):
                if index >= 40:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") in ("session_meta", "response_item", "turn_context", "event_msg"):
                    return "codex"
                if "sessionId" in record or record.get("type") in ("summary", "custom-title"):
                    return "claude"
    except OSError:
        pass
    resolved = str(Path(path).resolve()).lower()
    if Path(path).name == "opencode.db":
        return "opencode"
    if resolved.startswith(str(codex_home().resolve()).lower()):
        return "codex"
    if resolved.startswith(str(claude_home().resolve()).lower()):
        return "claude"
    if resolved.startswith(str(glm_home().resolve()).lower()):
        return "claude"
    if resolved.startswith(str(junie_home().resolve()).lower()):
        return "junie"
    raise ValueError("cannot tell which CLI wrote %s; add -e claude, codex or opencode" % path)


def _codex_files():
    for folder in (codex_home() / "sessions", codex_home() / "archived_sessions"):
        if folder.is_dir():
            for path in folder.rglob("rollout-*.jsonl"):
                yield path


def _first_id(path):
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as source:
            record = json.loads(source.readline())
    except (OSError, ValueError):
        return ""
    payload = record.get("payload") if isinstance(record, dict) and isinstance(record.get("payload"), dict) else record
    return str(payload.get("id") or payload.get("session_id") or "") if isinstance(payload, dict) else ""


def find_session(ref, engine=""):
    """A session file path, or the Claude/Codex session whose id (or unique id prefix) is REF."""
    from .state import native_path
    path = Path(os.path.expanduser(native_path(ref)))
    if path.is_file():
        return path, engine or sniff(path)
    if not REF.match(ref):
        raise ValueError("--session '%s' is neither a file nor a session id; pass the .jsonl path or its id" % ref)
    if engine == "junie":
        raise ValueError("junie sessions have no readable user/assistant conversation format "
                         "(events.jsonl holds tool/status blocks only; state.json is a private serialized blob)")
    found = []
    if engine in ("", "claude", "glm"):
        for projects in (claude_home() / "projects", glm_home() / "projects"):
            if projects.is_dir():
                found += [(match, "claude") for match in projects.glob("*/%s*.jsonl" % ref)]
    if engine in ("", "codex"):
        codex = [match for match in _codex_files() if ref in match.name]
        if not codex and engine == "codex" or not codex and not found:
            codex = [match for match in _codex_files() if _first_id(match) == ref]
        found += [(match, "codex") for match in codex]
    exact = [(match, kind) for match, kind in found if match.stem == ref or match.stem.endswith("-" + ref)]
    found = exact or found
    if len(found) == 1:
        return found[0]
    if not found and engine in ("", "opencode"):
        db = opencode_db()
        if db.is_file() and _opencode_session_id(db, ref):
            return db, "opencode"
    if not found:
        where = {"claude": str(claude_home() / "projects"), "codex": str(codex_home() / "sessions"),
                 "glm": str(glm_home() / "projects"), "opencode": str(opencode_db())}
        places = " or ".join(where[kind] for kind in ([engine] if engine else ["claude", "codex", "opencode"]))
        raise ValueError("no session matches '%s' under %s; pass the .jsonl path instead" % (ref, places))
    listing = ", ".join(str(match) for match, _ in found[:5])
    raise ValueError("--session '%s' matches %d files (%s); use a longer id or the path" % (ref, len(found), listing))


def _opencode_connect(db):
    import sqlite3
    uri = "file:%s?mode=ro" % Path(db).resolve().as_posix()
    return sqlite3.connect(uri, uri=True, timeout=5)


def _opencode_session_id(db, ref):
    """The full session id REF names in DB (exact, or a unique prefix), or "" when none/ambiguous."""
    try:
        connection = _opencode_connect(db)
        try:
            rows = connection.execute(
                "select id from session where id = ? or id like ? limit 3", (ref, ref + "%")).fetchall()
        except sqlite3.Error:
            return ""
    except Exception:
        return ""
    finally:
        try:
            connection.close()
        except Exception:
            pass
    exact = [row[0] for row in rows if row[0] == ref]
    if exact:
        return exact[0]
    return rows[0][0] if len(rows) == 1 else ""


def opencode_items(ref, db=None):
    """(items, info) of an OpenCode session read straight from its SQLite store, no server needed.

    OPENCODE_DB (or $XDG_DATA_HOME/opencode/opencode.db) holds session/message/part rows;
    text parts are the conversation, reasoning/tool parts are dropped and synthetic
    (injected-context) parts are skipped.
    """
    import sqlite3
    path = Path(db or opencode_db())
    if not path.is_file():
        raise ValueError("opencode: no database at %s; set OPENCODE_DB to opencode.db" % path)
    if str(ref).endswith(".db"):
        raise ValueError("opencode: pass a session id (ses_...), not the database path; "
                         "set OPENCODE_DB=%s" % path)
    try:
        connection = _opencode_connect(path)
    except sqlite3.Error as error:
        raise ValueError("opencode: cannot open %s read-only: %s" % (path, error))
    try:
        rows = connection.execute("select id from session where id = ? or id like ? limit 3",
                                  (ref, ref + "%")).fetchall()
        exact = [row[0] for row in rows if row[0] == ref]
        session_id = exact[0] if exact else (rows[0][0] if len(rows) == 1 else "")
        if not session_id:
            raise ValueError("opencode: no unique session matches '%s' in %s" % (ref, path))
        row = connection.execute("select directory, title, model, agent from session where id = ?",
                                 (session_id,)).fetchone()
        directory, title, model_raw, agent = (row or ("", "", "", ""))[:4]
        model = ""
        try:
            parsed = json.loads(model_raw or "{}")
            model = parsed.get("id") or parsed.get("modelID") or "" if isinstance(parsed, dict) else str(parsed)
        except (ValueError, TypeError):
            model = str(model_raw or "")
        items = []
        messages = connection.execute(
            "select id, data, time_created from message where session_id = ? order by time_created, id",
            (session_id,)).fetchall()
        for message_id, data_raw, created in messages:
            try:
                data = json.loads(data_raw or "{}")
            except (ValueError, TypeError):
                continue
            role = data.get("role")
            if role not in ("user", "assistant"):
                continue
            texts = []
            for (part_raw,) in connection.execute(
                    "select data from part where message_id = ? order by time_created, id",
                    (message_id,)).fetchall():
                try:
                    part = json.loads(part_raw or "{}")
                except (ValueError, TypeError):
                    continue
                if part.get("type") != "text" or part.get("synthetic"):
                    continue
                text = part.get("text") or ""
                texts.append(strip_injected(text) if role == "user" else text.strip())
            text = "\n\n".join(part for part in texts if part).strip()
            if not text:
                continue
            at = created / 1000.0 if isinstance(created, (int, float)) and created else None
            if role == "assistant":
                _add_assistant(items, text, at)
            else:
                items.append(dict(role="user", at=at, text=text))
        todos = []
        try:
            todos = [row[0] for row in connection.execute(
                "select content from todo where session_id = ? and status not in ('completed', 'done', 'cancelled') "
                "order by position, time_created", (session_id,)).fetchall()]
        except sqlite3.Error:
            todos = []
    finally:
        connection.close()
    info = dict(engine="opencode", model=model, cwd=directory or "", session=session_id,
                title_text=title or "", todos=todos, agent=agent or "")
    return items, info


def junie_transcript(path):
    """Junie sessions: no readable conversation (see find_session); fail loudly instead of inventing text."""
    raise ValueError("junie session %s has no readable user/assistant conversation: events.jsonl holds "
                     "tool/status blocks only and state.json is a private serialized blob" % path)


def session_transcript(ref, engine=""):
    if engine == "opencode":
        items, info = opencode_items(ref)
        title = "opencode session %s" % (info.get("session") or ref)
        if info.get("title_text"):
            title += " (%s)" % info["title_text"]
        info.update(title=title, source=str(opencode_db()), state="", notes=[])
        return items, info
    path, engine = find_session(ref, engine)
    if engine == "opencode":
        items, info = opencode_items(ref)
        title = "opencode session %s" % (info.get("session") or ref)
        if info.get("title_text"):
            title += " (%s)" % info["title_text"]
        info.update(title=title, source=str(path), state="", notes=[])
        return items, info
    if engine == "junie":
        items, info = junie_transcript(path), None
    try:
        items, info = (codex_transcript if engine == "codex" else claude_transcript)(path)
    except OSError as error:
        raise ValueError("cannot read %s: %s" % (path, error))
    title = "%s session %s" % (engine, info.get("session") or path.stem)
    if info.get("title_text"):
        title += " (%s)" % info["title_text"]
    info.update(title=title, source=str(path), state="", notes=[])
    return items, info


# ---------- rendering ----------

def clip(text, limit):
    if not limit or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n\n[... truncated: %d of %d characters shown]" % (limit, len(text))


def render_markdown(items, info, total, role, limit):
    lines = ["# Transcript: " + info["title"], "", "- Source: " + info["source"]]
    facts = [("Engine", info.get("engine")), ("Model", info.get("model")), ("State", info.get("state"))]
    joined = " · ".join("%s: %s" % (label, value) for label, value in facts if value)
    if joined:
        lines.append("- " + joined)
    if info.get("cwd"):
        lines.append("- Cwd: " + info["cwd"])
    if info.get("session") and info["session"] not in info["title"]:
        lines.append("- Session: " + info["session"])
    lines.append("- Messages: %d shown of %d%s" % (len(items), total, "" if role == "all" else " (%s only)" % role))
    lines += ["- Note: " + note for note in info.get("notes", [])]
    for item in items:
        head = "### %s · %s" % (item["role"], _local(item.get("at"), "%Y-%m-%d %H:%M") or "time unknown")
        if item.get("state"):
            head += " · " + ("#%s " % item["sequence"] if item.get("sequence") else "") + item["state"]
        lines += ["", head, "", clip(item["text"], limit).rstrip()]
    return "\n".join(lines) + "\n"


def render_json(items, limit):
    rows = []
    for item in items:
        row = dict(role=item["role"], at=_iso(item.get("at")), text=clip(item["text"], limit))
        for key in ("state", "sequence"):
            if item.get(key) is not None and item.get(key) != "":
                row[key] = item[key]
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"


def command(opts, args):
    from .cli import integer
    count = integer(opts.get("count"), "transcript: -n", 30)
    limit = integer(opts.get("max_chars"), "transcript: --max-chars", 0)
    role = opts.get("role", "all")
    if role not in ROLES:
        raise ValueError("transcript: --role must be all, user or assistant")
    if opts.get("--md") and opts.get("--json"):
        raise ValueError("transcript: choose --md or --json, not both")
    engine = opts.get("engine", "")
    if engine not in ("", "claude", "codex", "glm", "opencode", "junie"):
        raise ValueError("transcript: -e must be claude, codex, glm or opencode (a neoxider task reads its own engine)")
    session = opts.get("session")
    if session:
        if args:
            raise ValueError("transcript: use NAME or --session PATH_OR_ID, not both")
        items, info = session_transcript(session, engine)
    else:
        if len(args) != 1:
            raise ValueError("transcript: needs one task NAME, or --session PATH_OR_ID for a Claude Code/Codex session")
        if engine:
            raise ValueError("transcript: -e applies to --session only; a task reads its own engine")
        from .state import Store
        items, info = task_transcript(Store(), args[0])
    if role != "all":
        items = [item for item in items if item["role"] == role]
    total = len(items)
    if count:
        items = items[-count:]
    body = render_json(items, limit) if opts.get("--json") else render_markdown(items, info, total, role, limit)
    if opts.get("out"):
        from .state import native_path
        target = Path(native_path(opts["out"]))
        try:
            with target.open("w", encoding="utf-8", newline="\n") as out:
                out.write(body)
        except OSError as error:
            raise ValueError("transcript: cannot write --out %s: %s" % (target, error))
        print("[neoxider] transcript: %d of %d message(s) written to %s" % (len(items), total, target))
        return 0
    sys.stdout.write(body)
    return 0
