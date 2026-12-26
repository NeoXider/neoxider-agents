"""Fast task views and wait: no subprocess polling and bounded transcript reads."""
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from threading import Event
from .state import Lock, MARK, last_output, log_offset, output_chunks, tail, valid_name
from .lifecycle import effective
from .reporting import stop_block
from .providers import limit_line, parse_limit_reset

ICONS = {"running": "▶", "idle": "▷", "done": "✔", "waiting": "⏳", "error": "✖", "stalled": "⚠", "limited": "⛔", "silent": "◌", "stopped": "⏹", "orphaned": "⚠"}


def _maybe_auto_clean(store):
    maybe = getattr(store, "maybe_auto_clean", None)
    if maybe is None:
        return
    try:
        maybe()
    except Exception:
        pass


def activity_text(store, name, meta):
    # N2: last_activity heartbeat lives in NAME.live.json now.
    if hasattr(store, "meta_live"):
        meta = store.meta_live(name, meta)
    kind = meta.get("last_activity", "")
    if kind:
        return "last activity=" + kind[:160]
    from activity import summary
    latest = summary(store.path(name, ".log"))
    return "last activity=%s (%ss ago)" % (latest["kind"], latest["age_sec"]) if latest else ""


CAUSE_TAIL = 32768


def failure_cause(store, name, meta, state=None):
    """Why a settled task failed (provider failure/limit, TLS, watchdog, deliberate stop); "" otherwise.

    Meta (exit, failure_json, reason, stopped_by) decides first; only an unclassified error reads the
    bounded tail of the raw log's ENGINE output, which may already be pruned (then meta alone answers).
    """
    state = state or effective(store, name, meta)
    if state not in ("error", "limited", "silent", "stopped"):
        return ""
    if state == "stopped" and meta.get("state") == "running":
        return "launcher died (no stop record)"
    from .diagnostics import explain_failure
    text = ""
    try:
        import json
        failure = json.loads(meta.get("failure_json") or "{}")
        settled = failure.get("confidence", "explicit") == "explicit" and failure.get("category", "") not in ("", "unknown", "transport")
    except (ValueError, AttributeError):
        settled = False
    if state == "error" and not settled and meta.get("exit") not in ("124", "125"):
        text = tail(store.path(name, ".log"), CAUSE_TAIL)
        text = text[text.rfind(MARK) + len(MARK):] if MARK in text else text
    return explain_failure(dict(meta, state=state), text)


def task_list(store, limit=20):
    store.maybe_expire_chats()
    _maybe_auto_clean(store)
    rows = store.scan()
    if limit:
        rows = rows[:limit]
    print("%-2s %-24s %-8s %-9s %-13s %-6s %-6s %-8s %s" % ("", "TASK", "STATE", "ENGINE", "MODEL", "AGE", "FILES", "SESSION", "DETAIL"))
    for name, meta, stamp in rows:
        state = effective(store, name, meta)
        detail = meta.get("reason", "")
        cause = failure_cause(store, name, meta, state) if state != "limited" else ""
        if cause and cause != detail:
            detail = "cause=" + cause + ("; " + detail if detail else "")
        if state == "orphaned":
            detail = "orphaned provider alive, launcher dead; stop " + name
        if state == "limited":
            resets = parse_limit_reset(meta.get("reason", ""))
            detail = ('resets="%s"' % resets) + ("; " + detail if detail else "")
        queue = len(store.inbox(name))
        detail += ("; " if detail else "") + "%s undelivered message(s); %s" % (queue, activity_text(store, name, meta))
        print("%-2s %-24s %-8s %-9s %-13s %-6s %-6s %-8s %s" % (
            ICONS.get(state, "•"), name, state, meta.get("engine", "?"), meta.get("model", "?"),
            "%sm" % max(0, int((time.time() - stamp) / 60)), meta.get("files") or "0", meta.get("session", "")[:8], detail))
    return 0


def status(store, name):
    _maybe_auto_clean(store)
    meta = store.read(name)
    if not meta:
        raise ValueError("no such task: " + name)
    state = effective(store, name, meta)
    label = state
    if state == "idle":
        try:
            age = int((time.time() - store.path(name, ".log").stat().st_mtime) / 60)
        except OSError:
            age = 0
        label = "running (no output for %sm)" % age
    print("%s task=%s  state=%s  engine=%s/%s  exit=%s  files=%s" % (
        ICONS.get(state, "•"), name, label, meta.get("engine", ""), meta.get("model", ""), meta.get("exit") or "–", meta.get("files") or "0"))
    print("   dir=" + meta.get("dir", ""))
    print("   session=" + (store.session(name, meta) or "–"))
    print("   %s undelivered message(s); %s" % (len(store.inbox(name)), activity_text(store, name, meta)))
    print("   started=%s  md=%s" % (meta.get("started", ""), store.path(name, ".md")))
    if state == "waiting":
        print('   → needs a REPLY: agent.sh reply %s "..."' % name)
    if state == "orphaned":
        print("   ⚠ orphaned provider alive, launcher dead; neoxider stop " + name)
    if state in ("error", "limited", "silent", "stopped", "stalled"):
        reason = meta.get("reason", "launcher stopped")
        if state == "limited":
            reason += '  resets="%s"' % parse_limit_reset(meta.get("reason", ""))
        print("   reason=" + reason)
        cause = failure_cause(store, name, meta, state)
        if cause:
            print("   cause=" + cause)
    if meta.get("timeout"):
        print("   ⏱ killed by the step watchdog after %ss (AGENT_TIMEOUT_SEC)" % meta["timeout"])
    if state == "stopped":
        print(stop_block(store, name), end="")
    print("   --- current step (last lines) ---")
    from .logs import answer_text
    for line in [line for line in answer_text(store, name).splitlines() if line.strip()][-4:]:
        print("   " + line)
    return 0


def status_many(store, patterns, opts):
    """One table for several tasks: names, globs and filters; --detail appends each full status."""
    import json
    from . import selection, ux_tracking
    if not patterns and not opts.get("--active"):
        store.maybe_expire_chats()
    _maybe_auto_clean(store)
    names, unmatched = selection.select(store, patterns, opts)
    if patterns and not names:
        raise ValueError("no task matches " + ", ".join("'%s'" % item for item in patterns))
    for item in unmatched:
        print("[agent.sh] no task matches '%s'" % item, file=sys.stderr)
    # LogicAtlas checks the named Unity process during a lease, including after a
    # stop. --active would hide the terminal record; a full Unity tree snapshot
    # can outlive the watchdog probe. Only the file counts use the fast path.
    unity_probe = (opts.get("--json") and len(patterns) == 1
                   and re.fullmatch(r"la-[0-9a-f]{16}", patterns[0])
                   and os.environ.get("LA_RUNNER_LEASE") and os.environ.get("LA_GAMEVIEW_REVISION"))
    rows = ux_tracking.dashboard_data(store, names, fast=bool(opts.get("--active") or unity_probe))
    rows.sort(key=lambda row: row["state"] not in selection.ACTIVE_STATES)
    if opts.get("--json"):
        print(json.dumps(rows, ensure_ascii=False))
    elif not rows:
        print("No tasks match.")
    else:
        ux_tracking.render_table(rows)
        if opts.get("--detail"):
            for row in rows:
                print()
                status(store, row["name"])
    return 3 if opts.get("--strict") and ux_tracking.attention(rows) else 0


def last(store, name, result=False):
    path = store.path(name, ".log")
    if not store.read(name):
        raise ValueError("no such task: " + name)
    state = effective(store, name)
    meta = store.read(name)
    if state in ("stopped", "limited") or (result and store.path(name, ".stop").is_file()):
        print(stop_block(store, name, meta), end="")
        if state == "limited":
            print(limit_line(name, meta.get("engine", ""), meta.get("model", ""), meta.get("reason", "")))
    else:
        from .logs import print_answer
        print_answer(store, name)
    store.seen(name)
    return 0


def mine(meta):
    parent = os.environ.get("AGENT_PARENT")
    orchestrator = os.environ.get("AGENT_ORCHESTRATOR_ID")
    return meta.get("parent") == parent if parent else meta.get("orchestrator") == orchestrator if orchestrator else True


def pending(store, strict=False):
    count = 0
    cutoff = time.time() - float(os.environ.get("AGENT_PENDING_HOURS", 24)) * 3600
    for name, meta, stamp in store.scan():
        if not mine(meta):
            continue
        state = effective(store, name, meta)
        if state in ("running", "idle"):
            continue
        queue = len(store.inbox(name))
        try:
            seen = store.path(name, ".seen").stat().st_mtime
        except OSError:
            seen = 0
        if not queue and state != "stopped" and (stamp < cutoff or stamp <= seen):
            continue
        count += 1
        print("%s unread  %s  state=%s  %s undelivered message(s)  -> agent.sh last %s" % (ICONS.get(state, "•"), name, state, queue, name))
        if state == "stopped":
            print(stop_block(store, name), end="")
    if not count:
        print("[agent.sh] pending: no unread results")
    return 3 if count and strict else 0


def wait(store, names, timeout=0, poll=5, strict=False, own=False):
    """Observe tasks until they settle. Observe-only by default (B2): no
    wait_pid is registered, so killing this waiter can never stop a watched
    task through the runtime's wait_pid check. With own=True the waiter
    registers wait_pid (the runtime stops the owned tree when an owned
    waiter dies abruptly); interrupt/cleanup here only clears wait_pid.
    """
    if not names:
        entries = store.active_tasks() if hasattr(store, "active_tasks") else store.scan()
        names = [name for name, meta, _ in entries if mine(meta) and effective(store, name, meta) in ("running", "idle", "queued")]
    for name in names:
        valid_name(name)
    if not names:
        print("[agent.sh] wait: no tasks to watch — nothing to do")
        return 0
    from .process import pid_stamp
    token = uuid.uuid4().hex
    watched = []
    if own:
        for name in names:
            meta = store.read(name)
            if not (meta.get("core_version") and meta.get("detached") == "1" and meta.get("state") == "running"):
                continue
            with Lock(store.path(name, ".waiter")):
                meta = store.read(name)
                if meta.get("core_version") and meta.get("detached") == "1" and meta.get("state") == "running":
                    store.update(name, wait_pid=os.getpid(), wait_start=pid_stamp(os.getpid()), wait_token=token)
                    watched.append(name)
    try:
        return _wait(store, names, timeout, poll, strict, own=own)
    finally:
        # B2: cleanup only ever clears our wait registration — never stop.
        for name in watched:
            try:
                with Lock(store.path(name, ".waiter")):
                    if store.read(name).get("wait_token") == token:
                        store.update(name, wait_pid="", wait_start="", wait_token="")
            except (OSError, ValueError):
                pass


def _wait(store, names, timeout, poll, strict=False, own=False):
    from .runtime import pipe_closed
    started = time.monotonic()
    settled = set()
    nudged = {}
    continued = {}
    last_state = {}
    code = 0
    sleeper = Event()
    while len(settled) < len(names):
        if pipe_closed():
            # B2: a broken output pipe ends the wait locally; it never stops
            # a watched task (an owned waiter's death is the runtime's call).
            return 130
        for name in names:
            if name in settled:
                continue
            meta = store.read(name)
            state = effective(store, name, meta)
            last_state[name] = state
            if name in continued and time.monotonic() - continued[name] < 45:
                continue
            if state in ("done", "waiting") and name not in continued and os.environ.get("AGENT_LEFTOVER_CONTINUE", "1") != "0":
                left = _leftover_work(store, name, meta)
                if left:
                    continued[name] = time.monotonic()
                    _send_continue(name, "You ended your turn while a command you started is still running: %s. Stay in "
                                         "your turn, wait for it to finish (check its log or process every few minutes and "
                                         "print one status line each time), then continue the task." % left)
                    print("[agent.sh] CONTINUED task=%s: its command is still running (%s)" % (name, left), file=sys.stderr)
                    continue
            # N14: queued (admission) is live, not settled — it will run later.
            if state not in ("running", "idle", "queued"):
                if state == "stopped":
                    code = 130
                settled.add(name)
                print("[agent.sh] %s settled: %s -> %s (exit=%s, files=%s)" % (
                    ICONS.get(state, "•"), name, state, meta.get("exit", ""), meta.get("files", "")), file=sys.stderr)
        if len(settled) == len(names):
            break
        # Stall detection only applies to actually-running tasks, never queued.
        stalled = _stalled(store, [name for name in names
                                   if name not in settled and last_state.get(name) in ("running", "idle")])
        alert = []
        for name, silent, job in stalled:
            if job:
                alert.append((name, silent))
                continue
            if os.environ.get("AGENT_STALL_NUDGE", "1") != "0" and name not in nudged:
                nudged[name] = time.monotonic()
                _nudge(store, name)
                print("[agent.sh] NUDGED task=%s silent=%ss: stopped and resumed with a continue message" % (name, silent),
                      file=sys.stderr)
            elif name not in nudged or time.monotonic() - nudged[name] >= 120:
                alert.append((name, silent))
        if alert:
            code = 5
            for name, silent in alert:
                print("[agent.sh] STALLED task=%s silent=%ss (no new output; still running)" % (name, silent), file=sys.stderr)
                print("STALLED task=%s silent=%ss" % (name, silent))
            break
        if timeout and time.monotonic() - started >= timeout:
            code = 2
            print("[agent.sh] wait: timeout after %ss; still running: %s" % (timeout, " ".join(name for name in names if name not in settled)), file=sys.stderr)
            break
        sleeper.wait(poll)
    for name in names:
        state = effective(store, name)
        print("\n========== wait | %s | %s ==========" % (name, state))
        if store.read(name):
            last(store, name, result=True)
        else:
            print("(no log for %s)" % name)
    settled_states = [effective(store, name) for name in names]
    ok = sum(1 for state in settled_states if state in ("done", "waiting"))
    limited = sum(1 for state in settled_states if state == "limited")
    failed = len(names) - ok - limited
    if strict and code == 0 and (limited + failed) > 0:
        code = 3
    print("WAIT_DONE tasks=%s rc=%s ok=%s limited=%s failed=%s" % (len(names), code, ok, limited, failed))
    return code


def _stalled(store, names):
    """Running tasks whose log has not changed for AGENT_STALL_ALERT_SEC seconds (default 300; 0 turns it off).

    WHY: a hung CLI worker looks alive to the process table, so `wait` would block for hours; ending the wait with
    rc=5 hands control back to the caller's harness, which notifies the orchestrator while the worker keeps running.
    A task whose own command (a build, a test run, a queue for a shared slot) is still running is quiet, not hung: it
    is reported only after AGENT_STALL_JOB_ALERT_SEC (default 3600) and never stopped, since that would kill the job.
    """
    try:
        limit = int(os.environ.get("AGENT_STALL_ALERT_SEC", "300"))
    except ValueError:
        limit = 300
    if limit <= 0:
        return []
    try:
        job_limit = int(os.environ.get("AGENT_STALL_JOB_ALERT_SEC", "3600"))
    except ValueError:
        job_limit = 3600
    now = time.time()
    found = []
    rows = None
    for name in names:
        try:
            silent = int(now - store.path(name, ".log").stat().st_mtime)
        except OSError:
            continue
        if silent < limit:
            continue
        if rows is None:
            rows = _process_rows()
        if not rows:
            # WHY (B13): without a process table (POSIX, or the native snapshot
            # failed under load) a waiting build looks hung; never nudge/stop
            # a worker on missing evidence — report nothing this poll.
            continue
        job = _running_job(store, name, store.read(name), rows)
        if job and silent < job_limit:
            continue
        found.append((name, silent, job))
    return found


def _nudge(store, name):
    """Stops a hung task and resumes its session with a continue message in a detached `send`.

    WHY: a hung CLI turn rarely recovers on its own, while a resumed session usually carries on; the caller is only
    alerted when the resumed task stays silent too.
    """
    import subprocess
    from pathlib import Path
    from .lifecycle import stop
    try:
        stop(store, name, "watchdog", "stalled: resuming with a continue message")
    except (OSError, ValueError):
        return
    text = os.environ.get("AGENT_STALL_NUDGE_TEXT") or (
        "You went quiet for several minutes and were restarted. Continue the same task from where you stopped: "
        "check git status and your report first, do not redo finished steps, and use timeouts on long commands.")
    _send_continue(name, text)


def _send_continue(name, text):
    """Resumes a task's session with a message in a detached `send` so the waiting caller is not blocked."""
    import subprocess
    from pathlib import Path
    agent = Path(__file__).resolve().parents[1] / "agent.py"
    flags = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    # WHY: the resumed turn must outlive this wait; without the detached mark it stops as "launcher stopped" as soon
    # as the wait that started it exits (for example right after it reports the stall).
    env = dict(os.environ, AGENT_DETACHED="1", AGENT_LAUNCHER_PID="")
    subprocess.Popen([sys.executable, str(agent), "send", name, text], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, env=env, **flags)


_LONG_JOBS = ("unity.exe", "dotnet.exe", "node.exe", "powershell.exe", "pwsh.exe", "python.exe", "cmd.exe")
_NOT_LEFTOVER = ("agent.py", "opencode", "assetimportworker", "capability-hub", "codex", "claude", "-noprofile -command $__claudecode")


def _leftover_work(store, name, meta):
    """A short description of a long job the finished task started that is still running, or "" (Windows only).

    WHY: some CLI agents end their turn while a build or test run they launched is still going, which reads as done;
    a process created during the task's run whose command line names the task's directory is that unfinished step.
    """
    if os.name != "nt":
        return ""
    try:
        since = float(meta.get("started_epoch") or 0)
    except ValueError:
        since = 0
    if not since or not meta.get("dir"):
        return ""
    rows = _process_rows()
    live = {str(row.get("p", "")): row for row in rows}
    try:
        first = float(meta.get("task_started_epoch") or since)
    except ValueError:
        first = since
    for pid, stamp in _logged_job_pids(store, name):
        row = live.get(pid)
        if row and first - 5 <= int(row.get("t") or 0) <= stamp + 5:
            return "%s %s" % (row.get("n"), " ".join(str(row.get("c") or "").split())[:160])
    return _dir_job(meta, rows, since, _logged_workdirs(store, name))


def _dir_job(meta, rows, since, extra=()):
    """A long job created since `since` whose command line names the task's directory as a whole path, or "".

    WHY: a foreground command is logged only when it completes, and CLIs that run commands under a shared daemon do
    not make them the worker's descendants; the task directory in the command line is then the remaining link.
    """
    roots = {(meta.get("dir") or "").replace("\\", "/").rstrip("/").lower()} | set(extra)
    roots.discard("")
    if not roots or not since:
        return ""
    pattern = re.compile("(?:%s)" % "|".join(re.escape(root) for root in sorted(roots)) + r"(?=[/\s\"';]|$)")
    for row in rows:
        process, command = str(row.get("n", "")).lower(), str(row.get("c") or "")
        line = command.replace("\\", "/").lower()
        if process not in _LONG_JOBS or any(mark in line for mark in _NOT_LEFTOVER):
            continue
        if int(row.get("t") or 0) >= since - 5 and pattern.search(line):
            return "%s %s" % (row.get("n"), " ".join(command.split())[:160])
    return ""


_SHELL_DAEMONS = ("opencode-pty.exe",)


def _daemon_job(store, name, rows):
    """A long job a shared CLI shell daemon started after the task's last log write, or "".

    WHY: OpenCode logs a foreground command only when it completes and runs it under a shared pty daemon, so a running
    release build has no log entry, no parent link and maybe no task path. A job the daemon started after this task
    went quiet may belong to another worker; that only delays this task's alert, while stopping a task whose build is
    running would cost the whole build.
    """
    try:
        quiet_since = store.path(name, ".log").stat().st_mtime
    except OSError:
        return ""
    daemons = {str(row.get("p", "")) for row in rows if str(row.get("n", "")).lower() in _SHELL_DAEMONS}
    if not daemons:
        return ""
    for row in rows:
        process, command = str(row.get("n", "")).lower(), str(row.get("c") or "")
        if str(row.get("pp", "")) not in daemons or process not in _LONG_JOBS:
            continue
        # WHY the narrow window: the CLI starts a foreground command seconds after its last log write; a job created
        # later belongs to another worker and must not hide a real hang.
        if quiet_since - 15 <= int(row.get("t") or 0) <= quiet_since + 30:
            return "%s %s" % (row.get("n"), " ".join(command.split())[:160])
    return ""


_PROCESS_CACHE = {"at": 0.0, "rows": []}
_PROCESS_CACHE_SEC = 45


def _process_rows():
    """Process table rows {p, pp, n, c, t} (pid, parent pid, name, command line, creation epoch), or [].

    S5: native Toolhelp32 snapshot (windows.processes with on-demand
    cmdlines) instead of spawning PowerShell on every wait poll; the result
    is cached 45s. POSIX has no snapshot here, so callers must not nudge.
    """
    if os.name != "nt":
        return []
    now = time.monotonic()
    if _PROCESS_CACHE["rows"] and now - _PROCESS_CACHE["at"] < _PROCESS_CACHE_SEC:
        return _PROCESS_CACHE["rows"]
    try:
        from .windows import processes
        raw = processes(cmdline=True)
    except Exception:
        raw = []
    rows = [{"p": pid, "pp": ppid, "n": name, "c": command or "", "t": int(created or 0)}
            for pid, ppid, name, command, created in raw]
    if rows:
        _PROCESS_CACHE.update(at=now, rows=rows)
    return rows


def _running_job(store, name, meta, rows):
    """A short description of a long command the running task is still executing, or "".

    WHY: a worker waiting on a build, a test run or a shared-slot queue writes nothing to its log for many minutes.
    The evidence is a live process the task started: a background shell whose PID the CLI logged (OpenCode runs
    commands under a shared pty daemon, so they are not the worker's descendants) or a descendant of the worker.
    """
    if not rows:
        return ""
    live = {str(row.get("p", "")): row for row in rows}
    try:
        since = float(meta.get("started_epoch") or 0)
    except ValueError:
        since = 0
    try:
        first = float(meta.get("task_started_epoch") or since)
    except ValueError:
        first = since
    for pid, stamp in _logged_job_pids(store, name):
        row = live.get(pid)
        if row and first - 5 <= int(row.get("t") or 0) <= stamp + 5:
            return "%s %s" % (row.get("n"), " ".join(str(row.get("c") or "").split())[:160])
    job = _dir_job(meta, rows, first, _logged_workdirs(store, name))
    if job:
        return job
    job = _daemon_job(store, name, rows)
    if job:
        return job
    roots = {str(meta.get(key) or "") for key in ("winpid", "pid")} - {""}
    children = {}
    for row in rows:
        children.setdefault(str(row.get("pp", "")), []).append(row)
    queue = list(roots)
    seen = set(queue)
    while queue:
        for row in children.get(queue.pop(), []):
            pid = str(row.get("p", ""))
            if pid in seen:
                continue
            seen.add(pid)
            queue.append(pid)
            process, command = str(row.get("n", "")).lower(), str(row.get("c") or "")
            line = command.replace("\\", "/").lower()
            if process in _LONG_JOBS and not any(mark in line for mark in _NOT_LEFTOVER):
                return "%s %s" % (row.get("n"), " ".join(command.split())[:160])
    return ""


_JOB_PID = re.compile(r'"tool":"(?:shell|bash)".*?"pid":(\d+)')


def _log_tail(store, name, limit=4 * 1024 * 1024):
    try:
        path = store.path(name, ".log")
        size = path.stat().st_size
        with path.open("rb") as stream:
            stream.seek(max(0, size - limit))
            return stream.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _logged_job_pids(store, name):
    """(pid, epoch) of background commands the task's CLI reported starting, newest first, from the log tail."""
    import json
    found = []
    for line in _log_tail(store, name).splitlines():
        if not line.startswith('{"type":"tool_use"'):
            continue
        match = _JOB_PID.search(line)
        if not match:
            continue
        try:
            stamp = float(json.loads(line).get("timestamp") or 0) / 1000.0
        except ValueError:
            stamp = 0
        found.append((match.group(1), stamp or time.time()))
    return list(reversed(found))


_WORKDIR = re.compile(r'"workdir":"((?:[^"\\]|\\.)+)"')


def _logged_workdirs(store, name):
    """Working directories the task's commands named in the log tail, at least three path parts deep."""
    found = set()
    for match in _WORKDIR.finditer(_log_tail(store, name)):
        path = match.group(1).replace("\\\\", "/").replace("\\", "/").rstrip("/").lower()
        path = re.sub("/+", "/", path)
        if len([part for part in path.split("/") if part]) >= 3:
            found.add(path)
    return found

def log(store, name, opts):
    path = store.path(name, ".log")
    if not path.is_file():
        print("[neoxider] raw log expired/cleaned; neoxider peek %s / last %s" % (name, name))
        return 0
    offset = log_offset(path, int(opts.get("-n", 0)), bool(opts.get("-l")))
    with path.open(encoding="utf-8", errors="replace", newline="") as stream:
        stream.seek(offset)
        for chunk in iter(lambda: stream.read(65536), ""):
            print(chunk, end="")
    if opts.get("-f"):
        offset = path.stat().st_size
        while effective(store, name) in ("running", "idle"):
            Event().wait(0.2)
            if not path.exists():
                break
            if path.stat().st_size < offset:
                offset = 0
            with path.open("rb") as stream:
                stream.seek(offset)
                chunk = stream.read(65536)
                offset = stream.tell()
            print(chunk.decode("utf-8", "replace"), end="", flush=True)
    return 0


# B16 leftover patterns: tmp publishes (pid- or uuid-named), lock candidates
# and reap guards, owner lock dirs, fan prompts, reserves and output spools
# (output.py `_spool`: NAME.<pid>-<uuid>.<suffix>). The non-greedy task prefix
# plus a valid-name/meta check keeps other tasks' files out of a task's sweep.
_LEFTOVER = re.compile(r"^(?P<task>.+?)(?:\.md\.tmp\.\d+|\.answer\.tmp\.\d+|\.fan\.prompt|\.reserve"
                       r"|\.lock\.d\.candidate\..+|\.owner\.lock\.d|\.reap|\.tmp\.[0-9a-f]{32}"
                       r"|\.\d+-[0-9a-f]{32}\..+)$")


def _leftover_entries(store):
    """(per_task, orphans): leftover paths in the store root from one listing.

    per_task maps a task name (its meta exists) to its leftover paths;
    orphans are (prefix, path) whose prefix has no meta file.
    """
    per_task, orphans = {}, []
    try:
        entries = list(os.scandir(str(store.root)))
    except OSError:
        return per_task, orphans
    for entry in entries:
        match = _LEFTOVER.match(entry.name)
        if not match:
            continue
        task = match.group("task")
        try:
            valid_name(task)
        except ValueError:
            continue
        path = Path(entry.path)
        try:
            has_meta = store.path(task, ".meta").is_file()
        except (OSError, ValueError):
            continue
        if has_meta:
            per_task.setdefault(task, []).append(path)
        else:
            orphans.append((task, path))
    return per_task, orphans


_LEFTOVER_MIN_AGE_SEC = 600


def _young_leftover(path):
    """N17: a leftover younger than ~10 minutes may be in flight (a tmp
    publish, an owner lock of a task being resumed, an unread fan prompt);
    never delete it. Unstattable paths count as young (never delete blind).
    Space reports still size young leftovers; only freeing skips them."""
    try:
        return time.time() - path.stat().st_mtime < _LEFTOVER_MIN_AGE_SEC
    except OSError:
        return True


def _path_size(path):
    try:
        if path.is_dir() and not path.is_symlink():
            return sum(child.stat().st_size for child in path.rglob("*")
                       if child.is_file() and not child.is_symlink())
        return path.stat().st_size
    except OSError:
        return 0


def _remove_path(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(str(path))
    else:
        path.unlink()


def _parse_older_than(opts):
    raw = opts.get("--older-than") or opts.get("older_than") or "30d"
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd])?\s*", str(raw).lower())
    if not match:
        raise ValueError("clean --space: --older-than must look like 30d (a bare number means days)")
    unit = match.group(2) or "d"
    return float(match.group(1)) * {"s": 1 / 86400, "m": 1 / 1440, "h": 1 / 24, "d": 1}[unit]


def _reporting_space(store, older_than_days=0):
    """reporting.space_report(store, older_than_days=...) when provided; None otherwise.

    The age argument must match the caller's cutoff: reporting eligibility
    is age-based, so the default (0 = all settled tasks) would over-report
    baselines for tasks younger than the --space cutoff.
    """
    try:
        from . import reporting
    except Exception:
        return None
    fn = getattr(reporting, "space_report", None)
    if not callable(fn):
        return None
    try:
        result = fn(store, older_than_days=older_than_days)
    except TypeError:
        try:
            result = fn(store)
        except Exception:
            return None
    except Exception:
        return None
    return result if isinstance(result, dict) else None


def _baselines_from_report(report):
    if not isinstance(report, dict):
        return None
    kinds = report.get("kinds", report)
    if not isinstance(kinds, dict) or "baselines" not in kinds:
        return None
    value = kinds["baselines"]
    if isinstance(value, dict):
        try:
            return {"files": int(value.get("files", 0)), "bytes": int(value.get("bytes", 0))}
        except (TypeError, ValueError):
            return None
    if isinstance(value, (int, float)):
        return {"files": 0, "bytes": int(value)}
    return None


def _reporting_free_baselines(store, older_than_days=0):
    """reporting.free_space(store, ["baselines"], older_than_days=..., dry=False).

    Returns the freed baselines {"files","bytes"} from its result, or None
    when delegation is unavailable (caller then frees baselines locally).
    """
    try:
        from . import reporting
    except Exception:
        return None
    fn = getattr(reporting, "free_space", None)
    if not callable(fn):
        return None
    try:
        result = fn(store, ["baselines"], older_than_days=older_than_days, dry=False)
    except TypeError:
        try:
            result = fn(store, ["baselines"])
        except Exception:
            return None
    except Exception:
        return None
    if isinstance(result, dict):
        freed = result.get("freed", result)
        if isinstance(freed, dict) and isinstance(freed.get("baselines"), dict):
            try:
                return {"files": int(freed["baselines"].get("files", 0)),
                        "bytes": int(freed["baselines"].get("bytes", 0))}
            except (TypeError, ValueError):
                pass
    return {}  # freed, but in a shape we cannot read; caller uses sized figures


_SPACE_KINDS = ("baselines", "raw_logs", "activity", "journals", "leftovers")


def _task_kind_paths(store, name, leftover_paths):
    baseline_dir = store.path(name, ".baseline.files")
    baselines = [store.path(name, ".baseline.json")]
    if baseline_dir.is_dir():
        baselines += sorted(baseline_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True) + [baseline_dir]
    return {
        "baselines": baselines,
        "raw_logs": [store.path(name, ".log"), store.path(name, ".launcher.log")],
        "activity": [store.path(name, ".activity.jsonl")],
        "journals": [store.path(name, ".dialog.jsonl"), store.path(name, ".history.jsonl")],
        "leftovers": list(leftover_paths),
    }


_SPACE_CACHE_NAME = ".space-cache.json"
_SPACE_CACHE_SEC = 300


def _space_cache_path(store):
    return Path(store.root) / _SPACE_CACHE_NAME


def _read_space_cache(store, days):
    """Cached --space report payload (storage-speed note): a store-root file
    cache (payload + older_than_days + ts) so report-only calls — including
    GUI subprocess invocations — consult it instead of rescanning the store."""
    try:
        data = json.loads(_space_cache_path(store).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        if float(data.get("older_than_days", -1)) != float(days):
            return None
        stamp = float(data.get("ts"))
    except (TypeError, ValueError):
        return None
    if time.time() - stamp >= _SPACE_CACHE_SEC:
        return None
    payload = data.get("payload")
    if not isinstance(payload, dict) or not {"kinds", "tasks", "total_bytes", "dry_run", "freed"} <= set(payload):
        return None
    return payload


def _write_space_cache(store, payload, days):
    try:
        _space_cache_path(store).write_text(
            json.dumps({"ts": time.time(), "older_than_days": days, "payload": payload}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass


def _invalidate_space_cache(store):
    try:
        _space_cache_path(store).unlink()
    except OSError:
        pass


def _emit_space(payload, opts):
    if opts.get("--json"):
        print(json.dumps(payload, ensure_ascii=False))
        return
    for kind in _SPACE_KINDS:
        print("[agent.sh] space %s: %s file(s), %s byte(s)" % (kind, payload["kinds"][kind]["files"], payload["kinds"][kind]["bytes"]))
    print("[agent.sh] space: %s task(s), %s byte(s), older than %s day(s)%s" %
          (len(payload["tasks"]), payload["total_bytes"], payload["older_than_days"], " (dry run)" if payload["dry_run"] else ""))
    if not payload["dry_run"]:
        print("[agent.sh] space freed: %s byte(s)" % sum(kind["bytes"] for kind in payload["freed"].values()))


def _clean_space(store, opts):
    # WHY: `--space` is a report; freeing files needs an explicit `--free` (the GUI storage panel
    # loads the report on every open, and a report must never delete anything).
    dry = not opts.get("--free") or bool(opts.get("-n") or opts.get("--dry-run"))
    days = _parse_older_than(opts)
    if dry:
        cached = _read_space_cache(store, days)
        if cached is not None:
            _emit_space(cached, opts)
            return 0
    cutoff = time.time() - days * 86400
    chosen_raw = opts.get("--kinds") or opts.get("kinds") or "baselines,raw_logs,activity,leftovers"
    chosen = {item.strip() for item in (chosen_raw if isinstance(chosen_raw, (list, tuple))
                                        else str(chosen_raw).split(",")) if item.strip()}
    # Journals (dialog/history) are reported but kept unless explicitly chosen:
    # --space frees bulk, it does not erase the kept record of a task.
    kinds = {kind: {"files": 0, "bytes": 0} for kind in _SPACE_KINDS}
    eligible, per_task_paths = [], {}
    leftover_by_task, orphans = _leftover_entries(store)
    for name, meta, stamp in store.scan():
        if effective(store, name, meta) in ("running", "idle", "waiting", "orphaned", "queued"):
            continue
        if stamp >= cutoff or store.inbox(name):
            continue
        eligible.append(name)
        task_paths = _task_kind_paths(store, name, leftover_by_task.get(name, []))
        per_task_paths[name] = task_paths
        for kind, paths in task_paths.items():
            for path in paths:
                try:
                    path.stat()
                except OSError:
                    continue
                kinds[kind]["files"] += 1
                kinds[kind]["bytes"] += _path_size(path)
    orphan_paths = []
    for _prefix, path in orphans:
        try:
            if path.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        orphan_paths.append(path)
        kinds["leftovers"]["files"] += 1
        kinds["leftovers"]["bytes"] += _path_size(path)
    report = _reporting_space(store, older_than_days=days)
    delegated_baselines = _baselines_from_report(report)
    if delegated_baselines is not None:
        kinds["baselines"] = delegated_baselines
    freed = {kind: {"files": 0, "bytes": 0} for kind in _SPACE_KINDS}
    failures = []
    if not dry:
        _invalidate_space_cache(store)  # --free is the only cache writer's undo
        delegated_done = False
        for name in eligible:
            for kind, paths in per_task_paths[name].items():
                if kind not in chosen:
                    continue
                if kind == "baselines" and delegated_baselines is not None and not delegated_done:
                    freed_baselines = _reporting_free_baselines(store, older_than_days=days)
                    if freed_baselines is not None:
                        delegated_done = True
                        freed["baselines"] = freed_baselines if freed_baselines else dict(delegated_baselines)
                        continue
                for path in paths:
                    if kind == "leftovers" and _young_leftover(path):
                        continue  # N17: reported, but never freed while young
                    try:
                        size = _path_size(path)
                        path.stat()
                        _remove_path(path)
                        freed[kind]["files"] += 1
                        freed[kind]["bytes"] += size
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        failures.append((path, error))
        if "leftovers" in chosen:
            for path in orphan_paths:
                if _young_leftover(path):
                    continue
                try:
                    size = _path_size(path)
                    _remove_path(path)
                    freed["leftovers"]["files"] += 1
                    freed["leftovers"]["bytes"] += size
                except FileNotFoundError:
                    continue
                except OSError as error:
                    failures.append((path, error))
    payload = {"kinds": kinds, "tasks": eligible,
               "total_bytes": sum(kind["bytes"] for kind in kinds.values()),
               "older_than_days": int(days) if float(days).is_integer() else days,
               "dry_run": dry, "freed": freed}
    if dry:
        _write_space_cache(store, payload, days)
    _emit_space(payload, opts)
    for path, error in failures:
        print("[neoxider] could not remove %s: %s; retry clean" % (path, error), file=sys.stderr)
    return 1 if failures else 0


def _norm_dir(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.normcase(str(Path(text).expanduser().resolve()))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.abspath(os.path.expanduser(text)))


def clean(store, opts):
    _maybe_auto_clean(store)
    if opts.get("--space"):
        return _clean_space(store, opts)
    count = 0
    failures = []
    dry = bool(opts.get("-n") or opts.get("--dry-run"))
    json_mode = bool(opts.get("--json"))
    # Folder wipe (GUI project header): only tasks recorded in DIR, and only
    # as an explicit purge -- without it the task meta would survive and the
    # task would reappear in the list. Live tasks stay blocked below.
    folder = _norm_dir(opts.get("dir") or opts.get("--dir") or "") or None
    if folder is not None and not opts.get("--purge"):
        raise ValueError("clean --dir needs --purge (a folder wipe removes task meta too); preview with --dry-run")
    deleted_tasks = []
    leftover_by_task, orphans = _leftover_entries(store)
    blocked, handled = set(), set()
    for name, meta, _ in store.scan():
        if folder is not None and _norm_dir(meta.get("dir")) != folder:
            continue
        state = effective(store, name, meta)
        # N14: queued (admission) is live — plain clean must never touch it.
        if state in ("running", "idle", "orphaned", "queued") or (state == "waiting" and not opts.get("--all")):
            blocked.add(name)
            continue
        if store.inbox(name) and not (opts.get("--all") or opts.get("--purge")):
            blocked.add(name)
            continue
        paths = [store.path(name, ".md"), store.path(name, ".launcher.log")]
        # B16: swept leftovers of this (settled, deliverable-clean) task,
        # skipping in-flight (<10min) ones (N17).
        paths += [path for path in leftover_by_task.get(name, []) if not _young_leftover(path)]
        from .logs import prune_task
        before = len(failures)
        if prune_task(store, name, meta, force=True, dry=dry, errors=failures):
            if not json_mode:
                print("[agent.sh] %s %s" % ("would remove" if dry else "remove", store.path(name, ".log")))
            count += 1
        if len(failures) > before and opts.get("--purge"):
            # Preserve the task and its only answer when migration/removal failed.
            continue
        if meta.get("dir") and (meta.get("progress") == "1" or not meta.get("core_version")):
            # C4: both the legacy root progress file and .neoxider_agents/progress/.
            paths.append(Path(meta["dir"]) / ("PROGRESS.%s.md" % name))
            paths.append(Path(meta["dir"]) / ".neoxider_agents" / "progress" / ("%s.md" % name))
        if opts.get("--purge"):
            try:
                paths += [Path(p.path) for p in os.scandir(str(store.root))
                          if p.name.startswith(name + ".") and p.is_file() and p.name != name + ".log"]
                box = store.path(name, ".inbox")
                try:
                    if box.is_dir():
                        paths += list(box.iterdir()) + [box]
                except OSError as error:
                    failures.append((box, error))
                baseline = store.path(name, ".baseline.files")
                allowed_root = store.root.resolve()
                resolved_baseline = baseline.resolve()
                try:
                    if baseline.is_dir() and not baseline.is_symlink() and allowed_root in resolved_baseline.parents:
                        paths += sorted(baseline.rglob("*"), key=lambda p: len(p.parts), reverse=True) + [baseline]
                except OSError as error:
                    failures.append((baseline, error))
            except OSError as error:
                failures.append((store.path(name, ".meta"), error))
                continue
        for path in dict.fromkeys(paths):
            try:
                path.stat()
                resolved = path.resolve()
                allowed = store.root.resolve()
                project = Path(meta["dir"]).resolve() if meta.get("dir") else None
                project_progress = bool(project) and (
                    (path.name == "PROGRESS.%s.md" % name and resolved.parent == project) or
                    (path.name == "%s.md" % name and resolved.parent == project / ".neoxider_agents" / "progress"))
                if resolved != allowed and allowed not in resolved.parents and not project_progress:
                    if not json_mode:
                        print("[neoxider] skip cleanup path outside task state: " + str(path))
                    continue
                if not json_mode:
                    print("[agent.sh] %s %s" % ("would remove" if dry else "remove", path))
                handled.add(resolved)
                if not dry:
                    _remove_path(path)
                count += 1
            except FileNotFoundError:
                continue
            except OSError as error:
                failures.append((path, error))
        if len(failures) == before:
            deleted_tasks.append(name)
    # B16 orphan leftovers: prefix task has no meta (settled-by-absence), but
    # never anything belonging to a live/blocked task (prefix guard).
    # Under --dir the sweep is skipped: orphans carry no dir to attribute.
    for _prefix, path in ([] if folder is not None else orphans):
        if any(path.name.startswith(blocked_name + ".") for blocked_name in blocked):
            continue
        if _young_leftover(path):
            continue
        try:
            path.stat()
            resolved = path.resolve()
            allowed = store.root.resolve()
            if resolved in handled:
                continue
            if resolved != allowed and allowed not in resolved.parents:
                if not json_mode:
                    print("[neoxider] skip cleanup path outside task state: " + str(path))
                continue
            if not json_mode:
                print("[agent.sh] %s %s" % ("would remove" if dry else "remove", path))
            handled.add(resolved)
            if not dry:
                _remove_path(path)
            count += 1
        except FileNotFoundError:
            continue
        except OSError as error:
            failures.append((path, error))
    if not dry and deleted_tasks:
        _invalidate_space_cache(store)
    if json_mode:
        print(json.dumps({"dir": opts.get("dir") or opts.get("--dir") or "", "dry_run": dry,
                          "files": count, "deleted": deleted_tasks,
                          "blocked": sorted(blocked),
                          "failures": [str(path) for path, _error in failures]},
                         ensure_ascii=False))
    else:
        print("[agent.sh] clean: %s file(s)" % count)
        if folder is not None:
            print("[agent.sh] clean --dir: %s session(s) %s, %s blocked (still working)" % (
                len(deleted_tasks), "would be removed" if dry else "removed", len(blocked)))
    for path, error in failures:
        print("[neoxider] could not remove %s: %s; retry clean" % (path, error), file=sys.stderr)
    if failures:
        print("[neoxider] clean: %s file(s) could not be removed" % len(failures), file=sys.stderr)
    return 1 if failures else 0
