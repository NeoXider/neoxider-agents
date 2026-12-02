"""limits reads Codex's own session logs and spends a probe only after the recorded reset."""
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

    def test_other_engines_are_refused_by_name(self):
        with self.assertRaises(ValueError):
            limits.command({"engine": "opencode"}, [])


if __name__ == "__main__":
    unittest.main()
