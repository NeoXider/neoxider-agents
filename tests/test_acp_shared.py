"""Kimi/Devin in-process and shared-host ACP transports (AGENT_<ENGINE>_TRANSPORT) against a fake ACP server.

The fake answers several sessions on one stdio connection, concurrently: plain prompts stream a tool
call and an answer, "PERM" asks the client for permission, "SLOW" runs until `session/cancel`,
"IGNORE" ignores cancel, "FLOOD" streams megabytes of updates, "FAIL" returns a JSON-RPC error; a cwd
named "hang" never gets its session, "slownew" gets it after a second, and FAKE_HANG_INIT=1 never
answers initialize. It logs its starts, environment, cancels and permission outcomes so the tests can
prove multiplexing, routing, reuse, cancellation, slow-consumer isolation and idle exit. No network,
no real CLIs.
"""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import acp_shared, shared_servers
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
if os.environ.get("FAKE_HANG_INIT") == "1":
    for line in sys.stdin:
        pass
    sys.exit(0)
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
        if text.startswith("IGNORE"):
            time.sleep(20)
            send({"jsonrpc": "2.0", "id": identity, "result": {"stopReason": "end_turn"}})
            return
        if text.startswith("FLOOD"):
            cancels[session] = threading.Event()
            chunk = "x" * 2000
            count = int(text.split()[1]) if len(text.split()) > 1 else 3000
            for index in range(count):
                if cancels.get(session) and cancels[session].is_set():
                    record("flood-cancelled", session=session, sent=index)
                    send({"jsonrpc": "2.0", "id": identity, "result": {"stopReason": "cancelled"}})
                    return
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": {
                    "sessionUpdate": "agent_message_chunk", "messageId": "m1", "content": {"type": "text", "text": chunk}}}})
            record("flood-done", session=session)
            send({"jsonrpc": "2.0", "id": identity, "result": {"stopReason": "end_turn"}})
            return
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
        name = os.path.basename(params.get("cwd") or "")
        if name == "hang":
            record("new-hang", session=session)
            continue
        if name == "slownew":
            threading.Timer(1.0, send, args=({"jsonrpc": "2.0", "id": identity, "result": {"sessionId": session}},)).start()
            continue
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


_REAL_SPAWN = shared_servers.spawn_detached


def tolerant_spawn(argv, env, log_path=None, cwd=None, kind="server"):
    """shared_servers.spawn_detached, or a plain detached start when the test runner's own job forbids breakaway.

    WHY: CI shells and agent sandboxes often run tests inside a job without BREAKAWAY_OK; production refuses
    to share a host there (test_host_starts_detached_and_registered proves it), these tests need one anyway."""
    try:
        return _REAL_SPAWN(argv, env, log_path, cwd, kind)
    except shared_servers.DetachRefused:
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                 if os.name == "nt" else 0)
        process = subprocess.Popen(argv, env=env, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                   creationflags=flags)
        shared_servers.register(process.pid, kind)
        return process


class AcpCase(unittest.TestCase):
    engine = "devin"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="acpshared-", ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.fake = self.folder / "fake_acp.py"
        self.fake.write_text(FAKE_ACP, encoding="utf-8")
        self.hosts = self.folder / "hosts"
        self.registry = self.folder / "registry"
        self.env = {"AGENT_%s_BIN" % self.engine.upper(): str(self.fake), "AGENT_ACP_HOST_DIR": str(self.hosts),
                    "AGENT_ACP_HOST_IDLE_SEC": "30", "AGENT_SHARED_SERVER_REGISTRY": str(self.registry)}
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        spawner = mock.patch.object(shared_servers, "spawn_detached", side_effect=tolerant_spawn)
        spawner.start()
        self.addCleanup(spawner.stop)
        self.addCleanup(self.kill_hosts)
        self.provider = get_provider(self.engine)

    def kill_hosts(self):
        with mock.patch.dict(os.environ, {"AGENT_SHARED_SERVER_REGISTRY": str(self.registry)}):
            for pid, stamp in shared_servers.protected().items():
                shared_servers.stop(pid, stamp)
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

    def raw_owner(self, launch):
        pipe = acp_shared.open_host(launch.host)
        self.assertIsNotNone(pipe)
        return pipe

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

        self.launch("server")  # the first owner starts the host; the others join it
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
        pipe = self.raw_owner(launch)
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
            with mock.patch.object(acp_shared, "ensure_host", side_effect=acp_shared.HostUnavailable("no host")):
                code, output, action, reason, by = self.turn("fallback").run()
        self.assertEqual(code, 0)
        self.assertEqual(output.last_assistant, "answer:fallback")
        self.assertEqual(self.store.read("task").get("transport"), "")
        self.assertIn("server transport unavailable", self.store.path("task", ".log").read_text(encoding="utf-8"))
        self.assertIsNone(self.host_data())


class AuditFixTests(AcpCase):
    """Audit round 1: stop during blocking calls (F4), detached start (F7), private files (F8), init hang (F9),
    slow consumers (F10), lazy connection, bounded authentication, redirector pids and the idle race (F13)."""

    def wait_for(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def stop_timed(self, tree):
        started = time.monotonic()
        tree.kill()
        code = tree.process.wait(5)
        elapsed = time.monotonic() - started
        tree.close()
        return code, elapsed

    def test_stop_while_the_server_never_answers_session_new(self):
        for transport in ("server", "inprocess"):
            tree = self.launch(transport, cwd=self.workdir("hang")).start("never sent", dict(os.environ))
            self.assertTrue(self.wait_for(lambda: len(self.records("new-hang")) >= (1 if transport == "server" else 2)))
            code, elapsed = self.stop_timed(tree)
            self.assertEqual(code, acp_shared.ABORTED, transport)
            self.assertLess(elapsed, 4.0, "the runner waits 5 s for a stopped provider (%s)" % transport)
        self.assertEqual([item for item in self.records("prompt") if item["text"] == "never sent"], [])

    def test_stop_while_the_agent_ignores_cancel(self):
        for transport in ("server", "inprocess"):
            before = len(self.records("prompt"))
            tree = self.launch(transport).start("IGNORE " + transport, dict(os.environ))
            self.assertTrue(self.wait_for(lambda: len(self.records("prompt")) > before))
            code, elapsed = self.stop_timed(tree)
            self.assertEqual(code, acp_shared.ABORTED, transport)
            self.assertLess(elapsed, 4.0, transport)

    def test_a_stop_before_the_prompt_never_sends_it(self):
        tree = self.launch("server", cwd=self.workdir("slownew")).start("must not run", dict(os.environ))
        time.sleep(0.3)  # the turn now waits for session/new, which answers after a second
        code, elapsed = self.stop_timed(tree)
        self.assertEqual(code, acp_shared.ABORTED)
        self.assertLess(elapsed, 4.0)
        time.sleep(1.5)
        self.assertEqual([item for item in self.records("prompt") if item["text"] == "must not run"], [])

    def test_host_starts_detached_and_registered(self):
        launch = self.launch("server")
        protected = shared_servers.protected()
        self.assertIn(launch.host["pid"], protected, "a forced stop of the starting owner must spare the host")
        with mock.patch.object(shared_servers, "spawn_detached",
                               side_effect=shared_servers.DetachRefused("job forbids breakaway")):
            with mock.patch.dict(os.environ, {"AGENT_ACP_HOST_DIR": str(self.folder / "other-hosts"),
                                              "AGENT_DEVIN_TRANSPORT": "server"}):
                with self.assertRaises(acp_shared.HostUnavailable) as caught:
                    self.provider.server_launch("fixture-model", "", str(self.folder))
        self.assertIn("not shared", str(caught.exception))

    def test_discovery_files_are_private_and_written_atomically(self):
        launch = self.launch("server")
        path = next(self.hosts.glob("*.json"))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["token"], launch.host["token"])
        self.assertEqual(list(self.hosts.glob("*.tmp")), [])
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.hosts.stat().st_mode & 0o777, 0o700)

    def test_a_server_that_never_initializes_is_killed_and_nothing_leaks(self):
        with mock.patch.dict(os.environ, {"FAKE_HANG_INIT": "1", "AGENT_ACP_HOST_INIT_SEC": "3",
                                          "AGENT_DEVIN_TRANSPORT": "server"}):
            started = time.monotonic()
            with self.assertRaises(acp_shared.HostUnavailable) as caught:
                self.provider.server_launch("fixture-model", "", str(self.folder))
            self.assertLess(time.monotonic() - started, 20)
        self.assertIn("exited", str(caught.exception))
        self.assertTrue(self.wait_for(lambda: self.records("start")))
        server = self.records("start")[0]["pid"]
        self.assertTrue(self.wait_for(lambda: not pid_alive(server), 10))
        self.assertTrue(self.wait_for(lambda: not shared_servers.protected(), 10))
        self.assertEqual(list(self.hosts.glob("*.json")), [])

    def test_an_owner_that_gives_up_stops_the_host_it_started(self):
        with mock.patch.dict(os.environ, {"FAKE_HANG_INIT": "1", "AGENT_ACP_HOST_INIT_SEC": "60",
                                          "AGENT_ACP_HOST_START_SEC": "6", "AGENT_DEVIN_TRANSPORT": "server"}):
            with self.assertRaises(acp_shared.HostUnavailable) as caught:
                self.provider.server_launch("fixture-model", "", str(self.folder))
        self.assertIn("did not publish", str(caught.exception))
        self.assertTrue(self.wait_for(lambda: not shared_servers.protected(), 10), "the host leaked")
        for start in self.records("start"):
            self.assertTrue(self.wait_for(lambda: not pid_alive(start["pid"]), 10), "the hung engine server leaked")

    def test_an_owner_that_stops_reading_does_not_stall_other_sessions(self):
        launch = self.launch("server")
        stuck = self.raw_owner(launch)
        stuck.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/new",
                                      "params": {"cwd": str(self.folder), "mcpServers": []}}).encode() + b"\n")
        stuck.stdin.flush()
        session = json.loads(stuck.stdout.readline())["result"]["sessionId"]
        stuck.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {
            "sessionId": session, "prompt": [{"type": "text", "text": "FLOOD"}]}}).encode() + b"\n")
        stuck.stdin.flush()  # ...and never reads again
        self.assertTrue(self.wait_for(lambda: self.records("prompt")))
        time.sleep(0.5)
        started = time.monotonic()
        code, events, lines = self.run_launch(self.launch("server"), "beside the flood")
        self.assertEqual(code, 0, lines)
        self.assertEqual(events[-1]["content"], "answer:beside the flood")
        self.assertLess(time.monotonic() - started, 6)
        stuck.close()

    def test_an_overflowing_owner_is_dropped_and_its_prompt_cancelled(self):
        with mock.patch.dict(os.environ, {"AGENT_ACP_HOST_PEER_BUFFER_MB": "1"}):
            launch = self.launch("server")
        stuck = self.raw_owner(launch)
        stuck.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/new",
                                      "params": {"cwd": str(self.folder), "mcpServers": []}}).encode() + b"\n")
        stuck.stdin.flush()
        session = json.loads(stuck.stdout.readline())["result"]["sessionId"]
        stuck.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {
            "sessionId": session, "prompt": [{"type": "text", "text": "FLOOD 20000"}]}}).encode() + b"\n")
        stuck.stdin.flush()  # 40 MB: more than loopback socket buffers absorb, far more than the 1 MB queue
        self.assertTrue(self.wait_for(lambda: [item for item in self.records("cancel") if item["session"] == session], 30))
        stuck.close()

    def test_launch_holds_no_connection_until_start_and_close_is_final(self):
        launch = self.launch("server")
        self.assertFalse(hasattr(launch, "pipe"))
        self.assertIn("port", launch.host)
        launch.close()
        with self.assertRaises(RuntimeError):
            launch.start("late", dict(os.environ))

    def test_unauthenticated_peers_are_bounded(self):
        launch = self.launch("server")
        garbage = socket.create_connection(("127.0.0.1", launch.host["port"]), timeout=10)
        garbage.sendall(b"x" * 20000)  # no newline, no token
        garbage.settimeout(10)
        try:
            closed = garbage.recv(10) == b""
        except OSError:
            closed = True
        self.assertTrue(closed, "the host must hang up on an oversized or silent hello")
        garbage.close()
        silent = [socket.create_connection(("127.0.0.1", launch.host["port"]), timeout=10) for _ in range(20)]
        code, events, lines = self.run_launch(self.launch("server"), "still served")
        self.assertEqual(code, 0, lines)
        self.assertEqual(events[-1]["content"], "answer:still served")
        for item in silent:
            item.close()

    def test_a_redirector_parent_pid_is_accepted(self):
        real_spawn = acp_shared.spawn_host

        def through_redirector(engine, model, chat_only, directory, key, env):
            process = real_spawn(engine, model, chat_only, directory, key, env)
            # WHY: emulate a venv python.exe that forwards to the real interpreter: the starter only knows
            # the redirector's pid, the host publishes its own.
            wrapper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            self.addCleanup(wrapper.kill)
            process.pid_seen = process.pid
            process.pid = wrapper.pid
            return process

        with mock.patch.object(acp_shared, "spawn_host", side_effect=through_redirector):
            launch = self.launch("server")
        self.assertNotEqual(launch.host["pid"], None)
        code, events, _ = self.run_launch(launch, "via redirector")
        self.assertEqual(code, 0)

    def test_turns_around_the_idle_exit_always_complete(self):
        with mock.patch.dict(os.environ, {"AGENT_ACP_HOST_IDLE_SEC": "1"}):
            for index in range(4):
                code, events, lines = self.run_launch(self.launch("server"), "round-%d" % index)
                self.assertEqual(code, 0, lines)
                self.assertEqual(events[-1]["content"], "answer:round-%d" % index)
                time.sleep(1.0 + 0.15 * index)


if __name__ == "__main__":
    unittest.main()
