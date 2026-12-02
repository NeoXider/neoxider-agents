import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import activity
from neoxider_agents.diagnostics import classify_failure
from neoxider_agents.output import OutputFilter

# Claude Code stream-json backoff notice, as captured from a live run that was stopped by mistake.
RETRY = {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10, "retry_delay_ms": 623,
         "error_status": None, "error": "unknown", "session_id": "b210d036", "uuid": "bcc14948"}


class ClaudeApiRetrySignalTests(unittest.TestCase):
    def classify(self, event):
        return classify_failure(json.dumps(event), source="provider_stream", trusted=True)

    def test_backoff_notice_does_not_stop_the_task(self):
        self.assertFalse(self.classify(RETRY).blocking)
        parser = OutputFilter("claude")
        rendered = parser.feed(json.dumps(RETRY) + "\n")
        self.assertEqual(parser.provider_error, "")
        self.assertNotIn("AGENT_PROVIDER_ERROR:", "".join(rendered))

    def test_activity_reports_progress_not_an_error(self):
        kinds = [kind for kind, _ in activity.digest(RETRY)]
        self.assertEqual(kinds, ["retry"])

    def test_notice_outside_the_retry_budget_still_blocks(self):
        self.assertTrue(self.classify(dict(RETRY, attempt=11)).blocking)
        self.assertTrue(self.classify(dict(RETRY, max_retries=None)).blocking)
        self.assertTrue(self.classify(dict(RETRY, attempt=True)).blocking)

    def test_final_error_result_still_blocks(self):
        result = {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 529 overloaded"}
        self.assertTrue(self.classify(result).blocking)


if __name__ == "__main__":
    unittest.main()
