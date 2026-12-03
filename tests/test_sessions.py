"""sessions lists recent tasks and Claude/Codex sessions and searches the text transcript keeps."""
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
from neoxider_agents import cli, sessions  # noqa: E402
from neoxider_agents.state import MARK  # noqa: E402

NOW = time.time()
CLAUDE_ID = "11111111-2222-4333-8444-555555555555"
OTHER_ID = "99999999-2222-4333-8444-555555555555"
OLD_ID = "77777777-2222-4333-8444-555555555555"
CODEX_ID = "01a20000-aaaa-7bbb-8ccc-dddddddddddd"


def compact(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def claude(kind, content, minute=0, session=CLAUDE_ID, cwd="D:\\proj", **extra):
    record = dict(parentUuid=None, isSidechain=False, type=kind, sessionId=session, cwd=cwd,
                  timestamp="2026-12-03T00:%02d:00.000Z" % minute,
                  message=dict(role=kind, content=content, **({"model": "claude-opus-5-5", "id": "m%d" % minute} if kind == "assistant" else {})))
    record.update(extra)
    return compact(record)


def codex(kind, payload, minute=0):
    return compact(dict(timestamp="2026-12-03T01:%02d:00.000Z" % minute, type=kind, payload=payload))


def write(path, lines, age):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    os.utime(str(path), (NOW - age, NOW - age))
    return path


class SessionsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="neoxider-sessions-"))
        self.addCleanup(shutil.rmtree, str(self.home), True)
        self.logs, self.claude, self.codex = self.home / "logs", self.home / "claude", self.home / "codex"
        patcher = mock.patch.dict(os.environ, {"AGENT_CLI_LOGS": str(self.logs), "CLAUDE_CONFIG_DIR": str(self.claude),
                                               "CODEX_HOME": str(self.codex)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.task("alpha-task", "# Wire the widget panel\nKeep the widget small.", "Widget panel wired; widget tests pass.", age=500)
        self.task("beta-task", "Rename the config loader.", "Renamed.", age=4000)
        project = self.claude / "projects" / "D--proj"
        write(project / (CLAUDE_ID + ".jsonl"), [
            compact(dict(type="custom-title", customTitle="Widget refactor", sessionId=CLAUDE_ID)),
            claude("user", "<system-reminder>widget widget widget</system-reminder>\nPlease fix the WIDGET crash.", 1,
                   origin=dict(kind="human")),
            claude("assistant", [dict(type="tool_use", id="t1", name="Read", input=dict(path="widget.py"))], 2),
            claude("user", [dict(tool_use_id="t1", type="tool_result", content="widget widget widget")], 3,
                   toolUseResult=dict(stdout="widget widget widget")),
            claude("assistant", [dict(type="text", text="The widget crash came from a null size.")], 4),
            claude("user", "<task-notification>widget</task-notification>", 5, origin=dict(kind="task-notification")),
            claude("user", 'Then say "hi there" in the виджет footer.', 6, origin=dict(kind="human")),
        ], age=100)
        write(self.claude / "projects" / "D--other" / (OTHER_ID + ".jsonl"), [
            claude("user", "Unrelated: tune the loader.", 1, session=OTHER_ID, cwd="D:\\other"),
            claude("assistant", [dict(type="text", text="Loader tuned, one widget mention.")], 2, session=OTHER_ID, cwd="D:\\other"),
        ], age=200)
        write(project / (OLD_ID + ".jsonl"), [claude("user", "Ancient widget talk.", 1, session=OLD_ID)], age=60 * 86400)
        write(self.codex / "sessions" / "2026" / "12" / "03" / ("rollout-2026-12-03T01-00-00-%s.jsonl" % CODEX_ID), [
            codex("session_meta", dict(id=CODEX_ID, cwd="D:\\proj\\sub")),
            codex("response_item", dict(type="message", role="developer", content=[dict(type="input_text", text="widget rules")])),
            codex("response_item", dict(type="message", role="user", content=[dict(type="input_text", text=
                  "# AGENTS.md instructions for D:\\proj\n\n<INSTRUCTIONS>widget</INSTRUCTIONS>")])),
            codex("turn_context", dict(model="gpt-6.2-sol", cwd="D:\\proj\\sub")),
            codex("response_item", dict(type="message", role="user", content=[dict(type="input_text", text="Add a WIDGET flag.")]), 1),
            codex("event_msg", dict(type="user_message", message="Add a WIDGET flag."), 1),
            codex("response_item", dict(type="custom_tool_call_output", call_id="c", output="widget widget")),
            codex("response_item", dict(type="message", role="assistant", content=[dict(type="output_text", text="Done.")]), 2),
        ], age=300)

    def task(self, name, prompt, answer, age):
        self.logs.mkdir(exist_ok=True)
        (self.logs / (name + ".meta")).write_text("state=done\nengine=codex\nmodel=m\ndir=D:/work/%s\n" % name, encoding="utf-8")
        (self.logs / (name + ".original.prompt")).write_text(prompt, encoding="utf-8")
        log = ["", "========== [run] 2026-12-03 00:00:00 | task=%s engine=codex session= ==========" % name, "> PROMPT:",
               prompt, MARK, '{"type":"item.completed","text":"widget widget widget"}', MARK, answer]
        (self.logs / (name + ".log")).write_text("\n".join(log) + "\n", encoding="utf-8")
        for path in self.logs.glob(name + ".*"):
            os.utime(str(path), (NOW - age, NOW - age))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["sessions"] + list(argv))
        return code, out.getvalue(), err.getvalue()

    def rows(self, *argv):
        code, out, err = self.run_cli(*(argv + ("--json",)))
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_listing_is_newest_first_with_counts_titles_and_commands(self):
        rows = self.rows()
        self.assertEqual([(row["engine"], row["id"]) for row in rows], [
            ("claude", CLAUDE_ID), ("claude", OTHER_ID), ("codex", CODEX_ID), ("neoxider", "alpha-task"), ("neoxider", "beta-task")])
        first = rows[0]
        self.assertEqual((first["title"], first["cwd"], first["messages"]), ("Widget refactor", "D:\\proj", 3))
        self.assertEqual(first["command"], "neoxider transcript --session %s -e claude -n 40" % CLAUDE_ID)
        self.assertEqual([row["messages"] for row in rows[1:]], [2, 2, 2, 2])
        self.assertEqual(rows[2]["cwd"], "D:\\proj\\sub")
        self.assertEqual((rows[3]["title"], rows[3]["cwd"]), ("Wire the widget panel", "D:/work/alpha-task"))
        self.assertEqual(rows[3]["command"], "neoxider transcript alpha-task -n 40")
        self.assertEqual([row["messages"] for row in self.rows("--role", "user")], [2, 1, 1, 1, 1])
        self.assertEqual(len(self.rows("-n", "2")), 2)
        code, out, err = self.run_cli()
        self.assertIn("Recent sessions (all engines, since 30d): 5 shown of 5", out)
        self.assertIn("Widget refactor · D:\\proj", out)

    def test_search_counts_only_transcript_text_and_ranks_by_hits(self):
        rows = self.rows("widget", "-n", "0")
        self.assertEqual([(row["id"], row["hits"]) for row in rows],
                         [("alpha-task", 4), (CLAUDE_ID, 2), (OTHER_ID, 1), (CODEX_ID, 1)])
        claude_row = rows[1]
        self.assertEqual([item["role"] for item in claude_row["snippets"]], ["user", "assistant"])
        self.assertIn("WIDGET crash", claude_row["snippets"][0]["text"])
        self.assertNotIn("system-reminder", json.dumps(rows))
        self.assertEqual(claude_row["title"], "Widget refactor")
        self.assertEqual(rows[3]["command"], "neoxider transcript --session %s -e codex -n 40" % CODEX_ID)

    def test_search_filters(self):
        self.assertEqual([row["id"] for row in self.rows("widget", "-e", "claude")], [CLAUDE_ID, OTHER_ID])
        self.assertEqual([(row["id"], row["hits"]) for row in self.rows("widget", "--role", "user", "-e", "claude")], [(CLAUDE_ID, 1)])
        self.assertEqual([row["id"] for row in self.rows("widget", "--project", "other")], [OTHER_ID])
        self.assertEqual([row["id"] for row in self.rows("widget", "--project", "D:\\proj")], [CLAUDE_ID, CODEX_ID])
        self.assertNotIn(OLD_ID, [row["id"] for row in self.rows("widget", "-n", "0")])
        self.assertIn(OLD_ID, [row["id"] for row in self.rows("widget", "--since", "all", "-n", "0")])
        self.assertEqual(self.rows("no-such-word-anywhere"), [])

    def test_newest_first_scan_stops_at_n(self):
        rows = self.rows("widget", "-n", "2")
        self.assertEqual([row["id"] for row in rows], [CLAUDE_ID, OTHER_ID])
        code, out, err = self.run_cli("widget", "-n", "2")
        self.assertIn("The 2 newest sessions matching \"widget\"", out)
        self.assertIn("> neoxider transcript --session %s -e claude -n 40" % CLAUDE_ID, out)

    def test_unicode_case_quotes_and_regex(self):
        self.assertEqual([row["id"] for row in self.rows("ВИДЖЕТ")], [CLAUDE_ID])
        self.assertEqual([row["id"] for row in self.rows('say "hi there"')], [CLAUDE_ID])
        self.assertEqual([(row["id"], row["hits"]) for row in self.rows("--regex", r"null\s+size")], [(CLAUDE_ID, 1)])

    def test_lines_across_chunk_boundaries(self):
        with mock.patch.object(sessions, "CHUNK", 64):
            self.assertEqual([(row["id"], row["hits"]) for row in self.rows("widget", "-e", "claude", "-n", "0")],
                             [(CLAUDE_ID, 2), (OTHER_ID, 1)])

    def test_read_only(self):
        def snapshot():
            return {str(path): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else b"") for path in self.home.rglob("*")}
        before = snapshot()
        self.run_cli()
        self.run_cli("widget", "-n", "0")
        self.assertEqual(before, snapshot())

    def test_bad_options_and_help(self):
        for argv in (("--role", "bot"), ("-e", "kimi"), ("--regex",), ("--regex", "("), ("--since", "0"), ("-n", "x")):
            self.assertEqual(self.run_cli(*argv)[0], 1, argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["help", "sessions"]), 0)
        self.assertIn("Usage: neoxider sessions", out.getvalue())

    def test_terminal_safe_text(self):
        self.assertEqual(sessions.clean("a\x1b[31mred\x1b[0m\r\nb\x07c"), "a red b c")


if __name__ == "__main__":
    unittest.main()
