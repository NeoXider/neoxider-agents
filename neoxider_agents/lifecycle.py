"""Foreground task ownership, durable follow-ups, stop and restart."""
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from threading import Event
from .state import Lock, MARK, atomic_write, last_output, native_path, valid_name
from .reporting import STOP_EXIT, begin_snapshot, changed_files, now, record_stop, render_md, stop_block
from .runtime import Turn, number_env, retry_wait
from .logs import TailWriter, enabled, save_answer, print_answer

try:
    from . import admission
except ImportError:  # PERF admission module lands at root merge; no-op until then
    admission = None

DEFAULT_RESTART = ("The previous turn was interrupted. First check the working tree (git status/diff) "
                   "for partial edits, then continue the assignment from where you stopped; do not redo finished work.")
TERSE = ("\n\n[Style] Work token-efficiently: keep output, explanations, and reasoning narration minimal; "
         "do not restate the task or your plan back at length; give only what is needed. "
         "Do not re-read files you have already seen or explore beyond the task. "
         "If something is ambiguous, make a reasonable assumption and note it in one line rather than stopping "
         "— ask only if you are truly blocked and cannot proceed safely.")


def progress(name, resume=False, directory=None):
    from .workspace import progress_path
    relative = ".neoxider_agents/progress/%s.md" % name
    if directory is not None and resume:
        # Migrate a legacy root-level checkpoint once; never overwrite the new file.
        try:
            target = progress_path(directory, name)
            legacy = Path(directory) / ("PROGRESS.%s.md" % name)
            if legacy.is_file() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                legacy.replace(target)
        except OSError:
            pass
    if resume:
        return "\n\n[Progress] Keep %s current as you continue (summary, checklist, log, conclusions)." % relative
    return ("\n\n[Progress protocol] Maintain a Markdown checkpoint file named EXACTLY %s "
            "in the working directory — one file PER TASK, never a shared PROGRESS.md. "
            "If it already exists, READ IT FIRST and continue where it left off — do not redo finished steps. "
            "Sections: 1. Summary (TL;DR) — goal, status, conclusion. 2. Checklist — [x]/[ ]/[~]. "
            "3. Log — meaningful steps, outcomes, findings. 4. Conclusions / next steps. "
            "Update BEFORE and AFTER each significant step. Keep it concise. Do NOT git commit.") % relative


def legacy_scratch_note(name):
    return ("\n\n[Workspace] Put scratch notes, logs, captured test output and temp files under "
            ".neoxider_agents/scratch/%s/; never create report/log/tmp files in the project root "
            "unless the task asks for a deliverable there." % name)


def prior_scratch_note(name):
    return (legacy_scratch_note(name) +
            " For large captures in system Temp use .neoxider_agents/scratch/%s/. "
            "Keep evidence separate. Only regenerable buffers go in disposable/. "
            "Use pack-ready/ for completed timed QA series safe to archive. "
            "Pin needed material with .keep. After handoff use neoxider temp inspect "
            "and release only verified, finished child scratch. Never wipe a scratch tree." % name)


def scratch_note(name):
    return (prior_scratch_note(name) +
            " Budget free space before recording. Use LA-<number>-<full SHA>/raw/ inside task scratch "
            "for versioned GameView evidence, with gameview-review.json and timed series. Put only "
            "disposable image/video copies in disposable/qa-media/. After handoff check temp rotate "
            "on completed children. Keep one verified original and never purge unfinished QA.")


def looks_waiting(answer):
    for line in [line.strip() for line in answer.splitlines() if line.strip()][-6:]:
        line = re.sub(r"\s+\([^)]*\)$", "", line).rstrip(" \t\"')]}\r")
        if line.endswith("?") and any(c.isalnum() for c in line[:-1]):
            return True
        if re.search(r"should i |shall i |do you want|please (confirm|clarify|specify)|уточни|подтверд|как (мне )?поступ", line, re.I):
            return True
    return False


def owner_alive(meta):
    from .process import pid_alive
    return pid_alive(meta.get("winpid") or meta.get("pid"), meta.get("pid_start", "") if meta.get("core_version") else "")


def _written_recently(store, name, seconds=120):
    """True while the owner heartbeats (N10a): .live.json or .meta touched recently."""
    now = time.time()
    for suffix in (".live.json", ".meta"):
        try:
            modified = store.path(name, suffix).stat().st_mtime
        except OSError:
            continue
        if now - modified < seconds:
            return True
    return False


def _reconcile_dead(store, name):
    """Persist a dead core owner's terminal state once, under the meta lock.

    Cheap by design (B3): state/reason only, no workspace snapshot. The fresh
    re-read under the lock makes concurrent observers write at most once.
    """
    from .process import pid_alive
    from .state import read_meta
    try:
        with Lock(store.path(name, ".meta"), timeout=2):
            fresh = read_meta(store.path(name, ".meta"))
            if fresh.get("state") != "running" or owner_alive(fresh):
                return
            if pid_alive(fresh.get("provider_pid"), fresh.get("provider_start", "")):
                return
            if _written_recently(store, name):
                return
            store.update_locked(name, state="stopped", reason="launcher died")
    except (OSError, ValueError):
        pass


def effective(store, name, meta=None, reconcile=True):
    from .process import pid_alive
    data = meta if meta is not None else store.read(name)
    state = data.get("state", "stalled")
    if state != "running":
        return state
    if not owner_alive(data):
        if pid_alive(data.get("provider_pid"), data.get("provider_start", "")):
            return "orphaned"
        if data.get("core_version") and reconcile:
            _reconcile_dead(store, name)
            return "stopped"
        return "stalled"
    # N2: heartbeat activity_epoch lives in NAME.live.json now; meta's copy
    # is written only at turn start, so overlay the sidecar before judging idle.
    if hasattr(store, "meta_live"):
        data = store.meta_live(name, data)
    try:
        idle = time.time() - float(data.get("activity_epoch") or store.path(name, ".log").stat().st_mtime)
    except OSError:
        idle = 0
    return "idle" if idle > number_env("AGENT_STALE_SEC", 300) else "running"


def header(store, name, kind, prompt, detail):
    path = store.path(name, ".log")
    with TailWriter(path, enabled(store.read(name).get("keep_logs", "0"))) as log:
        log.write("\n========== [%s] %s | %s ==========\n> %s:\n%s\n%s\n" % (
            kind, now(), detail, "PROMPT" if kind == "run" else "ANSWER",
            prompt.replace("\n" + MARK + "\n", "\n" + MARK + " \n").replace(MARK, MARK + " "), MARK))


def select_options(store, name, opts):
    meta = store.read(name)
    result = dict(opts)
    for key in ("engine", "model", "effort", "dir"):
        if key not in result:
            result[key] = (meta.get("resolved_model") if key == "model" else "") or meta.get(key) or {"engine": "claude", "model": "", "effort": "", "dir": os.getcwd()}[key]
    if not opts.get("_new"):
        for flag, field in (("--progress", "progress"), ("--log", "keep_logs"), ("--notify", "notify")):
            if flag not in result and enabled(meta.get(field, "0")):
                result[flag] = True
        result.setdefault("owns", meta.get("owns", ""))
        if "--strict-owns" not in result and enabled(meta.get("strict_owns", "0")):
            result["--strict-owns"] = True
    result["dir"] = native_path(result["dir"])
    if not Path(result["dir"]).is_dir():
        raise ValueError("working directory does not exist: " + result["dir"])
    return result


def preflight(store, name, opts, resume, session_override=None):
    from .providers import get_provider
    from .disk_guard import describe, low_volumes, min_free_mb, watched_paths
    resolved = select_options(store, name, opts)
    provider = get_provider(resolved["engine"])
    low = low_volumes(watched_paths(store.root, resolved.get("engine", ""), resolved.get("dir")))
    if low:
        raise ValueError("refusing to launch: %s (< AGENT_MIN_FREE_MB=%d); a provider that cannot write its "
                         "session hangs silently. Free space, or set AGENT_MIN_FREE_MB=0 to override."
                         % (describe(low), min_free_mb()))
    if opts.get("hard_cost_cap") is not None:
        raise ValueError("hard billing caps are not enforceable by CLI providers; request refused")
    if opts.get("--isolate-runtime") and provider.engine not in ("codex", "opencode"):
        raise ValueError("unsupported provider runtime home: " + provider.engine)
    profile_root = store.read(name).get("runtime_profile_root")
    if profile_root:
        from .runtime_profiles import RuntimeProfiles
        profiles = RuntimeProfiles(profile_root)
        manifest = profiles.validate(name)
        if manifest["provider"] != provider.engine:
            raise ValueError("retained runtime provider cannot change")
        from .runtime import private_provider, pinned_argv
        provider = private_provider(provider, profiles.environment(name, os.environ), pinned_argv(store.read(name), manifest))
    model, effort = provider.resolve(resolved["model"], resolved["effort"])
    session = (session_override if session_override is not None else store.session(name)) if resume else ""
    provider.command(model, effort, resolved["dir"], session=session, chat_only=os.environ.get("AGENT_CHAT_ONLY") == "1")
    if resume:
        if not provider.supports_resume:
            raise ValueError("engine '%s' cannot resume (supports_resume=false); start fresh with run or restart --fresh" % resolved["engine"])
        if not session:
            raise ValueError("could not find a session id (task '%s'); start fresh" % name)
        provider.prepare_resume(session, resolved["dir"])
    return resolved, provider, model, effort, session


def inspect_recovery(store, name):
    from .recovery import RecoveryStore
    from .runtime_profiles import RuntimeProfiles
    root = store.read(name).get("runtime_profile_root")
    report = RecoveryStore(store.root / "recovery").inspect(store, name, RuntimeProfiles(root) if root else None)
    import hashlib
    raw = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    return dict(report, report_sha256=hashlib.sha256(raw).hexdigest())


def reviewed_resume(store, name, opts):
    if not (opts.get("--reviewed") or opts.get("reviewed_report_sha")):
        return
    if not opts.get("reviewed_report_sha"):
        raise ValueError("reviewed resume requires --reviewed-report-sha from recovery inspection")
    if opts.get("--fresh"):
        raise ValueError("reviewed recovery never automatically replays the original assignment")
    from .recovery import RecoveryStore
    report = inspect_recovery(store, name)
    report.pop("report_sha256")
    RecoveryStore(store.root / "recovery").authorize_resume(opts["reviewed_report_sha"], report)


def create_runtime(store, name, resolved, provider, model, effort):
    if not resolved.get("--isolate-runtime"):
        return
    from .runtime_profiles import RuntimeProfiles
    import hashlib
    argv, _ = provider.command(model, effort, resolved["dir"])
    paths = []
    for value in argv:
        path = Path(value)
        if path.is_file():
            paths.append(dict(path=str(path.resolve()), sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        else:
            break
    if not paths or Path(paths[0]["path"]).suffix.lower() in (".cmd", ".bat", ".ps1"):
        raise ValueError("isolated runtime requires a native unwrapped executable")
    root = resolved.get("runtime_profile_root") or str(store.root / "runtime-profiles")
    profiles = RuntimeProfiles(root)
    profiles.create(name, provider.engine, paths[0]["path"],
                    credential_env_keys=[key for key in resolved.get("credential_env_keys", "").split(",") if key])
    store.update(name, runtime_profile_root=str(profiles.root), runtime_argv=json.dumps(paths, sort_keys=True))


def queued_event(store, name, receipt):
    store.lifecycle_event(name, "queued", dict(receipt_id=receipt["id"], sequence=receipt["sequence"]))


def _stop_wait_seconds():
    """Bound for waiting on a live owner to record its own stop (N5):
    the stop-snapshot limit plus a margin (~60 s by default)."""
    override = os.environ.get("AGENT_STOP_WAIT_SEC", "")
    if override.strip():
        try:
            return max(0.1, float(override))
        except ValueError:
            pass
    try:
        snapshot = float(os.environ.get("AGENT_STOP_SNAPSHOT_SEC", "45"))
    except ValueError:
        snapshot = 45.0
    return snapshot + 15


def _force_record_stop(store, name, by, reason):
    """Record the stop ourselves, unless the owner already recorded its own."""
    fresh = store.read(name)
    if fresh.get("state") != "running" and fresh.get("state") != "queued":
        print(stop_block(store, name, fresh), end="")
        return 0
    print(record_stop(store, name, by, reason), end="")
    store.terminal_event(name)
    render_md(store, name)
    return 0


def stop(store, name, by="orchestrator", reason="stopped by orchestrator"):
    from .process import kill_tree, signal_task
    valid_name(name)
    meta = store.read(name)
    if not meta:
        raise ValueError("stop: no such task '%s'" % name)
    state = effective(store, name, meta)
    if state == "stopped" and meta.get("state") == "running":
        print(record_stop(store, name, by, reason), end="")
        store.terminal_event(name)
        render_md(store, name)
        return 0
    if state == "queued":
        # N14: an admission-queued owner has not started a turn and never polls
        # control; stop it directly instead of answering "already queued; OK".
        if meta.get("provider_pid"):
            kill_tree(meta["provider_pid"], stamp=meta.get("provider_start", ""), job_name=meta.get("job_name", ""))
        if meta.get("pid"):
            kill_tree(meta["pid"], winpid=meta.get("winpid", ""), stamp="" if not meta.get("core_version") else meta.get("pid_start", ""))
        return _force_record_stop(store, name, by, reason)
    if state not in ("running", "idle", "orphaned", "stalled"):
        if state == "stopped":
            print(stop_block(store, name), end="")
        else:
            print("[agent.sh] %s already %s; OK" % (name, state))
        return 0
    if meta.get("core_version") and owner_alive(meta):
        with Lock(store.path(name, ".inbox")):
            atomic_write(store.path(name, ".control"), json.dumps(dict(action="stop", by=by, reason=reason, generation=meta.get("generation"))))
            signal_task(meta)
        # B8+N5: a live owner normally records its own stop — but bound the wait
        # (stop-snapshot limit plus margin). On expiry, kill the provider tree
        # and the owner ourselves and record the stop once (never twice).
        deadline = time.monotonic() + _stop_wait_seconds()
        forced = False
        while True:
            data = store.read(name)
            if data.get("state") != "running":
                print(stop_block(store, name, data), end="")
                return 0
            if not owner_alive(data):
                break
            if time.monotonic() >= deadline:
                forced = True
                break
            Event().wait(0.1)
        if forced:
            if meta.get("provider_pid"):
                kill_tree(meta["provider_pid"], stamp=meta.get("provider_start", ""), job_name=meta.get("job_name", ""))
            fresh = store.read(name)
            if owner_alive(fresh):
                kill_tree(fresh.get("pid"), winpid=fresh.get("winpid", ""), stamp=fresh.get("pid_start", ""))
            return _force_record_stop(store, name, by, reason)
    if meta.get("provider_pid"):
        kill_tree(meta["provider_pid"], stamp=meta.get("provider_start", ""), job_name=meta.get("job_name", ""))
    elif meta.get("pid"):
        kill_tree(meta["pid"], winpid=meta.get("winpid", ""), stamp="" if not meta.get("core_version") else meta.get("pid_start", ""))
    return _force_record_stop(store, name, by, reason)


def pending_interrupt(store, name, meta):
    """Read the current generation's coalescible request while holding the inbox lock."""
    try:
        request = json.loads(store.path(name, ".control").read_text(encoding="utf-8"))
    except FileNotFoundError:
        # The owner may have claimed this interrupt and still be stopping the
        # previous provider. Its next inbox batch will also include new sends.
        generation, _, serial = str(meta.get("interrupt_active", "")).partition(":")
        if generation and generation == meta.get("generation") and serial.isdecimal():
            return int(serial)
        return None
    except (OSError, ValueError):
        return None
    if (isinstance(request, dict) and request.get("generation") == meta.get("generation")
            and request.get("action") == "interrupt" and request.get("sequence") is None
            and type(request.get("serial")) is int and request["serial"] > 0):
        return request["serial"]
    return None


def request_interrupt_locked(store, name, meta, sequence=None):
    """Publish a generation-bound interrupt under the inbox lock, then wake the owner."""
    from .process import signal_task
    existing = pending_interrupt(store, name, meta) if sequence is None else None
    if existing is not None:
        signal_task(meta)
        return existing
    serial = int(meta.get("interrupt_requested") or 0) + 1
    store.update(name, interrupt_requested=serial)
    atomic_write(store.path(name, ".control"), json.dumps(dict(action="interrupt",
                 generation=meta.get("generation"), serial=serial, sequence=sequence,
                 by="orchestrator", reason="send --now")))
    signal_task(meta)  # A missed wake is covered by the owner's control polling.
    return serial


def await_interrupt(store, name, generation, serial, timeout=5):
    deadline = time.monotonic() + timeout
    sleeper = Event()
    while True:
        meta = store.read(name)
        if meta.get("generation") != generation:
            return False
        if int(meta.get("interrupt_handled") or 0) >= serial:
            return True
        if meta.get("state") != "running" or not owner_alive(meta) or time.monotonic() >= deadline:
            return False
        sleeper.wait(0.05)


def batch_model_effort(store, name, files, provider, model, effort, overrides=None):
    from .message_receipts import rows
    queued = {receipt["sequence"]: receipt["turn_options"] for receipt in rows(store, name)
              if receipt.get("turn_options")}
    options = {}
    for sequence in sorted(int(path.stem) for path in files):
        options.update(queued.get(sequence, {}))
    options.update(overrides or {})
    if options:
        return provider.resolve(options.get("model", model), options.get("effort", effort))
    return model, effort


def immediate_send_blocker(store, name, meta, provider, sequence=None):
    if not provider.supports_interrupt:
        return "%s cannot interrupt this turn; explicitly choose --queue to send after it finishes" % provider.engine
    if not store.session(name, meta):
        return "session id is not available yet; wait for it or explicitly choose --queue"
    if not meta.get("core_version"):
        return "immediate sending requires a Python owner"
    if store.path(name, ".control").exists() and (sequence is not None or not pending_interrupt(store, name, meta)):
        return "another control request is in progress; retry after it is handled"
    return ""


def send(store, ref, text, opts):
    name = store.resolve(ref)
    message_id = opts.get("message_id")
    if message_id:
        from .message_receipts import valid_id
        message_id = valid_id(message_id)
    missing_meta = not store.read(name)
    reviewed_resume(store, name, opts)
    turn_options = {key: opts[key] for key in ("model", "effort") if key in opts}
    flush = opts.get("--flush")
    if_running = opts.get("--if-running")
    live_followup = (if_running and not flush and message_id and opts.get("prompt_file")
                     and os.environ.get("AGENT_LIVE_FOLLOWUP") == "1")
    # A probe and send are separate CLI processes. Fence the observation again
    # inside each inbox lock, even when the replacement still has the same name.
    expected = {field: os.environ[key] for field, key in (
        ("generation", "AGENT_LIVE_FOLLOWUP_GENERATION"), ("pid", "AGENT_LIVE_FOLLOWUP_PID")
    ) if live_followup and key in os.environ}

    def replaced(current):
        return any(not value or str(current.get(field, "")) != value for field, value in expected.items())

    explicit_now = bool(opts.get("--now") or opts.get("--interrupt"))
    selected = opts.get("sequence")
    sequence = selected
    serial = 0
    steer_sequence = None
    task_state = ""
    with Lock(store.path(name, ".inbox")):
        state = effective(store, name)
        task_state = state
        if if_running and state not in ("running", "idle"):
            # The inbox lock keeps the owner from settling between this check and enqueue.
            print("[agent.sh] %s is %s; --if-running sent nothing" % (name, state or "unknown"))
            return 3
        resolved = select_options(store, name, opts)
        from .providers import get_provider
        provider = get_provider(resolved["engine"])
        if not provider.supports_resume:
            raise ValueError("engine '%s' cannot resume (supports_resume=false); start fresh" % resolved["engine"])
        if state in ("running", "idle"):
            if flush and not explicit_now:
                print("[agent.sh] %s running; inbox will drain after turn" % name)
                return 0
            meta = store.read(name)
            if live_followup:
                if replaced(meta):
                    print("[agent.sh] %s was replaced; --if-running sent nothing" % name)
                    return 3
                from .message_receipts import COMMITTED, DISCARDED, receipt_locked
                previous = receipt_locked(store, name, message_id)
                if previous and previous["state"] == DISCARDED:
                    raise ValueError("message id %s was discarded; use a new message id" % message_id)
                if previous and previous["state"] in COMMITTED:
                    # Validate the retry's payload, then reuse the enqueue acknowledgment.
                    receipt = store.enqueue_receipt_locked(name, text, message_id, turn_options)
                    print("[agent.sh] queued (#%s) task=%s" % (receipt["sequence"], name))
                    return 0
            now = bool(explicit_now or (not opts.get("--queue") and (live_followup or not if_running)))
            drain_unavailable = live_followup and meta.get("inbox_drain_available") == "0"
            queued_fallback = False
            # C3 order: steer first (live input channel), then interrupt, then queue.
            steer_attempt = (not flush and not explicit_now and now
                             and (not live_followup or store.session(name, meta))
                             and _steer_wanted(provider, state, meta))
            if now and not steer_attempt:
                blocker = ("owner reached the inbox drain limit" if drain_unavailable else
                           immediate_send_blocker(store, name, meta, provider, sequence=selected))
                if blocker:
                    if explicit_now:
                        raise ValueError(blocker)
                    # C3/M1/M2: a plain send to a live task queues instead of erroring.
                    now = False
                    queued_fallback = not drain_unavailable
            preflight(store, name, opts, False)
            if flush:
                pending, _ = store.batch_locked(name, include_unknown=False, sequence=selected)
                if not pending:
                    raise ValueError("no matching pending messages")
            else:
                receipt = store.enqueue_receipt_locked(name, text, message_id, turn_options)
                sequence = receipt["sequence"]
                queued_event(store, name, receipt)
                from .ux_tracking import record_history
                record_history(store, name, "send", sequence=sequence, now=bool(now), queued=True)
                if not now:
                    if queued_fallback:
                        print("queued (#%s) task=%s delivers when the current turn ends" % (sequence, name))
                    else:
                        print("[agent.sh] queued (#%s) task=%s" % (sequence, name))
                    return 0
                if receipt["delivery_status"] != "pending":
                    print("[agent.sh] message (#%s) task=%s status=%s" % (sequence, name, receipt["delivery_status"]))
                    return 0
            if steer_attempt:
                _append_steer(store, name, text, sequence)
                steer_sequence = sequence
            else:
                try:
                    serial = request_interrupt_locked(store, name, meta, sequence=selected)
                except OSError as error:
                    raise ValueError("could not request interruption for task '%s'; messages remain in the inbox"
                                     % name) from error
    if steer_sequence is not None:
        if _wait_steer_consumed(store, name, steer_sequence):
            # Dedupe by sequence: close the attempt as delivered so the next
            # drain does not deliver the steered message a second time.
            with Lock(store.path(name, ".inbox")):
                current = store.read(name)
                if replaced(current):
                    return 3
                generation = current.get("generation", "")
                paths = [path for path in store.inbox(name) if path.stem.isdigit() and int(path.stem) == steer_sequence]
                if paths and generation:
                    store.begin_delivery_locked(name, paths, generation)
                    store.finish_delivery_locked(name, paths, generation, delivered=True, outcome="steered")
            print("steered (#%s) task=%s" % (steer_sequence, name))
            return 0
        # Unconsumed within ~2s: fall back to interrupt (or queue when the
        # engine cannot interrupt); the inbox line stays for turn-end drain.
        _remove_steer_line(store, name, steer_sequence)
        if not provider.supports_interrupt and not expected:
            print("queued (#%s) task=%s delivers when the current turn ends" % (steer_sequence, name))
            return 0
        with Lock(store.path(name, ".inbox")):
            current = store.read(name)
            if live_followup:
                receipt = receipt_locked(store, name, message_id)
                if replaced(current):
                    # Only retract our own unattempted message, never another launch's delivery.
                    if (receipt and receipt["sequence"] == steer_sequence
                            and receipt["delivery_status"] == "pending"):
                        store.discard_message_locked(name, message_id)
                    print("[agent.sh] %s was replaced; --if-running sent nothing" % name)
                    return 3
                if (not provider.supports_interrupt or current.get("generation") != meta.get("generation")
                        or effective(store, name, current) not in ("running", "idle")
                        or current.get("inbox_drain_available") == "0"
                        or receipt["delivery_status"] != "pending"
                        or immediate_send_blocker(store, name, current, provider, sequence=steer_sequence)):
                    print("[agent.sh] queued (#%s) task=%s" % (steer_sequence, name))
                    return 0
            try:
                serial = request_interrupt_locked(store, name, current, sequence=steer_sequence)
            except OSError as error:
                raise ValueError("could not request interruption for task '%s'; messages remain in the inbox"
                                 % name) from error
    if serial:
        # B7: the receipt is the truth; once enqueued and the interrupt is
        # requested, report success even if the owner has not confirmed yet.
        await_interrupt(store, name, meta.get("generation"), serial)
        print("[agent.sh] resuming%s task=%s" % (" (#%s)" % sequence if sequence else " inbox", name))
        return 0
    if task_state == "orphaned":
        # B6: never start a second provider on a session whose orphaned
        # provider tree is still alive; kill that tree first (as stop does).
        from .process import kill_tree, pid_alive
        meta = store.read(name)
        if meta.get("provider_pid"):
            kill_tree(meta["provider_pid"], stamp=meta.get("provider_start", ""), job_name=meta.get("job_name", ""))
            deadline = time.monotonic() + 5
            while pid_alive(meta["provider_pid"], meta.get("provider_start", "")) and time.monotonic() < deadline:
                Event().wait(0.05)
            if pid_alive(meta["provider_pid"], meta.get("provider_start", "")):
                raise ValueError("orphaned provider for task '%s' could not be stopped; not resuming" % name)
    if missing_meta:
        resolved, provider, model, effort, session = preflight(store, name, opts, True, session_override=ref)
    else:
        resolved, provider, model, effort, session = preflight(store, name, opts, True)
    reviewed_resume(store, name, opts)
    with Lock(store.path(name, ".owner"), timeout=0):
        from .ux_tracking import guard_ownership
        with Lock(store.root / "ownership"):
            guard_ownership(store, name, resolved["dir"], resolved.get("owns", ""), resolved.get("--strict-owns", False))
            from .process import pid_stamp
            resolved["_generation"] = uuid.uuid4().hex
            with Lock(store.path(name, ".inbox")):
                if not opts.get("--flush"):
                    receipt = store.enqueue_receipt_locked(name, text, opts.get("message_id"), turn_options)
                    queued_event(store, name, receipt)
                    from .ux_tracking import record_history
                    record_history(store, name, "send", sequence=receipt["sequence"], now=False, queued=False)
                files, prompt = store.batch_locked(name, include_unknown=not (opts.get("--pending-only") or (flush and explicit_now)),
                                                   sequence=selected)
                if not files:
                    print("[agent.sh] inbox empty: " + name)
                    return 0
                model, effort = batch_model_effort(store, name, files, provider, model, effort, turn_options)
                store.update(name, state="running", core_version="2", exit="", engine=resolved["engine"], session=session,
                             parent=checked_parent(store, name, opts.get("parent", store.read(name).get("parent", "")),
                                                    store.read(name).get("parent", "")),
                             pid=os.getpid(), pid_start=pid_stamp(os.getpid()),
                             winpid=os.getpid() if os.name == "nt" else "", generation=resolved["_generation"],
                             owns=resolved.get("owns", ""), dir=resolved["dir"], control_event="", control_signal="")
                store.begin_delivery_locked(name, files, resolved.get("_generation", ""))
        return execute(store, name, resolved, provider, model, effort, session, prompt, True, files)


def run(store, name, prompt, opts, fresh=False):
    valid_name(name)
    defaults = dict(engine="claude", model="", effort="", dir=os.getcwd(), _new=not fresh)
    defaults.update(opts)
    resolved, provider, model, effort, _ = preflight(store, name, defaults, False)
    if not fresh and effective(store, name) in ("running", "idle", "orphaned"):
        raise ValueError("run: task '%s' is already running; use send" % name)
    if not fresh and store.inbox(name):
        # B9: re-running wipes the log/history but would keep the inbox, delivering
        # stale follow-ups into the new session. Refuse until they are delivered.
        raise ValueError("run: task '%s' has %d undelivered inbox message(s); deliver them first with "
                         "'neoxider send --flush %s' (or 'neoxider clean --purge %s'), then re-run"
                         % (name, len(store.inbox(name)), name, name))
    with Lock(store.path(name, ".owner"), timeout=0):
        from .process import pid_stamp
        from .ux_tracking import guard_ownership, record_history
        with Lock(store.root / "ownership"):
            guard_ownership(store, name, resolved["dir"], opts.get("owns", ""), opts.get("--strict-owns", False))
            create_runtime(store, name, resolved, provider, model, effort)
            resolved["_generation"] = uuid.uuid4().hex
            store.update(name, owns=opts.get("owns", ""), strict_owns=int(bool(opts.get("--strict-owns"))),
                         generation=resolved["_generation"], state="running", engine=resolved["engine"],
                         resolved_model=model, effort=effort, model=model + ("-" + effort if effort else ""),
                         dir=resolved["dir"], pid=os.getpid(), pid_start=pid_stamp(os.getpid()),
                         winpid=os.getpid() if os.name == "nt" else "", control_event="", control_signal="")
        if not fresh:
            atomic_write(store.path(name, ".log"), "")
            for suffix in (".activity.jsonl", ".history.jsonl", ".answer",
                           ".steer.jsonl", ".dialog.jsonl", ".live.json"):
                try:
                    store.path(name, suffix).unlink()
                except FileNotFoundError:
                    pass
            store.update(name, usage_json="", usage_sessions_json="", cost_usd="", api_usd="", api_unpriced_requests="")
        original = store.path(name, ".original.prompt")
        atomic_write(original, prompt)
        store.update(name, original_prompt=original.as_posix(), original_engine=resolved["engine"],
                     original_model=model, original_effort=effort, original_dir=resolved["dir"], task_started_epoch=time.time())
        begin_snapshot(store, name, resolved["dir"], force=True)
        record_history(store, name, "restart" if fresh else "run")
        return execute(store, name, resolved, provider, model, effort, "", prompt, False, [])


def release_delivery(store, name, delivered, generation, outcome):
    """Close a batch attempt without claiming delivery; the queued payload stays."""
    if not delivered:
        return []
    with Lock(store.path(name, ".inbox")):
        return release_delivery_locked(store, name, delivered, generation, outcome)


def release_delivery_locked(store, name, delivered, generation, outcome):
    receipts = store.finish_delivery_locked(name, delivered, generation, delivered=False, outcome=outcome)
    for receipt in receipts:
        store.lifecycle_event(name, "delivery_unknown", dict(receipt_id=receipt["id"],
                              sequence=receipt["sequence"], revision=receipt["rev"]))
    return receipts


def provider_limit_seen(turn_failure, output_filter):
    """Reason text when the provider already reported a blocking usage limit this turn, else ""."""
    from .diagnostics import classify_failure
    if turn_failure is not None and turn_failure.blocking and turn_failure.category == "quota":
        return turn_failure.reason or "provider usage limit"
    text = output_filter.provider_error if output_filter else ""
    if text:
        report = classify_failure(text, source="provider_error")
        if report.blocking and report.category == "quota":
            return text
    return ""


def warn_known_limit(store, engine, model=None):
    """One stderr line when this engine's last reported usage limit has not reset yet (never blocks the run)."""
    from .providers import known_limits
    row = known_limits(store.root, model=model).get(engine)
    if row:
        print("neoxider: warning: %s reported a usage limit (resets %s); this call may fail until then"
              % (engine, row.get("resets") or "unknown"), file=sys.stderr, flush=True)


def checked_parent(store, name, parent, fallback="", limit=256):
    """Parent to record for task NAME, refusing self-parenting and loops.

    A child inherits AGENT_PARENT from the agent that launched it, so a task that restarts
    itself (or a descendant that targets an ancestor) would otherwise write a parent chain
    that leads back to NAME. Such a parent is replaced by FALLBACK (normally the parent already
    recorded) when that one is safe, else dropped (the task becomes a root). An unrelated loop
    further up, a missing parent or an unreadable meta is left as recorded.
    """
    parent = (parent or "").strip()
    if not parent:
        return ""
    if parent == name or _leads_to(store, name, parent, limit):
        fallback = (fallback or "").strip()
        if fallback and fallback != parent and fallback != name and not _leads_to(store, name, fallback, limit):
            return fallback
        return ""
    return parent


def _leads_to(store, name, parent, limit):
    seen, cur = set(), parent
    for _ in range(limit):
        if cur == name:
            return True
        if not cur or cur in seen:
            return False
        seen.add(cur)
        try:
            # Plain meta read: walking ancestors must not trigger store.read()'s pruning.
            from .state import read_meta
            cur = (read_meta(store.path(cur, ".meta")) or {}).get("parent", "")
        except (OSError, ValueError):
            return False
    return False


def _auto_retry_paths(store, name):
    """Inbox paths eligible for the automatic retry at the next turn start (M3).

    At-most-once contract: only messages that were NEVER attempted (queued,
    no attempt row) qualify. A message whose attempt started but never
    confirmed may already have been partly applied, so it stays manual
    (explicit send --flush / restart) with its text kept in the inbox.
    Caller holds the `.inbox` lock.
    """
    from .message_receipts import receipt_locked
    paths = []
    for path in store.inbox(name):
        if not path.stem.isdigit():
            continue
        try:
            record = receipt_locked(store, name, int(path.stem))
        except (OSError, ValueError):
            continue
        if record and record.get("delivery_status") == "pending" and int(record.get("attempts") or 0) == 0:
            paths.append(path)
    return paths


def _admission_slot(store, name):
    """PERF admission control (C7); a no-op until admission.py lands at merge."""
    import contextlib
    if admission is None:
        return contextlib.nullcontext()
    return admission.slot(store, name, store.read(name) or {})


def _dialog_turn_end(store, name, state, code, reason):
    """Fallback dialog turn_end writer (C1/C7).

    PERF's runtime Turn writes turn_end itself unless AGENT_DIALOG_TURN_END=0;
    lifecycle covers that opt-out (and no-ops while dialog.py is absent).
    """
    if os.environ.get("AGENT_DIALOG_TURN_END", "1") != "0":
        return
    try:
        from .dialog import DialogJournal
    except ImportError:
        return
    try:
        DialogJournal(store, name).turn_end(state, code, reason)
    except Exception:
        pass


def _dialog_kwargs(resume, delivered):
    """dialog_source/dialog_sequence for Turn, only if its __init__ accepts them."""
    import inspect
    try:
        params = inspect.signature(Turn.__init__).parameters
    except (TypeError, ValueError):
        return {}
    kwargs = {}
    if "dialog_source" in params:
        kwargs["dialog_source"] = "send" if resume else "run"
    if "dialog_sequence" in params:
        kwargs["dialog_sequence"] = None
        if delivered and len(delivered) == 1 and str(getattr(delivered[0], "stem", "")).isdigit():
            kwargs["dialog_sequence"] = int(delivered[0].stem)
    return kwargs


def _steer_wanted(provider, state, meta=None):
    """C3 steer-first eligibility. The owner's current turn must have an open stream-json stdin
    (`steer_channel=1`, written by runtime.Turn when AGENT_STEER=1 started it), so the sender never
    waits on a turn without a steering channel; AGENT_NO_STEER=1 opts the sender out."""
    if state != "running" or os.environ.get("AGENT_NO_STEER") == "1":
        return False
    if getattr(provider, "supports_steer", False) is not True:
        return False
    return (meta or {}).get("steer_channel") == "1"


def _append_steer(store, name, text, sequence):
    with store.path(name, ".steer.jsonl").open("a", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps({"text": text, "sequence": sequence}, ensure_ascii=False) + "\n")
        out.flush()
        os.fsync(out.fileno())


def _remove_steer_line(store, name, sequence):
    """Drop one sequence's pending steer line (sender fallback to interrupt/queue).

    Under the inbox lock (the owner renames the queue under the same lock,
    so this cannot race a drain): rewrite the file without that sequence's
    line, or remove the file when nothing remains. Torn/invalid lines are
    kept verbatim.
    """
    path = store.path(name, ".steer.jsonl")
    with Lock(store.path(name, ".inbox")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        kept = []
        for line in lines:
            try:
                if json.loads(line).get("sequence") == sequence:
                    continue
            except (ValueError, AttributeError):
                pass
            kept.append(line)
        try:
            if kept:
                temporary = path.with_name(path.name + ".tmp.%s" % os.getpid())
                temporary.write_text("".join(line + "\n" for line in kept), encoding="utf-8", newline="\n")
                os.replace(str(temporary), str(path))
            else:
                path.unlink()
        except OSError:
            pass


def _steer_consumed(store, name, sequence):
    """Consumption evidence: dialog user record for the sequence, or a delivered receipt."""
    try:
        path = store.path(name, ".dialog.jsonl")
        if path.is_file():
            lines = path.read_bytes()[-65536:].decode("utf-8", "replace").splitlines()
            for line in lines:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("kind") == "user" and record.get("sequence") == sequence:
                    return True
    except OSError:
        pass
    try:
        receipt = store.receipt(name, sequence)
        if receipt and receipt.get("delivery_status") == "delivered":
            return True
    except Exception:
        pass
    return False


def _wait_steer_consumed(store, name, sequence, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _steer_consumed(store, name, sequence):
            return True
        Event().wait(0.1)
    return _steer_consumed(store, name, sequence)


def execute(store, name, opts, provider, model, effort, session, prompt, resume, delivered):
    with _admission_slot(store, name):
        return _execute(store, name, opts, provider, model, effort, session, prompt, resume, delivered)


def _execute(store, name, opts, provider, model, effort, session, prompt, resume, delivered):
    from .process import pid_stamp
    from .providers import failure_reason
    started_epoch = time.time()
    generation = opts.get("_generation") or uuid.uuid4().hex
    old = store.read(name)
    quiet_answer = opts.get("ask", False)
    progress_on = not opts.get("--no-progress") and (opts.get("--progress") or enabled(os.environ.get("AGENT_PROGRESS", "0")))
    verbose = not quiet_answer and (opts.get("--verbose") or opts.get("-v"))
    keep_logs = opts.get("--log") or enabled(os.environ.get("AGENT_KEEP_LOGS", "0"))
    notify = opts.get("--notify") or enabled(os.environ.get("AGENT_NOTIFY", "0"))
    offset = store.path(name, ".log").stat().st_size if store.path(name, ".log").exists() else 0
    store.update(name, core_version="2", generation=generation, state="running", exit="", reason="",
                 event_integration="1",
                 engine=provider.engine, model=model + ("-" + effort if effort else ""), resolved_model=model, effort=effort, dir=opts["dir"],
                 pid=os.getpid(), winpid=os.getpid() if os.name == "nt" else "", pid_start=pid_stamp(os.getpid()),
                 session=session, session_log_offset=offset if not resume else old.get("session_log_offset", "0"),
                 detached=int(os.environ.get("AGENT_DETACHED") == "1"), wait_pid="", wait_start="", wait_token="",
                 started=now(), started_epoch=started_epoch,
                 parent=checked_parent(store, name, opts.get("parent", os.environ.get("AGENT_PARENT", old.get("parent", ""))),
                                       old.get("parent", "")),
                 orchestrator=os.environ.get("AGENT_ORCHESTRATOR_ID", old.get("orchestrator", "")), last_send_error="", timeout="", silence="",
                 provider_pid="", provider_start="", job_name="", silence_sec="")
    store.update(name, progress=int(bool(progress_on)), verbose=int(bool(verbose)), keep_logs=int(bool(keep_logs)),
                 notify=int(bool(notify)), activity_epoch=started_epoch, finished_epoch="",
                 task_started_epoch=old.get("task_started_epoch") or started_epoch)
    try:
        store.path(name, ".answer").unlink()
    except FileNotFoundError:
        pass
    store.update(name, failure_json="", partial_result="")
    store.lifecycle_event(name, "born", dict(state="running", engine=provider.engine, session=session))
    begin_snapshot(store, name, opts["dir"])
    scratch_on = not resume and not (opts.get("--no-terse") or opts.get("--verbose"))
    if progress_on or scratch_on:
        # WHY: the worker is told to use .neoxider_agents/scratch/<task>/ (scratch_note) and agents do,
        # so the folder must already carry its "*" .gitignore; --no-terse/--verbose runs get no note
        # and no folder. A read-only workdir must never fail the task.
        try:
            from .workspace import ensure as workspace_ensure
            root = workspace_ensure(opts["dir"])
            if progress_on:
                (root / "progress").mkdir(parents=True, exist_ok=True)
            (root / "scratch" / name).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    warn_known_limit(store, provider.engine, model)
    if not quiet_answer:
        hint = " (progress/log echo off; --progress/-v to enable)" if not progress_on and not verbose else ""
        print("[neoxider] started task=%s engine=%s/%s%s" % (name, provider.engine, model, hint), flush=True)
    try:
        store.path(name, ".stop").unlink()
    except OSError:
        pass
    turns = retries = 0
    max_inbox_turns = number_env("AGENT_INBOX_MAX_TURNS", 32)
    notes = []
    while True:
        augmented = prompt
        if progress_on:
            augmented += progress(name, resume, opts["dir"])
        if not resume and not (opts.get("--no-terse") or opts.get("--verbose")):
            # WHY: --no-terse/--verbose promise the prompt verbatim, so the workspace note rides with the style suffix.
            augmented += TERSE + scratch_note(name)
        header(store, name, "reply" if resume else "run", augmented, "task=%s engine=%s session=%s" % (name, provider.engine, session))
        try:
            # WHY: meta_live() lets .live.json win over meta; the previous turn's sidecar would make
            # this turn look idle with stale activity until the provider prints its first line.
            store.path(name, ".live.json").unlink()
        except OSError:
            pass
        # A turn start is a state transition: stamp activity so a second or later turn of this owner
        # (inbox drain, interrupt + resume) does not read idle until the provider prints.
        store.update(name, activity_epoch=time.time(), inbox_drain_available=int(turns < max_inbox_turns))
        turn = Turn(store, name, provider, model, effort, opts["dir"], session, augmented,
                    opts.get("terminal", False), **_dialog_kwargs(resume, delivered))
        turn_started = time.monotonic()
        try:
            code, output_filter, action, reason, by = turn.run()
        except (OSError, RuntimeError, ValueError) as error:
            code, output_filter, action, reason, by = 3, None, "failure", str(error), "watchdog"
        turn_failure = getattr(turn, "failure", None)
        session = (output_filter.session if output_filter else "") or store.session(name)
        if session:
            store.update(name, session=session)
        answer = output_filter.last_assistant if output_filter else ""
        answer = answer or (last_output(store.path(name, ".log")) if output_filter is None else "")
        save_answer(store, name, output_filter, answer)
        from .running_usage import RUNNING_TOTAL_ENGINES
        if provider.engine in RUNNING_TOTAL_ENGINES:
            # Codex and Junie report the session's running total, not this turn's: keep the latest one per session.
            from .running_usage import record as record_running_usage
            try:
                record_running_usage(store, name, provider.engine, session,
                                     dict(output_filter.usage) if output_filter else {},
                                     output_filter.cost if output_filter else None)
            except (OSError, ValueError):
                pass
        elif output_filter:
            usage = dict(output_filter.usage)
            if usage:
                previous = json.loads(store.read(name).get("usage_json") or "{}")
                for key, value in usage.items():
                    previous[key] = previous.get(key, 0) + value
                store.update(name, usage_json=json.dumps(previous))
            if output_filter.cost is not None:
                store.update(name, cost_usd=float(store.read(name).get("cost_usd") or 0) + output_filter.cost)
        retry_output = "".join(output_filter.raw) if output_filter else answer
        if action == "stop" and code not in (124, 125):
            # WHY: a stop that races a provider usage-limit error (launcher stopped, parent gone) must not
            # replace the real cause with "stopped"; the limit stays the terminal outcome and notifies parents.
            seen = provider_limit_seen(turn_failure, output_filter)
            if seen:
                action, reason, by, code = "failure", seen, "watchdog", 126
        if action == "stop":
            state = "error" if code == 124 else "silent" if code == 125 else "stopped"
            code = code if code in (124, 125) else STOP_EXIT
            from .diagnostics import classify_failure
            from dataclasses import asdict
            failure = classify_failure(reason, code, watchdog="timeout" if code == 124 else "silence" if code == 125 else "cancelled")
            store.update(name, failure_json=json.dumps(asdict(failure)))
            block = record_stop(store, name, by or "orchestrator", reason, code, state, answer, turn.last_activity)
            release_delivery(store, name, delivered, generation, "turn stopped before delivery: " + reason)
            if code == 124:
                store.update(name, timeout=number_env("AGENT_TIMEOUT_SEC", 0))
            if code == 125:
                store.update(name, silence=turn.silence_sec)
            if quiet_answer:
                print_answer(store, name)
                print("neoxider: task=%s state=%s exit=%s; %s" % (name, state, code, reason), file=sys.stderr)
            else:
                print("".join(notes) + block, end="", flush=True)
            render_md(store, name)
            finish_completion(store, name, notify)
            return code
        retry_cause, retry_cap, retry_pause, retry_exact = "", 0, 0, 0
        parsed_error = network_wait = ""
        if code and action != "interrupt":
            if not delivered:
                retry_cause = provider.retry_reason(retry_output, code, session)
                retry_cap = min(provider.retry_limit, number_env("AGENT_RETRIES", provider.retry_limit))
            parsed_error = output_filter.provider_error if output_filter else ""
            # A network wait is only retry evidence after a native exit with no terminal error.
            network_wait = ""
            if (not action and output_filter and output_filter.pending_network_wait
                    and not output_filter.final_failure(code)):
                network_wait = output_filter.pending_network_wait
            if not retry_cause and (action == "failure" or parsed_error or network_wait):
                # WHY: a parsed provider error is terminal for the watchdog, but a fault of the network path
                # (DNS, reset socket) is gone a minute later; without this every task of a wave dies on one blip.
                # A turn that carries queued messages (a restart, a follow-up) is retried too: the provider never
                # finished it, the same batch goes out again and its receipts settle on the final outcome. The
                # first live wave after this landed died exactly there: every task had been restarted with a
                # message, so the `not delivered` rule of the provider retries skipped all seven.
                from .providers import transport_retry_reason
                retry_cause = transport_retry_reason(reason or parsed_error or network_wait)
                # AGENT_RETRIES=0 means an outer caller (the API bridge, a test) owns every retry, so it switches
                # this one off as well unless AGENT_TRANSPORT_RETRIES is set explicitly.
                owned_outside = os.environ.get("AGENT_RETRIES", "").strip() == "0"
                retry_cap = int(number_env("AGENT_TRANSPORT_RETRIES", 0 if owned_outside else 5)) if retry_cause else 0
                # A turn that worked for a while before the fault made progress: it starts a fresh budget, so a
                # long task survives many separate blips while a dead route still stops after the cap.
                if not retry_cause:
                    # A rolling free-tier limit clears by itself within minutes; wait it out a few times with
                    # long pauses before giving the task up as limited.
                    from .providers import free_limit_retry_reason
                    retry_cause = free_limit_retry_reason(reason or parsed_error)
                    retry_cap = int(number_env("AGENT_FREE_LIMIT_RETRIES", 0 if owned_outside else 4)) if retry_cause else 0
                    retry_pause = number_env("AGENT_FREE_LIMIT_DELAY", 300) if retry_cause else 0
                    # WHY: the free limit is not always a short rolling window. On 2026-11-25 the same route
                    # answered `429 provider.free-limit` with `retryAfterMs: 46283000` (12.9 h); four waits of
                    # 5-20 min would hold each worker ~50 min and still end limited. The provider's own hint wins:
                    # beyond AGENT_FREE_LIMIT_MAX_WAIT the task ends limited at once with the reset time, a
                    # shorter hint is waited exactly (plus a few seconds) instead of the growing pause.
                    after = getattr(output_filter, "provider_retry_after", None) if retry_cause else None
                    if after is not None and retry_cap:
                        if after > number_env("AGENT_FREE_LIMIT_MAX_WAIT", 1800):
                            from .providers import free_limit_reset_note
                            note = free_limit_reset_note(after)
                            reason = "%s (%s)" % (reason or parsed_error, note)
                            store.update(name, limit_resets_at=int(time.time() + after))
                            with TailWriter(store.path(name, ".log"), keep_logs) as log:
                                log.write("[agent.sh] NO RETRY: free-tier limit, %s\n" % note)
                            retry_cause, retry_cap, retry_pause = "", 0, 0
                        else:
                            retry_exact = after + 5
                if retry_cause and time.monotonic() - turn_started >= number_env("AGENT_TRANSPORT_RESET_SEC", 300):
                    retries = 0
        if retry_cause and retries >= retry_cap > 0:
            exhausted = "%s; gave up after %s automatic retries" % (retry_cause, retries)
            with TailWriter(store.path(name, ".log"), keep_logs) as log:
                log.write("[agent.sh] RETRIES EXHAUSTED %s/%s: %s\n" % (retries, retry_cap, retry_cause))
            # The provider's own error stays the reason, so the failure keeps its category (tls, network):
            # with only the retry note left, a TLS handshake failure was recorded as `unknown`.
            cause = reason or parsed_error or network_wait
            reason = (cause + " (" + exhausted + ")") if cause else exhausted
            # The owner asked to be told when a worker finally gives up; AGENT_NOTIFY_RETRY_EXHAUSTED=0 mutes it.
            notify = notify or os.environ.get("AGENT_NOTIFY_RETRY_EXHAUSTED", "1") != "0"
        if retry_cause and retries < retry_cap:
            retries += 1
            with TailWriter(store.path(name, ".log"), keep_logs) as log:
                log.write("[agent.sh] RETRY %s/%s after %s\n" % (retries, retry_cap, retry_cause))
            store.update(name, retries=retries, last_retry_reason=retry_cause)
            # A free-tier limit needs minutes, growing with each attempt; every other retry keeps its short backoff.
            pause = retry_exact or (retry_pause * retries if retry_pause else
                                    number_env("AGENT_RETRY_DELAY", provider.retry_delay(retries)))
            if retry_wait(turn, pause):
                resume = bool(session)
                if resume:
                    provider.prepare_resume(session, opts["dir"])
                continue
            action, reason, by = turn.action, turn.reason, turn.by
            if action == "stop":
                block = record_stop(store, name, turn.by or "orchestrator", turn.reason, STOP_EXIT, "stopped", answer, turn.last_activity)
                release_delivery(store, name, delivered, generation, "stopped during retry wait: " + turn.reason)
                if quiet_answer:
                    print_answer(store, name)
                    print("neoxider: task=%s stopped; use neoxider restart %s" % (name, name), file=sys.stderr)
                else:
                    print("".join(notes) + block, end="", flush=True)
                render_md(store, name)
                finish_completion(store, name, notify)
                return STOP_EXIT
        if action != "interrupt" and (action == "failure" or (output_filter and output_filter.final_failure(code))):
            reason = reason or (output_filter.final_failure(code) if output_filter else failure_reason(answer))
            from activity import redact
            reason = redact(reason)
            from .diagnostics import classify_failure
            from dataclasses import asdict, replace
            # Parsed provider errors and the legacy provider-error watchdog are
            # authoritative; generic failed output remains advisory.
            provider_error = bool(output_filter and output_filter.provider_error) or (action == "failure" and code == 126)
            failure = replace(turn_failure, exit_code=code) if turn_failure else classify_failure(
                reason, code, source="provider_error" if provider_error else "raw")
            limited = failure.blocking and failure.category == "quota"
            state = "limited" if limited else "error"
            code = 126 if limited else code or 3
            store.update(name, failure_json=json.dumps(asdict(failure)))
            block = record_stop(store, name, by or "watchdog", reason, code, state, answer, turn.last_activity)
            release_delivery(store, name, delivered, generation, "turn failed before delivery: " + reason)
            from .providers import limit_line, record_limit
            marker = limit_line(name, provider.engine, model + ("-" + effort if effort else ""), reason) if limited else ""
            if limited:
                record_limit(store.root, provider.engine, model + ("-" + effort if effort else ""), reason,
                             resolved_model=model)
            if quiet_answer:
                print_answer(store, name)
                print("neoxider: task=%s %s; %s" % (name, state, reason), file=sys.stderr)
                if marker:
                    print(marker, file=sys.stderr)
            else:
                print("".join(notes) + block, end="", flush=True)
                if marker:
                    print(marker, flush=True)
            render_md(store, name)
            finish_completion(store, name, notify)
            return code
        with Lock(store.path(name, ".inbox")):
            from .runtime import consume_control_locked
            interrupted = []
            interrupt_serial = 0
            interrupt_sequence = None
            if action == "interrupt":
                code = 0
                interrupt_serial = turn.interrupt_serial
                interrupt_sequence = turn.interrupt_sequence
                # Only a current send --now request authorizes replay of this batch.
                interrupted = delivered if interrupt_serial else []
                release_delivery_locked(store, name, delivered, generation, "interrupted; inbox retained")
                delivered = []
            elif not action and not code:
                # The provider may have completed before the owner saw the request.
                # Settle that attempt normally and start the requested follow-up.
                request = consume_control_locked(store, name, generation, only_interrupt=True)
                interrupt_serial = request.get("serial", 0)
                interrupt_sequence = request.get("sequence")
            if code == 0 and action != "interrupt" and not answer.strip():
                code = 3
                reason = "provider returned an empty answer; inspect the working tree (changes may have landed)"
            if delivered:
                receipts = store.finish_delivery_locked(name, delivered, generation, delivered=(code == 0 and action != "interrupt"),
                                             outcome="" if code == 0 else reason or "provider exited %s" % code)
                for receipt in receipts:
                    store.lifecycle_event(name, "delivered" if receipt["delivery_status"] == "delivered" else "delivery_unknown",
                                          dict(receipt_id=receipt["id"], sequence=receipt["sequence"], revision=receipt["rev"]))
            from .message_receipts import cleanup_completed_locked
            cleanup_completed_locked(store, name)
            # M3: a message whose one attempt failed gets one automatic retry at
            # this drain (next turn start); further attempts stay manual.
            if interrupt_sequence is None:
                interrupted = list(interrupted) + [path for path in _auto_retry_paths(store, name)
                                                   if path not in interrupted]
            files, batch = store.batch_locked(name, include_unknown=False, interrupted=interrupted,
                                              sequence=interrupt_sequence)
            if files and code == 0 and turns < max_inbox_turns and session and provider.supports_resume:
                delivered, prompt, resume = files, batch, True
                model, effort = batch_model_effort(store, name, files, provider, model, effort)
                turns += 1
                store.begin_delivery_locked(name, delivered, generation, turn=turns)
                fields = dict(model=model + ("-" + effort if effort else ""), resolved_model=model, effort=effort,
                              inbox_drain_available=int(turns < max_inbox_turns))
                if interrupt_serial:
                    fields.update(interrupt_handled=interrupt_serial, interrupt_active="")
                store.update(name, **fields)
                if action == "interrupt":
                    notes.append("↻ INTERRUPTED+RESUMED task=%s session=%s\n" % (name, session))
                    retries = 0
                _dialog_turn_end(store, name, "done", 0, "")
                continue
            # Unknown attempts remain visible but require an explicit caller retry.
            files = store.inbox(name)
            if code == 0 and not answer.strip():
                code = 3
                reason = "provider returned an empty answer; inspect the working tree (changes may have landed)"
            from .reporting import file_changes
            changes = file_changes(store, name, opts["dir"], freeze=True)
            names = [entry["path"] for entry in changes]
            state = "error" if code else "waiting" if files or looks_waiting(answer) else "done"
            if not code:
                from .providers import clear_limit
                clear_limit(store.root, provider.engine, model=model)
            if code:
                from .diagnostics import classify_failure
                from dataclasses import asdict
                failure = turn_failure or classify_failure(retry_output or reason, code)
                store.update(name, failure_json=json.dumps(asdict(failure)))
            terminal_reason = " ".join((reason or ("provider exited %s" % code if code else "%s undelivered message(s); send --flush %s" % (len(files), name) if files else "")).split())
            _dialog_turn_end(store, name, "error" if code else "done", code, terminal_reason)
            store.terminal_event(name, state=state, exit=code, reason=terminal_reason,
                         files=len(names), changed_count=len(names))
        store.update(name, finished_epoch=time.time())
        if not quiet_answer:
            print("".join(notes), end="")
            if session:
                print("session id: " + session)
            print(MARK)
        print_answer(store, name)
        sys.stdout.flush()
        if not quiet_answer:
            print("[agent.sh] %s task=%s exit=%s files=%s" % (state, name, code, len(names)))
        render_md(store, name)
        finish_completion(store, name, notify)
        return code


def finish_completion(store, name, notify):
    """Publish core evidence before attempting optional housekeeping."""
    meta = store.read(name)
    if meta.get("terminal_intent") and json.loads(meta["terminal_intent"]).get("generation") == meta.get("generation"):
        store.publish_events(name)
    else:
        store.terminal_event(name)
    failure = store.read(name).get("failure_json")
    if failure:
        store.lifecycle_event(name, "error", dict(failure=json.loads(failure)))
    finish_notification(store, name, notify)


def finish_notification(store, name, notify):
    """Best-effort digest/notification only; never creates core lifecycle events."""
    from .logs import record_digest
    meta = store.read(name)
    record_digest(store.path(name, ".activity.jsonl"), "end", "state=%s exit=%s" % (meta.get("state"), meta.get("exit")), meta.get("engine", ""))
    if notify:
        from .notifications import notify_task
        accepted = notify_task(name, meta.get("state", "done"))
        try:
            store.update(name, notification_attempted=1, notification_accepted=int(bool(accepted)))
        except OSError:
            pass


def restart(store, ref, text, opts):
    name = store.resolve(ref)
    meta = store.read(name)
    reviewed_resume(store, name, opts)
    if opts.get("--fresh"):
        if text:
            raise ValueError("--fresh replays the original prompt; omit TEXT")
        path = Path(meta.get("original_prompt", ""))
        if not path.is_file():
            raise ValueError("original prompt unavailable for this legacy task")
        original = path.read_text(encoding="utf-8")
        fresh_opts = dict(opts)
        fresh_opts.update({key: meta.get("original_" + key, "") for key in ("engine", "model", "effort", "dir")})
        preflight(store, name, fresh_opts, False)
        stop(store, name)
        store.update(name, previous_session=store.session(name))
        return run(store, name, original, fresh_opts, fresh=True)
    resolved, provider, _, _, _ = preflight(store, name, opts, False)
    if not provider.supports_resume or not store.session(name):
        raise ValueError("restart requires a resumable session; use restart --fresh")
    stop(store, name)
    return send(store, name, text or DEFAULT_RESTART, opts)
