"""One provider tree, in-process log pump and interruptible watchdog/control polling."""
import json
import os
import signal
import subprocess
import threading
import time
from collections import deque
from .state import Lock, atomic_write, MARK
from .reporting import now


def private_provider(provider, environment, executable_argv=None):
    """Clone provider methods with a private environment; never change os.environ."""
    import types
    proxy = types.ModuleType("private_os")
    proxy.__dict__.update(os.__dict__)
    proxy.environ = dict(environment)
    methods = {}
    for cls in reversed(type(provider).__mro__):
        for key, value in cls.__dict__.items():
            static = isinstance(value, staticmethod)
            function = value.__func__ if static else value
            if not isinstance(function, types.FunctionType):
                continue
            namespace = dict(function.__globals__, os=proxy)
            if executable_argv is not None:
                namespace["executable"] = lambda engine: list(executable_argv)
            copied = types.FunctionType(function.__code__, namespace, function.__name__,
                                        function.__defaults__, function.__closure__)
            copied.__kwdefaults__ = function.__kwdefaults__
            methods[key] = staticmethod(copied) if static else copied
    private_class = type("PrivateProvider", (type(provider),), methods)
    clone = private_class.__new__(private_class)
    clone.__dict__.update(provider.__dict__)
    return clone


def pinned_argv(meta, manifest):
    import hashlib
    from pathlib import Path
    paths = json.loads(meta.get("runtime_argv") or "[]")
    if not paths or paths[0]["path"] != manifest["executable"]["path"]:
        raise ValueError("retained executable argv missing/mismatched")
    for item in paths:
        path = Path(item["path"])
        if not path.is_absolute() or path.is_symlink() or path.stat().st_nlink > 1 or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError("retained provider executable/script changed")
    return [item["path"] for item in paths]


def number_env(key, default):
    try:
        return max(0, float(os.environ.get(key, default)))
    except ValueError:
        return default


def pipe_closed():
    from .process import stdout_closed
    return stdout_closed()


def consume_control_locked(store, name, generation, only_interrupt=False):
    path = store.path(name, ".control")
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
        action = request.get("action")
        if only_interrupt and action != "interrupt":
            return {}
        # A Windows reader can briefly block deletion. Retry the same request
        # on the next poll and apply it once, after removing it under the lock.
        path.unlink()
    except (OSError, ValueError):
        return {}
    if request.get("generation") == generation and action in ("stop", "interrupt"):
        if (not only_interrupt and action == "interrupt" and request.get("sequence") is None
                and request.get("serial")):
            store.update(name, interrupt_active="%s:%s" % (generation, request["serial"]))
        return request
    return {}


def retry_wait(turn, delay):
    if delay <= 0:
        return True
    from .process import ControlSignal, pid_alive, pid_stamp
    if turn.action == "failure":
        turn.action = None
    parent_stamp = pid_stamp(turn.parent_pid)
    deadline = time.monotonic() + delay
    handlers = {}
    for key in ("SIGTERM", "SIGHUP", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, key, None)
        if sig is not None:
            handlers[sig] = signal.signal(sig, turn._signal)
    try:
        with ControlSignal(turn.name) as control:
            meta = turn.store.read(turn.name)
            next_meta_check = time.monotonic() + 2
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_meta_check:
                    meta = turn.store.read(turn.name)
                    next_meta_check = now + 2
                turn.poll_control(meta)
                if not turn.action and (pipe_closed() or (meta.get("wait_pid") and not pid_alive(meta["wait_pid"], meta.get("wait_start", ""))) or (not os.environ.get("AGENT_DETACHED") and not pid_alive(turn.parent_pid, parent_stamp))):
                    turn.action, turn.reason, turn.by = "stop", "launcher stopped", "user"
                if turn.action:
                    return False
                control.wait(min(0.25, max(0, deadline - time.monotonic())))
        return True
    finally:
        for sig, old in handlers.items():
            signal.signal(sig, old)



def child_lineage(name):
    """Environment the provider process passes on to anything it launches.

    A `neoxider run` started from inside this task's agent reads AGENT_PARENT as its parent
    (lifecycle.execute), so subagent trees of any depth are recorded without the agent having
    to remember `-P`. `stop --all-mine` / `pending` inside the agent then mean "my children".
    AGENT_TASK names the task itself for tools that only need the current task.
    """
    return {"AGENT_PARENT": name, "AGENT_TASK": name}

_ERRORISH = ("error", "failed", "failure", "429", "rate_limit", "rate limit", "quota", "unauthorized",
             "forbidden", "overloaded", "reconnecting", "api_retry", "agent_provider_error",
             "timed out", "timeout", "billing", "usage limit", "context window", "payment",
             "exceeded", "auth", "invalid", "not found", "server_error", "502", "503", "504", "500", "401", "403")


def _errorish(line, event):
    """Cheap guard: only error/stderr-shaped lines reach classify_failure."""
    if isinstance(event, dict):
        tag = event.get("type") or ""
        if tag in ("error", "turn.failed", "retry", "retrying") or "error" in event or event.get("is_error"):
            return True
        if tag == "system" and event.get("subtype") == "api_retry":
            return True
        if tag == "result" and event.get("status") == "error":
            return True
    lowered = line.lower()
    return any(marker in lowered for marker in _ERRORISH)


class Turn:
    def __init__(self, store, name, provider, model, effort, directory, session, prompt, terminal=False,
                 dialog_source=None, dialog_sequence=None):
        self.store, self.name = store, name
        self.provider, self.model, self.effort = provider, model, effort
        self.directory, self.session, self.prompt = directory, session, prompt
        self.terminal = terminal
        from .logs import enabled
        self.verbose = enabled(store.read(name).get("verbose", "0"))
        self.action = None
        self.interrupt_serial = 0
        self.interrupt_sequence = None
        self.reason = ""
        self.by = ""
        self.output = deque(maxlen=32)
        self.last_activity = ""
        self.last_output_time = time.monotonic()
        self.silence_sec = number_env("AGENT_SILENCE_SEC", 0)
        self.tree = None
        self.failure = None
        self.wake = threading.Event()
        self.last_meta_time = 0
        self.last_live_time = 0
        self.dialog = None
        self.dialog_source = dialog_source
        self.dialog_sequence = dialog_sequence
        self._live_filter = None
        self.parent_pid = int(os.environ.get("AGENT_LAUNCHER_PID") or os.getppid())
        if os.name == "nt" and not os.environ.get("AGENT_LAUNCHER_PID"):
            from .windows import processes
            ancestry = {pid: (parent, exe.lower()) for pid, parent, exe in processes()}
            while self.parent_pid in ancestry and ancestry[self.parent_pid][1] in ("py.exe", "pyw.exe"):
                self.parent_pid = ancestry[self.parent_pid][0]

    def _signal(self, signum, frame):
        self.action, self.reason, self.by = "stop", "launcher stopped", "user"
        self.wake.set()

    def apply_control_locked(self, meta):
        if meta.get("state") == "stopped":
            self.action, self.reason, self.by = "stop", meta.get("reason", "stopped by orchestrator"), meta.get("stopped_by", "orchestrator")
            return
        request = consume_control_locked(self.store, self.name, meta.get("generation"))
        if request:
            self.action = request["action"]
            self.reason = request.get("reason", "stopped by orchestrator")
            self.by = request.get("by", "orchestrator")
            if self.action == "interrupt":
                self.interrupt_serial = request.get("serial", 0)
                self.interrupt_sequence = request.get("sequence")

    def poll_control(self, meta):
        if self.action:
            return
        if meta.get("state") == "stopped" or self.store.path(self.name, ".control").exists():
            with Lock(self.store.path(self.name, ".inbox")):
                self.apply_control_locked(self.store.read(self.name))

    def _ensure_dialog(self):
        if self.dialog is None:
            from .dialog import DialogJournal
            self.dialog = DialogJournal(self.store, self.name)
        return self.dialog

    def _write_live(self, output_filter=None, activity=None, force=False):
        """Heartbeat fields to NAME.live.json: no lock, no fsync, >=1s cadence.

        .meta is rewritten only on state transitions (session spawn, terminal
        state); readers merge this sidecar (Store.live) while a task runs.
        """
        now = time.monotonic()
        if not force and now - self.last_live_time < 1.0:
            return False
        self.last_live_time = now
        from activity import redact
        filt = output_filter or self._live_filter
        partial = ""
        tokens = {}
        if filt is not None:
            partial = redact(" ".join(filt.last_assistant[-1200:].split()))
            tokens = dict(getattr(filt, "usage", {}) or {})
        data = {"activity_epoch": time.time(),
                "last_activity": redact(" ".join(str(activity if activity is not None else self.last_activity).split()))[:500],
                "partial_result": partial, "tokens": tokens}
        if filt is not None and getattr(filt, "cost", None) is not None:
            data["cost_usd"] = filt.cost
        path = self.store.path(self.name, ".live.json")
        temporary = path.with_name(path.name + ".tmp.%s" % os.getpid())
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(str(temporary), str(path))
        except OSError:
            try:
                temporary.unlink()
            except OSError:
                pass
            return False
        return True

    def _pump(self, stream, log, output_filter):
        pending = b""
        while True:
            chunk = stream.read1(16384) if hasattr(stream, "read1") else stream.read(16384)
            if not chunk:
                break
            self.last_output_time = time.monotonic()
            pending += chunk
            pieces = pending.split(b"\n")
            pending = pieces.pop()
            for piece in pieces:
                self._line(piece.decode("utf-8", "replace") + "\n", log, output_filter)
        if pending:
            self._line(pending.decode("utf-8", "replace"), log, output_filter)

    def _line(self, line, log, output_filter):
        if line.endswith("\r\n"):
            line = line[:-2] + "\n"
        from .diagnostics import classify_failure
        if self.provider.engine in ("codex", "opencode", "kimi", "devin", "junie", "claude", "glm", "gemini") and line.lstrip().startswith("{"):
            log.write(line)
        # Parse JSON once here and hand the object to the filter (which also
        # exposes it as last_event for the dialog journal).
        stripped = line.strip()
        event, parsed = None, False
        if stripped[:1] in ('{', '[', '"', '-') or stripped[:1].isdigit() or stripped in ("true", "false", "null"):
            try:
                event, parsed = json.loads(stripped), True
            except ValueError:
                event, parsed = None, False
        fragments = output_filter.feed(line, event if parsed else None)
        # Codex's parser owns the retry/terminal distinction. In particular, a
        # Reconnecting 5/5 notice still announces an attempt, not its outcome.
        # Only error-shaped lines pay for failure classification.
        if (self.provider.engine != "codex" or output_filter.provider_error) and _errorish(line, event if parsed else None):
            report = classify_failure(line, source="provider_stream", trusted=True)
            if report.blocking:
                self.failure = report
        for fragment in fragments:
            log.write(fragment)
            if self.verbose:
                print(fragment, end="", flush=True)
            self.output.append(fragment[-4096:])
            if fragment.strip():
                self.last_activity = fragment.strip().splitlines()[-1][:500]
        if output_filter.events:
            kind, detail = output_filter.events[-1]
            self.last_activity = "%s %s" % (kind, detail)
            log.write("[agent-activity] " + self.last_activity + "\n")
        try:
            self._ensure_dialog().feed(output_filter.last_event, line)
        except Exception:
            pass  # the dialog journal must never break a provider turn
        sid = output_filter.session
        if sid and sid != self.session:
            self.session = sid
            self.store.update(self.name, session=sid)
        # Heartbeat fields go to the .live.json sidecar (redacted, throttled
        # to 1s), never through the locked/fsynced .meta rewrite.
        self._live_filter = output_filter
        self._write_live(output_filter)

    def run(self):
        from .process import spawn, ControlSignal, pid_stamp, pid_alive
        from .output import OutputFilter
        from .heartbeat import ToolHeartbeat
        prompt_path = self.store.path(self.name, ".prompt")
        atomic_write(prompt_path, self.prompt)
        meta = self.store.read(self.name)
        profile_root = meta.get("runtime_profile_root")
        provider = self.provider
        if profile_root:
            from .runtime_profiles import RuntimeProfiles
            profiles = RuntimeProfiles(profile_root)
            manifest = profiles.validate(self.name)
            private_env = profiles.environment(self.name, os.environ)
            provider = private_provider(provider, private_env, pinned_argv(meta, manifest))
        argv, overrides = provider.command(self.model, self.effort, self.directory,
                                               session=self.session, chat_only=os.environ.get("AGENT_CHAT_ONLY") == "1")
        env = dict(private_env if profile_root else os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                   PWD=self.directory, AGENT_ACTIVITY_FILE=str(self.store.path(self.name, ".activity.jsonl")), AGENT_TASK=self.name)
        env.update(child_lineage(self.name))
        env.update(overrides)
        signals = {}
        for key in ("SIGTERM", "SIGHUP", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, key, None)
            if sig is not None:
                signals[sig] = signal.signal(sig, self._signal)
        output_filter = OutputFilter(self.provider.engine, task=self.name, logs=self.store.root)
        previous_activity_file = os.environ.get("AGENT_ACTIVITY_FILE")
        os.environ["AGENT_ACTIVITY_FILE"] = str(self.store.path(self.name, ".activity.jsonl"))
        started = time.monotonic()
        parent_stamp = pid_stamp(self.parent_pid)
        code = 0
        control = ControlSignal(self.name)
        try:
            try:
                self._ensure_dialog().begin_turn(self.prompt, source=self.dialog_source,
                                                   sequence=self.dialog_sequence)
            except Exception:
                pass  # the dialog journal must never break a provider turn
            with Lock(self.store.path(self.name, ".inbox")):
                meta = self.store.read(self.name)
                self.apply_control_locked(meta)
                if self.action:
                    return 130, output_filter, self.action, self.reason, self.by
                self.tree = spawn(argv, str(prompt_path), self.directory, env, terminal=self.terminal)
            for sig in signals:
                signal.signal(sig, self._signal)
            self.store.update(self.name, provider_pid=self.tree.pid, provider_start=self.tree.stamp,
                              job_name=self.tree.job_name, control_event=getattr(control, "name", self.name),
                              silence_sec=self.silence_sec)
            if profile_root:
                self.store.update(self.name, runtime_lease=json.dumps(dict(task=self.name,
                    generation=meta.get("generation"), parent=meta.get("parent", ""),
                    owner_pid=meta.get("pid"), owner_start=meta.get("pid_start"),
                    provider_pid=self.tree.pid, provider_start=self.tree.stamp)))
            heartbeat = ToolHeartbeat(self.provider.engine, self.tree.pid)
            from .logs import TailWriter, enabled, record_digest
            with TailWriter(self.store.path(self.name, ".log"), enabled(self.store.read(self.name).get("keep_logs", "0"))) as log:
                pump = threading.Thread(target=self._pump, args=(self.tree.process.stdout, log, output_filter), daemon=True)
                pump.start()
                interval = 0.1
                own_meta = meta
                next_meta_check = time.monotonic() + 2
                timeout = number_env("AGENT_TIMEOUT_SEC", 0)
                if self.provider.engine == "opencode":
                    timeout = number_env("AGENT_OPENCODE_TIMEOUT_SEC", timeout)
                while self.tree.process.poll() is None:
                    now = time.monotonic()
                    if now >= next_meta_check:
                        own_meta = self.store.read(self.name)
                        next_meta_check = now + 2
                    # Control requests still wake the loop and re-read metadata
                    # under the inbox lock, independent of the periodic refresh.
                    self.poll_control(own_meta)
                    if self.action:
                        self.tree.kill()
                        break
                    elapsed = now - started
                    activity = heartbeat.poll()
                    if activity:
                        self.last_output_time = time.monotonic()
                        self.last_activity = activity
                        record_digest(self.store.path(self.name, ".activity.jsonl"), "tool", activity, self.provider.engine)
                        log.write("[agent-activity] " + activity + "\n")
                        log.flush()
                        self._live_filter = output_filter
                        self._write_live(output_filter, activity=activity)
                    # The wall-clock and no-output watchdogs are opt-in.
                    silence = self.silence_sec
                    if timeout and elapsed >= timeout:
                        self.action, self.reason, self.by, code = "stop", "step watchdog timeout", "watchdog", 124
                        log.write("!! TIMEOUT: step exceeded AGENT_TIMEOUT_SEC=%ss and was killed\n" % timeout)
                    elif silence and time.monotonic() - self.last_output_time >= silence:
                        self.action, self.reason, self.by, code = "stop", "no output for %ss (AGENT_SILENCE_SEC)" % silence, "watchdog", 125
                        from .disk_guard import describe, low_volumes, watched_paths
                        low = low_volumes(watched_paths(self.store.root, getattr(self.provider, "engine", "")))
                        if low:
                            self.reason += "; low disk: " + describe(low)
                        log.write("!! SILENT: " + self.reason + "\n")
                    elif self.failure:
                        self.action, self.reason, self.by, code = "failure", self.failure.reason, "watchdog", 126
                    elif output_filter.provider_error:
                        self.action, self.reason, self.by, code = "failure", output_filter.provider_error, "watchdog", 126
                    elif pipe_closed() or (own_meta.get("wait_pid") and not pid_alive(own_meta["wait_pid"], own_meta.get("wait_start", ""))) or (not os.environ.get("AGENT_DETACHED") and not pid_alive(self.parent_pid, parent_stamp)):
                        self.action, self.reason, self.by = "stop", "launcher stopped", "user"
                    if self.action:
                        self.tree.kill()
                        break
                    control.wait(interval)
                    if self.wake.is_set():
                        continue
                    interval = min(0.5, interval + 0.05)
                try:
                    self.tree.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.tree.kill()
                    if self.action == "interrupt":
                        raise RuntimeError("interrupted provider did not exit after process-tree termination")
                # Kill descendants retaining the pipe before waiting for pump EOF.
                pump.join(0.25)
                if pump.is_alive():
                    self.tree.kill()
                    pump.join(2)
                for fragment in output_filter.finish():
                    log.write(fragment)
                log.flush()
            if not code:
                code = self.tree.process.returncode or 0
            return code, output_filter, self.action, self.reason, self.by
        finally:
            if self.dialog is not None and os.environ.get("AGENT_DIALOG_TURN_END", "1") != "0":
                try:
                    dialog_exit = code or (130 if self.action == "stop" else 0)
                    if dialog_exit == 126:
                        dialog_state = "limited"
                    elif self.action == "stop":
                        dialog_state = "stopped"
                    elif self.action == "failure" or dialog_exit:
                        dialog_state = "error"
                    else:
                        dialog_state = "done"
                    self.dialog.turn_end(dialog_state, dialog_exit,
                                         self.reason or ("provider exited %s" % dialog_exit if dialog_exit else ""))
                    self._write_live(output_filter, force=True)
                except Exception:
                    pass  # the dialog journal must never break turn teardown
            if self.tree:
                self.tree.close()
            control.close()
            if previous_activity_file is None:
                os.environ.pop("AGENT_ACTIVITY_FILE", None)
            else:
                os.environ["AGENT_ACTIVITY_FILE"] = previous_activity_file
            for sig, old in signals.items():
                signal.signal(sig, old)
            try:
                prompt_path.unlink()
            except OSError:
                pass
