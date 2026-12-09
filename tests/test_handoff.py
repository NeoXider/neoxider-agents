"""handoff (C5): budgeted continuation file from a task or native session; fake launchers only."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import cli  # noqa: E402
from neoxider_agents import handoff  # noqa: E402
from neoxider_agents.state import MARK, read_meta  # noqa: E402

START = 1796250000.0


def stamp(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class ParseToTests(unittest.TestCase):
    def test_model_with_slashes_and_effort(self):
        self.assertEqual(handoff.parse_to("opencode/openrouter/meta/muse-ember-1.1:free/max", {}),
                         ("opencode", "openrouter/meta/muse-ember-1.1:free", "max"))

    def test_model_with_slashes_no_effort(self):
        self.assertEqual(handoff.parse_to("opencode/openrouter/meta/muse-ember-1.1:free", {}),
                         ("opencode", "openrouter/meta/muse-ember-1.1:free", ""))

    def test_simple_model_and_effort(self):
        self.assertEqual(handoff.parse_to("codex/gpt-6.2-sol/high", {}), ("codex", "gpt-6.2-sol", "high"))

    def test_engine_only_and_empty_model(self):
        self.assertEqual(handoff.parse_to("claude", {}), ("claude", "", ""))
        self.assertEqual(handoff.parse_to("claude//high", {}), ("claude", "", "high"))

    def test_aliases_fill_empty_parts(self):
        self.assertEqual(handoff.parse_to("opencode/openrouter/meta/muse-ember-1.1:free",
                                          {"effort": "low"}),
                         ("opencode", "openrouter/meta/muse-ember-1.1:free", "low"))
        self.assertEqual(handoff.parse_to("", {"engine": "codex", "model": "gpt-x", "effort": "high"}),
                         ("codex", "gpt-x", "high"))


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="neoxider-handoff-"))
        self.work = self.root / "work"
        self.work.mkdir()
        self.addCleanup(shutil.rmtree, str(self.root), True)
        patcher = mock.patch.dict(os.environ, {"AGENT_CLI_LOGS": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        self.state = self.root / "state"

    def path(self, suffix, name="demo"):
        return self.state / (name + suffix)

    def write_meta(self, name="demo", **fields):
        fields.setdefault("state", "done")
        fields.setdefault("engine", "codex")
        fields.setdefault("model", "gpt-test")
        fields.setdefault("dir", str(self.work))
        fields.setdefault("session", "s-1")
        text = "".join("%s=%s\n" % item for item in fields.items())
        self.path(".meta", name).write_text(text, encoding="utf-8")
        return fields

    def write_journal_task(self, name="demo", count=60, newest=None, **meta):
        self.write_meta(name, **meta)
        self.path(".original.prompt", name).write_text("Objective: build the parser widget.", encoding="utf-8")
        rows = []
        for i in range(count):
            role = "user" if i % 2 == 0 else "assistant"
            if role == "user":
                text = "<system-reminder>SECRETWRAP</system-reminder>real ask %d %s" % (i, "u" * 120)
            else:
                text = "answer %d %s" % (i, "a" * 120)
            if newest is not None and i == count - 1:
                text = newest
            rows.append(dict(seq=i + 1, at=START + i, turn=0, kind=role, text=text))
        rows.append(dict(seq=count + 1, at=START + count, turn=0, kind="tool", name="Read",
                         arg="TOOLNOISESECRET", status="ok"))
        rows.append(dict(seq=count + 2, at=START + count, turn=0, kind="thinking", chars=999))
        self.path(".dialog.jsonl", name).write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        log_tail = ('{"name":"TodoWrite","input":{"todos":[{"content":"open task alpha","status":"in_progress"},'
                    '{"content":"finished task beta","status":"completed"}]}}')
        self.path(".log", name).write_text(log_tail + "\n", encoding="utf-8")
        inbox = self.path(".inbox", name)
        inbox.mkdir(exist_ok=True)
        (inbox / "000000000001.msg").write_text("PENDING-INBOX-TEXT verbatim.", encoding="utf-8")

    def handoff_file(self, src, new="demo-cont"):
        return self.work / ".neoxider_agents" / "handoff" / ("%s--%s.md" % (src, new))

    # ---- task source ----

    def test_journal_budget_newest_whole_no_noise(self):
        newest = "NEWEST-ANSWER " + "y" * 500
        self.write_journal_task(newest=newest)
        code, out, _ = run_cli(["handoff", "demo", "--to", "claude/sonnet/high", "-C", str(self.work),
                                "-n", "10", "--budget", "6000", "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(list(data), ["source", "task", "handoff", "chars", "messages", "launched"])
        self.assertEqual(data["source"], "demo")
        self.assertIsNone(data["task"])
        self.assertFalse(data["launched"])
        self.assertLessEqual(data["messages"], 10)
        body = Path(data["handoff"]).read_text(encoding="utf-8")
        self.assertEqual(len(body), data["chars"])
        self.assertLessEqual(len(body), 6000)
        self.assertIn("- Source: demo (task)", body)          # pointer always present
        self.assertIn(newest, body)                            # latest answer whole
        self.assertIn("open task alpha", body)                 # open todo
        self.assertIn("PENDING-INBOX-TEXT verbatim.", body)    # undelivered inbox verbatim
        self.assertNotIn("SECRETWRAP", body)                   # injected wrapper stripped
        self.assertNotIn("TOOLNOISESECRET", body)              # tool record skipped
        self.assertNotIn("answer 0 ", body)                    # only last N
        self.assertNotIn("finished task beta", body)           # completed todo filtered

    def test_dialog_items_prepends_prejournal_history(self):
        from neoxider_agents.dialog import DialogJournal
        from neoxider_agents.state import Store
        self.write_meta()
        self.path(".original.prompt").write_text("first ask", encoding="utf-8")
        log = ["", "========== [run] %s | task=demo engine=codex session=s-1 ==========" % stamp(START),
               "> PROMPT:", "first ask", MARK, MARK, "first answer",
               "========== [reply] %s | task=demo engine=codex session=s-1 ==========" % stamp(START + 300),
               "> ANSWER:", "Message #3:", "second ask", MARK, MARK, "second answer"]
        self.path(".log").write_text("\n".join(log) + "\n", encoding="utf-8")
        store = Store(str(self.state))
        journal = DialogJournal(store, "demo")
        journal.begin_turn("third ask", source="send")
        journal.feed(None, "third answer")
        journal.turn_end("done", 0)
        items = handoff.dialog_items(store, "demo")
        got = [(item["role"], item["text"].strip()) for item in items]
        self.assertEqual(got, [("user", "first ask"), ("assistant", "first answer"),
                               ("user", "second ask"), ("assistant", "second answer"),
                               ("user", "third ask"), ("assistant", "third answer")])
        self.assertEqual([text for _role, text in got].count("third ask"), 1)

    def test_dialog_items_no_duplicates_when_log_also_holds_journaled_turns(self):
        # R4-1: the raw log keeps receiving turns after the journal starts; those turns must
        # come from the journal only, never twice.
        from neoxider_agents.dialog import DialogJournal
        from neoxider_agents.state import Store
        self.write_meta()
        self.path(".original.prompt").write_text("first ask", encoding="utf-8")
        log = ["", "========== [run] %s | task=demo engine=codex session=s-1 ==========" % stamp(START),
               "> PROMPT:", "first ask", MARK, MARK, "first answer",
               "========== [reply] %s | task=demo engine=codex session=s-1 ==========" % stamp(START + 300),
               "> ANSWER:", "Message #3:", "second ask", MARK, MARK, "second answer",
               "========== [reply] %s | task=demo engine=codex session=s-1 ==========" % stamp(START + 600),
               "> ANSWER:", "Message #4:", "third ask", MARK, MARK, "third answer",
               "========== [reply] %s | task=demo engine=codex session=s-1 ==========" % stamp(START + 900),
               "> ANSWER:", "Message #5:", "fourth ask", MARK, MARK, "fourth answer"]
        self.path(".log").write_text("\n".join(log) + "\n", encoding="utf-8")
        store = Store(str(self.state))
        journal = DialogJournal(store, "demo")
        journal.begin_turn("third ask", source="send")
        journal.feed(None, "third answer")
        journal.turn_end("done", 0)
        journal.begin_turn("fourth ask", source="send")
        journal.feed(None, "fourth answer")
        journal.turn_end("done", 0)
        texts = [item["text"].strip() for item in handoff.dialog_items(store, "demo")]
        for text in ("first ask", "second ask", "third ask", "fourth ask", "fourth answer"):
            self.assertEqual(texts.count(text), 1, (text, texts))
        self.assertLess(texts.index("second answer"), texts.index("third ask"))

    def test_fallback_transcript_without_journal(self):
        self.write_meta()
        original = "Build the fallback thing."
        self.path(".original.prompt").write_text(original, encoding="utf-8")
        log = ["", "========== [run] %s | task=demo engine=codex session=s-1 ==========" % stamp(START),
               "> PROMPT:", original, MARK, MARK, "Fallback answer text here."]
        self.path(".log").write_text("\n".join(log) + "\n", encoding="utf-8")
        self.path(".answer").write_text("Fallback answer text here.\n", encoding="utf-8")
        code, out, _ = run_cli(["handoff", "demo", "--to", "opencode", "-C", str(self.work), "--dry-run"])
        self.assertEqual(code, 0, out)
        self.assertIn("Fallback answer text here.", self.handoff_file("demo").read_text(encoding="utf-8"))

    def test_launch_metas_json_and_history(self):
        self.write_journal_task(count=4, changed_names="a.py | b.py")
        calls = []

        def fake_launch(store, name, prompt, engine, model, effort, directory):
            calls.append(dict(name=name, prompt=prompt, engine=engine, model=model,
                              effort=effort, directory=directory))
            store.path(name, ".meta").write_text("state=running\nengine=%s\n" % engine, encoding="utf-8")
            return mock.Mock()

        with mock.patch.object(handoff, "_launch_run", fake_launch):
            code, out, _ = run_cli(["handoff", "demo", "--to", "opencode/muse/high", "-C", str(self.work),
                                    "--message", "focus on tests", "--json"])
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertTrue(data["launched"])
        self.assertEqual(data["task"], "demo-cont")
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertLess(len(call["prompt"]), 1500)
        self.assertIn(data["handoff"], call["prompt"])
        self.assertIn("focus on tests", call["prompt"])
        self.assertEqual((call["engine"], call["model"], call["effort"]), ("opencode", "muse", "high"))
        new_meta = read_meta(self.state / "demo-cont.meta")
        self.assertEqual(new_meta["handoff_from"], "demo")
        self.assertEqual(new_meta["handoff_file"], data["handoff"])
        self.assertEqual(read_meta(self.path(".meta"))["handoff_to"], "demo-cont")
        self.assertIn('"handoff"', self.path(".history.jsonl").read_text(encoding="utf-8"))
        sidecar = json.loads(Path(data["handoff"]).with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["source"], "demo")
        self.assertEqual(sidecar["task"], "demo-cont")
        self.assertTrue(sidecar["launched"])
        self.assertEqual(sidecar["files_changed"], ["a.py", "b.py"])
        body = Path(data["handoff"]).read_text(encoding="utf-8")
        self.assertIn("- a.py", body)

    def test_dry_run_launches_nothing(self):
        self.write_journal_task(count=2)
        with mock.patch.object(handoff, "_launch_run") as launcher:
            code, out, _ = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work), "--dry-run"])
        self.assertEqual(code, 0, out)
        launcher.assert_not_called()
        self.assertNotIn("handoff_to", read_meta(self.path(".meta")))

    def test_refuses_live_source_exit2_and_stop_source(self):
        self.write_journal_task(count=2)
        meta = read_meta(self.path(".meta"))
        meta.update(state="running", pid=str(os.getpid()))
        self.path(".meta").write_text("".join("%s=%s\n" % i for i in meta.items()), encoding="utf-8")
        self.path(".log").touch()
        code, out, err = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work), "--dry-run", "--json"])
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertFalse(data["launched"])
        self.assertIsNone(data["task"])
        self.assertIn("--stop-source", err)
        self.assertFalse(self.handoff_file("demo").exists())

        def fake_stop(store, name):
            text = self.path(".meta").read_text(encoding="utf-8").replace("state=running", "state=stopped")
            self.path(".meta").write_text(text, encoding="utf-8")
            return 0

        with mock.patch.object(handoff, "_stop_source", fake_stop):
            code, out, _ = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work),
                                    "--stop-source", "--dry-run"])
        self.assertEqual(code, 0, out)
        self.assertTrue(self.handoff_file("demo").exists())

    def test_stop_source_json_stdout_is_json_only(self):
        self.write_journal_task(count=2)
        meta = read_meta(self.path(".meta"))
        meta.update(state="running", pid=str(os.getpid()))
        self.path(".meta").write_text("".join("%s=%s\n" % i for i in meta.items()), encoding="utf-8")
        self.path(".log").touch()

        def noisy_stop(store, name):
            print("STOPPED-BLOCK from lifecycle.stop")  # real stop prints this on stdout
            text = self.path(".meta").read_text(encoding="utf-8").replace("state=running", "state=stopped")
            self.path(".meta").write_text(text, encoding="utf-8")
            return 0

        with mock.patch.object(handoff, "_stop_source", noisy_stop):
            code, out, err = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work),
                                    "--stop-source", "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        data = json.loads(out)  # must parse: stdout is ONLY the JSON object (N4)
        self.assertEqual(list(data), ["source", "task", "handoff", "chars", "messages", "launched"])
        self.assertNotIn("STOPPED-BLOCK", out)
        self.assertIn("STOPPED-BLOCK", err)

    def test_orphaned_source_refused_then_stoppable(self):
        self.write_journal_task(count=2)
        meta = read_meta(self.path(".meta"))
        # owner pid dead, provider pid (this process) alive -> effective() == "orphaned"
        meta.update(state="running", pid="999999937", provider_pid=str(os.getpid()))
        self.path(".meta").write_text("".join("%s=%s\n" % i for i in meta.items()), encoding="utf-8")
        with mock.patch.object(handoff, "_launch_run") as launcher:
            code, _, err = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work), "--dry-run"])
        self.assertEqual(code, 2)
        launcher.assert_not_called()
        self.assertFalse(self.handoff_file("demo").exists())

        def fake_stop(store, name):
            text = self.path(".meta").read_text(encoding="utf-8").replace("state=running", "state=stopped")
            self.path(".meta").write_text(text, encoding="utf-8")
            return 0

        with mock.patch.object(handoff, "_stop_source", fake_stop):
            code, out, _ = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work),
                                    "--stop-source", "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["handoff"])

    def test_select_window_guarantees_latest_users(self):
        items = [dict(role="user", text="ask-0")] + [dict(role="assistant", text="ans-%d" % i) for i in range(40)]
        window = handoff.select_window(items, 5)
        self.assertIn("ask-0", [item["text"] for item in window if item["role"] == "user"])
        items = []
        for i in range(40):
            items.append(dict(role="user", text="ask-%d" % i))
            items.append(dict(role="assistant", text="ans-%d" % i))
        window = handoff.select_window(items, 5)
        users = [item["text"] for item in window if item["role"] == "user"]
        self.assertEqual(users, ["ask-37", "ask-38", "ask-39"])

    def test_assistant_heavy_journal_keeps_request_at_small_n(self):
        self.write_meta()
        self.path(".original.prompt").write_text("Objective: heavy tail.", encoding="utf-8")
        rows = [dict(seq=1, at=START, turn=0, kind="user", text="the one request ASK0")]
        rows += [dict(seq=i + 2, at=START + i, turn=0, kind="assistant", text="block %d" % i) for i in range(40)]
        self.path(".dialog.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        code, out, _ = run_cli(["handoff", "demo", "--to", "claude", "-C", str(self.work),
                                "-n", "5", "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        self.assertIn("the one request ASK0", Path(json.loads(out)["handoff"]).read_text(encoding="utf-8"))

    def test_same_engine_resumable_hint_but_launches(self):
        self.write_journal_task(count=2, engine="claude", session="sess-9")
        with mock.patch.object(handoff, "_launch_run", lambda *a: mock.Mock()), \
                mock.patch.object(handoff, "_wait_meta", lambda *a: False):
            code, out, err = run_cli(["handoff", "demo", "--to", "claude/sonnet", "-C", str(self.work)])
        self.assertEqual(code, 0, out)
        self.assertIn("cheaper", err)
        self.assertIn("neoxider send", err)

    def test_aliases_e_m_f(self):
        self.write_journal_task(count=2)
        code, out, _ = run_cli(["handoff", "demo", "-e", "kimi", "-m", "k3", "-f", "low",
                                "-C", str(self.work), "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        body = Path(json.loads(out)["handoff"]).read_text(encoding="utf-8")
        self.assertIn("kimi/k3/low", body)

    # ---- native sessions ----

    def write_claude_session(self):
        sid = "11111111-2222-3333-4444-555555555555"
        path = self.work / (sid + ".jsonl")
        rows = [
            dict(type="user", sessionId=sid, cwd=str(self.work), timestamp="2026-12-01T10:00:00Z",
                 message=dict(role="user", content="Claude fixture question")),
            dict(type="assistant", sessionId=sid, cwd=str(self.work), timestamp="2026-12-01T10:01:00Z",
                 message=dict(id="msg_1", model="claude-opus-5-5",
                              content=[dict(type="text", text="Claude fixture answer")])),
            dict(type="assistant", sessionId=sid, timestamp="2026-12-01T10:01:01Z",
                 message=dict(id="msg_2", model="claude-opus-5-5",
                              content=[dict(type="tool_use", name="Read", input=dict(file_path="x"))])),
        ]
        path.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n", encoding="utf-8")
        return path, sid

    def write_codex_session(self):
        sid = "0190abcd-1111-2222-3333-444444444444"
        path = self.work / ("rollout-2026-12-01T10-00-00-%s.jsonl" % sid)
        rows = [
            dict(type="session_meta", timestamp="2026-12-01T10:00:00Z",
                 payload=dict(id=sid, cwd=str(self.work))),
            dict(type="response_item", timestamp="2026-12-01T10:00:01Z",
                 payload=dict(type="message", role="user",
                              content=[dict(type="input_text", text="Codex fixture question")])),
            dict(type="response_item", timestamp="2026-12-01T10:00:02Z",
                 payload=dict(type="function_call", name="shell", arguments="{}")),
            dict(type="response_item", timestamp="2026-12-01T10:00:03Z",
                 payload=dict(type="message", role="assistant",
                              content=[dict(type="output_text", text="Codex fixture answer")])),
        ]
        path.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n", encoding="utf-8")
        return path, sid

    def test_session_claude_fixture(self):
        path, sid = self.write_claude_session()
        code, out, _ = run_cli(["handoff", "--session", str(path), "--to", "codex/gpt-x",
                                "-C", str(self.work), "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data["source"], sid)
        body = Path(data["handoff"]).read_text(encoding="utf-8")
        self.assertIn("Claude fixture question", body)
        self.assertIn("Claude fixture answer", body)
        self.assertIn("- Session file:", body)

    def test_session_codex_fixture(self):
        path, sid = self.write_codex_session()
        code, out, _ = run_cli(["handoff", "--session", str(path), "-e", "codex", "--to", "claude/sonnet",
                                "-C", str(self.work), "--dry-run", "--json"])
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data["source"], sid)
        body = Path(data["handoff"]).read_text(encoding="utf-8")
        self.assertIn("Codex fixture question", body)
        self.assertIn("Codex fixture answer", body)

    def test_missing_to_is_error_exit1(self):
        self.write_journal_task(count=2)
        code, _, _ = run_cli(["handoff", "demo", "-C", str(self.work), "--dry-run"])
        self.assertEqual(code, 1)

    def test_unknown_source_exit1(self):
        code, _, _ = run_cli(["handoff", "nope-not-here", "--to", "claude", "-C", str(self.work), "--dry-run"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
