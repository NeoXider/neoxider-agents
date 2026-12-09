"""C1 dialog journal + S3 hot write path: pump-fed records, coalescing,
redaction, ACP tool ids, live sidecar (no periodic .meta rewrites)."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents.dialog import DialogJournal
from neoxider_agents.logs import TailWriter, prune_task
from neoxider_agents.output import OutputFilter
from neoxider_agents.runtime import Turn
from neoxider_agents.state import Store
from activity import activity_writer, close_activity_writers


class Provider:
    def __init__(self, engine):
        self.engine = engine


def line(event):
    return json.dumps(event, ensure_ascii=False) + "\n"


class DialogCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dialog-")
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(close_activity_writers)
        self.folder = Path(self.temp.name)
        self.store = Store(self.folder / "logs")
        self.work = self.folder / "work"
        self.work.mkdir()
        self.store.update("task", engine="claude", dir=str(self.work), state="running")

    def pump(self, engine, lines, prompt="Fix it"):
        turn = Turn(self.store, "task", Provider(engine), "model", "", str(self.work), "", prompt)
        journal = turn._ensure_dialog()
        journal.begin_turn(prompt)
        filt = OutputFilter(engine, "task", self.store.root)
        with TailWriter(self.store.path("task", ".log")) as log:
            for raw in lines:
                turn._line(raw if raw.endswith("\n") else raw + "\n", log, filt)
        journal.turn_end("done", 0, "")
        return journal, filt

    def records(self, journal=None):
        journal = journal or DialogJournal(self.store, "task")
        return journal.records()

    def raw(self):
        return self.store.path("task", ".dialog.jsonl").read_text(encoding="utf-8")


class ClaudePumpTests(DialogCase):
    def test_claude_stream_coalesces_and_redacts(self):
        thinking = "secret plan xyz"
        events = [
            {"type": "stream_event", "event": {"type": "message_start"}},
            {"type": "stream_event", "event": {"type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": thinking}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "Hel"}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "lo "}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "world"}}},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Hello world"},
                {"type": "tool_use", "id": "call1", "name": "Bash",
                 "input": {"command": "echo token=SUPERSECRETVALUE"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "call1", "content": "TOOLBODYSECRET"}]}},
            {"type": "stream_event", "event": {"type": "message_start"}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "Done"}}},
        ]
        from neoxider_agents.lifecycle import TERSE
        self.pump("claude", [line(e) for e in events], prompt="Fix it" + TERSE)
        records = self.records()
        self.assertEqual([r["seq"] for r in records], list(range(1, len(records) + 1)))
        self.assertTrue(all(r["turn"] == 0 for r in records))
        self.assertTrue(all(isinstance(r["at"], float) for r in records))

        user = records[0]
        self.assertEqual(user["kind"], "user")
        self.assertEqual(user["text"], "Fix it")
        self.assertEqual(user["source"], "run")
        self.assertNotIn("sequence", user)

        thinking_records = [r for r in records if r["kind"] == "thinking"]
        self.assertEqual(len(thinking_records), 1)
        self.assertEqual(thinking_records[0]["chars"], len(thinking))
        self.assertNotIn("text", thinking_records[0])

        assistants = [r for r in records if r["kind"] == "assistant"]
        self.assertEqual([r["text"] for r in assistants], ["Hello world", "Done"])
        self.assertEqual([r["final"] for r in assistants], [False, True])

        tools = [r for r in records if r["kind"] == "tool"]
        self.assertEqual([t["id"] for t in tools], ["call1", "call1"])
        self.assertEqual(tools[0]["status"], "running")
        self.assertFalse(tools[0]["update"])
        self.assertEqual(tools[1]["status"], "ok")
        self.assertTrue(tools[1]["update"])
        self.assertEqual(tools[1]["name"], "Bash")
        self.assertLessEqual(len(tools[0]["arg"]), 300)

        self.assertEqual(records[-1]["kind"], "turn_end")
        self.assertEqual(records[-1]["state"], "done")
        raw = self.raw()
        self.assertNotIn(thinking, raw)
        self.assertNotIn("SUPERSECRETVALUE", raw)
        self.assertNotIn("TOOLBODYSECRET", raw)
        self.assertIn("[REDACTED]", raw)


class CodexPumpTests(DialogCase):
    def test_codex_items_tool_and_thinking_marker(self):
        events = [
            {"type": "item.started", "item": {"type": "reasoning", "id": "r1", "text": "hidden reasoning"}},
            {"type": "item.started", "item": {"type": "command_execution", "id": "cmd1", "command": "ls -la"}},
            {"type": "item.completed", "item": {"type": "command_execution", "id": "cmd1",
                "command": "ls -la", "exit_code": 0, "status": "completed"}},
            {"type": "item.updated", "item": {"type": "agent_message", "id": "m1", "text": "part"}},
            {"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": "partial answer"}},
        ]
        self.pump("codex", [line(e) for e in events])
        records = self.records()
        assistants = [r for r in records if r["kind"] == "assistant"]
        self.assertEqual([(r["text"], r["final"]) for r in assistants], [("partial answer", True)])
        thinking = [r for r in records if r["kind"] == "thinking"]
        self.assertEqual([t["chars"] for t in thinking], [len("hidden reasoning")])
        tools = [r for r in records if r["kind"] == "tool"]
        self.assertEqual([t["id"] for t in tools], ["cmd1", "cmd1"])
        self.assertEqual(tools[0]["status"], "running")
        self.assertEqual((tools[1]["status"], tools[1]["exit"], tools[1]["update"]), ("ok", 0, True))
        self.assertIsNotNone(tools[1]["duration"])
        self.assertNotIn("hidden reasoning", self.raw())


class AcpTests(DialogCase):
    def test_acp_adapter_emits_tool_call_ids(self):
        from neoxider_agents import acp
        emitted = []
        process = mock.Mock()
        process.stdin = io.BytesIO()
        adapter = acp.Adapter(process)
        adapter.prompting = True
        with mock.patch.object(acp, "emit", emitted.append):
            adapter.handle({"method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call", "toolCallId": "tc1", "title": "Read",
                "rawInput": {"path": "a.py"}, "status": "in_progress"}}})
            adapter.handle({"method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call_update", "toolCallId": "tc1", "title": "Read",
                "rawInput": {"path": "a.py"}, "status": "completed"}}})
        tools = [e for e in emitted if e["type"] == "tool_use"]
        self.assertEqual([t["toolCallId"] for t in tools], ["tc1", "tc1"])
        self.assertEqual([t["part"]["toolCallId"] for t in tools], ["tc1", "tc1"])
        self.assertFalse(tools[0]["update"])
        self.assertTrue(tools[1]["update"])

        journal = DialogJournal(self.store, "task")
        journal.begin_turn("look")
        for event in tools:
            journal.feed(event)
        journal.turn_end("done", 0, "")
        records = [r for r in self.records(journal) if r["kind"] == "tool"]
        self.assertEqual([(t["id"], t["status"], t["update"]) for t in records],
                         [("tc1", "running", False), ("tc1", "ok", True)])


class JournalPersistenceTests(DialogCase):
    def test_seq_and_turn_persist_across_instances(self):
        first = DialogJournal(self.store, "task")
        first.begin_turn("one")
        first.turn_end("done", 0, "")
        second = DialogJournal(self.store, "task")
        second.begin_turn("two", source="send", sequence=3)
        second.turn_end("done", 0, "")
        users = [r for r in self.records(second) if r["kind"] == "user"]
        self.assertEqual([(u["turn"], u["source"], u.get("sequence")) for u in users],
                         [(0, "run", None), (1, "send", 3)])

    def test_envelope_unwrapped(self):
        journal = DialogJournal(self.store, "task")
        journal.begin_turn("Message #7:\nhello there")
        users = [r for r in self.records(journal) if r["kind"] == "user"]
        self.assertEqual(users[0]["text"], "hello there")
        self.assertEqual(users[0]["sequence"], 7)

    def test_user_dedupe_by_sequence_and_text_turn(self):
        journal = DialogJournal(self.store, "task")
        journal.begin_turn("same text", sequence=7)
        journal.user("same text", source="send", sequence=7)  # replay: same sequence
        journal.user("same text", source="send", sequence=8)  # replay: identical text+turn
        users = [r for r in self.records(journal) if r["kind"] == "user"]
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["sequence"], 7)

    def test_turn_advances_after_missing_turn_end(self):
        first = DialogJournal(self.store, "task")
        first.begin_turn("one")
        first.feed({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}})
        first.flush()  # killed owner: no turn_end ever written
        second = DialogJournal(self.store, "task")
        second.begin_turn("two", source="send")
        users = [r for r in self.records(second) if r["kind"] == "user"]
        self.assertEqual([(u["text"], u["turn"]) for u in users], [("one", 0), ("two", 1)])

    def test_git_hashes_preserved_secrets_redacted(self):
        journal = DialogJournal(self.store, "task")
        h40 = "0123456789abcdef" * 2 + "01234567"
        h64 = "0123456789abcdef" * 4
        journal.user("commit %s tree %s token=SUPERSECRETVALUE" % (h40, h64), source="run")
        record = self.records(journal)[0]
        self.assertIn(h40, record["text"])
        # 64-char hex stays masked: a 256-bit key looks the same as a SHA-256 object id.
        self.assertNotIn(h64, record["text"])
        self.assertIn("[REDACTED]", record["text"])
        self.assertNotIn("SUPERSECRETVALUE", record["text"])

    def test_journal_survives_prune(self):
        journal = DialogJournal(self.store, "task")
        journal.begin_turn("keep me")
        journal.turn_end("done", 0, "")
        atomic = self.store.path("task", ".log")
        atomic.write_text("raw log\n", encoding="utf-8")
        self.store.update("task", state="done")
        self.assertTrue(prune_task(self.store, "task", force=True))
        self.assertFalse(atomic.exists())
        self.assertTrue(self.store.path("task", ".dialog.jsonl").is_file())
        self.assertEqual(self.records(journal)[0]["text"], "keep me")


class HotPathTests(DialogCase):
    def test_streaming_writes_live_sidecar_not_meta(self):
        updates = []
        original = self.store.update

        def counting(name, **fields):
            updates.append(fields)
            return original(name, **fields)

        self.store.update = counting
        events = [{"type": "stream_event", "event": {"type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "word%d " % i}}} for i in range(12)]
        turn = Turn(self.store, "task", Provider("claude"), "model", "", str(self.work), "", "prompt")
        filt = OutputFilter("claude", "task", self.store.root)
        with TailWriter(self.store.path("task", ".log")) as log:
            for event in events:
                turn._line(line(event), log, filt)
        heartbeat = [u for u in updates if "last_activity" in u or "partial_result" in u or "activity_epoch" in u]
        self.assertEqual(heartbeat, [])
        live = json.loads(self.store.path("task", ".live.json").read_text(encoding="utf-8"))
        self.assertIn("activity_epoch", live)
        self.assertIn("word0", live["partial_result"])
        self.assertIn("tokens", live)
        meta = self.store.read("task")
        self.assertNotIn("word0", meta.get("partial_result", ""))

    def test_activity_writer_coalesces_only_identical_deltas(self):
        target = self.store.path("task", ".activity.jsonl")
        writer = activity_writer(target)
        results = [writer.write_digest("text", "same delta", "claude") for _ in range(3)]
        self.assertEqual(results, [True, False, False])
        # Distinct same-kind rows within 1s each get their own row.
        self.assertTrue(writer.write_digest("text", "distinct read a.py", "claude"))
        self.assertTrue(writer.write_digest("text", "distinct read b.py", "claude"))
        self.assertTrue(writer.write_digest("tool", "ran", "claude"))
        rows = [json.loads(x) for x in target.read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual([(r["kind"], r["detail"]) for r in rows],
                         [("text", "same delta"), ("text", "distinct read a.py"),
                          ("text", "distinct read b.py"), ("tool", "ran")])

    def test_one_json_parse_per_line_in_pump(self):
        turn = Turn(self.store, "task", Provider("codex"), "model", "", str(self.work), "", "prompt")
        filt = OutputFilter("codex", "task", self.store.root)
        raw = line({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": "hello"}})
        real = json.loads
        calls = []

        def counting(text, *args, **kwargs):
            calls.append(text)
            return real(text, *args, **kwargs)

        with TailWriter(self.store.path("task", ".log")) as log:
            with mock.patch("neoxider_agents.runtime.json.loads", counting):
                turn._line(raw, log, filt)
        self.assertEqual(len(calls), 1)
        self.assertEqual(filt.last_event["item"]["id"], "m1")


if __name__ == "__main__":
    unittest.main()
