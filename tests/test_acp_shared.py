"""Kimi/Devin in-process and shared-host ACP transports (AGENT_<ENGINE>_TRANSPORT) against a fake ACP server.

The fake answers several sessions on one stdio connection, concurrently: plain prompts stream a tool
call and an answer, "PERM" asks the client for permission, "SLOW" runs until `session/cancel`, "FAIL"
returns a JSON-RPC error. It logs its starts, environment, cancels and permission outcomes so the
tests can prove multiplexing, routing, reuse, cancellation and idle exit. No network, no real CLIs.
"""
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import acp_shared
from neoxider_agents.dialog import DialogJournal
from neoxider_agents.output import OutputFilter
from neoxider_agents.process import pid_alive
from neoxider_agents.providers import get_provider
from neoxider_agents.runtime import Turn
from neoxider_agents.state import Store
from activity import close_activity_writers

FAKE_ACP = r'''
import json, os, sys, threading, time
from pathlib import Path
log = Path(__file__).with_suffix(".log")
lock = threading.Lock()
write_lock = threading.Lock()
def record(kind, **data):
    with lock:
        with log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(dict(data, kind=kind, pid=os.getpid())) + "\n")
def send(message):
    with write_lock:
        sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        sys.stdout.flush()
record("start", argv=sys.argv[1:], task=os.environ.get("AGENT_TASK", ""))
sessions, cancels, waiting = {}, {}, {}
active = [0]
counter = [0]
def prompt(identity, params):
    session = params["sessionId"]
    text = params["prompt"][0]["text"]
    with lock:
        active[0] += 1
        current = active[0]
    record("prompt", session=session, text=text, concurrent=current, cwd=sessions.get(session))
    try:
        if text.startswith("FAIL"):
            send({"jsonrpc": "2.0", "id": identity, "error": {"code": -32000, "message": "model overloaded"}})
            return
        if text.startswith("PERM"):
            event = threading.Event()
            request = "srv-%s" % session
            waiting[request] = [event, None]
            send({"jsonrpc": "2.0", "id": request, "method": "session/request_permission",
                  "params": {"sessionId": session, "options": [{"optionId": "deny", "kind": "reject_once"},
                                                              {"optionId": "yes", "kind": "allow_once"}]}})
            event.wait(10)
            record("permission", session=session, outcome=waiting[request][1])
        if text.startswith("SLOW"):
            cancels[session] = threading.Event()
            cancels[session].wait(20)
            send({"jsonrpc": "2.0", "id": identity, "result": {"stopReason": "cancelled"}})
            return
        time.sleep(0.6)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": {
            "sessionUpdate": "tool_call", "toolCallId": "tc-" + session, "title": "read file", "status": "completed"}}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": {
            "sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {"type": "text", "text": "answer:" + text}}}})
        send({"jsonrpc": "2.0", "id": identity, "result": {"stopReason": "end_turn"}})
    finally:
        with lock:
            active[0] -= 1
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    params = message.get("params") or {}
    if method is None:
        entry = waiting.get(message.get("id"))
        if entry:
            entry[1] = message.get("result")
            entry[0].set()
        continue
    if method == "session/cancel":
        record("cancel", session=params.get("sessionId"))
        if params.get("sessionId") in cancels:
            cancels[params["sessionId"]].set()
        continue
    identity = message["id"]
    if method == "initialize":
        record("initialize")
        send({"jsonrpc": "2.0", "id": identity, "result": {"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "sessionCapabilities": {"close": {}}}}})
    elif method == "session/new":
        counter[0] += 1
        session = "ses_%d" % counter[0]
        sessions[session] = params.get("cwd")
        send({"jsonrpc": "2.0", "id": identity, "result": {"sessionId": session}})
    elif method == "session/load":
        sessions[params["sessionId"]] = params.get("cwd")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": params["sessionId"], "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "old history"}}}})
        send({"jsonrpc": "2.0", "id": identity, "result": {}})
    elif method == "session/prompt":
        threading.Thread(target=prompt, args=(identity, params), daemon=True).start()
    elif method == "session/close":
        record("close", session=params.get("sessionId"))
        sessions.pop(params.get("sessionId"), None)
        send({"jsonrpc": "2.0", "id": identity, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": identity, "error": {"code": -32601, "message": "unknown"}})
'''


class AcpCase(unittest.TestCase):
    engine = "devin"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="acpshared-", ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.fake = self.folder / "fake_acp.py"
        self.fake.write_text(FAKE_ACP, encoding="utf-8")
        self.hosts = self.folder / "hosts"
        self.env = {"AGENT_%s_BIN" % self.engine.upper(): str(self.fake), "AGENT_ACP_HOST_DIR": str(self.hosts),
                    "AGENT_ACP_HOST_IDLE_SEC": "30"}
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.kill_hosts)
        self.provider = get_provider(self.engine)

    def kill_hosts(self):
        for path in self.hosts.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for pid in (data.get("pid"), data.get("server_pid")):
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except (OSError, TypeError, ValueError):
                    continue
                deadline = time.monotonic() + 5
                while pid_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)

    def records(self, kind=None):
        try:
            lines = self.fake.with_suffix(".log").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        items = [json.loads(line) for line in lines if line.strip()]
        return [item for item in items if kind is None or item["kind"] == kind]

    def workdir(self, name):
        path = self.folder / name
        path.mkdir(exist_ok=True)
        return path

    def run_launch(self, launch, prompt, env=None, timeout=20):
        tree = launch.start(prompt, env or dict(os.environ))
        code = tree.process.wait(timeout)
        data = b""
        while True:
            chunk = tree.process.stdout.read1()
            if not chunk:
                break
            data += chunk
        tree.close()
        lines = data.decode("utf-8").splitlines()
        return code, [json.loads(line) for line in lines if line.startswith("{")], lines

    def launch(self, transport, cwd=None, session=""):
        with mock.patch.dict(os.environ, {"AGENT_%s_TRANSPORT" % self.engine.upper(): transport}):
            return self.provider.server_launch("fixture-model", "", str(cwd or self.workdir("w")), session=session)

    def host_data(self):
        found = list(self.hosts.glob("*.json"))
        return json.loads(found[0].read_text(encoding="utf-8")) if found else None


class InProcessTests(AcpCase):
    def test_inprocess_turn_drives_the_engine_server_directly(self):
        launch = self.launch("inprocess")
        code, events, lines = self.run_launch(launch, "Длинная задача")
        self.assertEqual(code, 0, lines)
        self.assertEqual([item["type"] for item in events], ["session.resume_hint", "tool_use", "acp.delta", "acp.final"])
        self.assertEqual(events[-1]["content"], "answer:Длинная задача")
        starts = self.records("start")
        self.assertEqual(starts[0]["argv"], ["acp", "--model", "fixture-model"])
        parser = OutputFilter(self.engine)
        for line in lines:
            parser.feed(line + "\n")
        self.assertEqual((parser.session, parser.last_assistant), ("ses_1", "answer:Длинная задача"))

    def test_inprocess_failure_and_permission(self):
        code, events, _ = self.run_launch(self.launch("inprocess"), "FAIL now")
        self.assertEqual(code, 1)
        self.assertEqual(events[-1], {"type": "error", "message": "model overloaded"})
        code, events, _ = self.run_launch(self.launch("inprocess"), "PERM please")
        self.assertEqual(code, 0)
        self.assertEqual(self.records("permission")[0]["outcome"], {"outcome": {"outcome": "selected", "optionId": "yes"}})

    def test_inprocess_abort_cancels_then_ends(self):
        launch = self.launch("inprocess")
        tree = launch.start("SLOW job", dict(os.environ))
        deadline = time.monotonic() + 10
        while not self.records("prompt") and time.monotonic() < deadline:
            time.sleep(0.05)
        tree.kill()
        self.assertEqual(tree.process.wait(10), acp_shared.ABORTED)
        tree.close()
        self.assertEqual([item["session"] for item in self.records("cancel")], ["ses_1"])


class HostTests(AcpCase):
    def test_one_server_carries_concurrent_sessions_with_their_own_cwd(self):
        results = {}

        def worker(index):
            cwd = self.workdir("task%d" % index)
            launch = self.launch("server", cwd=cwd)
            results[index] = self.run_launch(launch, "job-%d" % index)

        warm = self.launch("server")  # the first owner starts the host; the others join it
        warm.pipe.close()
        threads = [threading.Thread(target=worker, args=(index,)) for index in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        for index in range(3):
            code, events, lines = results[index]
            self.assertEqual(code, 0, lines)
            self.assertEqual(events[-1]["content"], "answer:job-%d" % index)
        self.assertEqual(len(self.records("start")), 1, "one engine server for every task")
        self.assertEqual(len(self.records("initialize")), 1)
        prompts = self.records("prompt")
        self.assertEqual(sorted(Path(item["cwd"]).name for item in prompts), ["task0", "task1", "task2"])
        self.assertGreaterEqual(max(item["concurrent"] for item in prompts), 2)

    def test_permission_reaches_the_owner_of_the_session(self):
        results = {}
        quiet = threading.Thread(target=lambda: results.setdefault("quiet", self.run_launch(self.launch("server"), "plain")))
        quiet.start()
        code, events, _ = self.run_launch(self.launch("server"), "PERM write")
        quiet.join(20)
        self.assertEqual(code, 0)
        self.assertEqual(results["quiet"][0], 0)
        permissions = self.records("permission")
        self.assertEqual(len(permissions), 1)
        self.assertEqual(permissions[0]["outcome"]["outcome"]["optionId"], "yes")

    def test_failure_abort_and_reuse(self):
        code, events, _ = self.run_launch(self.launch("server"), "FAIL")
        self.assertEqual((code, events[-1]["message"]), (1, "model overloaded"))
        first = self.host_data()
        tree = self.launch("server").start("SLOW", dict(os.environ))
        deadline = time.monotonic() + 10
        while len(self.records("prompt")) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        tree.kill()
        self.assertEqual(tree.process.wait(10), acp_shared.ABORTED)
        tree.close()
        self.assertEqual(len(self.records("cancel")), 1)
        code, events, _ = self.run_launch(self.launch("server"), "after")
        self.assertEqual(code, 0)
        self.assertEqual(self.host_data()["pid"], first["pid"], "the same host serves later tasks")
        self.assertEqual(len(self.records("start")), 1)

    def test_owner_disconnect_cancels_its_running_prompt(self):
        launch = self.launch("server")
        pipe = launch.pipe
        pipe.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/new",
                                     "params": {"cwd": str(self.folder), "mcpServers": []}}).encode() + b"\n")
        pipe.stdin.flush()
        session = json.loads(pipe.stdout.readline())["result"]["sessionId"]
        pipe.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/prompt",
                                     "params": {"sessionId": session, "prompt": [{"type": "text", "text": "SLOW"}]}}).encode() + b"\n")
        pipe.stdin.flush()
        deadline = time.monotonic() + 10
        while not self.records("prompt") and time.monotonic() < deadline:
            time.sleep(0.05)
        pipe.close()
        while not self.records("cancel") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([item["session"] for item in self.records("cancel")], [session])

    def test_resume_loads_the_session_and_ignores_replayed_history(self):
        code, events, _ = self.run_launch(self.launch("server"), "first")
        session = events[0]["session_id"]
        deadline = time.monotonic() + 10
        while not self.records("close") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([item["session"] for item in self.records("close")], [session],
                         "a finished task's session is closed on the shared server")
        code, events, _ = self.run_launch(self.launch("server", session=session), "second")
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["content"], "answer:second")
        self.assertNotIn("old history", json.dumps(events, ensure_ascii=False))

    def test_host_scrubs_task_environment_and_exits_when_idle(self):
        with mock.patch.dict(os.environ, {"AGENT_TASK": "first-task", "AGENT_ACP_HOST_IDLE_SEC": "1"}):
            code, _, _ = self.run_launch(self.launch("server"), "plain")
        self.assertEqual(code, 0)
        self.assertEqual(self.records("start")[0]["task"], "", "a shared server must not carry one task's lineage")
        data = self.host_data()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and (pid_alive(data["pid"]) or pid_alive(data["server_pid"])):
            time.sleep(0.2)
        self.assertFalse(pid_alive(data["pid"]))
        self.assertFalse(pid_alive(data["server_pid"]))
        self.assertIsNone(self.host_data())

    def test_a_host_that_cannot_start_raises(self):
        broken = self.folder / "broken.py"
        broken.write_text("import sys; sys.exit(3)\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_BIN": str(broken), "AGENT_DEVIN_TRANSPORT": "server"}):
            with self.assertRaises(acp_shared.HostUnavailable):
                self.provider.server_launch("fixture-model", "", str(self.folder))


class SwitchTests(AcpCase):
    def test_switch_off_and_chat_only_keep_the_per_task_chain(self):
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_TRANSPORT": ""}):
            self.assertIsNone(self.provider.server_launch("m", "", str(self.folder)))
            args, _ = self.provider.command("m", "", str(self.folder))
        self.assertEqual(args[:4], [sys.executable, "-u", "-m", "neoxider_agents.acp"])
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_TRANSPORT": "server"}):
            self.assertIsNone(self.provider.server_launch("m", "", str(self.folder), chat_only=True))
            self.assertTrue(self.provider.server_wanted())
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_TRANSPORT": "bogus"}):
            self.assertFalse(self.provider.server_wanted())

    def test_kimi_shares_the_same_hooks_and_server_argv(self):
        kimi = get_provider("kimi")
        with mock.patch.dict(os.environ, {"AGENT_KIMI_BIN": str(self.fake)}):
            argv, _ = kimi.acp_server("kimi-code/k3")
            self.assertEqual(argv[-4:], ["-m", "kimi-code/k3", "--auto", "acp"])
            chat, _ = kimi.acp_server("kimi-code/k3", chat_only=True)
            self.assertIn("--agent-file", chat)
            with mock.patch.dict(os.environ, {"AGENT_KIMI_TRANSPORT": "inprocess"}):
                launch = kimi.server_launch("kimi-code/k3", "", str(self.folder))
            code, events, lines = self.run_launch(launch, "hello")
        self.assertEqual(code, 0, lines)
        self.assertEqual(events[-1]["content"], "answer:hello")


class RuntimeTests(AcpCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(close_activity_writers)
        self.store = Store(self.folder / "logs")
        self.work = self.workdir("work")
        self.store.update("task", engine=self.engine, dir=str(self.work), state="running")

    def turn(self, prompt="do it"):
        return Turn(self.store, "task", self.provider, "fixture-model", "", str(self.work), "", prompt)

    def test_turn_runner_uses_the_shared_host(self):
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_TRANSPORT": "server"}):
            code, output, action, reason, by = self.turn().run()
        self.assertEqual((code, action), (0, None))
        self.assertEqual(output.last_assistant, "answer:do it")
        meta = self.store.read("task")
        self.assertEqual((meta.get("transport"), meta.get("provider_pid"), meta.get("session")),
                         ("server", str(os.getpid()), "ses_1"))
        kinds = [record["kind"] for record in DialogJournal(self.store, "task").records()]
        self.assertEqual((kinds[0], kinds[-1]), ("user", "turn_end"))
        self.assertIn("tool", kinds)

    def test_stop_cancels_the_session_on_the_shared_host(self):
        turn = self.turn("SLOW")

        def stopper():
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not self.records("prompt"):
                time.sleep(0.05)
            turn.action, turn.reason, turn.by = "stop", "stopped by test", "user"
            turn.wake.set()

        threading.Thread(target=stopper, daemon=True).start()
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_TRANSPORT": "server"}):
            code, output, action, reason, by = turn.run()
        self.assertEqual((action, code), ("stop", acp_shared.ABORTED))
        self.assertEqual(len(self.records("cancel")), 1)

    def test_unavailable_host_falls_back_to_the_per_task_chain(self):
        with mock.patch.dict(os.environ, {"AGENT_DEVIN_TRANSPORT": "server", "PYTHONPATH": str(ROOT)}):
            with mock.patch.object(acp_shared, "connect_host", side_effect=acp_shared.HostUnavailable("no host")):
                code, output, action, reason, by = self.turn("fallback").run()
        self.assertEqual(code, 0)
        self.assertEqual(output.last_assistant, "answer:fallback")
        self.assertEqual(self.store.read("task").get("transport"), "")
        self.assertIn("server transport unavailable", self.store.path("task", ".log").read_text(encoding="utf-8"))
        self.assertIsNone(self.host_data())


if __name__ == "__main__":
    unittest.main()
