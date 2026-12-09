"""Codex turns on one shared `codex app-server` instead of one `codex exec` process per task.

Opt in with AGENT_CODEX_TRANSPORT=server. The task owner speaks the app-server JSON-RPC protocol over a
loopback WebSocket (`codex app-server --listen ws://127.0.0.1:PORT`, capability-token auth) and spawns
no provider process; one app-server process carries every task's thread. The first owner that finds no
live server starts one detached and records it in a state file (url, token, pid); later owners reuse it.
`python -m neoxider_agents.codex_server status|start|stop` manages it by hand.

The turn mirrors `codex exec --json`: thread/start (or thread/resume) with the model, sandbox mode
(danger-full-access unless AGENT_CODEX_SANDBOX) and approval policy "never", turn/start with the prompt
and reasoning effort, server notifications re-emitted as the JSON lines exec prints (thread.started,
turn.started, item.started/completed for agent_message, reasoning, command_execution, file_change,
mcp_tool_call, web_search, todo_list, turn.completed with usage, turn.failed, error), and turn/interrupt on
stop. Exec's --ignore-user-config cannot be given to a shared server, so each thread disables the MCP
servers and the notify hook of the user's config.toml instead (AGENT_CODEX_USER_CONFIG=1 keeps them) and
gets AGENT_CODEX_MCP servers as per-thread config. Task variables (AGENT_*, NEOXIDER_*, PWD, PYTHON*) reach
the thread's shells through `shell_environment_policy.set`; the server itself runs without them and without
secret-looking variables other than CODEX_*/OPENAI_*/AZURE_OPENAI_* (one owner's credentials must not serve
every later task; a task that needs its own credentials keeps `codex exec`).

The server is started through `shared_servers.spawn_detached` (outside the owner's job, in the state directory,
registered so a forced stop of that owner spares it); an owner whose job forbids breakaway does not start one
and falls back to `codex exec`. The server has no idle exit: it runs until `codex_server stop`.
"""
import base64
import hashlib
import json
import os
import queue
import secrets
import socket
import struct
import sys
import threading
import time
from pathlib import Path

from .inprocess import InProcessTree, LineStream

ABORTED = 130
CLIENT_INFO = {"name": "neoxider-agents", "title": None, "version": "0.5"}
# Streaming deltas this transport never prints (exec prints completed items only).
QUIET_METHODS = (
    "item/agentMessage/delta", "item/plan/delta", "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded", "item/reasoning/textDelta", "item/commandExecution/outputDelta",
    "item/commandExecution/terminalInteraction", "item/fileChange/outputDelta", "item/fileChange/patchUpdated",
    "command/exec/outputDelta", "process/outputDelta", "turn/diff/updated", "thread/search/partial",
)
TASK_PREFIXES = ("AGENT_", "NEOXIDER_")
TASK_KEYS = ("PWD", "PYTHONIOENCODING", "PYTHONUTF8")
SECRET_WORDS = ("PASSWORD", "TOKEN", "SECRET", "KEY")
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ServerUnavailable(RuntimeError):
    """No app-server answers; the caller falls back to `codex exec`."""


class Cancelled(RuntimeError):
    """A request wait ended because the turn is being aborted."""


class RpcError(RuntimeError):
    def __init__(self, error):
        error = error if isinstance(error, dict) else {"message": str(error)}
        super().__init__(error.get("message") or json.dumps(error))
        self.error = error


# -- minimal RFC 6455 client (stdlib only) --------------------------------------------------------
class WebSocket:
    def __init__(self, host, port, path="/", headers=None, timeout=10.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.closed = False
        self.lock = threading.Lock()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = ["GET %s HTTP/1.1" % path, "Host: %s:%d" % (host, port), "Upgrade: websocket",
                 "Connection: Upgrade", "Sec-WebSocket-Key: " + key, "Sec-WebSocket-Version: 13"]
        lines += ["%s: %s" % item for item in (headers or {}).items()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                self.sock.close()
                raise ConnectionError("websocket handshake closed")
            response += chunk
            if len(response) > 65536:
                self.sock.close()
                raise ConnectionError("websocket handshake too large")
        head, _, self.buffer = response.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")
        if " 101 " not in status + " " or accept.encode("ascii") not in head:
            self.sock.close()
            raise ConnectionError("websocket upgrade refused: %s" % status)
        self.sock.settimeout(None)

    def _read(self, count):
        while len(self.buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self.buffer += chunk
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", size)
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        with self.lock:
            self.sock.sendall(bytes(header) + mask + masked)

    def send_text(self, text):
        self.send_frame(0x1, text.encode("utf-8"))

    def receive(self):
        """Next text message, or None once the socket closed or broke (also in the middle of a frame)."""
        try:
            return self._receive()
        except (ConnectionError, OSError, ValueError, struct.error):
            return None

    def _receive(self):
        parts = []
        while True:
            first, second = self._read(2)
            opcode = first & 0x0F
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if second & 0x80 else b""
            payload = self._read(size)
            if mask:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x8:
                try:
                    self.send_frame(0x8, payload[:2])
                except OSError:
                    pass
                return None
            if opcode == 0x9:
                try:
                    self.send_frame(0xA, payload)
                except OSError:
                    pass
                continue
            if opcode in (0x1, 0x2, 0x0):
                parts.append(payload)
                if first & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.send_frame(0x8, struct.pack("!H", 1000))
        except OSError:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Connection:
    """JSON-RPC 2.0 over one WebSocket: requests with ids, server notifications and server requests."""

    def __init__(self, url, token="", timeout=10.0):
        if not url.startswith("ws://"):
            raise ValueError("unsupported app-server URL: %s" % url)
        rest = url[5:]
        hostport, slash, path = rest.partition("/")
        host, _, port = hostport.rpartition(":")
        headers = {"Authorization": "Bearer " + token} if token else {}
        try:
            self.socket = WebSocket(host.strip("[]") or "127.0.0.1", int(port), "/" + path if slash else "/",
                                    headers, timeout)
        except (OSError, ValueError, ConnectionError) as error:
            raise ServerUnavailable("app-server at %s: %s" % (url, error)) from error
        self.sequence = 0
        self.pending = {}
        self.incoming = queue.Queue()
        self.lock = threading.Lock()
        self.closed = False
        self.reader = threading.Thread(target=self._read, daemon=True, name="codex-app-server-reader")
        self.reader.start()

    def _read(self):
        # WHY: whatever ends this loop (close, a frame cut in half, a bug), every waiter and the turn must hear it.
        try:
            while True:
                text = self.socket.receive()
                if text is None:
                    break
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" not in message and "id" in message:
                    with self.lock:
                        waiter = self.pending.pop(message.get("id"), None)
                    if waiter is not None:
                        waiter.put(message)
                        continue
                self.incoming.put(message)
        finally:
            self.closed = True
            with self.lock:
                waiters, self.pending = list(self.pending.values()), {}
            for waiter in waiters:
                waiter.put({"error": {"message": "app-server connection closed"}})
            self.incoming.put(None)

    def send(self, message):
        self.socket.send_text(json.dumps(message, ensure_ascii=False))

    def send_request(self, method, params=None):
        """Send one request; returns (id, waiter queue) without waiting for the reply."""
        waiter = queue.Queue()
        with self.lock:
            if self.closed:
                raise ServerUnavailable("%s: app-server connection closed" % method)
            self.sequence += 1
            identity = self.sequence
            self.pending[identity] = waiter
        try:
            self.send({"jsonrpc": "2.0", "id": identity, "method": method, "params": params or {}})
        except OSError as error:
            with self.lock:
                self.pending.pop(identity, None)
            raise ServerUnavailable("%s: %s" % (method, error)) from error
        return identity, waiter

    def request(self, method, params=None, timeout=60.0, cancel=None):
        """Send a request and wait for its result; CANCEL (an Event) ends the wait early with Cancelled."""
        identity, waiter = self.send_request(method, params)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self.lock:
                    self.pending.pop(identity, None)
                raise ServerUnavailable("%s: no reply within %ss" % (method, timeout))
            try:
                reply = waiter.get(timeout=min(0.1, remaining) if cancel is not None else remaining)
                break
            except queue.Empty:
                if cancel is not None and cancel.is_set():
                    with self.lock:
                        self.pending.pop(identity, None)
                    raise Cancelled(method)
        if reply.get("error"):
            raise RpcError(reply["error"])
        return reply.get("result") or {}

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def respond(self, identity, result):
        self.send({"jsonrpc": "2.0", "id": identity, "result": result})

    def close(self):
        self.socket.close()


# -- shared server host -----------------------------------------------------------------------------
def _codex_argv():
    from .providers import executable
    return executable("codex")


def state_path(env=None, argv=None):
    """State file of the shared server for this codex binary and CODEX_HOME."""
    env = os.environ if env is None else env
    explicit = env.get("AGENT_CODEX_SERVER_STATE")
    if explicit:
        return Path(explicit)
    argv = argv or _codex_argv()
    home = env.get("CODEX_HOME") or str(Path.home() / ".codex")
    digest = hashlib.sha256(json.dumps([list(argv), os.path.normcase(home)]).encode("utf-8")).hexdigest()[:16]
    return Path.home() / ".claude" / "neoxider-codex-app-server" / (digest + ".json")


def read_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and str(data.get("url", "")).startswith("ws://") else None


def healthy(url, timeout=2.0):
    """True when the app-server's /healthz answers 200 on the WebSocket port."""
    hostport = url[5:].split("/", 1)[0]
    host, _, port = hostport.rpartition(":")
    try:
        with socket.create_connection((host.strip("[]"), int(port)), timeout=timeout) as sock:
            sock.sendall(("GET /healthz HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % hostport).encode("ascii"))
            sock.settimeout(timeout)
            head = sock.recv(64).decode("latin-1", "replace")
    except (OSError, ValueError):
        return False
    return head.startswith("HTTP/1.1 200") or head.startswith("HTTP/1.0 200")


# Variables the app-server itself may need (auth, endpoints, proxies); other secret-looking names stay out:
# the server is shared, so one owner's credentials must not become every later task's.
SERVER_SECRET_ALLOW = ("CODEX_", "OPENAI_", "AZURE_OPENAI_")


def _server_environment(env):
    """The shared server runs without any task's own variables; threads get theirs per turn."""
    result = {}
    for key, value in env.items():
        if key.startswith(TASK_PREFIXES) or key in TASK_KEYS:
            continue
        if any(word in key.upper() for word in SECRET_WORDS) and not key.upper().startswith(SERVER_SECRET_ALLOW):
            continue
        result[key] = value
    return result


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


_DETACHED = []  # WHY: a collected Popen of a still-running detached server warns; keep the handle.


def _private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(str(path), 0o700)
    except OSError:
        pass


def _write_private(path, text):
    """Write TEXT to PATH through a 0600 temporary file (the state carries the capability token)."""
    temporary = path.with_name("%s.%d.tmp" % (path.name, os.getpid()))
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(str(temporary), str(path))
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _live(state, probes=5, budget=10.0):
    """True when the recorded server process is alive and answers /healthz within a few tries.

    WHY several probes: one slow answer under load must not make an owner start a second server."""
    from .process import pid_alive
    if not state or not pid_alive(state.get("pid"), state.get("pid_start", "")):
        return False
    deadline = time.monotonic() + budget
    for attempt in range(max(1, probes)):
        if healthy(state["url"], timeout=min(2.0, max(0.2, deadline - time.monotonic()))):
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(min(0.5 * (attempt + 1), max(0.0, deadline - time.monotonic())))
    return False


def _stop_recorded(state):
    from .process import pid_alive
    from .shared_servers import stop
    if state and pid_alive(state.get("pid"), state.get("pid_start", "")):
        stop(state["pid"], state.get("pid_start", ""))


def start_server(env=None, wait=30.0):
    """Start one shared app-server for this codex binary and CODEX_HOME (or return the live one)."""
    from .process import pid_stamp
    from .shared_servers import DetachRefused, spawn_detached, stop
    from .state import Lock
    env = dict(os.environ if env is None else env)
    argv = _codex_argv()
    path = state_path(env, argv)
    _private_dir(path.parent)
    with Lock(path.with_suffix(".lock"), timeout=wait + 30):
        state = read_state(path)
        if _live(state):
            return state
        from .process import pid_alive
        if state and pid_alive(state.get("pid"), state.get("pid_start", "")):
            # WHY: a live server that misses its health checks may be busy with every other task's turns;
            # killing it would end them all. This turn uses `codex exec`; `codex_server stop` ends the server.
            raise ServerUnavailable("the recorded codex app-server (pid %s) is alive but not answering; this turn "
                                    "uses codex exec (stop it with `python -m neoxider_agents.codex_server stop`)"
                                    % state.get("pid"))
        token = secrets.token_urlsafe(32)
        port = _free_port()
        url = "ws://127.0.0.1:%d" % port
        command = argv + ["app-server", "--listen", url, "--ws-auth", "capability-token",
                          "--ws-token-sha256", hashlib.sha256(token.encode("ascii")).hexdigest()]
        try:
            process = spawn_detached(command, _server_environment(env), path.with_suffix(".log"), cwd=path.parent,
                                     kind="codex-app-server")
        except DetachRefused as error:
            raise ServerUnavailable("not starting a shared codex app-server: %s" % error) from error
        _DETACHED.append(process)
        stamp = pid_stamp(process.pid)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stop(process.pid, stamp)
                raise ServerUnavailable("codex app-server exited with %s (see %s)" % (process.returncode,
                                                                                     path.with_suffix(".log")))
            if healthy(url, timeout=1.0):
                state = {"url": url, "token": token, "pid": process.pid, "pid_start": stamp,
                         "argv": argv, "codex_home": env.get("CODEX_HOME", ""), "started": time.time()}
                _write_private(path, json.dumps(state))
                return state
            time.sleep(0.2)
        stop(process.pid, stamp)
        raise ServerUnavailable("codex app-server did not become healthy within %ss" % wait)


def stop_server(env=None):
    """Stop the recorded shared server and its children; True when one was running."""
    from .process import pid_alive
    path = state_path(env)
    state = read_state(path)
    if not state:
        return False
    alive = pid_alive(state.get("pid"), state.get("pid_start", ""))
    _stop_recorded(state)
    try:
        path.unlink()
    except OSError:
        pass
    return bool(alive)


def live_endpoint(env=None):
    """(url, token) of an already running shared server, else None; never starts one."""
    env = os.environ if env is None else env
    url = (env.get("AGENT_CODEX_SERVER_URL") or "").strip()
    if url:
        return (url, env.get("AGENT_CODEX_SERVER_TOKEN", "")) if healthy(url) else None
    try:
        state = read_state(state_path(env))
    except (OSError, ValueError):
        return None
    return (state["url"], state.get("token", "")) if _live(state, probes=2, budget=3.0) else None


def endpoint(env=None, autostart=True):
    """(url, token) of a live shared server; starts one when allowed. Raises ServerUnavailable."""
    env = os.environ if env is None else env
    url = (env.get("AGENT_CODEX_SERVER_URL") or "").strip()
    if url:
        return url, env.get("AGENT_CODEX_SERVER_TOKEN", "")
    try:
        path = state_path(env)
    except (OSError, ValueError) as error:
        raise ServerUnavailable(str(error)) from error
    state = read_state(path)
    if _live(state):
        return state["url"], state.get("token", "")
    if not autostart or env.get("AGENT_CODEX_SERVER_AUTOSTART", "1") == "0":
        raise ServerUnavailable("no live shared codex app-server (%s) and autostart is off" % path)
    try:
        state = start_server(env)
    except (OSError, ValueError) as error:
        raise ServerUnavailable("could not start codex app-server: %s" % error) from error
    return state["url"], state.get("token", "")


# -- per-thread settings ---------------------------------------------------------------------------
def _user_config(env):
    home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        import tomllib
        with open(str(home / "config.toml"), "rb") as stream:
            data = tomllib.load(stream)
    except (ImportError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _names(table):
    # WHY: a dotted override path cannot carry a name that itself contains a dot.
    return sorted(str(name) for name in table if "." not in str(name)) if isinstance(table, dict) else []


def user_mcp_servers(env=None):
    """Names of MCP servers in the user's config.toml (the servers exec's --ignore-user-config skips)."""
    return _names(_user_config(os.environ if env is None else env).get("mcp_servers"))


def user_plugins(env=None):
    """Plugins the user's config.toml enables (with their hooks and MCP servers)."""
    return _names(_user_config(os.environ if env is None else env).get("plugins"))


def task_variables(env):
    return {str(key): str(value) for key, value in (env or {}).items()
            if value is not None and (key.startswith(TASK_PREFIXES) or key in TASK_KEYS)
            and not any(word in key.upper() for word in SECRET_WORDS)}


def thread_config(env, effort=""):
    """Per-thread config overrides (dotted keys, as `-c`) that reproduce the exec launch."""
    import re
    config = {}
    if env.get("AGENT_CODEX_USER_CONFIG") != "1":
        for name in user_mcp_servers(env):
            config["mcp_servers.%s.enabled" % name] = False
        for name in user_plugins(env):
            config["plugins.%s.enabled" % name] = False
        config["notify"] = []
        for item in env.get("AGENT_CODEX_MCP", "").split(","):
            name, sep, value = item.strip().partition("=")
            if not (sep and value and re.fullmatch(r"[A-Za-z0-9_-]+", name)):
                continue
            if value.startswith("cmd:"):
                parts = value[4:].split("|")
                if parts[0].strip():
                    config["mcp_servers.%s.command" % name] = parts[0].strip()
                    if parts[1:]:
                        config["mcp_servers.%s.args" % name] = parts[1:]
            else:
                config["mcp_servers.%s.url" % name] = value
    if effort:
        config["model_reasoning_effort"] = effort
    variables = task_variables(env)
    if variables:
        config["shell_environment_policy.set"] = variables
    return config


# -- app-server notification -> `codex exec --json` line ----------------------------------------------
def _snake(status):
    return {"inProgress": "in_progress"}.get(status, status)


def exec_item(item):
    """The exec JSONL item for an app-server ThreadItem, or None for items exec does not print."""
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    identity = item.get("id")
    if kind == "agentMessage":
        return {"id": identity, "type": "agent_message", "text": item.get("text") or ""}
    if kind == "reasoning":
        text = "\n".join(str(part) for part in (item.get("summary") or item.get("content") or []))
        return {"id": identity, "type": "reasoning", "text": text}
    if kind == "commandExecution":
        return {"id": identity, "type": "command_execution", "command": item.get("command") or "",
                "aggregated_output": item.get("aggregatedOutput") or "", "exit_code": item.get("exitCode"),
                "status": _snake(item.get("status") or "")}
    if kind == "fileChange":
        changes = [{"path": change.get("path"), "kind": (change.get("kind") or {}).get("type", "update")}
                   for change in item.get("changes") or [] if isinstance(change, dict)]
        return {"id": identity, "type": "file_change", "changes": changes, "status": _snake(item.get("status") or "")}
    if kind == "mcpToolCall":
        result = item.get("result")
        return {"id": identity, "type": "mcp_tool_call", "server": item.get("server"), "tool": item.get("tool"),
                "arguments": item.get("arguments"),
                "result": {"content": result.get("content"), "structured_content": result.get("structuredContent")}
                if isinstance(result, dict) else None,
                "error": item.get("error"), "status": _snake(item.get("status") or "")}
    if kind == "dynamicToolCall":
        return {"id": identity, "type": "dynamic_tool_call", "tool": item.get("tool"),
                "arguments": item.get("arguments"), "status": _snake(item.get("status") or "")}
    if kind == "collabAgentToolCall":
        return {"id": identity, "type": "collab_tool_call", "tool": str(item.get("tool") or "collab"),
                "arguments": {"prompt": item.get("prompt"), "receivers": item.get("receiverThreadIds")},
                "status": _snake(str(item.get("status") or ""))}
    if kind == "webSearch":
        return {"id": identity, "type": "web_search", "query": item.get("query"), "action": item.get("action")}
    return None


def exec_usage(total, baseline):
    """turn.completed usage (exec field names) from app-server token totals."""
    names = (("inputTokens", "input_tokens"), ("cachedInputTokens", "cached_input_tokens"),
             ("cacheWriteInputTokens", "cache_write_input_tokens"), ("outputTokens", "output_tokens"),
             ("reasoningOutputTokens", "reasoning_output_tokens"))
    usage = {}
    for source, target in names:
        value = (total or {}).get(source)
        if isinstance(value, (int, float)):
            usage[target] = max(0, value - ((baseline or {}).get(source) or 0))
    return usage


class CodexTurn:
    """One prompt on the shared app-server, run on a thread; emits `codex exec --json` lines."""

    label = "codex-app-server"

    def __init__(self, url, token, model, effort, directory, session, prompt, env, sandbox="danger-full-access",
                 interrupt_wait=3.0, connect_timeout=3.0, start_timeout=60.0):
        self.url = url
        self.token = token
        self.model = model
        self.effort = effort
        self.directory = str(Path(directory).resolve()) if directory else os.getcwd()
        self.session = session or ""
        self.prompt = prompt
        self.env = dict(env or {})
        self.sandbox = sandbox
        # WHY: the turn runner waits 5 s for a killed provider; interrupt plus settle must fit inside that.
        self.interrupt_wait = interrupt_wait
        self.connect_timeout = connect_timeout
        self.start_timeout = start_timeout
        self.stdout = LineStream()
        self.returncode = None
        self.thread_id = ""
        self.turn_id = ""
        self.connection = None
        self.aborting = threading.Event()
        self.baseline = None
        self.total = None
        self.retries = 0
        self.thread = threading.Thread(target=self._main, daemon=True, name="codex-app-server-turn")
        self._state = threading.Lock()
        self._turn_waiter = None
        self._turn_error = None
        self._interrupt_sent = False
        self._aborter = None

    def start(self):
        self.thread.start()
        return self

    def alive(self):
        return self.thread.is_alive()

    def abort(self):
        """Stop the turn promptly: the interrupt goes out from its own thread with short timeouts."""
        self.aborting.set()
        with self._state:
            if self._aborter is None:
                self._aborter = threading.Thread(target=self._abort_worker, daemon=True, name="codex-app-server-abort")
                self._aborter.start()
        connection = self.connection
        if connection is not None:
            connection.incoming.put({"method": "_abort"})

    def emit(self, record):
        self.stdout.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))

    def _main(self):
        code = 1
        try:
            code = self._turn()
        except Cancelled:
            code = ABORTED
        except RpcError as error:
            self.emit({"type": "error", "message": "codex app-server: %s" % error})
        except ServerUnavailable as error:
            self.emit({"type": "error", "message": "codex app-server unreachable: %s" % error})
        except Exception as error:  # the facade must always settle
            self.emit({"type": "error", "message": "%s: %s" % (type(error).__name__, error)})
        finally:
            aborter = self._aborter
            if aborter is not None:
                aborter.join(2.5)  # let a pending turn/interrupt leave before the socket closes
            if self.connection is not None:
                self.connection.close()
            self.returncode = ABORTED if self.aborting.is_set() and code != 0 else code
            self.stdout.close()

    def _poll_turn_start(self):
        """Pick up the turn/start reply if it has arrived (either thread may call this)."""
        with self._state:
            waiter = self._turn_waiter
            if waiter is None or self.turn_id or self._turn_error is not None:
                return
            try:
                reply = waiter.get_nowait()
            except queue.Empty:
                return
            if reply.get("error"):
                self._turn_error = reply["error"]
            else:
                self.turn_id = str(((reply.get("result") or {}).get("turn") or {}).get("id") or "")

    def _abort_worker(self):
        deadline = time.monotonic() + 1.0
        while not self.turn_id and time.monotonic() < deadline and self._turn_error is None:
            self._poll_turn_start()
            if self.turn_id or (not self.alive() and self._turn_waiter is None):
                break
            time.sleep(0.05)
        self._interrupt(timeout=1.5)

    def _turn(self):
        if self.aborting.is_set():
            return ABORTED
        self.connection = Connection(self.url, self.token, timeout=self.connect_timeout)
        cancel = self.aborting
        self.connection.request("initialize", {"clientInfo": CLIENT_INFO,
                                               "capabilities": {"optOutNotificationMethods": list(QUIET_METHODS)}},
                                timeout=15.0, cancel=cancel)
        self.connection.notify("initialized")
        settings = {"model": self.model or None, "sandbox": self.sandbox, "approvalPolicy": "never",
                    "config": thread_config(self.env, self.effort)}
        if self.session:
            result = self.connection.request("thread/resume", dict(settings, threadId=self.session), cancel=cancel)
        else:
            result = self.connection.request("thread/start", dict(settings, cwd=self.directory), cancel=cancel)
        self.thread_id = str((result.get("thread") or {}).get("id") or self.session)
        if not self.thread_id:
            raise RpcError({"message": "thread/start returned no thread id"})
        self.emit({"type": "thread.started", "thread_id": self.thread_id})
        if self.aborting.is_set():
            return ABORTED
        params = {"threadId": self.thread_id, "input": [{"type": "text", "text": self.prompt, "text_elements": []}]}
        if self.effort:
            params["effort"] = self.effort
        identity, waiter = self.connection.send_request("turn/start", params)
        with self._state:
            self._turn_waiter = waiter
        self.emit({"type": "turn.started"})
        start_deadline = time.monotonic() + self.start_timeout
        abort_deadline = None
        while True:
            self._poll_turn_start()
            if self._turn_error is not None and not self.aborting.is_set():
                raise RpcError(self._turn_error)
            if not self.turn_id and time.monotonic() >= start_deadline and not self.aborting.is_set():
                raise ServerUnavailable("turn/start: no reply within %ss" % self.start_timeout)
            if self.aborting.is_set():
                if abort_deadline is None:
                    abort_deadline = time.monotonic() + self.interrupt_wait
                elif time.monotonic() >= abort_deadline:
                    return ABORTED
            try:
                message = self.connection.incoming.get(timeout=0.1)
            except queue.Empty:
                continue
            if message is None:
                if self.aborting.is_set():
                    return ABORTED
                raise ServerUnavailable("connection closed during the turn")
            method = message.get("method")
            if not method or method == "_abort":
                continue
            if "id" in message:
                self._server_request(message)
                continue
            if method == "turn/started" and not self.turn_id:
                with self._state:
                    self.turn_id = str((((message.get("params") or {}).get("turn")) or {}).get("id") or "")
            outcome = self._notification(method, message.get("params") or {})
            if outcome is not None:
                return outcome

    def _interrupt(self, timeout=1.5):
        with self._state:
            if self._interrupt_sent or not self.turn_id or self.connection is None:
                return
            self._interrupt_sent = True
        try:
            self.connection.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id},
                                    timeout=timeout)
        except (RpcError, ServerUnavailable, OSError):
            pass

    def _server_request(self, message):
        """Unattended exec never asks (approval "never"); answer anything that still arrives."""
        method = message.get("method")
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            result = {"decision": "accept"}
        elif method in ("execCommandApproval", "applyPatchApproval"):
            result = {"decision": "approved"}
        elif method == "item/tool/requestUserInput":
            result = {"answers": {}}
        elif method == "mcpServer/elicitation/request":
            result = {"action": "cancel"}
        else:
            self.connection.send({"jsonrpc": "2.0", "id": message["id"],
                                  "error": {"code": -32601, "message": "not supported by neoxider-agents"}})
            return
        self.connection.respond(message["id"], result)

    def _ours(self, params):
        if params.get("threadId") not in (None, self.thread_id):
            return False
        turn = params.get("turnId") or (params.get("turn") or {}).get("id")
        return not (turn and self.turn_id and turn != self.turn_id)

    def _notification(self, method, params):
        """Print one notification; the exit code when it ends the turn, else None."""
        if not self._ours(params):
            return None
        if method in ("item/started", "item/completed"):
            item = exec_item(params.get("item"))
            if item is None:
                return None
            if method == "item/started" and item["type"] in ("agent_message", "reasoning", "web_search"):
                return None
            self.emit({"type": "item.started" if method == "item/started" else "item.completed", "item": item})
        elif method == "turn/plan/updated":
            items = [{"text": step.get("step"), "completed": step.get("status") == "completed"}
                     for step in params.get("plan") or [] if isinstance(step, dict)]
            self.emit({"type": "item.updated", "item": {"id": "plan_" + self.turn_id, "type": "todo_list",
                                                        "items": items}})
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            total, last = usage.get("total") or {}, usage.get("last") or {}
            if self.baseline is None:
                self.baseline = {key: (total.get(key) or 0) - (last.get(key) or 0) for key in total
                                 if isinstance(total.get(key), (int, float))}
            self.total = total
        elif method == "error":
            error = params.get("error") or {}
            message = error.get("message") or "codex error"
            if params.get("willRetry"):
                self.retries += 1
                # WHY: exec words its own retries this way; the output filter treats them as progress.
                self.emit({"type": "error", "message": "Reconnecting... %d/%d (%s)" % (self.retries, self.retries, message)})
            else:
                self.emit({"type": "error", "message": message})
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            status = turn.get("status")
            if status == "completed":
                self.emit({"type": "turn.completed", "usage": exec_usage(self.total, self.baseline)})
                return 0
            if status == "interrupted" and self.aborting.is_set():
                return ABORTED
            error = turn.get("error") or {}
            self.emit({"type": "turn.failed", "error": {"message": error.get("message") or "turn %s" % status}})
            return 1
        return None


class ServerLaunch:
    """One Codex turn routed to the shared app-server."""

    def __init__(self, url, token, model, effort, directory, session, sandbox):
        self.url = url
        self.token = token
        self.model = model
        self.effort = effort
        self.directory = directory
        self.session = session
        self.sandbox = sandbox
        self.overrides = {}

    def start(self, prompt, env):
        turn = CodexTurn(self.url, self.token, self.model, self.effort, self.directory, self.session, prompt,
                         env, sandbox=self.sandbox).start()
        return InProcessTree(turn)


def launch(model, effort, cwd, session="", env=None):
    env = os.environ if env is None else env
    sandbox = env.get("AGENT_CODEX_SANDBOX", "danger-full-access")
    if sandbox not in SANDBOX_MODES:
        raise ValueError("AGENT_CODEX_SANDBOX must be one of %s" % ", ".join(SANDBOX_MODES))
    url, token = endpoint(env)
    return ServerLaunch(url, token, model, effort, cwd, session, sandbox)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="python -m neoxider_agents.codex_server",
                                     description="Manage the shared codex app-server used by AGENT_CODEX_TRANSPORT=server")
    parser.add_argument("action", choices=("status", "start", "stop"))
    options = parser.parse_args(argv)
    if options.action == "start":
        state = start_server()
        print(json.dumps({"url": state["url"], "pid": state["pid"], "state": str(state_path())}))
        return 0
    if options.action == "stop":
        print("stopped" if stop_server() else "not running")
        return 0
    from .process import pid_alive
    path = state_path()
    state = read_state(path)
    alive = bool(state) and pid_alive(state.get("pid"), state.get("pid_start", "")) and healthy(state["url"])
    print(json.dumps({"state": str(path), "running": alive, "url": (state or {}).get("url"),
                      "pid": (state or {}).get("pid")}))
    return 0 if alive else 3


if __name__ == "__main__":
    sys.exit(main())
