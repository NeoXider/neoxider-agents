"""Config accepts the wave's numeric keys (auto-clean, admission) and the readers see them."""
import os
import tempfile
import time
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

    def test_chat_retention_removes_old_chats_only(self):
        store = state.Store(Path(self.tmp.name) / "tasks")
        now = time.time()

        def chat(name, days, status="done"):
            for suffix, text in ((".meta", f"state={status}\n"), (".dialog.jsonl", "old conversation")):
                path = store.path(name, suffix)
                path.write_text(text, encoding="utf-8")
                os.utime(path, (now - days * 86400,) * 2)

        chat("old", 61)
        chat("old.child", 31)
        chat("live", 61, "running")
        chat("queued", 61, "queued")
        chat("pending", 61)
        chat("busy", 61)
        chat("recent-reply", 61)
        store.path("recent-reply", ".dialog.jsonl").touch()
        inbox = store.path("pending", ".inbox")
        inbox.mkdir()
        (inbox / "next.msg").touch()

        self.set("chat_retention_days", "0")
        store.maybe_expire_chats()
        self.assertTrue(store.path("old", ".dialog.jsonl").exists())
        self.set("chat_retention_days", "")
        self.assertEqual(config.chat_retention_days(), 60)
        with state.Lock(store.path("busy", ".owner"), timeout=0):
            store.maybe_expire_chats()
        for suffix in (".meta", ".dialog.jsonl"):
            self.assertFalse(store.path("old", suffix).exists())
        for name in ("old.child", "live", "queued", "pending", "busy", "recent-reply"):
            self.assertTrue(store.path(name, ".dialog.jsonl").exists(), name)

        self.set("chat_retention_days", "30")
        store.maybe_expire_chats()
        self.assertTrue(store.path("old.child", ".meta").exists())  # hourly throttle
        (store.root / ".chat-retention-marker").unlink()
        store.maybe_expire_chats()
        self.assertFalse(store.path("old.child", ".dialog.jsonl").exists())

    def test_unknown_key_still_rejected(self):
        with self.assertRaises(ValueError):
            self.set("colour", "red")

    def test_launch_options_tolerate_numeric_keys(self):
        self.set("engine", "opencode")
        self.set("max_running", "5")
        self.assertEqual(config.launch_options({})["engine"], "opencode")


if __name__ == "__main__":
    unittest.main()
