"""Temporary projects only. No user tasks, editors or launchers."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from neoxider_agents import qa_retention as qa, temp_frames, temp_storage
from neoxider_agents.state import Store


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
