"""Config accepts the wave's numeric keys (auto-clean, admission) and the readers see them."""
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from neoxider_agents import admission, config, state


class ConfigKeysTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"
        patcher = mock.patch.dict(os.environ, {"AGENT_CONFIG": str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("AGENT_AUTO_CLEAN_DAYS", "AGENT_MAX_RUNNING"):
            os.environ.pop(key, None)

    def set(self, key, value):
        with redirect_stdout(StringIO()):
            return config.command(["set", key, value])

    def test_numeric_keys_are_stored_and_read(self):
        self.set("auto_clean_days", "7")
        self.set("max_running", "40")
        self.assertEqual(config.read(), {"auto_clean_days": "7", "max_running": "40"})
        self.assertEqual(state.auto_clean_days(), 7)
        self.assertEqual(admission.max_running(), 40)

    def test_numeric_keys_reject_non_numbers(self):
        for value in ("abc", "1.5", "-3x"):
            with self.assertRaises(ValueError):
                self.set("max_running", value)

    def test_zero_means_off(self):
        self.set("auto_clean_days", "0")
        self.assertEqual(state.auto_clean_days(), 0)

    def test_unknown_key_still_rejected(self):
        with self.assertRaises(ValueError):
            self.set("colour", "red")

    def test_launch_options_tolerate_numeric_keys(self):
        self.set("engine", "opencode")
        self.set("max_running", "5")
        self.assertEqual(config.launch_options({})["engine"], "opencode")


if __name__ == "__main__":
    unittest.main()
