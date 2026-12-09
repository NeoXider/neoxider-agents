"""Codex shared app-server transport (AGENT_CODEX_TRANSPORT=server) against a fake app-server.

The fake speaks the slice of the app-server protocol the transport uses over a loopback WebSocket:
/healthz, Bearer capability-token auth, initialize/initialized, thread/start, thread/resume, turn/start,
turn/interrupt, server notifications (item/started, item/completed, thread/tokenUsage/updated, error,
turn/plan/updated, turn/completed) and one server request (command approval). Each test scripts the
notifications one turn produces and checks the `codex exec --json` lines, exit code and requests.
"""
import base64
import hashlib
import json
import os
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import codex_server
from neoxider_agents.output import OutputFilter
from neoxider_agents.providers import get_provider
from neoxider_agents.runtime import Turn
from neoxider_agents.state import Store
from activity import close_activity_writers

TOKEN = "fake-capability-token"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_REGISTRY = {}


def setUpModule():
    # WHY: servers started by these tests register in a throwaway registry, never the user's.
    _REGISTRY["temp"] = tempfile.TemporaryDirectory(prefix="cxregistry-")
    _REGISTRY["patch"] = mock.patch.dict(os.environ, {"AGENT_SHARED_SERVER_REGISTRY": _REGISTRY["temp"].name})
    _REGISTRY["patch"].start()


def tearDownModule():
    _REGISTRY["patch"].stop()
    _REGISTRY["temp"].cleanup()


def half_frame_and_close(server, client, thread_id, turn_id):
    """The server dies in the middle of a frame (header says 100 bytes, 10 arrive)."""
    client.sock.sendall(bytes([0x81, 100]) + b"x" * 10)
    client.sock.close()


def spawn_in_job(argv, env, log_path=None, cwd=None, kind="server"):
    """shared_servers.spawn_detached without CREATE_BREAKAWAY_FROM_JOB (the test runner's job forbids it)."""
    import subprocess
    from neoxider_agents import shared_servers
    log = open(str(log_path), "ab") if log_path else None
    try:
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
        process = subprocess.Popen(argv, env=env, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL,
                                   stdout=log or subprocess.DEVNULL, stderr=subprocess.STDOUT if log else subprocess.DEVNULL,
                                   creationflags=flags, start_new_session=os.name != "nt")
    finally:
        if log:
            log.close()
    shared_servers.register(process.pid, kind)
    return process


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def happy_script(server, client, thread_id, turn_id):
    """A command, an approval request, an answer, token usage, completed."""
    server.notify(client, "item/started", {"threadId": thread_id, "turnId": turn_id, "item": {
        "id": "it_cmd", "type": "commandExecution", "command": "git status --short", "status": "inProgress",
        "commandActions": [], "cwd": "x"}})
    server.request(client, "item/commandExecution/requestApproval", {"threadId": thread_id, "itemId": "it_cmd"})
    assert server.approved.wait(5), "approval request was not answered"
    server.notify(client, "item/completed", {"threadId": thread_id, "turnId": turn_id, "item": {
        "id": "it_cmd", "type": "commandExecution", "command": "git status --short", "status": "completed",
        "aggregatedOutput": "?? SUMMARY.md\n", "exitCode": 0, "commandActions": [], "cwd": "x"}})
    server.notify(client, "item/completed", {"threadId": thread_id, "turnId": turn_id, "item": {
        "id": "it_reason", "type": "reasoning", "summary": ["Checked status"], "content": []}})
    server.notify(client, "thread/tokenUsage/updated", {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {
        "last": {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 5, "reasoningOutputTokens": 2,
                 "totalTokens": 105},
        "total": {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 5, "reasoningOutputTokens": 2,
                  "totalTokens": 105}}})
    server.notify(client, "item/completed", {"threadId": thread_id, "turnId": turn_id, "item": {
        "id": "it_msg", "type": "agentMessage", "text": "DONE"}})
    server.notify(client, "thread/tokenUsage/updated", {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {
        "last": {"inputTokens": 50, "cachedInputTokens": 10, "outputTokens": 3, "reasoningOutputTokens": 0,
                 "totalTokens": 53},
        "total": {"inputTokens": 150, "cachedInputTokens": 50, "outputTokens": 8, "reasoningOutputTokens": 2,
                  "totalTokens": 158}}})
    server.notify(client, "turn/completed", {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed",
                                                                             "items": []}})


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.buffer = b""

    def read(self, count):
        while len(self.buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buffer += chunk
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def receive(self):
        first, second = self.read(2)
        opcode = first & 0x0F
        size = second & 0x7F
        if size == 126:
            size = struct.unpack("!H", self.read(2))[0]
        elif size == 127:
            size = struct.unpack("!Q", self.read(8))[0]
        mask = self.read(4) if second & 0x80 else b"\0\0\0\0"
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(self.read(size)))
        return opcode, payload

    def send(self, message):
        payload = json.dumps(message).encode("utf-8")
        header = bytearray([0x81])
        if len(payload) < 126:
            header.append(len(payload))
        elif len(payload) < 65536:
            header.append(126)
            header += struct.pack("!H", len(payload))
        else:
            header.append(127)
            header += struct.pack("!Q", len(payload))
        with self.lock:
            self.sock.sendall(bytes(header) + payload)


class FakeAppServer:
    def __init__(self, script=happy_script, token=TOKEN, token_sha256="", port=0):
        self.script = script
        self.token = token
        self.token_sha256 = token_sha256
        self.calls = []
        self.notifications = []
        self.responses = []
        self.threads = {}
        self.interrupts = []
        self.approved = threading.Event()
        self.interrupted = threading.Event()
        self.block_thread_start = False
        self.turn_start_delay = 0
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                fake.serve(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

            def handle_error(self, request, client_address):
                pass

        self.server = Server(("127.0.0.1", port), Handler)
        self.url = "ws://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def authorized(self, header):
        if self.token_sha256:
            return header.startswith("Bearer ") and \
                hashlib.sha256(header[7:].encode("ascii")).hexdigest() == self.token_sha256
        return not self.token or header == "Bearer " + self.token

    def serve(self, sock):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                return
            head += chunk
        text = head.decode("latin-1")
        request_line = text.split("\r\n", 1)[0]
        headers = {}
        for line in text.split("\r\n")[1:]:
            key, sep, value = line.partition(":")
            if sep:
                headers[key.strip().lower()] = value.strip()
        if request_line.startswith("GET /healthz"):
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            return
        if not self.authorized(headers.get("authorization", "")):
            sock.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + GUID).encode()).digest()).decode()
        sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode("ascii"))
        client = Client(sock)
        try:
            while True:
                opcode, payload = client.receive()
                if opcode == 0x8:
                    return
                if opcode != 0x1:
                    continue
                self.dispatch(client, json.loads(payload.decode("utf-8")))
        except (ConnectionError, OSError):
            return

    def notify(self, client, method, params):
        client.send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, client, method, params):
        client.send({"jsonrpc": "2.0", "id": "srv-%d" % len(self.calls), "method": method, "params": params})

    def dispatch(self, client, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method is None:
            self.responses.append(message)
            if (message.get("result") or {}).get("decision") == "accept":
                self.approved.set()
            return
        self.calls.append((method, params))
        if "id" not in message:
            self.notifications.append(method)
            return
        identity = message["id"]
        if method == "initialize":
            return client.send({"jsonrpc": "2.0", "id": identity, "result": {
                "userAgent": "codex/0.174.0", "codexHome": "x", "platformFamily": "windows", "platformOs": "windows"}})
        if method == "thread/start":
            if self.block_thread_start:
                return None  # never answers: the turn must still stop promptly
            thread_id = "thr_%d" % (len(self.threads) + 1)
            self.threads[thread_id] = params
            return client.send({"jsonrpc": "2.0", "id": identity, "result": {"thread": {"id": thread_id}}})
        if method == "thread/resume":
            if params.get("threadId") == "thr_missing":
                return client.send({"jsonrpc": "2.0", "id": identity,
                                    "error": {"code": -32600, "message": "no rollout found for thread id thr_missing"}})
            self.threads[params["threadId"]] = params
            return client.send({"jsonrpc": "2.0", "id": identity, "result": {"thread": {"id": params["threadId"]}}})
        if method == "turn/start":
            turn_id = "turn_%d" % len([call for call in self.calls if call[0] == "turn/start"])

            def reply():
                if self.turn_start_delay:
                    if self.turn_start_delay < 0:
                        return  # never answers
                    time.sleep(self.turn_start_delay)
                client.send({"jsonrpc": "2.0", "id": identity, "result": {
                    "turn": {"id": turn_id, "status": "inProgress", "items": []}}})
                self.script(self, client, params["threadId"], turn_id)

            threading.Thread(target=reply, daemon=True).start()
            return None
        if method == "turn/interrupt":
            self.interrupts.append((params.get("threadId"), params.get("turnId")))
            self.interrupted.set()
            client.send({"jsonrpc": "2.0", "id": identity, "result": {}})
            return self.notify(client, "turn/completed", {"threadId": params["threadId"], "turn": {
                "id": params["turnId"], "status": "interrupted", "items": []}})
        return client.send({"jsonrpc": "2.0", "id": identity, "error": {"code": -32601, "message": method}})


class CodexCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cxserver-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.work = self.folder / "work"
        self.work.mkdir()
        self.codex_home = self.folder / "codex-home"
        self.codex_home.mkdir()
        (self.codex_home / "config.toml").write_text(
            '[mcp_servers.unityMCP]\ncommand = "x"\n[mcp_servers.node_repl]\ncommand = "y"\n', encoding="utf-8")

    def fake(self, script=happy_script):
        server = FakeAppServer(script)
        self.addCleanup(server.close)
        return server

    def run_turn(self, server, prompt="do it", session="", env=None, model="gpt-5.3-codex-spark", effort="high",
                 timeout=15):
        env = dict(env if env is not None else {"AGENT_TASK": "t1"}, CODEX_HOME=str(self.codex_home))
        tree = codex_server.ServerLaunch(server.url, TOKEN, model, effort, str(self.work), session,
                                         "danger-full-access").start(prompt, env)
        code = tree.process.wait(timeout)
        lines = []
        while True:
            chunk = tree.process.stdout.read1()
            if not chunk:
                break
            lines.extend(chunk.decode("utf-8").splitlines())
        tree.close()
        return code, [json.loads(line) for line in lines if line.startswith("{")], lines


class MappingTests(unittest.TestCase):
    def test_items_map_to_exec_shapes(self):
        self.assertEqual(codex_server.exec_item({"id": "a", "type": "agentMessage", "text": "hi"}),
                         {"id": "a", "type": "agent_message", "text": "hi"})
        command = codex_server.exec_item({"id": "c", "type": "commandExecution", "command": "ls",
                                          "status": "inProgress", "exitCode": None, "aggregatedOutput": None})
        self.assertEqual((command["type"], command["status"], command["aggregated_output"]),
                         ("command_execution", "in_progress", ""))
        change = codex_server.exec_item({"id": "f", "type": "fileChange", "status": "completed",
                                         "changes": [{"path": "a.txt", "kind": {"type": "add"}, "diff": ""}]})
        self.assertEqual(change["changes"], [{"path": "a.txt", "kind": "add"}])
        tool = codex_server.exec_item({"id": "m", "type": "mcpToolCall", "server": "s", "tool": "t",
                                       "arguments": {"q": 1}, "status": "completed",
                                       "result": {"content": [], "structuredContent": None}})
        self.assertEqual((tool["type"], tool["server"], tool["tool"], tool["result"]["content"]),
                         ("mcp_tool_call", "s", "t", []))
        self.assertIsNone(codex_server.exec_item({"id": "u", "type": "userMessage", "content": []}))

    def test_usage_is_the_turn_delta_of_thread_totals(self):
        usage = codex_server.exec_usage({"inputTokens": 1300, "cachedInputTokens": 500, "outputTokens": 30,
                                         "reasoningOutputTokens": 4},
                                        {"inputTokens": 900, "cachedInputTokens": 400, "outputTokens": 20,
                                         "reasoningOutputTokens": 4})
        self.assertEqual(usage, {"input_tokens": 400, "cached_input_tokens": 100, "output_tokens": 10,
                                 "reasoning_output_tokens": 0})

    def test_thread_config_reproduces_ignore_user_config_and_task_env(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "config.toml").write_text('[mcp_servers.unityMCP]\ncommand = "x"\n', encoding="utf-8")
            env = {"CODEX_HOME": home, "AGENT_TASK": "t", "AGENT_PARENT": "p", "AGENT_SECRET_TOKEN": "s",
                   "PATH": "x", "AGENT_CODEX_MCP": "docs=http://127.0.0.1:9/mcp,run=cmd:node|srv.js"}
            config = codex_server.thread_config(env, "high")
            self.assertIs(config["mcp_servers.unityMCP.enabled"], False)
            self.assertEqual(config["notify"], [])
            self.assertEqual(config["mcp_servers.docs.url"], "http://127.0.0.1:9/mcp")
            self.assertEqual((config["mcp_servers.run.command"], config["mcp_servers.run.args"]), ("node", ["srv.js"]))
            self.assertEqual(config["model_reasoning_effort"], "high")
            variables = config["shell_environment_policy.set"]
            self.assertEqual(variables["AGENT_TASK"], "t")
            self.assertNotIn("AGENT_SECRET_TOKEN", variables)
            self.assertNotIn("PATH", variables)
            kept = codex_server.thread_config(dict(env, AGENT_CODEX_USER_CONFIG="1"))
            self.assertNotIn("mcp_servers.unityMCP.enabled", kept)
            self.assertNotIn("notify", kept)

    def test_server_environment_drops_task_variables(self):
        env = codex_server._server_environment({"PATH": "p", "AGENT_TASK": "t", "NEOXIDER_X": "1", "PWD": "d"})
        self.assertEqual(env, {"PATH": "p"})


class TurnTests(CodexCase):
    def test_happy_turn_emits_exec_lines(self):
        server = self.fake()
        code, events, _ = self.run_turn(server, env={"AGENT_TASK": "t1", "AGENT_API_TOKEN": "leak"})
        self.assertEqual(code, 0)
        self.assertEqual([(item["type"], (item.get("item") or {}).get("type")) for item in events], [
            ("thread.started", None), ("turn.started", None), ("item.started", "command_execution"),
            ("item.completed", "command_execution"), ("item.completed", "reasoning"),
            ("item.completed", "agent_message"), ("turn.completed", None)])
        self.assertEqual(events[0]["thread_id"], "thr_1")
        self.assertEqual(events[3]["item"]["exit_code"], 0)
        self.assertEqual(events[5]["item"]["text"], "DONE")
        self.assertEqual(events[-1]["usage"], {"input_tokens": 150, "cached_input_tokens": 50, "output_tokens": 8,
                                               "reasoning_output_tokens": 2})
        start = server.threads["thr_1"]
        self.assertEqual((start["model"], start["cwd"], start["sandbox"], start["approvalPolicy"]),
                         ("gpt-5.3-codex-spark", str(self.work.resolve()), "danger-full-access", "never"))
        self.assertIs(start["config"]["mcp_servers.node_repl.enabled"], False)
        self.assertEqual(start["config"]["shell_environment_policy.set"], {"AGENT_TASK": "t1"})
        turn = [params for method, params in server.calls if method == "turn/start"][0]
        self.assertEqual((turn["effort"], turn["input"][0]["text"]), ("high", "do it"))
        init = [params for method, params in server.calls if method == "initialize"][0]
        self.assertIn("item/agentMessage/delta", init["capabilities"]["optOutNotificationMethods"])
        self.assertIn("initialized", server.notifications)
        self.assertEqual(server.responses[0]["result"], {"decision": "accept"})

    def test_lines_feed_the_existing_output_filter(self):
        code, _, lines = self.run_turn(self.fake())
        self.assertEqual(code, 0)
        with tempfile.TemporaryDirectory() as logs:
            with mock.patch.dict(os.environ, {"AGENT_ACTIVITY_FILE": str(Path(logs) / "a.jsonl")}):
                output = OutputFilter("codex", task="t", logs=logs)
                for line in lines:
                    output.feed(line + "\n")
                output.finish()
                close_activity_writers()
            kinds = [json.loads(line)["kind"] for line in (Path(logs) / "a.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(output.session, "thr_1")
        self.assertEqual(output.last_assistant, "DONE")
        self.assertEqual(output.usage.get("input_tokens"), 150)
        self.assertEqual(output.usage.get("cached_input_tokens"), 50)
        self.assertEqual(output.provider_error, "")
        self.assertIn("command", kinds)

    def test_failed_turn_is_turn_failed_and_exit_one(self):
        def script(server, client, thread_id, turn_id):
            server.notify(client, "error", {"threadId": thread_id, "turnId": turn_id, "willRetry": True,
                                            "error": {"message": "stream disconnected before completion"}})
            server.notify(client, "turn/completed", {"threadId": thread_id, "turn": {
                "id": turn_id, "status": "failed", "items": [], "error": {"message": "You've hit your usage limit."}}})

        code, events, lines = self.run_turn(self.fake(script))
        self.assertEqual(code, 1)
        self.assertEqual(events[-1], {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}})
        output = OutputFilter("codex", task="t", logs=str(self.folder))
        fragments = []
        for line in lines[:3]:
            fragments += output.feed(line + "\n")
        self.assertEqual(output.provider_error, "")  # the retry notice is progress, not a failure
        self.assertTrue(any("retry" in fragment for fragment in fragments))
        output.feed(lines[-1] + "\n")
        self.assertEqual(output.provider_error, "You've hit your usage limit.")

    def test_abort_interrupts_the_turn(self):
        def script(server, client, thread_id, turn_id):
            server.notify(client, "item/started", {"threadId": thread_id, "turnId": turn_id, "item": {
                "id": "it", "type": "commandExecution", "command": "sleep 60", "status": "inProgress"}})

        server = self.fake(script)
        tree = codex_server.ServerLaunch(server.url, TOKEN, "m", "", str(self.work), "", "danger-full-access") \
            .start("long", {"CODEX_HOME": str(self.codex_home)})
        deadline = time.monotonic() + 5
        while not tree.turn.turn_id and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(tree.turn.turn_id)
        tree.kill()
        self.assertEqual(tree.process.wait(10), codex_server.ABORTED)
        self.assertEqual(server.interrupts, [("thr_1", tree.turn.turn_id)])
        tree.close()

    def test_resume_uses_thread_resume_without_cwd(self):
        server = self.fake()
        code, events, _ = self.run_turn(server, session="thr_old")
        self.assertEqual(code, 0)
        self.assertEqual(events[0], {"type": "thread.started", "thread_id": "thr_old"})
        resume = [params for method, params in server.calls if method == "thread/resume"][0]
        self.assertEqual(resume["threadId"], "thr_old")
        self.assertNotIn("cwd", resume)
        self.assertNotIn("thread/start", [method for method, _ in server.calls])

    def test_resume_failure_is_an_error_line(self):
        code, events, lines = self.run_turn(self.fake(), session="thr_missing")
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("no rollout found", events[-1]["message"])

    def test_resumed_turn_reports_only_its_own_usage(self):
        def script(server, client, thread_id, turn_id):
            server.notify(client, "thread/tokenUsage/updated", {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {
                "last": {"inputTokens": 100, "cachedInputTokens": 0, "outputTokens": 1, "reasoningOutputTokens": 0},
                "total": {"inputTokens": 1000, "cachedInputTokens": 0, "outputTokens": 11, "reasoningOutputTokens": 0}}})
            server.notify(client, "thread/tokenUsage/updated", {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {
                "last": {"inputTokens": 300, "cachedInputTokens": 0, "outputTokens": 2, "reasoningOutputTokens": 0},
                "total": {"inputTokens": 1300, "cachedInputTokens": 0, "outputTokens": 13, "reasoningOutputTokens": 0}}})
            server.notify(client, "turn/completed", {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}})

        code, events, _ = self.run_turn(self.fake(script), session="thr_old")
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["usage"]["input_tokens"], 400)
        self.assertEqual(events[-1]["usage"]["output_tokens"], 3)

    def test_wrong_token_is_unavailable(self):
        server = self.fake()
        with self.assertRaises(codex_server.ServerUnavailable):
            codex_server.Connection(server.url, "wrong")


class HostTests(unittest.TestCase):
    def setUp(self):
        from neoxider_agents import shared_servers
        self.temp = tempfile.TemporaryDirectory(prefix="cxhost-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.enterContext(mock.patch.object(shared_servers, "spawn_detached", side_effect=spawn_in_job))

    def test_endpoint_without_server_and_autostart_off_is_unavailable(self):
        env = {"AGENT_CODEX_SERVER_STATE": str(self.folder / "none.json"), "AGENT_CODEX_SERVER_AUTOSTART": "0"}
        with self.assertRaises(codex_server.ServerUnavailable):
            codex_server.endpoint(env)

    def test_explicit_url_wins(self):
        self.assertEqual(codex_server.endpoint({"AGENT_CODEX_SERVER_URL": "ws://127.0.0.1:1",
                                                "AGENT_CODEX_SERVER_TOKEN": "t"}), ("ws://127.0.0.1:1", "t"))

    def test_autostart_starts_once_reuses_and_stops(self):
        fake_codex = self.folder / "fake_codex.py"
        fake_codex.write_text(
            "import sys, time\n"
            "sys.path.insert(0, %r)\n"
            "from tests.test_codex_server import FakeAppServer\n"
            "args = sys.argv[1:]\n"
            "url = args[args.index('--listen') + 1]\n"
            "digest = args[args.index('--ws-token-sha256') + 1]\n"
            "FakeAppServer(token_sha256=digest, port=int(url.rsplit(':', 1)[1]))\n"
            "time.sleep(120)\n" % str(ROOT), encoding="utf-8")
        state = self.folder / "state" / "server.json"
        env = dict(os.environ, AGENT_CODEX_BIN=str(fake_codex), AGENT_CODEX_SERVER_STATE=str(state),
                   AGENT_TASK="first-owner")
        env.pop("AGENT_CODEX_SERVER_URL", None)
        with mock.patch.dict(os.environ, env):
            url, token = codex_server.endpoint(env)
            self.addCleanup(codex_server.stop_server, env)
            recorded = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual((recorded["url"], recorded["token"]), (url, token))
            self.assertTrue(codex_server.healthy(url))
            again = codex_server.endpoint(env)
            self.assertEqual(again, (url, token))
            connection = codex_server.Connection(url, token)
            self.assertIn("userAgent", connection.request("initialize", {"clientInfo": codex_server.CLIENT_INFO}))
            connection.close()
            self.assertTrue(codex_server.stop_server(env))
            self.assertFalse(state.exists())
            deadline = time.monotonic() + 5
            while codex_server.healthy(url, timeout=0.5) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(codex_server.healthy(url, timeout=0.5))


class RuntimeTests(CodexCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(close_activity_writers)
        self.store = Store(self.folder / "logs")
        self.store.update("task", engine="codex", dir=str(self.work), state="running")

    def env(self, server):
        return {"AGENT_CODEX_TRANSPORT": "server", "AGENT_CODEX_SERVER_URL": server.url,
                "AGENT_CODEX_SERVER_TOKEN": TOKEN, "AGENT_CODEX_BIN": sys.executable, "CODEX_HOME": str(self.codex_home)}

    def test_turn_runner_uses_the_shared_server(self):
        server = self.fake()
        provider = get_provider("codex")
        with mock.patch.dict(os.environ, self.env(server)):
            turn = Turn(self.store, "task", provider, "gpt-5.3-codex-spark", "high", str(self.work), "", "do it")
            code, output, action, reason, by = turn.run()
        self.assertEqual((code, action), (0, None))
        self.assertEqual(output.last_assistant, "DONE")
        meta = self.store.read("task")
        self.assertEqual(meta.get("transport"), "server")
        self.assertEqual(meta.get("session"), "thr_1")
        self.assertEqual(meta.get("provider_pid"), str(os.getpid()))
        variables = server.threads["thr_1"]["config"]["shell_environment_policy.set"]
        self.assertEqual(variables.get("AGENT_TASK"), "task")
        from neoxider_agents.dialog import DialogJournal
        kinds = [record["kind"] for record in DialogJournal(self.store, "task").records()]
        self.assertEqual((kinds[0], kinds[-1]), ("user", "turn_end"))
        self.assertIn("tool", kinds)

    def test_stop_interrupts_the_server_turn(self):
        def script(server, client, thread_id, turn_id):
            server.notify(client, "item/started", {"threadId": thread_id, "turnId": turn_id, "item": {
                "id": "it", "type": "commandExecution", "command": "sleep 60", "status": "inProgress"}})

        server = self.fake(script)
        provider = get_provider("codex")
        turn = Turn(self.store, "task", provider, "m", "", str(self.work), "", "long")

        def stopper():
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (turn.tree and turn.tree.turn.turn_id):
                time.sleep(0.02)
            turn.action, turn.reason, turn.by = "stop", "stopped by test", "user"
            turn.wake.set()

        threading.Thread(target=stopper, daemon=True).start()
        with mock.patch.dict(os.environ, self.env(server)):
            code, output, action, reason, by = turn.run()
        self.assertEqual(action, "stop")
        self.assertEqual(code, codex_server.ABORTED)
        self.assertTrue(server.interrupted.is_set())

    def test_unreachable_server_falls_back_to_codex_exec(self):
        fake = self.folder / "fake_codex_exec.py"
        fake.write_text("import json,sys\nsys.stdin.read()\n"
                        "print(json.dumps({'type':'thread.started','thread_id':'thr_exec'}), flush=True)\n"
                        "print(json.dumps({'type':'item.completed','item':{'id':'i','type':'agent_message',"
                        "'text':'FROM EXEC'}}), flush=True)\n", encoding="utf-8")
        provider = get_provider("codex")
        env = {"AGENT_CODEX_TRANSPORT": "server", "AGENT_CODEX_SERVER_AUTOSTART": "0",
               "AGENT_CODEX_SERVER_STATE": str(self.folder / "missing.json"), "AGENT_CODEX_BIN": str(fake)}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("AGENT_CODEX_SERVER_URL", None)
            turn = Turn(self.store, "task", provider, "m", "", str(self.work), "", "hi")
            code, output, action, reason, by = turn.run()
        self.assertEqual(code, 0)
        self.assertEqual(output.last_assistant, "FROM EXEC")
        self.assertEqual(self.store.read("task").get("transport"), "")
        self.assertIn("server transport unavailable", self.store.path("task", ".log").read_text(encoding="utf-8"))

    def test_switch_off_and_chat_only_keep_exec(self):
        provider = get_provider("codex")
        with mock.patch.dict(os.environ, {"AGENT_CODEX_TRANSPORT": "", "AGENT_CODEX_BIN": sys.executable}):
            self.assertFalse(provider.server_wanted())
            self.assertIsNone(provider.server_launch("m", "", str(self.work)))
            self.assertEqual(provider.command("m", "high", str(self.work)),
                             provider.process_command("m", "high", str(self.work)))
        with mock.patch.dict(os.environ, {"AGENT_CODEX_TRANSPORT": "server"}):
            self.assertTrue(provider.server_wanted())
            self.assertFalse(provider.server_wanted(chat_only=True))
            with mock.patch.dict(os.environ, {"AGENT_CHAT_ONLY": "1"}):
                self.assertFalse(provider.server_wanted())

    def test_server_mode_resume_skips_the_writer_lock_wait_on_a_live_server(self):
        server = self.fake()
        provider = get_provider("codex")
        with mock.patch.dict(os.environ, self.env(server)):
            with mock.patch.object(type(provider), "writer_held", side_effect=AssertionError("lock probed")):
                self.assertEqual(provider.prepare_resume("thr_1", str(self.work)), "")


class MidFrameServer:
    """Completes the WebSocket handshake, then answers the first message with half a frame and dies."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.url = "ws://127.0.0.1:%d" % self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        connection, _ = self.sock.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += connection.recv(4096)
        key = [line.split(b": ", 1)[1] for line in head.split(b"\r\n")
               if line.lower().startswith(b"sec-websocket-key")][0].decode()
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest())
        connection.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        connection.recv(65536)  # the first request (initialize)
        connection.sendall(bytes([0x81, 100]) + b"x" * 10)
        connection.close()

    def close(self):
        self.sock.close()


class AuditFixTests(CodexCase):
    """Audit round 1: F3 (reader death), F4 (prompt abort)."""

    def test_mid_frame_close_releases_waiters_and_queues_the_sentinel(self):
        server = MidFrameServer()
        self.addCleanup(server.close)
        connection = codex_server.Connection(server.url, "tok")
        started = time.monotonic()
        with self.assertRaises(codex_server.RpcError) as caught:
            connection.request("initialize", {"clientInfo": codex_server.CLIENT_INFO}, timeout=10)
        self.assertIn("connection closed", str(caught.exception))
        self.assertIsNone(connection.incoming.get(timeout=3))
        self.assertLess(time.monotonic() - started, 4)
        self.assertTrue(wait_until(lambda: not connection.reader.is_alive(), 3))
        with self.assertRaises(codex_server.ServerUnavailable):
            connection.send_request("thread/start", {})

    def test_turn_ends_with_an_error_when_the_server_dies_before_answering(self):
        server = MidFrameServer()
        self.addCleanup(server.close)
        tree = codex_server.ServerLaunch(server.url, "tok", "m", "", str(self.work), "", "danger-full-access") \
            .start("p", {"CODEX_HOME": str(self.codex_home)})
        self.assertEqual(tree.process.wait(5), 1)
        output = tree.process.stdout.read1().decode("utf-8")
        tree.close()
        self.assertIn('"type": "error"', output)
        self.assertIn("connection closed", output)

    def test_turn_ends_with_an_error_when_the_server_dies_mid_turn(self):
        server = self.fake(half_frame_and_close)
        started = time.monotonic()
        code, events, _ = self.run_turn(server, timeout=8)
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("connection closed during the turn", events[-1]["message"])

    def test_abort_before_turn_start_sends_no_prompt(self):
        server = self.fake()
        server.block_thread_start = True
        tree = codex_server.ServerLaunch(server.url, TOKEN, "m", "", str(self.work), "", "danger-full-access") \
            .start("p", {"CODEX_HOME": str(self.codex_home)})
        self.assertTrue(wait_until(lambda: any(method == "thread/start" for method, _ in server.calls)))
        started = time.monotonic()
        tree.kill()
        self.assertEqual(tree.process.wait(5), codex_server.ABORTED)
        self.assertLess(time.monotonic() - started, 2)
        tree.close()
        self.assertNotIn("turn/start", [method for method, _ in server.calls])

    def test_abort_during_a_blocking_turn_start_interrupts_once_the_turn_is_known(self):
        server = self.fake(lambda *args: None)
        server.turn_start_delay = 0.6
        tree = codex_server.ServerLaunch(server.url, TOKEN, "m", "", str(self.work), "", "danger-full-access") \
            .start("p", {"CODEX_HOME": str(self.codex_home)})
        self.assertTrue(wait_until(lambda: any(method == "turn/start" for method, _ in server.calls)))
        started = time.monotonic()
        tree.kill()
        self.assertEqual(tree.process.wait(5), codex_server.ABORTED)
        self.assertLess(time.monotonic() - started, 4)
        tree.close()
        self.assertEqual(server.interrupts, [("thr_1", "turn_1")])

    def test_abort_when_turn_start_never_answers_still_ends_within_the_runner_wait(self):
        server = self.fake(lambda *args: None)
        server.turn_start_delay = -1
        tree = codex_server.ServerLaunch(server.url, TOKEN, "m", "", str(self.work), "", "danger-full-access") \
            .start("p", {"CODEX_HOME": str(self.codex_home)})
        self.assertTrue(wait_until(lambda: any(method == "turn/start" for method, _ in server.calls)))
        started = time.monotonic()
        tree.kill()
        self.assertEqual(tree.process.wait(5), codex_server.ABORTED)
        self.assertLess(time.monotonic() - started, 4.5)
        tree.close()
        self.assertEqual(server.interrupts, [])


class AuditHostTests(unittest.TestCase):
    """Audit round 1: F7 (shared_servers), F8 (private state), F9 (tree kill), F12 (one server), F13 (env, cwd)."""

    def setUp(self):
        from neoxider_agents import shared_servers
        self.temp = tempfile.TemporaryDirectory(prefix="cxhost2-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.enterContext(mock.patch.object(shared_servers, "spawn_detached", side_effect=spawn_in_job))

    def fake_codex(self, body):
        script = self.folder / ("fake_codex_%d.py" % len(list(self.folder.glob("fake_codex_*.py"))))
        script.write_text("import sys, time, os\nsys.path.insert(0, %r)\n%s" % (str(ROOT), body), encoding="utf-8")
        return script

    def serving_codex(self):
        return self.fake_codex(
            "from tests.test_codex_server import FakeAppServer\n"
            "args = sys.argv[1:]\n"
            "url = args[args.index('--listen') + 1]\n"
            "FakeAppServer(token_sha256=args[args.index('--ws-token-sha256') + 1], port=int(url.rsplit(':', 1)[1]))\n"
            "time.sleep(120)\n")

    def env(self, script, state=None):
        env = dict(os.environ, AGENT_CODEX_BIN=str(script),
                   AGENT_CODEX_SERVER_STATE=str(state or self.folder / "state" / "server.json"))
        env.pop("AGENT_CODEX_SERVER_URL", None)
        # WHY: the codex executable is resolved from os.environ (AGENT_CODEX_BIN), not from the env argument.
        self.enterContext(mock.patch.dict(os.environ, env))
        return env

    def test_detach_refused_is_unavailable_with_a_clear_message(self):
        from neoxider_agents import shared_servers
        env = self.env(self.serving_codex())
        with mock.patch.object(shared_servers, "spawn_detached",
                               side_effect=shared_servers.DetachRefused("job forbids breakaway")):
            with self.assertRaises(codex_server.ServerUnavailable) as caught:
                codex_server.endpoint(env)
        self.assertIn("not starting a shared codex app-server", str(caught.exception))
        self.assertIn("breakaway", str(caught.exception))

    def test_server_starts_registered_in_a_neutral_directory_with_a_scrubbed_environment(self):
        from neoxider_agents import shared_servers
        env = self.env(self.serving_codex())
        env.update(AGENT_TASK="first-owner", GITHUB_TOKEN="gh", OTHER_API_KEY="k", OPENAI_API_KEY="oa",
                   CODEX_HOME=str(self.folder / "codex-home"))
        self.enterContext(mock.patch.dict(os.environ, env))
        seen = {}

        def spy(argv, child_env, log_path=None, cwd=None, kind="server"):
            seen.update(env=child_env, cwd=cwd, kind=kind)
            return spawn_in_job(argv, child_env, log_path, cwd, kind)

        with mock.patch.object(shared_servers, "spawn_detached", side_effect=spy):
            state = codex_server.start_server(env)
        self.addCleanup(codex_server.stop_server, env)
        self.assertEqual(Path(seen["cwd"]), (self.folder / "state"))
        self.assertEqual(seen["kind"], "codex-app-server")
        for name in ("AGENT_TASK", "GITHUB_TOKEN", "OTHER_API_KEY"):
            self.assertNotIn(name, seen["env"])
        self.assertEqual(seen["env"]["OPENAI_API_KEY"], "oa")
        self.assertIn(state["pid"], shared_servers.protected())
        self.assertTrue(codex_server.stop_server(env))
        self.assertNotIn(state["pid"], shared_servers.protected())

    def test_state_file_is_written_owner_only(self):
        target = self.folder / "private" / "state.json"
        codex_server._private_dir(target.parent)
        modes = []
        real_open = os.open

        def spy(path, flags, mode=0o777, *args, **kwargs):
            modes.append(mode)
            return real_open(path, flags, mode, *args, **kwargs)

        with mock.patch("os.open", side_effect=spy):
            codex_server._write_private(target, '{"token": "t"}')
        self.assertEqual(modes, [0o600])
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"token": "t"})
        self.assertEqual([path.name for path in target.parent.iterdir()], ["state.json"])
        if os.name != "nt":
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)

    def test_failed_start_kills_the_whole_server_tree(self):
        from neoxider_agents.process import pid_alive
        marker = self.folder / "child.pid"
        script = self.fake_codex(
            "import subprocess\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "open(%r, 'w').write(str(child.pid))\n"
            "time.sleep(120)\n" % str(marker))
        env = self.env(script)
        with self.assertRaises(codex_server.ServerUnavailable):
            codex_server.start_server(env, wait=4.0)
        self.assertTrue(marker.exists())
        child = int(marker.read_text())
        self.assertTrue(wait_until(lambda: not pid_alive(child), 5), "the server's child survived a failed start")

    def test_concurrent_starts_make_one_server(self):
        env = self.env(self.serving_codex())
        results, errors = [], []

        def start():
            try:
                results.append(codex_server.start_server(env))
            except Exception as error:
                errors.append(error)

        workers = [threading.Thread(target=start) for _ in range(3)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(60)
        self.addCleanup(codex_server.stop_server, env)
        self.assertEqual(errors, [])
        self.assertEqual(len({(item["pid"], item["url"]) for item in results}), 1)

    def test_one_slow_health_answer_does_not_replace_a_live_server(self):
        from neoxider_agents.process import pid_stamp
        state = {"url": "ws://127.0.0.1:1", "token": "t", "pid": os.getpid(), "pid_start": pid_stamp(os.getpid())}
        answers = iter([False, False, True])
        with mock.patch.object(codex_server, "healthy", side_effect=lambda url, timeout=2.0: next(answers)):
            self.assertTrue(codex_server._live(state, probes=5, budget=10.0))

    def test_a_live_but_unhealthy_recorded_server_is_stopped_before_a_new_start(self):
        from neoxider_agents import shared_servers
        from neoxider_agents.process import pid_alive, pid_stamp
        import subprocess
        stale = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(lambda: stale.poll() is None and stale.kill())
        shared_servers.register(stale.pid, "codex-app-server")
        state_file = self.folder / "state" / "server.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text(json.dumps({"url": "ws://127.0.0.1:1", "token": "old", "pid": stale.pid,
                                          "pid_start": pid_stamp(stale.pid)}), encoding="utf-8")
        env = self.env(self.serving_codex(), state_file)
        with mock.patch.object(codex_server, "_live", side_effect=lambda state, probes=5, budget=10.0:
                               bool(state) and state.get("pid") != stale.pid and codex_server.healthy(state["url"])):
            fresh = codex_server.start_server(env)
        self.addCleanup(codex_server.stop_server, env)
        self.assertNotEqual(fresh["pid"], stale.pid)
        self.assertTrue(wait_until(lambda: not pid_alive(stale.pid), 5), "a second server was started over a live one")


class AuditResumeTests(unittest.TestCase):
    def test_writer_wait_is_kept_unless_a_live_server_will_run_the_turn(self):
        provider = get_provider("codex")
        with mock.patch.dict(os.environ, {"AGENT_CODEX_TRANSPORT": "server"}):
            with mock.patch.object(codex_server, "live_endpoint", return_value=None):
                with mock.patch.object(type(provider), "writer_held", return_value=False) as probe:
                    provider.prepare_resume("thr_1", ".")
                self.assertTrue(probe.called, "the exec fallback path skipped the writer-lock wait")
            with mock.patch.object(codex_server, "live_endpoint", return_value=("ws://127.0.0.1:1", "t")):
                with mock.patch.object(type(provider), "writer_held", side_effect=AssertionError("lock probed")):
                    self.assertEqual(provider.prepare_resume("thr_1", "."), "")


class AuditRuntimeTests(CodexCase):
    def test_interrupt_during_a_blocking_turn_start_returns_within_the_runner_wait(self):
        server = self.fake(lambda *args: None)
        server.turn_start_delay = -1
        store = Store(self.folder / "logs")
        store.update("task", engine="codex", dir=str(self.work), state="running")
        self.addCleanup(close_activity_writers)
        provider = get_provider("codex")
        turn = Turn(store, "task", provider, "m", "", str(self.work), "", "long")

        def interrupter():
            wait_until(lambda: any(method == "turn/start" for method, _ in server.calls), 10)
            turn.action, turn.reason, turn.by = "interrupt", "interrupted by test", "user"
            turn.wake.set()

        threading.Thread(target=interrupter, daemon=True).start()
        env = {"AGENT_CODEX_TRANSPORT": "server", "AGENT_CODEX_SERVER_URL": server.url,
               "AGENT_CODEX_SERVER_TOKEN": TOKEN, "AGENT_CODEX_BIN": sys.executable, "CODEX_HOME": str(self.codex_home)}
        with mock.patch.dict(os.environ, env):
            code, output, action, reason, by = turn.run()  # raises RuntimeError if the provider outlives the wait
        self.assertEqual(action, "interrupt")
        self.assertEqual(code, codex_server.ABORTED)


if __name__ == "__main__":
    unittest.main()
