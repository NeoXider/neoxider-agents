"""One long-lived ACP agent server shared by many task owners (opt-in AGENT_<ENGINE>_TRANSPORT=server).

Kimi and Devin speak the Agent Client Protocol over stdio, and one server process can hold many
sessions. This host owns that stdio, initializes the server once and accepts task owners on a
loopback socket (token from the discovery file). It rewrites JSON-RPC ids per owner and routes by
`sessionId`: responses go to the owner that asked, `session/update` notifications and server requests
(`session/request_permission`) go to the owner of the session, the owner's answers go back to the
server. An owner that disconnects has its running prompts cancelled. With no owner connected for
--idle seconds, or when the server exits, the host stops the server, removes its discovery file and
exits, so a later task starts a fresh one.

    python -m neoxider_agents.acp_host --engine devin --model M --dir DISCOVERY_DIR --key KEY [--idle 300]
"""
import argparse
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


def scrub(env):
    return {key: value for key, value in env.items() if key not in TASK_ENV}


def server_command(engine, model, chat_only=False):
    """(argv, env) of the engine's ACP server, the way the per-task path starts it."""
    provider = get_provider(engine)
    argv, env = provider.acp_server(model, chat_only)
    return list(argv), dict(env or os.environ)


class Peer:
    """One connected task owner."""

    def __init__(self, connection):
        self.connection = connection
        self.reader = connection.makefile("rb")
        self.lock = threading.Lock()
        self.alive = True
        self.sessions = set()
        self.prompting = set()

    def send(self, message):
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.lock:
            if not self.alive:
                return False
            try:
                self.connection.sendall(data)
                return True
            except OSError:
                self.alive = False
                return False

    def close(self):
        self.alive = False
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

    def start_server(self):
        argv, env = server_command(self.engine, self.model, self.chat_only)
        self.server = subprocess.Popen(argv, cwd=str(self.directory), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=scrub(env), **hidden_options())
        threading.Thread(target=self.pump_stderr, daemon=True).start()
        self.write_server({"jsonrpc": "2.0", "id": "host-init", "method": "initialize", "params": INITIALIZE})
        while True:
            line = self.server.stdout.readline()
            if not line:
                raise RuntimeError("%s ACP server ended before initialize" % self.engine)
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
            reply = dict(message, id=owner_id)
            peer.send(reply)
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
    def serve_peer(self, peer):
        try:
            first = peer.reader.readline()
            try:
                hello = json.loads(first.decode("utf-8", "replace"))
            except ValueError:
                return
            if not isinstance(hello, dict) or hello.get("method") != HELLO \
                    or (hello.get("params") or {}).get("token") != self.token:
                peer.send({"jsonrpc": "2.0", "id": hello.get("id") if isinstance(hello, dict) else None,
                           "error": {"code": -32000, "message": "bad host token"}})
                return
            peer.send({"jsonrpc": "2.0", "id": hello.get("id"), "result": {"engine": self.engine, "model": self.model,
                                                                          "pid": os.getpid()}})
            with self.lock:
                self.peers.add(peer)
            for line in peer.reader:
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.route_from_peer(peer, message)
        except OSError:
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

    def drop_peer(self, peer):
        with self.lock:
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
        peer.close()
        for session in running:
            try:
                self.write_server({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session}})
            except OSError:
                pass
        if self.can_close():
            # WHY: a per-task server exits after its turn; a shared one would keep every finished session in
            # memory. Closed sessions stay on disk, and the next turn of that task loads them again.
            for session in closed:
                with self.lock:
                    self.next_id += 1
                    host_id = "close%d" % self.next_id
                try:
                    self.write_server({"jsonrpc": "2.0", "id": host_id, "method": "session/close",
                                       "params": {"sessionId": session}})
                except OSError:
                    pass
        for _, entry in orphans:
            try:
                self.answer_orphan({"id": entry[1], "method": entry[2]})
            except OSError:
                pass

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
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self.serve_peer, args=(Peer(connection),), daemon=True).start()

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
            if not busy and idle_for >= self.idle:
                self.note("idle for %.0fs, stopping" % idle_for)
                self.stopping.set()
                return

    def publish(self):
        from neoxider_agents.process import pid_stamp
        data = {"pid": os.getpid(), "stamp": pid_stamp(os.getpid()), "port": self.listener.getsockname()[1],
                "token": self.token, "key": self.key, "engine": self.engine, "model": self.model,
                "server_pid": self.server.pid, "started": time.time()}
        temporary = self.discovery.with_name(self.discovery.name + ".tmp.%d" % os.getpid())
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(str(temporary), str(self.discovery))

    def unpublish(self):
        try:
            data = json.loads(self.discovery.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid() and data.get("token") == self.token:
                self.discovery.unlink()
        except (OSError, ValueError):
            pass

    def run(self):
        self.directory.mkdir(parents=True, exist_ok=True)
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
                self.server.terminate()
                try:
                    self.server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.server.kill()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m neoxider_agents.acp_host")
    parser.add_argument("--engine", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--dir", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--idle", type=float, default=300.0)
    parser.add_argument("--chat-only", action="store_true")
    options = parser.parse_args(argv)
    directory = Path(options.dir)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / (options.key + ".log")).open("w", encoding="utf-8") as log:
        return Host(options.engine, options.model, directory, options.key, options.idle, options.chat_only, log).run()


if __name__ == "__main__":
    sys.exit(main())
