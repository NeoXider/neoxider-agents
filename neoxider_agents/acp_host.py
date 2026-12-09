"""One long-lived ACP agent server shared by many task owners (opt-in AGENT_<ENGINE>_TRANSPORT=server).

Kimi and Devin speak the Agent Client Protocol over stdio, and one server process can hold many
sessions. This host owns that stdio, initializes the server once and accepts task owners on a
loopback socket (token from the discovery file). It rewrites JSON-RPC ids per owner and routes by
`sessionId`: responses go to the owner that asked, `session/update` notifications and server requests
(`session/request_permission`) go to the owner of the session, the owner's answers go back to the
server. An owner that disconnects has its running prompts cancelled and its sessions closed. With no
owner connected for --idle seconds, or when the server exits, the host stops the server, removes its
discovery file and exits, so a later task starts a fresh one.

Every owner has its own writer thread and bounded queue: an owner that stops reading is dropped
instead of stalling the routing of every other session. A server that does not answer `initialize`
within AGENT_ACP_HOST_INIT_SEC (default 30) is killed and the host exits without publishing.

    python -m neoxider_agents.acp_host --engine devin --model M --dir DISCOVERY_DIR --key KEY [--idle 300]
"""
import argparse
import collections
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

from neoxider_agents.acp import INITIALIZE
from neoxider_agents.providers import get_provider, hidden_options

# Per-task variables a shared server must not inherit from whichever task happened to start it.
TASK_ENV = ("AGENT_TASK", "AGENT_PARENT", "AGENT_ACTIVITY_FILE", "AGENT_LAUNCHER_PID", "PWD",
            "NEOXIDER_STAGE_FILES", "AGENT_DETACHED")
HELLO = "host/hello"
HELLO_LIMIT = 8192          # bytes a peer may send before it has authenticated
HELLO_TIMEOUT = 5.0         # seconds a peer has to authenticate
MAX_UNAUTHENTICATED = 16    # connections allowed to be authenticating at once


def number(name, default):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


def scrub(env):
    return {key: value for key, value in env.items() if key not in TASK_ENV}


def private_dir(path):
    """Create PATH (and parents) readable by this user only."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(str(path), 0o700)
    except OSError:
        pass
    return path


def write_private(path, text):
    """Atomically write TEXT to PATH through a 0600 temporary file created exclusively."""
    path = Path(path)
    temporary = path.with_name("%s.%d.%s.tmp" % (path.name, os.getpid(), secrets.token_hex(4)))
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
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


def server_command(engine, model, chat_only=False):
    """(argv, env) of the engine's ACP server, the way the per-task path starts it."""
    provider = get_provider(engine)
    argv, env = provider.acp_server(model, chat_only)
    return list(argv), dict(env or os.environ)


class Peer:
    """One connected task owner with its own writer thread and bounded outgoing queue."""

    def __init__(self, connection, limit_bytes, on_overflow=None):
        self.connection = connection
        self.on_overflow = on_overflow
        self.reader = connection.makefile("rb")
        self.condition = threading.Condition()
        self.queue = collections.deque()
        self.queued = 0
        self.limit = limit_bytes
        self.alive = True
        self.sessions = set()
        self.prompting = set()
        self.writer = threading.Thread(target=self.write_loop, daemon=True)
        self.writer.start()

    def send(self, message):
        """Queue MESSAGE; never blocks. An owner whose queue overflows is disconnected."""
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.condition:
            if not self.alive:
                return False
            if self.queued + len(data) > self.limit:
                overflow = True
            else:
                overflow = False
                self.queue.append(data)
                self.queued += len(data)
                self.condition.notify()
        if overflow:
            if self.on_overflow:
                self.on_overflow(self)
            self.close()
            return False
        return True

    def write_loop(self):
        while True:
            with self.condition:
                while self.alive and not self.queue:
                    self.condition.wait(1.0)
                if not self.alive:
                    return
                data = self.queue.popleft()
                self.queued -= len(data)
            try:
                self.connection.sendall(data)
            except OSError:
                self.close()
                return

    def close(self):
        """Disconnect from any thread: shutting the socket down wakes the reader, which then releases it.

        WHY: closing the buffered reader from another thread would wait for the reader's lock, held by
        the blocked readline; the routing thread that drops a stuck owner must never wait for it."""
        with self.condition:
            self.alive = False
            self.queue.clear()
            self.queued = 0
            self.condition.notify_all()
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def release(self):
        """Close the socket and its reader; only from the peer's own reader thread."""
        self.close()
        for item in (self.reader, self.connection):
            try:
                item.close()
            except OSError:
                pass


class Host:
    def __init__(self, engine, model, directory, key, idle=300.0, chat_only=False, log=None):
        self.engine = engine
        self.model = model
        self.directory = Path(directory)
        self.key = key
        self.idle = idle
        self.chat_only = chat_only
        self.token = secrets.token_hex(16)
        self.lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.next_id = 0
        self.pending = {}           # host id -> (peer, owner id, method, params)
        self.server_requests = {}   # host id -> (peer, server id, method)
        self.owners = {}            # sessionId -> peer
        self.peers = set()
        self.last_seen = time.monotonic()
        self.stopping = threading.Event()
        self.init_result = None
        self.log = log
        self.discovery = self.directory / (key + ".json")
        self.server = None
        self.listener = None
        self.published = False
        self.peer_limit = int(number("AGENT_ACP_HOST_PEER_BUFFER_MB", 16) * 1024 * 1024)
        self.authenticating = threading.BoundedSemaphore(MAX_UNAUTHENTICATED)

    # -- server stdio -----------------------------------------------------------
    def write_server(self, message):
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.write_lock:
            self.server.stdin.write(data)
            self.server.stdin.flush()

    def note(self, text):
        if self.log:
            try:
                self.log.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), text))
                self.log.flush()
            except (OSError, ValueError):
                pass

    def kill_server(self):
        """Kill the engine server with its children (a hung server, or a stop that must not wait)."""
        if self.server is None or self.server.poll() is not None:
            return
        from neoxider_agents.process import kill_tree
        if not kill_tree(self.server.pid):
            try:
                self.server.kill()
            except OSError:
                pass

    def start_server(self):
        argv, env = server_command(self.engine, self.model, self.chat_only)
        self.server = subprocess.Popen(argv, cwd=str(self.directory), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=scrub(env), **hidden_options())
        threading.Thread(target=self.pump_stderr, daemon=True).start()
        deadline = number("AGENT_ACP_HOST_INIT_SEC", 30)
        expired = threading.Event()

        def expire():
            expired.set()
            self.note("server did not answer initialize within %.0fs; killing it" % deadline)
            self.kill_server()

        timer = threading.Timer(deadline, expire)
        timer.daemon = True
        timer.start()
        try:
            self.write_server({"jsonrpc": "2.0", "id": "host-init", "method": "initialize", "params": INITIALIZE})
            while True:
                line = self.server.stdout.readline()
                if not line:
                    raise RuntimeError("%s ACP server %s before initialize" % (
                        self.engine, "timed out" if expired.is_set() else "ended"))
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    self.note("server: " + line.decode("utf-8", "replace").strip())
                    continue
                if isinstance(message, dict) and message.get("id") == "host-init" and "method" not in message:
                    if message.get("error"):
                        raise RuntimeError((message["error"] or {}).get("message") or str(message["error"]))
                    self.init_result = message.get("result") or {}
                    return
        finally:
            timer.cancel()

    def pump_stderr(self):
        for line in self.server.stderr:
            self.note("[%s] %s" % (self.engine, line.decode("utf-8", "replace").rstrip()))

    def read_server(self):
        try:
            for line in self.server.stdout:
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    self.note("server: " + line.decode("utf-8", "replace").strip())
                    continue
                if isinstance(message, dict):
                    self.route_from_server(message)
        finally:
            self.note("server stdout closed")
            self.stopping.set()

    def route_from_server(self, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method is None and "id" in message:
            with self.lock:
                entry = self.pending.pop(message["id"], None)
                if entry is None:
                    return
                peer, owner_id, asked, asked_params = entry
                result = message.get("result") or {}
                session = (result.get("sessionId") if asked == "session/new" else asked_params.get("sessionId"))
                if asked == "session/prompt":
                    peer.prompting.discard(asked_params.get("sessionId"))
                if asked in ("session/new", "session/load", "session/resume") and session and not message.get("error"):
                    self.owners[session] = peer
                    peer.sessions.add(session)
            peer.send(dict(message, id=owner_id))
            return
        session = params.get("sessionId")
        with self.lock:
            peer = self.owners.get(session)
            if peer is not None and not peer.alive:
                peer = None
            if "id" in message:
                if peer is None:
                    self.answer_orphan(message)
                    return
                self.next_id += 1
                host_id = "h%d" % self.next_id
                self.server_requests[host_id] = (peer, message["id"], method)
        if peer is None:
            return
        if "id" in message:
            if not peer.send(dict(message, id=host_id)):
                with self.lock:
                    self.server_requests.pop(host_id, None)
                self.answer_orphan(message)
        else:
            peer.send(message)

    def answer_orphan(self, message):
        """A server request whose session has no live owner: refuse it the way a chat-only run would."""
        if message.get("method") == "session/request_permission":
            self.write_server({"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": {"outcome": "cancelled"}}})
        else:
            self.write_server({"jsonrpc": "2.0", "id": message["id"],
                               "error": {"code": -32601, "message": "Client capability not enabled"}})

    # -- owners -----------------------------------------------------------------
    def authenticate(self, peer):
        """Read the bounded hello within HELLO_TIMEOUT; True when the token matches and the host serves."""
        peer.connection.settimeout(HELLO_TIMEOUT)
        try:
            first = peer.reader.readline(HELLO_LIMIT)
        except OSError:
            return False
        try:
            hello = json.loads(first.decode("utf-8", "replace"))
        except ValueError:
            return False
        ident = hello.get("id") if isinstance(hello, dict) else None
        if not isinstance(hello, dict) or hello.get("method") != HELLO \
                or (hello.get("params") or {}).get("token") != self.token:
            peer.send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": "bad host token"}})
            return False
        with self.lock:
            # WHY: the idle check unpublishes first and then decides under this lock; a peer that
            # authenticates in between either keeps the host alive or is refused, never stranded.
            if self.stopping.is_set():
                peer.send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32001, "message": "host stopping"}})
                return False
            self.peers.add(peer)
            self.last_seen = time.monotonic()
        peer.connection.settimeout(None)
        peer.send({"jsonrpc": "2.0", "id": ident, "result": {"engine": self.engine, "model": self.model,
                                                             "pid": os.getpid()}})
        return True

    def serve_peer(self, peer):
        try:
            try:
                if not self.authenticate(peer):
                    return
            finally:
                self.authenticating.release()
            for line in peer.reader:
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.route_from_peer(peer, message)
        except (OSError, ValueError):
            pass
        finally:
            self.drop_peer(peer)

    def route_from_peer(self, peer, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method is None and "id" in message:
            with self.lock:
                entry = self.server_requests.pop(message["id"], None)
            if entry and entry[0] is peer:
                self.write_server(dict(message, id=entry[1]))
            return
        if method == "initialize" and "id" in message:
            peer.send({"jsonrpc": "2.0", "id": message["id"], "result": self.init_result})
            return
        session = params.get("sessionId")
        with self.lock:
            owner = self.owners.get(session) if session else None
            if session and owner is not None and owner is not peer and owner.alive and method != "session/new":
                if "id" in message:
                    peer.send({"jsonrpc": "2.0", "id": message["id"],
                               "error": {"code": -32000, "message": "session %s is open in another task" % session}})
                return
            if "id" in message:
                self.next_id += 1
                host_id = "c%d" % self.next_id
                self.pending[host_id] = (peer, message["id"], method, params)
                if method in ("session/load", "session/resume") and session:
                    # The server replays history as session/update before it answers: claim the session now.
                    self.owners[session] = peer
                    peer.sessions.add(session)
                if method == "session/prompt" and session:
                    peer.prompting.add(session)
        if "id" in message:
            self.write_server(dict(message, id=host_id))
        elif method == "session/cancel" and session in peer.sessions:
            self.write_server(message)

    def drop_peer(self, peer, release=True):
        """Forget PEER: cancel its running prompts, close its sessions, then disconnect it.

        The bookkeeping runs before the socket is touched, so a drop from the routing side (an owner
        that stopped reading) never waits for that owner's blocked reader. Idempotent."""
        with self.lock:
            known = peer in self.peers
            self.peers.discard(peer)
            running = list(peer.prompting)
            closed = []
            for session in list(peer.sessions):
                if self.owners.get(session) is peer:
                    del self.owners[session]
                    closed.append(session)
            for key, entry in list(self.pending.items()):
                if entry[0] is peer:
                    del self.pending[key]
            orphans = [(key, entry) for key, entry in self.server_requests.items() if entry[0] is peer]
            for key, _ in orphans:
                del self.server_requests[key]
            self.last_seen = time.monotonic()
        if not known or self.server is None:
            (peer.release if release else peer.close)()
            return
        try:
            for session in running:
                self.write_server({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session}})
            for _, entry in orphans:
                self.answer_orphan({"id": entry[1], "method": entry[2]})
            if self.can_close():
                # WHY: a per-task server exits after its turn; a shared one would keep every finished session in
                # memory. Closed sessions stay on disk, and the next turn of that task loads them again.
                for session in closed:
                    with self.lock:
                        self.next_id += 1
                        host_id = "close%d" % self.next_id
                    self.write_server({"jsonrpc": "2.0", "id": host_id, "method": "session/close",
                                       "params": {"sessionId": session}})
        except (OSError, ValueError):
            pass
        (peer.release if release else peer.close)()

    def overflowed(self, peer):
        self.note("dropping an owner that stopped reading (%d bytes queued)" % peer.queued)
        # WHY: called on the routing thread; the drop writes to the server and must not run inline.
        threading.Thread(target=self.drop_peer, args=(peer, False), daemon=True).start()

    def can_close(self):
        capabilities = (self.init_result or {}).get("agentCapabilities") or {}
        if os.environ.get("AGENT_ACP_HOST_KEEP_SESSIONS") == "1":
            return False
        return (capabilities.get("sessionCapabilities") or {}).get("close") is not None

    def accept(self):
        while not self.stopping.is_set():
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            if not self.authenticating.acquire(blocking=False):
                # Too many connections still authenticating: refuse instead of growing threads.
                try:
                    connection.close()
                except OSError:
                    pass
                continue
            try:
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                peer = Peer(connection, self.peer_limit, self.overflowed)
                threading.Thread(target=self.serve_peer, args=(peer,), daemon=True).start()
            except (OSError, RuntimeError):
                self.authenticating.release()
                try:
                    connection.close()
                except OSError:
                    pass

    def watch(self):
        while not self.stopping.wait(1.0):
            if self.server.poll() is not None:
                self.note("server exited with %s" % self.server.returncode)
                self.stopping.set()
                return
            with self.lock:
                busy = bool(self.peers) or bool(self.pending)
                if busy:
                    self.last_seen = time.monotonic()
                idle_for = time.monotonic() - self.last_seen
            if busy or idle_for < self.idle:
                continue
            # Unpublish before deciding, then decide under the lock: an owner that read the discovery
            # file a moment ago is either already a peer (keep serving) or refused with "host stopping".
            self.unpublish()
            with self.lock:
                if self.peers or self.pending:
                    self.publish()
                    continue
                self.stopping.set()
            self.note("idle for %.0fs, stopping" % idle_for)
            return

    def publish(self):
        from neoxider_agents.process import pid_stamp
        data = {"pid": os.getpid(), "stamp": pid_stamp(os.getpid()), "port": self.listener.getsockname()[1],
                "token": self.token, "key": self.key, "engine": self.engine, "model": self.model,
                "server_pid": self.server.pid, "started": time.time()}
        write_private(self.discovery, json.dumps(data))
        self.published = True

    def unpublish(self):
        try:
            data = json.loads(self.discovery.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid() and data.get("token") == self.token:
                self.discovery.unlink()
        except (OSError, ValueError):
            pass
        self.published = False

    def run(self):
        from neoxider_agents import shared_servers
        private_dir(self.directory)
        # WHY: the starter registered the pid it spawned; a venv redirector can make that a parent of this
        # process, so the host registers itself too and a forced stop of an owner never reaches it.
        shared_servers.register(os.getpid(), "acp-host")
        try:
            self.start_server()
            self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.listener.bind(("127.0.0.1", 0))
            self.listener.listen(64)
            threading.Thread(target=self.read_server, daemon=True).start()
            threading.Thread(target=self.accept, daemon=True).start()
            self.publish()
            self.note("serving %s %s on %s" % (self.engine, self.model, self.listener.getsockname()[1]))
            self.watch()
            return 0
        except (OSError, RuntimeError, ValueError) as error:
            self.note("host failed: %s" % error)
            return 1
        finally:
            self.unpublish()
            self.shutdown()
            shared_servers.unregister(os.getpid())

    def shutdown(self):
        self.stopping.set()
        if self.listener is not None:
            try:
                self.listener.close()
            except OSError:
                pass
        with self.lock:
            peers = list(self.peers)
        for peer in peers:
            peer.close()
        if self.server is not None and self.server.poll() is None:
            try:
                self.server.stdin.close()
            except OSError:
                pass
            try:
                self.server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.kill_server()
                try:
                    self.server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m neoxider_agents.acp_host")
    parser.add_argument("--engine", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--dir", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--idle", type=float, default=300.0)
    parser.add_argument("--chat-only", action="store_true")
    options = parser.parse_args(argv)
    directory = private_dir(options.dir)
    log_path = directory / (options.key + ".log")
    fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as log:
        return Host(options.engine, options.model, directory, options.key, options.idle, options.chat_only, log).run()


if __name__ == "__main__":
    sys.exit(main())
