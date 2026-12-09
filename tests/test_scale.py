"""Scale/perf acceptance (nxa1-perf r1): active registry, admission, space clean.

Synthetic isolated store: 2000 settled tasks (fast direct meta writes) plus
a few live tasks seeded through Store.update (which maintains active/).
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(os.environ.get("AGENT_UX_TEST_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT))
from neoxider_agents import admission, ux_tracking as ux, views  # noqa: E402
from neoxider_agents.state import Store  # noqa: E402

SETTLED = 2000


def write_meta(store, name, state, **fields):
    data = {"state": state, "dir": "", "engine": "fixture", "model": "fake",
            "parent": "scale-tests", "started_epoch": str(time.time() - 60)}
    data.update(fields)
    text = "".join("%s=%s\n" % item for item in data.items())
    path = store.path(name, ".meta")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ScaleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="scale-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.store = Store(self.base / "state")
        self.env = mock.patch.dict(os.environ, {"AGENT_PARENT": "scale-tests",
                                                "AGENT_ORCHESTRATOR_ID": "scale-tests"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for key in ("AGENT_MAX_RUNNING", "AGENT_AUTO_CLEAN_DAYS"):
            os.environ.pop(key, None)

    def seed_settled(self, count=SETTLED):
        for index in range(count):
            write_meta(self.store, "sett-%04d" % index, "done", dir=self.work.as_posix())

    def seed_live(self, name="live-1", owns="src/**", **fields):
        self.store.update(name, state="running", dir=self.work.as_posix(), owns=owns,
                          parent="scale-tests", pid=os.getpid(), engine="fixture",
                          model="fake", started_epoch=time.time() - 30, **fields)

    def output(self, call, *args, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = call(*args, **kwargs)
        return code, out.getvalue(), err.getvalue()

    # (1) guard_ownership: active registry only, no store.scan, fast.
    def test_guard_ownership_uses_active_registry_not_scan(self):
        self.seed_settled()
        self.seed_live()
        scans = []
        original = self.store.scan

        def counting_scan(*args, **kwargs):
            scans.append(1)
            return original(*args, **kwargs)

        self.store.scan = counting_scan
        started = time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()):
            warnings = ux.guard_ownership(self.store, "new-task", str(self.work), "src/*.py")
        elapsed = time.monotonic() - started
        self.assertEqual(scans, [])
        self.assertLess(elapsed, 0.5, "guard_ownership took %.3fs" % elapsed)
        self.assertTrue(any("live-1" in warning for warning in warnings), warnings)

    # Active registry excludes queued and settled entries.
    def test_active_tasks_excludes_queued_and_settled(self):
        self.seed_live("run-1")
        write_meta(self.store, "que-1", "queued", dir=self.work.as_posix())
        write_meta(self.store, "done-1", "done", dir=self.work.as_posix())
        names = {name for name, _, _ in self.store.active_tasks()}
        self.assertIn("run-1", names)
        self.assertNotIn("que-1", names)
        self.assertNotIn("done-1", names)

    # (2) status --active: no workspace snapshot, no full scan.
    def test_status_active_takes_no_snapshot_and_no_scan(self):
        self.seed_settled(50)
        self.seed_live()
        scans = []
        original = self.store.scan
        self.store.scan = lambda *a, **k: scans.append(1) or original(*a, **k)

        def boom(*args, **kwargs):
            raise AssertionError("workspace snapshot taken on --active path")

        with mock.patch.object(ux, "snapshot", side_effect=boom):
            code, out, _ = self.output(views.status_many, self.store, [], {"--active": True})
        self.assertEqual(code, 0)
        self.assertIn("live-1", out)
        self.assertNotIn("sett-0000", out)
        self.assertEqual(scans, [])

    # (3) wait observe-only: interrupt never stops the watched task.
    def test_wait_observe_only_interrupt_never_stops(self):
        self.seed_live("watched", core_version="1", detached="1")
        with mock.patch.object(views, "_wait", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                views.wait(self.store, ["watched"], 0, 0.01)
        meta = self.store.read("watched")
        self.assertEqual(meta.get("state"), "running")
        self.assertEqual(meta.get("wait_pid", ""), "")
        self.assertFalse(self.store.path("watched", ".stop").exists())

    def test_wait_own_clears_wait_pid_on_interrupt_without_stop(self):
        self.seed_live("owned", core_version="1", detached="1")
        with mock.patch.object(views, "_wait", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                views.wait(self.store, ["owned"], 0, 0.01, own=True)
        meta = self.store.read("owned")
        self.assertEqual(meta.get("state"), "running")
        self.assertEqual(meta.get("wait_pid", ""), "")
        self.assertEqual(meta.get("wait_token", ""), "")
        self.assertFalse(self.store.path("owned", ".stop").exists())

    # (4) admission: second slot blocks queued, proceeds after first ends.
    def test_admission_blocks_queued_until_running_ends(self):
        self.seed_live("first")
        self.store.update("second", state="running", dir=self.work.as_posix(), parent="scale-tests",
                          pid=os.getpid(), engine="fixture", model="fake")
        entered = threading.Event()
        errors = []

        def take_slot():
            try:
                with admission.slot(self.store, "second"):
                    entered.set()
            except Exception as error:  # pragma: no cover - failure path
                errors.append(error)

        with mock.patch.dict(os.environ, {"AGENT_MAX_RUNNING": "1"}):
            self.assertEqual(admission.count_running(self.store), 2)  # both seeded running
            thread = threading.Thread(target=take_slot, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.store.read("second").get("state") != "queued":
                time.sleep(0.02)
            self.assertEqual(self.store.read("second").get("state"), "queued")
            self.assertFalse(entered.wait(0.6))
            self.assertEqual(admission.count_running(self.store), 1)  # queued second not counted
            self.store.update("first", state="done")
            self.assertTrue(entered.wait(5), "second slot never proceeded: %r" % (errors,))
            thread.join(5)
        self.assertEqual(errors, [])

    def test_admission_noop_without_cap(self):
        with mock.patch.dict(os.environ, {"AGENT_MAX_RUNNING": "0"}):
            with admission.slot(self.store, "anything"):
                pass

    # (5) clean --space: dry-run reports, non-dry frees bulky kinds, keeps meta/dialog.
    def seed_spacey(self, name="spacey"):
        store = self.store
        meta_path = write_meta(store, name, "done", dir=self.work.as_posix())
        old = time.time() - 40 * 86400
        os.utime(str(meta_path), (old, old))
        store.path(name, ".log").write_bytes(b"L" * 1000)
        store.path(name, ".activity.jsonl").write_bytes(b"A" * 200)
        store.path(name, ".dialog.jsonl").write_bytes(b"D" * 300)
        store.path(name, ".answer").write_bytes(b"keep me")
        store.path(name, ".baseline.json").write_text('{"files": {}}', encoding="utf-8")
        files = store.path(name, ".baseline.files")
        files.mkdir()
        (files / "blob").write_bytes(b"B" * 500)
        store.path(name, ".fan.prompt").write_text("prompt", encoding="utf-8")

    def test_clean_space_dry_run_then_frees(self):
        self.seed_spacey()
        opts = {"--space": True, "--dry-run": True, "--json": True, "--older-than": "30d"}
        # AGENT_AUTO_CLEAN_DAYS is unset in setUp, so clean's hook stays off.
        code, out, _ = self.output(views.clean, self.store, opts)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["older_than_days"], 30)
        self.assertIn("spacey", payload["tasks"])
        for kind in ("baselines", "raw_logs", "activity", "journals", "leftovers"):
            self.assertGreater(payload["kinds"][kind]["bytes"], 0, kind)
        self.assertEqual(payload["total_bytes"], sum(k["bytes"] for k in payload["kinds"].values()))
        self.assertEqual(payload["freed"]["baselines"]["bytes"], 0)
        self.assertTrue(self.store.path("spacey", ".log").exists())
        self.assertTrue(self.store.path("spacey", ".baseline.json").exists())

        # --space alone is report-only (root safety fix 28b7035): deletes nothing.
        opts = {"--space": True, "--json": True, "--older-than": "30d"}
        code, out, _ = self.output(views.clean, self.store, opts)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["freed"]["baselines"]["bytes"], 0)
        for suffix in (".log", ".activity.jsonl", ".baseline.json", ".baseline.files"):
            self.assertTrue(self.store.path("spacey", suffix).exists(), suffix)

        opts = {"--space": True, "--free": True, "--json": True, "--older-than": "30d"}
        code, out, _ = self.output(views.clean, self.store, opts)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["dry_run"])
        self.assertGreater(payload["freed"]["baselines"]["bytes"], 0)
        self.assertGreater(payload["freed"]["raw_logs"]["bytes"], 0)
        self.assertGreater(payload["freed"]["activity"]["bytes"], 0)
        self.assertGreater(payload["freed"]["leftovers"]["bytes"], 0)
        for suffix in (".meta", ".answer", ".dialog.jsonl"):
            self.assertTrue(self.store.path("spacey", suffix).exists(), suffix)
        for suffix in (".log", ".activity.jsonl", ".baseline.json", ".baseline.files", ".fan.prompt"):
            self.assertFalse(self.store.path("spacey", suffix).exists(), suffix)

    def test_clean_space_keeps_tasks_younger_than_cutoff(self):
        self.seed_spacey("old-task")
        write_meta(self.store, "young-task", "done", dir=self.work.as_posix())
        self.store.path("young-task", ".log").write_bytes(b"Y" * 100)
        self.store.path("young-task", ".baseline.json").write_text('{"files": {}}', encoding="utf-8")
        code, out, _ = self.output(views.clean, self.store,
                                   {"--space": True, "--free": True, "--json": True, "--older-than": "30d"})
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertNotIn("young-task", payload["tasks"])
        self.assertTrue(self.store.path("young-task", ".log").exists())
        self.assertTrue(self.store.path("young-task", ".baseline.json").exists())
        self.assertFalse(self.store.path("old-task", ".log").exists())

    def test_auto_clean_off_by_default_and_throttled_when_on(self):
        self.seed_spacey("oldie")
        result = self.store.maybe_auto_clean()
        self.assertEqual(result["tasks"], 0)
        self.assertFalse((self.store.root / ".auto-clean-marker").exists())
        self.assertTrue(self.store.path("oldie", ".log").exists())

        self.seed_spacey("oldie2")
        with mock.patch.dict(os.environ, {"AGENT_AUTO_CLEAN_DAYS": "1"}):
            result = self.store.maybe_auto_clean()
            self.assertEqual(result["tasks"], 2)
            self.assertTrue((self.store.root / ".auto-clean-marker").exists())
            for name in ("oldie", "oldie2"):
                self.assertFalse(self.store.path(name, ".log").exists(), name)
                self.assertTrue(self.store.path(name, ".dialog.jsonl").exists(), name)
                self.assertTrue(self.store.path(name, ".answer").exists(), name)
            # Throttled: a newly-old task is not touched within the hour.
            self.seed_spacey("oldie3")
            result = self.store.maybe_auto_clean()
            self.assertEqual(result["tasks"], 0)
            self.assertTrue(self.store.path("oldie3", ".log").exists())
            result = self.store.maybe_auto_clean(force=True)
            self.assertEqual(result["tasks"], 1)

    # B16: regular clean sweeps leftovers of settled tasks only.
    def test_clean_sweeps_settled_leftovers_not_live(self):
        self.seed_spacey("settled-task")
        self.seed_live("live-task")
        (self.base / "state" / "live-task.fan.prompt").write_text("x", encoding="utf-8")
        orphan = self.base / "state" / "ghost-task.fan.prompt"
        orphan.write_text("x", encoding="utf-8")
        code, out, _ = self.output(views.clean, self.store, {})
        self.assertEqual(code, 0)
        self.assertFalse((self.store.root / "settled-task.fan.prompt").exists())
        self.assertFalse(orphan.exists())
        self.assertTrue((self.store.root / "live-task.fan.prompt").exists())

    # .changes.json dict shape {"names":[...], "changes":[...]} (B4 coop, r2).
    def test_changes_json_dict_shape_returns_names(self):
        write_meta(self.store, "dictshape", "done", dir=self.work.as_posix())
        cache = self.store.path("dictshape", ".changes.json")
        cache.write_text(json.dumps({"names": ["a.py", "b.py"],
                                     "changes": [{"path": "a.py"}, {"path": "b.py"}]}), encoding="utf-8")
        meta = self.store.read("dictshape")
        self.assertEqual(ux._cached_change_names(self.store, "dictshape", meta), ["a.py", "b.py"])
        row = ux.dashboard_data(self.store, ["dictshape"], fast=True)[0]
        self.assertEqual(row["files_changed"], 2)
        # Legacy bare-list shape still works.
        cache.write_text(json.dumps([{"path": "c.py"}, "d.py"]), encoding="utf-8")
        self.assertEqual(ux._cached_change_names(self.store, "dictshape", meta), ["c.py", "d.py"])
        # Legacy meta changed_names still wins when present.
        self.store.update("dictshape", changed_names="meta.py")
        meta = self.store.read("dictshape")
        self.assertEqual(ux._cached_change_names(self.store, "dictshape", meta), ["meta.py"])

    # Store.live sidecar parsing (C7).
    def test_store_live_parsing(self):
        self.assertEqual(self.store.live("missing"), {})
        path = self.store.path("some", ".live.json")
        path.write_text('{"last_activity": "tool"}', encoding="utf-8")
        self.assertEqual(self.store.live("some"), {"last_activity": "tool"})
        path.write_text("{bad json", encoding="utf-8")
        self.assertEqual(self.store.live("some"), {})


if __name__ == "__main__":
    unittest.main()
