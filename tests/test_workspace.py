"""C4 workspace folder, progress migration, tidy CLI and opencode J1."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import workspace
from neoxider_agents.lifecycle import progress, scratch_note


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)

    def test_ensure_creates_gitignore_once(self):
        root = workspace.ensure(self.work)
        self.assertEqual(root, self.work / ".neoxider_agents")
        self.assertEqual((root / ".gitignore").read_text(encoding="utf-8"), "*\n")
        (root / ".gitignore").write_text("custom\n", encoding="utf-8")
        self.assertEqual(workspace.ensure(self.work), root)
        self.assertEqual((root / ".gitignore").read_text(encoding="utf-8"), "custom\n")

    def test_helper_paths(self):
        self.assertEqual(workspace.progress_path(self.work, "task"),
                         self.work / ".neoxider_agents/progress/task.md")
        self.assertEqual(workspace.scratch_dir(self.work, "task"),
                         self.work / ".neoxider_agents/scratch/task")
        self.assertEqual(workspace.handoff_dir(self.work), self.work / ".neoxider_agents/handoff")
        self.assertEqual(workspace.waves_dir(self.work), self.work / ".neoxider_agents/waves")
        self.assertEqual(workspace.briefs_dir(self.work), self.work / ".neoxider_agents/briefs")

    def test_progress_points_at_workspace_path(self):
        text = progress("task")
        self.assertIn(".neoxider_agents/progress/task.md", text)
        self.assertNotIn("EXACTLY PROGRESS.task.md", text)
        self.assertIn(".neoxider_agents/progress/task.md", progress("task", True))
        self.assertIn(".neoxider_agents/scratch/task/", scratch_note("task"))

    def test_progress_resume_migrates_legacy_once(self):
        legacy = self.work / "PROGRESS.task.md"
        legacy.write_text("partial progress", encoding="utf-8")
        progress("task", resume=True, directory=self.work)
        moved = self.work / ".neoxider_agents/progress/task.md"
        self.assertEqual(moved.read_text(encoding="utf-8"), "partial progress")
        self.assertFalse(legacy.exists())
        progress("task", resume=True, directory=self.work)
        self.assertEqual(moved.read_text(encoding="utf-8"), "partial progress")

    def test_progress_resume_never_overwrites_new_file(self):
        target = workspace.progress_path(self.work, "task")
        target.parent.mkdir(parents=True)
        target.write_text("new", encoding="utf-8")
        (self.work / "PROGRESS.task.md").write_text("old", encoding="utf-8")
        progress("task", resume=True, directory=self.work)
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        self.assertTrue((self.work / "PROGRESS.task.md").is_file())

    def test_tidy_dry_run_moves_nothing(self):
        (self.work / "PROGRESS.a.md").write_text("a", encoding="utf-8")
        (self.work / "PROGRESS.b.md").write_text("b", encoding="utf-8")
        pairs = workspace.tidy(self.work, dry_run=True)
        self.assertEqual([src.name for src, _ in pairs], ["PROGRESS.a.md", "PROGRESS.b.md"])
        self.assertTrue((self.work / "PROGRESS.a.md").is_file())
        self.assertFalse((self.work / ".neoxider_agents").exists())

    def test_tidy_real_moves_and_skips_existing(self):
        (self.work / "PROGRESS.a.md").write_text("a", encoding="utf-8")
        (self.work / "PROGRESS.b.md").write_text("b", encoding="utf-8")
        existing = workspace.progress_path(self.work, "b")
        existing.parent.mkdir(parents=True)
        existing.write_text("kept", encoding="utf-8")
        pairs = workspace.tidy(self.work)
        self.assertEqual([src.name for src, _ in pairs], ["PROGRESS.a.md"])
        self.assertEqual((self.work / ".neoxider_agents/progress/a.md").read_text(encoding="utf-8"), "a")
        self.assertFalse((self.work / "PROGRESS.a.md").exists())
        self.assertEqual((self.work / "PROGRESS.b.md").read_text(encoding="utf-8"), "b")
        self.assertEqual(existing.read_text(encoding="utf-8"), "kept")
        self.assertEqual((self.work / ".neoxider_agents/.gitignore").read_text(encoding="utf-8"), "*\n")

    def test_cli_workspace_tidy(self):
        (self.work / "PROGRESS.task.md").write_text("x", encoding="utf-8")
        env = dict(os.environ, AGENT_CLI_LOGS=str(self.work / "state"))
        dry = subprocess.run([sys.executable, str(ROOT / "agent.py"), "workspace", "tidy",
                              str(self.work), "--dry-run"], cwd=str(ROOT), env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", timeout=30)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("would move", dry.stdout)
        self.assertIn("PROGRESS.task.md", dry.stdout)
        self.assertTrue((self.work / "PROGRESS.task.md").is_file())
        real = subprocess.run([sys.executable, str(ROOT / "agent.py"), "workspace", "tidy",
                               str(self.work)], cwd=str(ROOT), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8", timeout=30)
        self.assertEqual(real.returncode, 0, real.stdout + real.stderr)
        self.assertIn("moved", real.stdout)
        self.assertTrue((self.work / ".neoxider_agents/progress/task.md").is_file())
        self.assertFalse((self.work / "PROGRESS.task.md").exists())

    def test_cli_workspace_dispatch(self):
        (self.work / "PROGRESS.task.md").write_text("x", encoding="utf-8")
        from neoxider_agents.cli import dispatch
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dispatch("workspace", {"--dry-run": True}, ["tidy", str(self.work)], None), 0)
        self.assertIn("would move", out.getvalue())
        self.assertTrue((self.work / "PROGRESS.task.md").is_file())

    def test_opencode_chat_only_writes_no_cwd_file(self):
        from neoxider_agents.providers import get_provider
        provider = get_provider("opencode")
        module = sys.modules[type(provider).__module__]
        env = {k: v for k, v in os.environ.items()
               if k not in ("OPENCODE_CONFIG_CONTENT", "AGENT_OPENCODE_FREETIER_COMPAT",
                            "AGENT_OPENCODE_KEEP_SMALL_MODEL", "AGENT_CHAT_ONLY")}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(module, "executable", return_value=["opencode"]), \
                patch.object(module, "run_supports_flag", return_value=False):
            args, out_env = provider.command("anthropic/claude-sonnet-4-5", "", str(self.work), "", True)
        # The pinned OpenCode reads agents only from <cwd>/opencode.json, so the command asks the
        # turn runner to stage a copy for the turn (runtime.stage_files/unstage_files) instead of
        # writing it here; nothing outlives the turn.
        from neoxider_agents.runtime import STAGE_KEY
        self.assertFalse((self.work / "opencode.json").exists())
        self.assertIn("neoxider-chat-only", args)
        stage = json.loads(out_env[STAGE_KEY])
        self.assertEqual(list(stage), [str(self.work / "opencode.json")])
        config = json.loads(Path(next(iter(stage.values()))).read_text(encoding="utf-8"))
        self.assertEqual(config["agent"]["neoxider-chat-only"]["tools"], {"*": False})
        self.assertEqual(json.loads(out_env["OPENCODE_CONFIG_CONTENT"])["small_model"], "anthropic/claude-sonnet-4-5")
        with patch.dict(os.environ, env, clear=True), \
                patch.object(module, "executable", return_value=["opencode"]), \
                patch.object(module, "run_supports_flag", return_value=False):
            args, out_env = provider.command("opencode/deepseek-v4.1-flash-free", "", str(self.work), "", True)
        self.assertFalse((self.work / "opencode.json").exists())
        self.assertIn("neoxider-freetier", args)
        config = json.loads(Path(next(iter(json.loads(out_env[STAGE_KEY]).values()))).read_text(encoding="utf-8"))
        self.assertIn("neoxider-freetier", config["agent"])


if __name__ == "__main__":
    unittest.main()
