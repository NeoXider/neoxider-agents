"""Wave-2 steering: claude/glm stream-json stdin held open, no turn kill."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents.dialog import DialogJournal
from neoxider_agents.logs import TailWriter
from neoxider_agents.output import OutputFilter
from neoxider_agents.providers import get_provider
from neoxider_agents.runtime import Turn
from neoxider_agents.state import Store
from activity import close_activity_writers

FAKE = r'''
import json, os, sys
log = os.environ["FAKE_STEER_LOG"]
def record(text):
    with open(log, "a", encoding="utf-8") as out:
        out.write(text + "\n"); out.flush()
record("PID %d" % os.getpid())
if "--input-format" in sys.argv:
    record("ARGV " + json.dumps(sys.argv[1:]))
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        record("LINE " + line)
        try:
            event = json.loads(line)
            text = event["message"]["content"][0]["text"]
        except Exception:
            text = "?"
        print(json.dumps({"type": "assistant", "message": {"role": "assistant",
            "content": [{"type": "text", "text": "ECHO:" + text}]}}), flush=True)
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
            "result": "ECHO:" + text, "session_id": "fake-session"}), flush=True)
else:
    data = sys.stdin.read()
    record("ARGV " + json.dumps(sys.argv[1:]))
    record("STDIN " + data)
    print("ONESHOT ANSWER", flush=True)
'''


class FakeClaude:
    engine = "claude"
    supports_steer = True

    def __init__(self, script):
        self.script = script

    def command(self, model, effort, cwd, session="", chat_only=False, steer=False):
        args = [sys.executable, self.script]
        if steer:
            args += ["--input-format", "stream-json", "--output-format", "stream-json",
                     "--include-partial-messages"]
        return args, {}


class SteeringCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="steer-")
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(close_activity_writers)
        self.folder = Path(self.temp.name)
        self.store = Store(self.folder / "logs")
        self.work = self.folder / "work"
        self.work.mkdir()
        self.store.update("task", engine="claude", dir=str(self.work), state="running")
        self.script = self.folder / "fake_claude.py"
        self.script.write_text(FAKE, encoding="utf-8")
        self.log = self.folder / "fake.log"

    def log_lines(self):
        try:
            return self.log.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    def wait_lines(self, count, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.log_lines()) >= count:
                return True
            time.sleep(0.02)
        return False

    def records(self):
        return DialogJournal(self.store, "task").records()

    def run_turn(self, prompt, drive, extra_env=None):
        turn = Turn(self.store, "task", FakeClaude(str(self.script)), "model", "",
                    str(self.work), "", prompt)
        errors = []

        def driver():
            try:
                drive(turn)
            except Exception as error:  # surfaced by assertions on log/records
                errors.append(error)

        thread = threading.Thread(target=driver, daemon=True)
        thread.start()
        env = {"FAKE_STEER_LOG": str(self.log), "AGENT_STEER_CLOSE_GRACE_SEC": "30",
               "AGENT_STEER": "1"}
        env.update(extra_env or {})
        with mock.patch.dict(os.environ, env):
            code, filt, action, reason, by = turn.run()
        thread.join(timeout=5)
        self.assertEqual(errors, [])
        return turn, code

    def pid_headers(self):
        return [line for line in self.log_lines() if line.startswith("PID ")]

    def wait_send_record(self, sequence, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(r["kind"] == "user" and r.get("sequence") == sequence for r in self.records()):
                return True
            time.sleep(0.02)
        return False


class SteerTests(SteeringCase):
    def test_steer_mid_turn_same_process(self):
        steered = []

        def drive(turn):
            # PID, ARGV, LINE(first) -> steer; then finish once the second
            # result finalized the steered dialog record.
            self.assertTrue(self.wait_lines(3))
            steered.append(turn.steer("second-prompt", sequence=5))
            self.assertTrue(self.wait_send_record(5))
            turn.finish_steer()

        turn, code = self.run_turn("first-prompt", drive)
        self.assertEqual(code, 0)
        self.assertEqual(steered, [True])
        headers = self.pid_headers()
        self.assertEqual(len(headers), 1, headers)  # one process handled both lines
        self.assertEqual(int(headers[0].split()[1]), turn.tree.pid)

        lines = [json.loads(line[5:]) for line in self.log_lines() if line.startswith("LINE ")]
        self.assertEqual(lines[0], {"type": "user", "message": {"role": "user",
            "content": [{"type": "text", "text": "first-prompt"}]}})
        self.assertEqual(lines[1]["message"]["content"][0]["text"], "second-prompt")
        argv_line = [line for line in self.log_lines() if line.startswith("ARGV ")][0]
        self.assertIn('"--input-format", "stream-json"', argv_line)

        records = self.records()
        kinds = [r["kind"] for r in records]
        self.assertEqual(kinds, ["user", "assistant", "user", "assistant", "turn_end"])
        self.assertEqual(records[0]["source"], "run")
        self.assertEqual((records[2]["source"], records[2].get("sequence"), records[2]["turn"]),
                         ("send", 5, 0))
        self.assertEqual(records[1]["text"], "ECHO:first-prompt")
        self.assertEqual(records[3]["text"], "ECHO:second-prompt")
        self.assertTrue(records[3]["final"])
        # no turn_end between the two user records (single live turn)
        first_end = kinds.index("turn_end")
        self.assertGreater(first_end, 2)
        self.assertFalse(turn.steer("too late"))

    def test_steer_queue_file_drained_by_control_loop(self):
        def drive(turn):
            self.assertTrue(self.wait_lines(3))

            def append_line():
                with self.store.path("task", ".steer.jsonl").open("a", encoding="utf-8") as out:
                    out.write(json.dumps({"text": "queued-second", "sequence": 9}) + "\n")

            append_line()
            self.assertTrue(self.wait_send_record(9))
            turn.finish_steer()

        turn, code = self.run_turn("first-prompt", drive)
        self.assertEqual(code, 0)
        users = [r for r in self.records() if r["kind"] == "user"]
        self.assertEqual([(u["text"], u["source"], u.get("sequence")) for u in users],
                         [("first-prompt", "run", None), ("queued-second", "send", 9)])
        self.assertFalse(self.store.path("task", ".steer.jsonl").exists())  # renamed+drained+deleted

        # Second turn must NOT replay the consumed queue line.
        before = len(self.log_lines())

        def drive2(turn2):
            self.assertTrue(self.wait_lines(before + 3))
            time.sleep(0.6)  # several drain polls: nothing more may arrive
            turn2.finish_steer()

        self.run_turn("again-prompt", drive2)
        users = [r for r in self.records() if r["kind"] == "user"]
        self.assertEqual([u["text"] for u in users],
                         ["first-prompt", "queued-second", "again-prompt"])
        echoes = [line for line in self.log_lines() if "queued-second" in line]
        self.assertEqual(len([line for line in echoes if line.startswith("LINE ")]), 1)

    def test_no_steer_fallback_is_one_shot(self):
        def drive(turn):
            pass

        turn, code = self.run_turn("one-shot-prompt", drive, {"AGENT_NO_STEER": "1"})
        self.assertEqual(code, 0)
        lines = self.log_lines()
        argv_line = [line for line in lines if line.startswith("ARGV ")][0]
        self.assertNotIn("--input-format", argv_line)
        stdin_line = [line for line in lines if line.startswith("STDIN ")][0]
        self.assertIn("one-shot-prompt", stdin_line)
        self.assertNotIn('"type": "user"', stdin_line)
        self.assertFalse(turn.steer("late"))
        users = [r for r in self.records() if r["kind"] == "user"]
        self.assertEqual([(u["text"], u["source"]) for u in users], [("one-shot-prompt", "run")])


class FinalizeTests(SteeringCase):
    def _stub_turn(self):
        turn = Turn(self.store, "task", FakeClaude(str(self.script)), "model", "",
                    str(self.work), "", "prompt")
        process = mock.Mock()
        process.stdin = io.BytesIO()
        process.poll = lambda: None
        turn.tree = mock.Mock(process=process, pid=4242)
        turn._steer_enabled = True
        turn._stdin_open = True
        return turn

    def _result_line(self, turn, event):
        filt = OutputFilter("claude", "task", self.store.root)
        with TailWriter(self.store.path("task", ".log")) as log:
            turn._line(json.dumps(event) + "\n", log, filt)

    def test_finalize_only_at_successful_result(self):
        from neoxider_agents.logs import TailWriter
        from neoxider_agents.output import OutputFilter
        turn = self._stub_turn()
        self.assertTrue(turn.steer("later text", sequence=3))
        send_users = [r for r in self.records() if r["kind"] == "user" and r.get("sequence") == 3]
        self.assertEqual(send_users, [])  # pipe write alone finalizes nothing
        self._result_line(turn, {"type": "result", "subtype": "success", "result": "ok"})
        send_users = [r for r in self.records() if r["kind"] == "user" and r.get("sequence") == 3]
        self.assertEqual([(u["text"], u["source"]) for u in send_users], [("later text", "send")])

        self.assertTrue(turn.steer("failed text", sequence=4))
        self._result_line(turn, {"type": "result", "is_error": True, "result": "boom"})
        send_users = [r for r in self.records() if r["kind"] == "user" and r.get("sequence") == 4]
        self.assertEqual(send_users, [])  # released as unknown, not journaled delivered


class QueueAndCleanupTests(SteeringCase):
    def test_stream_text_zero_never_steers(self):
        def drive(turn):
            pass

        turn, code = self.run_turn("one-shot-prompt", drive,
                                   {"AGENT_STEER": "1", "AGENT_STREAM_TEXT": "0"})
        self.assertEqual(code, 0)
        argv_line = [line for line in self.log_lines() if line.startswith("ARGV ")][0]
        self.assertNotIn("--input-format", argv_line)

    def test_delivered_sequence_skipped_on_drain(self):
        from neoxider_agents.state import Lock
        self.store.update("task", generation="gen1")
        receipt = self.store.enqueue_receipt("task", "already done")
        sequence = receipt["sequence"]
        with Lock(self.store.path("task", ".inbox")):
            paths = [p for p in self.store.inbox("task") if int(p.stem) == sequence]
            self.store.begin_delivery_locked("task", paths, "gen1")
            self.store.finish_delivery_locked("task", paths, "gen1", delivered=True)
        with self.store.path("task", ".steer.jsonl").open("w", encoding="utf-8") as out:
            out.write(json.dumps({"text": "already done", "sequence": sequence}) + "\n")

        def drive(turn):
            self.assertTrue(self.wait_lines(3))
            time.sleep(0.8)  # drain polls: delivered line must be skipped
            turn.finish_steer()

        self.run_turn("first-prompt", drive)
        user_lines = [line for line in self.log_lines() if line.startswith("LINE ")]
        self.assertEqual(len(user_lines), 1)
        self.assertEqual([r for r in self.records() if r.get("sequence") == sequence], [])

    def test_fallback_removes_steer_line(self):
        from neoxider_agents import lifecycle
        path = self.store.path("task", ".steer.jsonl")
        path.write_text(json.dumps({"text": "one", "sequence": 1}) + "\n"
                        + json.dumps({"text": "two", "sequence": 2}) + "\n", encoding="utf-8")
        lifecycle._remove_steer_line(self.store, "task", 1)
        remaining = [json.loads(line)["sequence"] for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(remaining, [2])
        lifecycle._remove_steer_line(self.store, "task", 2)
        self.assertFalse(path.exists())

    def test_rerun_cleanup_deletes_steer_dialog_live(self):
        import subprocess
        from neoxider_agents.process import hidden_kwargs
        for suffix, content in ((".steer.jsonl", "SENTINEL\n"), (".dialog.jsonl", '{"sentinel": 1}\n'),
                                (".live.json", '{"sentinel": 1}\n')):
            self.store.path("task", suffix).write_text(content, encoding="utf-8")
        env = dict(os.environ, AGENT_CLI_LOGS=str(self.store.root),
                   AGENT_PROVIDER_DIR=(ROOT / "tests/fixtures/providers").as_posix(),
                   FIXTURE_SCRIPT=(ROOT / "tests/fixtures/ux-provider.py").as_posix(),
                   UX_CAPTURE=(self.folder / "capture").as_posix(),
                   AGENT_CONFIG=(self.folder / "config.json").as_posix(),
                   AGENT_TIMEOUT_SEC="15", AGENT_RETRIES="0", AGENT_PROGRESS="0")
        env.pop("AGENT_STEER", None)
        result = subprocess.run([sys.executable, str(ROOT / "agent.py"), "run", "-e", "fixture",
                                 "-t", "task", "--no-terse", "HELLO"],
                                cwd=str(self.work), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding="utf-8", timeout=60,
                                **hidden_kwargs())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.store.path("task", ".steer.jsonl").exists())
        for suffix in (".dialog.jsonl", ".live.json"):
            content = self.store.path("task", suffix).read_text(encoding="utf-8")
            self.assertNotIn("SENTINEL", content)
            self.assertNotIn("sentinel", content)

    def test_log_flushed_from_owner_loop_after_silence(self):
        script = self.folder / "burst.py"
        script.write_text("import sys, time\nprint('BURST1', flush=True)\ntime.sleep(2.5)\n"
                          "print('BURST2', flush=True)\n", encoding="utf-8")

        class Burst:
            engine = "fixture"
            supports_steer = False

            def command(self, model, effort, cwd, session="", chat_only=False, steer=False):
                return [sys.executable, str(script)], {}

        turn = Turn(self.store, "task", Burst(), "model", "", str(self.work), "", "prompt")
        seen = {}

        def watch():
            deadline = time.monotonic() + 2.0  # before BURST2 at 2.5s
            while time.monotonic() < deadline:
                try:
                    text = self.store.path("task", ".log").read_text(encoding="utf-8")
                except OSError:
                    text = ""
                if "BURST1" in text:
                    seen["at"] = time.monotonic()
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        with mock.patch.dict(os.environ, {"AGENT_STEER": "1"}):
            code, *_ = turn.run()
        thread.join(timeout=5)
        self.assertEqual(code, 0)
        self.assertIn("at", seen)  # flushed <=1s by loop despite no writes in between


class ProviderArgvTests(unittest.TestCase):
    def test_claude_steer_argv_diff_only(self):
        provider = get_provider("claude")
        base, _ = provider.command("model", "high", "D:/Temp")
        # Default off (root decision): steer=True alone adds nothing.
        plain, _ = provider.command("model", "high", "D:/Temp", steer=True)
        self.assertEqual(plain, base)
        with mock.patch.dict(os.environ, {"AGENT_STEER": "1"}):
            steered, _ = provider.command("model", "high", "D:/Temp", steer=True)
        pair = ["--input-format", "stream-json"]
        self.assertIn(pair[0], steered)
        at = steered.index(pair[0])
        self.assertEqual(steered[at:at + 2], pair)
        self.assertEqual(steered[:at] + steered[at + 2:], base)  # byte-identical fallback
        with mock.patch.dict(os.environ, {"AGENT_STEER": "1", "AGENT_NO_STEER": "1"}):
            blocked, _ = provider.command("model", "high", "D:/Temp", steer=True)
        self.assertEqual(blocked, base)
        with mock.patch.dict(os.environ, {"AGENT_STEER": "1", "AGENT_STREAM_TEXT": "0"}):
            no_stream, _ = provider.command("model", "high", "D:/Temp", steer=True)
        self.assertNotIn("--input-format", no_stream)
        self.assertTrue(provider.supports_steer)  # class capability; json default off

    def test_glm_steer_argv_propagates(self):
        provider = get_provider("glm")
        with mock.patch.dict(os.environ, {"ZAI_API_KEY": "test-key"}):
            base, _ = provider.command("glm-5.3", "", "D:/Temp")
            plain, _ = provider.command("glm-5.3", "", "D:/Temp", steer=True)
        self.assertEqual(plain, base)
        with mock.patch.dict(os.environ, {"ZAI_API_KEY": "test-key", "AGENT_STEER": "1"}):
            steered, env = provider.command("glm-5.3", "", "D:/Temp", steer=True)
        self.assertNotIn("--input-format", base)
        self.assertIn("--input-format", steered)
        self.assertEqual(env.get("ANTHROPIC_BASE_URL"), "https://api.z.ai/api/anthropic")
        self.assertTrue(provider.supports_steer)

    def test_descriptors_default_off(self):
        for engine in ("claude", "glm"):
            data = json.loads((ROOT / "providers" / engine / "provider.json").read_text(encoding="utf-8"))
            self.assertIs(data.get("supports_steer"), False, engine)


if __name__ == "__main__":
    unittest.main()
