"""Codex and Junie report a session's running total: count it once per session and price each request."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import pricing, running_usage as ru, ux_tracking as ux
from neoxider_agents.state import Store

SESSION = "01a236d4-8258-7941-bca5-8e4c388f6719"
OTHER = "01a23845-1efe-7312-8da8-2dc417d17346"
JUNIE = "session-261203-053851-12c0"


def turn_context(model="gpt-6.2-sol"):
    return json.dumps({"timestamp": "2026-12-02T12:57:17.917Z", "type": "turn_context", "payload": {"model": model}})


def token_count(total_in, total_cached, total_out, last_in=0, last_cached=0, last_out=0, reasoning=0):
    total = dict(input_tokens=total_in, cached_input_tokens=total_cached, cache_write_input_tokens=0,
                 output_tokens=total_out, reasoning_output_tokens=reasoning, total_tokens=total_in + total_out)
    last = dict(input_tokens=last_in, cached_input_tokens=last_cached, cache_write_input_tokens=0, output_tokens=last_out)
    return json.dumps({"timestamp": "2026-12-02T12:57:20.000Z", "type": "event_msg",
                       "payload": {"type": "token_count", "info": {"total_token_usage": total, "last_token_usage": last},
                                   "rate_limits": {"primary": {"used_percent": 54.0}}}})


def junie_event(model, inp, cache_in, cache_create, out, cost=0.0, agent="MainAgent"):
    return json.dumps({"kind": "SessionA2uxEvent", "event": {"state": "IN_PROGRESS", "agentEvent": {
        "kind": "LlmResponseMetadataEvent", "agent": {"kind": agent},
        "modelUsage": [{"model": model, "cost": cost, "inputTokens": inp, "cacheInputTokens": cache_in,
                        "cacheCreateTokens": cache_create, "outputTokens": out}]}}, "timestampMs": 1796258334916})


class RunningUsageTests(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "agents-ux/running-usage/tests"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="running-usage-", dir=str(base))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.codex = self.base / "codex-home"
        self.junie = self.base / "junie-home"
        self.store = Store(self.base / "state")
        env = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex), "JUNIE_HOME": str(self.junie),
                                          "AGENT_CLI_LOGS": self.store.root.as_posix(), "AGENT_PARENT": "usage-tests",
                                          "AGENT_ORCHESTRATOR_ID": "usage-tests"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_API_PRICES", None)

    def rollout(self, session, lines, folder="sessions/2026/12/02"):
        path = self.codex / folder / ("rollout-2026-12-02T17-57-06-%s.jsonl" % session)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def junie_session(self, lines, session=JUNIE):
        folder = self.junie / "sessions" / session
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def seed(self, name="task", engine="codex", session=SESSION, **fields):
        self.store.update(name, state="done", exit=0, dir=self.base.as_posix(), parent="usage-tests", pid=os.getpid(),
                          started_epoch=time.time() - 30, engine=engine, model="gpt-6.2-sol-medium", session=session,
                          **fields)

    # ---- Codex ----

    def test_codex_last_running_total_and_per_request_price(self):
        big = json.dumps({"type": "response_item", "payload": {"type": "message", "content": "x" * 5000}})
        path = self.rollout(SESSION, [
            json.dumps({"type": "session_meta", "payload": {"id": SESSION}}), turn_context(),
            token_count(200000, 100000, 1000, 200000, 100000, 1000), big,
            token_count(500000, 400000, 3000, 300000, 300000, 2000, reasoning=500)])
        self.assertEqual(ru.rollout_for(SESSION, [self.codex]), path)
        usage = ru.rollout_usage(path)
        self.assertEqual((usage["input_tokens"], usage["cached_input_tokens"], usage["output_tokens"]), (500000, 400000, 3000))
        self.assertEqual((usage["reasoning_output_tokens"], usage["total_tokens"]), (500, 503000))
        short = (100000 * 2.00 + 100000 * 0.10 + 1000 * 10.00) / 1e6      # 200K input: short-context column
        long_ = (0 * 4.00 + 300000 * 0.20 + 2000 * 15.00) / 1e6           # 300K input: long-context column
        self.assertAlmostEqual(usage["api_usd"], short + long_, places=6)
        self.assertNotIn("api_unpriced_requests", usage)

    def test_codex_repeated_token_count_is_priced_once(self):
        event = token_count(1000, 0, 10, 1000, 0, 10)
        usage = ru.rollout_usage(self.rollout(SESSION, [turn_context(), event, event]))
        self.assertAlmostEqual(usage["api_usd"], (1000 * 2.0 + 10 * 10.0) / 1e6, places=6)

    def test_codex_unknown_model_is_counted_not_priced(self):
        path = self.rollout(SESSION, [turn_context("gpt-9-mystery"), token_count(10, 5, 1, 10, 5, 1)])
        usage = ru.rollout_usage(path)
        self.assertEqual((usage["api_usd"], usage["api_unpriced_requests"]), (0.0, 1))

    def test_unpriced_run_keeps_tokens_without_showing_an_api_estimate_of_zero(self):
        self.seed()
        self.rollout(SESSION, [turn_context("gpt-9-mystery"), token_count(10, 5, 1, 10, 5, 1)])
        data = ux.collect_result(self.store, "task")
        self.assertEqual(data["tokens"], 11)
        self.assertIsNone(data["api_equivalent_usd"])
        self.assertIsNone(data["cost_usd"])
        self.assertEqual(data["api_unpriced_requests"], 1)
        self.assertIn("1 unpriced request", ux.describe_usage(data))
        self.assertNotIn("$0", ux.describe_usage(data))
        self.assertFalse(any(fact["kind"] == "catalog_estimate" for fact in data["diagnostics"]["cost_facts"]))
        row = ux.dashboard_data(self.store, ["task"])[0]
        self.assertEqual(row["api_unpriced_requests"], 1)
        self.assertEqual(ux._cost_cell(row), "unpriced")

    def test_mixed_prices_identify_the_estimate_as_a_subset(self):
        self.seed()
        self.rollout(SESSION, [
            turn_context(), token_count(100000, 0, 100, 100000, 0, 100),
            turn_context("gpt-9-mystery"), token_count(100010, 5, 101, 10, 5, 1),
        ])
        data = ux.collect_result(self.store, "task")
        self.assertAlmostEqual(data["api_equivalent_usd"], 0.201)
        self.assertIsNone(data["cost_usd"])
        self.assertEqual(data["api_unpriced_requests"], 1)
        self.assertIn("priced subset", ux.describe_usage(data))
        row = ux.dashboard_data(self.store, ["task"])[0]
        self.assertEqual(ux._cost_cell(row), "~$0.20+")

    def test_uuid7_day_folder_is_searched_first(self):
        from datetime import datetime
        day = datetime.fromtimestamp(int(SESSION.replace("-", "")[:12], 16) / 1000.0).strftime("%Y/%m/%d")
        path = self.rollout(SESSION, [token_count(10, 5, 1)], folder="sessions/" + day)
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("full scan")):
            self.assertEqual(ru.rollout_for(SESSION, [self.codex]), path)
        self.assertEqual(ru._day_folders("not-a-uuid"), [])

    def test_archived_rollout_is_found_and_patterns_refused(self):
        path = self.rollout(SESSION, [token_count(10, 5, 1)], folder="archived_sessions")
        self.assertEqual(ru.rollout_for(SESSION, [self.codex]), path)
        self.assertIsNone(ru.rollout_for("*", [self.codex]))
        self.assertIsNone(ru.junie_usage("../escape"))

    def test_reported_running_totals_replace_instead_of_adding(self):
        self.seed()
        for total in (7228738, 29624409, 46617676):  # what three resumed turns report in turn.completed
            ru.record(self.store, "task", "codex", SESSION, {"input_tokens": total, "output_tokens": 10})
        self.assertEqual(json.loads(self.store.read("task")["usage_json"]), {"input_tokens": 46617676, "output_tokens": 10})

    def test_rollout_total_counts_turns_stopped_before_turn_completed(self):
        self.seed()
        self.rollout(SESSION, [token_count(125993703, 125000000, 140784), token_count(266526944, 264409216, 252242)])
        ru.record(self.store, "task", "codex", SESSION, {"input_tokens": 125993703, "output_tokens": 140784})
        usage = json.loads(self.store.read("task")["usage_json"])
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (266526944, 252242))
        self.assertNotIn("api_usd", usage)
        self.assertIn("api_usd", self.store.read("task"))

    def test_sessions_of_one_task_are_summed(self):
        self.seed()
        self.rollout(SESSION, [turn_context(), token_count(100, 50, 10, 100, 50, 10)])
        self.rollout(OTHER, [turn_context(), token_count(30, 20, 3, 30, 20, 3)])
        for session in (SESSION, OTHER, SESSION):
            ru.record(self.store, "task", "codex", session)
        meta = self.store.read("task")
        usage = json.loads(meta["usage_json"])
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (130, 13))
        expected = (50 * 2.0 + 50 * 0.1 + 10 * 10 + 10 * 2.0 + 20 * 0.1 + 3 * 10) / 1e6
        self.assertAlmostEqual(float(meta["api_usd"]), expected, places=6)

    def test_result_recounts_a_task_summed_by_older_neoxider(self):
        self.seed(usage_json=json.dumps({"input_tokens": 516948611, "cached_input_tokens": 511726208,
                                         "output_tokens": 651319}))
        self.rollout(SESSION, [turn_context(), token_count(266526944, 264409216, 252242, 1000, 0, 10, reasoning=60835)])
        data = ux.collect_result(self.store, "task")
        self.assertEqual((data["usage"]["input_tokens"], data["usage"]["output_tokens"]), (266526944, 252242))
        self.assertEqual(data["tokens"], 266526944 + 252242)
        self.assertAlmostEqual(data["api_equivalent_usd"], (1000 * 2.0 + 10 * 10.0) / 1e6, places=4)
        self.assertIn("OpenAI API Standard list prices as of", data["api_prices"])
        kinds = [fact["kind"] for fact in data["diagnostics"].get("cost_facts", [])] if isinstance(data["diagnostics"], dict) else []
        self.assertTrue(not kinds or "catalog_estimate" in kinds, kinds)
        line = ux.describe_usage(data)
        self.assertIn("input 266.5M", line)
        self.assertIn("API-equivalent ~$", line)

    def test_dashboard_recounts_old_total_once_and_marks_estimate(self):
        self.seed(usage_json=json.dumps({"input_tokens": 999, "output_tokens": 9}))
        self.rollout(SESSION, [turn_context(), token_count(100, 50, 10, 100, 50, 10)])
        row = ux.dashboard_data(self.store, ["task"])[0]
        self.assertEqual(row["tokens"], 110)
        self.assertIsNotNone(row["api_equivalent_usd"])
        with mock.patch.object(ru, "rollout_for", side_effect=AssertionError("recounted twice")):
            rows = ux.dashboard_data(self.store, ["task"])
        self.assertEqual(rows[0]["tokens"], 110)
        out = io.StringIO()
        ux.render_table(rows, out)
        self.assertIn("~$0.00", out.getvalue())
        self.assertIn("API-equivalent estimate", out.getvalue())

    # ---- Junie ----

    def test_junie_requests_are_summed_and_priced(self):
        self.junie_session([junie_event("junie-lite/gpt-6-luna", 1871, 0, 0, 0),
                            junie_event("junie-lite/gpt-6-luna", 3, 0, 1176, 25),
                            junie_event("junie-lite/gpt-6-luna", 160, 300000, 0, 79, agent="SubAgent"),
                            json.dumps({"kind": "TaskStartedEvent"})])
        usage = ru.junie_usage(JUNIE)
        self.assertEqual(usage["input_tokens"], 2034)
        self.assertEqual((usage["cache_read_tokens"], usage["cache_write_tokens"], usage["output_tokens"]), (300000, 1176, 104))
        expected = (1871 * 0.10 + 3 * 0.10 + 1176 * 0.125 + 25 * 0.50 + 160 * 0.20 + 300000 * 0.02 + 79 * 0.75) / 1e6
        self.assertAlmostEqual(usage["api_usd"], expected, places=6)
        self.assertEqual(usage["cost_usd"], 0.0)

    def test_junie_running_total_replaces_cumulative_reports(self):
        self.seed(engine="junie", session=JUNIE)
        ru.record(self.store, "task", "junie", JUNIE, {"input_tokens": 3319, "output_tokens": 555}, 0.0)
        ru.record(self.store, "task", "junie", JUNIE, {"input_tokens": 6681, "output_tokens": 1145}, 0.0)
        meta = self.store.read("task")
        self.assertEqual(json.loads(meta["usage_json"]), {"input_tokens": 6681, "output_tokens": 1145})
        self.assertEqual(float(meta["cost_usd"]), 0.0)
        self.junie_session([junie_event("junie-lite/gpt-6-luna", 6681, 30936, 13294, 1145)])
        data = ux.collect_result(self.store, "task")
        self.assertEqual(data["usage"]["cache_read_tokens"], 30936)
        self.assertGreater(data["api_equivalent_usd"], 0)

    # ---- other engines and pricing ----

    def test_other_engines_keep_their_reported_usage(self):
        self.seed(engine="claude", usage_json=json.dumps({"input_tokens": 7, "output_tokens": 3}))
        self.rollout(SESSION, [token_count(100, 50, 10)])
        data = ux.collect_result(self.store, "task")
        self.assertEqual(data["tokens"], 10)
        self.assertNotIn("api_equivalent_usd", data)
        self.assertNotIn("usage_sessions_json", self.store.read("task"))

    def test_missing_records_and_report_leave_usage_untouched(self):
        self.seed(usage_json=json.dumps({"input_tokens": 5, "output_tokens": 1}))
        ru.record(self.store, "task", "codex", "no-such-session")
        self.assertEqual(json.loads(self.store.read("task")["usage_json"]), {"input_tokens": 5, "output_tokens": 1})

    def test_model_names_resolve_and_overrides_apply(self):
        self.assertEqual(pricing.rates("gpt-6.2-sol-medium"), pricing.PRICES["gpt-6.2-sol"])
        self.assertEqual(pricing.rates("junie-lite/gpt-6-luna"), pricing.PRICES["gpt-6-luna"])
        self.assertIsNone(pricing.rates("gpt-6-sol"))
        self.assertIsNone(pricing.request_cost("swe-2-flash-max", 10))
        override = self.base / "prices.json"
        override.write_text(json.dumps({"gpt-6-sol": {"short": [1, 0.1, 1.25, 5]}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_API_PRICES": str(override)}):
            self.assertAlmostEqual(pricing.request_cost("gpt-6-sol", 1000000, 0, 0, 1000000), 6.0)
            self.assertIn("AGENT_API_PRICES", pricing.label())


if __name__ == "__main__":
    unittest.main()
