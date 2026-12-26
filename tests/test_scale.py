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
        self.store.active_tasks()  # N7 one-time populate (marker) before counting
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
        self.store.active_tasks()  # N7 one-time populate (marker) before counting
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

    def test_unity_lease_probes_keep_terminal_status_without_scanning_the_game(self):
        name = "la-0123456789abcdef"
        self.seed_live(name, last_activity="Running UI checks", last_activity_epoch=time.time())
        env = {"LA_RUNNER_LEASE": "fixture", "LA_GAMEVIEW_REVISION": "pending"}
        with mock.patch.dict(os.environ, env), mock.patch.object(ux, "snapshot", side_effect=AssertionError("scanned")):
            def probe():
                code, out, _ = self.output(views.status_many, self.store, [name], {"--json": True})
                self.assertEqual(code, 0)
                row, = json.loads(out)
                self.assertEqual(row["name"], name)
                return row

            row = probe()
            self.assertEqual(row["state"], "running")
            self.assertEqual(row["last_activity"], "Running UI checks")
            self.assertIsNone(row["files_changed"])
            self.store.update(name, state="stopped", changed_names="src/one | src/two")
            row = probe()
            self.assertEqual(row["state"], "stopped")
            self.assertEqual(row["files_changed"], 2)

    def test_regular_named_status_still_reads_workspace_changes(self):
        name = "la-0123456789abcdef"
        self.seed_live(name)
        self.seed_live("manual")
        for task, lease, game in ((name, "", "pending"), (name, "fixture", ""), ("manual", "fixture", "pending")):
            env = {"LA_RUNNER_LEASE": lease, "LA_GAMEVIEW_REVISION": game}
            with self.subTest(task=task, lease=bool(lease), game=bool(game)), mock.patch.dict(os.environ, env), \
                    mock.patch.object(ux, "snapshot", wraps=ux.snapshot) as snapshot:
                self.output(views.status_many, self.store, [task], {"--json": True})
                snapshot.assert_called_once()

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
        fan_prompt = store.path(name, ".fan.prompt")
        fan_prompt.write_text("prompt", encoding="utf-8")
        os.utime(str(fan_prompt), (old, old))  # aged: N17 young leftovers are never freed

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
        aged = time.time() - 3600
        os.utime(str(orphan), (aged, aged))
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

    # N2: heartbeat sidecar overlay + effective() idle fix.
    def test_meta_live_overlay_and_effective_not_idle(self):
        from neoxider_agents.lifecycle import effective
        write_meta(self.store, "hb", "running", dir=self.work.as_posix(), pid=str(os.getpid()),
                   activity_epoch=str(time.time() - 10000))
        with mock.patch.dict(os.environ, {"AGENT_STALE_SEC": "300"}):
            meta = self.store.read("hb")
            self.assertEqual(effective(self.store, "hb", meta), "idle")  # stale meta only
            self.store.path("hb", ".live.json").write_text(
                json.dumps({"activity_epoch": time.time(), "last_activity": "tool fresh"}), encoding="utf-8")
            merged = self.store.meta_live("hb", meta)
            self.assertEqual(merged["last_activity"], "tool fresh")
            self.assertEqual(effective(self.store, "hb", meta), "running")  # fresh sidecar wins
            row = ux.dashboard_data(self.store, ["hb"], fast=True)[0]
            self.assertLess(row["activity_age_sec"], 60)
            self.assertIn("fresh", row["last_activity"])

    # N7: populate keyed on marker file, not on active/ existing.
    def test_active_populate_marker_survives_read_created_dir(self):
        for suffix in ("one", "two", "three"):
            write_meta(self.store, "pre-" + suffix, "running", dir=self.work.as_posix(), pid=str(os.getpid()))
        write_meta(self.store, "pre-done", "done", dir=self.work.as_posix())
        self.store.read("pre-one")  # creates active/ with only this entry
        self.assertTrue((self.store.root / "active").is_dir())
        self.assertFalse((self.store.root / "active" / ".populated").exists())
        names = {name for name, _, _ in self.store.active_tasks()}
        self.assertTrue({"pre-one", "pre-two", "pre-three"} <= names, names)
        self.assertNotIn("pre-done", names)
        self.assertTrue((self.store.root / "active" / ".populated").is_file())

    # N14: admission cap is exact under concurrent slot() calls (global lock).
    def test_admission_exact_cap_under_threads(self):
        names = ["cap-%d" % index for index in range(4)]
        for name in names:
            self.store.update(name, state="running", dir=self.work.as_posix(), parent="scale-tests",
                              pid=os.getpid(), engine="fixture", model="fake")
        state = {"cur": 0, "peak": 0}
        counter_lock = threading.Lock()
        errors = []

        def work(name):
            try:
                with admission.slot(self.store, name):
                    with counter_lock:
                        state["cur"] += 1
                        state["peak"] = max(state["peak"], state["cur"])
                    time.sleep(0.25)
                    with counter_lock:
                        state["cur"] -= 1
                    self.store.update(name, state="done")  # turn end releases the count
            except Exception as error:  # failure path
                errors.append(error)

        with mock.patch.dict(os.environ, {"AGENT_MAX_RUNNING": "1"}):
            threads = [threading.Thread(target=work, args=(name,), daemon=True) for name in names]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(state["peak"], 1)
        self.assertTrue(all(self.store.read(name).get("state") == "done" for name in names))

    # N14: queued is live for wait (not settled) and plain clean (blocked).
    def test_queued_blocks_clean_and_wait_not_settled(self):
        write_meta(self.store, "queued-task", "queued", dir=self.work.as_posix(), pid=str(os.getpid()))
        self.store.path("queued-task", ".log").write_bytes(b"x" * 10)
        code, _, _ = self.output(views.clean, self.store, {})
        self.assertEqual(code, 0)
        self.assertTrue(self.store.path("queued-task", ".log").exists())
        code, out, err = self.output(views._wait, self.store, ["queued-task"], 1, 0.05)
        self.assertEqual(code, 2)  # timed out still queued, not settled
        self.assertNotIn("queued-task settled", err)
        self.assertIn("WAIT_DONE", out)

    # N17: leftovers younger than 10 minutes are never freed.
    def test_young_leftover_survives_sweep_and_space_free(self):
        self.seed_spacey("aged-task")
        young = self.store.path("aged-task", ".answer.tmp.%d" % os.getpid())
        young.write_text("in flight", encoding="utf-8")
        code, _, _ = self.output(views.clean, self.store, {})
        self.assertEqual(code, 0)
        self.assertTrue(young.exists())  # survived regular sweep
        self.assertFalse(self.store.path("aged-task", ".fan.prompt").exists())  # aged: swept
        self.seed_spacey("space-aged")
        young2 = self.store.path("space-aged", ".md.tmp.%d" % os.getpid())
        young2.write_text("in flight", encoding="utf-8")
        code, out, _ = self.output(views.clean, self.store,
                                   {"--space": True, "--free": True, "--json": True, "--older-than": "30d"})
        self.assertEqual(code, 0)
        self.assertTrue(young2.exists())  # survived --space --free
        self.assertFalse(self.store.path("space-aged", ".fan.prompt").exists())
        self.assertFalse(self.store.path("space-aged", ".log").exists())

    # B14: empty lock dir reclaimed only once older than the threshold.
    def test_empty_lock_dir_reclaimed_when_old(self):
        from neoxider_agents.state import Lock
        base = self.store.path("locky", ".meta")
        lock_dir = Path(str(base) + ".lock.d")
        lock_dir.mkdir(parents=True)
        with self.assertRaises(ValueError):
            with Lock(base, timeout=1):
                pass
        self.assertTrue(lock_dir.is_dir())
        old = time.time() - 3600
        os.utime(str(lock_dir), (old, old))
        with Lock(base, timeout=5):
            pass  # reclaimed the stale empty generation and acquired

    # Storage cache: second report is served from the 5-min file cache;
    # --free invalidates it.
    def test_space_cache_hit_and_free_invalidation(self):
        self.seed_spacey("cachey")
        cache = self.store.root / views._SPACE_CACHE_NAME
        opts = {"--space": True, "--dry-run": True, "--json": True, "--older-than": "30d"}
        code, out, _ = self.output(views.clean, self.store, opts)
        self.assertEqual(code, 0)
        first = json.loads(out)
        self.assertTrue(cache.is_file())
        scans = []
        original = self.store.scan
        self.store.scan = lambda *a, **k: scans.append(1) or original(*a, **k)
        code, out, _ = self.output(views.clean, self.store, opts)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), first)
        self.assertEqual(scans, [])  # cache hit: no rescan
        data = json.loads(cache.read_text(encoding="utf-8"))
        data["ts"] = time.time() - 1000
        cache.write_text(json.dumps(data), encoding="utf-8")
        code, out, _ = self.output(views.clean, self.store, opts)
        self.assertEqual(code, 0)
        self.assertTrue(scans)  # expired: rescanned
        self.store.scan = original
        code, out, _ = self.output(views.clean, self.store,
                                   {"--space": True, "--free": True, "--json": True, "--older-than": "30d"})
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["dry_run"])
        self.assertFalse(cache.exists())  # --free invalidated
        self.assertFalse(self.store.path("cachey", ".log").exists())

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
