"""Temporary projects only. No user tasks, editors or launchers."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from neoxider_agents import qa_retention as qa, temp_frames, temp_storage
from neoxider_agents.state import Store


windows_duplicates = unittest.skipUnless(os.name == "nt", "Verified duplicate rotation requires Windows")


class Reports(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.store = Store(self.root / "state")
        self.project = self.root / "Project"
        self.temp = self.root / "Temp" / ".neoxider_agents" / "scratch"
        self.local = self.project / ".neoxider_agents" / "scratch"
        self.first = self.local / "first"
        self.media = self.first / "disposable" / "qa-media"
        self.media.mkdir(parents=True)
        (self.local.parent / ".gitignore").write_text("*\n")
        (self.project / "Assets").mkdir()
        (self.project / "ProjectSettings").mkdir()
        (self.project / "ProjectSettings/ProjectVersion.txt").write_text("Unity")
        self.time = time.time() + 2 * 86400
        for opt in (patch.dict(os.environ, {"AGENT_TASK": "", "AGENT_QA_HOURS": "24",
                                             "AGENT_QA_LOW_GIB": "0"}),
                    patch.object(temp_storage, "roots", return_value=(self.temp,)),
                    patch.object(qa.time, "time", side_effect=lambda: self.time)):
            opt.start()
            self.addCleanup(opt.stop)
        for name in ("first", "second"):
            self.store.update(name, dir=str(self.project), state="done", generation=name, finished_epoch=1, exit=0)

    def report(self, root, char, *, card=120, states=("home", "level")):
        sha = char * 40
        raw = root / ("LA-%s-%s" % (card, sha)) / "raw"
        paired = raw / "paired"
        paired.mkdir(parents=True)
        rows = []
        for state in states:
            img = state + ".png"
            (paired / img).write_bytes(b"evidence")
            rows.append(dict(state=state, profile="gameview-1", revision=sha, target="gameview", image=img))
        doc = paired / "gameview-review.json"
        doc.write_text(json.dumps(dict(revision=sha, profiles={"gameview-1": {}}, captures=rows,
                                       states=[dict(id=s) for s in states])))
        stamp = self.time - 4 * 86400 + ord(char)
        os.utime(doc, (stamp, stamp))
        clip = raw / "clips" / "chest"
        clip.mkdir(parents=True)
        journal = []
        for i in range(3):
            file = "%05d.jpg" % i
            (clip / file).write_bytes(b"x" * 64000)
            journal.append(json.dumps(dict(revision=sha, profile="gameview-1", name="chest",
                                           file=file, frame=i, t=i, game=i)))
        (clip / "times.ndjson").write_text("\n".join(journal))
        return clip

    def apply(self, task="first"):
        proposal = qa.rotate(self.store, task)
        return qa.rotate(self.store, task, proposal["digest"], True)

    def duplicates(self, specs):
        area = self.first / "disposable" / "qa-duplicates"
        area.mkdir(exist_ok=True)
        retained = self.first / "retained"
        retained.mkdir(exist_ok=True)
        rows = []
        for name, copy_bytes, keep_bytes in specs:
            copy, keep = area / name, retained / name
            copy.write_bytes(copy_bytes)
            keep.write_bytes(keep_bytes)
            rows.append(dict(copy=copy.relative_to(self.first).as_posix(),
                             keep=keep.relative_to(self.first).as_posix(), bytes=len(copy_bytes),
                             sha256=hashlib.sha256(copy_bytes).hexdigest()))
        manifest = area / "duplicates.json"
        manifest.write_text(json.dumps(dict(version=1, copies=rows)), encoding="utf-8")
        return area, retained, manifest, rows

    @windows_duplicates
    def test_sweep_removes_only_manifested_apk_and_qa_archive_duplicates(self):
        area, retained, manifest, _ = self.duplicates([
            ("game.apk", b"apk", b"apk"), ("QA.zip", b"report", b"report"),
            ("different.zip", b"same size A", b"same size B"),
        ])
        unlisted = area / "historic.zip"
        unlisted.write_bytes(b"report")
        self.assertEqual(temp_storage.sweep(self.store, True)["actions"], [])
        preview = temp_storage.sweep(self.store, reports=True)["actions"][0]
        self.assertEqual(preview["disposable_duplicates"], 2)
        self.assertEqual(preview["eligible_bytes"], 9)
        self.assertTrue((area / "game.apk").is_file())
        applied = temp_storage.sweep(self.store, True, reports=True)
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["actions"][0]["removed"], 2)
        self.assertEqual(applied["bytes_reduced"], 9)
        self.assertEqual((retained / "game.apk").read_bytes(), b"apk")
        self.assertEqual((retained / "QA.zip").read_bytes(), b"report")
        self.assertEqual({p.name for p in area.iterdir()}, {manifest.name, unlisted.name, "different.zip"})
        self.assertEqual(temp_storage.sweep(self.store, True, reports=True)["actions"], [])

    @windows_duplicates
    def test_changed_or_missing_retained_copy_invalidates_the_preview(self):
        area, retained, _, _ = self.duplicates([("game.apk", b"abc", b"abc")])
        original = qa.rotate(self.store, "first")
        (retained / "game.apk").write_bytes(b"abd")
        with self.assertRaises(ValueError):
            qa.rotate(self.store, "first", original["digest"], True)
        self.assertEqual(qa.rotate(self.store, "first")["eligible_bytes"], 0)
        (retained / "game.apk").unlink()
        with self.assertRaises(ValueError):
            qa.rotate(self.store, "first", original["digest"], True)
        self.assertEqual(qa.rotate(self.store, "first")["eligible_bytes"], 0)
        self.assertEqual((area / "game.apk").read_bytes(), b"abc")

    @windows_duplicates
    def test_retained_copy_is_rechecked_after_the_confirmed_plan(self):
        area, retained, _, _ = self.duplicates([("game.apk", b"abc", b"abc")])
        preview = qa.rotate(self.store, "first")
        original_hold = temp_storage._hold_archive

        def changed_before_hold(path, stamp):
            if path == retained / "game.apk":
                path.write_bytes(b"new")
            return original_hold(path, stamp)

        with patch.object(temp_storage, "_hold_archive", side_effect=changed_before_hold):
            result = qa.rotate(self.store, "first", preview["digest"], True)
        self.assertEqual(result["duplicate_skips"], {"unsafe_or_incomplete": 1})
        self.assertEqual(result["removed"], 0)
        self.assertEqual((area / "game.apk").read_bytes(), b"abc")

    def test_manifest_duplicate_respects_stop_pin_active_and_quiet_period(self):
        area, _, _, _ = self.duplicates([("game.apk", b"abc", b"abc")])
        self.store.update("first", state="stopped")
        self.assertEqual(qa.rotate(self.store, "first")["blocked"], "not_successful")
        self.store.update("first", state="done")
        self.store.update("second", state="running")
        self.assertEqual(qa.rotate(self.store, "first")["blocked"], "active_consumer")
        self.store.update("second", state="done")
        marker = self.first / ".keep"
        marker.touch()
        self.assertEqual(qa.rotate(self.store, "first")["blocked"], "pinned")
        marker.unlink()
        self.time -= 47 * 3600
        self.assertEqual(self.apply()["removed"], 0)
        self.assertTrue((area / "game.apk").is_file())

    @windows_duplicates
    def test_manifest_cannot_target_unmanaged_or_linked_files(self):
        area, retained, manifest, rows = self.duplicates([("game.apk", b"abc", b"abc")])
        original = rows[0].copy()
        for field, value in (("copy", "retained/game.apk"), ("keep", "../retained/game.apk"),
                             ("keep", "DISPOSABLE/qa-duplicates/game.apk"),
                             ("keep", "C:/game.apk"), ("keep", "retained/game.apk:stream")):
            with self.subTest(field=field, value=value):
                manifest.write_text(json.dumps(dict(version=1, copies=[dict(original, **{field: value})])))
                result = qa.rotate(self.store, "first")
                self.assertIsNone(result["blocked"])
                self.assertEqual(result["duplicate_skips"], {"unsafe_or_incomplete": 1})
        manifest.write_text(json.dumps(dict(version=1, copies=rows)))
        os.link(retained / "game.apk", self.root / "linked.apk")
        self.assertEqual(qa.rotate(self.store, "first")["duplicate_skips"], {"unsafe_or_incomplete": 1})
        self.assertTrue((area / "game.apk").is_file())

    @windows_duplicates
    def test_broken_duplicate_manifest_does_not_block_media_or_frame_rotation(self):
        try:
            temp_frames._codec()
        except ValueError:
            self.skipTest("No zstd support")
        area, _, manifest, _ = self.duplicates([("game.apk", b"abc", b"abc")])
        manifest.write_text("{broken json")
        media = self.media / "tmp.jpg"
        media.write_bytes(b"video")
        old = self.report(self.first, "a")
        self.report(self.first, "b")
        result = self.apply()
        self.assertEqual(result["duplicate_skips"], {"unsafe_or_incomplete": 1})
        self.assertEqual(result["disposable_duplicates"], 0)
        self.assertEqual(result["packed"], 1)
        self.assertFalse(media.exists())
        self.assertFalse((old / "00000.jpg").exists())
        self.assertEqual((area / "game.apk").read_bytes(), b"abc")

    @windows_duplicates
    def test_local_pin_discards_the_whole_partial_duplicate_plan(self):
        area, retained, manifest, rows = self.duplicates([
            ("game.apk", b"abc", b"abc"), ("QA.zip", b"def", b"def"),
        ])
        pinned = retained / "pinned"
        pinned.mkdir()
        (pinned / ".keep").touch()
        (retained / "QA.zip").rename(pinned / "QA.zip")
        rows[1]["keep"] = "retained/pinned/QA.zip"
        manifest.write_text(json.dumps(dict(version=1, copies=rows)))
        media = self.media / "tmp.jpg"
        media.write_bytes(b"video")
        preview = qa.rotate(self.store, "first")
        self.assertIsNone(preview["blocked"])
        self.assertEqual(preview["duplicate_skips"], {"pinned": 1})
        self.assertEqual(preview["eligible_bytes"], len(b"video"))
        self.assertEqual(self.apply()["removed"], 1)
        self.assertFalse(media.exists())
        self.assertTrue((area / "game.apk").is_file())
        self.assertTrue((area / "QA.zip").is_file())

    def test_unsupported_platform_reports_duplicate_skip_and_rotates_media(self):
        area, _, _, _ = self.duplicates([("game.apk", b"abc", b"abc")])
        with patch.object(qa, "WINDOWS_DUPLICATE_RETIREMENT", False), patch.object(qa, "_artifact_hash") as digest:
            preview = temp_storage.sweep(self.store, reports=True)["actions"][0]
            self.assertEqual(preview["duplicate_skips"], {"unsupported_platform": 1})
            self.assertEqual(preview["eligible_bytes"], 0)
            media = self.media / "tmp.jpg"
            media.write_bytes(b"video")
            result = temp_storage.sweep(self.store, True, reports=True)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["actions"][0]["removed"], 1)
            self.assertEqual(result["actions"][0]["duplicate_skips"], {"unsupported_platform": 1})
            digest.assert_not_called()
        self.assertFalse(media.exists())
        self.assertTrue((area / "game.apk").is_file())

    def test_only_complete_and_newer_matrix_allows_packing(self):
        src = self.report(self.first, "a")
        self.report(self.temp / "second", "b", card=121)
        self.report(self.temp / "second", "c", states=("home",))
        self.assertEqual(self.apply()["packed"], 0)
        dest = self.report(self.temp / "second", "d")
        paired = dest.parent.parent / "paired"
        (paired / "level.png").unlink()
        self.assertEqual(self.apply()["packed"], 0)
        (paired / "level.png").write_bytes(b"evidence")
        self.assertEqual(qa.rotate(self.store, "first")["pack_series"], 1)
        # The older home-only version in 'second' is now covered too.
        self.assertEqual(qa.rotate(self.store, "second")["pack_series"], 1)
        self.store.update("second", dir=str(self.root / "Other"))
        self.assertEqual(self.apply()["packed"], 0)
        self.assertTrue((src / "00000.jpg").exists())

    def test_roundtrip_preserves_current_and_named_assets(self):
        try:
            temp_frames._codec()
        except ValueError:
            self.skipTest("No zstd support")
        src = self.report(self.first, "a")
        dst = self.report(self.first, "b")
        os.link(src.parent.parent / "paired/home.png", src.parent.parent / "reference.png")
        self.assertEqual(temp_storage.sweep(self.store, True)["actions"], [])
        self.assertEqual(temp_storage.sweep(self.store, reports=True)["actions"][0]["pack_series"], 1)
        self.assertTrue((src / "00000.jpg").is_file())
        applied = temp_storage.sweep(self.store, True, reports=True)
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["actions"][0]["packed"], 1)
        self.assertGreater(applied["bytes_reduced"], 0)
        self.assertFalse((src / "00000.jpg").exists())
        self.assertTrue((dst / "00000.jpg").exists())
        self.assertTrue((src.parent.parent / "paired/home.png").is_file())
        self.assertEqual(temp_frames.restore_series(src), 3)
        self.assertEqual((src / "00002.jpg").read_bytes(), b"x" * 64000)
        self.assertEqual(self.apply()["packed"], 0)

    def test_preview_reports_a_pin_without_offering_a_digest(self):
        from neoxider_agents.temp_mcp import _invoke
        src = self.report(self.first, "a")
        self.report(self.first, "b")
        data = src / "00000.jpg"
        prior = data.read_bytes()
        proposal = qa.rotate(self.store, "first")
        for folder, name in [(self.first, ".keep"), (src, ".no-clean"), (src.parent, ".noclean"),
                             (self.media, ".git")]:
            marker = folder / name
            marker.touch()
            try:
                with self.subTest(name=name):
                    result = _invoke(self.store, "temp_rotate", dict(task="first",confirm=False))
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["blocked"], "pinned")
                    self.assertFalse(result["applied"])
                    self.assertEqual(result["eligible_bytes"], 0)
                    self.assertNotIn("digest", result)
                    with self.assertRaises(ValueError):
                        qa.rotate(self.store, "first", proposal["digest"], True)
                    self.assertEqual(data.read_bytes(), prior)
                    self.assertTrue(marker.exists())
            finally:
                marker.unlink()
        self.assertIsNone(qa.rotate(self.store, "first")["blocked"])

    def test_unreadable_preview_still_fails(self):
        with patch.object(qa, "_plan", side_effect=ValueError("invalid manifest")):
            result = qa.rotate(self.store, "first")
        self.assertFalse(result["ok"])
        self.assertEqual(result["blocked"], "unsafe_or_incomplete")
        self.assertNotIn("digest", result)

    def test_pins_hardlinks_and_mixed_captures(self):
        src = self.report(self.first, "a")
        self.report(self.first, "b")
        marker = self.first / ".keep"
        marker.touch()
        self.assertTrue(qa.rotate(self.store, "first")["blocked"])
        marker.unlink()
        os.link(src / "00000.jpg", self.root / "copy.jpg")
        self.assertEqual(self.apply()["packed"], 0)
        (self.root / "copy.jpg").unlink()
        (src / "evidence.xml").touch()
        self.assertEqual(self.apply()["packed"], 0)
        self.assertTrue((src / "00000.jpg").is_file())

    def test_protect_project_images_failed_runs_and_stale_decisions(self):
        sample = self.media / "buffer.mp4"
        sample.write_bytes(b"video")
        (self.first / "image.png").write_bytes(b"outside")
        (self.project / "Assets/art.png").write_bytes(b"art")
        self.store.update("first", state="stopped")
        self.assertEqual(qa.rotate(self.store, "first")["blocked"], "not_successful")
        self.store.update("first", state="done")
        old = qa.rotate(self.store, "first")
        sample.write_bytes(b"new")
        with self.assertRaises(ValueError):
            qa.rotate(self.store, "first", old["digest"], True)
        with patch.dict(os.environ, AGENT_TASK="other"), self.assertRaises(ValueError):
            self.apply()
        self.assertTrue(sample.exists())
        self.assertEqual(self.apply()["removed"], 1)
        self.assertFalse(sample.exists())
        self.assertTrue((self.first / "image.png").exists())
        self.assertTrue((self.project / "Assets/art.png").exists())

    def test_legacy_reports_buffers_and_cooldown(self):
        frame = self.media / "tile.jpg"
        frame.write_bytes(b"data")
        pin = self.media / "final-proof.mp4"
        pin.write_bytes(b"important")
        self.assertEqual(self.apply()["removed"], 0)
        pin.unlink()
        self.time -= 47 * 3600
        self.assertEqual(self.apply()["removed"], 0)
        with patch.dict(os.environ, AGENT_QA_LOW_GIB="999999"):
            self.assertEqual(self.apply()["removed"], 0)
            self.time += 2 * 3600
            with patch.dict(os.environ, AGENT_QA_HOURS="0"):
                self.assertEqual(self.apply()["removed"], 0)
            self.assertEqual(self.apply()["removed"], 1)

    def test_invalid_or_unregistered_workspace_cannot_delete(self):
        frame = self.media / "buffer.webp"
        frame.write_bytes(b"data")
        (self.local.parent / ".gitignore").unlink()
        self.assertEqual(self.apply()["removed"], 0)
        self.assertTrue(frame.exists())

    def test_active_consumer_and_stale_generation(self):
        cache = self.media / "tmp.jpg"
        cache.write_bytes(b"test")
        original = qa.rotate(self.store, "first")
        self.store.update("second", state="running")
        self.assertEqual(qa.rotate(self.store, "first")["blocked"], "active_consumer")
        self.store.update("second", state="done")
        self.store.update("first", generation="third")
        with self.assertRaises(ValueError):
            qa.rotate(self.store, "first", original["digest"], True)
        self.assertTrue(cache.exists())

    def test_mcp_rotation_rejects_stale_or_extra_arguments(self):
        from neoxider_agents.temp_mcp import _invoke
        (self.media / "unneeded.webm").write_bytes(b"video")
        args = {"task": "first"}
        preview = _invoke(self.store, "temp_rotate", args)
        self.assertEqual(preview["disposable_media"], 1)
        for extra in ({"path": "../"}, {"confirm": True}, {"digest": "a" * 64, "confirm": True}):
            with self.assertRaises(ValueError):
                _invoke(self.store, "temp_rotate", dict(args, **extra))
        done = _invoke(self.store, "temp_rotate", dict(args, digest=preview["digest"], confirm=True))
        self.assertEqual(done["removed"], 1)

    def test_unrelated_hardlink_does_not_authorize_linked_series(self):
        clip = self.report(self.first, "a")
        self.report(self.temp / "second", "b")
        os.link(clip / "times.ndjson", self.root / "shared.ndjson")
        self.assertEqual(self.apply()["packed"], 0)
        self.assertTrue((clip / "00000.jpg").exists())

    def test_outside_or_linked_media_is_never_followed(self):
        saved = self.root / "source.png"
        saved.write_bytes(b"source")
        try:
            (self.media / "frame.png").symlink_to(saved)
        except OSError:
            if os.name != "nt":
                raise
            # The Windows service account cannot create file symlinks. Exercise
            # the directory reparse case using a real NTFS junction instead.
            import _winapi
            outside = self.root / "outside"
            outside.mkdir()
            _winapi.CreateJunction(str(outside), str(self.media / "linked"))
        self.assertTrue(qa.rotate(self.store, "first")["blocked"])
        self.assertTrue(saved.exists())
