"""Audit round 3: concurrent cmd launchers, stale live sidecar, 64-hex masking, unknown lock holders."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class ConcurrentCmdLauncherTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt" and shutil.which("cmd"), "requires cmd.exe")
    def test_launchers_started_together_all_run(self):
        # R3-1: a %RANDOM% temp file collided between launchers started in the same second.
        sysroot = os.environ.get("SystemRoot", r"C:\Windows")
        if not os.path.exists(os.path.join(sysroot, "py.exe")):
            self.skipTest("needs the py launcher in %SystemRoot%")
        env = dict(os.environ, PATH=";".join([sysroot + r"\System32", sysroot]),
                   AGENT_CLI_LOGS=tempfile.mkdtemp(prefix="nx-cmd-"), PYTHONDONTWRITEBYTECODE="1")
        launcher = str(ROOT / "bin" / "neoxider.cmd")
        procs = [subprocess.Popen(["cmd.exe", "/d", "/c", launcher, "help"], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env=env) for _ in range(8)]
        self.assertEqual([p.wait(timeout=180) for p in procs], [0] * 8)


class StaleLiveSidecarTests(unittest.TestCase):
    def test_turn_start_removes_previous_sidecar(self):
        # R3-3: the previous turn's live.json must not make a new turn look idle.
        source = (ROOT / "neoxider_agents" / "lifecycle.py").read_text(encoding="utf-8")
        start = source.index('store.path(name, ".live.json").unlink()')
        self.assertLess(start, source.index("turn = Turn(store, name, provider, model, effort"))


class HexMaskingTests(unittest.TestCase):
    def test_git_ids_stay_readable_and_256_bit_hex_is_masked(self):
        from activity import redact
        commit = "3a40ad769e59e19a8e1c01df5081439627fe00ed"
        key = "f" * 13 + "0123456789abcdef" * 3 + "abc"
        self.assertEqual(len(key), 64)
        self.assertIn(commit, redact("merged " + commit))
        self.assertNotIn(key, redact("key " + key))


class UnknownLockHolderTests(unittest.TestCase):
    def test_unreadable_or_unknown_holder_is_never_evicted(self):
        # R3-7: an unknown writer or a read error must not count as "no holder".
        from neoxider_agents.state import Lock
        root = Path(tempfile.mkdtemp(prefix="nx-lock-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        lock = Lock(root / "task.inbox")
        lock.path.mkdir(parents=True)
        (lock.path / "owner").write_text("not-a-pid", encoding="ascii")
        old = time.time() - 3600
        os.utime(str(lock.path), (old, old))
        self.assertIsNone(lock._holders())
        self.assertFalse(lock._reclaim())
        self.assertTrue((lock.path / "owner").exists())
        with mock.patch("pathlib.Path.read_text", side_effect=OSError("sharing violation")):
            self.assertIsNone(lock._holders())


if __name__ == "__main__":
    unittest.main()
