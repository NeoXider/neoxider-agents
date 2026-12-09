#!/usr/bin/env python3
"""tests/test_gui.py — zero-dependency regression tests for gui.py's pure-logic pieces.

Philosophy: Python stdlib `unittest` only — no pytest, no third-party test deps, matching this
project's "zero dependencies" philosophy.

gui.py is a single script, not an importable package, so it's loaded via importlib from its
file path with the repo root added to sys.path. Its module-level code only does read-only,
side-effect-free work (constant assignments + globbing providers/*/provider.json and computing
HERE/LOGDIR path strings) -- it does NOT bind a network port or write to LOGDIR at import time
(that only happens inside main(), guarded by `if __name__ == "__main__":`). So a plain import is
safe; we still monkeypatch LOGDIR/PROVIDERS_DIR/LOCALES_DIR to scratch temp dirs before any test
that exercises functions which touch those paths, so tests never read/write the user's real
~/.claude/agent-cli-logs. The port-selection tests (choose_port/is_our_panel) do bind an
ephemeral 127.0.0.1 port of their own — never a fixed one, and never the panel's default 8765.

Run:
    python tests/test_gui.py
    python -m unittest tests.test_gui          (from the repo root)
    python -m unittest discover tests
"""
import importlib.util
import io
import json
import logging
import glob
import os
import socket
import sys
import tempfile
import shutil
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
GUI_PATH = os.path.join(REPO_ROOT, "gui.py")


def _load_gui_module():
    """Import gui.py by file path (it's a standalone script, not a package on sys.path)."""
    spec = importlib.util.spec_from_file_location("cli_agents_gui", GUI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Import once for the whole test module -- module-level code in gui.py is read-only (see
# docstring above), so this does not bind a port or write to the real LOGDIR.
gui = _load_gui_module()


class ToGitBashPathTests(unittest.TestCase):
    def test_windows_forward_slash_drive_path(self):
        self.assertEqual(gui.to_git_bash_path("C:/Git/CoreAI"), "/c/Git/CoreAI")

    def test_windows_backslash_drive_path(self):
        self.assertEqual(gui.to_git_bash_path("C:\\Git\\CoreAI"), "/c/Git/CoreAI")

    def test_already_unix_path_passes_through(self):
        self.assertEqual(gui.to_git_bash_path("/c/Git/CoreAI"), "/c/Git/CoreAI")

    def test_empty_string_passes_through(self):
        self.assertEqual(gui.to_git_bash_path(""), "")

    def test_none_like_falsy_input_passes_through(self):
        # to_git_bash_path does `p or ""` internally, so None is also accepted defensively.
        self.assertEqual(gui.to_git_bash_path(None), "")

    def test_lowercases_drive_letter(self):
        self.assertEqual(gui.to_git_bash_path("D:/Foo/Bar"), "/d/Foo/Bar")


class EffStateTests(unittest.TestCase):
    """GUI state comes from core lifecycle.effective() (B3); pid_alive stays a probe helper."""

    def _eff(self, meta, alive):
        with mock.patch("neoxider_agents.lifecycle.owner_alive", return_value=alive):
            return gui.eff_state("some-task", meta)

    def test_running_with_stale_activity_and_dead_owner_is_stalled(self):
        meta = {"state": "running", "activity_epoch": str(gui.time.time() - gui.STALE_SEC - 1)}
        self.assertEqual(self._eff(meta, False), "stalled")

    def test_running_with_dead_owner_and_core_version_reconciles_to_stopped(self):
        self.assertEqual(self._eff({"state": "running", "core_version": "2"}, False), "stopped")

    def test_running_with_live_owner_and_silent_log_is_idle(self):
        meta = {"state": "running", "activity_epoch": str(gui.time.time() - gui.STALE_SEC - 1)}
        self.assertEqual(self._eff(meta, True), "idle")

    def test_running_with_live_owner_and_fresh_log_is_running(self):
        meta = {"state": "running", "activity_epoch": str(gui.time.time() - 3)}
        self.assertEqual(self._eff(meta, True), "running")

    def test_idle_counts_as_live(self):
        self.assertIn("idle", gui.LIVE_STATES)
        self.assertIn("running", gui.LIVE_STATES)

    def test_pid_alive_returns_none_when_no_pid_recorded(self):
        self.assertIsNone(gui.pid_alive({}))
        self.assertIsNone(gui.pid_alive({"pid": "", "winpid": ""}))
        self.assertIsNone(gui.pid_alive({"winpid": "not-a-number", "pid": "also-not"}))

    def test_pid_alive_says_this_very_process_is_alive(self):
        meta = {"winpid": str(os.getpid())} if os.name == "nt" else {"pid": str(os.getpid())}
        self.assertTrue(gui.pid_alive(meta))

    def test_pid_alive_says_an_impossible_pid_is_dead(self):
        meta = {"winpid": "4294967294"} if os.name == "nt" else {"pid": "4194303"}
        self.assertIs(gui.pid_alive(meta), False)

    def test_other_states_pass_through_unchanged(self):
        for st in ("done", "waiting", "error", "stalled", "?", "limited", "silent"):
            with self.subTest(state=st):
                self.assertEqual(self._eff({"state": st}, False), st)

    def test_missing_state_key_defaults_to_stalled_in_core(self):
        self.assertEqual(self._eff({}, False), "stalled")


class ActivityEmojiTests(unittest.TestCase):
    def test_done_state_maps_to_done_emoji(self):
        self.assertEqual(gui.activity_emoji("irrelevant-task-name", "done"), gui.ACT_BY_STATE["done"])

    def test_waiting_state_maps_to_waiting_emoji(self):
        self.assertEqual(gui.activity_emoji("irrelevant-task-name", "waiting"), gui.ACT_BY_STATE["waiting"])

    def test_error_state_maps_to_error_emoji(self):
        self.assertEqual(gui.activity_emoji("irrelevant-task-name", "error"), gui.ACT_BY_STATE["error"])

    def test_unknown_non_running_state_falls_back_to_bullet(self):
        self.assertEqual(gui.activity_emoji("irrelevant-task-name", "totally-unknown-state"), "•")

    def test_running_state_reads_log_for_activity_hint(self):
        # activity_emoji("running", ...) reads the task's log via read_log(name); point LOGDIR at
        # a scratch dir with a synthetic log whose last non-empty line hints at "editing".
        scratch = tempfile.mkdtemp()
        try:
            orig_logdir = gui.LOGDIR
            gui.LOGDIR = scratch
            try:
                name = "running-task"
                with open(os.path.join(scratch, name + ".log"), "w", encoding="utf-8") as f:
                    f.write("some earlier line\nediting src/main.py now\n")
                self.assertEqual(gui.activity_emoji(name, "running"), "✏️")  # editing emoji
            finally:
                gui.LOGDIR = orig_logdir
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


class TopicEmojiTests(unittest.TestCase):
    def test_title_matching_bug_topic(self):
        self.assertEqual(gui.topic_emoji("please fix bug in the parser"), "\U0001f41b")  # bug emoji

    def test_title_matching_nothing_falls_back_to_default(self):
        self.assertEqual(gui.topic_emoji("something entirely unrelated to any keyword list xyz"), "\U0001f4dd")

    def test_empty_title_falls_back_to_default(self):
        self.assertEqual(gui.topic_emoji(""), "\U0001f4dd")

    def test_none_title_falls_back_to_default(self):
        self.assertEqual(gui.topic_emoji(None), "\U0001f4dd")

    def test_russian_keyword_matches_same_topic(self):
        # TOPIC_RULES intentionally mixes Russian and English keywords in the same bucket.
        self.assertEqual(gui.topic_emoji("исправ баг в модуле"), "\U0001f41b")


class ListLocalesTests(unittest.TestCase):
    """list_locales() globs LOCALES_DIR/*.json -- easily testable by monkeypatching LOCALES_DIR
    to a scratch directory with synthetic locale files."""

    def test_lists_locales_from_scratch_dir(self):
        scratch = tempfile.mkdtemp()
        try:
            with open(os.path.join(scratch, "en.json"), "w", encoding="utf-8") as f:
                json.dump({"_label": "English"}, f)
            with open(os.path.join(scratch, "xx.json"), "w", encoding="utf-8") as f:
                json.dump({"_label": "Xylophonic"}, f)
            # non-json file should be ignored
            with open(os.path.join(scratch, "notes.txt"), "w", encoding="utf-8") as f:
                f.write("not a locale")

            orig = gui.LOCALES_DIR
            gui.LOCALES_DIR = scratch
            try:
                result = gui.list_locales()
            finally:
                gui.LOCALES_DIR = orig

            codes = sorted(r["code"] for r in result)
            self.assertEqual(codes, ["en", "xx"])
            labels = {r["code"]: r["label"] for r in result}
            self.assertEqual(labels["en"], "English")
            self.assertEqual(labels["xx"], "Xylophonic")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def test_malformed_locale_file_is_skipped_not_raised(self):
        scratch = tempfile.mkdtemp()
        try:
            with open(os.path.join(scratch, "broken.json"), "w", encoding="utf-8") as f:
                f.write("{not valid json")
            orig = gui.LOCALES_DIR
            gui.LOCALES_DIR = scratch
            try:
                result = gui.list_locales()  # must not raise
            finally:
                gui.LOCALES_DIR = orig
            self.assertEqual(result, [])
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def test_missing_locales_dir_returns_empty_list(self):
        orig = gui.LOCALES_DIR
        gui.LOCALES_DIR = os.path.join(tempfile.gettempdir(), "definitely-does-not-exist-xyz-123")
        try:
            self.assertEqual(gui.list_locales(), [])
        finally:
            gui.LOCALES_DIR = orig


class ServeStaticTraversalGuardTests(unittest.TestCase):
    """gui.H._serve_static is a method on the BaseHTTPRequestHandler subclass `H`. It's awkward
    to unit test through a real HTTP request (that needs a live socket/server), but the method
    itself only touches `self._send` (which we can stub) and pure path logic -- it never touches
    self.rfile/self.wfile/etc. directly. So we construct a bare instance via H.__new__(H) (this
    skips BaseHTTPRequestHandler.__init__, which would otherwise try to read a real request from
    a socket) and hand it a fake `self` stand-in with a stub `_send` that records calls, then call
    the *unbound* function `gui.H._serve_static` with that stand-in as `self`. This avoids any
    real socket/server and does not require modifying gui.py.
    """

    def _make_fake_handler(self):
        calls = []

        class FakeHandler:
            def _send(fake_self, code, body, ctype="application/json"):
                calls.append({"code": code, "body": body, "ctype": ctype})

        return FakeHandler(), calls

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        # legitimate file inside the served root
        with open(os.path.join(self.scratch, "style.css"), "w", encoding="utf-8") as f:
            f.write("body { color: red; }")
        # a "secret" file OUTSIDE the served root, in the parent dir, to target via traversal
        self.outside_dir = tempfile.mkdtemp()
        with open(os.path.join(self.outside_dir, "secret.txt"), "w", encoding="utf-8") as f:
            f.write("top secret")

    def tearDown(self):
        shutil.rmtree(self.scratch, ignore_errors=True)
        shutil.rmtree(self.outside_dir, ignore_errors=True)

    def test_legitimate_path_is_served_200(self):
        fake_self, calls = self._make_fake_handler()
        gui.H._serve_static(fake_self, self.scratch, "style.css")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["code"], 200)
        self.assertIn(b"color: red", calls[0]["body"])

    def test_directory_traversal_via_dotdot_is_rejected_403(self):
        fake_self, calls = self._make_fake_handler()
        # try to escape `scratch` and read a file from its parent via ../
        traversal_rel = "../" + os.path.basename(self.outside_dir) + "/secret.txt"
        gui.H._serve_static(fake_self, self.scratch, traversal_rel)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["code"], 403)

    def test_absolute_path_traversal_is_rejected_403(self):
        fake_self, calls = self._make_fake_handler()
        secret_path = os.path.join(self.outside_dir, "secret.txt")
        gui.H._serve_static(fake_self, self.scratch, secret_path)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["code"], 403)

    def test_missing_file_within_root_is_404(self):
        fake_self, calls = self._make_fake_handler()
        gui.H._serve_static(fake_self, self.scratch, "does-not-exist.css")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["code"], 404)

    def test_windows_drive_path_is_404_not_500(self):
        fake_self, calls = self._make_fake_handler()
        gui.H._serve_static(fake_self, self.scratch, "D:/x")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["code"], 404)


class IsOurPanelTests(unittest.TestCase):
    """`agent.sh gui` used to treat ANY busy port as "the panel is already running" and open a
    browser tab at it -- even when the port belonged to an unrelated server (a WebSocket one, in
    the wild), which showed up as a broken tab and no panel. is_our_panel() is the identity check
    that now decides between "reuse it" and "move to the next free port"."""

    def _free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()          # closed again immediately: nothing is listening on p
        return p

    def test_nothing_listening_is_not_our_panel(self):
        self.assertFalse(gui.is_our_panel(self._free_port()))

    def test_port_available_agrees_that_a_free_port_is_free(self):
        self.assertTrue(gui.port_available(self._free_port()))

    def test_choose_port_uses_the_asked_port_when_free(self):
        p = self._free_port()
        self.assertEqual(gui.choose_port(p), (p, "asked"))

    def test_choose_port_moves_off_a_port_held_by_a_foreign_server(self):
        """A plain listening socket that never speaks HTTP stands in for the unrelated
        WebSocket server that was found squatting on 8765."""
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        busy = srv.getsockname()[1]
        try:
            port, how = gui.choose_port(busy)
            self.assertEqual(how, "moved")
            self.assertNotEqual(port, busy)
            self.assertGreater(port, busy)
        finally:
            srv.close()


class FmtDurTests(unittest.TestCase):
    """fmt_dur is the single human-duration formatter for the dialog view (per step and per
    tool call): 1.2s / 45s / 3m 20s / 1h 5m; no data -> empty string, never a made-up number."""

    def test_sub_ten_seconds_one_decimal(self):
        self.assertEqual(gui.fmt_dur(1.23), "1.2s")

    def test_whole_seconds_no_decimal(self):
        self.assertEqual(gui.fmt_dur(45), "45s")

    def test_minutes_and_seconds(self):
        self.assertEqual(gui.fmt_dur(200), "3m 20s")

    def test_round_minute_drops_zero_seconds(self):
        self.assertEqual(gui.fmt_dur(180), "3m")

    def test_hours(self):
        self.assertEqual(gui.fmt_dur(3900), "1h 5m")
        self.assertEqual(gui.fmt_dur(3600), "1h")

    def test_rounding_near_minute_boundary(self):
        self.assertEqual(gui.fmt_dur(59.6), "1m")

    def test_none_and_negative_are_empty(self):
        self.assertEqual(gui.fmt_dur(None), "")
        self.assertEqual(gui.fmt_dur(-3), "")
        self.assertEqual(gui.fmt_dur("junk"), "")


CURRENT_LOG = """
========== [run] 2026-08-12 10:00:00 | engine=codex model=sol dir=/c/x ==========
> PROMPT:
fix the tests
---------- output ----------
session id: 019ff
---------- output ----------
Done, all green.
"""

LEGACY_CODEX_LOG = """OpenAI Codex v0.130.0
--------
workdir: C:\\X
--------
user
fix the bug
thinking
I should look at the tests first
codex
Let me check.
exec
rg --files Assets
 succeeded in 1115ms:
Assets/a.cs
codex
Fixed it.
tokens used
12,345
"""


def _jsonl_log(objs):
    out = "\n========== [run] 2026-08-12 10:00:00 | engine=x model=y dir=/c/x ==========\n"
    out += "> PROMPT:\ndo it\n---------- output ----------\n"
    for o in objs:
        out += json.dumps(o) + "\n"
    return out


class ParseDialogTests(unittest.TestCase):
    """parse_dialog turns a raw .log into ordered steps; parse_output_blocks inside it handles
    every engine's flavour and ALWAYS degrades to raw text (never an exception, never empty)."""

    def test_current_format_steps_prompt_and_text(self):
        steps = gui.parse_dialog(CURRENT_LOG, log_mtime=0, now=0)
        self.assertEqual(len(steps), 1)
        st = steps[0]
        self.assertEqual(st["kind"], "run")
        self.assertEqual(st["ts"], "2026-08-12 10:00:00")
        self.assertEqual(st["prompt"], "fix the tests")
        self.assertEqual([b["type"] for b in st["blocks"]], ["text"])
        # launcher chrome (session id / activity echoes) is not part of the conversation
        self.assertNotIn("session id: 019ff", st["blocks"][0]["text"])
        self.assertIn("Done, all green.", st["blocks"][0]["text"])

    def test_leading_blank_line_creates_no_phantom_step(self):
        # hdr() writes a blank line before the first header; it must not become a 'log' step.
        steps = gui.parse_dialog(CURRENT_LOG, log_mtime=0, now=0)
        self.assertEqual([s["kind"] for s in steps], ["run"])

    def test_step_duration_from_next_header_and_mtime(self):
        log = CURRENT_LOG + """
========== [reply] 2026-08-12 10:05:00 | engine=codex model=sol dir=/c/x ==========
> ANSWER:
continue
---------- output ----------
More work done.
"""
        steps = gui.parse_dialog(log, log_mtime=gui._ts_epoch("2026-08-12 10:09:00"), now=0)
        self.assertEqual([s["kind"] for s in steps], ["run", "reply"])
        self.assertEqual(steps[0]["duration"], "5m")          # until the reply's header
        self.assertEqual(steps[1]["duration"], "4m")          # final step: until log mtime
        self.assertEqual(steps[1]["prompt"], "continue")
        self.assertEqual(steps[1]["prompt_label"], "ANSWER")

    def test_no_timestamps_means_no_duration(self):
        steps = gui.parse_dialog("just some raw text\n", log_mtime=0, now=0)
        self.assertEqual(steps[0]["duration"], "")
        self.assertIsNone(steps[0]["duration_s"])

    def test_legacy_codex_plaintext_blocks(self):
        steps = gui.parse_dialog(LEGACY_CODEX_LOG, log_mtime=0, now=0)
        self.assertEqual(len(steps), 1)
        st = steps[0]
        self.assertEqual(st["kind"], "log")  # no step headers in a legacy log
        self.assertEqual(st["prompt"], "fix the bug")  # the 'user' block becomes the prompt
        types = [b["type"] for b in st["blocks"]]
        self.assertEqual(types, ["thinking", "text", "tool", "text"])
        tool = st["blocks"][2]
        self.assertEqual(tool["name"], "exec")
        self.assertEqual(tool["arg"], "rg --files Assets")
        self.assertIn("Assets/a.cs", tool["result"])
        self.assertEqual(tool["dur_ms"], 1115)
        self.assertEqual(tool["duration"], "1.1s")
        # banner chrome and the 'tokens used' block are dropped
        blob = json.dumps(st, ensure_ascii=False)
        self.assertNotIn("OpenAI Codex v0.130.0", blob)
        self.assertNotIn("12,345", blob)

    def test_legacy_codex_wall_time_duration(self):
        self.assertEqual(gui._dur_ms_from_result("...output...\nWall time: 63.5 seconds"), 63500)

    def test_codex_jsonl_stream(self):
        log = _jsonl_log([
            {"type": "thread.started", "thread_id": "abc"},
            {"type": "item.completed", "item": {"type": "reasoning", "text": "thinking hard"}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "ls -la",
                                                "aggregated_output": "file1\nfile2", "exit_code": 0}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}},
        ])
        blocks = gui.parse_dialog(log, log_mtime=0, now=0)[0]["blocks"]
        self.assertEqual([b["type"] for b in blocks], ["thinking", "tool", "text"])
        self.assertEqual(blocks[1]["name"], "exec")
        self.assertEqual(blocks[1]["arg"], "ls -la")
        self.assertEqual(blocks[1]["result"], "file1\nfile2")
        blob = json.dumps(blocks)
        self.assertNotIn("abc", blob)  # thread.started is chrome, not rendered

    def test_kimi_jsonl_stream_tool_result_attached(self):
        log = _jsonl_log([
            {"role": "meta", "type": "session.resume_hint", "session_id": "ses_1"},
            {"role": "assistant", "content": "I will run it.",
             "tool_calls": [{"function": {"name": "Bash", "arguments": '{"cmd":"ls"}'}}]},
            {"role": "tool", "content": "file1"},
            {"role": "assistant", "content": "All done"},
        ])
        blocks = gui.parse_dialog(log, log_mtime=0, now=0)[0]["blocks"]
        self.assertEqual([b["type"] for b in blocks], ["text", "tool", "text"])
        self.assertEqual(blocks[1]["name"], "Bash")
        self.assertEqual(blocks[1]["result"], "file1")

    def test_claude_stream_json_envelope(self):
        log = _jsonl_log([
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "hmm"},
                {"type": "text", "text": "reading file"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/x.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "file body"}]}},
            {"type": "result", "subtype": "success"},
        ])
        blocks = gui.parse_dialog(log, log_mtime=0, now=0)[0]["blocks"]
        self.assertEqual([b["type"] for b in blocks], ["thinking", "text", "tool"])
        self.assertEqual(blocks[2]["name"], "Read")
        self.assertEqual(blocks[2]["result"], "file body")

    def test_unrecognised_format_falls_back_to_raw_text(self):
        junk = "\x00\x01 random\nbinary junk {{{\nnot json at all"
        steps = gui.parse_dialog(junk, log_mtime=0, now=0)  # must not raise
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["kind"], "log")
        self.assertEqual([b["type"] for b in steps[0]["blocks"]], ["text"])
        self.assertIn("binary junk", steps[0]["blocks"][0]["text"])

    def test_json_looking_prose_is_not_misparsed_as_a_stream(self):
        # an answer that merely CONTAINS a json line must stay plain text
        log = "\n========== [run] 2026-08-12 10:00:00 | e ==========\n> PROMPT:\np\n---------- output ----------\n"
        log += 'Here is the config: {"foo": 1, "bar": [2]}\nDone.\n'
        blocks = gui.parse_dialog(log, log_mtime=0, now=0)[0]["blocks"]
        self.assertEqual([b["type"] for b in blocks], ["text"])
        self.assertIn('"foo": 1', blocks[0]["text"])

    def test_empty_log_gives_no_steps(self):
        self.assertEqual(gui.parse_dialog("", log_mtime=0, now=0), [])
        self.assertEqual(gui.parse_dialog("\n\n", log_mtime=0, now=0), [])

    def test_parse_output_blocks_never_raises_on_none_like_input(self):
        self.assertEqual(gui.parse_output_blocks(""), [])


class DialogPayloadTests(unittest.TestCase):
    """dialog_payload backs GET /api/dialog: pagination over steps (default = the LAST
    _DIALOG_STEP_LIMIT), per-block size caps in the default payload, full=1 lifts both."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        self._orig = gui.LOGDIR
        gui.LOGDIR = self.scratch
        gui._DIALOG_CACHE.clear()

    def tearDown(self):
        gui.LOGDIR = self._orig
        gui._DIALOG_CACHE.clear()
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _write_task(self, name, log):
        with open(os.path.join(self.scratch, name + ".log"), "w", encoding="utf-8") as f:
            f.write(log)
        with open(os.path.join(self.scratch, name + ".meta"), "w", encoding="utf-8") as f:
            f.write("engine=codex\nmodel=sol\nstate=done\n")

    def test_payload_fields_and_single_step(self):
        self._write_task("t1", CURRENT_LOG)
        p = gui.dialog_payload("t1")
        self.assertEqual(p["name"], "t1")
        self.assertEqual(p["engine"], "codex")
        self.assertEqual(p["state"], "done")
        self.assertEqual(p["total_steps"], 1)
        self.assertFalse(p["has_more"])
        self.assertEqual(p["steps"][0]["i"], 0)
        self.assertEqual((p["handoff_from"], p["handoff_to"]), ("", ""))

    def test_default_payload_is_last_n_steps_with_has_more(self):
        log = ""
        for i in range(gui._DIALOG_STEP_LIMIT + 5):
            log += ("\n========== [run] 2026-08-12 10:%02d:00 | e ==========\n"
                    "> PROMPT:\nstep %d\n---------- output ----------\nout %d\n" % (i % 60, i, i))
        self._write_task("t2", log)
        p = gui.dialog_payload("t2")
        self.assertEqual(p["total_steps"], gui._DIALOG_STEP_LIMIT + 5)
        self.assertEqual(len(p["steps"]), gui._DIALOG_STEP_LIMIT)
        self.assertTrue(p["has_more"])
        self.assertEqual(p["offset"], 5)
        self.assertEqual(p["steps"][0]["prompt"], "step 5")  # the OLDEST shown is step 5
        pf = gui.dialog_payload("t2", full=True)
        self.assertEqual(len(pf["steps"]), gui._DIALOG_STEP_LIMIT + 5)
        self.assertFalse(pf["has_more"])
        self.assertEqual(pf["steps"][0]["prompt"], "step 0")

    def test_default_payload_caps_huge_blocks_full_does_not(self):
        # prose, not one opaque run: a long unbroken token is masked by the secret redactor
        big = ("word " * (gui._DIALOG_BLOCK_CAP // 5 + 100)).strip()
        log = ("\n========== [run] 2026-08-12 10:00:00 | e ==========\n"
               "> PROMPT:\np\n---------- output ----------\n" + big + "\n")
        self._write_task("t3", log)
        p = gui.dialog_payload("t3")
        b = p["steps"][0]["blocks"][0]
        self.assertTrue(b["truncated"])
        self.assertEqual(len(b["text"]), gui._DIALOG_BLOCK_CAP)
        pf = gui.dialog_payload("t3", full=True)
        self.assertEqual(len(pf["steps"][0]["blocks"][0]["text"]), len(big))
        self.assertNotIn("truncated", pf["steps"][0]["blocks"][0])

    def test_missing_log_is_empty_payload_not_exception(self):
        p = gui.dialog_payload("no-such-task")
        self.assertEqual(p["total_steps"], 0)
        self.assertEqual(p["steps"], [])

    def test_all_engines_keep_answers_after_tool_events_or_log_expiry(self):
        tool = json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}})
        answer = '{"type":"error","message":"literal answer"}'
        for engine in ("codex", "opencode", "claude", "kimi", "gemini", "devin", "junie"):
            with self.subTest(engine=engine):
                self._write_task(engine, CURRENT_LOG.replace("session id: 019ff", tool).replace("Done, all green.", answer))
                with open(os.path.join(self.scratch, engine + ".meta"), "w", encoding="utf-8") as handle:
                    handle.write("engine=%s\nstate=done\n" % engine)
                for suffix, value in ((".answer", answer), (".original.prompt", "fix the tests")):
                    with open(os.path.join(self.scratch, engine + suffix), "w", encoding="utf-8") as handle:
                        handle.write(value)
                payload = gui.dialog_payload(engine)
                self.assertEqual((payload["engine"], payload["steps"][0]["prompt"]), (engine, "fix the tests"))
                self.assertEqual([block["type"] for block in payload["steps"][0]["blocks"]], ["tool", "text"])
                self.assertEqual(payload["steps"][0]["blocks"][-1]["text"], answer)
                os.unlink(os.path.join(self.scratch, engine + ".log"))
                retained = gui.dialog_payload(engine, since=payload["revision"])
                self.assertEqual(retained["steps"][0]["prompt"], "fix the tests")
                self.assertEqual(retained["steps"][0]["blocks"], [{"type": "text", "text": answer}])

    def test_revision_skips_unchanged_payload_and_tracks_outcome_and_page(self):
        self._write_task("t", CURRENT_LOG)
        first = gui.dialog_payload("t", limit=30)
        unchanged = gui.dialog_payload("t", limit=30, since=first["revision"])
        self.assertTrue(unchanged["unchanged"])
        self.assertNotIn("steps", unchanged)
        self.assertIn("steps", gui.dialog_payload("t", limit=60, since=first["revision"]))
        with open(os.path.join(self.scratch, "t.meta"), "a", encoding="utf-8") as handle:
            handle.write("exit=17\nreason=provider stopped\n")
        changed = gui.dialog_payload("t", limit=30, since=first["revision"])
        self.assertNotEqual(changed["revision"], first["revision"])
        self.assertEqual(changed["outcome"]["exit"], "17")

    def test_claude_text_delta_appears_before_final_message(self):
        event = {"type": "stream_event", "event": {"type": "content_block_delta",
                 "delta": {"type": "text_delta", "text": "New answer"}}}
        blocks = gui.parse_dialog(_jsonl_log([event]), engine="claude")[0]["blocks"]
        self.assertEqual(blocks, [{"type": "text", "text": "New answer"}])

    def test_endpoint_serves_dialog_json(self):
        """H.do_GET for /api/dialog, driven through a fake handler (no real socket)."""
        self._write_task("t4", CURRENT_LOG)
        sent = {}

        class FakeHandler:
            path = "/api/dialog?task=t4"
            client_address = ("127.0.0.1", 4242)
            headers = {"Host": "127.0.0.1:8765"}
            _reject_unauthorized = gui.H._reject_unauthorized

            def _send(self, code, body, ctype="application/json"):
                sent["code"] = code
                sent["body"] = body

        gui.H.do_GET(FakeHandler())
        self.assertEqual(sent["code"], 200)
        data = json.loads(sent["body"])
        self.assertEqual(data["name"], "t4")
        self.assertEqual(data["records"][0]["kind"], "user")
        self.assertEqual(data["records"][0]["text"], "fix the tests")
        self.assertIn("Done, all green.", data["records"][-1]["text"])
        self.assertIn("supports_interrupt", data["capabilities"])

    def test_endpoint_requires_task_param(self):
        sent = {}

        class FakeHandler:
            path = "/api/dialog"
            client_address = ("127.0.0.1", 4242)
            headers = {"Host": "127.0.0.1:8765"}
            _reject_unauthorized = gui.H._reject_unauthorized

            def _send(self, code, body, ctype="application/json"):
                sent["code"] = code
                sent["body"] = body

        gui.H.do_GET(FakeHandler())
        self.assertEqual(sent["code"], 400)


class DoctorTests(unittest.TestCase):
    """Doctor snapshots are structured, cache-first, and never replace good data with errors."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        self.orig_cache = dict(gui._CACHE)
        self.orig_path = gui.DOCTOR_CACHE_FILE
        self.orig_start = gui._start_doctor_refresh
        self.orig_run = gui.run_sync
        gui._CACHE.clear()
        gui.DOCTOR_CACHE_FILE = os.path.join(self.scratch, "doctor.json")

    def tearDown(self):
        gui._CACHE.clear(); gui._CACHE.update(self.orig_cache)
        gui.DOCTOR_CACHE_FILE = self.orig_path
        gui._start_doctor_refresh = self.orig_start
        gui.run_sync = self.orig_run
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _payload(self):
        return {"generated_at": 1, "raw": "raw doctor", "deep_engines": ["codex"], "engines": [
            {"engine": "codex", "version": "1", "available": True, "login": "ok", "state": "ok",
             "limits": {"plan_type": "pro", "primary": {"used_percent": 42, "window_minutes": 300,
                        "resets_at": 2_000_000_000}}, "note": ""},
            {"engine": "claude", "version": "2", "available": True, "login": "CLI ok", "state": "ok",
             "limits": None, "usage": {"source": "local_transcripts", "estimated": True,
                       "windows": [{"label": "5h", "input_output_tokens": 1200, "cache_tokens": 3400}]},
             "note": "Local transcript estimate."}]}

    def test_parses_legacy_doctor_text_into_engine_and_limit_rows(self):
        got = gui.parse_doctor_text("=== engines (CLI) ===\n  codex     ok   1.0\n  codex     auth ok\n"
                                    "=== codex rate limits (latest session) ===\n"
                                    "  primary   [####------]   42% (window 5h) resets in 1h02m\n")
        self.assertEqual(got["engines"][0]["engine"], "codex")
        self.assertEqual(got["engines"][0]["limits"]["windows"][0]["used_percent"], 42.0)

    def test_cache_first_loads_persistent_snapshot_and_starts_refresh_without_waiting(self):
        hit = {"value": self._payload(), "at": 1}
        gui._save_doctor_cache(hit)
        calls = []
        gui._start_doctor_refresh = lambda force=False: calls.append(force) or True
        got = gui.doctor_cached_only(refresh=True)
        self.assertTrue(got["cached"])
        self.assertEqual(got["engines"][0]["engine"], "codex")
        self.assertEqual(calls, [False])

    def test_timeout_only_cache_is_ignored_on_open(self):
        snapshot = {**self._payload(), "engines": [{"engine": "codex", "state": "timeout", "available": None}]}
        gui._save_doctor_cache({"value": snapshot, "at": gui.time.time()})
        calls = []
        gui._start_doctor_refresh = lambda force=False: calls.append(force) or True
        self.assertFalse(gui.doctor_cached_only(refresh=True)["cached"])
        self.assertEqual(calls, [False])
        gui.run_sync = lambda args, timeout=0: json.dumps(snapshot)
        with self.assertRaises(ValueError):
            gui._compute_doctor()

    def test_partial_refresh_keeps_last_reported_windows(self):
        gui._CACHE["doctor"] = {"value": self._payload(), "at": 0}
        rows = [{"engine": "codex", "state": "timeout", "available": None}, self._payload()["engines"][1]]
        gui.run_sync = lambda args, timeout=0: json.dumps({**self._payload(), "engines": rows})
        gui._refresh_doctor_worker()
        restored = gui.doctor_cached_only()["engines"][0]["limits"]
        self.assertEqual(restored["source"], "doctor_cache")
        self.assertEqual(restored["primary"]["used_percent"], 42)

    def test_failed_refresh_keeps_last_good_raw_snapshot(self):
        gui._CACHE["doctor"] = {"value": self._payload(), "at": 0}
        gui.run_sync = lambda args, timeout=0: "error: Command timed out"
        raw, cached = gui.doctor_text(force=True)
        self.assertTrue(cached)
        self.assertEqual(raw, "raw doctor")

    def test_doctor_frontend_renders_structured_limits_and_keeps_raw_toggle(self):
        with open(os.path.join(REPO_ROOT, "static", "modals.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("doctor-limit", js)
        self.assertIn("doctor-engine", js)
        self.assertIn("doctor-raw", js)


class LanTokenTests(unittest.TestCase):
    """`gui [port] [--lan] [--token SECRET]`. The panel starts full-auto subagents, so binding it
    to the network without a token must be impossible, not merely discouraged."""

    def test_defaults_are_loopback_port_8765_no_token(self):
        self.assertEqual(gui.parse_argv([], {}), (8765, "127.0.0.1", ""))

    def test_positional_port_wins_over_env(self):
        self.assertEqual(gui.parse_argv(["9001"], {"AGENT_GUI_PORT": "8100"})[0], 9001)

    def test_env_port_used_when_no_argument(self):
        self.assertEqual(gui.parse_argv([], {"AGENT_GUI_PORT": "8100"})[0], 8100)

    def test_lan_without_a_token_refuses_to_start(self):
        with self.assertRaises(SystemExit) as ctx:
            gui.parse_argv(["--lan"], {})
        self.assertIn("token", str(ctx.exception).lower())

    def test_lan_with_a_token_binds_all_interfaces(self):
        self.assertEqual(gui.parse_argv(["8765", "--lan", "--token", "s3cret"], {}),
                         (8765, "0.0.0.0", "s3cret"))

    def test_token_can_come_from_the_environment(self):
        self.assertEqual(gui.parse_argv(["--lan"], {"AGENT_GUI_TOKEN": "envkey"})[2], "envkey")

    def test_env_host_also_needs_a_token(self):
        with self.assertRaises(SystemExit):
            gui.parse_argv([], {"AGENT_GUI_HOST": "0.0.0.0"})

    def test_localhost_flag_overrides_env_host_and_needs_no_token(self):
        self.assertEqual(gui.parse_argv(["--localhost"], {"AGENT_GUI_HOST": "0.0.0.0"}),
                         (8765, "127.0.0.1", ""))

    def test_unknown_argument_is_an_explicit_error(self):
        with self.assertRaises(SystemExit):
            gui.parse_argv(["--nope"], {})


class StartBridgeTests(unittest.TestCase):
    """The API tab must be able to protect a bridge it exposes, and must say so when it doesn't."""

    def setUp(self):
        self.spawned = []
        self.spawn_envs = []
        self._orig_spawn, self._orig_free, self._orig_ready = \
            gui.spawn, gui.port_available, gui._await_bridge_ready
        def fake_spawn(args, terminal=False, extra_env=None):
            self.spawned.append(list(args))
            self.spawn_envs.append(extra_env)
        gui.spawn = fake_spawn
        gui.port_available = lambda port, host="0.0.0.0": True
        gui._await_bridge_ready = lambda port, proc: ({"port": port}, "")

    def tearDown(self):
        gui.spawn, gui.port_available, gui._await_bridge_ready = \
            self._orig_spawn, self._orig_free, self._orig_ready

    def test_api_key_is_forwarded_only_in_child_environment(self):
        r = gui.start_bridge({"engine": "claude", "port": 8801, "api_key": " s3cret "})
        self.assertNotIn("--api-key", self.spawned[0])
        self.assertNotIn("s3cret", self.spawned[0])
        self.assertEqual(self.spawn_envs[0], {"AGENT_OPENAI_KEY": "s3cret"})
        self.assertTrue(r["auth"])

    def test_no_key_means_no_flag_and_stays_the_open_bridge(self):
        r = gui.start_bridge({"engine": "claude", "port": 8801, "localhost": True})
        self.assertNotIn("--api-key", self.spawned[0])
        self.assertFalse(r["auth"])

    def test_lan_without_a_key_is_rejected_before_spawn(self):
        r = gui.start_bridge({"engine": "claude", "port": 8801, "localhost": False})
        self.assertIn("requires an API key", r["error"])
        self.assertEqual(self.spawned, [])

    def test_legitimate_opaque_values_and_existing_directory_are_forwarded_verbatim(self):
        workdir = tempfile.mkdtemp(prefix="bridge dir ; $() ")
        self.addCleanup(shutil.rmtree, workdir, True)
        model = "openrouter/vendor.model-v2:free@2026/08"
        effort = "xhigh-v2"
        api_key = "--sk-live_a.b/c+=:@-opaque"

        r = gui.start_bridge({"engine": "opencode", "port": 8801, "model": model,
                              "effort": effort, "dir": workdir, "api_key": api_key})

        self.assertTrue(r["ok"])
        self.assertEqual(self.spawned[0][self.spawned[0].index("-m") + 1], model)
        self.assertEqual(self.spawned[0][self.spawned[0].index("-f") + 1], effort)
        self.assertEqual(self.spawned[0][self.spawned[0].index("-C") + 1],
                         gui.to_git_bash_path(workdir))
        self.assertEqual(self.spawn_envs[0], {"AGENT_OPENAI_KEY": api_key})

    @unittest.skipUnless(os.name == "nt", "Git-Bash drive paths are a Windows boundary")
    def test_existing_git_bash_directory_is_accepted_on_windows(self):
        workdir = tempfile.mkdtemp(prefix="bridge-git-bash-")
        self.addCleanup(shutil.rmtree, workdir, True)
        git_bash_dir = gui.to_git_bash_path(workdir)

        result = gui.start_bridge(
            {"engine": "opencode", "port": 8801, "dir": git_bash_dir})

        self.assertTrue(result["ok"])
        self.assertEqual(self.spawned[0][self.spawned[0].index("-C") + 1], git_bash_dir)

    def test_launch_fails_closed_when_popen_rejects_argv_or_environment(self):
        original_spawn = gui.spawn
        try:
            for exception in (OSError("cannot execute"), ValueError("embedded null byte")):
                with self.subTest(exception=type(exception).__name__):
                    gui.spawn = lambda *args, **kwargs: (_ for _ in ()).throw(exception)
                    result = gui.start_bridge({"engine": "codex", "port": 8801})
                    self.assertIn("could not launch", result["error"])
        finally:
            gui.spawn = original_spawn


class BridgeReadyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.orig = (gui._read_bridge_registration, gui.port_available, gui.time.time,
                     gui.time.sleep)
        self.now = 0.0
        gui.time.time = self._time
        gui.time.sleep = lambda seconds: None
        gui.port_available = lambda port: False

    def tearDown(self):
        (gui._read_bridge_registration, gui.port_available, gui.time.time,
         gui.time.sleep) = self.orig

    def _time(self):
        self.now += 0.05
        return self.now

    def test_concurrent_start_loser_does_not_accept_winners_registry(self):
        proc = types.SimpleNamespace(pid=222, poll=lambda: None)
        gui._read_bridge_registration = lambda port: {
            "port": port, "pid": 111, "instance_id": "winner"}
        rec, error = gui._await_bridge_ready(8801, proc, timeout=0.2)
        self.assertIsNone(rec)
        self.assertIn("did not bind", error)

    def test_registry_from_spawned_child_is_accepted(self):
        proc = types.SimpleNamespace(pid=222, poll=lambda: None)
        expected = {"port": 8801, "pid": 222, "instance_id": "ours"}
        gui._read_bridge_registration = lambda port: expected
        rec, error = gui._await_bridge_ready(8801, proc, timeout=0.2)
        self.assertIs(rec, expected)
        self.assertEqual(error, "")

    def test_windows_bash_descendant_registry_is_accepted(self):
        proc = types.SimpleNamespace(pid=222, poll=lambda: None)
        expected = {"port": 8801, "pid": 333, "instance_id": "ours"}
        gui._read_bridge_registration = lambda port: expected
        original = gui._windows_process_descends_from
        gui._windows_process_descends_from = lambda child, parent: (child, parent) == (333, 222)
        try:
            rec, error = gui._await_bridge_ready(8801, proc, timeout=0.2)
        finally:
            gui._windows_process_descends_from = original
        self.assertIs(rec, expected)
        self.assertEqual(error, "")


class GuiAuthTests(unittest.TestCase):
    def setUp(self):
        self._orig = gui.GUI_TOKEN

    def tearDown(self):
        gui.GUI_TOKEN = self._orig

    def test_loopback_forms_recognised(self):
        for a in ("127.0.0.1", "127.1.2.3", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(gui.is_loopback(a), a)
        for a in ("192.168.1.5", "10.0.0.2", "", "::ffff:10.0.0.2"):
            self.assertFalse(gui.is_loopback(a), a)

    def test_no_token_configured_means_open_panel(self):
        gui.GUI_TOKEN = ""
        self.assertTrue(gui.gui_authorized("192.168.1.5", {}, "/api/tasks"))

    def test_configured_token_is_required_even_on_loopback(self):
        gui.GUI_TOKEN = "s3cret"
        self.assertFalse(gui.gui_authorized("127.0.0.1", {}, "/api/tasks"))
        self.assertTrue(gui.gui_authorized(
            "127.0.0.1", {"X-Agent-Token": "s3cret"}, "/api/tasks"))

    def test_network_client_without_the_token_is_rejected(self):
        gui.GUI_TOKEN = "s3cret"
        self.assertFalse(gui.gui_authorized("192.168.1.5", {}, "/api/tasks"))
        self.assertFalse(gui.gui_authorized("192.168.1.5", {}, "/api/tasks?token=nope"))

    def test_token_accepted_from_query_header_or_cookie(self):
        gui.GUI_TOKEN = "s3cret"
        self.assertTrue(gui.gui_authorized("192.168.1.5", {}, "/?token=s3cret"))
        self.assertTrue(gui.gui_authorized("192.168.1.5", {"X-Agent-Token": "s3cret"}, "/api/tasks"))
        self.assertTrue(gui.gui_authorized(
            "192.168.1.5", {"Cookie": "theme=dark; agent_gui_token=s3cret"}, "/api/tasks"))

    def test_run_endpoint_is_gated_too(self):
        """/api/run spawns a real subagent -- the whole reason the token exists."""
        gui.GUI_TOKEN = "s3cret"
        self.assertFalse(gui.gui_authorized("192.168.1.5", {}, "/api/run"))


class WaitTimeoutAndPortTests(unittest.TestCase):
    """Untrusted /api/wait timeouts stay finite in [0, cap]; bridge ports stay real ports."""

    def test_wait_timeout_garbage_falls_back_to_default(self):
        for v in (None, "", "abc", [], object()):
            self.assertEqual(gui.clamp_wait_timeout(v), gui.DEFAULT_WAIT_TIMEOUT, repr(v))

    def test_wait_timeout_is_clamped_to_finite_0_300(self):
        self.assertEqual(gui.WAIT_TIMEOUT_CAP, 300.0)
        self.assertEqual(gui.clamp_wait_timeout("-1"), 0.0)
        self.assertEqual(gui.clamp_wait_timeout("12.5"), 12.5)
        self.assertEqual(gui.clamp_wait_timeout("10e9"), 300.0)
        self.assertEqual(gui.clamp_wait_timeout("inf"), 300.0)
        self.assertEqual(gui.clamp_wait_timeout("-inf"), 0.0)
        self.assertEqual(gui.clamp_wait_timeout("nan"), gui.DEFAULT_WAIT_TIMEOUT)

    def test_coerce_port_accepts_only_1_65535(self):
        self.assertEqual(gui.coerce_port("8801"), 8801)
        for bad in (None, "", 0, -1, 65536, "abc"):
            self.assertIsNone(gui.coerce_port(bad), repr(bad))
        self.assertEqual(gui.coerce_port("junk", 99), 99)

    def test_start_bridge_rejects_a_bad_port_without_spawning(self):
        spawned = []
        orig = gui.spawn
        gui.spawn = lambda args, terminal=False: spawned.append(args)
        try:
            r = gui.start_bridge({"engine": "codex", "port": "70000"})
        finally:
            gui.spawn = orig
        self.assertIn("error", r)
        self.assertFalse(spawned)


@unittest.skipUnless(os.name == "nt", "Windows process-window contract")
class SpawnVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.original_popen = gui.subprocess.Popen
        self.calls = []

        def fake_popen(argv, **kwargs):
            self.calls.append((argv, kwargs))
            return types.SimpleNamespace(pid=1234)

        gui.subprocess.Popen = fake_popen

    def tearDown(self):
        gui.subprocess.Popen = self.original_popen

    def test_background_spawn_is_windowless_by_default(self):
        gui.spawn(["list"])
        argv, kwargs = self.calls[-1]
        self.assertEqual(argv[:2], [gui.BASH, gui.SK])
        self.assertTrue(kwargs["creationflags"] & gui.subprocess.CREATE_NO_WINDOW)
        self.assertTrue(kwargs["creationflags"] & gui.subprocess.CREATE_NEW_PROCESS_GROUP)
        self.assertFalse(kwargs["creationflags"] & gui.subprocess.CREATE_NEW_CONSOLE)
        self.assertEqual(kwargs["stdin"], gui.subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], gui.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], gui.subprocess.DEVNULL)
        self.assertTrue(kwargs["startupinfo"].dwFlags & gui.subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(kwargs["startupinfo"].wShowWindow, gui.subprocess.SW_HIDE)

    def test_terminal_true_is_the_only_visible_console_opt_in(self):
        gui.spawn(["list"], terminal=True)
        _, kwargs = self.calls[-1]
        self.assertEqual(kwargs["creationflags"], gui.subprocess.CREATE_NEW_CONSOLE)
        self.assertNotIn("startupinfo", kwargs)
        self.assertNotIn("stdout", kwargs)


class TerminalOptInRouteTests(unittest.TestCase):
    def setUp(self):
        self.original_spawn = gui.spawn
        self.original_task_exists = gui.task_exists
        self.spawned = []
        gui.spawn = lambda args, terminal=False, extra_env=None: self.spawned.append(terminal)
        gui.task_exists = lambda _task: True

    def tearDown(self):
        gui.spawn = self.original_spawn
        gui.task_exists = self.original_task_exists

    @staticmethod
    def _call(path, payload):
        sent = []

        class Fake:
            client_address = ("127.0.0.1", 4242)
            headers = {"Content-Type": "application/json", "Host": "127.0.0.1:8765"}

            def __init__(self):
                self.path = path

            def _read_json_object_body(self):
                return dict(payload)

            def _send(self, code, body, ctype="application/json"):
                sent.append((code, body))

        Fake._reject_unauthorized = lambda self: False
        gui.H.do_POST(Fake())
        return sent

    def test_run_terminal_is_hidden_by_default_and_visible_only_for_true(self):
        self.assertEqual(self._call("/api/run", {"prompt": "one"})[0][0], 200)
        self.assertEqual(self._call("/api/run", {"prompt": "two", "terminal": False})[0][0], 200)
        self.assertEqual(self._call("/api/run", {"prompt": "three", "terminal": True})[0][0], 200)
        self.assertEqual(self.spawned, [False, False, True])

    def test_string_false_cannot_accidentally_open_run_or_reply_terminal(self):
        run = self._call("/api/run", {"prompt": "one", "terminal": "false"})
        reply = self._call("/api/reply", {"task": "task-1", "answer": "go",
                                           "terminal": "false"})
        self.assertEqual(run[0][0], 400)
        self.assertEqual(reply[0][0], 400)
        self.assertEqual(self.spawned, [])


class StopBridgeTests(unittest.TestCase):
    """Fail-closed stopping: kill_pid runs only when the registry record and the live /health
    carry the same non-empty instance_id. Unreachable /health never kills: a held port means
    alive-but-unverifiable -> error + registry kept; a free port proves dead -> stale prune."""

    PID = 4321

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        self.orig = (gui.BRIDGES_DIR, gui._bridge_health, gui.kill_pid)
        gui.BRIDGES_DIR = self.scratch
        self.killed = []
        gui.kill_pid = lambda pid: self.killed.append(pid) or True

    def tearDown(self):
        (gui.BRIDGES_DIR, gui._bridge_health, gui.kill_pid) = self.orig
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _write_rec(self, port, **kw):
        rec = {"pid": self.PID, "base_url": "http://127.0.0.1:%d" % port,
               "instance_id": "IID-%d" % port}
        rec.update(kw)
        with open(os.path.join(self.scratch, "bridge-%d.json" % port), "w",
                  encoding="utf-8") as f:
            json.dump(rec, f)

    def _rec_path(self, port):
        return os.path.join(self.scratch, "bridge-%d.json" % port)

    def _set(self, health):
        gui._bridge_health = lambda url: health

    def _free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    def _hold(self, port):
        """Hold <port> the way a live bridge would (any interface)."""
        s = socket.socket()
        s.bind(("0.0.0.0", int(port)))
        s.listen(1)
        self.addCleanup(s.close)
        return s

    def test_free_port_with_unreachable_health_prunes_the_stale_registry(self):
        port = self._free_port()
        self._write_rec(port)
        self._set(None)   # nothing listening -> the recorded process is provably gone
        r = gui.stop_bridge(port)
        self.assertTrue(r["ok"])
        self.assertFalse(r["killed"])
        self.assertTrue(r["stale_registry"])
        self.assertEqual(self.killed, [])
        self.assertFalse(os.path.exists(self._rec_path(port)))

    def test_busy_bridge_with_unreachable_health_preserves_file_and_errors(self):
        port = self._free_port()
        self._write_rec(port)
        self._hold(port)
        self._set(None)   # wedged bridge: port held but /health does not answer
        r = gui.stop_bridge(port)
        self.assertFalse(r["ok"])
        self.assertFalse(r["killed"])
        self.assertFalse(r.get("stale_registry"))
        self.assertIn("retry", r["error"])
        self.assertEqual(self.killed, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_live_bridge_without_publishable_identity_fails_closed_and_keeps_file(self):
        port = self._free_port()
        self._write_rec(port, instance_id="")
        self._set({"instance_id": ""})
        r = gui.stop_bridge(port)
        self.assertFalse(r["ok"])
        self.assertFalse(r["killed"])
        self.assertEqual(self.killed, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_live_bridge_with_different_identity_never_kills(self):
        port = self._free_port()
        self._write_rec(port)
        self._set({"instance_id": "someone-else"})
        r = gui.stop_bridge(port)
        self.assertTrue(r["ok"])
        self.assertFalse(r["killed"])
        self.assertTrue(r.get("stale_registry"))
        self.assertEqual(self.killed, [])
        self.assertFalse(os.path.exists(self._rec_path(port)))

    def test_live_bridge_without_health_identity_fails_closed_and_keeps_file(self):
        port = self._free_port()
        self._write_rec(port)
        self._set({})   # live /health carries no instance_id
        r = gui.stop_bridge(port)
        self.assertFalse(r["ok"])
        self.assertFalse(r["killed"])
        self.assertEqual(self.killed, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_matching_identity_kills_and_removes_the_registry_file(self):
        port = self._free_port()
        self._write_rec(port)
        self._set({"instance_id": "IID-%d" % port})
        r = gui.stop_bridge(port)
        self.assertTrue(r["ok"])
        self.assertTrue(r["killed"])
        self.assertEqual(self.killed, [self.PID])
        self.assertFalse(os.path.exists(self._rec_path(port)))

    def test_kill_pid_failure_keeps_registry_and_fails_closed(self):
        port = self._free_port()
        self._write_rec(port)
        self._set({"instance_id": "IID-%d" % port})
        gui.kill_pid = lambda pid: self.killed.append(pid) or False
        r = gui.stop_bridge(port)
        self.assertFalse(r["ok"])
        self.assertFalse(r["killed"])
        self.assertFalse(r.get("stale_registry"))
        self.assertIn("did not terminate", r["error"])
        self.assertEqual(self.killed, [self.PID])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_missing_pid_keeps_registry_and_fails_closed(self):
        port = self._free_port()
        self._write_rec(port, pid=None)
        self._set({"instance_id": "IID-%d" % port})
        r = gui.stop_bridge(port)
        self.assertFalse(r["ok"])
        self.assertFalse(r["killed"])
        self.assertFalse(r.get("stale_registry"))
        self.assertIn("no usable process id", r["error"])
        self.assertEqual(self.killed, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_stale_expected_instance_id_refuses_without_touching_anything(self):
        port = self._free_port()
        self._write_rec(port)
        self._set({"instance_id": "IID-%d" % port})
        r = gui.stop_bridge(port, expected_instance_id="outdated")
        self.assertFalse(r["ok"])
        self.assertIn("mismatch", r["error"])
        self.assertEqual(self.killed, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_expected_instance_id_against_a_record_missing_one_is_a_mismatch(self):
        port = self._free_port()
        self._write_rec(port, instance_id=None)
        self._set({"instance_id": "whatever"})
        r = gui.stop_bridge(port, expected_instance_id="seen-in-the-panel")
        self.assertFalse(r["ok"])
        self.assertIn("mismatch", r["error"])
        self.assertEqual(self.killed, [])

    def test_expected_instance_id_equal_to_the_registry_kills_normally(self):
        port = self._free_port()
        self._write_rec(port)
        self._set({"instance_id": "IID-%d" % port})
        r = gui.stop_bridge(port, expected_instance_id="IID-%d" % port)
        self.assertTrue(r["killed"])
        self.assertEqual(self.killed, [self.PID])

    def test_bad_port_is_refused(self):
        self._set(None)
        self.assertFalse(gui.stop_bridge("not-a-port")["ok"])

    def test_nonpositive_pid_fails_closed_and_keeps_registry(self):
        """Identity matches, but the recorded pid is unusable (0): the real kill_pid must
        refuse it, stop_bridge must fail closed, and the registry must survive for a retry."""
        port = self._free_port()
        self._write_rec(port, pid=0)
        self._set({"instance_id": "IID-%d" % port})
        real_kill_pid = self.orig[2]
        gui.kill_pid = real_kill_pid
        calls = []

        def no_run(*a, **k):
            calls.append("subprocess.run")
            raise AssertionError("backend primitive must not be called")

        orig_run = gui.subprocess.run
        gui.subprocess.run = no_run
        try:
            r = gui.stop_bridge(port, expected_instance_id="IID-%d" % port)
        finally:
            gui.subprocess.run = orig_run
        self.assertFalse(r["ok"])
        self.assertFalse(r["killed"])
        self.assertEqual(calls, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_bool_or_float_recorded_pid_fails_closed_and_keeps_registry(self):
        """Matching identity, but the recorded pid is a bool/float: kill_pid must refuse the
        type confusion before any backend call, stop_bridge must fail closed, and the registry
        must survive for a retry."""
        for bad_pid in (True, 1.5):
            port = self._free_port()
            self._write_rec(port, pid=bad_pid)
            self._set({"instance_id": "IID-%d" % port})
            gui.kill_pid = self.orig[2]  # the REAL kill_pid
            calls = []

            def no_run(*a, **k):
                calls.append("subprocess.run")
                raise AssertionError("backend primitive must not be called")

            orig_run = gui.subprocess.run
            gui.subprocess.run = no_run
            try:
                r = gui.stop_bridge(port, expected_instance_id="IID-%d" % port)
            finally:
                gui.subprocess.run = orig_run
            self.assertFalse(r["ok"])
            self.assertFalse(r["killed"])
            self.assertEqual(calls, [])
            self.assertTrue(os.path.exists(self._rec_path(port)))


class KillPidNonPositiveTests(unittest.TestCase):
    """pid <= 0 -- numeric or string -- is a process-group / broadcast signal target on POSIX,
    so kill_pid must reject it before subprocess.run or os.kill is ever reached."""

    def _assert_rejected_before_backend(self, bad_pid):
        calls = []

        def no_run(*a, **k):
            calls.append("subprocess.run")
            return types.SimpleNamespace(returncode=1)

        orig_run, orig_kill = gui.subprocess.run, os.kill

        def no_kill(pid, sig=None):
            calls.append("os.kill")
            return None

        gui.subprocess.run = no_run
        try:
            os.kill = no_kill  # patch the primitive itself, not os.name routing
            self.assertFalse(gui.kill_pid(bad_pid))
        finally:
            gui.subprocess.run = orig_run
            os.kill = orig_kill
        self.assertEqual(calls, [])

    def test_numeric_zero_and_minus_one_are_refused(self):
        for bad in (0, -1):
            self._assert_rejected_before_backend(bad)

    def test_string_zero_and_minus_one_are_refused(self):
        for bad in ("0", "-1"):
            self._assert_rejected_before_backend(bad)

    def test_malformed_values_are_refused_without_touching_a_backend(self):
        for bad in (None, "", "   ", "abc", "12x", [], {}):
            self._assert_rejected_before_backend(bad)

    def test_refusal_of_nonpositive_pid_logs_a_sanitized_warning(self):
        with self.assertLogs(gui.LOG, level=logging.WARNING) as cm:
            self.assertFalse(gui.kill_pid("-1"))
        msg = cm.records[0].getMessage()
        self.assertIn("non-positive", msg)
        self.assertIn("-1", msg)


class KillPidTypeStrictnessTests(unittest.TestCase):
    """A pid must be a positive int or an integer-form string. bool and float are rejected
    BEFORE int coercion: JSON true would coerce to pid 1 and 1.9/1.0 would truncate to 1,
    so kill_pid must refuse them before subprocess.run or os.kill is ever reached."""

    def _assert_rejected_before_backend(self, bad_pid):
        calls = []

        def no_run(*a, **k):
            calls.append("subprocess.run")
            return types.SimpleNamespace(returncode=1)

        orig_run, orig_kill = gui.subprocess.run, os.kill

        def no_kill(pid, sig=None):
            calls.append("os.kill")
            return None

        gui.subprocess.run = no_run
        try:
            os.kill = no_kill  # patch the primitive itself, not os.name routing
            self.assertFalse(gui.kill_pid(bad_pid))
        finally:
            gui.subprocess.run = orig_run
            os.kill = orig_kill
        self.assertEqual(calls, [])

    def test_bool_pids_are_refused_without_touching_a_backend(self):
        for bad in (True, False):
            self._assert_rejected_before_backend(bad)

    def test_float_pids_are_refused_without_touching_a_backend(self):
        for bad in (1.0, 1.9, -2.0, -2.5, 0.5, 4242.0, 4242.999, float("inf"), float("nan")):
            self._assert_rejected_before_backend(bad)

    def test_refusal_of_bool_or_float_pid_logs_a_sanitized_warning(self):
        for bad in (True, 1.5):
            with self.assertLogs(gui.LOG, level=logging.WARNING) as cm:
                self.assertFalse(gui.kill_pid(bad))
            msg = cm.records[0].getMessage()
            self.assertIn("non-integer", msg)

    def test_positive_int_pid_still_reaches_the_backend_once(self):
        self.assert_positive_pid_reaches_backend(4242, 4242)

    def test_positive_string_pid_is_still_accepted(self):
        self.assert_positive_pid_reaches_backend("4242", 4242)
        self.assert_positive_pid_reaches_backend(" 4243 ", 4243)

    def assert_positive_pid_reaches_backend(self, value, expected_pid):
        with mock.patch.object(gui.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)) as run, \
                mock.patch.object(gui.os, "kill") as kill:
            self.assertTrue(gui.kill_pid(value))
        if os.name == "nt":
            run.assert_called_once()
            self.assertEqual(run.call_args[0][0], ["taskkill", "/F", "/T", "/PID", str(expected_pid)])
            kill.assert_not_called()
        else:
            kill.assert_called_once_with(expected_pid, 15)
            run.assert_not_called()


class RestartBridgeTests(unittest.TestCase):
    """restart must abort with the stop error when stopping failed -- never silently launch on
    another port -- and may relaunch only when the stale registry was pruned and the port is
    free (or the old process was killed and released it)."""

    PID = 4321

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        self.orig = (gui.BRIDGES_DIR, gui._bridge_health, gui.kill_pid, gui.spawn,
                     gui._await_bridge_ready)
        gui.BRIDGES_DIR = self.scratch
        self.spawned = []
        gui.spawn = lambda args, terminal=False, extra_env=None: self.spawned.append(args)
        gui._await_bridge_ready = lambda port, proc: ({"port": port}, "")
        gui.kill_pid = lambda pid: True

    def tearDown(self):
        (gui.BRIDGES_DIR, gui._bridge_health, gui.kill_pid, gui.spawn,
         gui._await_bridge_ready) = self.orig
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    def _hold(self, port):
        s = socket.socket()
        s.bind(("0.0.0.0", int(port)))
        s.listen(1)
        self.addCleanup(s.close)
        return s

    def _write_rec(self, port, **kw):
        rec = {"pid": self.PID, "base_url": "http://127.0.0.1:%d" % port,
               "instance_id": "IID-%d" % port}
        rec.update(kw)
        with open(os.path.join(self.scratch, "bridge-%d.json" % port), "w",
                  encoding="utf-8") as f:
            json.dump(rec, f)

    def _rec_path(self, port):
        return os.path.join(self.scratch, "bridge-%d.json" % port)

    def test_restart_aborts_on_held_unverifiable_bridge_without_spawning(self):
        port = self._free_port()
        self._write_rec(port)
        self._hold(port)
        gui._bridge_health = lambda url: None
        r = gui.restart_bridge({"port": port, "engine": "codex"})
        self.assertIn("error", r)
        self.assertNotIn("base_url", r)
        self.assertEqual(self.spawned, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_restart_aborts_on_expected_id_mismatch_without_spawning(self):
        port = self._free_port()
        self._write_rec(port)
        gui._bridge_health = lambda url: {"instance_id": "IID-%d" % port}
        r = gui.restart_bridge({"port": port, "engine": "codex", "instance_id": "outdated"})
        self.assertIn("error", r)
        self.assertIn("mismatch", r["error"])
        self.assertEqual(self.spawned, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_restart_legacy_record_without_instance_id_fails_closed_honestly(self):
        """An id-less legacy record cannot authorize a kill or restart."""
        port = self._free_port()
        self._write_rec(port, instance_id=None)
        gui._bridge_health = lambda url: {"instance_id": "some-live-id"}
        r = gui.restart_bridge({"port": port, "engine": "codex"})  # no instance_id, like the fixed JS
        self.assertIn("error", r)
        self.assertIn("could not verify", r["error"])
        self.assertNotIn("mismatch", r["error"])
        self.assertEqual(self.spawned, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_restart_aborts_on_kill_failure_without_spawning(self):
        port = self._free_port()
        self._write_rec(port)
        gui._bridge_health = lambda url: {"instance_id": "IID-%d" % port}
        gui.kill_pid = lambda pid: False
        r = gui.restart_bridge({"port": port, "engine": "codex"})
        self.assertIn("error", r)
        self.assertNotIn("base_url", r)
        self.assertEqual(self.spawned, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_restart_preflights_provider_network_rule_before_stopping(self):
        port = self._free_port()
        self._write_rec(port)
        stopped = []
        original_stop = gui.stop_bridge
        gui.stop_bridge = lambda *args, **kwargs: stopped.append(args) or {"ok": True}
        try:
            r = gui.restart_bridge({"port": port, "engine": "codex", "localhost": False,
                                    "api_key": "secret"})
        finally:
            gui.stop_bridge = original_stop
        self.assertIn("loopback-only", r["error"])
        self.assertEqual(stopped, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_restart_preflights_claude_model_and_effort_before_stopping(self):
        port = self._free_port()
        self._write_rec(port)
        stopped = []
        original_stop = gui.stop_bridge
        gui.stop_bridge = lambda *args, **kwargs: stopped.append(args) or {"ok": True}
        try:
            bad_model = gui.restart_bridge(
                {"port": port, "engine": "claude", "model": "not-a-claude-model"})
            bad_effort = gui.restart_bridge(
                {"port": port, "engine": "claude", "model": "sonnet", "effort": "turbo"})
        finally:
            gui.stop_bridge = original_stop
        self.assertIn("unsupported Claude model/effort", bad_model["error"])
        self.assertIn("unsupported Claude model/effort", bad_effort["error"])
        self.assertEqual(stopped, [])
        self.assertTrue(os.path.exists(self._rec_path(port)))

    def test_restart_rejects_every_unpassable_launch_value_before_stopping(self):
        port = self._free_port()
        self._write_rec(port)
        file_instead_of_dir = os.path.join(self.scratch, "not-a-directory")
        with open(file_instead_of_dir, "w", encoding="utf-8") as f:
            f.write("x")
        missing_dir = os.path.join(self.scratch, "missing")
        cases = (
            ("option-looking model", {"model": "--bad"}),
            ("option-looking effort", {"effort": "-bad"}),
            ("option-looking dir", {"dir": "--bad"}),
            ("model NUL", {"model": "good\0bad"}),
            ("effort NUL", {"effort": "high\0bad"}),
            ("dir NUL", {"dir": self.scratch + "\0bad"}),
            ("api key NUL", {"api_key": "secret\0bad"}),
            ("model line break", {"model": "good\nbad"}),
            ("effort line break", {"effort": "high\rbad"}),
            ("dir line break", {"dir": self.scratch + "\nbad"}),
            ("api key line break", {"api_key": "secret\rbad"}),
            ("model surrogate", {"model": "model\ud800"}),
            ("api key surrogate", {"api_key": "secret\udfff"}),
            ("false engine type", {"engine": False}),
            ("false model type", {"model": False}),
            ("numeric effort type", {"effort": 0}),
            ("list dir type", {"dir": []}),
            ("object API key type", {"api_key": {}}),
            ("string localhost type", {"localhost": "true"}),
            ("numeric terminal type", {"terminal": 1}),
            ("oversized argv", {"model": "m" * 30001}),
            ("oversized environment", {"api_key": "k" * 30001}),
            ("missing dir", {"dir": missing_dir}),
            ("file instead of dir", {"dir": file_instead_of_dir}),
        )
        stopped = []
        original_stop = gui.stop_bridge
        gui.stop_bridge = lambda *args, **kwargs: stopped.append(args) or {"ok": True}
        try:
            for label, invalid in cases:
                with self.subTest(label=label):
                    stopped.clear()
                    self._write_rec(port)
                    data = {"port": port, "engine": "opencode"}
                    data.update(invalid)
                    result = gui.restart_bridge(data)
                    self.assertIn("error", result)
                    self.assertEqual(stopped, [])
                    self.assertTrue(os.path.exists(self._rec_path(port)))
        finally:
            gui.stop_bridge = original_stop

    def test_restart_proceeds_after_stale_registry_prune_on_same_port(self):
        port = self._free_port()   # nothing holds it: an already-dead stale registry
        self._write_rec(port)
        gui._bridge_health = lambda url: None
        r = gui.restart_bridge({"port": port, "engine": "codex"})
        self.assertTrue(r.get("ok"))
        self.assertEqual(r["port"], port)
        self.assertFalse(r.get("reassigned"))
        self.assertEqual(self.spawned, [[u"openai-server", u"-e", u"codex",
                                         u"-p", str(port), u"--localhost"]])
        self.assertFalse(os.path.exists(self._rec_path(port)))


class BridgeStopRouteTests(unittest.TestCase):
    """The existing /api/bridge/stop route must carry the row's registered instance_id through
    to gui.stop_bridge so a stale panel can't stop a newer bridge."""

    def test_route_forwards_instance_id_to_stop_bridge(self):
        seen = []

        def fake_stop(port, expected_instance_id=None):
            seen.append((port, expected_instance_id))
            return {"ok": True, "killed": True}

        orig = gui.stop_bridge
        gui.stop_bridge = fake_stop
        try:
            sent = []

            class Fake:
                client_address = ("127.0.0.1", 4242)
                _reject_unauthorized = gui.H._reject_unauthorized
                _read_json_object_body = gui.H._read_json_object_body

                def __init__(self):
                    body = json.dumps({"port": 8899, "instance_id": "IID-8899"}).encode()
                    self.path = "/api/bridge/stop"
                    self.headers = {"Content-Length": str(len(body)),
                                    "Content-Type": "application/json", "Host": "127.0.0.1:8765"}
                    self.rfile = io.BytesIO(body)

                def _send(self, code, body_, ctype="application/json"):
                    sent.append((code, body_))

            gui.H.do_POST(Fake())
        finally:
            gui.stop_bridge = orig
        self.assertEqual(seen, [(8899, "IID-8899")])
        self.assertEqual(json.loads(sent[0][1])["killed"], True)


class BridgeRestartRouteTests(unittest.TestCase):
    """The restart endpoint forwards the validated body unchanged."""

    def test_route_forwards_body_to_restart_bridge(self):
        seen = []

        def fake_restart(data):
            seen.append(dict(data))
            return {"ok": True, "port": data["port"]}

        orig = gui.restart_bridge
        gui.restart_bridge = fake_restart
        try:
            sent = []

            class Fake:
                client_address = ("127.0.0.1", 4242)
                _reject_unauthorized = gui.H._reject_unauthorized
                _read_json_object_body = gui.H._read_json_object_body

                def __init__(self):
                    body = json.dumps({"port": 8899, "engine": "codex",
                                       "instance_id": "IID-8899"}).encode()
                    self.path = "/api/bridge/restart"
                    self.headers = {"Content-Length": str(len(body)),
                                    "Content-Type": "application/json", "Host": "127.0.0.1:8765"}
                    self.rfile = io.BytesIO(body)

                def _send(self, code, body_, ctype="application/json"):
                    sent.append((code, body_))

            gui.H.do_POST(Fake())
        finally:
            gui.restart_bridge = orig
        self.assertEqual(seen, [{"port": 8899, "engine": "codex", "instance_id": "IID-8899"}])
        self.assertEqual(json.loads(sent[0][1])["ok"], True)


class ApiTestRouteRemovedTests(unittest.TestCase):
    """The dead GUI endpoint stays gone while CLI-created task rows remain visible."""

    def _post(self, path, body=b"{}"):
        sent = []

        class Fake:
            client_address = ("127.0.0.1", 4242)
            _reject_unauthorized = gui.H._reject_unauthorized
            _read_json_object_body = gui.H._read_json_object_body

            def __init__(self):
                self.path = path
                self.headers = {"Content-Length": str(len(body)),
                                "Content-Type": "application/json", "Host": "127.0.0.1:8765"}
                self.rfile = io.BytesIO(body)

            def _send(self, code, body_, ctype="application/json"):
                sent.append((code, body_))

        gui.H.do_POST(Fake())
        return sent

    def test_post_test_api_is_404_not_found(self):
        body = json.dumps({"base_url": "http://127.0.0.1:9", "goal": "probe it"}).encode()
        self.assertEqual(self._post("/api/test-api", body)[0][0], 404)

    def test_get_test_api_is_404_too(self):
        sent = []

        class Fake:
            path = "/api/test-api"
            client_address = ("127.0.0.1", 4242)
            headers = {"Host": "127.0.0.1:8765"}
            _reject_unauthorized = gui.H._reject_unauthorized

            def _send(self, code, body_, ctype="application/json"):
                sent.append((code, body_))

        gui.H.do_GET(Fake())
        self.assertEqual(sent[0][0], 404)

    def test_kind_api_test_rows_still_display_from_cli_meta(self):
        scratch = tempfile.mkdtemp()
        orig = gui.LOGDIR
        gui.LOGDIR = scratch
        try:
            with open(os.path.join(scratch, "api-test-123.meta"), "w", encoding="utf-8") as f:
                f.write("engine=codex\nmodel=sol\nstate=done\nkind=api-test\n")
            tasks = [t for t in gui.list_tasks() if t["name"] == "api-test-123"]
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["kind"], "api-test")
        finally:
            gui.LOGDIR = orig
            shutil.rmtree(scratch, ignore_errors=True)


class TaskControlRouteTests(unittest.TestCase):
    """Task controls share authentication/CSRF guards and never interpolate shell text."""

    def setUp(self):
        self.original = (gui.LOGDIR, gui.GUI_TOKEN, gui.spawn, gui.subprocess.run)
        isolated_root = os.environ.get("AGENT_GUI_TEST_ROOT", tempfile.gettempdir())
        os.makedirs(isolated_root, exist_ok=True)
        self.scratch = tempfile.mkdtemp(prefix="gui-control-", dir=isolated_root)
        gui.LOGDIR = self.scratch
        gui.GUI_TOKEN = ""
        with open(os.path.join(self.scratch, "task-1.meta"), "w", encoding="utf-8") as f:
            f.write("engine=opencode\nstate=stopped\nsession=session-1\n")
        self.spawned, self.stopped = [], []
        self.transported = []
        def fake_spawn(args, terminal=False):
            self.spawned.append((args, terminal))
            if "--prompt-file" in args:
                with open(args[args.index("--prompt-file") + 1], "rb") as stream:
                    self.transported.append(stream.read())
        gui.spawn = fake_spawn

        def fake_run(args, **kw):
            self.stopped.append((args, kw))
            return types.SimpleNamespace(returncode=0, stdout="stopped", stderr="")

        gui.subprocess.run = fake_run

    def tearDown(self):
        gui.LOGDIR, gui.GUI_TOKEN, gui.spawn, gui.subprocess.run = self.original
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _post(self, path, data, headers=None):
        sent = []

        class Fake:
            client_address = ("127.0.0.1", 4242)
            _reject_unauthorized = gui.H._reject_unauthorized
            _read_json_object_body = gui.H._read_json_object_body

            def __init__(self):
                body = json.dumps(data).encode()
                self.path = path
                self.headers = {"Content-Length": str(len(body)),
                                "Content-Type": "application/json", "Host": "127.0.0.1:8765"}
                self.headers.update(headers or {})
                self.rfile = io.BytesIO(body)

            def _send(self, code, body, ctype="application/json"):
                try:
                    result = json.loads(body)
                except ValueError:
                    result = {"error": body}
                sent.append((code, result))

        gui.H.do_POST(Fake())
        return sent[0]

    def test_send_preserves_option_looking_text_and_forwards_now(self):
        for now in (False, True):
            code, result = self._post("/api/task/send", {"task": "task-1", "message": "--help", "now": now})
            self.assertEqual(code, 200)
            self.assertFalse(result["accepted"])
            self.assertTrue(result["launcher_started"])
            self.assertEqual(result["status"], "pending")
            args, terminal = self.spawned[-1]
            self.assertEqual(args[:2], ["send", "task-1"])
            self.assertEqual("--now" in args, now)
            self.assertEqual(args[args.index("--message-id") + 1], result["message_id"])
            self.assertLess(args.index("--message-id"), args.index("--"))
            self.assertNotIn("--help", args)
            self.assertEqual(args[-1], "--")
            self.assertFalse(terminal)
            self.assertEqual(self.transported[-1], b"--help")

    def test_send_without_now_passes_neither_flag(self):
        code, result = self._post("/api/task/send", {"task": "task-1", "message": "go"})
        self.assertEqual(code, 200)
        args, _terminal = self.spawned[-1]
        self.assertNotIn("--now", args)
        self.assertNotIn("--queue", args)
        self.assertEqual(args[:3], ["send", "task-1", "--message-id"])

    def test_stop_uses_wrapper_and_waits_for_its_result(self):
        code, result = self._post("/api/task/stop", {"task": "task-1"})
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.stopped), 1)
        args, kw = self.stopped[0]
        self.assertEqual(args, [gui.BASH, gui.SK, "stop", "task-1"])
        self.assertTrue(kw["capture_output"])
        self.assertGreaterEqual(kw.get("timeout", 0), 90)  # not killed at 30s mid-recording (B8)
        self.assertEqual(self.spawned, [])

    def test_stop_failure_and_launch_failure_are_reported(self):
        gui.subprocess.run = lambda *a, **kw: types.SimpleNamespace(returncode=1)
        self.assertEqual(self._post("/api/task/stop", {"task": "task-1"})[0], 409)

        def fail(*a, **kw):
            raise OSError("secret prompt detail")

        gui.spawn = fail
        code, result = self._post("/api/task/send", {"task": "task-1", "message": "continue"})
        self.assertEqual(code, 500)
        self.assertNotIn("secret", result["error"])

    def test_invalid_inputs_and_missing_task_never_launch(self):
        for path in ("/api/task/stop", "/api/task/send"):
            for task in (True, "../victim", "--all-mine", "missing"):
                with self.subTest(path=path, task=task):
                    code, _ = self._post(path, {"task": task, "message": "continue"})
                    self.assertEqual(code, 404 if task == "missing" else 400)
        for message in (True, [], "", "a\0b", "x" * (gui.PROMPT_BODY_CAP + 1)):
            self.assertEqual(self._post("/api/task/send", {"task": "task-1", "message": message})[0], 400)
        for field in ("now", "terminal"):
            self.assertEqual(self._post("/api/task/send", {"task": "task-1", "message": "go", field: "true"})[0], 400)
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.stopped, [])

    def test_controls_require_token_and_same_origin(self):
        for path in ("/api/task/send", "/api/task/stop"):
            gui.GUI_TOKEN = "test-token"
            self.assertEqual(self._post(path, {"task": "task-1", "message": "go"})[0], 401)
            self.assertEqual(self._post(path, {"task": "task-1", "message": "go"},
                                        {"X-Agent-Token": "test-token"})[0], 200)
            gui.GUI_TOKEN = ""
            self.assertEqual(self._post(path, {"task": "task-1", "message": "go"},
                                        {"Origin": "https://evil.example"})[0], 403)

    def test_stopped_and_undelivered_inbox_are_visible(self):
        inbox = os.path.join(self.scratch, "task-1.inbox")
        os.mkdir(inbox)
        for name in ("000001.msg", "000002.msg.inflight", ".tmp-3"):
            with open(os.path.join(inbox, name), "w", encoding="utf-8") as f:
                f.write("message")
        task = gui.list_tasks()[0]
        self.assertEqual(task["state"], "stopped")
        self.assertEqual(task["act"], "⏹")
        self.assertEqual(task["queued"], 2)
        self.assertNotIn("stopped", gui.LIVE_STATES)

    def test_last_activity_uses_the_shared_digest_without_exposing_arguments(self):
        with open(os.path.join(self.scratch, "task-1.activity.jsonl"), "w", encoding="utf-8") as f:
            json.dump({"recorded_at": gui.time.time() - 10, "engine": "codex",
                       "event": {"type": "item.completed", "item": {"type": "command_execution",
                                 "command": "echo secret-argument", "exit_code": 0}}}, f)
            f.write("\n")
        task = gui.list_tasks()[0]
        self.assertEqual(task["last_activity"]["kind"], "command")
        self.assertGreaterEqual(task["last_activity"]["age_sec"], 10)
        self.assertNotIn("secret-argument", json.dumps(task))


class RetainedTaskTests(unittest.TestCase):
    """Retention is independent of ephemeral raw logs; guards still apply to every artifact."""
    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix="gui-retained-")
        self.original_logdir, self.original_pid_alive = gui.LOGDIR, gui.pid_alive
        gui.LOGDIR = self.scratch
        gui._DIALOG_CACHE.clear()
        self.write(".meta", "state=done\nengine=codex\n")

    def tearDown(self):
        gui.LOGDIR, gui.pid_alive = self.original_logdir, self.original_pid_alive
        gui._DIALOG_CACHE.clear()
        shutil.rmtree(self.scratch)

    def write(self, suffix, value):
        with open(os.path.join(self.scratch, "retained" + suffix), "w", encoding="utf-8") as handle:
            handle.write(value)

    def test_final_answer_survives_pruning_without_becoming_provider_json(self):
        answer = '{"type":"error","message":"This is the answer, not an event"}'
        self.write(".answer", answer)
        payload = gui.dialog_payload("retained")
        self.assertFalse(payload["raw_log_available"])
        self.assertEqual(len(payload["steps"]), 1)
        self.assertEqual(payload["steps"][0]["blocks"], [{"type": "text", "text": answer}])
        self.assertEqual(payload["state"], "done")

    def test_retained_answer_cache_refreshes_when_answer_changes(self):
        self.write(".answer", "one")
        gui.dialog_payload("retained")
        self.write(".answer", "a newer longer answer")
        payload = gui.dialog_payload("retained")
        self.assertEqual(payload["steps"][0]["blocks"][0]["text"], "a newer longer answer")

    def test_retained_answer_obeys_default_payload_cap(self):
        answer = ("abc " * (gui._DIALOG_BLOCK_CAP // 4 + 1)).strip()
        self.write(".answer", answer)
        block = gui.dialog_payload("retained")["steps"][0]["blocks"][0]
        self.assertTrue(block["truncated"])
        self.assertEqual(len(block["text"]), gui._DIALOG_BLOCK_CAP)
        self.assertEqual(gui.dialog_payload("retained", full=True)["steps"][0]["blocks"][0]["text"], answer)

    def test_prompt_title_survives_pruned_and_rotated_logs(self):
        self.write(".original.prompt", "Проверь код\nи тесты")
        self.write(".log", "tail without the original prompt")
        self.assertEqual(gui.list_tasks()[0]["title"], "Проверь код и тесты")

    def test_retained_activity_is_the_liveness_clock(self):
        _owner_patch = mock.patch("neoxider_agents.lifecycle.owner_alive", return_value=True)
        _owner_patch.start()
        self.addCleanup(_owner_patch.stop)
        epoch = gui.time.time() - gui.STALE_SEC - 10
        self.write(".meta", "state=running\nsilence_sec=600\nactivity_epoch=%s\n" % epoch)
        self.assertEqual(gui.task_state("retained")[0], "idle")
        self.assertEqual(gui.list_tasks()[0]["state"], "idle")

    def test_native_task_rejects_a_reused_launcher_pid(self):
        same_pid = str(os.getpid())
        self.assertTrue(gui.pid_alive({"pid": same_pid, "winpid": same_pid}))
        self.assertFalse(gui.pid_alive({"pid": same_pid, "winpid": same_pid, "core_version": "2",
                                        "pid_start": "stale identity"}))

    def test_recorded_live_activity_and_partial_reply_survive_missing_log(self):
        _owner_patch = mock.patch("neoxider_agents.lifecycle.owner_alive", return_value=True)
        _owner_patch.start()
        self.addCleanup(_owner_patch.stop)
        self.write(".meta", "state=running\nengine=opencode\ndir=%s\nactivity_epoch=%s\n"
                   "last_activity=command Reading sources\npartial_result=Working through the sources\n"
                   % (self.scratch, gui.time.time()))
        row = gui.list_tasks()[0]
        self.assertEqual(row["last_activity"]["detail"], "command Reading sources")
        self.assertEqual(row["paths"]["workdir"], self.scratch)
        self.assertFalse(row["paths"]["log_available"])
        self.assertTrue(row["paths"]["journal"].endswith("retained.meta"))
        dialog = gui.dialog_payload("retained")
        self.assertEqual(dialog["activity"][0]["detail"], "command Reading sources")
        self.assertEqual(dialog["partial_reply"], "Working through the sources")
        self.write(".activity.jsonl", json.dumps({"recorded_at": gui.time.time() + 1,
                   "kind": "edited", "detail": "Updated example"}) + "\n")
        self.write(".md", "Journal")
        updated = gui.dialog_payload("retained", since=dialog["revision"])
        self.assertEqual(updated["activity"][0]["detail"], "Updated example")
        self.assertTrue(updated["paths"]["journal"].endswith("retained.md"))

    def test_digest_activity_emoji_survives_pruned_raw_log(self):
        event = {"recorded_at": gui.time.time(), "event": {"type": "item.completed", "item": {
            "type": "file_change", "changes": [{"kind": "update", "path": "test.py"}]}}}
        self.write(".activity.jsonl", json.dumps(event) + "\n")
        self.assertEqual(gui.activity_emoji("retained", "running"), "✏️")

    def test_compact_digest_remains_visible_after_raw_log_pruning(self):
        self.write(".activity.jsonl", json.dumps({"recorded_at": gui.time.time() - 12,
                   "engine": "codex", "kind": "command", "detail": "command completed"}) + "\n")
        task = gui.list_tasks()[0]
        self.assertEqual(task["last_activity"]["kind"], "command")
        self.assertGreaterEqual(task["last_activity"]["age_sec"], 12)
        self.assertEqual(gui.activity_emoji("retained", "running"), "🔧")

    def test_limited_and_silent_keep_reason_and_have_explicit_icons(self):
        for state, icon in (("limited", "⚠️"), ("silent", "⏱")):
            with self.subTest(state=state):
                self.write(".meta", "state=%s\nreason=provider ended the turn\n" % state)
                task = gui.list_tasks()[0]
                self.assertEqual(task["act"], icon)
                self.assertEqual(task["reason"], "provider ended the turn")
                self.assertNotIn(state, gui.LIVE_STATES)

    def test_new_artifact_suffixes_preserve_path_guard(self):
        for suffix in (".answer", ".original.prompt", ".activity.jsonl"):
            with self.subTest(suffix=suffix):
                self.assertIsNone(gui.safe_task_path("../victim", suffix))
                self.assertEqual(gui.safe_task_path("retained", suffix), os.path.join(self.scratch, "retained" + suffix))
        self.assertIsNone(gui.safe_task_path("retained", "/../victim"))

    def test_gui_progress_is_opt_in_and_uses_unambiguous_flag(self):
        spawned = []
        original = gui.spawn
        gui.spawn = lambda args, **kwargs: spawned.append(args)
        try:
            TerminalOptInRouteTests._call("/api/run", {"prompt": "one"})
            TerminalOptInRouteTests._call("/api/run", {"prompt": "two", "progress": True})
        finally:
            gui.spawn = original
        self.assertNotIn("--progress", spawned[0])
        self.assertIn("--progress", spawned[1])
        self.assertNotIn("-p", spawned[1])

    def test_gui_read_prunes_expired_log_preserves_answer_and_honors_opt_ins(self):
        previous_ttl = os.environ.get("AGENT_LOG_TTL_HOURS")
        os.environ["AGENT_LOG_TTL_HOURS"] = "24"
        try:
            for state, keep, expired, should_prune in (
                    ("done", "0", True, True), ("running", "0", True, False),
                    ("done", "1", True, False), ("done", "0", False, False)):
                with self.subTest(state=state, keep=keep, expired=expired):
                    self.write(".meta", "state=%s\nkeep_logs=%s\n" % (state, keep))
                    self.write(".log", "ephemeral provider output")
                    self.write(".answer", "retained final answer")
                    log = os.path.join(self.scratch, "retained.log")
                    stamp = gui.time.time() - (25 * 3600 if expired else 60)
                    os.utime(log, (stamp, stamp))
                    self.assertEqual(gui.read_meta("retained")["state"], state)
                    self.assertEqual(os.path.exists(log), not should_prune)
                    with open(os.path.join(self.scratch, "retained.answer"), encoding="utf-8") as handle:
                        self.assertEqual(handle.read(), "retained final answer")
        finally:
            if previous_ttl is None:
                os.environ.pop("AGENT_LOG_TTL_HOURS", None)
            else:
                os.environ["AGENT_LOG_TTL_HOURS"] = previous_ttl


class RetainedGuiDefectProofTests(unittest.TestCase):
    def test_each_retention_regression_check_catches_a_production_defect(self):
        with open(GUI_PATH, encoding="utf-8") as handle:
            source = handle.read()
        defects = [
            ("answer", "answer = _dialog_file_text(answer_path)", 'answer = ""',
             "test_final_answer_survives_pruning_without_becoming_provider_json"),
            ("cache", "key = (logp, log_key, answer_key, prompt_key, engine, state in LIVE_STATES)",
             "key = (logp, log_key, prompt_key, engine, state in LIVE_STATES)",
             "test_retained_answer_cache_refreshes_when_answer_changes"),
            ("cap", 'b[fld] = v[:_DIALOG_BLOCK_CAP]', 'b[fld] = v',
             "test_retained_answer_obeys_default_payload_cap"),
            ("title", '\n    path = safe_task_path(name, ".original.prompt")', '\n    path = None',
             "test_prompt_title_survives_pruned_and_rotated_logs"),
            ("activity", 'return effective(_state_store(), name, meta)',
             'return effective(_state_store(), name, meta) if meta.get("state") != "running" else "running"',
             "test_retained_activity_is_the_liveness_clock"),
            ("digest", 'if kind in known:', 'if False and kind in known:',
             "test_digest_activity_emoji_survives_pruned_raw_log"),
            ("failure-states", '"limited": "⚠️", "silent": "⏱"', '"limited": "•", "silent": "•"',
             "test_limited_and_silent_keep_reason_and_have_explicit_icons"),
            ("artifact", '".meta", ".answer", ".original.prompt"', '".meta", ".original.prompt"',
             "test_new_artifact_suffixes_preserve_path_guard"),
            ("progress", 'if data.get("progress"): args += ["--progress"]',
             'if data.get("progress"): args += ["-p"]',
             "test_gui_progress_is_opt_in_and_uses_unambiguous_flag"),
            ("gui-ttl", '_prune_task(store or _StateStore(LOGDIR), name, d)', 'pass',
             "test_gui_read_prunes_expired_log_preserves_answer_and_honors_opt_ins"),
        ]
        global gui
        original_gui = gui
        try:
            for name, anchor, replacement, method in defects:
                with self.subTest(defect=name):
                    self.assertEqual(source.count(anchor), 1, "mutation must match exactly once")
                    mutated = types.ModuleType("gui_defect_" + name.replace("-", "_"))
                    mutated.__file__ = GUI_PATH
                    exec(compile(source.replace(anchor, replacement, 1), GUI_PATH, "exec"), mutated.__dict__)
                    gui = mutated
                    result = unittest.TestResult()
                    RetainedTaskTests(method).run(result)
                    self.assertFalse(result.errors, "proof must fail its behavior assertion, not the harness")
                    self.assertTrue(result.failures, "planted defect escaped the targeted check")
        finally:
            gui = original_gui


class GuiPostBodyGuardTests(unittest.TestCase):
    """gui.do_POST answers garbled/oversized bodies with controlled 400/413 instead of
    crashing on int()/rfile.read or reading an unbounded body into memory."""

    def _call(self, body=b"", headers=None):
        sent = []

        class Fake:
            client_address = ("127.0.0.1", 4242)
            _reject_unauthorized = gui.H._reject_unauthorized
            _read_json_object_body = gui.H._read_json_object_body

            def __init__(self):
                self.path = "/api/no-such-route"
                self.headers = dict(headers) if headers is not None else {}
                self.headers.setdefault("Content-Type", "application/json")
                self.headers.setdefault("Host", "127.0.0.1:8765")
                if body and "Content-Length" not in self.headers:
                    self.headers["Content-Length"] = str(len(body))
                self.rfile = io.BytesIO(body)

            def _send(self, code, body_, ctype="application/json"):
                sent.append((code, body_))

        gui.H.do_POST(Fake())
        return sent

    def test_malformed_and_negative_content_length_are_400(self):
        for v in ("abc", "-5", "1e3"):
            with self.subTest(value=v):
                sent = self._call(headers={"Content-Length": v})
                self.assertEqual(sent[0][0], 400)

    def test_oversized_content_length_is_413_before_any_read(self):
        sent = self._call(headers={"Content-Length": str(gui.MAX_BODY_BYTES + 1)})
        self.assertEqual(sent[0][0], 413)

    def test_invalid_or_non_object_json_is_400(self):
        for raw in (b"{nope", b"[1]"):
            with self.subTest(body=raw):
                sent = self._call(body=raw, headers={"Content-Length": str(len(raw))})
                self.assertEqual(sent[0][0], 400)

    def test_valid_empty_body_reaches_routing(self):
        sent = self._call()   # no header -> {} -> unknown route -> plain 404
        self.assertEqual(sent[0][0], 404)


class GuiSecurityRegressionTests(unittest.TestCase):
    def setUp(self):
        self.orig_token = gui.GUI_TOKEN

    def tearDown(self):
        gui.GUI_TOKEN = self.orig_token

    def test_tokenless_local_post_requires_json_and_same_origin_headers(self):
        gui.GUI_TOKEN = ""
        good = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}
        self.assertTrue(gui.tokenless_post_is_same_origin("127.0.0.1", good))
        self.assertTrue(gui.tokenless_post_is_same_origin(
            "127.0.0.1", dict(good, Origin="http://127.0.0.1:8765",
                              **{"Sec-Fetch-Site": "same-origin"})))
        self.assertFalse(gui.tokenless_post_is_same_origin(
            "127.0.0.1", dict(good, Origin="https://evil.example")))
        self.assertFalse(gui.tokenless_post_is_same_origin(
            "127.0.0.1", dict(good, **{"Sec-Fetch-Site": "cross-site"})))
        self.assertFalse(gui.tokenless_post_is_same_origin(
            "127.0.0.1", {"Host": "evil.example", "Content-Type": "application/json"}))
        # DNS-rebinding shapes: a 127. prefix alone is not a loopback IP (QA r3)
        for host in ("127.evil.com:8765", "127.0.0.1.evil.com:8765", "127.999.0.1:8765"):
            with self.subTest(host=host):
                self.assertFalse(gui.loopback_host_allowed({"Host": host}))
                self.assertFalse(gui.tokenless_post_is_same_origin(
                    "127.0.0.1", {"Host": host, "Content-Type": "application/json"}))
        for host in ("127.0.0.1:8765", "[::1]:8765", "localhost:8765"):
            with self.subTest(host=host):
                self.assertTrue(gui.loopback_host_allowed({"Host": host}))

    def test_task_names_never_escape_logdir_or_become_options(self):
        for bad in ("../victim", r"..\victim", r"C:\victim", r"\\server\share",
                    "/tmp/victim", "-danger", "has space", "quote'", "", True):
            self.assertIsNone(gui.safe_task_name(bad), repr(bad))
            self.assertIsNone(gui.safe_task_path(bad, ".log"), repr(bad))
        self.assertEqual(gui.safe_task_name("openai-8801-a.b_c"), "openai-8801-a.b_c")

    def test_bool_and_float_ports_and_unknown_provider_never_spawn(self):
        spawned = []
        orig = gui.spawn
        gui.spawn = lambda *args, **kwargs: spawned.append(args)
        try:
            for bad in (True, False, 8801.0, 1.5):
                self.assertIn("error", gui.start_bridge({"engine": "codex", "port": bad}))
            self.assertIn("error", gui.start_bridge({"engine": "-codex", "port": 8801}))
            self.assertIn("error", gui.start_bridge({"engine": "unknown", "port": 8801}))
        finally:
            gui.spawn = orig
        self.assertEqual(spawned, [])

    def test_protected_bridge_restart_requires_key_before_stopping(self):
        scratch = tempfile.mkdtemp()
        orig_dir, orig_stop = gui.BRIDGES_DIR, gui.stop_bridge
        gui.BRIDGES_DIR = scratch
        stopped = []
        gui.stop_bridge = lambda *args, **kwargs: stopped.append(args) or {"ok": True}
        try:
            with open(os.path.join(scratch, "bridge-8801.json"), "w", encoding="utf-8") as f:
                json.dump({"port": 8801, "auth": True}, f)
            result = gui.restart_bridge({"port": 8801, "engine": "codex"})
            self.assertIn("authenticated", result["error"])
            self.assertEqual(stopped, [])
        finally:
            gui.BRIDGES_DIR, gui.stop_bridge = orig_dir, orig_stop
            shutil.rmtree(scratch, ignore_errors=True)

    def test_token_bootstrap_redirects_to_queryless_url_and_uses_httponly_cookie(self):
        gui.GUI_TOKEN = "s3cret"
        sent = {"headers": []}

        class Fake:
            path = "/?token=s3cret&view=tasks"
            client_address = ("127.0.0.1", 4242)
            headers = {"Host": "127.0.0.1:8765"}
            _reject_unauthorized = gui.H._reject_unauthorized
            _maybe_set_token_cookie = gui.H._maybe_set_token_cookie

            def send_response(self, code):
                sent["code"] = code

            def send_header(self, key, value):
                sent["headers"].append((key, value))

            def end_headers(self):
                pass

        gui.H.do_GET(Fake())
        self.assertEqual(sent["code"], 303)
        headers = dict(sent["headers"])
        self.assertEqual(headers["Location"], "/?view=tasks")
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_frontend_has_no_inline_handlers_and_contains_race_and_secret_guards(self):
        paths = [os.path.join(REPO_ROOT, "gui.html")] + glob.glob(
            os.path.join(REPO_ROOT, "static", "*.js"))
        chunks = []
        for path in paths:
            with open(path, encoding="utf-8") as f:
                chunks.append(f.read())
        source = "\n".join(chunks)
        self.assertNotRegex(source, r"\bon(?:click|change)\s*=")
        self.assertIn("AbortController", source)
        self.assertIn("CURRENT_TASKS.has(SEL)", source)
        self.assertIn('Authorization: Bearer $AGENT_OPENAI_KEY', source)
        self.assertIn("loadToastHistory", source)

    def test_provider_limits_response_cannot_overwrite_a_new_engine_selection(self):
        with open(os.path.join(REPO_ROOT, "static", "app.js"), encoding="utf-8") as f:
            source = f.read()
        self.assertIn("let providerController = null, providerRequestId = 0", source)
        self.assertIn("providerController.abort()", source)
        self.assertIn("{ signal: controller.signal }", source)
        self.assertIn("requestId !== providerRequestId", source)
        self.assertIn('$("#f-engine").value || "codex") !== e', source)


class GuiLoggingTests(unittest.TestCase):
    """Diagnostics mirror openai_server.py: opt-in (quiet WARNING default, AGENT_LOG_LEVEL raises
    the gate) and never carrying secrets -- no request bodies/prompts/answers/auth headers, and a
    `?token=` URL is redacted before it can reach the log."""

    def setUp(self):
        self._level = gui.LOG.level
        gui.LOG.setLevel(logging.WARNING)  # pin the documented default for every test here

    def tearDown(self):
        gui.LOG.setLevel(self._level)

    class _FakeSelf:
        @staticmethod
        def address_string():
            return "127.0.0.1"

    def test_request_lines_route_to_debug_only(self):
        with self.assertLogs(gui.LOG, level=logging.DEBUG) as cm:
            gui.H.log_message(self._FakeSelf(), '"GET / HTTP/1.1" %s %s', 200, "-")
        self.assertTrue(all(r.levelno == logging.DEBUG for r in cm.records))
        with self.assertRaises(AssertionError):  # fully silent at the default gate
            with self.assertLogs(gui.LOG, level=logging.WARNING):
                gui.H.log_message(self._FakeSelf(), '"GET / HTTP/1.1" 200 -')

    def test_token_in_request_line_is_redacted(self):
        secret = "sekrit-token-9f2"
        with self.assertLogs(gui.LOG, level=logging.DEBUG) as cm:
            gui.H.log_message(self._FakeSelf(), '"GET /?token=%s HTTP/1.1" 200 -' % secret)
        line = cm.records[0].getMessage()
        self.assertNotIn(secret, line)
        self.assertNotIn("?", line)
        self.assertNotIn("token=", line)
        encoded = self._fmt("GET /?to%6ben=encoded-secret HTTP/1.1")
        self.assertNotIn("encoded-secret", encoded)

    def _fmt(self, requestline):
        with self.assertLogs(gui.LOG, level=logging.DEBUG) as cm:
            gui.H.log_message(self._FakeSelf(), '"%s" 200 -' % requestline)
        return cm.records[0].getMessage()

    def test_failed_health_probe_is_debug_gated_and_leaks_no_url(self):
        orig = gui.urllib.request.urlopen
        secret = "sekrit-health-9f2"
        secret_url = "http://127.0.0.1:9999/health?token=%s" % secret

        class SyntheticProbeError(RuntimeError):
            pass

        def fake_urlopen(*a, **kw):
            raise SyntheticProbeError("should-not-be-logged")

        gui.urllib.request.urlopen = fake_urlopen
        try:
            with self.assertLogs(gui.LOG, level=logging.DEBUG) as cm:
                self.assertIsNone(gui._bridge_health(secret_url))
            msg = cm.records[0].getMessage()
            self.assertIn("SyntheticProbeError", msg)
            self.assertNotIn(secret, msg)
            self.assertNotIn(secret_url, msg)
            self.assertNotIn("should-not-be-logged", msg)
            with self.assertRaises(AssertionError):
                with self.assertLogs(gui.LOG, level=logging.WARNING):
                    gui._bridge_health(secret_url)
        finally:
            gui.urllib.request.urlopen = orig

    def test_kill_pid_failure_warns_with_exception_type_only(self):
        class Boom(RuntimeError):
            pass

        def raising_run(*a, **k):
            raise Boom("taskkill internal detail should-not-be-logged")
        backend, method = (gui.subprocess, "run") if os.name == "nt" else (gui.os, "kill")
        with mock.patch.object(backend, method, side_effect=raising_run):
            with self.assertLogs(gui.LOG, level=logging.WARNING) as cm:
                self.assertFalse(gui.kill_pid(424242))
        msg = cm.records[0].getMessage()
        self.assertIn("Boom", msg)          # exception type is fine
        self.assertIn("424242", msg)        # pid is fine
        self.assertNotIn("should-not-be-logged", msg)

    def test_kill_pid_nonzero_returncode_warns_with_status_only(self):
        orig_run = gui.subprocess.run
        orig_os_name = os.name
        if orig_os_name != "nt":
            os.name = "nt"
        secret = "sekrit-cmd-should-not-appear"

        def fake_run(args, **kw):
            return types.SimpleNamespace(returncode=2, stdout=secret, stderr=secret, args=args)

        gui.subprocess.run = fake_run
        try:
            with self.assertLogs(gui.LOG, level=logging.WARNING) as cm:
                self.assertFalse(gui.kill_pid(424242))
            msg = cm.records[0].getMessage()
            self.assertIn("2", msg)
            self.assertIn("424242", msg)
            self.assertNotIn(secret, msg)
        finally:
            gui.subprocess.run = orig_run
            if orig_os_name != "nt":
                os.name = orig_os_name


class SubagentTreeTests(unittest.TestCase):
    """resolve_tree() annotates /api/tasks rows for the subagent tree: any depth, loops cut,
    rows whose parent is not a task shown as roots (never dropped, never an endless walk)."""

    @staticmethod
    def rows(pairs):
        return gui.resolve_tree([{"name": n, "parent": p} for n, p in pairs])

    def by_name(self, pairs):
        return {r["name"]: r for r in self.rows(pairs)}

    def test_depth_four_chain_nests_under_each_parent(self):
        r = self.by_name([("orch", ""), ("sub", "orch"), ("subsub", "sub"), ("d3", "subsub"), ("d4", "d3")])
        self.assertEqual([r[n]["depth"] for n in ("orch", "sub", "subsub", "d3", "d4")], [0, 1, 2, 3, 4])
        self.assertEqual(r["d4"]["tree_parent"], "d3")
        self.assertEqual(r["orch"]["tree_parent"], "")
        self.assertFalse(any(x["parent_missing"] or x["parent_cycle"] for x in r.values()))

    def test_cycle_is_cut_at_smallest_member_and_self_parent_is_a_root(self):
        r = self.by_name([("x", "y"), ("y", "x"), ("z", "y"), ("s", "s")])
        self.assertEqual(r["x"]["tree_parent"], "")       # lexically smallest member of x<->y
        self.assertTrue(r["x"]["parent_cycle"])
        self.assertEqual(r["y"]["tree_parent"], "x")
        self.assertEqual(r["z"]["depth"], 2)
        self.assertEqual(r["s"]["tree_parent"], "")
        self.assertTrue(r["s"]["parent_cycle"])

    def test_orphan_with_deleted_parent_is_a_root_with_hint(self):
        r = self.by_name([("child", "deleted-task"), ("grandchild", "child")])
        self.assertEqual(r["child"]["tree_parent"], "")
        self.assertTrue(r["child"]["parent_missing"])
        self.assertEqual(r["child"]["depth"], 0)
        self.assertEqual(r["grandchild"]["depth"], 1)

    def test_very_deep_chain_needs_no_recursion(self):
        pairs = [("n0", "")] + [("n%d" % i, "n%d" % (i - 1)) for i in range(1, 5000)]
        r = self.by_name(pairs)
        self.assertEqual(r["n4999"]["depth"], 4999)

    def test_list_tasks_carries_tree_fields(self):
        scratch = tempfile.mkdtemp()
        orig = gui.LOGDIR
        try:
            gui.LOGDIR = scratch
            for name, parent in (("root", ""), ("kid", "root"), ("lost", "gone")):
                with open(os.path.join(scratch, name + ".meta"), "w", encoding="utf-8") as f:
                    f.write("state=done\nparent=%s\n" % parent)
                    if name == "kid":
                        f.write("model=example-max\nresolved_model=example\neffort=max\n")
            rows = {t["name"]: t for t in gui.list_tasks()}
            self.assertEqual(rows["kid"]["tree_parent"], "root")
            self.assertEqual((rows["kid"]["model_resolved"], rows["kid"]["effort"]), ("example", "max"))
            self.assertTrue(rows["lost"]["parent_missing"])
        finally:
            gui.LOGDIR = orig
            shutil.rmtree(scratch, ignore_errors=True)


class ChatParseToolAndThinkingTests(unittest.TestCase):
    """Chat data: tool calls carry name/arg/result plus status and exit code (the client shows
    them collapsed to one line); thinking stays a separate block (hidden by default)."""

    def blocks(self, *events):
        return gui.parse_output_blocks("\n".join(json.dumps(e) for e in events))

    def test_codex_started_then_completed_updates_one_block_with_exit_code(self):
        b = self.blocks(
            {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "pytest -q"}},
            {"type": "item.completed", "item": {"id": "i0", "type": "reasoning", "text": "plan the fix"}},
            {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "pytest -q",
                                                "aggregated_output": "1 failed", "exit_code": 2, "status": "failed"}},
            {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "One test fails."}})
        self.assertEqual([x["type"] for x in b], ["tool", "thinking", "text"])
        self.assertEqual((b[0]["name"], b[0]["arg"], b[0]["result"], b[0]["status"], b[0]["code"]),
                         ("exec", "pytest -q", "1 failed", "error", 2))

    def test_running_tool_is_marked_running(self):
        b = self.blocks({"type": "item.started", "item": {"id": "i9", "type": "command_execution", "command": "sleep 5"}})
        self.assertEqual(b[0]["status"], "running")

    def test_opencode_parts_text_tool_reasoning_and_error(self):
        b = self.blocks(
            {"type": "step_start", "part": {"type": "step-start"}},
            {"type": "reasoning", "part": {"type": "reasoning", "text": "think first"}},
            {"type": "tool_use", "part": {"type": "tool", "tool": "read", "callID": "c1",
                                          "state": {"status": "completed", "input": {"filePath": "a.py"},
                                                    "output": "print(1)", "time": {"start": 1000, "end": 1250}}}},
            {"type": "tool_use", "part": {"type": "tool", "tool": "bash", "callID": "c2",
                                          "state": {"status": "error", "input": {"command": "false"}, "error": "exit 1"}}},
            {"type": "text", "part": {"type": "text", "text": "Read it."}},
            {"type": "step_finish", "part": {"type": "step-finish"}})
        self.assertEqual([x["type"] for x in b], ["thinking", "tool", "tool", "text"])
        self.assertEqual(b[1]["name"], "read")
        self.assertIn("a.py", b[1]["arg"])
        self.assertEqual((b[1]["status"], b[1]["dur_ms"]), ("ok", 250))
        self.assertEqual((b[2]["status"], b[2]["result"]), ("error", "exit 1"))
        self.assertEqual(b[3]["text"], "Read it.")

    def test_claude_tool_result_matches_by_id_and_flags_errors(self):
        b = self.blocks(
            {"type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "hmm"},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "x"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "no such file"}], "is_error": True},
                {"type": "tool_result", "tool_use_id": "t1", "content": "a\nb"}]}})
        self.assertEqual([x["type"] for x in b], ["thinking", "tool", "tool"])
        self.assertEqual((b[1]["status"], b[1]["result"]), ("ok", "a\nb"))
        self.assertEqual((b[2]["status"], b[2]["result"]), ("error", "no such file"))

    def test_launcher_activity_lines_are_not_chat_text(self):
        b = gui.parse_output_blocks("[agent-activity] text hi\n[opencode] activity: step_start\nreal answer")
        self.assertEqual(b, [{"type": "text", "text": "real answer"}])


class ChatPayloadHistoryTests(unittest.TestCase):
    """dialog_payload: the whole history is pageable (limit grows from the end), every string
    is redacted, queued inbox messages and the outcome of a finished task are included."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        self._orig = gui.LOGDIR
        gui.LOGDIR = self.scratch
        gui._DIALOG_CACHE.clear()

    def tearDown(self):
        gui.LOGDIR = self._orig
        gui._DIALOG_CACHE.clear()
        shutil.rmtree(self.scratch, ignore_errors=True)

    def write(self, name, log, meta="engine=codex\nmodel=sol\nstate=done\nexit=0\n"):
        with open(os.path.join(self.scratch, name + ".log"), "w", encoding="utf-8") as f:
            f.write(log)
        with open(os.path.join(self.scratch, name + ".meta"), "w", encoding="utf-8") as f:
            f.write(meta)

    def test_limit_pages_from_the_end_and_has_more(self):
        log = "".join("\n========== [reply] 2026-08-12 10:%02d:00 | e ==========\n> ANSWER:\nmsg %d\n"
                      "---------- output ----------\nanswer %d\n" % (i, i, i) for i in range(50))
        self.write("t", log)
        p = gui.dialog_payload("t", limit=40)
        self.assertEqual((len(p["steps"]), p["offset"], p["has_more"]), (40, 10, True))
        self.assertEqual(p["steps"][-1]["prompt"], "msg 49")
        p = gui.dialog_payload("t", limit=500)
        self.assertEqual((len(p["steps"]), p["has_more"]), (50, False))

    def test_secrets_are_redacted_in_prompt_and_tool_io(self):
        secret = "sk-" + "A1b2C3d4" * 6
        event = {"type": "item.completed", "item": {"id": "1", "type": "command_execution",
                                                    "command": "export OPENAI_API_KEY=" + secret,
                                                    "aggregated_output": "token=" + secret, "exit_code": 0}}
        self.write("s", "\n========== [run] 2026-08-12 10:00:00 | e ==========\n> PROMPT:\nuse key " + secret +
                   "\n---------- output ----------\n" + json.dumps(event) + "\n")
        dumped = json.dumps(gui.dialog_payload("s"))
        self.assertNotIn(secret, dumped)
        self.assertIn("REDACTED", dumped)

    def test_diff_text_and_tool_results_keep_syntax_after_redaction(self):
        secret = "A1b2C3d4" * 6
        patch = ("--- a/file\n+++ b/file\n@@ -1,3 +1,4 @@ label\n-old\n-" + secret
                 + "\n+" + secret + "\n+token=\n+shortSecret\n context")
        events = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "```diff\n" + patch + "\n```"}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "git diff",
                                                "aggregated_output": patch, "exit_code": 0}},
            {"type": "item.completed", "item": {"type": "custom_tool_call", "name": "apply_patch",
                                                "output": "Output:\n" + patch}},
        ]
        self.write("diff", "\n".join(json.dumps(event) for event in events))
        blocks = gui.dialog_payload("diff")["steps"][0]["blocks"]
        redacted = patch.replace(secret, "[REDACTED]").replace("shortSecret", "[REDACTED]")
        self.assertEqual(blocks[0]["text"], "```diff\n" + redacted + "\n```")
        self.assertEqual(blocks[1]["result"], redacted)
        self.assertEqual(blocks[2]["result"], "Output:\n" + redacted)

    def test_live_task_age_uses_original_start_and_supports_legacy_timestamps(self):
        legacy = "2026-08-12 10:00:00"
        self.assertEqual(gui.task_age({"task_started_epoch": "100", "started_epoch": "160"}, 200), 100)
        self.assertEqual(gui.task_age({"task_started_epoch": "NaN", "started_epoch": "160"}, 200), 40)
        self.assertEqual(gui.task_age({"started": legacy}, gui._ts_epoch(legacy) + 8), 8)
        self.assertIsNone(gui.task_age({}, 200))

    def test_pending_inbox_messages_and_outcome(self):
        self.write("q", "\n========== [run] 2026-08-12 10:00:00 | e ==========\n> PROMPT:\ngo\n"
                        "---------- output ----------\nworking\n",
                   meta="engine=codex\nmodel=sol\nstate=error\nexit=3\nreason=provider failed\n")
        os.makedirs(os.path.join(self.scratch, "q.inbox"))
        with open(os.path.join(self.scratch, "q.inbox", "2.msg"), "w", encoding="utf-8") as f:
            f.write("second follow-up")
        p = gui.dialog_payload("q")
        self.assertEqual([(m["sequence"], m["text"]) for m in p["pending"]], [(2, "second follow-up")])
        self.assertEqual(p["outcome"]["state"], "error")
        self.assertEqual(p["outcome"]["exit"], "3")
        self.assertEqual(p["outcome"]["reason"], "provider failed")


class ContinuationOptionTests(unittest.TestCase):
    """send/resume may switch model/effort for the next turn; values become argv operands."""

    def test_valid_and_empty(self):
        self.assertEqual(gui.continuation_options({}), [])
        self.assertEqual(gui.continuation_options({"model": "opencode/big-pickle", "effort": "high"}),
                         ["-m", "opencode/big-pickle", "-f", "high"])

    def test_option_like_or_odd_values_are_refused(self):
        for bad in ("-rf", "--help", "a b", "x;y", 5, "m" * 300):
            with self.assertRaises(ValueError):
                gui.continuation_options({"model": bad})


class SubagentLineageTests(unittest.TestCase):
    """The provider process of task T passes AGENT_PARENT=T on, so a nested `neoxider run`
    records T as its parent; a parent chain that would loop back is refused."""

    def setUp(self):
        sys.path.insert(0, REPO_ROOT)
        from neoxider_agents.state import Store
        from neoxider_agents import lifecycle, runtime
        self.lifecycle, self.runtime = lifecycle, runtime
        self.scratch = tempfile.mkdtemp()
        self.store = Store(self.scratch)

    def tearDown(self):
        shutil.rmtree(self.scratch, ignore_errors=True)

    def test_child_environment_names_the_task_as_parent(self):
        self.assertEqual(self.runtime.child_lineage("orch-1"), {"AGENT_PARENT": "orch-1", "AGENT_TASK": "orch-1"})

    def test_checked_parent_refuses_self_and_loops_keeps_safe_fallback(self):
        cp = self.lifecycle.checked_parent
        self.store.update("a", parent="")
        self.store.update("b", parent="a")
        self.store.update("c", parent="b")
        self.assertEqual(cp(self.store, "d", "c"), "c")                # normal nesting
        self.assertEqual(cp(self.store, "a", "a"), "")                 # self
        self.assertEqual(cp(self.store, "a", "c"), "")                 # c -> b -> a: loop
        self.assertEqual(cp(self.store, "c", "c", fallback="b"), "b")  # self-restart keeps old parent
        self.assertEqual(cp(self.store, "x", "deleted-task"), "deleted-task")  # missing parent kept
        self.assertEqual(cp(self.store, "x", "/root/orchestrator"), "/root/orchestrator")


class SpawnLineageEnvTests(unittest.TestCase):
    def setUp(self):
        self.original_popen = gui.subprocess.Popen
        self.calls = []
        gui.subprocess.Popen = lambda argv, **kw: self.calls.append((argv, kw)) or types.SimpleNamespace(pid=1)
        self.saved = {k: os.environ.get(k) for k in ("AGENT_TASK", "AGENT_PARENT")}

    def tearDown(self):
        gui.subprocess.Popen = self.original_popen
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_panel_started_inside_an_agent_does_not_file_user_actions_under_it(self):
        os.environ["AGENT_TASK"] = "outer"
        os.environ["AGENT_PARENT"] = "outer"
        gui.spawn(["list"])
        env = self.calls[-1][1]["env"]
        self.assertNotIn("AGENT_PARENT", env)
        self.assertNotIn("AGENT_TASK", env)

    def test_explicit_orchestrator_parent_outside_agents_is_kept(self):
        os.environ.pop("AGENT_TASK", None)
        os.environ["AGENT_PARENT"] = "my-orchestrator"
        gui.spawn(["list"])
        self.assertEqual(self.calls[-1][1]["env"]["AGENT_PARENT"], "my-orchestrator")


class DialogRecordsTests(unittest.TestCase):
    """C2 /api/dialog records payload: journal path, fallback path, paging, revision."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix="gui-dialog-records-")
        self._orig = gui.LOGDIR
        gui.LOGDIR = self.scratch
        gui._DIALOG_CACHE.clear()
        gui._JOURNAL_CACHE.clear()
        gui._RECEIPT_CACHE.clear()
        gui._TASK_LIST_CACHE = (None, {})

    def tearDown(self):
        gui.LOGDIR = self._orig
        gui._DIALOG_CACHE.clear()
        gui._JOURNAL_CACHE.clear()
        gui._RECEIPT_CACHE.clear()
        gui._TASK_LIST_CACHE = (None, {})
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _write(self, name, suffix, text):
        with open(os.path.join(self.scratch, name + suffix), "w", encoding="utf-8") as f:
            f.write(text)

    def _journal_task(self, name="jtask", state="done"):
        self._write(name, ".meta", "engine=codex\nstate=%s\n" % state)
        records = [
            {"seq": 1, "at": 1.0, "turn": 0, "kind": "user", "text": "hello", "source": "run"},
            {"seq": 2, "at": 2.0, "turn": 0, "kind": "tool", "id": "t2", "name": "read",
             "arg": "a.py", "status": "running", "exit": None, "duration": None, "update": False},
            {"seq": 3, "at": 3.0, "turn": 0, "kind": "tool", "id": "t2", "name": "read",
             "arg": "a.py", "status": "ok", "exit": 0, "duration": 1.2, "update": True},
            {"seq": 4, "at": 4.0, "turn": 0, "kind": "assistant", "text": "done", "final": True},
            {"seq": 5, "at": 5.0, "turn": 0, "kind": "turn_end", "state": "done", "exit": 0, "reason": ""},
        ]
        self._write(name, ".dialog.jsonl", "".join(json.dumps(r) + "\n" for r in records))
        return records

    def test_journal_passthrough_after_before_and_default_tail(self):
        records = self._journal_task()
        page = gui.dialog_records_payload("jtask")
        self.assertEqual(page["records"], records)
        self.assertEqual((page["last_seq"], page["first_seq"], page["has_more_before"]), (5, 1, False))
        newer = gui.dialog_records_payload("jtask", after=3)
        self.assertEqual([r["seq"] for r in newer["records"]], [4, 5])
        older = gui.dialog_records_payload("jtask", before=5, limit=2)
        self.assertEqual([r["seq"] for r in older["records"]], [3, 4])
        self.assertEqual((older["first_seq"], older["has_more_before"]), (3, True))
        tail = gui.dialog_records_payload("jtask", limit=2)
        self.assertEqual([r["seq"] for r in tail["records"]], [4, 5])
        self.assertTrue(tail["has_more_before"])
        # tool update record stays an update addressed by the same id
        self.assertTrue(page["records"][2]["update"])
        self.assertEqual(page["records"][1]["id"], page["records"][2]["id"])
        # legacy-parity fields computed as in dialog_payload
        self.assertEqual(page["outcome"], {"state": "done", "exit": "", "reason": ""})
        self.assertEqual((page["engine"], page["model"], page["parent"]), ("codex", "?", ""))
        self.assertIn("workdir", page["paths"])
        self.assertEqual(page["activity"], [])
        self.assertEqual((page["handoff_from"], page["handoff_to"]), ("", ""))
        row = gui.list_tasks()[0]
        self.assertEqual((row["handoff_from"], row["handoff_to"]), ("", ""))
        self.assertGreater(page["now"], 0)
        # has_more_after: truncated after-page true, drained page false
        truncated = gui.dialog_records_payload("jtask", after=1, limit=2)
        self.assertEqual([r["seq"] for r in truncated["records"]], [2, 3])
        self.assertTrue(truncated["has_more_after"])
        drained = gui.dialog_records_payload("jtask", after=3)
        self.assertEqual([r["seq"] for r in drained["records"]], [4, 5])
        self.assertFalse(drained["has_more_after"])

    def test_revision_ignores_heartbeat_but_tracks_append_state_pending(self):
        self._journal_task(state="running")
        first = gui.dialog_records_payload("jtask")
        self._write("jtask", ".meta",
                    "engine=codex\nstate=running\nactivity_epoch=9999999999\n"
                    "last_activity=command x\npartial_result=frag\ntokens=12345\n")
        same = gui.dialog_records_payload("jtask")
        self.assertEqual(same["revision"], first["revision"])  # heartbeat excluded even with parity fields present
        self.assertIn("outcome", same)
        self.assertIn("paths", same)
        self.assertIn("activity", same)
        self.assertNotEqual(same["activity"], [])  # heartbeat activity is reported, just not revision-feeding
        with open(os.path.join(self.scratch, "jtask.dialog.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"seq": 6, "at": 6.0, "turn": 1, "kind": "assistant",
                                "text": "more", "final": True}) + "\n")
        appended = gui.dialog_records_payload("jtask")
        self.assertNotEqual(appended["revision"], first["revision"])
        self._write("jtask", ".meta", "engine=codex\nstate=done\n")
        self.assertNotEqual(gui.dialog_records_payload("jtask")["revision"], appended["revision"])
        before_pending = gui.dialog_records_payload("jtask")["revision"]
        os.makedirs(os.path.join(self.scratch, "jtask.inbox"))
        with open(os.path.join(self.scratch, "jtask.inbox", "9.msg"), "w", encoding="utf-8") as f:
            f.write("queued follow")
        self.assertNotEqual(gui.dialog_records_payload("jtask")["revision"], before_pending)

    def test_pending_excludes_sequence_already_a_user_record(self):
        self._write("ptask", ".meta", "engine=junie\nstate=done\nhandoff_from=orig-task\nhandoff_to=ptask\n")
        self._write("ptask", ".dialog.jsonl",
                    json.dumps({"seq": 1, "at": 1.0, "turn": 1, "kind": "user",
                                "text": "already delivered", "source": "send", "sequence": 7}) + "\n")
        os.makedirs(os.path.join(self.scratch, "ptask.inbox"))
        for seq in (7, 8):
            with open(os.path.join(self.scratch, "ptask.inbox", "%d.msg" % seq), "w", encoding="utf-8") as f:
                f.write("msg %d" % seq)
        page = gui.dialog_records_payload("ptask")
        self.assertEqual([p["sequence"] for p in page["pending"]], [8])
        self.assertEqual(page["capabilities"], {"supports_interrupt": False,
                                                "supports_steer": False, "supports_resume": True})
        self.assertEqual((page["handoff_from"], page["handoff_to"]), ("orig-task", "ptask"))

    def test_journal_tail_cache_append_torn_truncate_and_isolation(self):
        self._write("jt", ".meta", "engine=codex\nstate=done\n")
        line1 = json.dumps({"seq": 1, "turn": 0, "kind": "user", "text": "one"})
        line2 = json.dumps({"seq": 2, "turn": 0, "kind": "assistant", "text": "two", "final": True})
        line3 = json.dumps({"seq": 3, "turn": 1, "kind": "user", "text": "three"})
        self._write("jt", ".dialog.jsonl", line1 + "\n" + line2[:15])  # torn tail
        recs, _ = gui._dialog_journal_records("jt")
        self.assertEqual([r["seq"] for r in recs], [1])
        with open(os.path.join(self.scratch, "jt.dialog.jsonl"), "a", encoding="utf-8") as f:
            f.write(line2[15:] + "\n" + line3 + "\n")  # torn line completed exactly once
        recs, _ = gui._dialog_journal_records("jt")
        self.assertEqual([r["seq"] for r in recs], [1, 2, 3])
        recs, _ = gui._dialog_journal_records("jt")
        self.assertEqual([r["seq"] for r in recs], [1, 2, 3])  # cache hit, no duplicate
        self._write("jt", ".dialog.jsonl", line1 + "\n")  # truncation -> full reread
        recs, _ = gui._dialog_journal_records("jt")
        self.assertEqual([r["seq"] for r in recs], [1])
        self._write("ot", ".meta", "engine=codex\nstate=done\n")
        self._write("ot", ".dialog.jsonl", json.dumps({"seq": 9, "turn": 0, "kind": "user", "text": "other"}) + "\n")
        self.assertEqual([r["seq"] for r in gui._dialog_journal_records("ot")[0]], [9])
        self.assertEqual([r["seq"] for r in gui._dialog_journal_records("jt")[0]], [1])

    def test_journal_without_launch_source_prepends_fallback(self):
        from neoxider_agents.dialog import DialogJournal
        from neoxider_agents.state import Store
        log = ("\n========== [run] 2026-08-12 10:00:00 | engine=codex ==========" + "\n"
               "> PROMPT:\nfirst ask\n---------- output ----------\nfirst answer\n"
               "========== [reply] 2026-08-12 10:05:00 | engine=codex ==========" + "\n"
               "> ANSWER:\nMessage #3:\nsecond ask\n---------- output ----------\nsecond answer\n")
        self._write("pre", ".log", log)
        self._write("pre", ".meta", "engine=codex\nstate=done\n")
        store = Store(self.scratch)
        journal = DialogJournal(store, "pre")
        journal.begin_turn("third ask", source="send")  # resumed pre-upgrade owner: turn 0 but source=send
        journal.feed(None, "third answer")
        journal.turn_end("done", 0)
        journal_records = [json.loads(line) for line in
                           store.path("pre", ".dialog.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        journal_seqs = [r["seq"] for r in journal_records]
        sent = {}

        class FakeHandler:
            path = "/api/dialog?task=pre"
            client_address = ("127.0.0.1", 4242)
            headers = {"Host": "127.0.0.1:8765"}
            _reject_unauthorized = gui.H._reject_unauthorized

            def _send(self, code, body, ctype="application/json"):
                sent["code"], sent["body"] = code, body

        gui.H.do_GET(FakeHandler())
        self.assertEqual(sent["code"], 200)
        records = json.loads(sent["body"])["records"]
        texts = [str(r.get("text") or "").strip() for r in records]
        self.assertEqual([texts[i] for i, r in enumerate(records) if r["kind"] == "user"],
                         ["first ask", "second ask", "third ask"])
        self.assertEqual([texts[i] for i, r in enumerate(records) if r["kind"] == "assistant"],
                         ["first answer", "second answer", "third answer"])
        self.assertEqual(texts.count("third ask"), 1)
        by_text = {texts[i]: r["seq"] for i, r in enumerate(records) if texts[i]}
        self.assertEqual([by_text["third ask"], by_text["third answer"]], journal_seqs[:2])
        self.assertTrue(all(r["seq"] < journal_seqs[0] for r, text in zip(records, texts)
                            if text in ("first ask", "second ask")))
        self.assertEqual(gui.dialog_records_payload("pre", after=journal_seqs[-1])["records"], [])
        older = gui.dialog_records_payload("pre", before=journal_seqs[0])
        self.assertEqual([str(r.get("text") or "").strip() for r in older["records"]],
                         ["first ask", "first answer", "second ask", "second answer"])
        # regression: journal whose first user source="run" -> passthrough, no prepend
        self._write("zero", ".meta", "engine=codex\nstate=done\n")
        journal2 = DialogJournal(store, "zero")
        journal2.begin_turn("hi", source="run")
        journal2.feed(None, "yo")
        journal2.turn_end("done", 0)
        file_recs = [json.loads(line) for line in
                     store.path("zero", ".dialog.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(gui.dialog_records_payload("zero")["records"], file_recs)
        # empty journal file + log -> fallback records with their own seqs
        self._write("pre2", ".log", log)
        self._write("pre2", ".meta", "engine=codex\nstate=done\n")
        self._write("pre2", ".dialog.jsonl", "")
        empty_records = gui.dialog_records_payload("pre2")["records"]
        self.assertEqual(empty_records[0]["text"], "first ask")
        self.assertEqual([r["seq"] for r in empty_records], list(range(1, len(empty_records) + 1)))

    def test_dialog_negative_seq_params_page_merged_history(self):
        from neoxider_agents.dialog import DialogJournal
        from neoxider_agents.state import Store
        log = ("\n========== [run] 2026-08-12 10:00:00 | engine=codex ==========\n"
               "> PROMPT:\nfirst ask\n---------- output ----------\nfirst answer\n"
               "========== [reply] 2026-08-12 10:05:00 | engine=codex ==========\n"
               "> ANSWER:\nMessage #3:\nsecond ask\n---------- output ----------\nsecond answer\n")
        self._write("neg", ".log", log)
        self._write("neg", ".meta", "engine=codex\nstate=done\n")
        journal = DialogJournal(Store(self.scratch), "neg")
        journal.begin_turn("third ask", source="send")
        journal.feed(None, "third answer")
        journal.turn_end("done", 0)

        def get(query):
            sent = {}

            class FakeHandler:
                path = "/api/dialog?" + query
                client_address = ("127.0.0.1", 4242)
                headers = {"Host": "127.0.0.1:8765"}
                _reject_unauthorized = gui.H._reject_unauthorized

                def _send(self, code, body, ctype="application/json"):
                    sent["code"], sent["body"] = code, body

            gui.H.do_GET(FakeHandler())
            return sent["code"], json.loads(sent["body"])

        code, page = get("task=neg&before=-2")
        self.assertEqual(code, 200)
        self.assertEqual([(r["seq"], r["text"]) for r in page["records"]], [(-3, "first ask")])
        code, page = get("task=neg&before=0")
        self.assertEqual(code, 200)
        self.assertEqual([r["seq"] for r in page["records"]], [-3, -2, -1])
        code, page = get("task=neg&after=-1")
        self.assertEqual(code, 200)
        self.assertEqual([r["seq"] for r in page["records"]], [0, 1, 2, 3])
        for junk in ("before=-x", "before=1.5", "before=+3", "after=-"):
            with self.subTest(query=junk):
                self.assertEqual(get("task=neg&" + junk)[0], 400)

    def test_dialog_tool_available_redacted_and_endpoint(self):
        secret = "sk-" + "A1b2C3d4" * 6
        event = {"type": "item.completed", "item": {"id": "call-1", "type": "command_execution",
                 "command": "echo " + secret, "aggregated_output": "token=" + secret, "exit_code": 0}}
        self._write("tt", ".log", "\n========== [run] 2026-08-12 10:00:00 | e ==========\n"
                                  "> PROMPT:\ngo\n---------- output ----------\n" + json.dumps(event) + "\n")
        self._write("tt", ".meta", "engine=codex\nstate=done\n")
        out = gui.dialog_tool_payload("tt", "codex:call-1")
        self.assertTrue(out["available"])
        self.assertEqual(out["name"], "exec")
        self.assertNotIn(secret, json.dumps(out))
        self.assertIn("REDACTED", out["result"] + out["arg"])
        self.assertTrue(gui.dialog_tool_payload("tt", "call-1")["available"])  # journal raw id suffix match
        self._write("gone", ".meta", "engine=codex\nstate=done\n")
        self.assertEqual(gui.dialog_tool_payload("gone", "call-1"),
                         {"id": "call-1", "available": False, "error": "no longer available"})
        for bad in (("tt", ""), ("tt", "x" * 129), ("../x", "call-1")):
            with self.assertRaises(ValueError):
                gui.dialog_tool_payload(*bad)
        sent = {}

        class FakeHandler:
            path = "/api/dialog/tool?task=tt&id=codex:call-1"
            client_address = ("127.0.0.1", 4242)
            headers = {"Host": "127.0.0.1:8765"}
            _reject_unauthorized = gui.H._reject_unauthorized

            def _send(self, code, body, ctype="application/json"):
                sent["code"], sent["body"] = code, body

        gui.H.do_GET(FakeHandler())
        self.assertEqual(sent["code"], 200)
        self.assertTrue(json.loads(sent["body"])["available"])

    def test_old_task_without_journal_falls_back_to_raw_log(self):
        from neoxider_agents.lifecycle import TERSE
        suffix = TERSE
        log = ("\n========== [run] 2026-08-12 10:00:00 | engine=codex ==========\n"
               "> PROMPT:\nfix it" + suffix + "\n---------- output ----------\n"
               + json.dumps({"type": "tool_use", "part": {"tool": "read",
                            "state": {"status": "completed", "input": {"file_path": "a.py"},
                                      "output": "file contents"}}}) + "\n"
               "---------- output ----------\nAll fixed.\n")
        self._write("oldtask", ".log", log)
        self._write("oldtask", ".meta", "engine=codex\nstate=done\n")
        page = gui.dialog_records_payload("oldtask")
        kinds = [r["kind"] for r in page["records"]]
        self.assertEqual(kinds[0], "user")
        self.assertEqual(page["records"][0]["text"], "fix it")
        self.assertNotIn("[Style]", json.dumps(page["records"]))
        tool = next(r for r in page["records"] if r["kind"] == "tool")
        self.assertEqual(tool["id"], "t%d" % tool["seq"])  # synthesized per C1 t<seq> (no provider id kept here)
        self.assertEqual(tool.get("result"), "file contents")  # fallback keeps output for the records consumer
        self.assertEqual(page["records"][-1]["text"].strip(), "All fixed.")


class CapabilitiesTests(unittest.TestCase):
    def test_descriptor_defaults(self):
        self.assertEqual(gui.provider_capabilities("junie"),
                         {"supports_interrupt": False, "supports_steer": False, "supports_resume": True})
        self.assertEqual(gui.provider_capabilities("codex"),
                         {"supports_interrupt": True, "supports_steer": False, "supports_resume": True})
        self.assertEqual(gui.provider_capabilities("no-such"),
                         {"supports_interrupt": True, "supports_steer": False, "supports_resume": True})


class _FakeLiveStore:
    """Mirrors PERF Store.live(): NAME.live.json dict, {} when absent/malformed."""

    def __init__(self, root):
        self.root = root

    def path(self, name, suffix):
        return Path(self.root) / (name + suffix)

    def read(self, name):
        return {}

    def live(self, name):
        try:
            data = json.loads(self.path(name, ".live.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


class LiveMetaTests(unittest.TestCase):
    """C7 heartbeat sidecar reads (r7): this worktree's Store has no live(), so the
    fake above supplies it via the cached _state_store() seam."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix="gui-live-meta-")
        self._orig_logdir, self._orig_state_store = gui.LOGDIR, gui._state_store
        gui.LOGDIR = self.scratch
        gui._DIALOG_CACHE.clear()
        self.fake = _FakeLiveStore(self.scratch)
        gui._state_store = lambda: self.fake

    def tearDown(self):
        gui.LOGDIR, gui._state_store = self._orig_logdir, self._orig_state_store
        gui._DIALOG_CACHE.clear()
        shutil.rmtree(self.scratch, ignore_errors=True)

    def _write(self, name, suffix, text):
        with open(os.path.join(self.scratch, name + suffix), "w", encoding="utf-8") as f:
            f.write(text)

    def test_live_values_feed_activity_mtime_and_activity(self):
        self._write("ltask", ".meta", "state=done\nengine=codex\n")
        self._write("ltask", ".live.json", json.dumps({
            "activity_epoch": 12345.5, "last_activity": "command Reading sources",
            "partial_result": "Working through the sources"}))
        meta = gui.read_meta("ltask")
        self.assertNotIn("activity_epoch", meta)
        self.assertEqual(gui.activity_mtime("ltask", meta), 12345.5)
        merged = gui.live_meta("ltask", meta)
        self.assertEqual(merged["last_activity"], "command Reading sources")
        now = gui.time.time()
        self._write("ltask", ".live.json", json.dumps({
            "activity_epoch": now, "last_activity": "command Reading sources"}))
        activity = gui.recent_task_activity("ltask", gui.read_meta("ltask"))
        self.assertEqual(activity[0]["detail"], "command Reading sources")

    def test_live_overrides_stale_meta_and_malformed_falls_back(self):
        self._write("ltask", ".meta", "state=done\nactivity_epoch=111.0\nlast_activity=command stale\n")
        self._write("ltask", ".live.json", json.dumps({"activity_epoch": 222.0}))
        meta = gui.read_meta("ltask")
        self.assertEqual(gui.activity_mtime("ltask", meta), 222.0)
        self._write("ltask", ".live.json", "{malformed")
        self.assertEqual(gui.activity_mtime("ltask", meta), 111.0)
        self.assertEqual(gui.live_meta("ltask", meta)["last_activity"], "command stale")
        # a store without live() (pre-merge) leaves meta untouched, no I/O error
        self.assertEqual(gui.live_meta("ltask", meta, store=object())["activity_epoch"], "111.0")

    def test_dialog_consumers_see_live_partial_and_activity(self):
        self._write("ltask", ".meta", "state=running\nengine=opencode\n")
        self._write("ltask", ".live.json", json.dumps({
            "activity_epoch": gui.time.time(), "last_activity": "command Reading sources",
            "partial_result": "Working through the sources"}))
        with mock.patch("neoxider_agents.lifecycle.owner_alive", return_value=True):
            legacy = gui.dialog_payload("ltask")
            records = gui.dialog_records_payload("ltask")
        self.assertEqual(legacy["activity"][0]["detail"], "command Reading sources")
        self.assertEqual(legacy["partial_reply"], "Working through the sources")
        self.assertEqual(records["activity"][0]["detail"], "command Reading sources")


if __name__ == "__main__":
    unittest.main()
