"""limits reads Codex's session logs and Claude's task stream logs, and spends a probe only after the recorded reset."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import limits  # noqa: E402

CODEX_FIELDS = {"engine", "state", "windows", "reset", "refused_at", "source"}


def write_task_log(root, name, lines, engine="claude", age=0):
    """A task's raw stream log and the meta that names its engine, as neoxider leaves them."""
    Path(root, name + ".meta").write_text("engine=%s\nstate=done\n" % engine, encoding="utf-8")
    path = Path(root, name + ".log")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def claude_event(seven_day, resets_in=3 * 86400, written_ago=None, status="allowed", five_hour=None,
                 five_hour_resets_in=3600):
    """A Claude Code stream-json rate_limit_event; utilization is a fraction, resetsAt epoch seconds."""
    now = time.time()
    unified = {"seven_day": {"utilization": seven_day, "resetsAt": int(now + resets_in), "status": "allowed"}}
    if five_hour is not None:
        unified["five_hour"] = {"utilization": five_hour, "resetsAt": int(now + five_hour_resets_in)}
    event = {"type": "rate_limit_event", "rate_limit_info": {
        "status": status, "resetsAt": int(now + resets_in), "rateLimitType": "seven_day", "overageStatus": "rejected",
        "isUsingOverage": False, "unifiedWindows": unified},
        "uuid": "00000000-0000-4000-8000-000000000001", "session_id": "00000000-0000-4000-8000-000000000002"}
    if written_ago is not None:
        moment = datetime.now(timezone.utc) - timedelta(seconds=written_ago)
        event["written_at"] = moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps(event, separators=(",", ":"))


def write_refusal(root, engine, recorded_epoch, resets="7.5 h", resets_epoch=None, model="fixture-model"):
    """A refusal as a limited task records it in limits.json."""
    path = Path(root, "limits.json")
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        known = {}
    known[engine] = {"model": model, "resets": resets, "resets_epoch": resets_epoch, "recorded_epoch": recorded_epoch,
                     "reason": "Free usage limit reached. (provider reports reset in %s)" % resets}
    path.write_text(json.dumps(known), encoding="utf-8")


def run_command(opts, args=()):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = limits.command(opts, list(args))
    return code, out.getvalue()


def write_session(home, lines, name="rollout-a.jsonl", age=0):
    folder = Path(home, "sessions", "2026", "12", "02")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def rate_event(primary, secondary):
    return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": primary, "window_minutes": 300, "resets_in_seconds": 600},
        "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_in_seconds": 86400}}}})


def refusal(when):
    text = when.strftime("%b ") + str(when.day) + "th, " + when.strftime("%Y %I:%M %p").lstrip("0")
    return json.dumps({"type": "event_msg", "payload": {"type": "error",
                       "message": "You've hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase "
                                  "more credits or try again at %s." % text}})


class LimitsTests(unittest.TestCase):
    def setUp(self):
        go = mock.patch.object(limits, "opencode_go_limits", return_value=None)
        go.start()
        self.addCleanup(go.stop)
        # A bare `limits` also reads Claude task logs and limits.json: keep them away from the real agent logs.
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        environment = mock.patch.dict(os.environ, {"AGENT_CLI_LOGS": logs.name})
        environment.start()
        self.addCleanup(environment.stop)

    def test_codex_large_history_reads_only_tail_when_latest_window_answers(self):
        with tempfile.TemporaryDirectory() as home:
            path = write_session(home, [])
            with path.open("wb") as stream:
                stream.seek(24 * 1024 * 1024)
                stream.write(b"\n" + rate_event(1, 2).encode())
            with path.open("rb") as stream, mock.patch.object(limits, "open", return_value=stream, create=True):
                read = stream.read
                with mock.patch.object(stream, "read", wraps=read) as calls:
                    result = limits.read_codex(home)
            self.assertEqual(limits.AVAILABLE, result["state"])
            self.assertEqual(2, result["windows"]["secondary"]["used_percent"])
            self.assertTrue(calls.call_args_list)
            self.assertLessEqual(sum(call.args[0] for call in calls.call_args_list), 256 * 1024)
            self.assertTrue(all(call.args[0] > 0 for call in calls.call_args_list))

    def test_codex_reverse_reader_preserves_split_events_and_partial_tail(self):
        later = datetime.now() + timedelta(days=1)
        lines = [rate_event(42, 87), "ж" * 150000, refusal(later), '{"rate_limits":']
        with tempfile.TemporaryDirectory() as home:
            path = write_session(home, [])
            path.write_bytes("\r\n".join(lines).encode("utf-8"))
            with path.open("rb") as f:
                self.assertEqual(list(reversed(lines)), list(limits._reverse_jsonl(f, 37)))
            result = limits.read_codex(home)
            self.assertEqual(limits.LIMITED, result["state"])
            self.assertEqual(87, result["windows"]["secondary"]["used_percent"])

    def test_windows_below_the_cap_read_as_available(self):
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [rate_event(34.0, 80.0)])
            report = limits.read_codex(home)
            self.assertEqual(limits.AVAILABLE, report["state"])
            self.assertEqual(34.0, report["windows"]["primary"]["used_percent"])
            self.assertIn("weekly 80%", limits.describe(report))

    def test_a_refusal_with_a_future_reset_reads_as_limited_until_then(self):
        with tempfile.TemporaryDirectory() as home:
            later = datetime.now() + timedelta(days=1)
            write_session(home, [rate_event(10.0, 20.0), refusal(later)])
            report = limits.read_codex(home)
            self.assertEqual(limits.LIMITED, report["state"])
            self.assertEqual(later.strftime("%Y-%m-%d %H:%M"), report["reset"])

    def test_a_past_reset_is_not_trusted_either_way(self):
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [refusal(datetime.now() - timedelta(hours=2))])
            self.assertEqual(limits.UNKNOWN, limits.read_codex(home)["state"])

    def test_the_newest_session_wins(self):
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [rate_event(100.0, 100.0)], name="old.jsonl", age=3600)
            write_session(home, [rate_event(5.0, 6.0)], name="new.jsonl")
            self.assertEqual(limits.AVAILABLE, limits.read_codex(home)["state"])

    def test_no_logs_is_unknown(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(limits.UNKNOWN, limits.read_codex(home)["state"])

    def test_probe_is_not_spent_before_the_recorded_reset(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                mock.patch.object(limits, "probe_codex") as probe:
            write_session(home, [refusal(datetime.now() + timedelta(hours=3))])
            code = limits.command({"--probe": True}, [])
            probe.assert_not_called()
            self.assertEqual(3, code)

    def test_probe_decides_once_the_reset_has_passed(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                mock.patch.object(limits, "probe_codex", return_value=(limits.AVAILABLE, "answered")) as probe:
            write_session(home, [refusal(datetime.now() - timedelta(minutes=5))])
            code = limits.command({"--probe": True}, [])
            probe.assert_called_once()
            self.assertEqual(0, code)

    def test_a_successful_turn_after_the_refusal_makes_it_stale(self):
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [refusal(datetime.now() + timedelta(days=1)), rate_event(3.0, 40.0)])
            report = limits.read_codex(home)
            self.assertEqual(limits.AVAILABLE, report["state"])
            self.assertIsNone(report["reset"])

    def test_a_capped_turn_after_the_refusal_keeps_it_limited(self):
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [refusal(datetime.now() + timedelta(days=1)), rate_event(100.0, 100.0)])
            self.assertEqual(limits.LIMITED, limits.read_codex(home)["state"])

    def test_a_window_whose_reset_has_passed_no_longer_caps(self):
        with tempfile.TemporaryDirectory() as home:
            old = json.loads(rate_event(100.0, 50.0))
            old["timestamp"] = (datetime.now(timezone.utc) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            write_session(home, [json.dumps(old)])
            self.assertEqual(limits.AVAILABLE, limits.read_codex(home)["state"])

    def test_an_old_refusal_is_rechecked_before_its_stated_reset(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}),                 mock.patch.object(limits, "probe_codex", return_value=(limits.AVAILABLE, "answered")) as probe:
            write_session(home, [refusal(datetime.now() + timedelta(days=1))], age=2 * 3600)
            code = limits.command({"--probe": True}, [])
            probe.assert_called_once()
            self.assertEqual(0, code)

    def test_force_probes_a_recent_refusal_at_once(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}),                 mock.patch.object(limits, "probe_codex", return_value=(limits.AVAILABLE, "answered")) as probe:
            write_session(home, [refusal(datetime.now() + timedelta(days=1))])
            code = limits.command({"--probe": True, "--force": True}, [])
            probe.assert_called_once()
            self.assertEqual(0, code)

    def test_an_unknown_engine_is_refused_by_name(self):
        with self.assertRaises(ValueError):
            limits.command({"engine": "no-such-engine"}, [])

    def test_probe_is_refused_for_an_engine_without_one(self):
        with self.assertRaises(ValueError):
            limits.command({"engine": "claude", "--probe": True}, [])

    def test_the_codex_report_keeps_its_fields(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}):
            write_session(home, [rate_event(34.0, 80.0)])
            code, out = run_command({"engine": "codex", "--json": True})
            self.assertEqual(CODEX_FIELDS, set(json.loads(out)))
            self.assertEqual(0, code)

    # 2026-12-03 regression: the limit was lifted days early, a newer turn answered with a credits plan
    # (rate_limits primary/secondary null), and the older refusal still read as limited until its stated reset.
    def test_a_newer_answered_session_without_windows_lifts_an_older_refusal(self):
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [refusal(datetime.now() + timedelta(days=6))], name="refused.jsonl", age=3600)
            answered = json.dumps({"type": "event_msg", "payload": {
                "type": "token_count", "info": {"total_token_usage": {"input_tokens": 30645}},
                "rate_limits": {"limit_id": "premium", "primary": None, "secondary": None,
                                "rate_limit_reached_type": None}}})
            write_session(home, [answered], name="answered.jsonl")
            report = limits.read_codex(home)
            self.assertEqual(limits.AVAILABLE, report["state"])
            self.assertIsNone(report["reset"])

    def test_a_refused_turns_own_token_count_is_not_an_answer(self):
        # A refused turn logs token_count with info null (and null windows on a credits plan) before the refusal.
        with tempfile.TemporaryDirectory() as home:
            write_session(home, [refusal(datetime.now() + timedelta(days=6))], name="refused.jsonl", age=3600)
            unanswered = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None,
                "rate_limits": {"limit_id": "premium", "primary": None, "secondary": None,
                                "rate_limit_reached_type": None}}})
            write_session(home, [unanswered], name="refusing-now.jsonl")
            self.assertEqual(limits.LIMITED, limits.read_codex(home)["state"])

    def test_a_turn_that_reports_a_reached_limit_reads_as_limited(self):
        with tempfile.TemporaryDirectory() as home:
            reached = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
                "primary": None, "secondary": None, "rate_limit_reached_type": "usage_limit"}}})
            write_session(home, [reached])
            self.assertEqual(limits.LIMITED, limits.read_codex(home)["state"])

    def test_probe_spends_nothing_while_the_last_turn_answered(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                mock.patch.object(limits, "probe_codex") as probe:
            write_session(home, [rate_event(5.0, 6.0)])
            self.assertEqual(0, limits.command({"--probe": True}, []))
            probe.assert_not_called()

    def test_polling_probe_spends_at_most_one_call_per_interval(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                mock.patch.object(limits, "probe_codex", return_value=(limits.LIMITED, "usage limit")) as probe:
            write_session(home, [refusal(datetime.now() + timedelta(days=1))], age=2 * 3600)
            for _ in range(3):
                limits.command({"--probe": True}, [])
            probe.assert_called_once()

    def test_an_answered_probe_clears_the_recorded_refusal_and_outranks_the_old_log(self):
        from neoxider_agents import providers
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                mock.patch.object(limits, "probe_codex", return_value=(limits.AVAILABLE, "answered")):
            write_session(home, [refusal(datetime.now() + timedelta(days=6))], age=2 * 3600)
            write_refusal(os.environ["AGENT_CLI_LOGS"], "codex", time.time() - 2 * 3600,
                          resets_epoch=time.time() + 6 * 86400)
            self.assertIn("codex", providers.known_limits())
            self.assertEqual(0, limits.command({"--probe": True}, []))
            self.assertNotIn("codex", providers.known_limits())
            # The probe left no session behind: the next plain read still trusts the probe over the old refusal.
            self.assertEqual(0, limits.command({}, []))

    def test_revive_gate_resumes_codex_only_once_it_answers_again(self):
        from neoxider_agents import providers
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as store_root, \
                mock.patch.dict(os.environ, {"CODEX_HOME": home}):
            write_session(home, [refusal(datetime.now() + timedelta(days=6))], age=2 * 3600)
            write_refusal(store_root, "codex", time.time() - 2 * 3600, resets_epoch=time.time() + 6 * 86400)
            with mock.patch.object(limits, "probe_codex", return_value=(limits.LIMITED, "usage limit")):
                self.assertFalse(limits.codex_answers_again(store_root))
            self.assertIn("codex", providers.known_limits(store_root))
            Path(os.environ["AGENT_CLI_LOGS"], "codex-probe.json").unlink()  # the next interval has come
            with mock.patch.object(limits, "probe_codex", return_value=(limits.AVAILABLE, "answered")):
                self.assertTrue(limits.codex_answers_again(store_root))
            self.assertNotIn("codex", providers.known_limits(store_root))

    def test_an_answer_older_than_the_recorded_refusal_does_not_lift_it(self):
        # A task with its own CODEX_HOME was refused after the last answer in ~/.codex; a later follow-up written
        # to that old session (fresh file time) is not an answer.
        from neoxider_agents import providers
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as store_root, \
                mock.patch.dict(os.environ, {"CODEX_HOME": home}):
            answer = json.loads(rate_event(5.0, 6.0))
            answer["timestamp"] = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            follow_up = json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "next"}})
            write_session(home, [json.dumps(answer), follow_up])
            write_refusal(store_root, "codex", time.time() - 1800, resets_epoch=time.time() + 6 * 86400)
            self.assertFalse(limits.codex_answers_again(store_root, probe=False))
            self.assertIn("codex", providers.known_limits(store_root))


class ClaudeLimitsTests(unittest.TestCase):
    def setUp(self):
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        self.root = logs.name

    def test_a_reading_reports_each_window_with_its_reset_source_and_moment(self):
        path = write_task_log(self.root, "task-a", ["[agent-activity] tool Bash",
                                                    claude_event(0.41, written_ago=60, five_hour=0.05)])
        report = limits.read_claude(self.root)
        self.assertEqual(limits.AVAILABLE, report["state"])
        self.assertEqual((41.0, 10080), (report["windows"]["seven_day"]["used_percent"],
                                         report["windows"]["seven_day"]["window_minutes"]))
        self.assertEqual((5.0, 300), (report["windows"]["five_hour"]["used_percent"],
                                      report["windows"]["five_hour"]["window_minutes"]))
        self.assertEqual((str(path), "task-a"), (report["source"], report["task"]))
        self.assertTrue(report["seen_at"] and report["windows"]["seven_day"]["reset"])
        self.assertIn("weekly 41% (resets ", limits.describe(report))

    def test_the_newest_reading_wins_across_logs_and_within_a_log(self):
        write_task_log(self.root, "older", [claude_event(0.90, written_ago=4000)], age=3600)
        write_task_log(self.root, "newer", [claude_event(0.30, written_ago=600), claude_event(0.12, written_ago=60)])
        report = limits.read_claude(self.root)
        self.assertEqual(("newer", 12.0), (report["task"], report["windows"]["seven_day"]["used_percent"]))

    def test_the_reading_moment_wins_over_a_log_touched_later(self):
        write_task_log(self.root, "busy", [claude_event(0.70, written_ago=7200), "[agent-activity] tool Read"])
        write_task_log(self.root, "fresh", [claude_event(0.20, written_ago=1800)], age=1800)
        report = limits.read_claude(self.root)
        self.assertEqual(("fresh", 20.0), (report["task"], report["windows"]["seven_day"]["used_percent"]))

    def test_no_reading_is_unknown_and_says_so(self):
        report = limits.read_claude(self.root)
        self.assertEqual((limits.UNKNOWN, {}), (report["state"], report["windows"]))
        self.assertIn("no rate_limit_event", limits.describe(report))

    def test_quoted_events_and_other_engines_are_not_readings(self):
        event = claude_event(0.99, written_ago=60)
        write_task_log(self.root, "glm-task", [event], engine="glm")
        write_task_log(self.root, "quoting", ["[agent-activity] tool result " + event,
                                              json.dumps({"type": "user", "message": {"content": [
                                                  {"type": "tool_result", "content": event}]}})])
        self.assertEqual(limits.UNKNOWN, limits.read_claude(self.root)["state"])

    def test_a_reading_older_than_its_reset_is_reported_stale(self):
        write_task_log(self.root, "task-a", [claude_event(0.41, resets_in=-3600, written_ago=8 * 86400)])
        report = limits.read_claude(self.root)
        self.assertEqual((limits.UNKNOWN, True), (report["state"], report["stale"]))
        self.assertTrue(report["windows"]["seven_day"]["stale"])
        self.assertIn("has passed", limits.describe(report))

    def test_a_passed_short_window_leaves_the_live_weekly_one(self):
        write_task_log(self.root, "task-a", [claude_event(0.50, written_ago=6 * 3600, five_hour=1.0,
                                                          five_hour_resets_in=-60)])
        report = limits.read_claude(self.root)
        self.assertEqual((limits.AVAILABLE, False), (report["state"], report["stale"]))
        self.assertTrue(report["windows"]["five_hour"]["stale"])

    def test_a_capped_window_reads_as_limited_until_its_reset(self):
        write_task_log(self.root, "task-a", [claude_event(1.0, written_ago=60)])
        report = limits.read_claude(self.root)
        self.assertEqual(limits.LIMITED, report["state"])
        self.assertEqual(report["windows"]["seven_day"]["reset"], report["reset"])

    def test_a_rejected_request_reads_as_limited(self):
        write_task_log(self.root, "task-a", [claude_event(0.97, written_ago=60, status="rejected")])
        self.assertEqual(limits.LIMITED, limits.read_claude(self.root)["state"])

    def test_a_refusal_recorded_after_the_reading_limits_claude(self):
        write_task_log(self.root, "task-a", [claude_event(0.50, written_ago=3600)])
        write_refusal(self.root, "claude", time.time() - 60, resets="Dec 9th, 2026 9:53 AM",
                      resets_epoch=time.time() + 86400)
        report = limits.read_claude(self.root)
        self.assertEqual(limits.LIMITED, report["state"])
        self.assertEqual("Dec 9th, 2026 9:53 AM", report["reset"])

    def test_a_reading_after_the_refusal_makes_it_stale(self):
        write_task_log(self.root, "task-a", [claude_event(0.50, written_ago=60)])
        write_refusal(self.root, "claude", time.time() - 3600, resets_epoch=time.time() + 86400)
        self.assertEqual(limits.AVAILABLE, limits.read_claude(self.root)["state"])


class RecordedLimitsTests(unittest.TestCase):
    def setUp(self):
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        self.root = logs.name

    def test_relative_refusal_uses_recorded_time_across_restarts(self):
        from neoxider_agents.providers import refusal_deadline
        for hint, seconds in (("1.0 h", 3600), ("15 min", 900), ("unknown", 21600)):
            row = {"recorded_epoch": 1000, "resets": hint}
            self.assertEqual(refusal_deadline(row), 1000 + seconds)
            data = {"opencode": row}
            self.assertTrue(limits._refusal("opencode", data, 999 + seconds)["in_force"])
            self.assertFalse(limits._refusal("opencode", data, 1000 + seconds)["in_force"])
        self.assertEqual(refusal_deadline(dict(row, resets_epoch=3400)), 3400)

    def test_expired_last_model_does_not_hide_an_active_refusal(self):
        first = dict(model="a", recorded_epoch=1000, resets="1 h")
        last = dict(model="b", recorded_epoch=1100, resets="2 min")
        data = {"opencode": dict(last, by_model={"a": first, "b": last})}
        result = limits._refusal("opencode", data, 2000)
        self.assertEqual(result["model"], "a")
        self.assertTrue(result["in_force"])
        self.assertFalse(limits._refusal("opencode", data, 4600)["in_force"])

    def test_opencode_without_a_refusal_says_it_records_no_limits(self):
        report = limits.read_recorded("opencode", self.root)
        self.assertEqual(limits.UNKNOWN, report["state"])
        self.assertIn("does not record usage limits locally", limits.describe(report))

    def test_opencode_reports_its_latest_recorded_refusal(self):
        recorded = time.time() - 600
        write_refusal(self.root, "opencode", recorded)
        report = limits.read_recorded("opencode", self.root)
        self.assertEqual(limits.LIMITED, report["state"])
        self.assertEqual(datetime.fromtimestamp(recorded).strftime("%Y-%m-%d %H:%M"), report["refused_at"])
        self.assertIn("last refusal", limits.describe(report))

    def test_an_old_refusal_without_a_reset_time_is_no_longer_in_force(self):
        write_refusal(self.root, "opencode", time.time() - 7 * 3600, resets="unknown")
        report = limits.read_recorded("opencode", self.root)
        self.assertEqual(limits.UNKNOWN, report["state"])
        self.assertIn("no longer in force", limits.describe(report))


class OpenCodeGoLimitsTests(unittest.TestCase):
    @mock.patch("neoxider_agents.providers.executable", return_value=["opencode"])
    @mock.patch("neoxider_agents.model_catalog.bounded_capture")
    def test_reads_all_go_windows_and_ignores_workspace(self, run, executable):
        now = time.time()
        reset = int((now + 3600) * 1000)
        run.return_value = json.dumps({"data": {
            "workspace": {"label": "private"},
            "go": {"rolling": {"percent": 0, "resetsAt": reset, "limited": False},
                   "weekly": {"percent": 75, "resetsAt": reset, "limited": False},
                   "monthly": {"percent": 100, "resetsAt": reset, "limited": True}}
        }})
        config = json.dumps({"provider": {"fixture": {}}, "policies": [
            {"action": "mcp.use", "resource": "allowed-in-job", "effect": "allow"}]})
        with mock.patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": config,
                                         "OPENCODE_SERVER_URL": "http://localhost:1"}):
            report = limits._report("opencode", {}, {})
            self.assertEqual(os.environ["OPENCODE_CONFIG_CONTENT"], config)
        go = report["opencode_go"]
        self.assertEqual(["rolling", "weekly", "monthly"], [item["id"] for item in go["windows"]])
        self.assertEqual(reset / 1000, go["windows"][1]["resets_at"])
        self.assertTrue(go["windows"][2]["limited"])
        self.assertEqual(limits.UNKNOWN, report["state"])
        self.assertNotIn("private", json.dumps(report))
        self.assertIn("Weekly 75.0% used, 25.0% left", limits.describe(report))
        self.assertEqual(["opencode", "--standalone", "api", "get", "/api/experimental/usage/limits"],
                         run.call_args.args[0])
        env = run.call_args.kwargs["env"]
        self.assertNotIn("OPENCODE_SERVER_URL", env)
        child = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(child["provider"], {"fixture": {}})
        self.assertEqual(child["policies"][-1], {"action": "mcp.use", "resource": "*", "effect": "deny"})

    @mock.patch("neoxider_agents.providers.executable", return_value=["opencode"])
    @mock.patch("neoxider_agents.model_catalog.bounded_capture")
    def test_missing_go_and_cli_failure_leave_free_route_reporting_intact(self, run, executable):
        run.side_effect = ['{"data":{"go":null}}', RuntimeError("unsupported endpoint"), TimeoutError()]
        for _ in range(3):
            report = limits._report("opencode", {}, {})
            self.assertNotIn("opencode_go", report)
            self.assertEqual(limits.UNKNOWN, report["state"])

    def test_usage_timeout_reaps_children_and_success_reaps_lingering_helpers(self):
        from neoxider_agents.process import pid_alive
        script = """
import sys, subprocess, time, pathlib
helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(sys.argv[1]).write_text(str(helper.pid))
if sys.argv[2] == "timeout":
    time.sleep(60)
print('{"data":{"go":{"rolling":{"percent":10}}}}')
"""
        with tempfile.TemporaryDirectory() as root:
            for mode in ("success", "timeout"):
                pid = Path(root) / mode
                argv = [sys.executable, "-B", "-c", script, str(pid), mode]
                with mock.patch("neoxider_agents.providers.executable", return_value=argv), \
                        mock.patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": "{}"}):
                    result = limits.opencode_go_limits(timeout=4)
                self.assertEqual(result is None, mode == "timeout")
                self.assertFalse(pid_alive(int(pid.read_text())))


class BareLimitsTests(unittest.TestCase):
    def setUp(self):
        go = mock.patch.object(limits, "opencode_go_limits", return_value=None)
        go.start()
        self.addCleanup(go.stop)
        home, logs = tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.addCleanup(logs.cleanup)
        self.home, self.root = home.name, logs.name
        environment = mock.patch.dict(os.environ, {"CODEX_HOME": self.home, "AGENT_CLI_LOGS": self.root})
        environment.start()
        self.addCleanup(environment.stop)
        write_session(self.home, [rate_event(34.0, 80.0)])
        write_task_log(self.root, "task-a", [claude_event(0.41, written_ago=60)])

    def test_bare_limits_lists_codex_claude_and_opencode(self):
        code, out = run_command({})
        self.assertEqual(["codex", "claude", "opencode"], [line.split(":")[0] for line in out.splitlines()])
        self.assertEqual(0, code)  # the exit code still follows codex

    def test_bare_limits_json_adds_an_engine_with_a_recorded_refusal(self):
        write_refusal(self.root, "kimi", time.time() - 60)
        code, out = run_command({"--json": True})
        engines = json.loads(out)["engines"]
        self.assertEqual(["codex", "claude", "opencode", "kimi"], [report["engine"] for report in engines])
        self.assertEqual(limits.LIMITED, engines[3]["state"])


if __name__ == "__main__":
    unittest.main()
