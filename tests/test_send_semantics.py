"""C3 send semantics (M1/M2/M3, B3core, B5, B6, B7, B8, B9) with deterministic fixtures."""
import contextlib
import io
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

ROOT = Path(os.environ.get("AGENT_CORE_TEST_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT))
from neoxider_agents.state import Store, Lock, MARK, atomic_write
from neoxider_agents.process import hidden_kwargs, pid_alive, pid_stamp
from neoxider_agents import lifecycle

TIMEOUT_MULTIPLIER = int(os.environ.get("AGENT_TEST_TIMEOUT_MULTIPLIER", "1"))

NOINTERRUPT_PROVIDER = '''import os
import sys
from neoxider_agents.providers import BaseProvider


class Provider(BaseProvider):
    engine = "nointerrupt"
    supports_interrupt = False
    supports_steer = False

    def command(self, model, effort, cwd, session="", chat_only=False):
        return [sys.executable, os.environ["FIXTURE_SCRIPT"],
                session or "ses_fixture_" + str(os.getpid())], {}
'''

SLOW_PROVIDER = '''import os
import sys
from pathlib import Path
from neoxider_agents.providers import BaseProvider


class Provider(BaseProvider):
    engine = "slow"
    supports_steer = False

    def command(self, model, effort, cwd, session="", chat_only=False):
        wrapper = str(Path(__file__).with_name("wrapper.py"))
        return [sys.executable, wrapper,
                session or "ses_fixture_" + str(os.getpid())], {}
'''

SLOW_WRAPPER = '''import os
import runpy
import sys
import time

time.sleep(float(os.environ.get("FIXTURE_SESSION_DELAY", "0")))
sys.argv = [os.environ["FIXTURE_SCRIPT"]] + sys.argv[1:]
runpy.run_path(os.environ["FIXTURE_SCRIPT"], run_name="__main__")
'''


class SendSemanticsTests(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "agents-send-semantics"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="send-", dir=str(base))
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.store = Store(self.base / "logs")
        fixtures = (ROOT / "tests/fixtures/providers").as_posix()
        self.env = dict(os.environ, AGENT_CLI_LOGS=self.store.root.as_posix(),
                        AGENT_PROVIDER_DIR=fixtures,
                        FIXTURE_SCRIPT=(ROOT / "tests/fixtures/core-provider.py").as_posix(),
                        AGENT_PARENT="send-tests", AGENT_ORCHESTRATOR_ID="send-tests",
                        AGENT_RETRIES="0", AGENT_TIMEOUT_SEC="90", AGENT_SILENCE_SEC="0")
        self.providers = self.base / "providers-test"
        for engine, source in (("nointerrupt", NOINTERRUPT_PROVIDER), ("slow", SLOW_PROVIDER)):
            folder = self.providers / engine
            folder.mkdir(parents=True)
            (folder / "provider.py").write_text(source, encoding="utf-8")
        (self.providers / "slow" / "wrapper.py").write_text(SLOW_WRAPPER, encoding="utf-8")
        self.test_env = dict(self.env, AGENT_PROVIDER_DIR=self.providers.as_posix())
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
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def cli(self, *argv, env=None):
        try:
            return subprocess.run([sys.executable, str(ROOT / "agent.py"), *argv], cwd=str(ROOT),
                                  env=env or self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  encoding="utf-8", errors="replace", timeout=20 * TIMEOUT_MULTIPLIER,
                                  **hidden_kwargs())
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

    def start(self, engine="fixture", blocked="1", env=None, wait_ready=True):
        job_env = dict(env or self.env, FIXTURE_BLOCK_TURNS=blocked)
        job = subprocess.Popen([sys.executable, str(ROOT / "agent.py"), "run", "-e", engine, "-t", "task",
                                "-C", self.work.as_posix(), "--no-progress", "--no-terse", "ORIGINAL"],
                               cwd=str(ROOT), env=job_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               encoding="utf-8", errors="replace", **hidden_kwargs())
        self.jobs.append((job, "task"))
        if wait_ready:
            self.until(lambda: (self.work / "turn.1.started").exists())
            self.until(lambda: self.store.read("task").get("provider_pid") and self.store.session("task"))
        else:
            self.until(lambda: self.store.read("task").get("state") == "running"
                       and not self.store.read("task").get("session"))
        return job

    def release(self, turn):
        (self.work / ("turn.%s.release" % turn)).touch()

    def finish(self, job, code=0):
        try:
            answer = job.communicate(timeout=12 * TIMEOUT_MULTIPLIER)[0]
        except subprocess.TimeoutExpired:
            self.fail("launcher did not settle")
        self.assertEqual(job.returncode, code, answer)
        return answer

    def seed(self, state="done", session="ses_saved", engine="fixture"):
        self.store.update("task", engine=engine, session=session, state=state, exit=0,
                          dir=self.work.as_posix(), parent="send-tests")
        atomic_write(self.store.path("task", ".log"), MARK + "\nGOOD ANSWER\n")

    def dead_pid(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **hidden_kwargs())
        stamp = pid_stamp(sleeper.pid)
        sleeper.kill()
        sleeper.wait(timeout=10)
        return sleeper.pid, stamp

    # M1: no-interrupt engine queues by default; --interrupt forces an error.
    def test_default_send_queues_for_no_interrupt_engine_and_interrupt_forces(self):
        job = self.start(engine="nointerrupt", env=self.test_env)
        forced = self.cli("send", "task", "--interrupt", "FORCED", env=self.test_env)
        self.assertEqual(forced.returncode, 1, forced.stdout)
        self.assertIn("cannot interrupt", forced.stdout)
        self.assertFalse(self.store.inbox("task"))
        out = self.okay("send", "task", "FOLLOW", env=self.test_env)
        self.assertIn("queued (#1) task=task delivers when the current turn ends", out)
        self.assertEqual(len(self.store.inbox("task")), 1)
        self.assertFalse((self.work / "turns").exists() and
                         len((self.work / "turns").read_text().splitlines()) > 1)
        self.release(1)
        self.finish(job)
        self.assertIn("FOLLOW", (self.work / "delivered").read_text(encoding="utf-8"))
        self.assertFalse(self.store.inbox("task"))

    # M2: session id not known yet -> queue fallback, then drain at turn end.
    def test_send_before_session_id_queues(self):
        env = dict(self.test_env, FIXTURE_SESSION_DELAY="2")
        job = self.start(engine="slow", env=env, wait_ready=False)
        out = self.okay("send", "task", "EARLY", env=env)
        self.assertIn("delivers when the current turn ends", out)
        self.assertEqual(len(self.store.inbox("task")), 1)
        self.until(lambda: (self.work / "turn.1.started").exists())
        self.release(1)
        self.finish(job)
        self.assertIn("EARLY", (self.work / "delivered").read_text(encoding="utf-8"))
        self.assertFalse(self.store.inbox("task"))

    # B6: send to an orphaned task kills the orphaned provider tree first.
    def test_send_to_orphaned_task_kills_provider_tree(self):
        provider = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **hidden_kwargs())
        owner_pid, owner_stamp = self.dead_pid()
        self.addCleanup(lambda: provider.poll() is None and (provider.kill(), provider.wait(timeout=5)))
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=owner_pid, pid_start=owner_stamp,
                          provider_pid=provider.pid, provider_start=pid_stamp(provider.pid),
                          generation="gen-old", activity_epoch=time.time())
        atomic_write(self.store.path("task", ".log"), MARK + "\nGOOD ANSWER\n")
        self.okay("send", "task", "ORPHELLO")
        try:
            provider.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("orphaned provider tree was not killed before resume")
        self.assertIsNotNone(provider.poll())
        self.assertIn("ORPHELLO", (self.work / "delivered").read_text(encoding="utf-8"))
        self.assertFalse(self.store.inbox("task"))

    # B7: enqueued + interrupt requested is success even without owner confirmation.
    def test_send_now_success_without_interrupt_confirmation(self):
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=os.getpid(), pid_start=pid_stamp(os.getpid()),
                          generation="gen1", activity_epoch=time.time())
        env = {"AGENT_PROVIDER_DIR": (ROOT / "tests/fixtures/providers").as_posix(),
               "FIXTURE_SCRIPT": (ROOT / "tests/fixtures/core-provider.py").as_posix()}
        out = io.StringIO()
        with patch.dict(os.environ, env), patch.object(lifecycle, "await_interrupt", return_value=False):
            with contextlib.redirect_stdout(out):
                result = lifecycle.send(self.store, "task", "HELLO", {"--now": True})
        self.assertEqual(result, 0)
        self.assertIn("resuming (#1) task=task", out.getvalue())
        self.assertEqual(len(self.store.inbox("task")), 1)

    # B8: stop waits for a live owner; it forces the record only after the owner dies.
    def test_stop_waits_for_live_owner_then_forces_after_death(self):
        owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **hidden_kwargs())
        self.addCleanup(lambda: owner.poll() is None and (owner.kill(), owner.wait(timeout=5)))
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=owner.pid, pid_start=pid_stamp(owner.pid),
                          generation="gen1", activity_epoch=time.time())
        outcome = {}

        def run_stop():
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    outcome["code"] = lifecycle.stop(self.store, "task")
                except Exception as error:  # surfaced by the assertion below
                    outcome["error"] = error

        thread = threading.Thread(target=run_stop, daemon=True)
        thread.start()
        time.sleep(6 * TIMEOUT_MULTIPLIER)  # beyond the old fixed 5 s force deadline
        self.assertTrue(thread.is_alive(), "stop forced its own record while the owner was alive")
        self.assertEqual(self.store.read("task").get("state"), "running")
        owner.kill()
        owner.wait(timeout=10)
        thread.join(timeout=15 * TIMEOUT_MULTIPLIER)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome.get("code"), 0)
        self.assertEqual(self.store.read("task").get("state"), "stopped")

    # B9: re-running an existing name with a pending inbox refuses with a one-line fix.
    def test_rerun_with_pending_inbox_refuses(self):
        self.seed()
        with Lock(self.store.path("task", ".inbox")):
            self.store.enqueue_locked("task", "ORPHAN")
        before = self.store.path("task", ".log").read_bytes()
        result = self.cli("run", "-e", "fixture", "-t", "task", "-C", self.work.as_posix(), "NEW")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("undelivered inbox", result.stdout)
        self.assertIn("send --flush task", result.stdout)
        self.assertEqual(len(self.store.inbox("task")), 1)
        self.assertEqual(self.store.path("task", ".log").read_bytes(), before)
        self.assertFalse((self.work / "turns").exists())

    # B5: a failed send records last_send_error only (no empty last_send_error_id).
    def test_missing_cli_preflight_preserves_state_without_empty_id(self):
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
        self.assertNotIn("last_send_error_id", after)
        self.assertEqual(self.store.path("task", ".log").read_bytes(), before[1])
        self.assertFalse(self.store.inbox("task"))
        self.assertNotIn("last_send_error", self.store.read("fixture"))

    def _age_meta(self, name, seconds=300):
        """Backdate .meta/.live.json so the N10a freshness guard lets reconcile run."""
        stamp = time.time() - seconds
        for suffix in (".meta", ".live.json"):
            path = self.store.path(name, suffix)
            if path.exists():
                os.utime(path, (stamp, stamp))

    # B3 core: dead core owner is reconciled persistently, exactly once.
    def test_effective_persists_dead_owner_reconcile_once(self):
        pid, stamp = self.dead_pid()
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=pid, pid_start=stamp, provider_pid="")
        self._age_meta("task")
        self.assertEqual(lifecycle.effective(self.store, "task"), "stopped")
        meta = self.store.read("task")
        self.assertEqual(meta.get("state"), "stopped")
        self.assertEqual(meta.get("reason"), "launcher died")
        raw = self.store.path("task", ".meta").read_bytes()
        self.assertEqual(lifecycle.effective(self.store, "task"), "stopped")
        self.assertEqual(self.store.path("task", ".meta").read_bytes(), raw)
        self.store.update("legacy", state="running", pid=pid, pid_start=stamp, provider_pid="")
        self.assertEqual(lifecycle.effective(self.store, "legacy"), "stalled")
        self.assertEqual(self.store.read("legacy").get("state"), "running")

    # M3 r3 (helper): only never-attempted (queued, attempts==0) messages earn the
    # automatic retry. Attempted-but-unconfirmed (unknown/attempting) stay manual.
    def test_auto_retry_paths_only_never_attempted(self):
        self.store.update("task", state="error", generation="gen1", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix())
        with Lock(self.store.path("task", ".inbox")):
            self.store.enqueue_locked("task", "FRESH")
            self.store.enqueue_locked("task", "FAILED_ONCE")
            self.store.enqueue_locked("task", "IN_FLIGHT")
            files = self.store.inbox("task")
            self.store.begin_delivery_locked("task", files[1:2], "gen1")
            self.store.finish_delivery_locked("task", files[1:2], "gen1", delivered=False, outcome="failed")
            self.store.begin_delivery_locked("task", files[2:], "gen1")
            paths = lifecycle._auto_retry_paths(self.store, "task")
        self.assertEqual([int(path.stem) for path in paths], [1])
        self.assertEqual(len(self.store.inbox("task")), 3)

    # M3 r3 (drain): a never-attempted queued message is delivered at the next drain.
    def test_never_attempted_message_retried_at_next_drain(self):
        job = self.start()
        self.okay("send", "task", "--queue", "FRESHME")
        self.assertEqual(len(self.store.inbox("task")), 1)
        self.release(1)
        self.until(lambda: (self.work / "turn.2.prompt").exists())
        self.assertIn("FRESHME", (self.work / "turn.2.prompt").read_text(encoding="utf-8"))
        self.finish(job)
        self.assertFalse(self.store.inbox("task"))

    # M3 r3 (safety): an interrupted attempt (unknown delivery) is NOT auto-retried;
    # it stays in the inbox for explicit send --flush / restart (at-most-once).
    def test_interrupted_attempt_not_auto_retried(self):
        job = self.start()
        self.okay("send", "task", "--queue", "HELDME")
        files = self.store.inbox("task")
        self.assertEqual(len(files), 1)
        generation = self.store.read("task").get("generation")
        self.store.begin_delivery("task", files, generation)
        self.store.finish_delivery("task", files, generation, delivered=False, outcome="interrupted (test)")
        record = self.store.receipt("task", 1)
        self.assertEqual(record.get("delivery_status"), "unknown")
        self.assertEqual(record.get("attempts"), 1)
        self.release(1)
        answer = self.finish(job)
        self.assertTrue((self.work / "turn.2.prompt").exists() is False or
                        "HELDME" not in (self.work / "turn.2.prompt").read_text(encoding="utf-8"), answer)
        self.assertEqual(len(self.store.inbox("task")), 1)
        self.assertEqual(self.store.receipt("task", 1)["delivery_status"], "unknown")

    # supports_steer: every descriptor declares it (default false); owned providers expose it.
    def test_supports_steer_descriptors(self):
        from neoxider_agents.providers import get_provider, provider_info
        info = provider_info(ROOT / "providers")
        self.assertEqual(set(info), {"claude", "codex", "devin", "gemini", "glm", "junie", "kimi", "opencode"})
        steering = set()  # round 4 (AUDIT_R2 N8/N9): steering is opt-in (AGENT_STEER=1), all descriptors false by default
        for engine, descriptor in info.items():
            self.assertIs(descriptor.get("supports_steer"), engine in steering, engine)
        for engine in ("junie", "gemini", "opencode"):
            self.assertIs(getattr(get_provider(engine), "supports_steer", None), False, engine)


    # C7 r2: admission slot is a guarded no-op while PERF admission.py is absent,
    # and delegates with the real meta once present.
    def test_admission_slot_guard(self):
        self.store.update("task", state="running")
        if lifecycle.admission is None:
            with lifecycle._admission_slot(self.store, "task"):
                pass  # must not raise pre-merge
        calls = []

        @contextlib.contextmanager
        def fake_slot(store, name, meta=None):
            calls.append((name, meta))
            yield

        fake = type("FakeAdmission", (), {"slot": staticmethod(fake_slot)})()
        with patch.object(lifecycle, "admission", fake):
            with lifecycle._admission_slot(self.store, "task"):
                pass
        self.assertEqual(calls, [("task", self.store.read("task"))])

    # C7 r2: terminal meta carries changed_count, never the unbounded changed_names line.
    def test_terminal_meta_changed_count_only(self):
        job = self.start(blocked="1")
        self.release(1)
        self.finish(job)
        meta = self.store.read("task")
        self.assertIn("changed_count", meta)
        # lifecycle's terminal_event no longer carries changed_names (reporting.py,
        # PERF-owned, still writes the legacy meta field until PERF merges).
        intent = json.loads(meta["terminal_intent"])
        self.assertNotIn("changed_names", intent["data"])

    # C7 r2: dialog kwargs adapt to the Turn signature; lifecycle turn_end is the
    # fallback writer only when AGENT_DIALOG_TURN_END=0 and dialog.py exists.
    def test_dialog_kwargs_and_turn_end_fallback(self):
        class TurnNew:
            def __init__(self, *args, dialog_source=None, dialog_sequence=None):
                pass

        class TurnOld:
            def __init__(self, *args):
                pass

        with patch.object(lifecycle, "Turn", TurnNew):
            self.assertEqual(lifecycle._dialog_kwargs(True, [Path("x/3")]),
                             {"dialog_source": "send", "dialog_sequence": 3})
            self.assertEqual(lifecycle._dialog_kwargs(False, []),
                             {"dialog_source": "run", "dialog_sequence": None})
        with patch.object(lifecycle, "Turn", TurnOld):
            self.assertEqual(lifecycle._dialog_kwargs(True, [Path("x/3")]), {})

        import types
        calls = []

        class FakeJournal:
            def __init__(self, store, name):
                pass

            def turn_end(self, state, code, reason):
                calls.append((state, code, reason))

        module = types.ModuleType("neoxider_agents.dialog")
        module.DialogJournal = FakeJournal
        with patch.dict(sys.modules, {"neoxider_agents.dialog": module}):
            with patch.dict(os.environ, {"AGENT_DIALOG_TURN_END": "1"}):
                lifecycle._dialog_turn_end(self.store, "task", "done", 0, "")
            self.assertEqual(calls, [])
            with patch.dict(os.environ, {"AGENT_DIALOG_TURN_END": "0"}):
                lifecycle._dialog_turn_end(self.store, "task", "done", 0, "ok")
            self.assertEqual(calls, [("done", 0, "ok")])

    # C3 r2 steer: gating helper (live turn + descriptor + opt-out).
    def test_steer_wanted_gating(self):
        # The sender steers only into a turn the owner started with an open stream-json stdin.
        provider = type("P", (), {"engine": "fixture", "supports_steer": True})()
        channel = {"steer_channel": "1"}
        self.assertTrue(lifecycle._steer_wanted(provider, "running", channel))
        self.assertFalse(lifecycle._steer_wanted(provider, "running", {}))
        self.assertFalse(lifecycle._steer_wanted(provider, "running"))
        self.assertFalse(lifecycle._steer_wanted(provider, "idle", channel))
        with patch.dict(os.environ, {"AGENT_NO_STEER": "1"}):
            self.assertFalse(lifecycle._steer_wanted(provider, "running", channel))
        provider.supports_steer = False
        self.assertFalse(lifecycle._steer_wanted(provider, "running", channel))

    def _seed_running(self):
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=os.getpid(), pid_start=pid_stamp(os.getpid()),
                          generation="gen1", activity_epoch=time.time())

    def _send_env(self):
        return {"AGENT_PROVIDER_DIR": (ROOT / "tests/fixtures/providers").as_posix(),
                "FIXTURE_SCRIPT": (ROOT / "tests/fixtures/core-provider.py").as_posix(),
                "AGENT_PROVIDER_DIR2": ""}

    # C3 r2 steer: line appended after enqueue; fake owner consumes (dialog user
    # record, as PERF runtime writes) -> steered success, receipt delivered, no interrupt.
    def test_send_steers_to_live_owner(self):
        self._seed_running()
        env = self._send_env()
        env.pop("AGENT_PROVIDER_DIR2")

        def fake_owner():
            path = self.store.path("task", ".steer.jsonl")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if path.is_file() and path.read_text(encoding="utf-8").strip():
                    break
                time.sleep(0.02)
            request = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[0])
            # Simulate PERF Turn.steer(): stdin write succeeded, journal the user line.
            record = {"seq": 1, "at": time.time(), "turn": 0, "kind": "user",
                      "text": request["text"], "source": "send", "sequence": request["sequence"]}
            atomic_write(self.store.path("task", ".dialog.jsonl"), json.dumps(record) + "\n")

        owner = threading.Thread(target=fake_owner, daemon=True)
        out = io.StringIO()
        with patch.dict(os.environ, env), patch.object(lifecycle, "_steer_wanted", return_value=True):
            owner.start()
            with contextlib.redirect_stdout(out):
                result = lifecycle.send(self.store, "task", "STEERME", {})
        owner.join(timeout=10)
        self.assertEqual(result, 0)
        self.assertIn("steered (#1) task=task", out.getvalue())
        self.assertNotIn("resuming", out.getvalue())
        self.assertEqual(self.store.receipt("task", 1)["delivery_status"], "delivered")
        self.assertFalse(self.store.read("task").get("interrupt_requested"))

    # C3 r2 steer fallback: unconsumed line within ~2s -> interrupt path, message retained.
    def test_send_steer_unconsumed_falls_back_to_interrupt(self):
        self._seed_running()
        env = self._send_env()
        env.pop("AGENT_PROVIDER_DIR2")
        out = io.StringIO()
        with patch.dict(os.environ, env), patch.object(lifecycle, "_steer_wanted", return_value=True), \
                patch.object(lifecycle, "await_interrupt", return_value=False):
            with contextlib.redirect_stdout(out):
                result = lifecycle.send(self.store, "task", "STEERME", {})
        self.assertEqual(result, 0)
        self.assertIn("resuming (#1) task=task", out.getvalue())
        # N1: sender removes its steer line on fallback (interrupt path delivers via inbox).
        self.assertFalse(self.store.path("task", ".steer.jsonl").exists())
        self.assertEqual(len(self.store.inbox("task")), 1)
        self.assertEqual(self.store.receipt("task", 1)["delivery_status"], "pending")


    # N5: stop() bounds the wait for a live-but-nonpolling owner, then kills the
    # provider tree and the owner and records the stop exactly once.
    def test_stop_bounded_force_kills_live_nonpolling_owner(self):
        owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **hidden_kwargs())
        provider = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **hidden_kwargs())
        for proc in (owner, provider):
            self.addCleanup(lambda p=proc: p.poll() is None and (p.kill(), p.wait(timeout=5)))
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=owner.pid, pid_start=pid_stamp(owner.pid),
                          provider_pid=provider.pid, provider_start=pid_stamp(provider.pid),
                          generation="gen1", activity_epoch=time.time())
        started = time.monotonic()
        with patch.dict(os.environ, {"AGENT_STOP_WAIT_SEC": "1"}), contextlib.redirect_stdout(io.StringIO()):
            code = lifecycle.stop(self.store, "task")
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0)
        self.assertLess(elapsed, 20)
        for proc in (owner, provider):
            proc.wait(timeout=10)
            self.assertIsNotNone(proc.poll())
        meta = self.store.read("task")
        self.assertEqual(meta.get("state"), "stopped")
        history = self.store.path("task", ".history.jsonl")
        stop_rows = [line for line in history.read_text(encoding="utf-8").splitlines() if '"stop"' in line] \
            if history.exists() else []
        self.assertEqual(len(stop_rows), 1, stop_rows)

    # N14: stop() on an admission-queued task stops it (no live turn to poll control).
    def test_stop_queued_task_stops_it(self):
        owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **hidden_kwargs())
        self.addCleanup(lambda: owner.poll() is None and (owner.kill(), owner.wait(timeout=5)))
        self.store.update("task", state="queued", core_version="2", engine="fixture", session="",
                          dir=self.work.as_posix(), pid=owner.pid, pid_start=pid_stamp(owner.pid),
                          generation="gen1", activity_epoch=time.time())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = lifecycle.stop(self.store, "task")
        self.assertEqual(code, 0)
        self.assertNotIn("already queued", out.getvalue())
        owner.wait(timeout=10)
        self.assertIsNotNone(owner.poll())
        self.assertEqual(self.store.read("task").get("state"), "stopped")

    # N10a: reconcile never persists stopped while meta/live were written recently;
    # once stale, the same dead owner reconciles exactly as before.
    def test_reconcile_skips_recently_written_meta(self):
        pid, stamp = self.dead_pid()
        self.store.update("task", state="running", core_version="2", engine="fixture", session="ses_saved",
                          dir=self.work.as_posix(), pid=pid, pid_start=stamp, provider_pid="")
        self.assertEqual(lifecycle.effective(self.store, "task"), "stopped")  # computed, not persisted
        self.assertEqual(self.store.read("task").get("state"), "running")
        self._age_meta("task")
        self.assertEqual(lifecycle.effective(self.store, "task"), "stopped")
        self.assertEqual(self.store.read("task").get("state"), "stopped")
        self.assertEqual(self.store.read("task").get("reason"), "launcher died")

    # N10c: a live owner that sees its own persisted "launcher died" reconcile
    # rewrites state=running and continues; a genuine stop still applies.
    def test_owner_rewrites_running_on_launcher_died_reconcile(self):
        from neoxider_agents.runtime import Turn
        self.store.update("task", state="stopped", reason="launcher died", generation="gen1")
        turn = Turn.__new__(Turn)
        turn.store, turn.name = self.store, "task"
        turn.action, turn.reason, turn.by = None, "", ""
        turn.apply_control_locked(self.store.read("task"))
        self.assertIsNone(turn.action)
        self.assertEqual(self.store.read("task").get("state"), "running")
        self.store.update("task", state="stopped", reason="stopped by orchestrator", stopped_by="gui")
        turn.apply_control_locked(self.store.read("task"))
        self.assertEqual(turn.action, "stop")

    # N10b: pid_alive treats OpenProcess access-denied (error 5) as alive,
    # while a missing process (error 87) stays dead. (Windows only.)
    def test_pid_alive_access_denied_is_alive(self):
        if os.name != "nt":
            self.skipTest("windows pid_alive")
        import ctypes
        from neoxider_agents import windows
        with patch.object(windows, "OpenProcess", return_value=None), \
                patch.object(ctypes, "get_last_error", return_value=5):
            self.assertTrue(windows.pid_alive(424242))
        with patch.object(windows, "OpenProcess", return_value=None), \
                patch.object(ctypes, "get_last_error", return_value=87):
            self.assertFalse(windows.pid_alive(424242))


if __name__ == "__main__":
    unittest.main()
