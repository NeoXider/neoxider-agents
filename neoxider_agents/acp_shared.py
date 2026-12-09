"""In-process ACP turns for Kimi and Devin: no per-task Python adapter, optionally one shared server.

AGENT_KIMI_TRANSPORT / AGENT_DEVIN_TRANSPORT select the transport of non-chat-only turns:

- unset: the per-task chain `python -m neoxider_agents.acp` -> `<engine> acp` (unchanged);
- `inprocess`: the task owner drives its own `<engine> acp` child directly (one process less per task);
- `server`: the owner joins one long-lived host per (engine, model, flags) that keeps a single
  `<engine> acp` process for every task (neoxider_agents.acp_host); a host that cannot start falls back
  to the per-task chain for that turn.

The turn is the same exchange as neoxider_agents.acp (initialize, session/new|resume|load,
session/prompt, permissions answered as there) and emits the same JSON lines, so the output filter and
the dialog journal read them unchanged. Stop sends `session/cancel` instead of killing a process.
"""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

from .acp import Adapter, exchange
from .inprocess import InProcessTree, LineStream

ROOT = Path(__file__).resolve().parents[1]
ABORTED = 130
CANCEL_GRACE = 5.0
_started_hosts = []  # WHY: detached hosts outlive this owner; keeping the Popen avoids "still running" noise at exit


class HostUnavailable(RuntimeError):
    """No shared ACP host could be reached or started."""


def mode(engine, env=None):
    env = os.environ if env is None else env
    value = env.get("AGENT_%s_TRANSPORT" % engine.upper(), "").strip().lower()
    return value if value in ("server", "inprocess") else ""


def host_directory(env=None):
    env = os.environ if env is None else env
    if env.get("AGENT_ACP_HOST_DIR"):
        return Path(env["AGENT_ACP_HOST_DIR"])
    return Path(env.get("AGENT_CLI_LOGS") or Path.home() / ".claude/agent-cli-logs") / "acp-hosts"


def host_key(engine, model, chat_only, argv):
    raw = json.dumps([engine, model, bool(chat_only), list(argv)], ensure_ascii=False)
    return "%s-%s" % (engine, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16])


class SocketPipe:
    """A loopback socket shaped like the stdin/stdout pair Adapter talks to."""

    def __init__(self, connection):
        self.connection = connection
        self.file = connection.makefile("rwb")
        self.stdin = self.file
        self.stdout = self.file

    def close(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        for item in (self.file, self.connection):
            try:
                item.close()
            except OSError:
                pass


def read_discovery(directory, key):
    try:
        data = json.loads((Path(directory) / (key + ".json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("port") and data.get("token") else None


def open_host(data, timeout=5.0):
    """Connect and authenticate to a published host; a SocketPipe, or None when it does not answer."""
    from .process import pid_alive
    if not pid_alive(data.get("pid"), data.get("stamp", "")):
        return None
    try:
        connection = socket.create_connection(("127.0.0.1", int(data["port"])), timeout=timeout)
    except (OSError, ValueError):
        return None
    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    pipe = SocketPipe(connection)
    try:
        pipe.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "host/hello",
                                     "params": {"token": data["token"]}}).encode("utf-8") + b"\n")
        pipe.stdin.flush()
        reply = json.loads(pipe.stdout.readline().decode("utf-8", "replace") or "{}")
    except (OSError, ValueError):
        pipe.close()
        return None
    if not isinstance(reply, dict) or reply.get("error") or "result" not in reply:
        pipe.close()
        return None
    connection.settimeout(None)
    return pipe


def spawn_host(engine, model, chat_only, directory, key, env):
    """Start a detached host outside the caller's job when Windows allows it; returns the Popen."""
    from .acp_host import scrub
    argv = [sys.executable, "-m", "neoxider_agents.acp_host", "--engine", engine, "--model", model,
            "--dir", str(directory), "--key", key, "--idle", str(env.get("AGENT_ACP_HOST_IDLE_SEC", "300"))]
    if chat_only:
        argv.append("--chat-only")
    child_env = dict(scrub(env), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
               "cwd": str(ROOT), "env": child_env, "close_fds": True}
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            # WHY: the host outlives the task that started it; inside that task's job it would die with it.
            return subprocess.Popen(argv, creationflags=flags | 0x01000000, **options)  # CREATE_BREAKAWAY_FROM_JOB
        except OSError:
            return subprocess.Popen(argv, creationflags=flags, **options)
    return subprocess.Popen(argv, start_new_session=True, **options)


def connect_host(engine, model, chat_only, argv, env=None, wait=30.0):
    """A SocketPipe to the shared host for this (engine, model, flags), starting the host when needed."""
    from .state import Lock
    env = os.environ if env is None else env
    directory = host_directory(env)
    directory.mkdir(parents=True, exist_ok=True)
    key = host_key(engine, model, chat_only, argv)
    data = read_discovery(directory, key)
    pipe = open_host(data) if data else None
    if pipe:
        return pipe
    with Lock(directory / key, timeout=wait + 5):
        data = read_discovery(directory, key)
        pipe = open_host(data) if data else None
        if pipe:
            return pipe
        process = spawn_host(engine, model, chat_only, directory, key, env)
        _started_hosts.append(process)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise HostUnavailable("%s ACP host exited with %s; see %s" % (engine, process.returncode,
                                                                            directory / (key + ".log")))
            data = read_discovery(directory, key)
            if data and data.get("pid") == process.pid:
                pipe = open_host(data)
                if pipe:
                    return pipe
            time.sleep(0.1)
        raise HostUnavailable("%s ACP host did not publish within %.0fs" % (engine, wait))


class ChildPipe:
    """The task owner's own `<engine> acp` child, in a job that dies with the owner (as the per-task chain)."""

    def __init__(self, argv, cwd, env, on_stderr):
        options = {}
        self.job = None
        if os.name == "nt":
            from .process import hidden_kwargs
            from .windows import Job, ensure_lifetime_job
            ensure_lifetime_job()
            self.job = Job()
            options = hidden_kwargs(False, argv[0], console=True)
            options["creationflags"] |= 4  # CREATE_SUSPENDED: assign before user code runs
        else:
            options["start_new_session"] = True
        self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, close_fds=True, **options)
        if self.job:
            from .windows import resume
            self.job.assign(self.process._handle)
            resume(self.process.pid)
        self.stdin = self.process.stdin
        self.stdout = self.process.stdout
        threading.Thread(target=self.pump, args=(on_stderr,), daemon=True).start()

    def pump(self, on_stderr):
        for line in self.process.stderr:
            on_stderr(line.decode("utf-8", "replace"))

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            if self.job:
                try:
                    self.job.kill()
                except OSError:
                    self.process.kill()
            else:
                self.process.kill()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.job:
            self.job.close()


class AcpTurn:
    """One ACP prompt on a thread inside the task owner; emits the lines neoxider_agents.acp prints."""

    def __init__(self, opener, cwd, prompt, session="", chat_only=False, label="acp"):
        self.opener = opener
        self.cwd = cwd
        self.prompt = prompt
        self.session = session
        self.chat_only = chat_only
        self.label = label
        self.stdout = LineStream()
        self.returncode = None
        self.pipe = None
        self.adapter = None
        self.aborting = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._main, daemon=True, name="%s-acp-turn" % label)

    def start(self):
        self.thread.start()
        return self

    def alive(self):
        return self.thread.is_alive()

    def emit(self, event):
        self.stdout.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))

    def stderr(self, line):
        self.stdout.write(("[%s] %s" % (self.label, line if line.endswith("\n") else line + "\n")).encode("utf-8"))

    def abort(self):
        if self.aborting.is_set():
            return
        self.aborting.set()
        with self.lock:
            adapter, pipe = self.adapter, self.pipe
        if adapter is not None and adapter.session:
            try:
                adapter.cancel()
            except (OSError, ValueError):
                pass
        if pipe is not None:
            # An agent that ignores session/cancel still ends the turn: drop the connection after a grace.
            timer = threading.Timer(CANCEL_GRACE, pipe.close)
            timer.daemon = True
            timer.start()

    def _main(self):
        code = 1
        try:
            pipe = self.opener(self.stderr)
            with self.lock:
                self.pipe = pipe
                self.adapter = Adapter(pipe, self.chat_only, self.label, emitter=self.emit)
            if self.aborting.is_set():
                code = ABORTED
            else:
                result = exchange(self.adapter, self.cwd, self.prompt, self.session, self.label)
                code = ABORTED if self.aborting.is_set() and (result or {}).get("stopReason") == "cancelled" else 0
        except (RuntimeError, OSError, ValueError, HostUnavailable) as error:
            if self.aborting.is_set():
                code = ABORTED
            else:
                self.emit({"type": "error", "message": str(error)})
                code = 1
        finally:
            if self.pipe is not None:
                self.pipe.close()
            self.returncode = code
            self.stdout.close()


class AcpLaunch:
    """What a provider hands the turn runner for an in-process ACP turn."""

    def __init__(self, engine, argv, server_env, cwd, session, transport, chat_only=False, pipe=None, overrides=None):
        self.engine = engine
        self.argv = argv
        self.server_env = server_env
        self.cwd = cwd
        self.session = session
        self.transport = transport
        self.chat_only = chat_only
        self.pipe = pipe
        self.overrides = dict(overrides or {})

    def start(self, prompt, env):
        if self.transport == "server":
            pipe, self.pipe = self.pipe, None
            opener = lambda on_stderr: pipe
        else:
            child_env = dict(env or os.environ)
            for key, value in (self.server_env or {}).items():
                child_env.setdefault(key, value)
            opener = lambda on_stderr: ChildPipe(self.argv, self.cwd, child_env, on_stderr)
        turn = AcpTurn(opener, self.cwd, prompt, self.session, self.chat_only, self.engine).start()
        return InProcessTree(turn)


def launch(provider, model, cwd, session="", chat_only=False, overrides=None, env=None):
    """An AcpLaunch for PROVIDER's engine in the selected transport, or None when the switch is off.

    `server` connects to (or starts) the shared host now, so a host that cannot start raises here and
    the turn runner falls back to the per-task chain."""
    env = os.environ if env is None else env
    selected = mode(provider.engine, env)
    if not selected or chat_only or env.get("AGENT_CHAT_ONLY") == "1":
        return None
    argv, server_env = provider.acp_server(model, False, cwd)
    extra = {key: value for key, value in (server_env or {}).items() if os.environ.get(key) != value}
    if selected == "inprocess":
        return AcpLaunch(provider.engine, argv, extra, cwd, session, selected, overrides=overrides)
    pipe = connect_host(provider.engine, model, False, argv, env)
    return AcpLaunch(provider.engine, argv, extra, cwd, session, selected, pipe=pipe, overrides=overrides)
