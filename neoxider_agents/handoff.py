"""`neoxider handoff`: budgeted continuation file from a task or native session, launched as a new tracked run.

Contract C5 (wave-nxa1/CONTRACTS.md) + AUDIT section 6. The handoff file lives in
`<dir>/.neoxider_agents/handoff/<src>--<new>.md` (C4 `handoff_dir`, with a local fallback
helper of the same name when `workspace.py` is not present) plus a `.json` sidecar.
Exit codes: 0 success, 2 refused live source without --stop-source, 1 other errors
(ValueError raised to cli.main, which prints one line and returns 1).
"""
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import transcript as tx
from .state import atomic_write, native_path, read_meta, valid_name

ROOT = Path(__file__).resolve().parent.parent
LIVE = ("running", "idle", "orphaned")
OBJECTIVE_CAP = 4000
INBOX_CAP = 4000
FILES_CAP = 100
LAUNCH_PROMPT_CAP = 1500


def handoff_dir(directory):
    """C4 helper when present; local fallback of the same name otherwise."""
    try:
        from .workspace import handoff_dir as workspace_handoff_dir
        return Path(workspace_handoff_dir(directory))
    except ImportError:
        return Path(native_path(str(directory))) / ".neoxider_agents" / "handoff"


def helper_source():
    try:
        import neoxider_agents.workspace  # noqa: F401
        return "workspace.handoff_dir"
    except ImportError:
        return "local fallback handoff_dir() in handoff.py (workspace.py absent)"


KNOWN_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def _provider_efforts(engine):
    try:
        from .providers import provider_info
        listed = (provider_info().get(engine) or {}).get("efforts") or []
    except Exception:
        return ()
    return tuple(str(item).lower() for item in listed if item)


def parse_to(value, opts):
    """--to ENGINE[/MODEL[/EFFORT]]; -e/-m/-f aliases fill anything --to leaves empty.

    Model ids may contain slashes (e.g. opencode/openrouter/meta/muse-ember-1.1:free/max):
    engine is the first segment, effort is the LAST segment only when it is a known
    effort word (base set plus the target provider descriptor's efforts), and the
    model is everything between, joined with "/".
    """
    engine = model = effort = ""
    if value:
        parts = str(value).split("/")
        engine = parts[0] or ""
        if len(parts) >= 3 and parts[-1].lower() in KNOWN_EFFORTS + _provider_efforts(engine):
            effort = parts[-1]
            model = "/".join(parts[1:-1])
        elif len(parts) > 1:
            model = "/".join(parts[1:])
    engine = engine or opts.get("engine") or ""
    model = model or opts.get("model") or ""
    effort = effort or opts.get("effort") or ""
    if not engine:
        raise ValueError("handoff: --to ENGINE[/MODEL[/EFFORT]] is required (or -e ENGINE)")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", engine):
        raise ValueError("handoff: invalid engine '%s'" % engine)
    return engine, model, effort


def sanitize(label, fallback="session"):
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(label or "")).strip("-._") or fallback
    return text[:80].rstrip("-._") or fallback


def clip_marker(text, cap):
    if cap <= 0:
        return ""
    if len(text) <= cap:
        return text
    marker = "\n\n[... clipped]"
    if cap <= len(marker):
        return text[:cap]
    return text[:cap - len(marker)].rstrip() + marker


def clean_items(items):
    """User: strip neoxider suffixes + injected wrappers. Assistant: drop activity/stream noise lines."""
    result = []
    for item in items or []:
        role = item.get("role") if isinstance(item, dict) else None
        text = ""
        if isinstance(item, dict):
            text = item.get("text") or ""
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            role, text = item[0], item[1]
        if role not in ("user", "assistant") or not str(text).strip():
            continue
        if role == "user":
            text = tx.strip_injected(tx.strip_neoxider_suffix(str(text)))
        else:
            lines = [line for line in str(text).splitlines()
                     if not line.startswith("[agent-activity] ") and not tx.STREAM.match(line)]
            text = "\n".join(lines).strip()
        if text.strip():
            result.append(dict(role=role, text=text.strip()))
    return result


def dialog_items(store, name):
    """C1 dialog journal (`<state>/<name>.dialog.jsonl`): user/assistant records only.

    Pre-upgrade journals start at a resumed send, not the launch: when the first
    journal user record's source is not "run" (or there is none), prepend the
    earlier conversation from the raw-log transcript, dropping transcript
    trailing duplicates of the journal's first user/assistant at the seam."""
    path = store.path(name, ".dialog.jsonl")
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    rows, items = [], []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        rows.append(row)
        if row.get("kind") not in ("user", "assistant"):
            continue
        text = row.get("text") or ""
        if str(text).strip():
            items.append(dict(role=row["kind"], text=str(text)))
    first_user_row = next((row for row in rows if row.get("kind") == "user"), None)
    if first_user_row is not None and first_user_row.get("source") == "run":
        return items
    try:
        transcript_items, _info = tx.task_transcript(store, name)
    except Exception:
        return items
    pre = []
    for item in transcript_items or []:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        text = item.get("text") or ""
        if str(text).strip():
            pre.append(dict(role=item["role"], text=str(text), sequence=item.get("sequence")))
    # WHY: the raw log keeps receiving the journaled turns, so the transcript also contains them.
    # Cut it at the journal's first user message (by inbox sequence, else by text) and drop the rest.
    first_sequence = first_user_row.get("sequence") if first_user_row is not None else None
    first_text = str((first_user_row or {}).get("text") or "").strip()
    cut = None
    for index, item in enumerate(pre):
        if item["role"] != "user":
            continue
        if type(first_sequence) is int and type(item.get("sequence")) is int:
            if item["sequence"] == first_sequence:
                cut = index
        elif first_text and item["text"].strip() == first_text:
            cut = index
    if cut is not None:
        pre = pre[:cut]
    return [dict(role=item["role"], text=item["text"]) for item in pre] + items


TODO_PATTERNS = (
    re.compile(r'"content"\s*:\s*"((?:[^"\\]|\\.){1,300})"'),
    re.compile(r'"step"\s*:\s*"((?:[^"\\]|\\.){1,300})"'),
    re.compile(r'"text"\s*:\s*"((?:[^"\\]|\\.){1,300})"'),
)


def _unescape_json_string(value):
    try:
        return json.loads('"%s"' % value)
    except ValueError:
        return value


def open_todos(raw):
    """Open todos from the LAST TodoWrite/update_plan mention in raw log text, else []."""
    if not raw:
        return []
    positions = [match.start() for match in re.finditer(r"TodoWrite|update_plan", raw)]
    if not positions:
        return []
    tail = raw[positions[-1]:positions[-1] + 16000]
    found = []
    for line in tail.splitlines():
        match = re.match(r"\s*[-*]\s*\[([ xX~>\-])\]\s*(.+)$", line)
        if match and match.group(1) not in ("x", "X"):
            found.append(match.group(2).strip())
    if not found:
        for pattern in TODO_PATTERNS:
            for match in pattern.finditer(tail):
                start = tail.rfind("{", 0, match.start())
                end = tail.find("}", match.end())
                segment = tail[start if start >= 0 else match.start():end if end >= 0 else match.end()]
                if re.search(r'"status"\s*:\s*"(completed|done|cancelled)"', segment):
                    continue
                found.append(_unescape_json_string(match.group(1)).strip())
            if found:
                break
    result, seen = [], set()
    for text in found:
        text = text.strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text[:200])
        if len(result) >= 20:
            break
    return result


def git_info(directory):
    info = dict(branch="unknown", head="unknown", dirty=0, repository=False)
    if not directory or not Path(directory).is_dir():
        return info

    def run(*args):
        try:
            done = subprocess.run(["git", "-C", str(directory)] + list(args),
                                  capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    branch = run("rev-parse", "--abbrev-ref", "HEAD")
    head = run("rev-parse", "--short", "HEAD")
    if branch or head:
        info.update(branch=branch or "unknown", head=head or "unknown", repository=True)
    status = run("status", "--porcelain")
    info["dirty"] = len([line for line in status.splitlines() if line.strip()]) if status else 0
    return info


def git_status_names(directory):
    try:
        done = subprocess.run(["git", "-C", str(directory), "status", "--porcelain"],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if done.returncode != 0:
        return []
    names = []
    for line in done.stdout.splitlines():
        name = line[3:].strip() if len(line) > 3 else line.strip()
        if " -> " in name:
            name = name.split(" -> ", 1)[1].strip().strip('"')
        if name:
            names.append(name.strip('"'))
    return names


def task_files_changed(store, name, meta, directory):
    names = []
    try:
        from .reporting import changed_files
        names = list(changed_files(store, name, directory or ""))
    except Exception:
        names = []
    if not names and meta.get("changed_names"):
        names = [path for path in str(meta["changed_names"]).split(" | ") if path]
    return names


def inbox_texts(store, name):
    texts = []
    for path in store.inbox(name):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        texts.append(text.rstrip("\n"))
    return texts


def select_window(items, count):
    """Last `count` items, guaranteed to include the latest user requests (AUDIT_R2 N18).

    The window always covers at least the last 3 user items (or every user item when
    fewer exist) plus all trailing items after the earliest of those, so an
    assistant-heavy tail cannot push every request out of a small `-n`. The window may
    therefore exceed `count` when needed for that guarantee; the char budget still caps
    the rendered file. `count` <= 0 means all items.
    """
    items = list(items or [])
    if not items or not count or count <= 0 or len(items) <= count:
        return items
    positions = [index for index, item in enumerate(items)
                 if (item.get("role") if isinstance(item, dict) else item[0]) == "user"]
    if len(positions) >= 3:
        start = min(len(items) - count, positions[-3])
    elif positions:
        start = 0
    else:
        start = len(items) - count
    return items[start:]


def budget_conversation(items, allocation):
    """Clip the selected window into `allocation` chars.

    The latest user request and latest assistant answer stay whole; older items get
    weight-proportional caps (newer = larger), clipped harder with age. Returns
    (rendered_lines, included_count).
    """
    if not items:
        return [], 0
    last_user = max((i for i, item in enumerate(items) if item["role"] == "user"), default=-1)
    last_assistant = max((i for i, item in enumerate(items) if item["role"] == "assistant"), default=-1)
    mandatory = {last_user, last_assistant} - {-1}
    texts = {i: items[i]["text"] for i in mandatory}
    used = sum(len(text) + 24 for text in texts.values())
    older = [i for i in range(len(items)) if i not in mandatory]
    remaining = max(0, allocation - used)
    if older and remaining > 0:
        weights = {index: rank + 1 for rank, index in enumerate(older)}
        total_weight = sum(weights.values())
        for index in older:
            cap = max(0, remaining * weights[index] // total_weight)
            text = items[index]["text"]
            if len(text) <= cap:
                texts[index] = text
            elif cap >= 24:
                texts[index] = clip_marker(text, cap)
    elif older:
        for index in older:
            texts[index] = ""
    lines, included = [], 0
    for index, item in enumerate(items):
        text = texts.get(index, "")
        if not text.strip():
            continue
        included += 1
        lines += ["", "### %s" % item["role"], "", text]
    return lines, included


def build_handoff(pointer, objective, items, files, todos, inbox, git, instruction, budget):
    """Assemble within `budget` chars; pointer and instruction are never clipped."""
    objective = clip_marker(objective or "", min(OBJECTIVE_CAP, max(0, budget // 4)))
    file_lines = ["- %s" % name for name in files[:FILES_CAP]]
    if len(files) > FILES_CAP:
        file_lines.append("- ... and %d more" % (len(files) - FILES_CAP))
    todo_lines = ["- %s" % text for text in todos] if todos else ["unknown, see pointers"]
    inbox_block = "\n\n".join(inbox)
    inbox_block = clip_marker(inbox_block, INBOX_CAP) if inbox_block else ""
    sections = {
        "files": "\n".join(file_lines) if file_lines else "none recorded",
        "todos": "\n".join(todo_lines),
        "inbox": inbox_block if inbox_block else "none",
        "git": "branch: %s\nHEAD: %s\ndirty files: %d%s" % (
            git["branch"], git["head"], git["dirty"],
            "" if git.get("repository") else " (not a git repository)"),
    }
    skeleton = [pointer, "## Objective", objective, "## Conversation", "",
                "## Files changed", sections["files"], "", "## Open todos", sections["todos"], "",
                "## Undelivered inbox", sections["inbox"], "", "## Git", sections["git"], "", instruction]
    fixed = len("\n".join(skeleton))
    conversation_lines, included = budget_conversation(items, max(0, budget - fixed))
    lines = [pointer, "", "## Objective", "", objective, "", "## Conversation"]
    lines += conversation_lines
    lines += ["", "## Files changed", "", sections["files"], "", "## Open todos", "", sections["todos"],
              "", "## Undelivered inbox", "", sections["inbox"], "", "## Git", "", sections["git"], "", instruction]
    body = "\n".join(lines) + "\n"
    if len(body) > budget:
        body = enforce_budget(body, pointer, instruction, budget)
    return body, included


def enforce_budget(body, pointer, instruction, budget):
    """Last resort: shrink middle sections with a marker; pointer/instruction stay whole."""
    head = pointer + "\n\n"
    tail = "\n" + instruction + "\n"
    room = budget - len(head) - len(tail)
    if room <= 0:
        return head + instruction + "\n"
    middle = body[len(head):len(body) - len(tail)] if body.startswith(head) else body
    if len(middle) > room:
        marker = "\n\n[... clipped to fit the handoff budget; see pointers above]"
        middle = middle[:max(0, room - len(marker))].rstrip() + marker
    return head + middle + tail


def _stop_source(store, name):
    from .lifecycle import stop
    return stop(store, name, by="handoff", reason="handoff --stop-source")


def _launch_run(store, new_name, prompt, engine, model, effort, directory):
    """Normal tracked `run`, detached like revive: agent.py run -t NEW -e E --prompt-file F."""
    from .process import hidden_kwargs
    from .state import atomic_write as _write
    prompt_path = store.path(new_name, ".handoff.prompt")
    _write(prompt_path, prompt)
    argv = [sys.executable, str(ROOT / "agent.py"), "run", "-t", new_name, "-e", engine]
    if model:
        argv += ["-m", model]
    if effort:
        argv += ["-f", effort]
    argv += ["-C", str(directory), "--prompt-file", str(prompt_path)]
    env = dict(os.environ, AGENT_DETACHED="1")
    extra = {} if os.name == "nt" else {"start_new_session": True}
    output = open(os.devnull, "wb")
    try:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.STDOUT, env=env, close_fds=True,
                                **dict(hidden_kwargs(), **extra))
    finally:
        output.close()


def _wait_meta(store, new_name, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if read_meta(store.path(new_name, ".meta")):
            return True
        time.sleep(0.05)
    return bool(read_meta(store.path(new_name, ".meta")))


def _record_history(store, name, new_name):
    try:
        from .ux_tracking import record_history
        record_history(store, name, "handoff", by="handoff",
                       reason="to %s" % new_name, session=read_meta(store.path(name, ".meta")).get("session", ""))
    except Exception:
        pass  # recorded in the sidecar instead (below); never fail a handoff on this


def command(store, opts, args):
    from .cli import integer
    dry_run = bool(opts.get("--dry-run"))
    as_json = bool(opts.get("--json"))
    stop_source = bool(opts.get("--stop-source"))
    count = integer(opts.get("count"), "handoff: -n", 30)
    budget = integer(opts.get("budget"), "handoff: --budget", 24000)
    if budget <= 0:
        raise ValueError("handoff: --budget must be positive")
    extra = opts.get("message") or ""
    session_ref = opts.get("session")
    engine_filter = opts.get("engine") or ""
    if session_ref:
        if args:
            raise ValueError("handoff: use SOURCE or --session PATH_OR_ID, not both")
        if engine_filter not in ("", "claude", "codex", "glm", "opencode", "junie"):
            raise ValueError("handoff: --session -e must be claude, codex, glm or opencode")
    elif len(args) != 1:
        raise ValueError("handoff: needs one SOURCE task name, or --session PATH_OR_ID")
    dst_engine, dst_model, dst_effort = parse_to(opts.get("to"), opts)

    mode, src_label, meta, info = "task", "", {}, {}
    items, objective, raw, inbox = [], "", "", []
    journal = None
    src_engine, src_model, src_effort, src_session = "", "", "", ""
    if session_ref:
        mode = "session"
        try:
            items_raw, info = tx.session_transcript(session_ref, engine_filter)
        except (ValueError, OSError) as error:
            raise ValueError("handoff: %s" % " ".join(str(error).split()))
        items = clean_items(items_raw)
        src_engine = info.get("engine") or engine_filter or "session"
        src_model = info.get("model") or ""
        src_session = info.get("session") or str(session_ref)
        src_label = sanitize(src_session or Path(str(session_ref)).stem)
        raw = ""
        try:
            src_path = Path(str(info.get("source") or ""))
            if src_path.is_file() and src_path.suffix == ".jsonl":
                raw = src_path.read_text(encoding="utf-8", errors="replace")[-2000000:]
        except OSError:
            raw = ""
        objective = next((item["text"] for item in items if item["role"] == "user"), "")
        todos = list(info.get("todos") or []) or open_todos(raw)
        directory = opts.get("dir") or info.get("cwd") or os.getcwd()
        state = "session"
    else:
        name = tx.find_task(store, args[0])
        src_label = name
        meta = read_meta(store.path(name, ".meta"))
        from .lifecycle import effective
        state = effective(store, name, meta) if meta else "unknown"
        if state in LIVE:
            if not stop_source:
                if as_json:
                    planned = sanitize(opts.get("name") or (name + "-cont"), "handoff")
                    would_be = handoff_dir(opts.get("dir") or meta.get("dir") or os.getcwd()) / ("%s--%s.md" % (name, planned))
                    print(json.dumps({"source": name, "task": None, "handoff": str(would_be.resolve()),
                                      "chars": 0, "messages": 0, "launched": False}))
                print("handoff: task '%s' is %s; stop it first or pass --stop-source" % (name, state),
                      file=sys.stderr)
                return 2
            if as_json:
                # lifecycle.stop prints its STOPPED block on stdout; with --json stdout must
                # stay JSON-only (AUDIT_R2 N4), so send the stop chatter to stderr.
                with contextlib.redirect_stdout(sys.stderr):
                    _stop_source(store, name)
            else:
                _stop_source(store, name)
            meta = read_meta(store.path(name, ".meta"))
            state = effective(store, name, meta) if meta else state
        journal = dialog_items(store, name)
        if journal:
            items = clean_items(journal)
            info = dict(engine=meta.get("engine", ""), model=meta.get("model") or meta.get("resolved_model", ""),
                        cwd=meta.get("dir", ""), session=meta.get("session", ""), state=state)
        else:
            items_raw, info = tx.task_transcript(store, name)
            items = clean_items(items_raw)
        src_engine = meta.get("engine") or info.get("engine") or ""
        src_model = meta.get("model") or meta.get("resolved_model") or info.get("model") or ""
        src_effort = meta.get("effort") or ""
        src_session = meta.get("session") or info.get("session") or ""
        directory = opts.get("dir") or meta.get("dir") or info.get("cwd") or os.getcwd()
        original = tx._read(store.path(name, ".original.prompt"))
        if original is None and meta.get("original_prompt"):
            original = tx._read(meta["original_prompt"])
        if original:
            objective = tx.strip_injected(tx.strip_neoxider_suffix(original)).strip()
        else:
            objective = next((item["text"] for item in items if item["role"] == "user"), "")
        log_text = tx._read(store.path(name, ".log")) or ""
        todos = open_todos(log_text[-2000000:])
        inbox = inbox_texts(store, name)

    new_name = opts.get("name") or (src_label + "-cont")
    new_name = sanitize(new_name, "handoff")
    try:
        valid_name(new_name)
    except ValueError as error:
        raise ValueError("handoff: %s" % error)
    if mode == "task" and new_name == src_label:
        raise ValueError("handoff: new task name must differ from the source '%s'" % src_label)
    if read_meta(store.path(new_name, ".meta")) and new_name != src_label:
        suffix = 2
        base = new_name
        while read_meta(store.path(new_name, ".meta")):
            new_name = "%s-%d" % (base, suffix)
            suffix += 1

    git = git_info(directory)
    files = task_files_changed(store, src_label, meta, directory) if mode == "task" else git_status_names(directory)
    destination = "%s%s%s" % (dst_engine, "/" + dst_model if dst_model else "",
                              "/" + dst_effort if dst_effort else "")
    pointer_lines = [
        "# Handoff: %s -> %s (%s)" % (src_label, new_name, destination), "",
        "- Source: %s (%s)" % (src_label, mode),
        "- Source engine/model/effort: %s / %s / %s" % (src_engine or "?", src_model or "?", src_effort or "?"),
        "- Destination: %s" % destination,
        "- Working directory: %s" % directory,
    ]
    if src_session:
        pointer_lines.append("- Native session: %s" % src_session)
    if mode == "task":
        pointer_lines.append("- State dir: %s" % store.root)
        pointer_lines.append("- Read more: `neoxider transcript %s -n 0`" % src_label)
        pointer_lines.append("- Diff: `neoxider diff %s --stat`" % src_label)
        if journal is not None and mode == "task":
            pointer_lines.append("- Dialog journal: %s" % store.path(src_label, ".dialog.jsonl"))
    elif info.get("source"):
        pointer_lines.append("- Session file: %s" % info["source"])
        pointer_lines.append("- Read more: `neoxider transcript --session %s -e %s -n 0`" % (src_session, src_engine))
    pointer = "\n".join(pointer_lines)
    instruction = ("## Instruction\n\nYou are continuing this session in %s. Treat this handoff as the context; "
                   "verify the working tree (git status/diff) before acting; read the transcript or session "
                   "file only when you need a detail." % dst_engine)
    window = select_window(items, count)
    body, included = build_handoff(pointer, objective, window, files, todos, inbox, git,
                                   instruction, budget)
    out_dir = handoff_dir(directory)
    try:
        try:
            from .workspace import ensure
            ensure(directory)  # the folder gets its "*" .gitignore before the handoff file lands in it
        except ImportError:
            pass
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ValueError("handoff: cannot create %s: %s" % (out_dir, error))
    handoff_path = (out_dir / ("%s--%s.md" % (src_label, new_name))).resolve()
    try:
        atomic_write(handoff_path, body)
    except OSError as error:
        raise ValueError("handoff: cannot write %s: %s" % (handoff_path, error))

    same_engine_resumable = (mode == "task" and src_engine and src_engine == dst_engine and bool(src_session))
    if same_engine_resumable:
        # Explicit `handoff` = intent to start a new task; the hint just prices the cheaper path.
        print("hint: %s is %s with session %s; cheaper: neoxider send -m %s -f %s %s \"<continue>\""
              % (src_label, src_engine, src_session, dst_model or "<model>", dst_effort or "<effort>", src_label),
              file=sys.stderr)

    launched = False
    if not dry_run:
        launch_prompt = ("Continue the session handed off in %s. Read that file first, then continue "
                         "the work described there.%s" % (handoff_path, ("\n\n" + extra) if extra else ""))
        launch_prompt = clip_marker(launch_prompt, LAUNCH_PROMPT_CAP)
        try:
            _launch_run(store, new_name, launch_prompt, dst_engine, dst_model, dst_effort, directory)
            launched = True
        except Exception as error:
            raise ValueError("handoff: wrote %s but launching '%s' failed: %s; "
                             "launch it manually with neoxider run" % (handoff_path, new_name, error))
        if _wait_meta(store, new_name):
            try:
                store.update(new_name, handoff_from=src_label, handoff_file=str(handoff_path))
            except Exception:
                pass
        if mode == "task":
            try:
                store.update(src_label, handoff_to=new_name)
            except Exception:
                pass
            _record_history(store, src_label, new_name)

    sidecar = {
        "source": src_label, "kind": mode, "task": new_name if launched else None,
        "planned_task": new_name, "handoff": str(handoff_path), "chars": len(body),
        "messages": included, "launched": launched, "budget": budget,
        "source_engine": src_engine, "source_model": src_model, "source_effort": src_effort,
        "source_session": src_session, "destination": destination, "directory": str(directory),
        "state": info.get("state", state) if mode == "task" else state,
        "git": git, "files_changed": files[:FILES_CAP], "todos": todos,
        "inbox_count": len(inbox), "created_epoch": time.time(),
        "workspace_helper": helper_source(), "same_engine_resumable": bool(same_engine_resumable),
        "history_recorded": mode == "task" and launched,
    }
    try:
        atomic_write(handoff_path.with_suffix(".json"), json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n")
    except OSError as error:
        raise ValueError("handoff: wrote %s but not its sidecar: %s" % (handoff_path, error))

    if as_json:
        print(json.dumps({"source": src_label, "task": new_name if launched else None,
                          "handoff": str(handoff_path), "chars": len(body),
                          "messages": included, "launched": launched}))
    elif dry_run:
        print("handoff: %s (%d chars, %d messages); dry run, nothing launched" % (handoff_path, len(body), included))
    else:
        print("handoff: %s (%d chars, %d messages); launched %s (%s)" % (handoff_path, len(body), included, new_name, destination))
    return 0
