"""Wave-2 steering: claude/glm stream-json stdin held open, no turn kill."""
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
        env = {"FAKE_STEER_LOG": str(self.log), "AGENT_STEER_CLOSE_GRACE_SEC": "2"}
        env.update(extra_env or {})
        with mock.patch.dict(os.environ, env):
            code, filt, action, reason, by = turn.run()
        thread.join(timeout=5)
        self.assertEqual(errors, [])
        return turn, code

    def pid_headers(self):
        return [line for line in self.log_lines() if line.startswith("PID ")]


class SteerTests(SteeringCase):
    def test_steer_mid_turn_same_process(self):
        steered = []

        def drive(turn):
            # PID, ARGV, LINE(first) -> steer; then finish after LINE(second)
            self.assertTrue(self.wait_lines(3))
            steered.append(turn.steer("second-prompt", sequence=5))
            self.assertTrue(self.wait_lines(4))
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
            self.assertTrue(self.wait_lines(4))
            turn.finish_steer()

        self.run_turn("first-prompt", drive)
        users = [r for r in self.records() if r["kind"] == "user"]
        self.assertEqual([(u["text"], u["source"], u.get("sequence")) for u in users],
                         [("first-prompt", "run", None), ("queued-second", "send", 9)])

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


class ProviderArgvTests(unittest.TestCase):
    def test_claude_steer_argv_diff_only(self):
        provider = get_provider("claude")
        base, _ = provider.command("model", "high", "D:/Temp")
        steered, _ = provider.command("model", "high", "D:/Temp", steer=True)
        pair = ["--input-format", "stream-json"]
        self.assertIn(pair[0], steered)
        at = steered.index(pair[0])
        self.assertEqual(steered[at:at + 2], pair)
        self.assertEqual(steered[:at] + steered[at + 2:], base)  # byte-identical fallback
        with mock.patch.dict(os.environ, {"AGENT_NO_STEER": "1"}):
            blocked, _ = provider.command("model", "high", "D:/Temp", steer=True)
        self.assertEqual(blocked, base)
        self.assertTrue(provider.supports_steer)

    def test_glm_steer_argv_propagates(self):
        provider = get_provider("glm")
        with mock.patch.dict(os.environ, {"ZAI_API_KEY": "test-key"}):
            base, _ = provider.command("glm-5.3", "", "D:/Temp")
            steered, env = provider.command("glm-5.3", "", "D:/Temp", steer=True)
        self.assertNotIn("--input-format", base)
        self.assertIn("--input-format", steered)
        self.assertEqual(env.get("ANTHROPIC_BASE_URL"), "https://api.z.ai/api/anthropic")
        self.assertTrue(provider.supports_steer)

    def test_descriptors(self):
        for engine in ("claude", "glm"):
            data = json.loads((ROOT / "providers" / engine / "provider.json").read_text(encoding="utf-8"))
            self.assertIs(data.get("supports_steer"), True, engine)


if __name__ == "__main__":
    unittest.main()
