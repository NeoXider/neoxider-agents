"""Fleet HTTP/security integration against isolated state and an ephemeral loopback server.

No CLI agents, provider calls, user state, configuration or fixed ports are involved.
Run: python -m unittest discover -s tests -p test_fleet_gui.py -v
"""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("fleet_gui", ROOT / "gui.py")
gui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gui)
from neoxider_agents.events import EventStore
from neoxider_agents.state import Store


class FleetHTTPTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="fleet-http-")
        self.logdir = patch.object(gui, "LOGDIR", self.scratch.name)
        self.logdir.start()
        self.auth = patch.object(gui, "GUI_TOKEN", "")
        self.auth.start()
        self.store = Store(self.scratch.name)
        self.store.update("one", state="done", parent="/root/fleet", dir="C:/fixture", engine="codex",
                          resolved_model="resolved", model_requested="requested", files=1,
                          delta_known=1, changed_names="src/a.py", owns="src/**", cost_usd="0.25")
        self.store.update("two", state="stopped", parent="/root/other", dir="C:/fixture", engine="codex")
        self.events = EventStore(self.scratch.name)
        self.events.emit("one", kind="task.done", data={"detail": "<img onerror=bad>"})
        self.events.emit("one", kind="message.accepted", data={"detail": "receipt is separate"})
        self.events.emit("two", kind="task.stopped", data={})
        self.server = gui.Srv(("127.0.0.1", 0), gui.H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.auth.stop()
        self.logdir.stop()
        self.scratch.cleanup()

    def request(self, method, path, body=None, headers=None, raw=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        payload = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        values = {"Content-Type": "application/json"}
        values.update(headers or {})
        try:
            connection.request(method, path, payload, values)
            response = connection.getresponse()
            data = response.read()
            return response.status, json.loads(data), dict(response.getheaders()), data
        finally:
            connection.close()

    def get_events(self, task="one", after=None, **kwargs):
        query = {"task": task, **kwargs}
        if after is not None:
            query["after"] = json.dumps(after)
        return self.request("GET", "/api/task/events?" + urlencode(query))

    def ack(self, task="one", cursor=None, consumer="gui-test", **kwargs):
        return self.request("POST", "/api/task/events/ack", {
            "task": task, "cursor": cursor if cursor is not None else {"task": task, "seq": 1},
            "consumer": consumer}, **kwargs)

    def test_fleet_integrates_filters_current_state_models_cost_and_cached_delta(self):
        code, data, headers, _ = self.request("GET", "/api/fleet")
        self.assertEqual(code, 200)
        self.assertEqual(data["summary"], dict(active=0, done=1, attention=1, error=0))
        self.assertEqual(data["summary_scope"], "returned page")
        one = next(task for task in data["tasks"] if task["name"] == "one")
        self.assertEqual((one["model_requested"], one["model_resolved"]), ("requested", "resolved"))
        self.assertEqual(one["cost"]["amount"], .25)
        self.assertIn("telemetry", one["cost"]["provenance"])
        self.assertEqual(one["delta"]["paths"], ["src/a.py"])
        self.assertFalse(one["controls"]["stop"])
        self.assertTrue(one["controls"]["resume"])
        self.assertEqual(one["capabilities"], {"supports_interrupt": True,
                                               "supports_steer": False, "supports_resume": True})
        self.assertEqual((one["handoff_from"], one["handoff_to"]), ("", ""))
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        query = urlencode(dict(parent="/root/fleet", group="C:/fixture"))
        self.assertEqual([task["name"] for task in self.request("GET", "/api/fleet?" + query)[1]["tasks"]], ["one"])

    def test_quiet_fleet_tasks_use_core_effective_state(self):
        # B3: GUI delegates to lifecycle.effective(); a live owner silent past
        # AGENT_STALE_SEC is idle regardless of the per-task silence_sec legacy field.
        quiet_since = time.time() - gui.STALE_SEC - 1
        self.store.update("watchdog-off", state="running", activity_epoch=quiet_since, silence_sec=0)
        self.store.update("watchdog-on", state="running", activity_epoch=quiet_since, silence_sec=600)
        with patch("neoxider_agents.lifecycle.owner_alive", return_value=True):
            code, data, _, _ = self.request("GET", "/api/fleet")
        self.assertEqual(code, 200)
        states = {row["name"]: row["state"] for row in data["tasks"]}
        self.assertEqual(states["watchdog-off"], "idle")
        self.assertEqual(states["watchdog-on"], "idle")
        self.assertEqual(data["summary"]["active"], 2)

    def test_task_bound_paging_and_ack_are_persisted_independent_consumers(self):
        code, page, _, _ = self.get_events(limit=1)
        self.assertEqual(code, 200)
        self.assertEqual(page["cursor"], dict(task="one", seq=1))
        self.assertTrue(page["more"])
        self.assertEqual(self.events.cursor("one", "gui-test"), 0)  # A GET never acknowledges.
        self.assertEqual(self.ack(cursor=page["cursor"])[0], 200)
        self.assertEqual(EventStore(self.scratch.name).cursor("one", "gui-test"), 1)
        self.assertEqual(self.events.cursor("one", "gui-other"), 0)
        second = self.get_events(after=page["cursor"])[1]
        self.assertEqual([event["seq"] for event in second["events"]], [2])
        self.assertEqual(self.ack(cursor=second["cursor"])[0], 200)
        self.assertFalse(self.ack(cursor=page["cursor"])[1]["advanced"])
        self.assertEqual(self.events.cursor("one", "gui-test"), 2)

    def test_cross_task_scalar_ahead_and_invalid_consumer_cursors_fail(self):
        for cursor in ({"task": "two", "seq": 1}, 1, {"task": "one", "seq": True},
                       {"task": "one", "seq": 99}, {"task": "one", "seq": 1, "extra": 0}):
            with self.subTest(cursor=cursor):
                self.assertEqual(self.get_events(after=cursor)[0], 400)
                self.assertEqual(self.ack(cursor=cursor)[0], 400)
        for consumer in ("../outside", "a" * 65, "", [], True, 123):
            self.assertEqual(self.ack(consumer=consumer)[0], 400)
        self.assertEqual(self.get_events(consumer="../outside")[0], 400)
        self.assertEqual(self.get_events(after={"task": "one", "seq": "1"})[0], 200)
        self.assertEqual(self.events.cursor("one", "gui-test"), 0)

    def test_auth_token_cookie_csrf_and_network_host_guards(self):
        gui.GUI_TOKEN = "fixture-secret"
        for method, path, body in (("GET", "/api/fleet", None), ("GET", "/api/task/events?task=one", None),
                                   ("POST", "/api/task/events/ack", dict(task="one", consumer="gui-test", cursor=dict(task="one", seq=1)))):
            self.assertEqual(self.request(method, path, body)[0], 401)
            self.assertEqual(self.request(method, path, body, {"X-Agent-Token": "fixture-secret"})[0], 200)
            self.assertEqual(self.request(method, path, body, {"Cookie": "agent_gui_token=fixture-secret"})[0], 200)
        self.assertFalse(gui.gui_authorized("10.0.0.5", {}, "/api/fleet"))
        gui.GUI_TOKEN = ""
        self.assertEqual(self.ack(headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.ack(headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.ack(headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.ack(headers={"Content-Type": "text/plain"})[0], 415)

    def test_individual_controls_inherit_auth_csrf_without_launching_real_agents(self):
        with patch.object(gui, "spawn") as spawn, patch.object(gui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            for action in ("send", "stop", "resume"):
                path, body = "/api/task/" + action, {"task": "one", "message": "go"}
                gui.GUI_TOKEN = "fixture-secret"
                self.assertEqual(self.request("POST", path, body)[0], 401)
                self.assertEqual(self.request("POST", path, body, {"X-Agent-Token": "fixture-secret"})[0], 200)
                gui.GUI_TOKEN = ""
                self.assertEqual(self.request("POST", path, body, {"Origin": "https://evil.example"})[0], 403)
            self.assertEqual(spawn.call_count, 2)

    def test_json_body_limits_malformed_and_unknown_fields(self):
        self.assertEqual(self.request("POST", "/api/task/events/ack", raw=b"x" * (gui.EVENT_BODY_CAP + 1))[0], 413)
        for raw in (b"[]", b"null", b"{", b'{"task":"one"}'):
            self.assertEqual(self.request("POST", "/api/task/events/ack", raw=raw)[0], 400)
        self.assertEqual(self.request("POST", "/api/task/events/ack", raw=b"{}", headers={"Content-Length": "bad"})[0], 400)
        self.assertEqual(self.request("POST", "/api/task/events/ack", raw=b"{}", headers={"Content-Length": "9" * 5000})[0], 413)
        body = dict(task="one", consumer="gui-test", cursor=dict(task="one", seq=1), callback="https://outside")
        self.assertEqual(self.request("POST", "/api/task/events/ack", body)[0], 400)

    def test_traversal_missing_tasks_and_static_fleet_auth(self):
        for task in ("../outside", "C:/outside", "--all-mine", "a\\b"):
            self.assertEqual(self.get_events(task=task)[0], 400)
            self.assertEqual(self.ack(task=task)[0], 400)
        self.assertEqual(self.get_events(task="missing")[0], 404)
        self.assertEqual(self.ack(task="missing")[0], 404)
        gui.GUI_TOKEN = "fixture-secret"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("GET", "/static/fleet.js")
            response = connection.getresponse()
            self.assertEqual(response.status, 401)
            response.read()
        finally:
            connection.close()

    def test_corrupt_events_never_become_successful_empty_replay_or_ack(self):
        with self.events.path("one").open("ab") as stream:
            stream.write(b'{"bad":true}\n')
        self.assertEqual(self.get_events()[0], 409)
        self.assertEqual(self.ack()[0], 409)

    def test_torn_tail_is_reported_without_replaying_raw_logs(self):
        with self.events.path("one").open("ab") as stream:
            stream.write(b'{"incomplete"')
        (Path(self.scratch.name) / "one.log").write_text("RAW SECRET LOG", encoding="utf-8")
        code, page, _, raw = self.get_events()
        self.assertEqual(code, 200)
        self.assertTrue(page["torn"])
        self.assertEqual(len(page["events"]), 2)
        self.assertNotIn(b"RAW SECRET LOG", raw)

    def test_receipts_show_uuid_and_separate_acceptance_delivery_explicit_ack(self):
        receipt = self.store.enqueue_receipt("one", "Message says acknowledged but is not evidence")
        identifier = receipt["id"]
        view = [t for t in gui.fleet_payload()["tasks"] if t["name"] == "one"][0]["receipts"]
        self.assertEqual(view["status"], "ok")
        self.assertEqual(view["items"][0]["id"], identifier)
        self.assertEqual(view["counts"], dict(accepted=1, delivered=0, acknowledged=0))
        paths = self.store.inbox("one")
        self.store.begin_delivery("one", paths, generation="turn-1", turn=1)
        self.store.finish_delivery("one", paths, generation="turn-1", delivered=True)
        view = [t for t in gui.fleet_payload()["tasks"] if t["name"] == "one"][0]["receipts"]
        self.assertEqual(view["counts"], dict(accepted=1, delivered=1, acknowledged=0))
        self.store.acknowledge_message("one", identifier, source="assistant", text="Explicit acknowledgment")
        self.assertEqual([t for t in gui.fleet_payload()["tasks"] if t["name"] == "one"][0]["receipts"]["counts"], dict(accepted=1, delivered=1, acknowledged=1))

    def test_corrupt_torn_or_unknown_receipts_have_unknown_counts_not_zero(self):
        self.store.enqueue_receipt("one", "private-message")
        path = self.store.path("one", ".receipts.jsonl")
        original = path.read_bytes()
        for tail in (b"BROKEN\n", b'{"torn"'):
            path.write_bytes(original + tail)
            view = [t for t in gui.fleet_payload()["tasks"] if t["name"] == "one"][0]["receipts"]
            self.assertEqual(view["status"], "unavailable")
            self.assertIsNone(view["counts"])
            self.assertNotIn("private-message", json.dumps(view))
        path.write_bytes(original)
        path.write_bytes(original + b'{"schema": 2, "state": "new-schema"}\n')
        self.assertIsNone([t for t in gui.fleet_payload()["tasks"] if t["name"] == "one"][0]["receipts"]["counts"])

    def test_send_is_launcher_pending_with_exact_uuid_file_transport_and_known_restart(self):
        with patch.object(gui, "spawn") as spawn:
            code, result, _, _ = self.request("POST", "/api/task/send", {"task": "one", "message": "--help"})
            self.assertEqual(code, 200)
            self.assertTrue(result["launcher_started"])
            self.assertEqual(result["status"], "pending")
            self.assertFalse(result["accepted"])
            self.assertRegex(result["message_id"], r"^[0-9a-f]{32}$")
            args = spawn.call_args.args[0]
            # now absent -> neither --now nor --queue (core C3 default decides)
            self.assertEqual(args[:4], ["send", "one", "--message-id", result["message_id"]])
            self.assertNotIn("--now", args)
            self.assertNotIn("--queue", args)
            self.assertEqual(args[-1], "--")
            self.assertIn("--prompt-file", args)
            self.assertNotIn("--help", args)
            self.assertEqual(self.request("POST", "/api/task/resume", {"task": "one"})[0], 200)
            spawn.assert_called_with(["restart", "one"], terminal=False)
            self.assertEqual(self.request("POST", "/api/task/resume", {"task": "one", "terminal": "yes"})[0], 400)

    def test_absent_now_defers_to_core_and_explicit_now_keeps_blocker(self):
        self.store.update("one", state="running", core_version=2, engine="gemini", session="saved")
        with patch("neoxider_agents.lifecycle.owner_alive", return_value=True), patch.object(gui, "spawn") as spawn:
            body = {"task": "one", "message": "Follow-up"}
            # absent now: no blocker pre-check, neither flag (core queues on no-interrupt engines)
            status, result, _, _ = self.request("POST", "/api/task/send", body)
            self.assertEqual(status, 200)
            args = spawn.call_args.args[0]
            self.assertEqual(args[:3], ["send", "one", "--message-id"])
            self.assertNotIn("--now", args)
            self.assertNotIn("--queue", args)
            spawn.reset_mock()
            # explicit now=true: immediate blocker still reports 409 before launch
            status, result, _, _ = self.request("POST", "/api/task/send", dict(body, now=True))
            self.assertEqual(status, 409)
            self.assertIn("cannot interrupt", result["error"])
            spawn.assert_not_called()
            self.assertEqual(self.request("POST", "/api/task/send", dict(body, now=False))[0], 200)
            self.assertEqual(spawn.call_args.args[0][:3], ["send", "one", "--queue"])

    def test_chat_send_carries_client_uuid_now_and_next_turn_model_effort(self):
        uuid_hex = "0123456789abcdef0123456789abcdef"
        with patch.object(gui, "spawn") as spawn:
            code, result, _, _ = self.request("POST", "/api/task/send", {
                "task": "one", "message": "follow-up", "message_id": uuid_hex, "now": True,
                "model": "opencode/big-pickle", "effort": "high"})
            self.assertEqual((code, result["message_id"], result["accepted"]), (200, uuid_hex, False))
            args = spawn.call_args.args[0]
            self.assertEqual(args[:5], ["send", "one", "--now", "--message-id", uuid_hex])
            self.assertEqual(args[5:9], ["-m", "opencode/big-pickle", "-f", "high"])
            self.assertNotIn("follow-up", args)  # text travels in the private prompt file
            self.assertEqual(self.request("POST", "/api/task/resume",
                                          {"task": "one", "model": "sonnet", "effort": "low"})[0], 200)
            spawn.assert_called_with(["restart", "one", "-m", "sonnet", "-f", "low"], terminal=False)
            spawn.reset_mock()
            for bad in ({"model": "--dangerous"}, {"effort": "a b"}, {"message_id": "not-a-uuid"}):
                body = dict({"task": "one", "message": "x"}, **bad)
                self.assertEqual(self.request("POST", "/api/task/send", body)[0], 400)
            spawn.assert_not_called()

    def test_dialog_limit_query_is_validated(self):
        self.assertEqual(self.request("GET", "/api/dialog?task=one&limit=-1")[0], 400)
        code, payload, _, _ = self.request("GET", "/api/dialog?task=one&limit=60")
        self.assertEqual(code, 200)
        self.assertIn("pending", payload)

    def test_queue_flush_passes_only_the_original_inbox_sequence(self):
        with patch.object(gui, "spawn") as spawn:
            response = self.request("POST", "/api/task/flush", {"task": "one", "sequence": 3})
            self.assertEqual(response[0], 200)
            self.assertEqual(response[1].get("mode"), "settled")
            spawn.assert_called_once_with(["send", "one", "--flush", "--pending-only", "--sequence", "3"])
            self.assertEqual(self.request("POST", "/api/task/flush", {"task": "one", "sequence": True})[0], 400)
        with patch.object(gui, "task_state", return_value=("running", {})), \
                patch.object(gui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            response = self.request("POST", "/api/task/flush", {"task": "one"})
            self.assertEqual(response[:2], (200, {"ok": True, "status": "resuming", "mode": "interrupt"}))
            self.assertEqual(run.call_args.args[0][-6:],
                             ["send", "one", "--flush", "--pending-only", "--interrupt", "--if-running"])
        with patch.object(gui, "task_state", return_value=("running", {"engine": "junie"})), \
                patch.object(gui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            response = self.request("POST", "/api/task/flush", {"task": "one"})
            self.assertEqual(response[:2], (200, {"ok": True, "status": "resuming", "mode": "queue"}))
            self.assertEqual(run.call_args.args[0][-5:], ["send", "one", "--flush", "--pending-only", "--if-running"])
            self.assertNotIn("--interrupt", run.call_args.args[0])

    def test_summary_and_event_json_are_byte_bounded_without_skipping_events(self):
        for index in range(6):
            self.events.emit("one", kind="large", data={"text": "x" * 120000, "index": index})
        code, page, _, raw = self.get_events(limit=32)
        self.assertEqual(code, 200)
        self.assertLessEqual(len(raw), gui.FLEET_JSON_CAP)
        self.assertTrue(page["more"])
        follow = self.get_events(after=page["cursor"])[1]
        self.assertEqual([event["seq"] for event in page["events"] + follow["events"]], list(range(1, 9)))
        code, data, _, raw = self.request("GET", "/api/fleet?limit=1")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["tasks"]), 1)
        self.assertTrue(data["incomplete"])
        self.assertEqual(sum(data["summary"].values()), 1)
        self.assertLessEqual(len(raw), gui.FLEET_JSON_CAP)

    def test_request_uuid_poll_never_guesses_latest_receipt_or_task_exit_success(self):
        old = self.store.enqueue_receipt("one", "old unrelated message")
        identifier = "b" * 32
        with patch.object(gui, "spawn"):
            result = self.request("POST", "/api/task/send", {"task": "one", "message": "new", "message_id": identifier})[1]
        self.assertFalse(result["accepted"])
        self.assertEqual(result["message_id"], identifier)
        url = "/api/task/receipt?" + urlencode(dict(task="one", message_id=identifier))
        self.assertIsNone(self.request("GET", url)[1]["receipt"])
        self.store.enqueue_receipt("one", "new", message_id=identifier)
        polled = self.request("GET", url)[1]["receipt"]
        self.assertEqual(polled["id"], identifier)
        self.assertNotEqual(polled["id"], old["id"])
        self.assertTrue(polled["accepted"])
        self.assertFalse(polled["delivered"] or polled["acknowledged"])
        self.assertIsNone(self.request("GET", url.replace("task=one", "task=two"))[1]["receipt"])
        self.assertEqual(self.request("GET", url.replace(identifier, "../outside"))[0], 400)
        gui.GUI_TOKEN = "fixture-secret"
        self.assertEqual(self.request("GET", url)[0], 401)

    def test_run_reply_send_private_file_transport_preserves_utf8_option_text_and_large_bodies(self):
        from neoxider_agents.cli import parse, text_prompt
        text = " \t--help\nПривет😀\n " + "x" * 30001
        captured = []
        def capture(args, terminal=False):
            path = Path(args[args.index("--prompt-file") + 1])
            captured.append((args, path, path.read_bytes()))
            opts, operands = parse(args[0], args[1:])
            self.assertEqual(text_prompt(opts, operands, 0 if args[0] == "run" else 1), text)
        with patch.object(gui, "spawn", side_effect=capture):
            for route, body in (("/api/run", dict(prompt=text)), ("/api/reply", dict(task="one", answer=text)),
                                ("/api/task/send", dict(task="one", message=text))):
                self.assertEqual(self.request("POST", route, body)[0], 200)
                args, path, payload = captured[-1]
                self.assertEqual(payload, text.encode("utf-8"))
                self.assertFalse(any(text in argument or "Привет" in argument for argument in args))
                self.assertFalse(path.exists())
                self.assertEqual(args[-1], "--")
        self.assertEqual(gui._PROMPT_FILES, {})

    def test_transport_failure_and_invalid_uuid_text_or_options_never_launch_or_leak(self):
        captured = []
        def fail(args, terminal=False):
            captured.append(Path(args[args.index("--prompt-file") + 1]))
            raise OSError("secret body must not leak")
        with patch.object(gui, "spawn", side_effect=fail):
            for route, body in (("/api/run", dict(prompt="private")), ("/api/reply", dict(task="one", answer="private")),
                                ("/api/task/send", dict(task="one", message="private"))):
                code, data, _, _ = self.request("POST", route, body)
                self.assertEqual(code, 500)
                self.assertNotIn("secret", json.dumps(data))
                self.assertFalse(captured[-1].parent.exists())
        with patch.object(gui, "spawn") as spawn:
            for identifier in ("--help", True, [], "x" * 32):
                self.assertEqual(self.request("POST", "/api/task/send", dict(task="one", message="go", message_id=identifier))[0], 400)
            for value in ([], True, "\0bad", "x" * (gui.PROMPT_BODY_CAP + 1)):
                self.assertEqual(self.request("POST", "/api/run", dict(prompt=value))[0], 400)
            for field in ("dir", "model", "effort"):
                self.assertEqual(self.request("POST", "/api/run", dict(prompt="valid", **{field: []}))[0], 400)
            spawn.assert_not_called()

    def test_declared_overlap_and_shared_delta_are_honest_cached_evidence(self):
        for task in ("one", "two"):
            self.store.update(task, state="running", pid=os.getpid(), winpid=os.getpid(), owns="src/**",
                              changed_names="src/a.py", delta_known=1, files=1)
        tasks = {row["name"]: row for row in gui.fleet_payload()["tasks"]}
        self.assertEqual(tasks["one"]["declared_overlap"], ["two"])
        self.assertIn("unverified", tasks["one"]["conflicts"][0]["note"])
        self.assertIn("do not prove", gui.fleet_payload()["attribution"])


    def _cli(self, payload=None, code=0, stderr="", stdout=None):
        return subprocess.CompletedProcess(
            [], code, stdout=stdout if stdout is not None else json.dumps(payload or {}), stderr=stderr)

    def test_handoff_success_argv_and_body(self):
        payload = {"source": "one", "task": "one-h2", "handoff": "C:/x/one--one-h2.md",
                   "chars": 123, "messages": 5, "launched": True}
        with patch.object(gui.subprocess, "run", return_value=self._cli(payload)) as run:
            code, result, _, _ = self.request("POST", "/api/task/handoff", {
                "task": "one", "engine": "claude", "model": "sonnet", "effort": "high",
                "name": "one-h2", "messages": 5, "message": "focus", "stop_source": True})
        self.assertEqual(code, 200)
        self.assertEqual(result, dict(payload, ok=True))
        argv = run.call_args.args[0]
        self.assertEqual(argv[2:], ["handoff", "one", "--to", "claude/sonnet/high", "-t", "one-h2",
                                    "-n", "5", "--message", "focus", "--stop-source", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], gui.STOP_TIMEOUT_SEC)

    def test_handoff_exit2_refused_and_validation(self):
        with patch.object(gui.subprocess, "run",
                          return_value=self._cli(code=2, stdout="", stderr="refused: live source")) as run:
            code, result, _, _ = self.request("POST", "/api/task/handoff",
                                              {"task": "one", "engine": "codex"})
            self.assertEqual(code, 409)
            self.assertTrue(result["refused"])
            self.assertIn("live", result["error"])
            run.reset_mock()
            for body, expected in (
                    ({"task": "one", "engine": "no-such"}, 400),
                    ({"task": "one", "engine": "codex", "model": "--dangerous"}, 400),
                    ({"task": "one", "engine": "codex", "name": "../x"}, 400),
                    ({"task": "../x", "engine": "codex"}, 400),
                    ({"task": "missing", "engine": "codex"}, 404),
                    ({"task": "one", "engine": "codex", "messages": 0}, 400),
                    ({"task": "one", "engine": "codex", "messages": True}, 400),
                    ({"task": "one", "engine": "codex", "effort": "high"}, 400),
                    ({"task": "one", "engine": "codex", "stop_source": "yes"}, 400)):
                with self.subTest(body=body):
                    self.assertEqual(self.request("POST", "/api/task/handoff", body)[0], expected)
            code, result, _, _ = self.request("POST", "/api/task/handoff",
                                              {"task": "one", "engine": "codex", "effort": "high"})
            self.assertEqual((code, result["error"]), (400, "effort requires a model"))
            run.assert_not_called()

    def test_storage_get_proxies_clean_space(self):
        payload = {"kinds": {"baselines": {"files": 1, "bytes": 2}}, "tasks": [],
                   "total_bytes": 2, "older_than_days": 30, "dry_run": False, "freed": {}}
        with patch.object(gui.subprocess, "run", return_value=self._cli(payload)) as run, \
                patch.object(gui, "chat_retention_days", return_value=30):
            expected = dict(payload, chat_retention_days=30)
            code, result, _, _ = self.request("GET", "/api/storage?older_than=30d")
            self.assertEqual((code, result), (200, expected))
            self.assertEqual(run.call_args.args[0][2:], ["clean", "--space", "--json", "--dry-run", "--older-than", "30d"])
            self.assertEqual(run.call_args.kwargs["timeout"], gui.STORAGE_REPORT_TIMEOUT_SEC)
            run.reset_mock()
            code, _, _, _ = self.request("GET", "/api/storage?older_than=abc")
            self.assertEqual(code, 400)
            run.assert_not_called()
            run.reset_mock()
            code, result, _, _ = self.request("GET", "/api/storage")
            self.assertEqual((code, result), (200, expected))
            self.assertEqual(run.call_args.args[0][2:], ["clean", "--space", "--json", "--dry-run", "--older-than", "0d"])
            with patch.object(gui.subprocess, "run", return_value=self._cli(code=1, stdout="", stderr="boom")):
                code, result, _, _ = self.request("GET", "/api/storage")
                self.assertEqual(code, 502)
                self.assertIn("boom", result["error"])

    def test_storage_free_and_autoclean(self):
        payload = {"kinds": {}, "tasks": [], "total_bytes": 0, "dry_run": True, "freed": {"files": 1}}
        with patch.object(gui.subprocess, "run", return_value=self._cli(payload)) as run:
            code, result, _, _ = self.request("POST", "/api/storage/free", {
                "kinds": ["baselines", "journals"], "dry_run": True, "older_than": 7})
            self.assertEqual((code, result), (200, payload))
            self.assertEqual(run.call_args.args[0][2:],
                             ["clean", "--space", "--json", "--dry-run", "--kinds",
                              "baselines,journals", "--older-than", "7d"])
            self.assertEqual(run.call_args.kwargs["timeout"], gui.STOP_TIMEOUT_SEC)
            run.reset_mock()
            code, _, _, _ = self.request("POST", "/api/storage/free", {})
            self.assertEqual(code, 200)
            self.assertEqual(run.call_args.args[0][2:], ["clean", "--space", "--json", "--free", "--older-than", "0d"])
            run.reset_mock()
            for body in ({"kinds": ["bogus"]}, {"kinds": "baselines"}, {"dry_run": "yes"},
                         {"older_than": "soon"}):
                with self.subTest(body=body):
                    self.assertEqual(self.request("POST", "/api/storage/free", body)[0], 400)
            run.assert_not_called()
        with patch.object(gui.subprocess, "run",
                          return_value=self._cli(code=0, stdout="auto_clean_days=30")) as run:
            code, result, _, _ = self.request("POST", "/api/storage/autoclean", {"days": 30})
            self.assertEqual((code, result), (200, {"ok": True, "days": 30}))
            self.assertEqual(run.call_args.args[0][2:], ["config", "set", "auto_clean_days", "30"])
            run.reset_mock()
            for days in (-1, 3651, "30", True, None):
                with self.subTest(days=days):
                    self.assertEqual(self.request("POST", "/api/storage/autoclean", {"days": days})[0], 400)
            run.assert_not_called()

    def test_chat_retention_can_be_disabled_in_storage(self):
        with patch.object(gui.subprocess, "run", return_value=self._cli(code=0)) as run:
            code, result, _, _ = self.request("POST", "/api/storage/chat-retention", {"days": 0})
            self.assertEqual((code, result), (200, {"ok": True, "days": 0}))
            self.assertEqual(run.call_args.args[0][2:], ["config", "set", "chat_retention_days", "0"])

    def test_project_free_deletes_folder_sessions(self):
        payload = {"dir": "D:/Git/X", "dry_run": False, "files": 3,
                   "deleted": ["a"], "blocked": ["b"], "failures": []}
        with patch.object(gui.subprocess, "run", return_value=self._cli(payload)) as run:
            code, result, _, _ = self.request("POST", "/api/project/free",
                                              {"dir": "D:/Git/X", "confirm": True})
            self.assertEqual((code, result), (200, payload))
            self.assertEqual(run.call_args.args[0][2:],
                             ["clean", "--dir", "D:/Git/X", "--purge", "--all", "--json"])
            self.assertEqual(run.call_args.kwargs["timeout"], gui.STORAGE_REPORT_TIMEOUT_SEC)
            run.reset_mock()
            for body in ({}, {"dir": ""}, {"dir": "D:/Git/X"},
                         {"dir": "D:/Git/X", "confirm": False},
                         {"dir": 7, "confirm": True}):
                with self.subTest(body=body):
                    self.assertEqual(self.request("POST", "/api/project/free", body)[0], 400)
            run.assert_not_called()
        with patch.object(gui.subprocess, "run",
                          return_value=self._cli(code=1, stdout="", stderr="boom")):
            code, result, _, _ = self.request("POST", "/api/project/free",
                                              {"dir": "D:/Git/X", "confirm": True})
            self.assertEqual(code, 502)
            self.assertIn("boom", result["error"])

    def test_handoff_tolerates_preamble_before_json(self):
        payload = {"source": "one", "task": "one-h2", "handoff": "C:/x/h.md",
                   "chars": 1, "messages": 1, "launched": True}
        preamble = "========== [stopped] x ==========\nSTOPPED block\n"
        with patch.object(gui.subprocess, "run",
                          return_value=self._cli(code=0, stdout=preamble + json.dumps(payload) + "\n")):
            code, result, _, _ = self.request("POST", "/api/task/handoff",
                                              {"task": "one", "engine": "codex", "stop_source": True})
        self.assertEqual(code, 200)
        self.assertEqual(result["task"], "one-h2")

    def test_fleet_conflict_paths_from_changes_json(self):
        root = Path(self.scratch.name)
        (root / "one.changes.json").write_text(json.dumps({"names": ["src/b.py", "src/c.py"]}),
                                               encoding="utf-8")
        rows = {row["name"]: row for row in gui.fleet_payload()["tasks"]}
        self.assertEqual(rows["one"]["delta"]["paths"], ["src/b.py", "src/c.py"])
        self.assertEqual(rows["two"]["delta"]["paths"], [])  # two has no meta changed_names in fixture? meta fallback
        (root / "one.changes.json").write_text("{corrupt", encoding="utf-8")
        rows = {row["name"]: row for row in gui.fleet_payload()["tasks"]}
        self.assertEqual(rows["one"]["delta"]["paths"], ["src/a.py"])  # corrupt -> meta fallback

    def test_get_host_allowlist_in_tokenless_mode(self):
        port = self.server.server_port
        self.assertEqual(self.request("GET", "/api/fleet", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.request("GET", "/api/fleet",
                                      headers={"Host": "127.0.0.1:%d" % port})[0], 200)
        self.assertEqual(self.request("GET", "/api/fleet", headers={"Host": "localhost"})[0], 200)
        self.assertEqual(self.request("GET", "/api/fleet",
                                      headers={"Host": "localhost:%d" % port})[0], 200)
        self.assertEqual(self.request("GET", "/api/fleet",
                                      headers={"Host": "[::1]:%d" % port})[0], 200)

    def test_dns_rebinding_host_shapes_rejected_get_and_post(self):
        port = self.server.server_port
        for host in ("127.evil.com:%d" % port, "127.0.0.1.evil.com:%d" % port):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/api/fleet", headers={"Host": host})[0], 403)
                self.assertEqual(self.request("POST", "/api/task/events/ack",
                                              {"task": "one", "consumer": "gui-test",
                                               "cursor": {"task": "one", "seq": 1}},
                                              headers={"Host": host})[0], 403)

    def test_early_rejected_post_with_body_gets_clean_response(self):
        code, data, _, _ = self.request("POST", "/api/task/events/ack", raw=b"x" * 8192,
                                        headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        self.assertIn("error", data)
        # server still healthy on a fresh connection afterwards
        self.assertEqual(self.request("GET", "/api/fleet")[0], 200)

    def test_tasks_pagination_and_etag(self):
        code, page1, _, _ = self.request("GET", "/api/tasks?limit=1&offset=0")
        self.assertEqual(code, 200)
        self.assertEqual(len(page1["tasks"]), 1)
        self.assertTrue(page1["has_more_older"])
        self.assertEqual(page1["next_offset"], 1)
        self.assertGreaterEqual(page1["total_tasks"], 2)
        code, page2, _, _ = self.request("GET", "/api/tasks?limit=1&offset=1")
        self.assertEqual(code, 200)
        self.assertFalse(page2["has_more_older"])
        self.assertIsNone(page2["next_offset"])
        self.assertEqual({page1["tasks"][0]["name"], page2["tasks"][0]["name"]}, {"one", "two"})
        self.assertIsNotNone(page1["older_than"])
        self.assertTrue(page1["has_older"])
        via_cursor = self.request("GET", "/api/tasks?limit=1&older_than=%s" % page1["older_than"])[1]
        self.assertEqual(via_cursor["tasks"][0]["name"], page2["tasks"][0]["name"])
        self.assertEqual(self.request("GET", "/api/tasks?limit=-1")[0], 400)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("GET", "/api/tasks")
            response = connection.getresponse()
            etag = response.getheader("ETag")
            response.read()
            self.assertTrue(etag)
            connection.request("GET", "/api/tasks", headers={"If-None-Match": etag})
            second = connection.getresponse()
            self.assertEqual(second.status, 304)
            self.assertEqual(second.read(), b"")
        finally:
            connection.close()

    def test_fleet_scan_uncapped_live_first_and_big_meta(self):
        root = Path(self.scratch.name)
        for index in range(2005):
            (root / ("filler-%04d.txt" % index)).write_text("x", encoding="utf-8")
        (root / "aaa-big.meta").write_text(
            "engine=codex\nstate=done\npad=%s\n" % ("x" * 100000), encoding="utf-8")
        (root / "zzz-live.meta").write_text(
            "engine=codex\nstate=running\npid=%s\n" % os.getpid(), encoding="utf-8")
        with patch("neoxider_agents.lifecycle.owner_alive",
                   side_effect=lambda meta: meta.get("pid") == str(os.getpid())):
            payload = gui.fleet_payload(limit=200)
        names = [row["name"] for row in payload["tasks"]]
        self.assertEqual(names[0], "zzz-live")  # live-first, not alphabetical/mtime slice
        self.assertIn("aaa-big", names)  # >64 KiB meta not dropped

    def test_receipt_view_cached_by_journal_stamp(self):
        self.store.enqueue_receipt("one", "cached receipt")
        with patch.object(gui._message_receipts, "rows", wraps=gui._message_receipts.rows) as rows_mock:
            gui.fleet_payload()
            calls = rows_mock.call_count
            self.assertGreater(calls, 0)
            gui.fleet_payload()
            self.assertEqual(rows_mock.call_count, calls)  # unchanged stamp: no re-read
            self.store.enqueue_receipt("one", "second receipt")
            gui.fleet_payload()
            self.assertGreater(rows_mock.call_count, calls)


class SpawnResourceTests(unittest.TestCase):
    def test_private_prompt_survives_delayed_wrapper_read_and_active_process_then_is_released(self):
        with tempfile.TemporaryDirectory(prefix="gui-wrapper-fixture-") as directory:
            root = Path(directory)
            output, gate = root / "read.bin", root / "exit.gate"
            script = root / "wrapper.py"
            script.write_text("import sys,time\nfrom pathlib import Path\ntime.sleep(.1)\np=Path(sys.argv[sys.argv.index('--prompt-file')+1])\nPath(sys.argv[sys.argv.index('--output')+1]).write_bytes(p.read_bytes())\nwhile not Path(sys.argv[sys.argv.index('--gate')+1]).exists(): time.sleep(.01)\n", encoding="utf-8")
            with patch.object(gui, "SK", str(script)):
                child = gui.spawn_prompt(["fixture", "--output", str(output), "--gate", str(gate)], " --help\n秘密😀 ")
            prompt = Path(child.args[child.args.index("--prompt-file") + 1])
            try:
                deadline = time.monotonic() + 3
                while not output.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(output.read_bytes(), " --help\n秘密😀 ".encode("utf-8"))
                self.assertTrue(prompt.exists())
                self.assertIsNone(child.poll())
            finally:
                gate.touch()
                child.wait(timeout=3)
            deadline = time.monotonic() + 3
            while prompt.parent.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertFalse(prompt.parent.exists())
            self.assertNotIn(id(child), gui._SPAWNED)

    def test_owned_process_is_reaped_and_pipes_closed_immediately_after_exit(self):
        child = subprocess.Popen([sys.executable, "-c", "print('fixture')"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, **gui._hidden_windows_kwargs())
        gui._track_spawn(child)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with gui._SPAWN_LOCK:
                retained = id(child) in gui._SPAWNED
            if not retained:
                break
            time.sleep(.02)
        self.assertFalse(retained)
        self.assertEqual(child.returncode, 0)
        self.assertTrue(child.stdin.closed and child.stdout.closed and child.stderr.closed)
        self.assertNotIn("NoExit", gui.spawn.__doc__ or "")


if __name__ == "__main__":
    unittest.main()
