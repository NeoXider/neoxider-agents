"""Shared provider servers survive a forced stop of the owner that started them (audit round 1, F7)."""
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
from neoxider_agents import shared_servers
from neoxider_agents.process import kill_tree, pid_alive, pid_stamp

PARENT = r'''
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
time.sleep(60)
'''


class SharedServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="shared-servers-")
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.dict(os.environ, {"AGENT_SHARED_SERVER_REGISTRY": str(Path(self.temp.name) / "reg")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def wait_dead(self, pid, stamp, timeout=10):
        deadline = time.monotonic() + timeout
        while pid_alive(pid, stamp) and time.monotonic() < deadline:
            time.sleep(0.05)
        return not pid_alive(pid, stamp)

    def test_registry_lists_live_servers_and_forgets_dead_ones(self):
        alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(alive.kill)
        shared_servers.register(alive.pid, "test")
        shared_servers.register(999999, "ghost", stamp="1")
        self.assertEqual(set(shared_servers.protected()), {alive.pid})
        self.assertFalse((shared_servers.registry_dir() / "999999.json").exists())
        shared_servers.unregister(alive.pid)
        self.assertEqual(shared_servers.protected(), {})

    def test_forced_owner_stop_spares_a_registered_server_and_stop_kills_it(self):
        owner = subprocess.Popen([sys.executable, "-c", PARENT], stdout=subprocess.PIPE)
        self.addCleanup(owner.kill)
        server_pid = int(owner.stdout.readline().decode().strip())
        server_stamp = pid_stamp(server_pid)
        owner_stamp = pid_stamp(owner.pid)
        shared_servers.register(server_pid, "test", stamp=server_stamp)
        kill_tree(owner.pid, stamp=owner_stamp)
        self.assertTrue(self.wait_dead(owner.pid, owner_stamp))
        time.sleep(0.3)
        self.assertTrue(pid_alive(server_pid, server_stamp), "the shared server died with its starter")
        shared_servers.stop(server_pid, server_stamp)
        self.assertTrue(self.wait_dead(server_pid, server_stamp))
        self.assertEqual(shared_servers.protected(), {})

    def test_unregistered_children_still_die_with_the_owner(self):
        owner = subprocess.Popen([sys.executable, "-c", PARENT], stdout=subprocess.PIPE)
        self.addCleanup(owner.kill)
        child_pid = int(owner.stdout.readline().decode().strip())
        child_stamp = pid_stamp(child_pid)
        kill_tree(owner.pid, stamp=pid_stamp(owner.pid))
        self.assertTrue(self.wait_dead(child_pid, child_stamp))

    @unittest.skipUnless(os.name == "nt", "job breakaway is Windows-only")
    def test_refused_breakaway_raises_unless_the_enclosing_job_is_accepted(self):
        calls = []

        class Fake:
            pid = os.getpid()

        def popen(argv, creationflags=0, **options):
            calls.append(creationflags)
            if creationflags & 0x01000000:
                raise PermissionError(5, "Access is denied")
            return Fake()

        from neoxider_agents import windows
        with mock.patch.object(shared_servers.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(windows, "_lifetime_job", None):
            with self.assertRaises(shared_servers.DetachRefused) as caught:
                shared_servers.spawn_detached(["x"], {}, kind="test-server")
            self.assertIn("AGENT_SHARED_SERVER_IN_JOB", str(caught.exception))
            with mock.patch.dict(os.environ, {"AGENT_SHARED_SERVER_IN_JOB": "1"}):
                with mock.patch.object(windows, "_lifetime_job", object()):
                    with self.assertRaises(shared_servers.DetachRefused) as caught:
                        shared_servers.spawn_detached(["x"], {}, kind="test-server")
                    self.assertIn("lifetime job", str(caught.exception))
                process = shared_servers.spawn_detached(["x"], {}, kind="test-server")
        self.assertIs(type(process), Fake)
        self.assertTrue(calls[-1] & 0x01000000 == 0 and calls[-1] & subprocess.DETACHED_PROCESS)
        self.assertIn(os.getpid(), shared_servers.protected())
        shared_servers.unregister(os.getpid())


if __name__ == "__main__":
    unittest.main()
