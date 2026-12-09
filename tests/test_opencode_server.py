"""OpenCode shared-server transport (AGENT_OPENCODE_TRANSPORT=server) against a fake OpenCode server.

The fake speaks the subset of the OpenCode 2.4 HTTP API the transport uses: Basic auth, /api/info,
session create/get/environment/model, `/api/event` server-sent events filtered by `types`, prompt
admission, permission replies, form cancel, interrupt, background jobs, inbox and active sessions.
Each test scripts the server events one prompt produces and checks the `opencode run --format json`
lines, the exit code and the requests the transport sent.
"""
import base64
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import opencode_server
from neoxider_agents.output import OutputFilter
from neoxider_agents.providers import get_provider
from neoxider_agents.runtime import Turn
from neoxider_agents.state import Store
from activity import close_activity_writers

PASSWORD = "fake-secret"


def event(kind, session, **data):
    payload = dict(data)
    if session is not None:
        payload["sessionID"] = session
    return {"id": "evt_%s" % time.monotonic_ns(), "created": int(time.time() * 1000), "type": kind, "data": payload}


def happy_script(server, session, inbox):
    """inbox delivered -> one read tool needing permission -> text -> usage -> succeeded."""
    message = "msg_assistant1"
    server.push(event("session.inbox.delivered", session, inboxID=inbox))
    server.push(event("session.execution.started", session))
    server.push(event("session.step.started", session, assistantMessageID=message, agent="build",
                      model={"id": "m", "providerID": "p"}, snapshot="s1", started=1))
    server.push(event("session.tool.input.started", session, assistantMessageID=message, id="call_1", name="read"))
    server.push(event("session.tool.called", session, assistantMessageID=message, id="call_1",
                      input={"path": "alpha.txt"}, executed=True))
    server.push({"id": "evt_perm", "type": "permission.asked",
                 "data": {"id": "per_1", "sessionID": session, "action": "read", "resources": ["alpha.txt"]}})
    assert server.permission_replied.wait(5), "permission was not answered"
    server.push(event("session.tool.success", session, assistantMessageID=message, id="call_1",
                      content=[{"type": "text", "text": "alpha body"}], executed=True))
    server.push(event("session.text.started", session, assistantMessageID=message, ordinal=0))
    server.push(event("session.text.ended", session, assistantMessageID=message, ordinal=0, text="DONE"))
    server.push(event("session.step.ended", session, assistantMessageID=message, finish="stop", cost=0.25,
                      tokens={"input": 120, "output": 7, "reasoning": 3, "cache": {"read": 40, "write": 0}}))
    server.push(event("session.execution.succeeded", session))


class FakeOpenCode:
    def __init__(self, script=happy_script, password=PASSWORD):
        self.script = script
        self.password = password
        self.requests = []
        self.subscribers = []
        self.sessions = {}
        self.environment = {}
        self.models = []
        self.prompts = []
        self.replies = []
        self.cancelled_forms = []
        self.interrupts = []
        self.deleted_inbox = []
        self.jobs = []
        self.active = {}
        self.waits = []
        self.messages = {}
        self.permission_replied = threading.Event()
        self.interrupted = threading.Event()
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def send_json(self, status, body):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"{}") if length else {}

            def authorized(self):
                token = base64.b64encode(("opencode:%s" % fake.password).encode()).decode()
                if self.headers.get("Authorization") != "Basic " + token:
                    self.send_json(401, {"_tag": "UnauthorizedError", "message": "Authentication required"})
                    return False
                return True

            def do_GET(self):
                fake.handle(self, "GET")

            def do_POST(self):
                fake.handle(self, "POST")

            def do_PUT(self):
                fake.handle(self, "PUT")

            def do_DELETE(self):
                fake.handle(self, "DELETE")

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass  # clients closing keep-alive sockets are expected

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        for subscriber in list(self.subscribers):
            subscriber.put(None)
        self.server.shutdown()
        self.server.server_close()

    def push(self, item):
        with self.lock:
            subscribers = list(self.subscribers)
        for subscriber in subscribers:
            subscriber.put(item)

    def wait_subscribers(self, count=1, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.subscribers) >= count:
                    return True
            time.sleep(0.01)
        return False

    def stream(self, handler, types):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        inbox = queue.Queue()

        def chunk(text):
            raw = text.encode("utf-8")
            handler.wfile.write(b"%x\r\n%s\r\n" % (len(raw), raw))
            handler.wfile.flush()

        with self.lock:
            self.subscribers.append(inbox)
        try:
            chunk("data: %s\n\n" % json.dumps({"id": "evt_connected", "type": "server.connected", "data": {}}))
            while True:
                try:
                    item = inbox.get(timeout=0.5)
                except queue.Empty:
                    chunk(": heartbeat\n\n")
                    continue
                if item is None:
                    break
                if item.get("type") not in types:
                    continue
                chunk("event: message\ndata: %s\n\n" % json.dumps(item))
            handler.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass
        finally:
            with self.lock:
                if inbox in self.subscribers:
                    self.subscribers.remove(inbox)

    def handle(self, handler, method):
        parsed = urllib.parse.urlparse(handler.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        self.requests.append((method, path))
        if path == "/doc":
            return handler.send_json(200, {})
        if not handler.authorized():
            return None
        parts = path.strip("/").split("/")
        if path == "/api/info":
            return handler.send_json(200, {"version": "2.4.0", "pid": 1})
        if path == "/api/event":
            return self.stream(handler, set(query.get("types", [])))
        if path == "/api/session" and method == "POST":
            body = handler.body()
            identity = body.get("id") or "ses_fake%d" % (len(self.sessions) + 1)
            info = {"id": identity, "location": body.get("location"), "model": body.get("model"),
                    "agent": body.get("agent"), "parentID": None}
            self.sessions[identity] = info
            return handler.send_json(200, {"data": info})
        if path == "/api/session/active":
            return handler.send_json(200, {"data": dict(self.active)})
        if path == "/api/experimental/job":
            return handler.send_json(200, {"data": list(self.jobs)})
        if path.startswith("/api/experimental/session/") and path.endswith("/wait"):
            self.waits.append(parts[3])
            return handler.send_json(200, {})
        if len(parts) >= 3 and parts[:2] == ["api", "session"]:
            session = urllib.parse.unquote(parts[2])
            rest = parts[3:]
            if not rest and method == "GET":
                if session not in self.sessions:
                    return handler.send_json(404, {"_tag": "SessionNotFoundError", "message": "Session not found"})
                return handler.send_json(200, {"data": self.sessions[session]})
            if rest == ["environment"]:
                self.environment[session] = handler.body().get("variables")
                return handler.send_json(200, {})
            if rest == ["model"]:
                self.models.append((session, handler.body().get("model")))
                return handler.send_json(200, {})
            if rest == ["prompt"]:
                body = handler.body()
                self.prompts.append((session, body))
                inbox = "msg_inbox%d" % len(self.prompts)
                handler.send_json(200, {"data": {"id": inbox, "sessionID": session, "type": "user",
                                                 "time": {"created": 1000}, "delivery": body.get("delivery"),
                                                 "payload": {"text": body.get("text")}}})
                threading.Thread(target=self.script, args=(self, session, inbox), daemon=True).start()
                return None
            if rest == ["message"] and method == "GET":
                return handler.send_json(200, {"data": list(self.messages.get(session, [])), "cursor": {}})
            if rest in (["permission"], ["form"], ["inbox"]):
                return handler.send_json(200, {"data": []})
            if len(rest) == 3 and rest[0] == "permission" and rest[2] == "reply":
                self.replies.append((session, rest[1], handler.body()))
                self.permission_replied.set()
                return handler.send_json(200, {})
            if len(rest) == 2 and rest[0] == "form" and method == "DELETE":
                self.cancelled_forms.append((session, rest[1], query.get("message", [""])[0]))
                return handler.send_json(200, {})
            if len(rest) == 2 and rest[0] == "inbox" and method == "DELETE":
                self.deleted_inbox.append((session, rest[1]))
                return handler.send_json(200, {})
            if rest == ["interrupt"]:
                self.interrupts.append(session)
                self.interrupted.set()
                self.push(event("session.execution.interrupted", session, reason="user"))
                return handler.send_json(200, {"data": {"interrupted": True}})
        return handler.send_json(404, {"_tag": "NotFound", "message": path})


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ocserver-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.work = self.folder / "work"
        self.work.mkdir()

    def fake(self, script=happy_script):
        server = FakeOpenCode(script)
        self.addCleanup(server.close)
        return server

    def run_turn(self, server, prompt="do it", session="", env=None, model="openrouter/meta/m:free", effort="max",
                 timeout=15):
        client = opencode_server.Client(server.url, PASSWORD)
        tree = opencode_server.start(client, model, effort, str(self.work), session, prompt,
                                     env if env is not None else {"AGENT_TASK": "t1"})
        tree.turn.poll = 0.1
        code = tree.process.wait(timeout)
        lines = []
        while True:
            chunk = tree.process.stdout.read1()
            if not chunk:
                break
            lines.extend(chunk.decode("utf-8").splitlines())
        tree.close()
        return code, [json.loads(line) for line in lines if line.startswith("{")], lines


class DiscoveryTests(unittest.TestCase):
    def test_service_json_is_discovered_and_explicit_url_wins(self):
        with tempfile.TemporaryDirectory() as state:
            target = Path(state) / "opencode" / "service.json"
            target.parent.mkdir()
            target.write_text(json.dumps({"url": "http://127.0.0.1:4096/", "password": "pw", "pid": 1}),
                              encoding="utf-8")
            self.assertEqual(opencode_server.endpoint({"XDG_STATE_HOME": state}), ("http://127.0.0.1:4096", "pw"))
            self.assertEqual(opencode_server.endpoint({"XDG_STATE_HOME": state,
                                                       "AGENT_OPENCODE_SERVER_URL": "http://h:1",
                                                       "AGENT_OPENCODE_SERVER_PASSWORD": "x"}), ("http://h:1", "x"))
            self.assertIsNone(opencode_server.endpoint({"XDG_STATE_HOME": str(Path(state) / "none")}))

    def test_split_model_and_environment(self):
        self.assertEqual(opencode_server.split_model("openrouter/meta/muse-ember-1.1:free", "max"),
                         {"providerID": "openrouter", "id": "meta/muse-ember-1.1:free", "variant": "max"})
        self.assertEqual(opencode_server.split_model("opencode/big-pickle#high", "max"),
                         {"providerID": "opencode", "id": "big-pickle", "variant": "high"})
        self.assertIsNone(opencode_server.split_model(""))
        with self.assertRaises(ValueError):
            opencode_server.split_model("no-provider")
        variables = opencode_server.session_environment({"A": "1", "OPENCODE_SERVER_PASSWORD": "s",
                                                         "OPENCODE_PASSWORD": "s", "AGENT_OPENCODE_SERVER_PASSWORD": "s"})
        self.assertEqual(variables, {"A": "1"})

    def test_connect_refuses_unreachable_or_unauthorized_servers(self):
        with tempfile.TemporaryDirectory() as state:
            with self.assertRaises(opencode_server.ServerUnavailable):
                opencode_server.connect({"XDG_STATE_HOME": state})
        server = FakeOpenCode()
        self.addCleanup(server.close)
        with self.assertRaises(opencode_server.ServerUnavailable):
            opencode_server.connect({"AGENT_OPENCODE_SERVER_URL": server.url, "AGENT_OPENCODE_SERVER_PASSWORD": "bad"})
        client = opencode_server.connect({"AGENT_OPENCODE_SERVER_URL": server.url,
                                          "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertEqual(client.url, server.url)


class TurnTests(ServerCase):
    def test_happy_turn_emits_run_json_lines_and_answers_permissions(self):
        server = self.fake()
        code, events, _ = self.run_turn(server, env={"AGENT_TASK": "t1", "OPENCODE_SERVER_PASSWORD": "leak"})
        self.assertEqual(code, 0)
        self.assertEqual([item["type"] for item in events], ["step_start", "tool_use", "text", "step_finish"])
        session = events[0]["sessionID"]
        self.assertTrue(session.startswith("ses_"))
        info = server.sessions[session]
        self.assertEqual(info["location"], {"directory": str(self.work.resolve())})
        self.assertEqual(info["model"], {"providerID": "openrouter", "id": "meta/m:free", "variant": "max"})
        self.assertEqual(server.environment[session], {"AGENT_TASK": "t1"})
        self.assertEqual(server.prompts, [(session, {"text": "do it", "delivery": "steer"})])
        self.assertEqual(server.replies, [(session, "per_1", {"decision": "once"})])
        tool = events[1]["part"]
        self.assertEqual((tool["tool"], tool["id"], tool["state"]["status"], tool["state"]["input"],
                          tool["state"]["output"]), ("read", "call_1", "completed", {"path": "alpha.txt"}, "alpha body"))
        self.assertEqual(events[2]["part"]["text"], "DONE")
        self.assertEqual(events[3]["part"]["tokens"]["input"], 120)

    def test_lines_feed_the_existing_output_filter(self):
        server = self.fake()
        code, _, lines = self.run_turn(server)
        self.assertEqual(code, 0)
        with tempfile.TemporaryDirectory() as logs:
            with mock.patch.dict(os.environ, {"AGENT_ACTIVITY_FILE": str(Path(logs) / "a.jsonl")}):
                output = OutputFilter("opencode", task="t", logs=logs)
                for line in lines:
                    output.feed(line + "\n")
                output.finish()
                close_activity_writers()
        self.assertTrue(output.session.startswith("ses_"))
        self.assertEqual(output.last_assistant, "DONE")
        self.assertEqual(output.usage.get("input_tokens"), 120)
        self.assertEqual(output.usage.get("cache_read_tokens"), 40)
        self.assertEqual(output.cost, 0.25)
        self.assertEqual(output.provider_error, "")

    def test_foreign_session_events_are_ignored(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.text.ended", "ses_other", assistantMessageID="x", ordinal=0, text="NOT MINE"))
            server.push(event("session.execution.succeeded", "ses_other"))
            server.push(event("session.text.ended", session, assistantMessageID="m", ordinal=0, text="MINE"))
            server.push(event("session.execution.succeeded", session))

        code, events, _ = self.run_turn(self.fake(script))
        self.assertEqual(code, 0)
        self.assertEqual([item["part"]["text"] for item in events if item["type"] == "text"], ["MINE"])

    def test_execution_failure_is_an_error_line_and_exit_one(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.failed", session,
                              error={"type": "provider", "message": "Rate limit exceeded", "retryAfterMs": 3000}))

        code, events, lines = self.run_turn(self.fake(script))
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["type"], "error")
        self.assertEqual(events[-1]["error"]["message"], "Rate limit exceeded")
        output = OutputFilter("opencode", task="t", logs=str(self.folder))
        for line in lines:
            output.feed(line + "\n")
        self.assertEqual(output.provider_error, "Rate limit exceeded")
        self.assertEqual(output.provider_retry_after, 3.0)

    def test_failure_before_promotion_still_fails_the_turn(self):
        def script(server, session, inbox):
            server.push(event("session.execution.failed", session,
                              error={"type": "unknown", "message": "model not found"}))

        code, events, _ = self.run_turn(self.fake(script))
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["error"]["message"], "model not found")

    def test_abort_interrupts_the_session(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.started", session))

        server = self.fake(script)
        client = opencode_server.Client(server.url, PASSWORD)
        tree = opencode_server.start(client, "p/m", "", str(self.work), "", "long task", {})
        tree.turn.poll = 0.1
        deadline = time.monotonic() + 5
        while not tree.turn.promoted and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(tree.turn.promoted)
        tree.kill()
        self.assertEqual(tree.process.wait(5), opencode_server.ABORTED)
        self.assertEqual(server.interrupts, [tree.turn.session_id])
        tree.close()
        self.assertEqual(tree.process.stdout.read1(), b"")

    def test_abort_before_delivery_cancels_the_queued_prompt(self):
        def script(server, session, inbox):
            pass

        server = self.fake(script)
        client = opencode_server.Client(server.url, PASSWORD)
        tree = opencode_server.start(client, "p/m", "", str(self.work), "", "queued", {})
        deadline = time.monotonic() + 5
        while not tree.turn.inbox_id and time.monotonic() < deadline:
            time.sleep(0.02)
        tree.kill()
        self.assertEqual(tree.process.wait(5), opencode_server.ABORTED)
        self.assertEqual(server.deleted_inbox, [(tree.turn.session_id, tree.turn.inbox_id)])
        tree.close()

    def test_resume_reuses_the_session_and_switches_model(self):
        server = self.fake()
        server.sessions["ses_old"] = {"id": "ses_old", "parentID": None, "location": {"directory": "x"}}
        code, events, _ = self.run_turn(server, session="ses_old")
        self.assertEqual(code, 0)
        self.assertEqual(events[0]["sessionID"], "ses_old")
        self.assertEqual(len(server.sessions), 1)
        self.assertEqual(server.models, [("ses_old", {"providerID": "openrouter", "id": "meta/m:free", "variant": "max"})])

    def test_unknown_session_id_is_created_with_that_id(self):
        server = self.fake()
        code, events, _ = self.run_turn(server, session="ses_wanted")
        self.assertEqual(code, 0)
        self.assertIn("ses_wanted", server.sessions)
        self.assertEqual(server.models, [])

    def test_subagent_permission_and_question_forms(self):
        def script(server, session, inbox):
            server.sessions["ses_child"] = {"id": "ses_child", "parentID": session}
            server.sessions["ses_stranger"] = {"id": "ses_stranger", "parentID": None}
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push({"id": "e1", "type": "permission.asked",
                         "data": {"id": "per_stranger", "sessionID": "ses_stranger", "action": "bash", "resources": []}})
            server.push({"id": "e2", "type": "permission.asked",
                         "data": {"id": "per_child", "sessionID": "ses_child", "action": "bash", "resources": []}})
            server.push({"id": "e3", "type": "form.created",
                         "data": {"form": {"id": "frm_q", "sessionID": session, "title": "Pick one",
                                           "metadata": {"kind": "question"}, "fields": []}}})
            deadline = time.monotonic() + 5
            while not server.cancelled_forms and time.monotonic() < deadline:
                time.sleep(0.01)
            server.push(event("session.text.ended", session, assistantMessageID="m", ordinal=0, text="ok"))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        code, _, _ = self.run_turn(server)
        self.assertEqual(code, 0)
        self.assertEqual([item[1] for item in server.replies], ["per_child"])
        self.assertEqual(len(server.cancelled_forms), 1)
        self.assertEqual(server.cancelled_forms[0][1], "frm_q")
        self.assertIn("cannot ask the user questions", server.cancelled_forms[0][2])

    def test_running_background_job_keeps_the_turn_open(self):
        def script(server, session, inbox):
            server.jobs = [{"kind": "subagent", "id": "job1", "sessionID": session, "status": "running",
                            "time": {"started": 2000}, "childSessionID": "ses_sub", "agent": "general",
                            "description": "d"}]
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.text.ended", session, assistantMessageID="m", ordinal=0, text="waiting"))
            server.push(event("session.execution.succeeded", session))
            time.sleep(0.6)
            # The subagent ends and its result resumes the parent, which the server reports as running.
            server.active = {session: "running"}
            server.jobs = []
            server.push(event("session.execution.succeeded", "ses_sub"))
            time.sleep(0.6)
            # WHY: the store already holds the final answer when the server reports the session idle; a
            # completion check that runs before the stream delivers the last events must still print it.
            server.messages[session] = [
                {"id": "m2", "type": "assistant", "time": {"created": 3, "completed": 4},
                 "content": [{"type": "text", "text": "final"}]},
                {"id": "m", "type": "assistant", "time": {"created": 2}, "content": [{"type": "text", "text": "waiting"}]},
                {"id": inbox, "type": "user", "time": {"created": 1}}]
            server.active = {}
            server.push(event("session.text.ended", session, assistantMessageID="m2", ordinal=0, text="final"))
            server.push(event("session.execution.succeeded", session))

        code, events, _ = self.run_turn(self.fake(script))
        self.assertEqual(code, 0)
        self.assertEqual([item["part"]["text"] for item in events if item["type"] == "text"], ["waiting", "final"])


    def test_stored_messages_fill_parts_the_stream_missed(self):
        def script(server, session, inbox):
            server.messages[session] = [
                {"id": "msg_a", "type": "idle", "outcome": "succeeded", "time": {"created": 9}},
                {"id": "msg_b", "type": "assistant", "time": {"created": 5, "completed": 8}, "finish": "stop",
                 "tokens": {"input": 11, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}}, "cost": 0,
                 "content": [{"type": "tool", "id": "call_9", "name": "bash", "time": {"created": 6},
                              "state": {"status": "completed", "input": {"command": "git status"},
                                        "content": [{"type": "text", "text": "clean"}]}},
                             {"type": "text", "text": "FROM STORE"}]},
                {"id": inbox, "type": "user", "time": {"created": 1}}]
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        code, events, _ = self.run_turn(self.fake(script))
        self.assertEqual(code, 0)
        self.assertEqual([item["type"] for item in events], ["step_start", "tool_use", "text", "step_finish"])
        self.assertEqual(events[1]["part"]["state"]["output"], "clean")
        self.assertEqual(events[2]["part"]["text"], "FROM STORE")
        self.assertEqual(events[3]["part"]["tokens"]["input"], 11)

    def test_stored_idle_outcome_decides_failure(self):
        def script(server, session, inbox):
            server.messages[session] = [
                {"id": "msg_i", "type": "idle", "outcome": "failed", "time": {"created": 3},
                 "error": {"type": "provider", "message": "upstream 502"}},
                {"id": inbox, "type": "user", "time": {"created": 1}}]
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        code, events, _ = self.run_turn(self.fake(script))
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["error"]["message"], "upstream 502")


class RuntimeTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(close_activity_writers)
        self.store = Store(self.folder / "logs")
        self.store.update("task", engine="opencode", dir=str(self.work), state="running")

    def test_turn_runner_uses_the_server_and_spawns_no_provider(self):
        server = self.fake()
        provider = get_provider("opencode")
        env = {"AGENT_OPENCODE_TRANSPORT": "server", "AGENT_OPENCODE_SERVER_URL": server.url,
               "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD, "AGENT_OPENCODE_BIN": sys.executable}
        with mock.patch.dict(os.environ, env):
            turn = Turn(self.store, "task", provider, "openrouter/meta/m:free", "max", str(self.work), "", "do it")
            code, output, action, reason, by = turn.run()
        self.assertEqual((code, action), (0, None))
        self.assertEqual(output.last_assistant, "DONE")
        meta = self.store.read("task")
        self.assertEqual(meta.get("transport"), "server")
        self.assertEqual(meta.get("provider_pid"), str(os.getpid()))
        self.assertTrue(meta.get("session", "").startswith("ses_"))
        variables = server.environment[meta["session"]]
        self.assertEqual(variables.get("AGENT_TASK"), "task")
        self.assertNotIn("AGENT_OPENCODE_SERVER_PASSWORD", variables)
        self.assertEqual(variables.get("OPENCODE_CONFIG_CONTENT"), '{"small_model":"openrouter/meta/m:free"}')
        kinds = [record["kind"] for record in __import__("neoxider_agents.dialog", fromlist=["DialogJournal"])
                 .DialogJournal(self.store, "task").records()]
        self.assertEqual(kinds[0], "user")
        self.assertIn("tool", kinds)
        self.assertEqual(kinds[-1], "turn_end")

    def test_stop_control_interrupts_the_server_session(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.started", session))

        server = self.fake(script)
        provider = get_provider("opencode")
        env = {"AGENT_OPENCODE_TRANSPORT": "server", "AGENT_OPENCODE_SERVER_URL": server.url,
               "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD, "AGENT_OPENCODE_BIN": sys.executable}
        turn = Turn(self.store, "task", provider, "p/m", "", str(self.work), "", "long")

        def stopper():
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (turn.tree and turn.tree.turn.promoted):
                time.sleep(0.02)
            turn.action, turn.reason, turn.by = "stop", "stopped by test", "user"
            turn.wake.set()

        threading.Thread(target=stopper, daemon=True).start()
        with mock.patch.dict(os.environ, env):
            code, output, action, reason, by = turn.run()
        self.assertEqual(action, "stop")
        self.assertEqual(code, opencode_server.ABORTED)
        self.assertTrue(server.interrupted.is_set())

    def test_unreachable_server_falls_back_to_the_per_task_client(self):
        provider = get_provider("opencode")
        fake = self.folder / "fake_opencode.py"
        fake.write_text("import json,sys\nsys.stdin.read()\nprint(json.dumps({'type':'text','sessionID':'ses_cli',"
                        "'part':{'id':'p1','type':'text','text':'FROM CLIENT'}}), flush=True)\n", encoding="utf-8")
        with tempfile.TemporaryDirectory() as state:
            env = {"AGENT_OPENCODE_TRANSPORT": "server", "XDG_STATE_HOME": state, "AGENT_OPENCODE_BIN": str(fake)}
            with mock.patch.dict(os.environ, env):
                os.environ.pop("AGENT_OPENCODE_SERVER_URL", None)
                turn = Turn(self.store, "task", provider, "p/m", "", str(self.work), "", "hi")
                code, output, action, reason, by = turn.run()
        self.assertEqual(code, 0)
        self.assertEqual(output.last_assistant, "FROM CLIENT")
        self.assertEqual(self.store.read("task").get("transport"), "")
        self.assertIn("server transport unavailable", self.store.path("task", ".log").read_text(encoding="utf-8"))

    def test_switch_off_keeps_the_client_and_chat_only_never_uses_the_server(self):
        provider = get_provider("opencode")
        with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": ""}):
            self.assertFalse(provider.server_wanted())
            self.assertIsNone(provider.server_launch("p/m", "", str(self.work)))
        with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": "server"}):
            self.assertTrue(provider.server_wanted())
            self.assertFalse(provider.server_wanted(chat_only=True))
            with mock.patch.dict(os.environ, {"AGENT_OPENCODE_STANDALONE": "1"}):
                self.assertFalse(provider.server_wanted())

    def test_server_mode_command_skips_cli_probes(self):
        provider = get_provider("opencode")
        with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": "server", "AGENT_OPENCODE_BIN": sys.executable}):
            with mock.patch("neoxider_agents.providers.capture", side_effect=AssertionError("probe ran")):
                argv, env = provider.command("openrouter/x", "max", str(self.work), session="ses_1")
        self.assertEqual(argv[-6:], ["--format", "json", "-m", "openrouter/x#max", "-s", "ses_1"])
        self.assertEqual(env["AGENT_OPENCODE_WRAPPED"], "1")


if __name__ == "__main__":
    unittest.main()
