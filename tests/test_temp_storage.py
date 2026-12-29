"""Temporary stores only. No operation uses real agents, workspaces or user data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from neoxider_agents import temp_storage as temp
from neoxider_agents.state import Store, Lock

LAUNCHER = Path(__file__).resolve().parents[1] / "agent.py"


class TempStorage(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()
        self.store = Store(self.base / "state")
        self.name = "demo"
        self.root = self.base / ".neoxider_agents" / "scratch"
        self.task = self.root / self.name
        self.cache = self.task / "disposable" / "buffer.bgr"
        self.cache.parent.mkdir(parents=True)
        self.cache.write_bytes(b"cache only")
        self.env = dict(AGENT_TASK="", AGENT_TEMP_TTL_HOURS="168", AGENT_TEMP_PACK_HOURS="24",
                        AGENT_CLI_LOGS=str(self.store.root), TMPDIR=str(self.base), TEMP=str(self.base),
                        TMP=str(self.base), LOCALAPPDATA=str(self.base))
        for ctx in (patch.dict(os.environ, self.env), patch.object(temp, "roots", return_value=(self.root,))):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.store.update(self.name, state="done", generation="alpha", finished_epoch=1, exit=0)

    def plan(self):
        return temp.inspect_temp(self.store, self.name)["tasks"][0]

    def release(self):
        return temp.release_temp(self.store, self.name, digest=self.plan()["digest"], confirm=True)

    def clean(self, digest):
        return temp.cleanup_temp(self.store, self.name, digest=digest, confirm=True)

    def test_release_and_exact_cleanup_leave_qa_and_project(self):
        keep = [self.task / f for f in ("a.tmp", "review.json", "screenshot.png", "save.bak",
                                        "disposable/game.apk.tmp", "disposable/qa-save/player.cache",
                                        "disposable/session/trace.tmp", "disposable/project.keystore.tmp",
                                        "disposable/report.md", "disposable/signed.apk", "disposable/00000.jpg",
                                        "disposable/sub/video.mp4", "disposable/.hidden/report.tmp")]
        keep.append(self.base / "project" / "disposable" / "rogue.tmp")
        for path in keep:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"keep")
        original = self.plan()
        self.assertEqual(original["cleanup_eligible_bytes"], 0)
        self.assertEqual(original["disposable_files"], 1)
        with self.assertRaises(ValueError):
            self.clean(original["digest"])
        result = self.release()
        self.assertTrue(result["released"])
        self.assertTrue(self.cache.is_file())
        preview = temp.cleanup_temp(self.store, self.name)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["cleanup_eligible_bytes"], self.cache.stat().st_size)
        self.assertEqual(self.clean(preview["digest"])["removed"], 1)
        self.assertFalse(self.cache.exists())
        self.assertTrue(all(x.read_bytes() == b"keep" for x in keep))
        self.assertFalse(self.plan()["released"])
        with self.assertRaises(ValueError):
            self.clean(preview["digest"])

    def test_missing_unknown_failed_active_and_incomplete_tasks(self):
        for state in ("running", "queued", "error", "orphaned", "limited", "stopped", "silent", "waiting"):
            with self.subTest(state=state):
                self.store.update(self.name, state=state)
                self.assertEqual(self.plan()["protected"], "not_successful")
                with self.assertRaises(ValueError):
                    self.release()
        self.store.update(self.name, state="done", exit=0, finished_epoch="")
        self.assertEqual(self.plan()["protected"], "unknown_completion")
        self.store.update(self.name, finished_epoch=1, pid=os.getpid())
        self.assertEqual(self.plan()["protected"], "live_or_uncertain_process")
        self.store.update(self.name, pid="", event_pending=1)
        self.assertTrue(self.plan()["protected"])
        self.store.path(self.name, ".meta").unlink()
        self.assertEqual(self.plan()["protected"], "unknown_task")
        self.assertTrue(self.cache.exists())

    def test_protect_owner_inbox_worker_and_pins(self):
        plan = self.release()
        for suffix in [".owner", ".meta", ".inbox"]:
            with Lock(self.store.path(self.name, suffix), timeout=0):
                with self.assertRaises(ValueError):
                    self.clean(plan["digest"])
        with patch.dict(os.environ, {"AGENT_TASK": "unrelated"}):
            with self.assertRaises(ValueError):
                self.clean(plan["digest"])
        self.store.enqueue(self.name, "new work")
        self.assertEqual(self.plan()["protected"], "pending_messages")
        with self.assertRaises(ValueError):
            self.clean(plan["digest"])
        self.assertTrue(self.cache.exists())

    def test_pins_protect_every_descendant(self):
        for parent in (self.root.parent, self.root, self.task, self.cache.parent):
            marker = parent / ".keep"
            marker.touch()
            with self.subTest(parent=parent), self.assertRaises(ValueError):
                self.release()
            marker.unlink()
        self.assertTrue(self.cache.exists())

    def test_no_blind_apply_after_changes(self):
        for task in ("*", "../x", "/tmp", "a/b", "a\\b", "abc.", "z:ads", "NUL"):
            with self.assertRaises(ValueError):
                temp.inspect_temp(self.store, task)
        old = self.release()
        for digest in ("", None, "A"*64, "fake"):
            with self.assertRaises(ValueError):
                self.clean(digest)
        self.cache.write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.clean(old["digest"])
        old = self.release()
        self.store.update(self.name, generation="next")
        self.assertFalse(self.plan()["released"])
        with self.assertRaises(ValueError):
            self.clean(old["digest"])
        self.assertTrue(self.cache.exists())

    def test_distinct_size_and_hard_link_protection(self):
        os.link(str(self.cache), str(self.task / "alias"))
        row = self.plan()
        self.assertEqual(row["protected"], "multiple_links")
        self.assertEqual(row["bytes"], 2 * row["distinct_bytes"])
        self.assertEqual(temp.sweep(self.store, True)["actions"], [])
        self.assertTrue(self.cache.exists())

    def test_linked_directory_never_traversed(self):
        external = self.base / "outside"
        external.mkdir()
        (external / "other.tmp").touch()
        link = self.cache.parent / "other"
        if os.name == "nt":
            # Use a mocked reparse point when symlink creation requires elevation.
            try:
                link.symlink_to(external, target_is_directory=True)
            except OSError:
                with patch.object(temp, "_link", side_effect=lambda st: st.st_ino == self.cache.parent.stat().st_ino):
                    self.assertTrue(self.plan()["protected"])
                    with self.assertRaises(ValueError):
                        self.release()
                return
        else:
            link.symlink_to(external, target_is_directory=True)
        self.assertTrue(self.plan()["protected"])
        with self.assertRaises(ValueError):
            self.release()
        self.assertTrue((external / "other.tmp").exists())

    def test_sweep_only_old_finished_disposable_files(self):
        now = time.time()
        self.assertFalse(temp.sweep(self.store, True)["actions"])
        with patch.object(temp.time, "time", return_value=now + 8 * 86400):
            with patch.dict(os.environ, {"AGENT_TEMP_TTL_HOURS": "0"}):
                self.assertFalse(temp.sweep(self.store, True)["actions"])
            self.store.update(self.name, finished_epoch=now + 7 * 86400)
            self.assertFalse(temp.sweep(self.store, True)["actions"])
            self.store.update(self.name, finished_epoch=now)
            self.assertEqual(temp.sweep(self.store)["actions"][0]["action"], "cleanup")
            self.assertTrue(self.cache.exists())
            self.assertEqual(temp.sweep(self.store, True)["bytes_reduced"], 10)
            self.assertFalse(self.cache.exists())
            self.assertEqual(temp.sweep(self.store, True)["actions"], [])

    def series(self, name):
        folder = self.task / name / "chest"
        folder.mkdir(parents=True)
        frames = []
        raw = os.urandom(16384)
        for i in range(5):
            f = folder / ("%05d.jpg" % i)
            f.write_bytes(raw)
            frames.append(json.dumps(dict(profile="phone", revision="a"*40, name="chest",
                                          t=i/10, game=i/10, frame=10+i, file=f.name)))
        (folder / "times.ndjson").write_text("\n".join(frames) + "\n")
        return folder, raw

    def test_old_qa_needs_designation_and_unverified_frames_survive(self):
        ordinary, _ = self.series("references")
        bad, _ = self.series("pack-ready")
        (bad / "00000.jpg").unlink()
        with patch.object(temp.time, "time", return_value=time.time()+2*86400):
            self.assertEqual(self.plan()["pack_series"], 1)
            report = temp.sweep(self.store, True)
            self.assertEqual(report["failed"], 1)
            self.assertEqual(report["actions"][0]["removed"], 0)
        self.assertTrue((bad / "00001.jpg").exists())
        self.assertTrue((ordinary / "00001.jpg").exists())

    def test_verified_pack_round_trip_and_clear_override_on_resume(self):
        from neoxider_agents import temp_frames
        try:
            temp_frames._codec()
        except ValueError:
            self.skipTest("optional zstd unavailable")
        folder, original = self.series("pack-ready")
        (self.task / "final.mp4").write_bytes(b"deliverable")
        with patch.object(temp.time, "time", return_value=time.time() + 2*86400), \
                patch.object(temp_frames, "min_free_mb", return_value=0):
            report = temp.sweep(self.store, True)
            self.assertEqual(report["failed"], 0, report)
            self.assertEqual(report["actions"][0]["removed"], 5)
            self.assertGreater(report["bytes_reduced"], 0)
            self.assertEqual(list(folder.glob("*.jpg")), [])
            self.assertTrue(self.cache.is_file())
            self.assertEqual(temp.sweep(self.store, True)["actions"], [])
            row = self.plan()
            self.assertEqual(row["archives"], 1)
            result = temp._run(self.store, self.name, "restore", row["digest"], True)
            self.assertEqual(result["restored"], 5)
            self.assertTrue((folder / "frames.tar.zst").is_file())
            self.assertEqual([x.read_bytes() for x in folder.glob("*.jpg")], [original]*5)
            self.assertEqual((self.task / "final.mp4").read_bytes(), b"deliverable")

    def test_failed_archive_verification_never_removes_inputs(self):
        folder, original = self.series("raw")
        digest = self.release()["digest"]
        with patch("neoxider_agents.temp_frames.pack_series", side_effect=ValueError("not verified")):
            result = temp.pack_temp(self.store, self.name, digest=digest, confirm=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["removed"], 0)
        self.assertEqual((folder / "00000.jpg").read_bytes(), original)

    def test_cli_and_mcp_share_the_same_inventory_and_safety_rules(self):
        def run(*args, payload=b""):
            return subprocess.run([sys.executable, "-B", str(LAUNCHER), "temp", *args],
                                  input=payload, capture_output=True, env=dict(os.environ, **self.env),
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
        initial = run("inspect", "demo")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        row = json.loads(initial.stdout)["tasks"][0]
        self.assertEqual(row["disposable_files"], 1)
        self.assertNotEqual(run("cleanup", "demo", "--confirm").returncode, 0)
        self.assertTrue(self.cache.exists())

        def tool(name, args):
            reqs = [
                dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2025-11-25")),
                dict(jsonrpc="2.0", method="notifications/initialized"),
                dict(jsonrpc="2.0", id=2, method="tools/call", params={"name": name, "arguments": args}),
            ]
            raw = b"".join(json.dumps(r).encode()+b"\n" for r in reqs)
            child = run("mcp", payload=raw)
            self.assertEqual(child.returncode, 0, child.stderr)
            reply = json.loads(child.stdout.splitlines()[-1])
            self.assertNotIn("error", reply)
            return reply["result"]
        self.assertEqual(tool("temp_inspect", {"task":"demo"})["structuredContent"]["tasks"][0]["digest"],
                         row["digest"])
        result = tool("temp_release", dict(task="demo", digest=row["digest"], confirm=True))
        self.assertTrue(result["structuredContent"]["released"])
        preview = tool("temp_cleanup", {"task": "demo"})["structuredContent"]
        self.assertFalse(preview["applied"])
        self.assertTrue(self.cache.exists())
        applied = tool("temp_cleanup", dict(task="demo", digest=preview["digest"], confirm=True))
        self.assertEqual(applied["structuredContent"]["removed"], 1)
        self.assertFalse(self.cache.exists())
        retry = tool("temp_cleanup", dict(task="demo", digest=preview["digest"], confirm=True))
        self.assertTrue(retry["isError"])

    def test_inspection_does_not_prune_old_session_state(self):
        log = self.store.path(self.name, ".log")
        log.write_text("pending evidence")
        os.utime(log, (1, 1))
        self.plan()
        self.assertEqual(log.read_text(), "pending evidence")

    def test_same_size_rewrite_with_restored_mtime(self):
        digest = self.release()["digest"]
        before = self.cache.stat()
        self.cache.write_bytes(b"edited now")
        os.utime(self.cache, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "stale"):
            self.clean(digest)
        self.assertEqual(self.cache.read_bytes(), b"edited now")

    def test_current_child_and_other_workspace_operator(self):
        self.store.update(self.name, dir=str(self.base))
        for attrs in [dict(parent=self.name, dir=""), dict(parent="", dir=str(self.base))]:
            self.store.update("child", state="running", **attrs)
            self.assertEqual(self.plan()["protected"], "active_consumer")
            with self.assertRaises(ValueError):
                self.release()
            self.store.update("child", state="done")
        self.assertFalse(self.plan()["protected"])

    def test_coordinator_can_release_finished_child_from_an_isolated_workspace(self):
        self.store.update(self.name, parent="lead", dir=str(self.base / "sandbox"))
        self.store.update("lead", state="running", dir=str(self.base / "project"))
        self.assertEqual(self.plan()["protected"], "active_consumer")
        with patch.dict(os.environ, {"AGENT_TASK": "lead"}):
            self.store.update("peer", state="queued", dir=str(self.base / "sandbox"))
            self.assertEqual(self.plan()["protected"], "active_consumer")
            self.store.update("peer", state="done")
            self.assertEqual(self.clean(self.release()["digest"])["removed"], 1)

    def test_malformed_receipt_and_an_existing_owner_lock_protect_files(self):
        receipt = self.store.path(self.name, ".receipts.jsonl")
        receipt.write_bytes(b'{"unprocessed":')
        self.assertTrue(self.plan()["protected"])
        self.assertTrue(self.cache.is_file())
        receipt.unlink()
        with Lock(self.store.path(self.name, ".owner"), timeout=0):
            self.assertEqual(self.plan()["protected"], "busy")
            self.assertTrue(self.cache.exists())

    def test_partial_cleanup_reports_actual_removals(self):
        nxt = self.cache.with_name("y.cache")
        nxt.write_bytes(b"second")
        digest = self.release()["digest"]
        real = temp._remove
        called = []

        def busy(path, stamp, h):
            if called:
                raise PermissionError("locked")
            real(path, stamp, h)
            called.append(path)

        with patch.object(temp, "_remove", side_effect=busy):
            result = self.clean(digest)
        self.assertFalse(result["ok"])
        self.assertEqual(result["removed"], 1)
        self.assertFalse(called[0].exists())
        self.assertEqual(len(list(self.cache.parent.iterdir())), 1)

    @unittest.skipUnless(os.name == "nt", "Windows sharing modes")
    def test_archives_are_write_protected_during_retirement(self):
        from neoxider_agents import temp_frames
        try:
            temp_frames._codec()
        except ValueError:
            self.skipTest("optional zstd unavailable")
        folder, original = self.series("raw")
        digest = self.release()["digest"]
        real = temp._remove

        def competing_writer(path, stamp, h):
            for name in (temp_frames.ARCHIVE, temp_frames.INDEX, temp_frames.LOG):
                with self.assertRaises(PermissionError):
                    (folder / name).write_bytes(b"overwritten")
            real(path, stamp, h)

        with patch.object(temp, "_remove", side_effect=competing_writer), \
                patch.object(temp_frames, "min_free_mb", return_value=0):
            rep = temp.pack_temp(self.store, self.name, digest=digest, confirm=True)
            self.assertEqual(rep["removed"], 5, rep)
            self.assertEqual(temp_frames.restore_series(folder), 5)
        self.assertEqual((folder / "00000.jpg").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
