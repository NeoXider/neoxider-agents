"""--detach launch tests: run/send/restart spawn the foreground owner detached and return at once."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from neoxider_agents import cli
from neoxider_agents import fan as fan_module
from neoxider_agents.process import pid_stamp
from neoxider_agents.state import Store


class FakeProcess:
    def __init__(self, pid):
        self.pid = pid


class SpawnDetachedTests(unittest.TestCase):
    def test_spawn_detached_env_and_argv(self):
        captured = {}

        def fake_popen(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return FakeProcess(4242)

        with tempfile.TemporaryDirectory(prefix="detach-spawn-") as temp:
            store = Store(Path(temp) / "logs")
            with mock.patch.object(fan_module.subprocess, "Popen", fake_popen):
                process = fan_module.spawn_detached(store, "t1", ["run", "-t", "t1", "--prompt-file", "x"], False)
        self.assertEqual(process.pid, 4242)
        argv = captured["argv"]
        self.assertEqual(argv[0], sys.executable)
        self.assertTrue(argv[1].endswith("agent.py"), argv)
        self.assertEqual(argv[2:], ["run", "-t", "t1", "--prompt-file", "x"])
        env = captured["kwargs"]["env"]
        self.assertEqual(env.get("AGENT_DETACHED"), "1")
        self.assertEqual(env.get("AGENT_LAUNCHER_PID"), "")
        self.assertEqual(captured["kwargs"]["stdin"], fan_module.subprocess.DEVNULL)


class DetachCliCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="detach-cli-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.store = Store(self.base / "logs")
        self.work = self.base / "work"
        self.work.mkdir()
        self.env = mock.patch.dict(os.environ, {"AGENT_CLI_LOGS": self.store.root.as_posix(),
                                                  "AGENT_DETACHED": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.spawned = []
        self.spawn_patch = mock.patch.object(fan_module, "spawn_detached", self._fake_spawn)
        self.spawn_patch.start()
        self.addCleanup(self.spawn_patch.stop)

    def _fake_spawn(self, store, name, argv, keep_output=False):
        self.spawned.append((name, list(argv)))
        return FakeProcess(777)

    def no_lifecycle(self, *args, **kwargs):
        raise AssertionError("lifecycle must not run in this process under --detach")

    def test_run_detach_returns_without_running(self):
        prompt = self.base / "prompt.txt"
        prompt.write_text("do the thing", encoding="utf-8")
        with mock.patch("neoxider_agents.lifecycle.run", self.no_lifecycle):
            code = cli.main(["run", "--detach", "-t", "detach-t1", "-e", "opencode",
                             "-m", "openrouter/meta/muse-ember-1.1:free", "-f", "max", "-p", str(prompt)])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.spawned), 1)
        name, argv = self.spawned[0]
        self.assertEqual(name, "detach-t1")
        self.assertEqual(argv[0], "run")
        self.assertEqual(argv[argv.index("-t") + 1], "detach-t1")
        self.assertNotIn("--detach", argv)
        self.assertIn("--prompt-file", argv)
        child_prompt = Path(argv[argv.index("--prompt-file") + 1])
        self.assertEqual(child_prompt.read_text(encoding="utf-8"), "do the thing")

    def test_send_detach_settled_spawns_child(self):
        self.store.update("detach-old", state="error", engine="opencode", dir=self.work.as_posix())
        with mock.patch("neoxider_agents.lifecycle.send", self.no_lifecycle):
            code = cli.main(["send", "--detach", "detach-old", "hello detached"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.spawned), 1)
        name, argv = self.spawned[0]
        self.assertEqual(name, "detach-old")
        self.assertEqual(argv[0], "send")
        self.assertEqual(argv[1], "detach-old")
        self.assertIn("--prompt-file", argv)
        child_prompt = Path(argv[argv.index("--prompt-file") + 1])
        self.assertEqual(child_prompt.read_text(encoding="utf-8"), "hello detached")

    def test_send_detach_running_falls_through(self):
        self.store.update("detach-live", state="running", engine="opencode", dir=self.work.as_posix(),
                          pid=str(os.getpid()), pid_start=pid_stamp(os.getpid()))
        calls = []

        def fake_send(store, ref, text, opts):
            calls.append((ref, text))
            return 0

        with mock.patch("neoxider_agents.lifecycle.send", fake_send):
            code = cli.main(["send", "--detach", "detach-live", "ping"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("detach-live", "ping")])
        self.assertEqual(self.spawned, [])

    def test_restart_detach_spawns_child(self):
        self.store.update("detach-old", state="error", engine="opencode", dir=self.work.as_posix())
        with mock.patch("neoxider_agents.lifecycle.restart", self.no_lifecycle):
            code = cli.main(["restart", "--detach", "detach-old", "again please"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.spawned), 1)
        name, argv = self.spawned[0]
        self.assertEqual(argv[0], "restart")
        self.assertIn("--prompt-file", argv)


if __name__ == "__main__":
    unittest.main()
