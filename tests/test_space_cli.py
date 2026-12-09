"""`clean --space` is a report; only `--free` deletes. The GUI storage panel never deletes on load."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class SpaceCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "store"
        self.store.mkdir()
        old = time.time() - 3 * 86400
        (self.store / "old-task.meta").write_text("state=done\ncore_version=1\ndir=%s\n" % self.tmp.name, encoding="utf-8")
        for suffix, body in ((".log", "x" * 4096), (".activity.jsonl", "{}\n" * 50), (".answer", "ok\n")):
            path = self.store / ("old-task" + suffix)
            path.write_text(body, encoding="utf-8")
            os.utime(path, (old, old))
        os.utime(self.store / "old-task.meta", (old, old))

    def cli(self, *args):
        env = dict(os.environ, AGENT_CLI_LOGS=str(self.store), AGENT_AUTO_CLEAN_DAYS="0", AGENT_LOG_TTL_HOURS="100000")
        return subprocess.run([sys.executable, str(ROOT / "agent.py"), "clean", "--space", "--json"] + list(args),
                              capture_output=True, text=True, env=env, timeout=120, cwd=str(ROOT))

    def test_space_alone_reports_and_deletes_nothing(self):
        result = self.cli("--older-than", "0d")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["dry_run"])
        self.assertTrue((self.store / "old-task.log").exists())
        self.assertTrue((self.store / "old-task.activity.jsonl").exists())

    def test_free_deletes_bulk_and_keeps_the_record(self):
        result = self.cli("--free", "--older-than", "0d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["dry_run"])
        self.assertFalse((self.store / "old-task.log").exists())
        self.assertTrue((self.store / "old-task.meta").exists())
        self.assertTrue((self.store / "old-task.answer").exists())

    def test_free_with_dry_run_still_deletes_nothing(self):
        result = self.cli("--free", "--dry-run", "--older-than", "0d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.store / "old-task.log").exists())


class GuiStorageArgsTests(unittest.TestCase):
    def setUp(self):
        import gui
        self.gui = gui
        self.calls = []
        patcher = mock.patch.object(gui, "_run_cli_json", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake(self, args):
        self.calls.append(list(args))
        return 0, {"dry_run": "--free" not in args}, ""

    def test_panel_load_never_frees(self):
        self.gui.storage_space()
        self.assertIn("--dry-run", self.calls[-1])
        self.assertNotIn("--free", self.calls[-1])

    def test_preview_is_dry_and_confirm_frees(self):
        self.gui.storage_free({"dry_run": True, "kinds": ["raw_logs"]})
        self.assertIn("--dry-run", self.calls[-1])
        self.assertNotIn("--free", self.calls[-1])
        self.gui.storage_free({"dry_run": False, "kinds": ["raw_logs"]})
        self.assertIn("--free", self.calls[-1])
        self.assertNotIn("--dry-run", self.calls[-1])


if __name__ == "__main__":
    unittest.main()
