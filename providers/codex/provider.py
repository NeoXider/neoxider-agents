"""Codex isolated execution, explicit resume model and persistent writer lock."""
import errno
import os
from pathlib import Path
import re
from threading import Event
import time
from neoxider_agents.providers import BaseProvider, CONFLICT, capture, executable


class ResumeBusy(ValueError):
    code = 75


class Provider(BaseProvider):
    supports_model_probe = True
    engine = "codex"
    retry_limit = 1

    def resolve(self, model="", effort=""):
        aliases = {"": "gpt-5.6-terra", "5.6": "gpt-5.6-terra", "5.6-terra": "gpt-5.6-terra",
                   "terra": "gpt-5.6-terra", "default": "gpt-5.6-terra", "5.6-sol": "gpt-5.6-sol", "sol": "gpt-5.6-sol",
                   "5.6-high": "gpt-5.6-sol", "high": "gpt-5.6-sol", "5.6-luna": "gpt-5.6-luna", "luna": "gpt-5.6-luna",
                   "6-sol": "gpt-6-sol", "sol6": "gpt-6-sol", "gpt6-sol": "gpt-6-sol",
                   "6.1-sol": "gpt-6.1-sol", "sol61": "gpt-6.1-sol", "gpt61-sol": "gpt-6.1-sol",
                   "6.2-sol": "gpt-6.2-sol", "sol62": "gpt-6.2-sol", "gpt62-sol": "gpt-6.2-sol",
                   "6-luna": "gpt-6-luna", "luna6": "gpt-6-luna", "gpt6-luna": "gpt-6-luna",
                   "spark": "gpt-5.3-codex-spark", "5.3": "gpt-5.3-codex-spark", "5.3-spark": "gpt-5.3-codex-spark",
                   "codex-spark": "gpt-5.3-codex-spark"}
        return aliases.get(model, model), effort or ("high" if model in ("high", "5.6-high") else "medium")

    def server_wanted(self, chat_only=False):
        """True when turns run on the shared codex app-server (opt-in AGENT_CODEX_TRANSPORT=server).

        Chat-only turns (read-only sandbox, attached images) keep `codex exec`."""
        if os.environ.get("AGENT_CODEX_TRANSPORT", "").strip().lower() != "server":
            return False
        return not (chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1")

    def server_launch(self, model, effort, cwd, session="", chat_only=False):
        """A ServerLaunch on the shared app-server, None when the switch is off.

        Raises codex_server.ServerUnavailable when no server answers and none could be started; the turn
        runner then falls back to `process_command` (`codex exec`)."""
        if not self.server_wanted(chat_only):
            return None
        from neoxider_agents import codex_server
        return codex_server.launch(model, effort, cwd, session, os.environ)

    def command(self, model, effort, cwd, session="", chat_only=False):
        return self.process_command(model, effort, cwd, session=session, chat_only=chat_only)

    def process_command(self, model, effort, cwd, session="", chat_only=False):
        """`codex exec` argv for one turn (the per-task process transport)."""
        import json
        chat_only = chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1"
        args = executable(self.engine) + ["exec"]
        if session:
            args += ["resume"]
        args += ["-m", model]
        if effort:
            args += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        sandbox = "read-only" if chat_only else os.environ.get("AGENT_CODEX_SANDBOX", "danger-full-access")
        args += ["-c", "sandbox_mode=" + json.dumps(sandbox)] if session else ["--sandbox", sandbox]
        if chat_only or os.environ.get("AGENT_CODEX_USER_CONFIG") != "1":
            args += ["--ignore-user-config"]
            if not chat_only:
                for item in os.environ.get("AGENT_CODEX_MCP", "").split(","):
                    name, sep, value = item.strip().partition("=")
                    if sep and value and re.fullmatch(r"[A-Za-z0-9_-]+", name):
                        if value.startswith("cmd:"):
                            parts = value[4:].split("|")
                            command = parts[0].strip()
                            if not command:
                                continue
                            argv = parts[1:]
                            args += ["-c", "mcp_servers.%s.command=%s" % (name, json.dumps(command))]
                            if argv:
                                args += ["-c", "mcp_servers.%s.args=%s" % (name, json.dumps(argv))]
                        else:
                            args += ["-c", "mcp_servers.%s.url=%s" % (name, json.dumps(value))]
                    elif item.strip():
                        import sys
                        print("neoxider: AGENT_CODEX_MCP: skipping malformed entry (want name=url or name=cmd:command|args)", file=sys.stderr)
        args += ["--skip-git-repo-check"]
        if chat_only and os.environ.get("AGENT_MODEL_PROBE") == "1":
            args += ["-c", "features.shell_tool=false", "-c", "features.plugins=false",
                     "-c", "features.remote_plugin=false", "-c", 'web_search="disabled"']
        if not session:
            args += ["-C", str(cwd)]
        if chat_only:
            for image in os.environ.get("AGENT_CODEX_IMAGE_PATHS", "").splitlines():
                if image and os.path.isfile(image):
                    args += ["-i", image]
        args += ["--json"]
        return args + ([session, "-"] if session else ["-"]), {}

    @staticmethod
    def writer_held(session):
        lock = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "thread-writer-locks" / (session + ".lock")
        try:
            stream = lock.open("r+b", buffering=0)
        except FileNotFoundError:
            return False
        except OSError:
            return None
        with stream:
            try:
                if os.name == "nt":
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                return False
            except OSError as exc:
                return True if exc.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", -1)) else None

    def prepare_resume(self, session, cwd):
        if self.server_wanted():
            from neoxider_agents import codex_server
            if codex_server.live_endpoint(os.environ) is not None:
                # WHY: the running shared app-server keeps the threads it ran loaded and may hold their writer
                # lock itself; waiting for it would stall the resume for 30 minutes. Without a live server the
                # turn may still fall back to `codex exec`, so the normal writer wait below applies.
                return ""
        # The writer wait keeps its own 30-min ceiling: AGENT_TIMEOUT_SEC is unset/0 (no step cap) by default.
        writer_wait = os.environ.get("AGENT_CODEX_WRITER_WAIT_SEC", "")
        step_timeout = os.environ.get("AGENT_TIMEOUT_SEC", "")
        step_seconds = int(step_timeout) if step_timeout.isdigit() else 0
        seconds = int(writer_wait) if writer_wait.isdigit() else (step_seconds or 1800)
        start = time.monotonic()
        sleeper = Event()
        pause = 0.1
        while session:
            held = self.writer_held(session)
            if held is None:
                return "Codex thread-writer lock probe unavailable; relying on conflict detection/retry"
            if not held:
                elapsed = int(time.monotonic() - start)
                return "Codex thread writer released after %ss; resume continuing" % elapsed if elapsed else ""
            remaining = seconds - (time.monotonic() - start)
            if remaining <= 0:
                raise ResumeBusy("Codex thread writer still held after bounded %ss wait; no resume was started" % seconds)
            sleeper.wait(min(pause, remaining))
            pause = min(0.5, pause * 2)
        return ""

    def retry_reason(self, text, code, session=""):
        return "Codex thread-writer conflict" if session and CONFLICT.search(text) else ""

    def retry_delay(self, attempt):
        return 0

    def doctor(self):
        info = super().doctor()
        info["limits"] = self._limits()
        if info["available"]:
            info["note"] = ""
            code, login = capture(executable(self.engine) + ["login", "status"])
            if code and not re.search(r"not logged in|logged out|login required", login, re.I):
                info.update(state="timeout" if code == 124 else "error", login="",
                            note="Authentication status unknown: CLI probe failed")
                return info
            info["login"] = login.splitlines()[0] if login else ""
        return info

    @staticmethod
    def _limits():
        import glob
        import json
        import heapq
        import time
        from neoxider_agents.state import tail
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        deadline = min(time.monotonic() + 1.5, float(os.environ.get("AGENT_DIAGNOSTIC_DEADLINE", "inf")))
        recent = []
        scanned = 0
        for path in glob.iglob(str(root / "sessions/**/*.jsonl"), recursive=True):
            if time.monotonic() >= deadline or scanned >= 2048:
                return None  # An incomplete inventory cannot establish the newest session.
            scanned += 1
            try:
                row = (os.path.getmtime(path), path)
            except OSError:
                continue
            if len(recent) < 8:
                heapq.heappush(recent, row)
            elif row > recent[0]:
                heapq.heapreplace(recent, row)
        files = [path for unused, path in sorted(recent, reverse=True)]

        def find(value):
            if isinstance(value, dict):
                if value.get("rate_limits"):
                    return value["rate_limits"]
                for nested in value.values():
                    found = find(nested)
                    if found:
                        return found
            return None
        for path in files:
            if time.monotonic() >= deadline:
                return None
            for line in reversed(tail(path, 1048576).splitlines()):
                if '"rate_limits"' in line:
                    try:
                        limits = find(json.loads(line))
                    except ValueError:
                        continue
                    if isinstance(limits, dict) and any(
                            isinstance(limits.get(key), dict) and limits[key].get("used_percent") is not None
                            for key in ("primary", "secondary")):
                        return dict(limits, source="latest_session")
        return None
