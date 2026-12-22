"""Phase 1 contracts and native lifecycle acceptance with real deterministic providers."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(os.environ.get("AGENT_CORE_TEST_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT))
from neoxider_agents.state import Store, Lock, MARK, atomic_write, last_output
from neoxider_agents.process import hidden_kwargs, pid_alive, pid_stamp
from neoxider_agents.lifecycle import looks_waiting


TIMEOUT_MULTIPLIER = int(os.environ.get("AGENT_TEST_TIMEOUT_MULTIPLIER", "1"))


class CoreTests(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "agents-core"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="core-", dir=str(base))
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.store = Store(self.base / "logs")
        self.env = dict(os.environ, AGENT_CLI_LOGS=self.store.root.as_posix(),
                        AGENT_PROVIDER_DIR=(ROOT / "tests/fixtures/providers").as_posix(),
                        FIXTURE_SCRIPT=(ROOT / "tests/fixtures/core-provider.py").as_posix(),
                        AGENT_PARENT="core-tests", AGENT_ORCHESTRATOR_ID="core-tests",
                        AGENT_RETRIES="0", AGENT_TIMEOUT_SEC="90", AGENT_SILENCE_SEC="0")
        self.jobs = []

    def tearDown(self):
        for job, name in self.jobs:
            if job.poll() is None:
                self.cli("stop", name)
            try:
                if job.stdout is not None and job.stdout.closed:
                    job.stdout = None
                job.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                job.kill()
                job.communicate(timeout=5)
        deadline = time.monotonic() + 3
        while True:
            try:
                self.temp.cleanup()
                break
            except OSError as error:
                # Windows may report a late fixture log as directory-not-empty.
                # Keep the existing bound; unrelated or persistent failures surface.
                if not (isinstance(error, PermissionError) or
                        (os.name == "nt" and getattr(error, "winerror", None) == 145)):
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def cli(self, *argv, env=None):
        try:
            return subprocess.run([sys.executable, str(ROOT / "agent.py"), *argv], cwd=str(ROOT), env=env or self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                  timeout=20 * TIMEOUT_MULTIPLIER, **hidden_kwargs())
        except subprocess.TimeoutExpired:
            self.fail("CLI did not return within %ss: %s" % (20 * TIMEOUT_MULTIPLIER, " ".join(argv[:2])))

    def okay(self, *argv, env=None):
        result = self.cli(*argv, env=env)
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    def until(self, predicate, seconds=10):
        deadline = time.monotonic() + seconds * TIMEOUT_MULTIPLIER
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.025)
        self.fail("readiness deadline exceeded")

    def start(self, name="task", blocked="1", engine="fixture", owner_code="", run_options=(),
              wait_ready=True, **extra):
        env = dict(self.env, FIXTURE_BLOCK_TURNS=blocked, **extra)
        entry = ["-c", owner_code + "\nfrom agent import main\nraise SystemExit(main())"] if owner_code else [str(ROOT / "agent.py")]
        job = subprocess.Popen([sys.executable, *entry, "run", "-e", engine, "-t", name,
                                "-C", self.work.as_posix(), "--no-progress", "--no-terse", *run_options, "ORIGINAL"],
                               cwd=str(ROOT), env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", **hidden_kwargs())
        self.jobs.append((job, name))
        if wait_ready:
            self.until(lambda: (self.work / "turn.1.started").exists())
            self.until(lambda: self.store.read(name).get("provider_pid") and self.store.session(name))
        return job

    def release(self, turn):
        (self.work / ("turn.%s.release" % turn)).touch()

    def finish(self, job, code=0):
        try:
            answer = job.communicate(timeout=12 * TIMEOUT_MULTIPLIER)[0]
        except subprocess.TimeoutExpired:
            self.fail("launcher did not settle within %ss after control/delivery" % (12 * TIMEOUT_MULTIPLIER))
        self.assertEqual(job.returncode, code, answer)
        return answer

    def seed(self, state="done", session="ses_saved", engine="fixture"):
        self.store.update("task", engine=engine, session=session, state=state, exit=0, dir=self.work.as_posix(), parent="core-tests")
        atomic_write(self.store.path("task", ".log"), MARK + "\nGOOD ANSWER\n")

    def test_prompt_file_suffix_exact_utf8(self):
        self.seed()
        prompt = self.base / "message.txt"
        text = 'Привет "мир"\nline two 🐍'
        prompt.write_text(text, encoding="utf-8")
        self.okay("reply", "task", "--no-progress", "--prompt-file", str(prompt))
        self.assertEqual((self.work / "turn.1.prompt").read_text(encoding="utf-8"), "Message #1:\n" + text)

    def test_native_cwd_and_logical_pwd_agree(self):
        env = dict(self.env, PWD=ROOT.as_posix(), FIXTURE_CHECK_PWD="1")
        self.okay("run", "-e", "fixture", "-t", "task", "-C", self.work.as_posix(), "--no-progress", "--no-terse", "CHECK CWD", env=env)
        self.assertTrue((self.work / "turn.1.finished").exists())

    def test_help_is_read_only_for_every_command(self):
        self.seed()
        before = self.store.path("task", ".meta").read_bytes(), self.store.path("task", ".log").read_bytes()
        from neoxider_agents.cli import COMMANDS
        for command in COMMANDS:
            self.assertEqual(self.cli(command, "--help").returncode, 0, command)
        self.assertEqual(before, (self.store.path("task", ".meta").read_bytes(), self.store.path("task", ".log").read_bytes()))
        self.assertFalse((self.work / "turns").exists())

    def test_unknown_flags_and_literal_double_dash(self):
        self.seed()
        for command in ("send", "stop", "peek", "wait", "list", "clean", "pending"):
            self.assertEqual(self.cli(command, "--bogus").returncode, 1)
        self.okay("send", "task", "--no-progress", "--", "--literal")
        self.assertIn("--literal", (self.work / "turn.1.prompt").read_text())
        self.assertEqual(self.cli("stop", "--", "--all-mine").returncode, 1)

    def test_running_send_queued_and_drained_before_return(self):
        job = self.start()
        self.assertIn("queued (#1)", self.okay("send", "task", "--queue", "FOLLOW"))
        self.assertIsNone(job.poll())
        self.assertEqual(self.store.inbox("task")[0].read_text(), "FOLLOW")
        self.release(1)
        self.assertIn("FOLLOW", self.finish(job))
        self.assertFalse(self.store.inbox("task"))

    def test_send_if_running_never_resumes_a_settled_task(self):
        # A scheduler's soft-pause notice must reach a running turn or nothing: a plain send resumes a settled task.
        self.seed(state="done")
        result = self.cli("send", "task", "--if-running", "PAUSE")
        self.assertEqual(3, result.returncode, result.stdout)
        self.assertIn("--if-running sent nothing", result.stdout)
        self.assertFalse(self.store.inbox("task"))
        self.assertFalse((self.work / "turn.1.prompt").exists())

    def test_send_if_running_queues_into_a_running_turn(self):
        job = self.start()
        self.assertIn("queued (#1)", self.okay("send", "task", "--if-running", "PAUSE"))
        self.release(1)
        self.assertIn("PAUSE", self.finish(job))

    def live_followup(self):
        prompt = self.base / "clarification.txt"
        prompt.write_text("Уточнение\nSecond line", encoding="utf-8")
        identifier = "12345678-1234-4234-8234-123456789abc"
        return prompt, identifier, ("send", "task", "--if-running", "--message-id", identifier,
                                    "--prompt-file", str(prompt))

    def test_live_followup_interrupts_and_resumes_once_for_the_same_uuid(self):
        job = self.start(blocked="1 2")
        session = self.store.session("task")
        prompt, identifier, argv = self.live_followup()
        env = dict(self.env, AGENT_LIVE_FOLLOWUP="1")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outputs = list(pool.map(lambda _: self.okay(*argv, env=env).strip(), range(2)))
        self.assertCountEqual(outputs, ["[agent.sh] resuming (#1) task=task", "[agent.sh] queued (#1) task=task"])
        self.until(lambda: (self.work / "turn.2.started").exists())
        self.assertFalse((self.work / "turn.1.finished").exists())
        self.assertEqual(self.store.read("task")["pid"], str(job.pid))
        self.assertEqual(self.store.read("task")["interrupt_requested"], "1")
        self.assertEqual(self.store.read("task")["interrupt_handled"], "1")
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "attempting")
        self.assertEqual((self.work / "turn.2.session").read_text(encoding="utf-8"), session)
        self.assertEqual((self.work / "turn.2.prompt").read_text(encoding="utf-8"),
                         "Message #1:\n" + prompt.read_text(encoding="utf-8"))
        self.release(2)
        self.finish(job)
        receipt = self.store.receipt("task", identifier)
        self.assertEqual((receipt["delivery_status"], receipt["attempts"]), ("delivered", 1))
        self.assertEqual(len(self.store.receipts("task")), 1)
        self.assertFalse((self.work / "turn.3.started").exists())
        retry = self.cli(*argv, env=env)
        self.assertEqual(retry.returncode, 3, retry.stdout)
        self.assertIn("--if-running sent nothing", retry.stdout)
        self.assertFalse(self.store.inbox("task"))

    def test_live_followup_requires_current_pid_and_generation_before_enqueue(self):
        job = self.start()
        _, identifier, argv = self.live_followup()
        meta = self.store.read("task")
        env = dict(self.env, AGENT_LIVE_FOLLOWUP="1", AGENT_LIVE_FOLLOWUP_PID=str(meta["pid"]),
                   AGENT_LIVE_FOLLOWUP_GENERATION=meta["generation"])
        for field in ("AGENT_LIVE_FOLLOWUP_PID", "AGENT_LIVE_FOLLOWUP_GENERATION"):
            rejected = self.cli(*argv, env={**env, field: "another"})
            self.assertEqual(rejected.returncode, 3, rejected.stdout)
            self.assertFalse(self.store.inbox("task"))
            self.assertFalse(self.store.read("task").get("interrupt_requested"))
        self.assertIn("task=task", self.okay(*argv, env=env))
        self.release(1)
        self.finish(job)
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "delivered")

    def test_live_followup_owner_switch_while_steering_cannot_interrupt_the_replacement(self):
        from unittest import mock
        from neoxider_agents import lifecycle, providers
        self.seed(state="running")
        self.store.update("task", pid=os.getpid(), generation="original")
        _, identifier, _ = self.live_followup()
        opts = {"--if-running": True, "message_id": identifier, "prompt_file": "message"}
        def replace_owner(*args):
            self.store.update("task", generation="replacement")
            return False
        with mock.patch.dict(os.environ, {"AGENT_LIVE_FOLLOWUP": "1",
                                          "AGENT_LIVE_FOLLOWUP_GENERATION": "original"}), \
                mock.patch.object(lifecycle, "select_options", return_value={"engine": "fixture"}), \
                mock.patch.object(providers, "get_provider", return_value=mock.Mock(supports_resume=True, supports_interrupt=True)), \
                mock.patch.object(lifecycle, "preflight"), mock.patch.object(lifecycle, "_steer_wanted", return_value=True), \
                mock.patch.object(lifecycle, "_append_steer"), mock.patch.object(lifecycle, "_remove_steer_line"), \
                mock.patch.object(lifecycle, "_wait_steer_consumed", side_effect=replace_owner), \
                mock.patch.object(lifecycle, "request_interrupt_locked") as interrupt:
            self.assertEqual(lifecycle.send(self.store, "task", "fixture", opts), 3)
            interrupt.assert_not_called()
        self.assertFalse(self.store.inbox("task"))
        self.assertEqual(self.store.receipt("task", identifier)["state"], "discarded")

    def test_live_followup_requires_all_options(self):
        job = self.start()
        _, _, argv = self.live_followup()
        enabled = dict(self.env, AGENT_LIVE_FOLLOWUP="1")
        disabled = dict(self.env, AGENT_LIVE_FOLLOWUP="0")
        self.assertIn("queued (#1)", self.okay(*argv, env=disabled))
        self.assertIn("queued (#2)", self.okay(*argv[:3], *argv[5:], env=enabled))
        self.assertIn("queued (#3)", self.okay(*argv[:4], "22345678-1234-4234-8234-123456789abc",
                                               "PAUSE", env=enabled))
        self.assertFalse(self.store.read("task").get("interrupt_requested"))
        self.assertFalse((self.work / "turn.2.started").exists())
        self.release(1)
        self.finish(job)

    def test_live_followup_uses_native_steering_once(self):
        providers = self.base / "providers"
        provider = providers / "claude"
        provider.mkdir(parents=True)
        (provider / "provider.py").write_text("""
import os
import sys
from neoxider_agents.providers import BaseProvider

class Provider(BaseProvider):
    supports_steer = True

    def command(self, model, effort, cwd, session="", chat_only=False, steer=False):
        return [sys.executable, os.environ["FIXTURE_SCRIPT"]], {}
""", encoding="utf-8")
        script = self.base / "steering.py"
        script.write_text("""
import json
from pathlib import Path
import sys

print(json.dumps({"type": "system", "subtype": "init", "session_id": "ses_steering_fixture"}), flush=True)
for raw in sys.stdin.buffer:
    prompt = json.loads(raw)["message"]["content"][0]["text"]
    with Path("steered-prompts").open("a", encoding="utf-8") as out:
        print(json.dumps(prompt), file=out)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "ANSWER", "session_id": "ses_steering_fixture"}), flush=True)
""", encoding="utf-8")
        self.env.update(AGENT_PROVIDER_DIR=str(providers), FIXTURE_SCRIPT=str(script),
                        AGENT_NO_STEER="0", AGENT_STREAM_TEXT="1")
        job = self.start(engine="claude", wait_ready=False, AGENT_STEER="1",
                         AGENT_STEER_CLOSE_GRACE_SEC="4")
        self.until(lambda: self.store.session("task") and self.store.read("task").get("steer_channel") == "1")
        prompt, identifier, argv = self.live_followup()
        env = dict(self.env, AGENT_LIVE_FOLLOWUP="1")
        self.assertEqual(self.okay(*argv, env=env).strip(), "steered (#1) task=task")
        self.assertEqual(self.okay(*argv, env=env).strip(), "[agent.sh] queued (#1) task=task")
        prompt_text = prompt.read_text(encoding="utf-8")
        prompt.write_text("OTHER CONTENT", encoding="utf-8")
        conflict = self.cli(*argv, env=env)
        self.assertEqual(conflict.returncode, 1, conflict.stdout)
        self.assertIn("already bound to different content", conflict.stdout)
        self.finish(job)
        self.assertFalse(self.store.read("task").get("interrupt_requested"))
        prompts = (self.work / "steered-prompts").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line) for line in prompts], ["ORIGINAL", prompt_text])
        receipt = self.store.receipt("task", identifier)
        self.assertEqual((receipt["delivery_status"], receipt["attempts"]), ("delivered", 1))

    def test_live_followup_queues_before_session_id(self):
        source = Path(self.env["FIXTURE_SCRIPT"]).read_text(encoding="utf-8")
        session_line = '        print("session id: " + session, flush=True)\n'
        script = self.base / "deferred-session.py"
        script.write_text(source.replace("    else:\n" + session_line, "", 1).replace(
            '    delay = float(', session_line[4:] + '    delay = float(', 1), encoding="utf-8")
        self.env["FIXTURE_SCRIPT"] = str(script)
        job = self.start(wait_ready=False)
        self.until(lambda: (self.work / "turn.1.started").exists())
        self.assertFalse(self.store.session("task"))
        _, identifier, argv = self.live_followup()
        env = dict(self.env, AGENT_LIVE_FOLLOWUP="1")
        self.assertEqual(self.okay(*argv, env=env).strip(), "queued (#1) task=task delivers when the current turn ends")
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "pending")
        self.assertFalse(self.store.read("task").get("interrupt_requested"))
        self.release(1)
        self.finish(job)
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "delivered")

    def test_live_followup_queues_when_interrupt_is_unsupported(self):
        providers = self.base / "providers"
        fixture = providers / "fixture"
        fixture.mkdir(parents=True)
        source = ROOT / "tests/fixtures/providers/fixture/provider.py"
        (fixture / "provider.py").write_text(source.read_text(encoding="utf-8") +
                                              "\n    supports_interrupt = False\n", encoding="utf-8")
        self.env["AGENT_PROVIDER_DIR"] = str(providers)
        job = self.start()
        _, identifier, argv = self.live_followup()
        env = dict(self.env, AGENT_LIVE_FOLLOWUP="1")
        self.assertEqual(self.okay(*argv, env=env).strip(), "queued (#1) task=task delivers when the current turn ends")
        self.assertEqual(self.okay(*argv, env=env).strip(), "[agent.sh] queued (#1) task=task")
        self.assertFalse(self.store.read("task").get("interrupt_requested"))
        self.release(1)
        self.finish(job)
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "delivered")

    def test_live_followup_does_not_interrupt_at_the_drain_limit(self):
        job = self.start(AGENT_INBOX_MAX_TURNS="0")
        _, identifier, argv = self.live_followup()
        env = dict(self.env, AGENT_LIVE_FOLLOWUP="1")
        self.assertIn("queued (#1)", self.okay(*argv, env=env))
        self.assertFalse(self.store.read("task").get("interrupt_requested"))
        self.release(1)
        self.finish(job)
        self.assertTrue((self.work / "turn.1.finished").exists())
        self.assertEqual(self.store.read("task")["state"], "waiting")
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "pending")

    def test_receipt_discard_retracts_a_queued_if_running_message(self):
        # A scheduler notice queued into a turn that is then stopped must be retractable by its
        # stable message id, or an ordinary send on resume would deliver the stale notice.
        job = self.start()
        identifier = "12345678-1234-4234-8234-123456789abc"
        self.assertIn("queued (#1)", self.okay("send", "task", "--if-running", "--message-id", identifier, "PAUSE"))
        # A retry after a lost confirmation reuses the id and must not queue a second copy.
        self.assertIn("queued (#1)", self.okay("send", "task", "--if-running", "--message-id", identifier, "PAUSE"))
        self.assertEqual(len(self.store.inbox("task")), 1)
        discarded = json.loads(self.okay("receipt", "task", identifier, "--discard"))
        self.assertEqual(discarded["state"], "discarded")
        self.assertEqual(discarded["id"], identifier.replace("-", ""))
        self.assertFalse(self.store.inbox("task"))
        # Discarding again is a no-op, not an error.
        again = json.loads(self.okay("receipt", "task", identifier, "--discard"))
        self.assertEqual(again["state"], "discarded")
        self.release(1)
        self.assertNotIn("PAUSE", self.finish(job))
        self.assertFalse((self.work / "turn.2.prompt").exists())

    def test_receipt_discard_refuses_a_delivered_message(self):
        job = self.start()
        identifier = "12345678-1234-4234-8234-123456789abc"
        self.assertIn("queued (#1)", self.okay("send", "task", "--if-running", "--message-id", identifier, "PAUSE"))
        self.release(1)
        self.assertIn("PAUSE", self.finish(job))
        result = self.cli("receipt", "task", identifier, "--discard")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("cannot discard", result.stdout)

    def test_atomic_concurrent_ordered_inbox(self):
        job = self.start()
        texts = ["FIRST\n" + "a" * 8192, "SECOND\n" + "b" * 8192]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda text: self.cli("send", "task", "--queue", text), texts))
        self.assertTrue(all(result.returncode == 0 for result in results))
        files = self.store.inbox("task")
        self.assertEqual([p.name for p in files], ["000000000001.msg", "000000000002.msg"])
        self.assertCountEqual([p.read_text() for p in files], texts)
        self.release(1)
        self.finish(job)

    def test_wait_includes_mid_drain_delivery(self):
        job = self.start(blocked="1 2")
        self.okay("send", "task", "--queue", "ONE")
        self.release(1)
        self.until(lambda: (self.work / "turn.2.started").exists())
        self.okay("send", "task", "--queue", "TWO")
        self.assertEqual(self.cli("wait", "task", "--timeout", "1", "--poll", "1").returncode, 2)
        self.release(2)
        self.assertIn("TWO", self.finish(job))
        wait = self.okay("wait", "task")
        self.assertIn("WAIT_DONE tasks=1 rc=0", wait)
        self.assertIn("TWO", wait)

    def test_interrupt_resumes_same_launcher_and_session(self):
        # The readiness and settlement deadlines use the CI timeout multiplier.
        job = self.start()
        sid = self.store.session("task")
        self.okay("send", "task", "--queue", "EARLIER")
        self.assertIn("resuming (#2)", self.okay("send", "task", "INTERRUPT"))
        self.assertIn("↻ INTERRUPTED+RESUMED", self.finish(job))
        self.assertFalse((self.work / "turn.1.finished").exists())
        self.assertEqual(self.store.session("task"), sid)
        self.assertEqual((self.work / "turn.2.prompt").read_text(), "Message #1:\nEARLIER\n\nMessage #2:\nINTERRUPT")

    def test_gui_send_dispatches_immediately_and_marks_attempt_before_completion(self):
        from unittest.mock import patch
        import gui
        job = self.start(blocked="1 2")
        session = self.store.session("task")
        identifier = "0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, self.env), patch.object(gui, "LOGDIR", str(self.store.root)):
            status, response = gui.control_task({"task": "task", "message": "FOLLOW UP",
                                                  "message_id": identifier}, "send")
            self.assertEqual((status, response["message_id"]), (200, identifier))
            self.until(lambda: (self.work / "turn.2.started").exists())
            receipt = self.store.receipt("task", identifier)
            self.assertEqual(receipt["delivery_status"], "attempting")
            self.assertTrue(gui.pending_messages("task")[0]["inflight"])
        self.assertFalse((self.work / "turn.1.finished").exists())
        self.assertEqual(self.store.session("task"), session)
        self.release(2)
        self.finish(job)
        self.assertEqual(self.store.receipt("task", identifier)["delivery_status"], "delivered")

    def test_new_immediate_send_joins_interrupt_already_claimed_by_owner(self):
        from unittest.mock import patch
        from neoxider_agents.lifecycle import request_interrupt_locked
        from neoxider_agents.runtime import consume_control_locked

        generation = "generation"
        self.store.update("task", state="running", generation=generation)
        with patch("neoxider_agents.process.signal_task"), Lock(self.store.path("task", ".inbox")):
            serial = request_interrupt_locked(self.store, "task", self.store.read("task"))
            self.assertEqual(consume_control_locked(self.store, "task", generation)["serial"], serial)
            self.assertFalse(self.store.path("task", ".control").exists())
            second = request_interrupt_locked(self.store, "task", self.store.read("task"))
            self.assertEqual(second, serial)
            self.assertFalse(self.store.path("task", ".control").exists())

    def test_flush_one_queued_message_preserves_identity_and_drains_others_after_it(self):
        job = self.start(blocked="1 2")
        self.okay("send", "task", "--queue", "FIRST")
        self.okay("send", "task", "--queue", "SECOND")
        ids = [row["id"] for row in self.store.receipts("task")]
        self.assertIn("resuming (#2)", self.okay("send", "task", "--flush", "--now", "--sequence", "2"))
        self.until(lambda: (self.work / "turn.2.started").exists())
        self.assertEqual((self.work / "turn.2.prompt").read_text(), "Message #2:\nSECOND")
        self.release(2)
        self.finish(job)
        self.assertEqual((self.work / "turn.3.prompt").read_text(), "Message #1:\nFIRST")
        self.assertEqual([row["id"] for row in self.store.receipts("task")], ids)

    def start_codex(self, **kwargs):
        codex_bin = self.env["FIXTURE_SCRIPT"]
        self.env = dict(self.env, AGENT_CODEX_BIN=codex_bin, CODEX_HOME=str(self.base / "codex"),
                        AGENT_PROVIDER_DIR=str(ROOT / "providers"))
        return self.start(engine="codex", run_options=("-m", "gpt-6.2-astra", "-f", "medium"), **kwargs)

    def test_codex_interrupt_survives_windows_sharing_violation_without_wake(self):
        job = self.start_codex(owner_code="""
import os
from pathlib import Path
unlink = Path.unlink
def deny_first_control_delete(path, *args, **kwargs):
    marker = path.parent / 'sharing-violation'
    if path.suffix == '.control' and not marker.exists():
        marker.touch()
        if os.name == 'nt':
            with path.open('rb'):
                return unlink(path, *args, **kwargs)
        raise PermissionError('simulated Windows sharing violation')
    return unlink(path, *args, **kwargs)
Path.unlink = deny_first_control_delete
""")
        sid = self.store.session("task")
        previous = self.store.read("task")
        self.store.update("task", control_event="")
        self.okay("send", "task", "--queue", "EARLIER")
        self.assertIn("resuming (#2)", self.okay("send", "task", "--now", "INTERRUPT"))
        self.assertFalse(pid_alive(previous["provider_pid"], previous["provider_start"]))
        self.until(lambda: (self.work / "turn.2.started").exists(), seconds=5)
        self.assertIn("INTERRUPTED+RESUMED", self.finish(job))
        self.assertTrue((self.store.root / "sharing-violation").exists())
        self.assertFalse((self.work / "turn.1.finished").exists())
        self.assertEqual((self.work / "turn.2.session").read_text(), sid)
        self.assertEqual((self.work / "turn.2.prompt").read_text(), "Message #1:\nEARLIER\n\nMessage #2:\nINTERRUPT")
        self.assertEqual([r["delivery_status"] for r in self.store.receipts("task")], ["delivered", "delivered"])

    def test_codex_interrupt_applies_model_and_effort_to_resumed_session(self):
        job = self.start_codex(blocked="1 2")
        sid = self.store.session("task")
        self.okay("send", "task", "--now", "-m", "gpt-6.2-sol", "-f", "high", "INTERRUPT")
        self.until(lambda: (self.work / "turn.2.started").exists(), seconds=5)
        args = json.loads((self.work / "turn.2.argv").read_text())
        self.assertEqual(args[-2], sid)
        self.assertEqual(args[args.index("-m") + 1], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertIn("codex/gpt-6.2-sol-high", self.okay("status", "task"))
        self.release(2)
        self.finish(job)

    def test_codex_queued_model_applies_on_the_next_turn(self):
        job = self.start_codex()
        self.assertIn("queued (#1)", self.okay("send", "task", "--queue", "-m", "gpt-6.2-sol", "QUEUED"))
        self.assertFalse((self.work / "turn.2.started").exists())
        self.release(1)
        self.finish(job)
        args = json.loads((self.work / "turn.2.argv").read_text())
        self.assertEqual(args[args.index("-m") + 1], "gpt-6.2-sol")

    def test_interrupt_redelivers_the_active_inbox_batch(self):
        job = self.start(blocked="1 2")
        self.okay("send", "task", "--queue", "FIRST")
        self.release(1)
        self.until(lambda: (self.work / "turn.2.started").exists())
        self.okay("send", "task", "--now", "SECOND")
        self.finish(job)
        self.assertFalse((self.work / "turn.2.finished").exists())
        self.assertEqual((self.work / "turn.3.prompt").read_text(), "Message #1:\nFIRST\n\nMessage #2:\nSECOND")
        self.assertEqual([r["delivery_status"] for r in self.store.receipts("task")], ["delivered", "delivered"])

    def test_interrupt_succeeds_when_owner_cannot_process_control(self):
        # B7/C3: once the message is enqueued and the interrupt requested, send
        # reports success even if the owner never confirms it; the receipt is truth.
        self.start(owner_code="""
from pathlib import Path
read_text = Path.read_text
def block_control(path, *args, **kwargs):
    text = read_text(path, *args, **kwargs)
    if path.suffix == '.control' and '"interrupt"' in text:
        raise PermissionError('control unreadable')
    return text
Path.read_text = block_control
""")
        result = self.cli("send", "task", "--now", "INTERRUPT")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("resuming (#1)", result.stdout)
        self.assertEqual(self.store.receipt("task", 1)["delivery_status"], "pending")

    def test_interrupt_during_retry_delay_skips_the_retry(self):
        (self.work / "fail-turn-1").touch()
        job = self.start(blocked="2", FIXTURE_RETRY="1", AGENT_RETRIES="1", AGENT_RETRY_DELAY="30")
        self.until(lambda: "RETRY" in self.store.path("task", ".log").read_text(encoding="utf-8"))
        self.okay("send", "task", "--now", "INTERRUPT THE BACKOFF")
        self.until(lambda: (self.work / "turn.2.started").exists(), seconds=5)
        self.assertEqual((self.work / "turn.2.prompt").read_text(), "Message #1:\nINTERRUPT THE BACKOFF")
        self.release(2)
        self.assertIn("INTERRUPTED+RESUMED", self.finish(job))

    def test_stop_reaches_launcher_and_preserves_inbox_progress(self):
        job = self.start()
        self.okay("send", "task", "--queue", "KEEP")
        (self.work / "PROGRESS.task.md").write_text("partial progress")
        self.assertIn("■ STOPPED task=task", self.okay("stop", "task"))
        block = self.finish(job, 130)
        self.assertIn("■ STOPPED task=task by=orchestrator", block)
        self.assertIn("partial.txt", block)
        self.assertIn("partial result:", block)
        self.assertEqual(self.store.read("task")["state"], "stopped")
        self.assertEqual(self.store.inbox("task")[0].read_text(), "KEEP")
        self.assertEqual((self.work / "PROGRESS.task.md").read_text(), "partial progress")
        log = self.store.path("task", ".log").read_bytes()
        self.assertIn("STOPPED", self.okay("stop", "task"))
        self.assertEqual(log, self.store.path("task", ".log").read_bytes())

    def test_stop_native_grandchild_no_leftovers(self):
        job = self.start(FIXTURE_CHILD="1")
        child = int((self.work / "child.pid").read_text())
        self.assertTrue(pid_alive(child))
        self.okay("stop", "task")
        self.finish(job, 130)
        self.until(lambda: not pid_alive(child))

    def test_hard_launcher_kill_reconciles_meta_and_resume(self):
        job = self.start(FIXTURE_CHILD="1")
        child = int((self.work / "child.pid").read_text())
        sid = self.store.session("task")
        job.kill()
        job.communicate(timeout=8)
        if os.name != "nt":
            # A POSIX SIGKILL cannot run the launcher's cleanup handler.
            try:
                self.assertIn("orphaned provider alive", self.okay("status", "task"))
            finally:
                self.okay("stop", "task")
        self.until(lambda: not pid_alive(child))
        if os.name == "nt":
            # B3: the dead owner is reconciled persistently as stopped/launcher died.
            # N10a: age the meta/live files past the 120 s freshness guard first.
            stale = time.time() - 300
            for suffix in (".meta", ".live.json"):
                meta_path = self.store.path("task", suffix)
                if meta_path.exists():
                    os.utime(meta_path, (stale, stale))
            self.assertIn("launcher died", self.okay("status", "task"))
        self.assertIn("■ STOPPED", self.okay("result", "task"))
        self.okay("send", "task", "--no-progress", "RECOVER")
        self.assertEqual(self.store.session("task"), sid)

    def test_gui_workers_survive_panel_exit_by_default_and_support_opt_out(self):
        for name, keep in (("persistent", None), ("panel-owned", "0")):
            with self.subTest(keep=keep):
                work = self.base / name
                work.mkdir()
                argv = ["run", "-e", "fixture", "-t", name, "-C", str(work), "--no-terse", "ORIGINAL"]
                script = "import gui; gui.spawn(%r); input()" % argv
                env = dict(self.env, FIXTURE_BLOCK_TURNS="1")
                if keep is None:
                    env.pop("AGENT_GUI_KEEP_WORKERS", None)
                else:
                    env["AGENT_GUI_KEEP_WORKERS"] = keep
                panel = subprocess.Popen([sys.executable, "-c", script], cwd=str(ROOT), env=env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, **hidden_kwargs())
                try:
                    self.until(lambda: (work / "turn.1.started").exists() and self.store.read(name).get("session"))
                    before = self.store.read(name)
                    self.assertEqual(before["detached"], "1" if keep is None else "0")
                    panel.communicate(b"exit\n", timeout=10)
                    self.assertEqual(panel.returncode, 0)
                    if keep is None:
                        time.sleep(0.65)  # Let the owner poll after panel exit before releasing the provider.
                        (work / "turn.1.release").touch()
                        self.until(lambda: self.store.read(name).get("state") == "done")
                        after = self.store.read(name)
                        self.assertEqual(after["generation"], before["generation"])
                        self.assertEqual(after["session"], before["session"])
                        self.assertTrue((work / "turn.1.finished").exists())
                    else:
                        self.until(lambda: self.store.read(name).get("state") != "running")
                        terminal = self.store.read(name)
                        self.assertEqual(terminal["state"], "stopped", terminal.get("reason", ""))
                        self.assertFalse((work / "turn.1.finished").exists())
                finally:
                    if panel.poll() is None:
                        panel.kill()
                        panel.communicate(timeout=10)
                    if self.store.read(name).get("state") == "running":
                        self.cli("stop", name)

    def test_closed_launcher_stdout_stops_provider(self):
        job = self.start(FIXTURE_CHILD="1")
        child = int((self.work / "child.pid").read_text())
        provider = self.store.read("task")["provider_pid"]
        job.stdout.close()
        self.until(lambda: not pid_alive(provider), seconds=8)
        self.until(lambda: not pid_alive(child), seconds=8)
        job.wait(timeout=8)
        self.assertEqual(self.store.read("task")["state"], "stopped")

    def test_silence_watchdog_defaults_to_off(self):
        job = self.start(owner_code="import os\nos.environ.pop('AGENT_SILENCE_SEC', None)")
        self.assertEqual(float(self.store.read("task")["silence_sec"]), 0)
        self.release(1)
        self.finish(job)
        self.assertEqual(self.store.read("task")["state"], "done")

    def test_timeout_and_silence_print_stop_block_with_original_codes(self):
        for field, code, state in (("AGENT_TIMEOUT_SEC", 124, "error"), ("AGENT_SILENCE_SEC", 125, "silent")):
            with self.subTest(field=field):
                for p in self.work.glob("turn.*"):
                    p.unlink()
                (self.work / "turns").unlink(missing_ok=True)
                name = "timeout" if code == 124 else "silence"
                # The watchdog can fire before the fixture publishes its readiness marker.
                job = self.start(name=name, wait_ready=False, **{field: str(TIMEOUT_MULTIPLIER)})
                self.assertIn("■ STOPPED task=" + name, self.finish(job, code))
                self.assertEqual(self.store.read(name)["state"], state)
                if state == "silent":
                    self.assertEqual(float(self.store.read(name)["silence"]), TIMEOUT_MULTIPLIER)

    def test_provider_failure_watchdog_block_and_prompt_false_positive(self):
        job = self.start(FIXTURE_PROVIDER_ERROR="1")
        block = self.finish(job, 126)
        self.assertIn("■ STOPPED task=task by=watchdog", block)
        self.assertEqual(self.store.read("task")["state"], "limited")
        self.assertIn("usage limit until tomorrow", self.store.read("task")["reason"])
        self.okay("run", "-e", "fixture", "-t", "discussion", "-C", self.work.as_posix(), "--no-progress", "--no-terse", "Discuss usage limit and rate limits")
        self.assertEqual(self.store.read("discussion")["state"], "done")

    def test_restart_same_session_and_fresh_original(self):
        job = self.start()
        sid = self.store.session("task")
        self.okay("stop", "task")
        self.finish(job, 130)
        self.okay("restart", "task", "--no-progress")
        self.assertEqual(self.store.session("task"), sid)
        self.assertIn("git status/diff", (self.work / "turn.2.prompt").read_text())
        self.okay("restart", "task", "--fresh", "--no-progress", "--no-terse")
        self.assertEqual(self.store.read("task")["previous_session"], sid)
        self.assertNotEqual(self.store.session("task"), sid)
        self.assertEqual((self.work / "turn.3.prompt").read_text(), "ORIGINAL")

    def test_preflight_failure_preserves_state_exit_answer(self):
        self.seed()
        before = self.store.read("task"), self.store.path("task", ".log").read_bytes()
        self.assertEqual(self.cli("send", "task", "-C", "missing-dir", "FAIL").returncode, 1)
        after = self.store.read("task")
        for key in ("state", "exit", "session"):
            self.assertEqual(before[0][key], after[key])
        self.assertTrue(after.get("last_send_error"))
        self.assertEqual(before[1], self.store.path("task", ".log").read_bytes())

    def test_failed_drain_retains_durable_batch(self):
        job = self.start()
        (self.work / "fail-turn-2").touch()
        self.okay("send", "task", "--queue", "RETAIN")
        self.release(1)
        self.finish(job, 42)
        self.assertEqual(len(self.store.inbox("task")), 1, "failed delivery must retain its durable message")
        self.assertEqual(self.store.inbox("task")[0].read_text(), "RETAIN")
        self.assertEqual(self.store.read("task")["state"], "error")

    def test_nonresumable_refuses_without_queue(self):
        self.seed(engine="noresume")
        self.assertEqual(self.cli("send", "task", "FAIL").returncode, 1)
        self.assertFalse(self.store.inbox("task"))

    def test_inbox_drain_bound_and_flush(self):
        job = self.start(blocked="1 2", AGENT_INBOX_MAX_TURNS="1")
        self.okay("send", "task", "--queue", "ONE")
        self.release(1)
        self.until(lambda: (self.work / "turn.2.started").exists())
        self.okay("send", "task", "--queue", "TWO")
        self.release(2)
        self.finish(job)
        self.assertEqual(self.store.read("task")["state"], "waiting")
        self.assertTrue(self.store.inbox("task"))
        self.okay("send", "--flush", "task", "--no-progress")
        self.assertFalse(self.store.inbox("task"))

    def test_pending_seen_stopped_and_clean_protection(self):
        self.seed(state="stopped")
        with Lock(self.store.path("task", ".inbox")):
            self.store.enqueue_locked("task", "ORPHAN")
        self.store.path("task", ".md").write_text("keep")
        self.assertEqual(self.cli("pending", "--strict").returncode, 3)
        self.assertIn("1 undelivered message(s)", self.okay("status", "task"))
        self.okay("clean")
        self.assertTrue(self.store.path("task", ".md").exists())
        self.okay("clean", "--all")
        self.assertFalse(self.store.path("task", ".md").exists())
        self.okay("clean", "--purge")
        self.assertFalse(self.store.path("task", ".meta").exists())

    def test_stop_owned_only_and_requires_owner(self):
        job = self.start()
        foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hidden_kwargs())
        try:
            self.store.update("foreign", state="running", pid=foreign.pid, dir=self.work.as_posix(), parent="someone-else")
            noowner = {k: v for k, v in self.env.items() if k not in ("AGENT_PARENT", "AGENT_ORCHESTRATOR_ID")}
            self.assertEqual(self.cli("stop", "--all-mine", env=noowner).returncode, 1)
            self.okay("stop", "--all-mine")
            self.finish(job, 130)
            self.assertEqual(self.store.read("foreign")["state"], "running")
            self.assertIsNone(foreign.poll(), "bulk stop must preserve foreign ownership")
        finally:
            foreign.kill()
            foreign.wait(timeout=5)

    def test_last_reads_final_marker_and_defuses_prompt_marker(self):
        self.seed()
        text = "first\n" + MARK + "\nLAST\n[agent-activity] tool x\n"
        atomic_write(self.store.path("task", ".log"), text)
        self.assertEqual(self.okay("last", "task"), "LAST\n")
        self.assertTrue(self.store.path("task", ".seen").exists())

    def test_long_log_memory_and_tail(self):
        self.seed()
        with self.store.path("task", ".log").open("wb") as log:
            log.write(b"x" * (11 * 1024 * 1024))
            log.write(("\n" + MARK + "\nFINAL\n").encode())
        import tracemalloc
        tracemalloc.start()
        self.assertEqual(last_output(self.store.path("task", ".log")), "FINAL\n")
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertLess(peak, 1048576)

    def test_question_detector_closing_window(self):
        for text in ("Which option?\nPROGRESS.task.md updated.", "Уточни имя файла", "Please confirm the directory."):
            self.assertTrue(looks_waiting(text))
        for text in ("???", "Done. Let me know if you need anything else.", "Documents which options the CLI supports."):
            self.assertFalse(looks_waiting(text))

    def test_metadata_validation_and_concurrent_atomic_updates(self):
        self.seed()
        with self.assertRaises(ValueError):
            self.store.update("task", bad="line\ninjected=oops")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda n: self.store.update("task", **{"field%s" % n: str(n)}), range(12)))
        self.assertEqual(sum(key.startswith("field") for key in self.store.read("task")), 12)

    def test_legacy_reads_core_and_core_reads_legacy_layout(self):
        bash = shutil.which("bash")
        if os.name == "nt":
            bash = "C:/Program Files/Git/bin/bash.exe"
        if not bash or not Path(bash).exists():
            self.skipTest("Bash unavailable for migration fixture")
        self.seed()
        old = subprocess.run([bash, (ROOT / "legacy/agent.sh").as_posix(), "last", "task"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=20, **hidden_kwargs())
        self.assertEqual(old.returncode, 0, old.stdout)
        self.assertEqual(old.stdout, "GOOD ANSWER\n")
        self.assertIn("session=ses_saved", self.store.path("task", ".meta").read_text())
        self.assertIn("ses_saved", self.okay("status", "task"))

    def test_live_legacy_run_is_stoppable_resumable_by_core(self):
        bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
        if not bash:
            self.skipTest("Bash migration fixture unavailable")
        env = dict(self.env, BASH_ENV=(ROOT / "tests/fixtures/control-provider.sh").as_posix(), FIXTURE_BLOCK_TURNS="1")
        job = subprocess.Popen([bash, (ROOT / "legacy/agent.sh").as_posix(), "run", "-e", "fixture", "-t", "task",
                                "-C", self.work.as_posix(), "--no-progress", "--no-terse", "LEGACY ORIGINAL"],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", **hidden_kwargs())
        self.jobs.append((job, "task"))
        self.until(lambda: (self.work / "turn.1.started").exists(), seconds=30)
        self.until(lambda: bool(self.store.session("task")), seconds=30)
        sid = self.store.session("task")
        self.assertIn("state=running", self.okay("status", "task"))
        block = self.okay("stop", "task")
        self.assertIn("STOPPED", block)
        self.assertIn("unknown (legacy task; no start snapshot)", block)
        job.communicate(timeout=10)
        self.okay("send", "task", "--no-progress", "CONTINUE")
        self.assertEqual(self.store.session("task"), sid)
        self.assertIn("CONTINUE", (self.work / "turn.2.prompt").read_text())

    def test_legacy_stop_notifies_native_owner(self):
        bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
        if not bash:
            self.skipTest("Bash migration fixture unavailable")
        job = self.start()
        old = subprocess.run([bash, (ROOT / "legacy/agent.sh").as_posix(), "stop", "task"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=20, **hidden_kwargs())
        self.assertEqual(old.returncode, 0, old.stdout)
        self.assertIn("STOPPED", self.finish(job, 130))

    def test_legacy_send_queues_to_native_owner_without_replacing_it(self):
        bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
        if not bash:
            self.skipTest("Bash migration fixture unavailable")
        job = self.start()
        # start() waits for provider_pid; the owner's own pid lands a moment later (race seen on CI Windows).
        self.until(lambda: self.store.read("task").get("pid"))
        owner = self.store.read("task")["pid"]
        old = subprocess.run([bash, (ROOT / "legacy/agent.sh").as_posix(), "send", "task", "--queue", "LEGACY QUEUE"],
                             env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                             timeout=20, **hidden_kwargs())
        self.assertEqual(old.returncode, 0, old.stdout)
        self.assertIn("queued", old.stdout)
        self.assertEqual(self.store.read("task")["pid"], owner)
        self.release(1)
        self.finish(job)
        self.assertIn("LEGACY QUEUE", (self.work / "turn.2.prompt").read_text())

    def test_orphan_live_provider_detected_and_stopped(self):
        from neoxider_agents.process import spawn
        prompt = self.base / "prompt.txt"
        prompt.write_text("", encoding="utf-8")
        tree = spawn([sys.executable, "-c", "import time; time.sleep(60)"], prompt, str(self.work), self.env)
        try:
            self.seed(state="running")
            self.store.update("task", core_version=2, pid=99999999, pid_start="missing", provider_pid=tree.pid,
                              provider_start=tree.stamp, job_name=tree.job_name)
            self.assertIn("orphaned provider alive", self.okay("status", "task"))
            _, identifier, argv = self.live_followup()
            guarded = self.cli(*argv, env=dict(self.env, AGENT_LIVE_FOLLOWUP="1"))
            self.assertEqual(guarded.returncode, 3, guarded.stdout)
            self.assertIn("is orphaned; --if-running sent nothing", guarded.stdout)
            self.assertTrue(pid_alive(tree.pid))
            self.assertIsNone(self.store.receipt("task", identifier))
            self.assertFalse((self.work / "turn.1.started").exists())
            self.okay("stop", "task")
            self.until(lambda: not pid_alive(tree.pid))
            self.assertIn("STOPPED", self.okay("result", "task"))
        finally:
            tree.close()
            tree.process.communicate(timeout=5)

    def test_large_answer_last_streams_without_truncation(self):
        self.seed()
        answer = "привет" * 250000 + "\n"
        atomic_write(self.store.path("task", ".log"), MARK + "\n" + answer)
        self.assertEqual(self.okay("last", "task"), answer)

    def test_log_streams_last_step_long_lines_and_zero(self):
        self.seed()
        part = "========== [reply] fixture\n" + "я" * 600000 + "\n" + "z" * 150000 + "\nFINAL\n"
        full = "========== [run] old\nOLD\n" + part
        atomic_write(self.store.path("task", ".log"), full)
        self.assertEqual(self.okay("log", "task", "-l"), part)
        self.assertEqual(self.okay("log", "task", "-n", "3"), part.split("\n", 1)[1])
        self.assertEqual(self.okay("log", "task", "-n", "0"), full)

    def test_owner_lock_zero_fails_without_waiting(self):
        self.seed()
        path = self.store.path("task", ".owner")
        with Lock(path):
            started = time.monotonic()
            result = self.cli("send", "task", "BUSY")
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("lock timed out", result.stdout)
            # Include CLI startup and preflight, while staying below the regular
            # 30-second lock timeout if send stops using a zero-wait acquisition.
            self.assertLess(time.monotonic() - started, min(5 * TIMEOUT_MULTIPLIER, 15))

    def test_wait_honors_environment_defaults(self):
        from unittest.mock import patch
        from neoxider_agents.cli import dispatch
        env = dict(AGENT_WAIT_TIMEOUT="7", AGENT_WAIT_POLL="2")
        with patch.dict(os.environ, env), patch("neoxider_agents.views.wait", return_value=0) as waiting:
            self.assertEqual(dispatch("wait", {}, ["task"], self.store), 0)
            self.assertEqual(waiting.call_args.args[2:], (7, 2))

    def test_missing_cli_preflight_with_option_before_name_preserves_state(self):
        self.seed()
        before = self.store.read("task"), self.store.path("task", ".log").read_bytes()
        self.store.update("fixture", state="done", engine="fixture", dir=self.work.as_posix())
        result = self.cli("send", "-e", "fixture", "task", "FAIL", env=dict(self.env, FIXTURE_MISSING_CLI="1"))
        self.assertEqual(result.returncode, 1, result.stdout)
        after = self.store.read("task")
        self.assertIn("last_send_error", after)
        error = after.pop("last_send_error")
        self.assertIn("CLI not found", error)
        self.assertEqual(after, before[0])
        self.assertEqual(self.store.path("task", ".log").read_bytes(), before[1])
        self.assertFalse(self.store.inbox("task"))
        self.assertNotIn("last_send_error", self.store.read("fixture"))

    def test_fan_returns_only_after_owner_publication(self):
        env = dict(self.env, FIXTURE_BLOCK_TURNS="1", FIXTURE_START_DELAY="0.6")
        try:
            self.okay("fan", "-e", "fixture", "-t", "wave", "-C", self.work.as_posix(), "--no-progress", "ONE", env=env)
            self.assertEqual(self.store.read("wave-01").get("state"), "running")
            self.assertTrue(pid_alive(self.store.read("wave-01")["pid"]))
            self.assertEqual(self.cli("wait", "wave-01", "--timeout", "1", "--poll", "1").returncode, 2)
            self.until(lambda: (self.work / "turn.1.started").exists())
            self.release(1)
            self.okay("wait", "wave-01", "--poll", "1")
        finally:
            if self.store.read("wave-01"):
                self.cli("stop", "wave-01")

    def test_stop_during_retry_delay_reaches_launcher(self):
        (self.work / "fail-turn-1").touch()
        job = self.start(blocked="", FIXTURE_RETRY="1", AGENT_RETRIES="1", AGENT_RETRY_DELAY="30")
        self.until(lambda: "RETRY" in self.store.path("task", ".log").read_text(encoding="utf-8"))
        started = time.monotonic()
        self.okay("stop", "task")
        self.assertIn("STOPPED", self.finish(job, 130))
        # The bound proves the 30 s retry delay was interrupted, not a sub-2 s
        # wall-clock on a loaded box (CLI startup alone can exceed 2 s there).
        self.assertLess(time.monotonic() - started, min(10 * TIMEOUT_MULTIPLIER, 15))
        self.assertFalse((self.work / "turn.2.started").exists())

    def test_killed_tracked_fan_wait_stops_owned_tree(self):
        env = dict(self.env, FIXTURE_BLOCK_TURNS="1")
        self.okay("fan", "-e", "fixture", "-t", "wave", "-C", self.work.as_posix(), "--no-progress", "ONE", env=env)
        observer = None
        try:
            self.until(lambda: (self.work / "turn.1.started").exists())
            provider = self.store.read("wave-01")["provider_pid"]
            observer = subprocess.Popen([sys.executable, str(ROOT / "agent.py"), "wait", "wave-01", "--poll", "1", "--own"],
                                        env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **hidden_kwargs())
            self.until(lambda: self.store.read("wave-01").get("wait_pid") == str(observer.pid))
            observer.kill()
            observer.communicate(timeout=5)
            self.until(lambda: self.store.read("wave-01").get("state") == "stopped")
            self.assertFalse(pid_alive(provider))
            self.assertIn("launcher stopped", self.okay("result", "wave-01"))
        finally:
            if observer and observer.poll() is None:
                observer.kill()
                observer.communicate(timeout=5)
            self.cli("stop", "wave-01")

    def test_wait_on_stopped_task_reports_block_and_exit_130(self):
        job = self.start()
        self.okay("stop", "task")
        self.finish(job, 130)
        result = self.cli("wait", "task")
        self.assertEqual(result.returncode, 130, result.stdout)
        self.assertIn("STOPPED", result.stdout)
        self.assertIn("WAIT_DONE tasks=1 rc=130", result.stdout)

    def test_run_stdout_keeps_session_and_output_marker(self):
        output = self.okay("run", "-e", "fixture", "-t", "task", "-C", self.work.as_posix(), "--no-progress", "--no-terse", "ROUNDTRIP")
        self.assertIn("session id: ", output)
        self.assertIn(MARK + "\nANSWER: ROUNDTRIP\n", output)
        self.assertEqual(self.okay("last", "task"), "ANSWER: ROUNDTRIP\n")

    def test_provider_error_tag_on_fast_zero_exit_still_limited(self):
        env = dict(self.env, FIXTURE_PROVIDER_ERROR="1")
        result = self.cli("run", "-e", "fixture", "-t", "task", "-C", self.work.as_posix(), "--no-progress", "ORIGINAL", env=env)
        self.assertEqual(result.returncode, 126, result.stdout)
        self.assertIn("STOPPED", result.stdout)
        self.assertEqual(self.store.read("task")["state"], "limited")


if __name__ == "__main__":
    unittest.main()
