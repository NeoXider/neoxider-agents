"""In-process ACP turns for Kimi and Devin: no per-task Python adapter, optionally one shared server.

AGENT_KIMI_TRANSPORT / AGENT_DEVIN_TRANSPORT select the transport of non-chat-only turns:

- unset: the per-task chain `python -m neoxider_agents.acp` -> `<engine> acp` (unchanged);
- `inprocess`: the task owner drives its own `<engine> acp` child directly (one process less per task);
- `server`: the owner joins one long-lived host per (engine, model, flags) that keeps a single
  `<engine> acp` process for every task (neoxider_agents.acp_host). A host that cannot start, or that
  cannot be started outside this owner's job, raises HostUnavailable at launch and the turn runner falls
  back to the per-task chain; a host that disappears between launch and start makes this turn run its
  own `<engine> acp` child instead.

The turn is the same exchange as neoxider_agents.acp (initialize, session/new|resume|load,
session/prompt, permissions answered as there) and emits the same JSON lines, so the output filter and
the dialog journal read them unchanged. Stop sends `session/cancel` and, if the agent has not finished
within CANCEL_GRACE seconds, drops the connection (or kills the own child), so the runner's 5 s wait
always sees the turn end.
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

from .acp import Adapter, Cancelled, exchange
from .inprocess import InProcessTree, LineStream

ROOT = Path(__file__).resolve().parents[1]
ABORTED = 130
CANCEL_GRACE = 2.5          # < the runner's 5 s wait for a stopped provider
CANCEL_SEND_TIMEOUT = 1.0   # a session/cancel write may block on a full pipe; never wait longer
OPEN_TIMEOUT = 1.5          # connect + hello at turn start, when the host was verified at launch


class HostUnavailable(RuntimeError):
    """No shared ACP host could be reached or started."""


def mode(engine, env=None):
    env = os.environ if env is None else env
    value = env.get("AGENT_%s_TRANSPORT" % engine.upper(), "").strip().lower()
    return value if value in ("server", "inprocess") else ""


def number(env, name, default):
    try:
        value = float(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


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

    kill = close


def read_discovery(directory, key):
    try:
        data = json.loads((Path(directory) / (key + ".json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("port") and data.get("token") else None


def open_host(data, timeout=5.0):
    """Connect and authenticate to a published host; a SocketPipe, or None when it does not answer.

    The host's own pid and stamp from the discovery file decide liveness (a venv python redirector
    makes the pid the starter spawned a parent of the real host)."""
    from .process import pid_alive
    if not data or not pid_alive(data.get("pid"), data.get("stamp", "")):
        return None
    try:
        connection = socket.create_connection(("127.0.0.1", int(data["port"])), timeout=timeout)
    except (OSError, ValueError, TypeError):
        return None
    try:
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    pipe = SocketPipe(connection)
    try:
        pipe.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "host/hello",
                                     "params": {"token": data["token"]}}).encode("utf-8") + b"\n")
        pipe.stdin.flush()
        reply = json.loads(pipe.stdout.readline(65536).decode("utf-8", "replace") or "{}")
    except (OSError, ValueError):
        pipe.close()
        return None
    if not isinstance(reply, dict) or reply.get("error") or "result" not in reply:
        pipe.close()
        return None
    connection.settimeout(None)
    return pipe


def probe_host(data, timeout=5.0):
    pipe = open_host(data, timeout)
    if pipe is None:
        return False
    pipe.close()
    return True


def spawn_host(engine, model, chat_only, directory, key, env):
    """Start a host outside this owner's job (shared_servers); DetachRefused becomes HostUnavailable."""
    from .acp_host import scrub
    from . import shared_servers
    argv = [sys.executable, "-m", "neoxider_agents.acp_host", "--engine", engine, "--model", model,
            "--dir", str(directory), "--key", key, "--idle", str(env.get("AGENT_ACP_HOST_IDLE_SEC", "300"))]
    if chat_only:
        argv.append("--chat-only")
    child_env = dict(scrub(env), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    try:
        return shared_servers.spawn_detached(argv, child_env, log_path=Path(directory) / (key + ".out"),
                                             cwd=ROOT, kind="acp-host")
    except shared_servers.DetachRefused as error:
        raise HostUnavailable("%s ACP host not shared: %s" % (engine, error)) from error


def ensure_host(engine, model, chat_only, argv, env=None):
    """Discovery data of a live, authenticating host for this (engine, model, flags); starts one if needed.

    The owner that starts a host and gives up waiting for it stops that host again."""
    from .acp_host import private_dir
    from .process import pid_stamp
    from .state import Lock
    from . import shared_servers
    env = os.environ if env is None else env
    wait = number(env, "AGENT_ACP_HOST_START_SEC", 30.0)
    directory = private_dir(host_directory(env))
    key = host_key(engine, model, chat_only, argv)
    data = read_discovery(directory, key)
    if data and probe_host(data):
        return data
    with Lock(directory / key, timeout=wait + 10):
        data = read_discovery(directory, key)
        if data and probe_host(data):
            return data
        process = spawn_host(engine, model, chat_only, directory, key, env)
        stamp = pid_stamp(process.pid)
        deadline = time.monotonic() + wait
        try:
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise HostUnavailable("%s ACP host exited with %s; see %s" % (
                        engine, process.returncode, directory / (key + ".log")))
                data = read_discovery(directory, key)
                if data and probe_host(data, timeout=3.0):
                    process = None
                    return data
                time.sleep(0.1)
            raise HostUnavailable("%s ACP host did not publish within %.0fs" % (engine, wait))
        finally:
            if process is not None:
                if process.poll() is None:
                    shared_servers.stop(process.pid, stamp)
                else:
                    shared_servers.unregister(process.pid)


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

    def kill(self):
        """End the child and its tree now (a stop the agent did not honour)."""
        if self.job:
            try:
                self.job.kill()
                return
            except OSError:
                pass
        try:
            self.process.kill()
        except OSError:
            pass

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.kill()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.job:
            self.job.close()
            self.job = None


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
        """Never blocks: the cancel and the forced disconnect run on their own thread."""
        if self.aborting.is_set():
            return
        self.aborting.set()
        threading.Thread(target=self._stop, daemon=True, name="%s-acp-stop" % self.label).start()

    def _stop(self):
        with self.lock:
            adapter = self.adapter
        if adapter is not None and adapter.session:
            sender = threading.Thread(target=self._send_cancel, args=(adapter,), daemon=True)
            sender.start()
            sender.join(CANCEL_SEND_TIMEOUT)
        deadline = time.monotonic() + CANCEL_GRACE
        while self.thread.is_alive() and time.monotonic() < deadline:
            self.thread.join(0.05)
        if self.thread.is_alive():
            with self.lock:
                pipe = self.pipe
            if pipe is not None:
                pipe.kill()

    @staticmethod
    def _send_cancel(adapter):
        try:
            adapter.cancel()
        except (OSError, ValueError):
            pass

    def _main(self):
        code = 1
        try:
            pipe = self.opener(self.stderr)
            with self.lock:
                self.pipe = pipe
                self.adapter = Adapter(pipe, self.chat_only, self.label, emitter=self.emit)
            if self.aborting.is_set():
                raise Cancelled("%s turn stopped while connecting" % self.label)
            result = exchange(self.adapter, self.cwd, self.prompt, self.session, self.label,
                              stopped=self.aborting.is_set)
            code = ABORTED if self.aborting.is_set() and (result or {}).get("stopReason") == "cancelled" else 0
        except Cancelled:
            code = ABORTED
        except (RuntimeError, OSError, ValueError) as error:
            if self.aborting.is_set():
                code = ABORTED
            else:
                self.emit({"type": "error", "message": str(error)})
                code = 1
        finally:
            with self.lock:
                pipe = self.pipe
            if pipe is not None:
                pipe.close()
            self.returncode = code
            self.stdout.close()


class AcpLaunch:
    """What a provider hands the turn runner for an in-process ACP turn; opens nothing until start()."""

    def __init__(self, engine, argv, server_env, cwd, session, transport, chat_only=False, host=None, overrides=None):
        self.engine = engine
        self.argv = argv
        self.server_env = server_env
        self.cwd = cwd
        self.session = session
        self.transport = transport
        self.chat_only = chat_only
        self.host = host
        self.overrides = dict(overrides or {})
        self.closed = False

    def close(self):
        """Release what launch reserved (nothing is held open before start(); kept for the runner's early return)."""
        self.closed = True

    def own_child(self, env, on_stderr):
        child_env = dict(env or os.environ)
        for key, value in (self.server_env or {}).items():
            child_env.setdefault(key, value)
        return ChildPipe(self.argv, self.cwd, child_env, on_stderr)

    def start(self, prompt, env):
        if self.closed:
            raise RuntimeError("ACP launch already closed")
        if self.transport == "server":
            host = self.host

            def opener(on_stderr):
                pipe = open_host(host, OPEN_TIMEOUT)
                if pipe is None and host:
                    # A host that re-published (idle check) or replaced this one gets one fresh look.
                    fresh = read_discovery(host_directory(), host.get("key", ""))
                    if fresh and (fresh.get("pid"), fresh.get("token")) != (host.get("pid"), host.get("token")):
                        pipe = open_host(fresh, OPEN_TIMEOUT)
                if pipe is None:
                    on_stderr("shared ACP host unavailable at turn start; this task runs its own server\n")
                    pipe = self.own_child(env, on_stderr)
                return pipe
        else:
            def opener(on_stderr):
                return self.own_child(env, on_stderr)
        turn = AcpTurn(opener, self.cwd, prompt, self.session, self.chat_only, self.engine).start()
        return InProcessTree(turn)


def launch(provider, model, cwd, session="", chat_only=False, overrides=None, env=None):
    """An AcpLaunch for PROVIDER's engine in the selected transport, or None when the switch is off.

    `server` makes sure a host for this (engine, model, flags) is up now (starting one if needed), so a
    host that cannot start raises here and the turn runner falls back to the per-task chain; the turn's
    own connection is opened in start()."""
    env = os.environ if env is None else env
    selected = mode(provider.engine, env)
    if not selected or chat_only or env.get("AGENT_CHAT_ONLY") == "1":
        return None
    argv, server_env = provider.acp_server(model, False, cwd)
    extra = {key: value for key, value in (server_env or {}).items() if os.environ.get(key) != value}
    if selected == "inprocess":
        return AcpLaunch(provider.engine, argv, extra, cwd, session, selected, overrides=overrides)
    host = ensure_host(provider.engine, model, False, argv, env)
    return AcpLaunch(provider.engine, argv, extra, cwd, session, selected, host=host, overrides=overrides)
