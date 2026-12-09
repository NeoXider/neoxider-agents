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
        self.info = {"version": "2.4.0", "pid": 1}
        # Fault injection: {(method, path prefix): [("status", 500) or ("sleep", seconds), remaining count]}.
        self.faults = {}
        self.refuse_streams = 0
        self.subscriptions = 0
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
            self.subscriptions += 1
            if self.refuse_streams:
                self.refuse_streams -= 1
                inbox.put(None)  # this stream ends right after its greeting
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

    def drop_streams(self):
        """Close every open event stream (a network blip)."""
        with self.lock:
            subscribers = list(self.subscribers)
        for subscriber in subscribers:
            subscriber.put(None)

    def fault(self, method, prefix, action, count=1):
        self.faults[(method, prefix)] = [action, count]

    def handle(self, handler, method):
        parsed = urllib.parse.urlparse(handler.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        self.requests.append((method, path))
        if path == "/doc":
            return handler.send_json(200, {})
        if not handler.authorized():
            return None
        for (fault_method, prefix), item in list(self.faults.items()):
            if fault_method == method and path.startswith(prefix) and item[1] > 0:
                item[1] -= 1
                kind, value = item[0]
                if kind == "sleep":
                    time.sleep(value)
                else:
                    return handler.send_json(value, {"_tag": "Injected", "message": "injected %s" % value})
        parts = path.strip("/").split("/")
        if path == "/api/info":
            return handler.send_json(200, self.info)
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
        while tree.process.stdout.read1():
            pass  # the closing telemetry line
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
            server.push(event("session.execution.started", session))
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

    FAKE_CLIENT = ("import json,sys\nsys.stdin.read()\nprint(json.dumps({'type':'text','sessionID':'ses_cli',"
                   "'part':{'id':'p1','type':'text','text':'FROM CLIENT'}}), flush=True)\n")

    def client_turn(self, env):
        provider = get_provider("opencode")
        fake = self.folder / "fake_opencode.py"
        fake.write_text(self.FAKE_CLIENT, encoding="utf-8")
        with mock.patch.dict(os.environ, dict(env, AGENT_OPENCODE_BIN=str(fake))):
            for key in ("AGENT_OPENCODE_TRANSPORT", "AGENT_OPENCODE_SERVER_URL"):
                if key not in env:
                    os.environ.pop(key, None)
            turn = Turn(self.store, "task", provider, "p/m", "", str(self.work), "", "hi")
            return turn.run()

    def test_unreachable_server_falls_back_to_the_per_task_client(self):
        with tempfile.TemporaryDirectory() as state:
            code, output, action, reason, by = self.client_turn({"XDG_STATE_HOME": state})
        self.assertEqual(code, 0)
        self.assertEqual(output.last_assistant, "FROM CLIENT")
        self.assertEqual(self.store.read("task").get("transport"), "")
        self.assertIn("server transport unavailable", self.store.path("task", ".log").read_text(encoding="utf-8"))

    def test_server_is_the_default_and_client_opts_out(self):
        provider = get_provider("opencode")
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("AGENT_OPENCODE_TRANSPORT", None)
            os.environ.pop("AGENT_OPENCODE_STANDALONE", None)
            os.environ.pop("AGENT_CHAT_ONLY", None)
            self.assertTrue(provider.server_wanted())
            self.assertFalse(provider.server_wanted(chat_only=True))
            for value in ("server", " Server "):
                with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": value}):
                    self.assertTrue(provider.server_wanted())
            with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": "client"}):
                self.assertFalse(provider.server_wanted())
                self.assertIsNone(provider.server_launch("p/m", "", str(self.work)))
            with mock.patch.dict(os.environ, {"AGENT_OPENCODE_STANDALONE": "1"}):
                self.assertFalse(provider.server_wanted())
            with mock.patch.dict(os.environ, {"AGENT_CHAT_ONLY": "1"}):
                self.assertFalse(provider.server_wanted())

    def test_client_opt_out_never_contacts_the_server(self):
        server = self.fake()
        code, output, _, _, _ = self.client_turn({"AGENT_OPENCODE_TRANSPORT": "client",
                                                  "AGENT_OPENCODE_SERVER_URL": server.url,
                                                  "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertEqual((code, output.last_assistant), (0, "FROM CLIENT"))
        self.assertEqual(server.requests, [])

    def test_command_is_the_client_argv_on_both_transports(self):
        provider = get_provider("opencode")
        with mock.patch.dict(os.environ, {"AGENT_OPENCODE_BIN": sys.executable}):
            os.environ.pop("AGENT_OPENCODE_TRANSPORT", None)
            default = provider.command("openrouter/x", "max", str(self.work), session="ses_1")
            with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": "client"}):
                client = provider.command("openrouter/x", "max", str(self.work), session="ses_1")
        self.assertEqual(default, client)
        self.assertEqual(default[0][1:4], ["run", "--auto", "--format"])

    def test_supported_version_is_accepted(self):
        server = self.fake()
        server.info = {"version": "2.4.7", "pid": 1}
        client = opencode_server.connect({"AGENT_OPENCODE_SERVER_URL": server.url,
                                          "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertEqual(client.url, server.url)
        self.assertEqual(opencode_server.server_version({"version": "v2.4.0"}), (2, 4))

    def test_unsupported_version_falls_back_to_the_client(self):
        server = self.fake()
        server.info = {"version": "2.6.0", "pid": 1}
        with self.assertRaises(opencode_server.ServerUnavailable) as caught:
            opencode_server.connect({"AGENT_OPENCODE_SERVER_URL": server.url,
                                     "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertIn("2.6.0, outside the supported 2.4.x, 2.5.x", str(caught.exception))
        code, output, _, _, _ = self.client_turn({"AGENT_OPENCODE_SERVER_URL": server.url,
                                                  "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertEqual((code, output.last_assistant), (0, "FROM CLIENT"))
        log = self.store.path("task", ".log").read_text(encoding="utf-8")
        self.assertEqual(log.count("[server-transport]"), 1)
        self.assertIn("outside the supported 2.4.x, 2.5.x", log)
        self.assertNotIn(("POST", "/api/session"), server.requests)

    def test_missing_version_falls_back_to_the_client(self):
        server = self.fake()
        server.info = {"pid": 1}
        with self.assertRaises(opencode_server.ServerUnavailable) as caught:
            opencode_server.connect({"AGENT_OPENCODE_SERVER_URL": server.url,
                                     "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertIn("no readable version", str(caught.exception))
        code, output, _, _, _ = self.client_turn({"AGENT_OPENCODE_SERVER_URL": server.url,
                                                  "AGENT_OPENCODE_SERVER_PASSWORD": PASSWORD})
        self.assertEqual((code, output.last_assistant), (0, "FROM CLIENT"))
        self.assertIn("no readable version", self.store.path("task", ".log").read_text(encoding="utf-8"))


class TurnHelpers(ServerCase):
    """Start a turn on the fake server, collect its JSON lines, build stored transcripts."""

    def start_turn(self, server, session="", prompt="do it", env=None):
        client = opencode_server.Client(server.url, PASSWORD)
        tree = opencode_server.start(client, "p/m", "", str(self.work), session, prompt, env or {})
        tree.turn.poll = 0.05
        tree.turn.PROBE_EVERY = 0.3
        return tree

    def finish(self, tree, timeout=15):
        code = tree.process.wait(timeout)
        lines = []
        while True:
            chunk = tree.process.stdout.read1()
            if not chunk:
                break
            lines.extend(chunk.decode("utf-8").splitlines())
        tree.close()
        return code, [json.loads(line) for line in lines if line.startswith("{")]

    @staticmethod
    def stored(inbox, text="FROM STORE", outcome="succeeded", error=None):
        idle = {"id": "msg_idle", "type": "idle", "outcome": outcome, "time": {"created": 9}}
        if error:
            idle["error"] = error
        return [idle,
                {"id": "msg_a1", "type": "assistant", "time": {"created": 5, "completed": 8},
                 "content": [{"type": "text", "text": text}]},
                {"id": inbox, "type": "user", "time": {"created": 1}}]


class AuditTests(TurnHelpers):
    """Reconnect gaps, error exits, prompt stop and failed lookups (audit round 1: F1, F2, F4, F5, F6, F13)."""

    def test_outcome_lost_in_a_stream_gap_is_read_back(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            time.sleep(0.2)
            server.drop_streams()
            server.messages[session] = self.stored(inbox)
            server.push(event("session.execution.succeeded", session))  # nobody is subscribed right now

        server = self.fake(script)
        code, events = self.finish(self.start_turn(server))
        self.assertEqual(code, 0)
        self.assertEqual([item["part"]["text"] for item in events if item["type"] == "text"], ["FROM STORE"])
        self.assertGreaterEqual(server.subscriptions, 2)

    def test_lost_delivery_and_outcome_without_any_stream_event(self):
        def script(server, session, inbox):
            server.messages[session] = self.stored(inbox, text="ONLY STORED")

        code, events = self.finish(self.start_turn(self.fake(script)))
        self.assertEqual(code, 0)
        self.assertEqual([item["part"]["text"] for item in events if item["type"] == "text"], ["ONLY STORED"])

    def test_first_event_of_a_stream_is_kept_unless_it_is_the_greeting(self):
        server = self.fake()
        client = opencode_server.Client(server.url, PASSWORD)
        turn = opencode_server.ServerTurn(client, "p/m", "", str(self.work), "", "x", {})

        class Stream:
            def __init__(self, items):
                self.items = items

            def __iter__(self):
                return iter(self.items)

            def close(self):
                pass

        real = {"type": "session.text.ended", "data": {"sessionID": "ses_x"}}
        with mock.patch.object(client, "events", return_value=Stream([real])):
            turn._subscribe()
        self.assertEqual(turn.events.get(timeout=2)["type"], "session.text.ended")
        greeting = {"type": "server.connected", "data": {}}
        with mock.patch.object(client, "events", return_value=Stream([greeting, real])):
            turn._subscribe()
        kinds = [turn.events.get(timeout=2)["type"] for _ in range(3)]
        self.assertEqual([kind for kind in kinds if kind != "_disconnected"], ["session.text.ended"])

    def test_reconnect_limit_fails_the_turn_and_interrupts_the_session(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            time.sleep(0.1)
            server.refuse_streams = 100
            server.drop_streams()

        server = self.fake(script)
        tree = self.start_turn(server)
        code, events = self.finish(tree, timeout=30)
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("dropped", events[-1]["error"]["message"])
        self.assertIn(tree.turn.session_id, server.interrupts)

    def test_any_error_exit_after_the_prompt_interrupts_the_session(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            time.sleep(0.3)
            server.push(event("session.text.ended", session, assistantMessageID="m", ordinal=0, text="x"))

        server = self.fake(script)
        tree = self.start_turn(server)
        with mock.patch.object(tree.turn, "_translate", side_effect=RuntimeError("boom")):
            code, events = self.finish(tree)
        self.assertEqual(code, 1)
        self.assertIn("boom", events[-1]["error"]["message"])
        self.assertEqual(server.interrupts, [tree.turn.session_id])

    def test_stop_during_a_blocking_call_is_prompt(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        server.fault("GET", "/api/experimental/job", ("sleep", 30), count=5)
        tree = self.start_turn(server)
        deadline = time.monotonic() + 10
        while not any(path == "/api/experimental/job" for _, path in server.requests) and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        started = time.monotonic()
        tree.kill()
        self.assertEqual(tree.process.wait(5), opencode_server.ABORTED)
        self.assertLess(time.monotonic() - started, 4.5)
        self.assertIn(tree.turn.session_id, server.interrupts)
        tree.close()

    def test_stop_before_the_prompt_sends_no_prompt(self):
        server = self.fake()
        server.fault("PUT", "/api/session/", ("sleep", 30))
        tree = self.start_turn(server)
        deadline = time.monotonic() + 10
        while not any(method == "PUT" for method, _ in server.requests) and time.monotonic() < deadline:
            time.sleep(0.02)
        tree.kill()
        self.assertEqual(tree.process.wait(5), opencode_server.ABORTED)
        tree.close()
        self.assertEqual(server.prompts, [])

    def test_failed_lookups_never_complete_the_turn_early(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        for prefix in ("/api/experimental/job", "/api/session/active"):
            server.fault("GET", prefix, ("status", 500), count=2)
        server.fault("POST", "/api/experimental/session/", ("status", 503), count=2)
        tree = self.start_turn(server)
        code, _ = self.finish(tree, timeout=20)
        self.assertEqual(code, 0)
        jobs = [path for _, path in server.requests if path == "/api/experimental/job"]
        self.assertGreaterEqual(len(jobs), 3, "a 5xx was read as 'nothing running'")

    def test_inbox_errors_and_running_children_keep_waiting(self):
        def script(server, session, inbox):
            server.active = {session: {"type": "running"}}  # the live server reports objects
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.started", session))
            server.push(event("session.execution.succeeded", session))
            server.push(event("session.execution.started", session))  # re-run (e.g. a subagent result)
            time.sleep(0.8)
            server.active = {}
            server.push(event("session.text.ended", session, assistantMessageID="m2", ordinal=0, text="late"))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        server.fault("GET", "/api/session/", ("status", 500), count=0)
        code, events = self.finish(self.start_turn(server), timeout=20)
        self.assertEqual(code, 0)
        self.assertIn("late", [item["part"]["text"] for item in events if item["type"] == "text"])

    def test_failed_child_lookup_is_retried_not_cached(self):
        def script(server, session, inbox):
            server.sessions["ses_child"] = {"id": "ses_child", "parentID": session}
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.fault("GET", "/api/session/ses_child", ("status", 503), count=1)
            server.push({"id": "e1", "type": "permission.asked",
                         "data": {"id": "per_1", "sessionID": "ses_child", "action": "bash", "resources": []}})
            time.sleep(0.3)
            server.push({"id": "e2", "type": "permission.asked",
                         "data": {"id": "per_2", "sessionID": "ses_child", "action": "bash", "resources": []}})
            deadline = time.monotonic() + 5
            while not server.replies and time.monotonic() < deadline:
                time.sleep(0.02)
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        code, _ = self.finish(self.start_turn(server))
        self.assertEqual(code, 0)
        # WHY both: the request whose lookup failed is retried from the loop, not dropped (audit round 2, N1)
        self.assertEqual(sorted(item[1] for item in server.replies), ["per_1", "per_2"])

    def test_two_concurrent_turns_on_one_server_stay_apart(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            time.sleep(0.2)
            server.push(event("session.text.ended", session, assistantMessageID="m_" + session, ordinal=0,
                              text="answer for " + session))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        first, second = self.start_turn(server, prompt="one"), self.start_turn(server, prompt="two")
        (code1, events1), (code2, events2) = self.finish(first), self.finish(second)
        self.assertEqual((code1, code2), (0, 0))
        texts1 = [item["part"]["text"] for item in events1 if item["type"] == "text"]
        texts2 = [item["part"]["text"] for item in events2 if item["type"] == "text"]
        self.assertEqual(texts1, ["answer for " + first.turn.session_id])
        self.assertEqual(texts2, ["answer for " + second.turn.session_id])
        self.assertNotEqual(first.turn.session_id, second.turn.session_id)

    def test_late_outcome_of_an_earlier_execution_does_not_fail_the_new_prompt(self):
        def script(server, session, inbox):
            stale = event("session.execution.interrupted", session, reason="user")
            stale["created"] = 500  # before this prompt's admission (1000)
            server.push(stale)
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.text.ended", session, assistantMessageID="m", ordinal=0, text="fine"))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        server.sessions["ses_old"] = {"id": "ses_old", "parentID": None}
        code, events = self.finish(self.start_turn(server, session="ses_old"))
        self.assertEqual(code, 0)

    def test_resumed_session_still_running_is_interrupted_before_the_prompt(self):
        server = self.fake()
        server.sessions["ses_old"] = {"id": "ses_old", "parentID": None}
        server.active = {"ses_old": {"type": "running"}}
        original = server.handle

        def handle(handler, method):
            if handler.path.startswith("/api/session/ses_old/interrupt"):
                server.active = {}
            return original(handler, method)

        server.handle = handle
        code, _ = self.finish(self.start_turn(server, session="ses_old"))
        self.assertEqual(code, 0)
        order = [(method, path) for method, path in server.requests if path.startswith("/api/session/ses_old/")]
        self.assertLess(order.index(("POST", "/api/session/ses_old/interrupt")),
                        order.index(("POST", "/api/session/ses_old/prompt")))

    def test_cancel_reaches_known_descendants(self):
        def script(server, session, inbox):
            server.sessions["ses_kid"] = {"id": "ses_kid", "parentID": session}
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push({"id": "e1", "type": "permission.asked",
                         "data": {"id": "per_k", "sessionID": "ses_kid", "action": "bash", "resources": []}})

        server = self.fake(script)
        tree = self.start_turn(server)
        deadline = time.monotonic() + 5
        while not server.replies and time.monotonic() < deadline:
            time.sleep(0.02)
        tree.kill()
        tree.process.wait(5)
        tree.close()
        self.assertEqual(sorted(server.interrupts), sorted([tree.turn.session_id, "ses_kid"]))

    def test_secret_looking_variables_never_reach_the_session(self):
        variables = opencode_server.session_environment({
            "OPENAI_API_KEY": "s", "GITHUB_TOKEN": "s", "AWS_SECRET_ACCESS_KEY": "s", "DB_PASSWORD": "s",
            "MY_COOKIE": "s", "GOOGLE_APPLICATION_CREDENTIALS": "s", "SSH_PRIVATE_KEY_PATH": "s",
            "GIT_AUTHOR_NAME": "Neoxider", "PWD": "D:/w", "AGENT_TASK": "t1", "PATH": "C:/bin", "KEYBOARD_LAYOUT": "us"})
        self.assertEqual(sorted(variables), ["AGENT_TASK", "GIT_AUTHOR_NAME", "KEYBOARD_LAYOUT", "PATH", "PWD"])

    def test_plain_http_remote_server_is_refused(self):
        with self.assertRaises(opencode_server.ServerUnavailable) as caught:
            opencode_server.connect({"AGENT_OPENCODE_SERVER_URL": "http://10.1.2.3:4096",
                                     "AGENT_OPENCODE_SERVER_PASSWORD": "x"})
        self.assertIn("plain-http", str(caught.exception))

    def test_server_mode_never_builds_a_stub_argv(self):
        provider = get_provider("opencode")
        with mock.patch.dict(os.environ, {"AGENT_OPENCODE_TRANSPORT": "server", "AGENT_OPENCODE_BIN": sys.executable}):
            self.assertEqual(provider.command("openrouter/x", "max", str(self.work), session="ses_1"),
                             provider.process_command("openrouter/x", "max", str(self.work), session="ses_1"))


class RoundThreeTests(TurnHelpers):
    """Audit round 2 findings N1-N5, N7, N9."""

    def test_reply_failure_is_retried_until_answered(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.fault("POST", "/api/session/%s/permission/" % session, ("status", 503), count=2)
            server.push({"id": "e1", "type": "permission.asked",
                         "data": {"id": "per_x", "sessionID": session, "action": "bash", "resources": []}})
            deadline = time.monotonic() + 5
            while not server.replies and time.monotonic() < deadline:
                time.sleep(0.02)
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        code, _ = self.finish(self.start_turn(server))
        self.assertEqual(code, 0)
        self.assertEqual([item[1] for item in server.replies], ["per_x"])

    def test_missing_job_api_does_not_block_completion(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        server.fault("GET", "/api/experimental/job", ("status", 404), count=10000)
        code, _ = self.finish(self.start_turn(server))
        self.assertEqual(code, 0)

    def test_completion_checks_failing_too_long_fail_and_interrupt(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        server.fault("GET", "/api/experimental/job", ("status", 500), count=10000)
        tree = self.start_turn(server)
        tree.turn.CHECK_FAIL_BUDGET = 0.5
        code, events = self.finish(tree)
        self.assertEqual(code, 1)
        self.assertIn("completion checks kept failing", events[-1]["error"]["message"])
        self.assertIn(tree.turn.session_id, server.interrupts)

    def test_stop_during_a_slow_prompt_post_removes_the_admitted_prompt(self):
        server = self.fake(lambda *args: None)
        original = server.handle

        def handle(handler, method):
            if method == "POST" and handler.path.endswith("/prompt"):
                time.sleep(1.0)
            return original(handler, method)

        server.handle = handle
        tree = self.start_turn(server)
        deadline = time.monotonic() + 5
        while not tree.turn.prompt_sent and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        tree.kill()
        self.assertEqual(tree.process.wait(5), opencode_server.ABORTED)
        tree.close()
        deadline = time.monotonic() + 5
        while not server.deleted_inbox and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(server.prompts), 1)
        self.assertEqual(server.deleted_inbox, [(tree.turn.session_id, "msg_inbox1")])
        prompt_at = server.requests.index(("POST", "/api/session/%s/prompt" % tree.turn.session_id))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            interrupts = [i for i, item in enumerate(server.requests) if item[1].endswith("/interrupt")]
            if interrupts and max(interrupts) > prompt_at:
                break
            time.sleep(0.02)
        last_interrupt = max(i for i, item in enumerate(server.requests) if item[1].endswith("/interrupt"))
        self.assertGreater(last_interrupt, prompt_at, "nothing interrupted the session after the late admission")

    def test_unknown_outcome_waits_the_quiet_window_and_interrupts(self):
        def script(server, session, inbox):
            server.messages[session] = [{"id": inbox, "type": "user", "time": {"created": 1}}]
            server.push(event("session.inbox.delivered", session, inboxID=inbox))

        server = self.fake(script)
        tree = self.start_turn(server)
        tree.turn.PROBE_EVERY = 0.1
        tree.turn.QUIET_WINDOW = 0.8
        started = time.monotonic()
        code, events = self.finish(tree)
        self.assertGreaterEqual(time.monotonic() - started, 0.8)
        self.assertEqual(code, 1)
        self.assertIn("without a recorded outcome", events[-1]["error"]["message"])
        self.assertIn(tree.turn.session_id, server.interrupts)

    def test_short_quiet_spell_then_a_normal_run_is_not_misread(self):
        def script(server, session, inbox):
            server.messages[session] = [{"id": inbox, "type": "user", "time": {"created": 1}}]
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            time.sleep(0.6)
            server.active = {session: {"type": "running"}}
            server.push(event("session.execution.started", session))
            time.sleep(0.3)
            server.active = {}
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        tree = self.start_turn(server)
        tree.turn.PROBE_EVERY = 0.1
        tree.turn.QUIET_WINDOW = 5.0
        code, _ = self.finish(tree)
        self.assertEqual(code, 0)
        self.assertEqual(server.interrupts, [])

    def test_active_entries_are_read_precisely(self):
        running = opencode_server.ServerTurn._running
        self.assertTrue(running({"type": "running"}))
        self.assertTrue(running("running"))
        for entry in (None, {}, {"type": "idle"}, {"type": "retry"}, "idle"):
            self.assertFalse(running(entry), entry)

    def test_stale_own_listing_after_the_outcome_does_not_block(self):
        def script(server, session, inbox):
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.active = {session: {"type": "running"}}  # never cleared by this server
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        tree = self.start_turn(server)
        tree.turn.STALE_GRACE = 0.3
        code, _ = self.finish(tree)
        self.assertEqual(code, 0)

    def test_probe_reads_only_the_newest_page(self):
        def script(server, session, inbox):
            server.messages[session] = [{"id": inbox, "type": "user", "time": {"created": 1}}]
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            time.sleep(1.0)
            server.messages[session] = self.stored(inbox)
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        seen = []
        original = server.handle

        def handle(handler, method):
            if "/message" in handler.path:
                seen.append(handler.path)
            return original(handler, method)

        server.handle = handle
        tree = self.start_turn(server)
        tree.turn.PROBE_EVERY = 0.1
        code, _ = self.finish(tree)
        self.assertEqual(code, 0)
        probes = [path for path in seen if "limit=20" in path]
        settles = [path for path in seen if "limit=200" in path]
        self.assertGreaterEqual(len(probes), 3)
        self.assertLessEqual(len(settles), 2, "the whole transcript was read on every probe")

    def test_secret_pass_list_and_extra_secret_words(self):
        variables = opencode_server.session_environment({
            "GH_TOKEN": "t", "NPM_TOKEN": "t", "GITHUB_PAT": "t", "SERVICE_AUTH": "t", "GIT_AUTHOR_EMAIL": "a@b",
            "AGENT_OPENCODE_SERVER_ENV_PASS": "gh_token, OTHER"})
        self.assertEqual(sorted(variables), ["AGENT_OPENCODE_SERVER_ENV_PASS", "GH_TOKEN", "GIT_AUTHOR_EMAIL"])

    def test_a_stream_that_connects_after_the_turn_gave_up_is_closed(self):
        server = self.fake()
        client = opencode_server.Client(server.url, PASSWORD)
        turn = opencode_server.ServerTurn(client, "p/m", "", str(self.work), "", "x", {})

        class Late:
            closed = False

            def __iter__(self):
                return iter([{"type": "server.connected"}])

            def close(self):
                Late.closed = True

        def slow_events(*args, **kwargs):
            time.sleep(0.5)
            return Late()

        with mock.patch.object(client, "events", side_effect=slow_events):
            with self.assertRaises(opencode_server.ServerUnavailable):
                turn._subscribe(wait=0.2)
            time.sleep(0.8)
        self.assertTrue(Late.closed)
        self.assertNotIsInstance(turn.stream, Late)

    def test_interrupted_before_delivery_never_fails_the_new_prompt(self):
        def script(server, session, inbox):
            late = event("session.execution.interrupted", session, reason="user")
            late["created"] = 5000  # after this prompt's admission (1000): still an earlier execution
            server.push(late)
            server.push(event("session.inbox.delivered", session, inboxID=inbox))
            server.push(event("session.execution.succeeded", session))

        server = self.fake(script)
        server.sessions["ses_old"] = {"id": "ses_old", "parentID": None}
        code, _ = self.finish(self.start_turn(server, session="ses_old"))
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
