"""S2 baselines, B4 meta size, C4 ignored dirs, space reporting (offline)."""
import contextlib
import hashlib
import io
import json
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
from neoxider_agents import reporting, views
from neoxider_agents.state import Store


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory)] + list(args),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()).resolve() / "nxa1-perf-cleanup"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=str(base))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.store = Store(self.base / "state")
        env = mock.patch.dict(os.environ, AGENT_CLI_LOGS=self.store.root.as_posix(),
                              AGENT_BASELINE_BUDGET_SEC="20",
                              AGENT_BASELINE_MAX_FILES="200000")
        env.start()
        self.addCleanup(env.stop)

    def put(self, name, data=b"content\n"):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def seed(self, name="task", state="running", finished_epoch=None, snapshot=True):
        fields = dict(state=state, dir=self.work.as_posix(), engine="fixture")
        if finished_epoch is not None:
            fields["finished_epoch"] = finished_epoch
        self.store.update(name, **fields)
        if snapshot:
            reporting.begin_snapshot(self.store, name, self.work)

    def _init_git(self):
        self.put("a.txt", b"one\n")
        self.put("b.txt", b"two\n")
        self.assertEqual(git(self.work, "init", "-q").returncode, 0)
        git(self.work, "config", "user.email", "t@example.com")
        git(self.work, "config", "user.name", "T")
        self.assertEqual(git(self.work, "add", "-A").returncode, 0)
        self.assertEqual(git(self.work, "commit", "-q", "-m", "init").returncode, 0)
        return git(self.work, "rev-parse", "HEAD").stdout.decode().strip()

    def test_git_repo_default_uses_blobstore(self):
        if not shutil.which("git"):
            self.skipTest("git unavailable")
        self._init_git()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_GIT_TREE_BASELINE", None)
        self.seed("task")
        baseline = reporting.read_baseline(self.store, "task")
        self.assertNotEqual(baseline.get("source"), "git-tree")
        self.assertFalse(baseline.get("git_tree"))
        sha = hashlib.sha256(b"one\n").hexdigest()
        self.assertTrue((self.store.root / "blobstore" / sha[:2] / sha).is_file())
        self.assertTrue((self.store.path("task", ".baseline.files") / sha).is_file())
        self.assertEqual(self.store.read("task").get("baseline_partial"), "0")
        self.put("a.txt", b"one\nchanged\n")
        self.put("new.txt", b"new\n")
        (self.work / "b.txt").unlink()
        self.assertEqual(reporting.changed_files(self.store, "task", self.work),
                         ["a.txt", "b.txt", "new.txt"])
        details = {entry["path"]: entry for entry in reporting.file_changes(self.store, "task", self.work)}
        self.assertEqual(details["a.txt"]["status"], "modified")
        self.assertEqual(details["a.txt"]["insertions"], 1)
        self.assertEqual(details["b.txt"]["status"], "deleted")
        self.assertEqual(details["new.txt"]["status"], "added")

    def test_git_tree_optin_env_still_works_and_diff_plain(self):
        if not shutil.which("git"):
            self.skipTest("git unavailable")
        head = self._init_git()
        with mock.patch.dict(os.environ, AGENT_GIT_TREE_BASELINE="1"):
            self.seed("task")
        baseline = reporting.read_baseline(self.store, "task")
        self.assertEqual(baseline.get("source"), "git-tree")
        self.assertFalse(self.store.path("task", ".baseline.files").exists())
        self.assertTrue(baseline.get("git_tree"))
        self.assertEqual(baseline.get("git_head") or baseline.get("head"), head)
        self.assertEqual(baseline.get("files"), {})
        self.put("a.txt", b"one\nchanged\n")
        details = {entry["path"]: entry for entry in reporting.file_changes(self.store, "task", self.work)}
        self.assertEqual(details["a.txt"]["insertions"], 1)
        # ux_tracking diff (scan-owned, read-only here) plainly says no patch.
        import contextlib
        import io
        from neoxider_agents import ux_tracking as ux
        self.store.update("task", state="done")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            ux.diff(self.store, "task", {})
        self.assertIn("text patch unavailable", out.getvalue())

    def test_unknown_delta_freeze_never_zero(self):
        if not shutil.which("git"):
            self.skipTest("git unavailable")
        self._init_git()
        with mock.patch.dict(os.environ, AGENT_GIT_TREE_BASELINE="1"):
            self.seed("task")
        self.put("a.txt", b"changed\n")
        with mock.patch.object(reporting, "_git_delta", return_value=None):
            self.assertEqual(reporting.file_changes(self.store, "task", self.work, freeze=True), [])
            saved = json.loads(self.store.path("task", ".changes.json").read_text(encoding="utf-8"))
            self.assertEqual(saved, {"unknown": True, "names": None, "changes": None})
            self.assertIsNone(reporting._read_frozen_changes(self.store, "task"))
            meta = self.store.read("task")
            self.assertEqual(meta.get("files"), "unknown")
            self.assertEqual(meta.get("changed_count"), "unknown")
            self.assertEqual(meta.get("delta_known"), "0")
            self.assertNotIn("changed_names", meta)
            block = reporting.make_stop_block(self.store, "task", meta)
            self.assertIn("changes unknown", block)
            reporting.record_stop(self.store, "task", by="test", reason="done", code=0, state="done")
            meta = self.store.read("task")
            self.assertEqual(meta.get("files"), "unknown")
            self.assertEqual(meta.get("changed_count"), "unknown")

    def test_recovery_git_tree_blocker_plain(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("test_recovery_nxa1", ROOT / "tests" / "test_recovery.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        case = module.RecoveryTests("test_real_capture_delta_review_and_retention")
        case.setUp()
        try:
            shutil.rmtree(str(case.task_root / "task.baseline.files"), ignore_errors=True)
            case.write("task.baseline.json", json.dumps({
                "version": 3, "source": "git-tree", "partial": False,
                "git_tree": "a" * 40, "git_head": None, "files": {}}).encode("utf-8"))
            report = case.inspect()
            self.assertIn("git_tree_baseline_no_text_patch", report["blockers"])
            self.assertEqual(report["delta"], [])
        finally:
            case.doCleanups()

    def test_space_report_large_tree_fast_and_unchanged(self):
        self.store.update("big", state="done", dir=self.work.as_posix(), finished_epoch=time.time() - 86400)
        manifest = self.store.path("big", ".baseline.json")
        manifest.write_text('{"files": {}}', encoding="utf-8")
        folder = self.store.path("big", ".baseline.files")
        folder.mkdir(parents=True)
        for index in range(3000):
            (folder / ("f%04d.txt" % index)).write_bytes(b"x" * 10)
        self.store.path("big", ".log").write_bytes(b"L" * 100)
        start = time.perf_counter()
        report = reporting.space_report(self.store)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 2)
        self.assertIn("big", report["tasks"])
        self.assertEqual(report["kinds"]["baselines"]["files"], 3001)
        self.assertEqual(report["kinds"]["baselines"]["bytes"], manifest.stat().st_size + 30000)
        self.assertEqual(report["kinds"]["raw_logs"]["bytes"], 100)

    def test_non_git_shared_blobstore_dedup(self):
        self.put("dup1.txt", b"same\n")
        self.put("sub/dup2.txt", b"same\n")
        self.put("other.txt", b"other\n")
        self.put(".neoxider_agents/scratch.txt", b"ignored\n")
        self.seed("task")
        baseline = reporting.read_baseline(self.store, "task")
        self.assertEqual(baseline["files"]["dup1.txt"]["content"],
                         baseline["files"]["sub/dup2.txt"]["content"])
        sha = hashlib.sha256(b"same\n").hexdigest()
        blob = self.store.root / "blobstore" / sha[:2] / sha
        self.assertTrue(blob.is_file())
        blobs = [p for p in (self.store.root / "blobstore").rglob("*") if p.is_file()]
        self.assertEqual(len(blobs), 2)  # dup content + other.txt
        self.assertNotIn(".neoxider_agents/scratch.txt", baseline["files"])
        self.assertIn(".neoxider_agents", reporting.IGNORED_DIRS)
        self.assertEqual(self.store.read("task").get("baseline_partial"), "0")
        self.put("dup1.txt", b"same\nmore\n")
        details = reporting.file_changes(self.store, "task", self.work)
        entry = [item for item in details if item["path"] == "dup1.txt"][0]
        self.assertEqual((entry["insertions"], entry["deletions"]), (1, 0))

    def test_gc_baselines_removes_old_keeps_recent_and_live(self):
        self.put("a.txt", b"a\n")
        old_epoch = time.time() - 10 * 86400
        self.seed("old", state="done", finished_epoch=old_epoch)
        self.seed("recent", state="done", finished_epoch=time.time())
        self.seed("live", state="running")
        orphan_sha = hashlib.sha256(b"orphan\n").hexdigest()
        orphan = reporting._store_blob(self.store, orphan_sha, b"orphan\n")
        past = time.time() - 10 * 86400
        os.utime(str(orphan), (past, past))
        reporting.gc_baselines(self.store, older_than_days=7)
        self.assertFalse(self.store.path("old", ".baseline.json").exists())
        self.assertFalse(orphan.exists())
        self.assertTrue(self.store.path("recent", ".baseline.json").is_file())
        self.assertTrue(self.store.path("live", ".baseline.json").is_file())

    def test_space_report_and_free_space(self):
        self.put("a.txt", b"a\n")
        self.seed("old", state="done", finished_epoch=time.time() - 86400)
        self.seed("live", state="running")
        self.seed("inbox", state="done", finished_epoch=time.time() - 86400)
        for name in ("old", "live", "inbox"):
            self.store.path(name, ".log").write_bytes(b"x" * 5000)
        self.store.path("old", ".launcher.log").write_bytes(b"y" * 100)
        self.store.path("old", ".activity.jsonl").write_bytes(b"a" * 200)
        self.store.path("old", ".history.jsonl").write_bytes(b"h" * 50)
        self.store.path("old", ".dialog.jsonl").write_bytes(b"d" * 300)
        self.store.path("old", ".answer").write_bytes(b"answer\n")
        self.store.path("old", ".md.tmp.123").write_bytes(b"z" * 10)
        box = self.store.path("inbox", ".inbox")
        box.mkdir(parents=True, exist_ok=True)
        (box / "000000000001.msg").write_text("queued", encoding="utf-8")

        report = reporting.space_report(self.store)
        self.assertIn("old", report["tasks"])
        self.assertNotIn("live", report["tasks"])
        self.assertNotIn("inbox", report["tasks"])
        self.assertEqual(report["total_bytes"], sum(v["bytes"] for v in report["kinds"].values()))
        self.assertGreaterEqual(report["kinds"]["raw_logs"]["bytes"], 5100)
        self.assertGreater(report["kinds"]["journals"]["bytes"], 0)

        kinds = list(reporting.SPACE_KINDS)
        dry = reporting.free_space(self.store, kinds, dry=True)
        self.assertEqual(dry["skipped_live"], 1)
        self.assertTrue(self.store.path("old", ".log").is_file())
        result = reporting.free_space(self.store, kinds)
        self.assertEqual(result["skipped_live"], 1)
        for suffix in (".log", ".launcher.log", ".activity.jsonl", ".dialog.jsonl",
                       ".baseline.json", ".md.tmp.123"):
            self.assertFalse(self.store.path("old", suffix).exists(), suffix)
        self.assertTrue(self.store.path("old", ".answer").is_file())
        self.assertTrue(self.store.path("old", ".meta").is_file())
        self.assertTrue(self.store.path("old", ".history.jsonl").is_file())
        self.assertTrue(self.store.path("live", ".log").is_file())
        self.assertTrue(self.store.path("live", ".baseline.json").is_file())
        self.assertTrue(self.store.path("inbox", ".log").is_file())

    def test_finish_meta_has_no_changed_names(self):
        self.put("a.txt", b"old\n")
        self.seed("task")
        self.store.update("task", changed_names="legacy.py")
        self.put("a.txt", b"new\n")
        reporting.file_changes(self.store, "task", self.work, freeze=True)
        meta = self.store.read("task")
        self.assertNotIn("changed_names", meta)
        self.assertEqual(meta.get("files"), "1")
        self.assertEqual(meta.get("changed_count"), "1")
        saved = json.loads(self.store.path("task", ".changes.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["names"], ["a.txt"])
        self.assertEqual(saved["changes"][0]["path"], "a.txt")
        reporting.record_stop(self.store, "task", by="test", reason="done", code=0, state="done")
        meta = self.store.read("task")
        self.assertNotIn("changed_names", meta)
        self.assertEqual(meta.get("changed_count"), "1")

    def _clean_json(self, opts):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = views.clean(self.store, opts)
        return code, json.loads(out.getvalue().strip())

    def test_clean_dir_purge_deletes_only_that_folder(self):
        self.put("a.txt", b"a\n")
        other = self.base / "other-work"
        other.mkdir()
        self.seed("folder-done", state="done", finished_epoch=time.time() - 60)
        self.seed("folder-live", state="running")
        # A live owner (this test process) keeps effective() at running/idle;
        # a bare state=running with a dead owner reconciles to stalled/stopped.
        self.store.update("folder-live", pid=str(os.getpid()))
        self.seed("other-done", state="done", finished_epoch=time.time() - 60)
        self.store.update("other-done", dir=other.as_posix())
        for name in ("folder-done", "folder-live", "other-done"):
            self.store.path(name, ".log").write_bytes(b"x" * 100)
        code, payload = self._clean_json(
            {"dir": self.work.as_posix(), "--purge": True, "--all": True, "--json": True})
        self.assertEqual(code, 0)
        self.assertEqual(payload["deleted"], ["folder-done"])
        self.assertEqual(payload["blocked"], ["folder-live"])
        self.assertFalse(self.store.path("folder-done", ".meta").exists())
        self.assertTrue(self.store.path("folder-live", ".meta").is_file())
        self.assertTrue(self.store.path("other-done", ".meta").is_file())

    def test_clean_dir_dry_run_and_purge_requirement(self):
        self.put("a.txt", b"a\n")
        self.seed("folder-done", state="done", finished_epoch=time.time() - 60)
        self.store.path("folder-done", ".log").write_bytes(b"x" * 100)
        with self.assertRaises(ValueError):
            views.clean(self.store, {"dir": self.work.as_posix(), "--json": True})
        self.assertTrue(self.store.path("folder-done", ".meta").is_file())
        code, payload = self._clean_json(
            {"dir": self.work.as_posix(), "--purge": True, "--all": True,
             "--json": True, "--dry-run": True})
        self.assertEqual(code, 0)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["deleted"], ["folder-done"])
        self.assertTrue(self.store.path("folder-done", ".meta").is_file())
        self.assertTrue(self.store.path("folder-done", ".log").is_file())


if __name__ == "__main__":
    unittest.main()
