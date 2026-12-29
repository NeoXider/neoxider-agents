"""transcript rebuilds an ordered user/assistant conversation from task files and from Claude/Codex sessions."""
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
from neoxider_agents.lifecycle import TERSE, progress  # noqa: E402
from neoxider_agents.state import MARK  # noqa: E402

START = 1796250000.0  # fixed epochs; headers are written in local time like neoxider's now()


def stamp(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def header(kind, epoch, prompt, name="demo"):
    return ["", "========== [%s] %s | task=%s engine=codex session=s-1 ==========" % (kind, stamp(epoch), name),
            "> PROMPT:" if kind == "run" else "> ANSWER:", prompt, MARK]


def receipt(sequence, status, queued, delivered=0.0, rev=4):
    state = "delivered" if status == "delivered" else "accepted"
    return json.dumps(dict(id="%032x" % sequence, sequence=sequence, state=state, delivery_status=status, rev=rev,
                           queued_epoch=queued, intent_epoch=queued - 0.1, delivered_epoch=delivered,
                           updated_epoch=queued + 1, digest="sha256:0", bytes=1))


class TaskTranscriptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="neoxider-transcript-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        patcher = mock.patch.dict(os.environ, {"AGENT_CLI_LOGS": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_task()

    def path(self, suffix, name="demo"):
        return self.root / (name + suffix)

    def write_task(self, name="demo"):
        original = "Build the parser.\nKeep it small."
        self.path(".meta", name).write_text(
            "state=done\nengine=codex\nmodel=gpt-6-high\ndir=D:/work\nsession=s-1\nfinished_epoch=%s\n" % (START + 900),
            encoding="utf-8")
        self.path(".original.prompt", name).write_text(original, encoding="utf-8")
        log = header("run", START, original + progress(name) + TERSE, name)
        log += ['{"type":"thread.started","thread_id":"s-1"}', "[agent-activity] command ls (exit 0)",
                "[codex] activity: item.completed", MARK, "First answer: plan ready."]
        # An interrupting follow-up: the turn ends without an answer and #1 is delivered again.
        log += header("reply", START + 100, "Message #1:\nUse the stdlib only.", name)
        log += ['{"type":"item.started"}']
        log += header("reply", START + 200, "Message #1:\nUse the stdlib only.\n\nMessage #2:\nПроверь Windows." + progress(name, True), name)
        log += ['{"type":"item.completed"}', MARK, "Second answer line one.", "[agent-activity] text noise",
                MARK + " ", "Second answer line three."]
        self.path(".log", name).write_text("\n".join(log) + "\n", encoding="utf-8")
        self.path(".answer", name).write_text("Second answer line one.\n%s\nSecond answer line three.\n" % MARK, encoding="utf-8")
        rows = [receipt(1, "delivered", START + 99, START + 300), receipt(2, "delivered", START + 150, START + 300),
                receipt(3, "pending", START + 400)]
        self.path(".receipts.jsonl", name).write_text("\n".join(rows) + "\n" + '{"torn": tr', encoding="utf-8")
        inbox = self.path(".inbox", name)
        inbox.mkdir()
        (inbox / "000000000003.msg").write_text("Third: queued for later.", encoding="utf-8")
        (inbox / "sequence").write_text("3", encoding="ascii")
        self.path(".history.jsonl", name).write_text(
            "\n".join(json.dumps(row) for row in (dict(kind="run", at_epoch=START), dict(kind="send", at_epoch=START + 99, sequence=1),
                                                  dict(kind="send", at_epoch=START + 150, sequence=2),
                                                  dict(kind="send", at_epoch=START + 400, sequence=3))) + "\n", encoding="utf-8")
        self.path(".activity.jsonl", name).write_text(
            "\n".join(json.dumps(dict(recorded_at=epoch, kind="end", detail="turn ended")) for epoch in (START + 60, START + 300)) + "\n",
            encoding="utf-8")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["transcript"] + list(argv))
        return code, out.getvalue(), err.getvalue()

    def rows(self, *argv):
        code, out, err = self.run_cli(*(argv + ("--json",)))
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def snapshot(self):
        return {str(path): (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else b"")
                for path in self.root.rglob("*")}

    def test_order_states_and_answers(self):
        rows = self.rows("demo")
        self.assertEqual([(row["role"], row.get("state"), row.get("sequence")) for row in rows],
                         [("user", "original", None), ("assistant", None, None), ("user", "delivered", 1),
                          ("user", "delivered", 2), ("assistant", None, None), ("user", "queued", 3)])
        self.assertEqual(rows[0]["text"], "Build the parser.\nKeep it small.")
        self.assertEqual(rows[1]["text"], "First answer: plan ready.")
        self.assertEqual(rows[3]["text"], "Проверь Windows.")
        # Activity lines are dropped and the escaped marker restored; NAME.answer is the complete copy.
        self.assertEqual(rows[4]["text"], "Second answer line one.\n%s\nSecond answer line three." % MARK)
        self.assertEqual(rows[5]["text"], "Third: queued for later.")
        self.assertEqual(rows[1]["at"][:19], time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(START + 60)))

    def test_launch_prompt_from_log_drops_neoxider_suffixes(self):
        self.path(".original.prompt").unlink()
        text = self.rows("demo")[0]["text"]
        self.assertEqual(text, "Build the parser.\nKeep it small.")
        self.assertNotIn("[Style]", text)

    def test_role_filter_and_count(self):
        users = self.rows("demo", "--role", "user")
        self.assertEqual([row.get("sequence") for row in users], [None, 1, 2, 3])
        self.assertEqual([row["role"] for row in self.rows("demo", "-n", "2")], ["assistant", "user"])
        self.assertEqual([row["text"][:6] for row in self.rows("demo", "--role", "assistant", "-n", "1")], ["Second"])
        self.assertEqual(len(self.rows("demo", "-n", "0")), 6)

    def test_markdown_header_truncation_and_out_file(self):
        code, out, err = self.run_cli("demo", "-n", "3", "--max-chars", "10")
        self.assertEqual(code, 0, err)
        self.assertIn("# Transcript: neoxider task demo", out)
        self.assertIn("- Engine: codex · Model: gpt-6-high · State: done", out)
        self.assertIn("- Cwd: D:/work", out)
        self.assertIn("- Messages: 3 shown of 6", out)
        self.assertIn("### user · %s · #3 queued" % time.strftime("%Y-%m-%d %H:%M", time.localtime(START + 400)), out)
        self.assertIn("[... truncated: 10 of", out)
        target = self.root / "handoff.md"
        code, out, err = self.run_cli("demo", "--out", str(target))
        self.assertEqual(code, 0, err)
        self.assertIn("6 of 6 message(s) written", out)
        self.assertIn("Проверь Windows.", target.read_text(encoding="utf-8"))

    def test_read_only(self):
        before = self.snapshot()
        self.run_cli("demo")
        self.run_cli("demo", "--json")
        self.assertEqual(before, self.snapshot())

    def test_pruned_log_keeps_prompt_records_and_final_answer(self):
        self.path(".log").unlink()
        code, out, err = self.run_cli("demo", "--json")
        rows = json.loads(out)
        self.assertEqual([(row["role"], row.get("sequence")) for row in rows],
                         [("user", None), ("user", 1), ("user", 2), ("assistant", None), ("user", 3)])
        self.assertIn("not retained", rows[1]["text"])
        self.assertTrue(rows[3]["text"].startswith("Second answer"))
        code, out, err = self.run_cli("demo")
        self.assertIn("- Note: raw log is gone", out)

    def test_trimmed_log_fragment_answer_follows_older_messages(self):
        lines = ['{"type":"item.completed","item":{"type":"agent_message"}}', "[codex] activity: item.completed",
                 MARK, "Answer to message one."]
        lines += header("reply", START + 200, "Message #2:\nПроверь Windows.")
        lines += ['{"type":"item.completed"}', MARK, "Second answer line one."]
        self.path(".log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.path(".answer").unlink()
        rows = self.rows("demo")
        self.assertEqual([(row["role"], row.get("sequence"), row["text"][:12]) for row in rows],
                         [("user", None, "Build the pa"), ("user", 1, "[message tex"), ("assistant", None, "Answer to me"),
                          ("user", 2, "Проверь Wind"), ("assistant", None, "Second answe"), ("user", 3, "Third: queue")])

    def test_trimmed_fragment_that_is_provider_stream_is_not_an_answer(self):
        lines = ["Message #1:", "Use the stdlib only.", MARK, '{"type":"item.started"}', "[codex] activity: x"]
        lines += header("reply", START + 200, "Message #2:\nПроверь Windows.")
        self.path(".log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.path(".answer").unlink()
        self.assertEqual([row["role"] for row in self.rows("demo")], ["user", "user", "user", "user"])

    def test_session_id_resolves_task(self):
        self.assertEqual(len(self.rows("s-1")), 6)

    def test_missing_task_and_bad_options(self):
        code, out, err = self.run_cli("no-such-task")
        self.assertEqual(code, 1)
        self.assertIn("no such task 'no-such-task'", err)
        for argv in (("demo", "--role", "bot"), ("demo", "--md", "--json"), ("demo", "-e", "codex"), (),
                     ("demo", "-n", "x"), ("demo", "--session", "abcd1234")):
            self.assertEqual(self.run_cli(*argv)[0], 1, argv)

    def test_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["help", "transcript"]), 0)
        self.assertIn("Usage: neoxider transcript", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--help"])
        self.assertIn("neoxider transcript", out.getvalue())


def claude_line(kind, text=None, content=None, **extra):
    record = dict(type=kind, sessionId="11111111-2222-4333-8444-555555555555", cwd="D:\\proj",
                  timestamp="2026-12-03T00:%02d:00.000Z" % extra.pop("minute", 0), isSidechain=False, uuid="u")
    message = dict(role=kind, content=content if content is not None else text)
    if kind == "assistant":
        message.update(model=extra.pop("model", "claude-opus-5-5"), id=extra.pop("mid", "m1"))
    record["message"] = message
    record.update(extra)
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def codex_line(kind, payload, minute=0):
    return json.dumps(dict(timestamp="2026-12-03T01:%02d:00.000Z" % minute, type=kind, payload=payload),
                      ensure_ascii=False, separators=(",", ":"))


def codex_message(role, text, kind="input_text", **extra):
    return dict(type="message", role=role, content=[dict(type=kind, text=text)], **extra)


class SessionTranscriptTests(unittest.TestCase):
    SESSION = "11111111-2222-4333-8444-555555555555"
    THREAD = "01a20000-aaaa-7bbb-8ccc-dddddddddddd"

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="neoxider-sessions-"))
        self.addCleanup(shutil.rmtree, str(self.home), True)
        self.claude = self.home / "claude"
        self.codex = self.home / "codex"
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex),
                                               "AGENT_CLI_LOGS": str(self.home / "logs")})
        patcher.start()
        self.addCleanup(patcher.stop)
        project = self.claude / "projects" / "D--proj"
        project.mkdir(parents=True)
        lines = [
            json.dumps(dict(type="custom-title", customTitle="Parser work", sessionId=self.SESSION)),
            claude_line("user", "<system-reminder>\nInjected context.\n</system-reminder>\nFix the parser bug.", minute=1,
                        origin=dict(kind="human")),
            claude_line("user", "[Image: source: C:\\tmp\\1.png]", minute=1, isMeta=True),
            claude_line("assistant", content=[dict(type="thinking", thinking="secret plan", signature="x")], minute=2),
            claude_line("assistant", content=[dict(type="text", text="Looking at the parser.")], minute=2),
            claude_line("assistant", content=[dict(type="tool_use", id="t1", name="Read", input=dict(path="a.py"))], minute=2),
            claude_line("user", content=[dict(type="tool_result", tool_use_id="t1", content="file body")], minute=3,
                        toolUseResult=dict(stdout="file body")),
            claude_line("assistant", content=[dict(type="text", text="Fixed: off-by-one in tokenize().")], minute=4, mid="m2"),
            claude_line("user", "<task-notification>\n<task-id>b1</task-id>\n</task-notification>", minute=5,
                        origin=dict(kind="task-notification")),
            claude_line("assistant", content=[dict(type="text", text="Subagent chatter.")], minute=5, isSidechain=True, mid="m3"),
            claude_line("user", "<system-reminder>only a reminder</system-reminder>", minute=6),
            claude_line("user", "<command-name>/model</command-name>\n<command-message>model</command-message>\n"
                                "<command-args>opus</command-args>", minute=7),
            claude_line("user", "<local-command-stdout>Set model to opus</local-command-stdout>", minute=7),
            claude_line("user", content=[dict(type="image", source=dict(type="base64", media_type="image/png", data="iVBORw0KGgo")),
                                         dict(type="text", text="Что на скриншоте?")], minute=8, origin=dict(kind="human")),
            claude_line("assistant", content=[dict(type="text", text="A login form.")], minute=9, mid="m4"),
            "{not json",
        ]
        (project / (self.SESSION + ".jsonl")).write_text("\n".join(lines) + "\n", encoding="utf-8")
        day = self.codex / "sessions" / "2026" / "12" / "03"
        day.mkdir(parents=True)
        records = [
            codex_line("session_meta", dict(id=self.THREAD, cwd="D:\\proj", cli_version="0.1")),
            codex_line("response_item", codex_message("developer", "You are Codex.")),
            codex_line("response_item", codex_message("user", "# AGENTS.md instructions for D:\\proj\n\n<INSTRUCTIONS>\nBe nice.\n"
                                                              "</INSTRUCTIONS><environment_context>\n  <cwd>D:\\proj</cwd>\n"
                                                              "</environment_context>")),
            codex_line("turn_context", dict(model="gpt-6.2-sol", cwd="D:\\proj")),
            codex_line("response_item", codex_message("user", "Add a --json flag." + TERSE), minute=1),
            codex_line("event_msg", dict(type="user_message", message="Add a --json flag."), minute=1),
            codex_line("response_item", dict(type="reasoning", summary=[], encrypted_content="gAAA"), minute=2),
            codex_line("response_item", codex_message("assistant", "Reading cli.py first.", "output_text", phase="commentary"), minute=2),
            codex_line("response_item", dict(type="custom_tool_call", name="exec", input="ls", call_id="c1"), minute=2),
            codex_line("response_item", dict(type="custom_tool_call_output", call_id="c1",
                                             output=[dict(type="input_text", text="cli.py")]), minute=3),
            codex_line("response_item", codex_message("assistant", "Added --json; tests pass.", "output_text", phase="final_answer"), minute=4),
            codex_line("event_msg", dict(type="task_complete", last_agent_message="Added --json; tests pass."), minute=4),
            codex_line("response_item", codex_message("user", "Message #1:\nAlso document it."), minute=5),
        ]
        self.rollout = day / ("rollout-2026-12-03T01-00-00-%s.jsonl" % self.THREAD)
        self.rollout.write_text("\n".join(records) + "\n", encoding="utf-8")

    def rows(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["transcript", "--json"] + list(argv))
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_claude_keeps_only_human_and_assistant_text(self):
        rows = self.rows("--session", self.SESSION)
        self.assertEqual([(row["role"], row["text"]) for row in rows], [
            ("user", "Fix the parser bug."),
            ("assistant", "Looking at the parser.\n\nFixed: off-by-one in tokenize()."),
            ("user", "/model opus"),
            ("user", "[image]\n\nЧто на скриншоте?"),
            ("assistant", "A login form."),
        ])
        self.assertNotIn("state", rows[0])

    def test_claude_resolution_by_prefix_path_and_engine(self):
        self.assertEqual(len(self.rows("--session", "11111111", "-e", "claude")), 5)
        path = self.claude / "projects" / "D--proj" / (self.SESSION + ".jsonl")
        self.assertEqual(len(self.rows("--session", str(path))), 5)
        self.assertEqual([row["role"] for row in self.rows("--session", self.SESSION, "--role", "user", "-n", "2")], ["user", "user"])

    def test_claude_markdown_header(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["transcript", "--session", self.SESSION]), 0)
        text = out.getvalue()
        self.assertIn("# Transcript: claude session %s (Parser work)" % self.SESSION, text)
        self.assertIn("- Engine: claude · Model: claude-opus-5-5", text)
        self.assertIn("- Cwd: D:\\proj", text)
        self.assertIn("- Messages: 5 shown of 5", text)
        self.assertNotIn("secret plan", text)
        self.assertNotIn("Subagent chatter", text)
        self.assertNotIn("iVBORw0KGgo", text)

    def test_codex_drops_injected_and_tool_records(self):
        rows = self.rows("--session", self.THREAD)
        self.assertEqual([(row["role"], row["text"]) for row in rows], [
            ("user", "Add a --json flag."),
            ("assistant", "Reading cli.py first.\n\nAdded --json; tests pass."),
            ("user", "Message #1:\nAlso document it."),
        ])

    def test_codex_id_from_first_record_and_path_sniffing(self):
        renamed = self.rollout.with_name("rollout-2026-12-03T01-00-00-other.jsonl")
        self.rollout.rename(renamed)
        self.assertEqual(len(self.rows("--session", self.THREAD, "-e", "codex")), 3)
        self.assertEqual(len(self.rows("--session", str(renamed))), 3)

    def test_unknown_session(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["transcript", "--session", "ffffffff-0000"]), 1)
        self.assertIn("no session matches", err.getvalue())


def _old_progress(name, resume=False):
    """Pre-wave literal generator wording (PROGRESS.<name>.md forms), for strip tests."""
    if resume:
        return "\n\n[Progress] Keep PROGRESS.%s.md current as you continue (summary, checklist, log, conclusions)." % name
    return ("\n\n[Progress protocol] Maintain a Markdown checkpoint file named EXACTLY PROGRESS.%s.md "
            "in the working directory — one file PER TASK, never a shared PROGRESS.md. "
            "If it already exists, READ IT FIRST and continue where it left off — do not redo finished steps. "
            "Sections: 1. Summary (TL;DR) — goal, status, conclusion. 2. Checklist — [x]/[ ]/[~]. "
            "3. Log — meaningful steps, outcomes, findings. 4. Conclusions / next steps. "
            "Update BEFORE and AFTER each significant step. Keep it concise. Do NOT git commit.") % name


class StripSuffixTests(unittest.TestCase):
    def test_generated_suffix_combinations_stripped(self):
        from neoxider_agents.transcript import strip_neoxider_suffix
        from neoxider_agents.lifecycle import legacy_scratch_note, prior_scratch_note, scratch_note
        base = "Do the thing."
        # Every generated combination: new progress forms, old PROGRESS.* forms, TERSE, scratch note.
        self.assertEqual(strip_neoxider_suffix(base + progress("demo") + TERSE + scratch_note("demo")), base)
        self.assertEqual(strip_neoxider_suffix(base + progress("demo", True)), base)
        self.assertEqual(strip_neoxider_suffix(base + TERSE + scratch_note("demo")), base)
        self.assertEqual(strip_neoxider_suffix(base + _old_progress("demo")), base)
        self.assertEqual(strip_neoxider_suffix(base + _old_progress("demo", True)), base)
        self.assertEqual(strip_neoxider_suffix(base + _old_progress("demo") + TERSE + scratch_note("demo")), base)
        self.assertEqual(strip_neoxider_suffix(base + scratch_note("other-task.1")), base)
        self.assertEqual(strip_neoxider_suffix(base + legacy_scratch_note("demo")), base)
        self.assertEqual(strip_neoxider_suffix(base + prior_scratch_note("demo")), base)
        self.assertIn("disposable/qa-media/", scratch_note("demo"))
        self.assertIn("pack-ready/", scratch_note("demo"))

    def test_exact_generated_suffixes_and_kept_mentions(self):
        from neoxider_agents.transcript import strip_neoxider_suffix
        base = "Do the thing."
        # AUDIT_R2 N11 root case: a bracketed path mention mid-text is the human's words.
        root_case = "Read the brief [.neoxider_agents/briefs/t1.md] first. Then do X."
        self.assertEqual(strip_neoxider_suffix(root_case), root_case)
        # Custom bracketed text that merely resembles a suffix is NOT generated: kept verbatim.
        custom = (base + "\n\n[Progress] Keep .neoxider_agents/progress/demo.md current; "
                  "put scratch under .neoxider_agents/scratch/demo/ and never write to the project root.")
        self.assertEqual(strip_neoxider_suffix(custom), custom)
        multiline = (base + "\n\n[neoxider workspace] Files for this task live under .neoxider_agents/\n"
                     "Scratch goes in .neoxider_agents/scratch/demo/; do not create logs in the project root.")
        self.assertEqual(strip_neoxider_suffix(multiline), multiline)
        # An unbracketed paragraph is the human's own text even when it names the folder.
        plain = base + "\n\nPut scratch notes under .neoxider_agents/scratch/demo/ for this task."
        self.assertEqual(strip_neoxider_suffix(plain), plain)
        # A user sentence merely mentioning the folder mid-text is not a suffix.
        keeping = base + "\n\nMention .neoxider_agents only in passing here. Then continue."
        self.assertEqual(strip_neoxider_suffix(keeping), keeping)


class NativeSessionSearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="neoxider-native-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        patcher = mock.patch.dict(os.environ, {"AGENT_CLI_LOGS": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_find_session_searches_glm_config(self):
        from neoxider_agents import transcript as tx
        sid = "22222222-3333-4444-5555-666666666666"
        folder = tx.glm_home() / "projects" / "D--proj"
        folder.mkdir(parents=True)
        path = folder / (sid + ".jsonl")
        path.write_text(json.dumps(dict(type="user", sessionId=sid, message=dict(content="hi"))) + "\n",
                        encoding="utf-8")
        found, engine = tx.find_session(sid)
        self.assertEqual((found, engine), (path, "claude"))
        found, engine = tx.find_session(sid, "glm")
        self.assertEqual((found, engine), (path, "claude"))

    def test_junie_has_no_readable_conversation(self):
        from neoxider_agents import transcript as tx
        with self.assertRaisesRegex(ValueError, "no readable"):
            tx.find_session("session-261201-225518-mbxz", "junie")
        with self.assertRaisesRegex(ValueError, "no readable"):
            tx.junie_transcript(self.root / "events.jsonl")

    def test_opencode_sqlite_reader(self):
        import sqlite3
        from neoxider_agents import transcript as tx
        db = self.root / "opencode.db"
        connection = sqlite3.connect(str(db))
        connection.executescript(
            "create table session (id text, directory text, title text, model text, agent text);"
            "create table message (id text, session_id text, data text, time_created integer);"
            "create table part (id text, message_id text, data text, time_created integer);"
            "create table todo (session_id text, content text, status text, position integer, time_created integer);"
        )
        connection.execute("insert into session values (?,?,?,?,?)",
                           ("ses_test123", "D:/proj", "Fixture title", '{"id":"muse-x"}', "build"))
        connection.executemany("insert into message values (?,?,?,?)", [
            ("msg_1", "ses_test123", json.dumps(dict(role="user")), 1000),
            ("msg_2", "ses_test123", json.dumps(dict(role="assistant")), 2000),
        ])
        connection.executemany("insert into part values (?,?,?,?)", [
            ("p_1", "msg_1", json.dumps(dict(type="text", text="opencode question")), 1000),
            ("p_2", "msg_1", json.dumps(dict(type="text", text="INJECTED SYNTH", synthetic=True)), 1001),
            ("p_3", "msg_2", json.dumps(dict(type="reasoning", text="hidden")), 2000),
            ("p_4", "msg_2", json.dumps(dict(type="text", text="opencode answer")), 2001),
            ("p_5", "msg_2", json.dumps(dict(type="tool", tool="read", state=dict(output="TOOLOUT"))), 2002),
        ])
        connection.executemany("insert into todo values (?,?,?,?,?)", [
            ("ses_test123", "open opencode todo", "pending", 0, 1000),
            ("ses_test123", "done opencode todo", "completed", 1, 1000),
        ])
        connection.commit()
        connection.close()
        with mock.patch.dict(os.environ, {"OPENCODE_DB": str(db)}):
            self.assertEqual(tx.find_session("ses_test123", "opencode"), (db, "opencode"))
            items, info = tx.session_transcript("ses_test123", "opencode")
        self.assertEqual([(i["role"], i["text"]) for i in items],
                         [("user", "opencode question"), ("assistant", "opencode answer")])
        self.assertEqual(info["cwd"], "D:/proj")
        self.assertEqual(info["model"], "muse-x")
        self.assertEqual(info["todos"], ["open opencode todo"])


if __name__ == "__main__":
    unittest.main()
