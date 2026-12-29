"""Synthetic QA archives only, including interrupted publication and recovery."""
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zlib

from neoxider_agents import temp_frames as frames


def png():
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    header = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    image = b"".join(b"\0" + os.urandom(64 * 3) for _ in range(64))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(image)) + chunk(b"IEND", b""))


try:
    frames._codec()
    HAVE_CODEC = True
except ValueError:
    HAVE_CODEC = False


class CaptureFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve() / "intro"
        self.directory.mkdir()
        self.log = self.directory / frames.LOG
        self.archive = self.directory / frames.ARCHIVE
        self.index = self.directory / frames.INDEX
        self.data = png()
        self.images = [self.directory / ("%05d.png" % i) for i in range(4)]
        self.rows = []
        for i, file in enumerate(self.images):
            file.write_bytes(self.data)
            self.rows.append(dict(file=file.name, revision="a"*40, profile="phone",
                                  name="intro", frame=100+i, t=i/10, game=i/10))
        self.write_rows()
        reserve = patch.object(frames, "min_free_mb", return_value=0)
        reserve.start()
        self.addCleanup(reserve.stop)

    def write_rows(self):
        self.log.write_bytes(b"".join(json.dumps(row).encode() + b"\r\n" for row in self.rows))

    def assert_raw(self):
        self.assertEqual(set(self.directory.iterdir()), set(self.images + [self.log]))
        for file in self.images:
            self.assertEqual(file.read_bytes(), self.data)


class CaptureGuards(CaptureFixture):
    def test_limit_no_space_or_no_codec(self):
        with patch.object(frames, "_available", return_value=128):
            with self.assertRaisesRegex(ValueError, "space"):
                frames.pack_series(self.directory)
        self.assert_raw()
        with patch.dict(sys.modules, {"compression": None, "zstandard": None}):
            with self.assertRaisesRegex(ValueError, "zstandard"):
                frames.pack_series(self.directory)
        self.assert_raw()

    def test_invalid_log(self):
        for updates in [{"file": "../00001.png"}, {"file": "00000.png"}, {"file": "00001.txt"},
                        {"profile": "other"}, {"revision": "b"*40}, {"revision": "a"*7},
                        {"name": "other"}, {"frame": 100}, {"t": -1}, {"game": float("nan")}]:
            with self.subTest(updates=updates):
                original = self.rows[1]
                self.rows[1] = dict(original, **updates)
                self.write_rows()
                with self.assertRaises(ValueError):
                    frames.pack_series(self.directory)
                self.rows[1] = original
                self.assert_raw()
        for bad in [b"", b"{}\n", b'{"revision":"x","revision":"y"}', b'{"file":"00000.png"']:
            self.log.write_bytes(bad)
            with self.assertRaises(ValueError):
                frames.pack_series(self.directory)
            self.assert_raw()

    def test_untracked_files_partial_archive_and_hardlinks(self):
        for file in ("keep.md", "00004.png", frames.ARCHIVE, frames.INDEX):
            with self.subTest(file=file):
                path = self.directory / file
                path.write_bytes(b"untouched")
                with self.assertRaises(ValueError):
                    frames.pack_series(self.directory)
                self.assertEqual(path.read_bytes(), b"untouched")
                path.unlink()
                self.assert_raw()
        os.link(str(self.images[0]), str(self.directory.parent / "other"))
        with self.assertRaisesRegex(ValueError, "link"):
            frames.pack_series(self.directory)
        self.assert_raw()

    def test_external_link(self):
        outside = self.directory.parent / "external"
        outside.write_bytes(b"untouched")
        try:
            self.images[0].unlink()
            self.images[0].symlink_to(outside)
        except OSError:
            if os.name != "nt":
                self.skipTest("test volume does not support symlinks")
            # Junctions do not require the Windows symbolic-link privilege.
            import _winapi
            alias = self.directory.parent / "alias"
            _winapi.CreateJunction(str(self.directory), str(alias))
            try:
                with self.assertRaisesRegex(ValueError, "link"):
                    frames.pack_series(alias)
            finally:
                alias.rmdir()
            return
        with self.assertRaisesRegex(ValueError, "link"):
            frames.pack_series(self.directory)
        self.assertEqual(outside.read_bytes(), b"untouched")


@unittest.skipUnless(HAVE_CODEC, "needs optional zstandard or Python 3.14")
class CaptureArchives(CaptureFixture):
    def test_pack_verify_and_restore(self):
        meta = frames.pack_series(self.directory)
        self.assertEqual(meta, frames.verify_series(self.directory))
        self.assertEqual(meta, frames.pack_series(self.directory))
        self.assertEqual(meta["archive"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertEqual(meta["log_sha256"], hashlib.sha256(self.log.read_bytes()).hexdigest())
        self.assertEqual(meta["original"], len(self.images) * len(self.data))
        self.assertLess(meta["packed"] + self.index.stat().st_size, meta["original"])
        for file in self.images:
            self.assertEqual(file.read_bytes(), self.data)
            self.assertEqual(meta["files"][file.name], hashlib.sha256(self.data).hexdigest())
        original = self.images[-1].stat().st_mtime_ns
        for file in self.images[:-1]:
            file.unlink()
        with patch.object(frames, "_available", return_value=1):
            with self.assertRaisesRegex(ValueError, "space"):
                frames.restore_series(self.directory)
        self.assertEqual(frames.restore_series(self.directory), 3)
        self.assertEqual(frames.restore_series(self.directory), 0)
        for file in self.images:
            self.assertEqual(file.read_bytes(), self.data)
        self.assertEqual(self.images[-1].stat().st_mtime_ns, original)
        self.assertEqual(frames.verify_series(self.directory), meta)

    def test_altered_raw_index_or_log_blocks_restore(self):
        meta = frames.pack_series(self.directory)
        self.images[0].unlink()
        self.images[1].write_bytes(b"replacement")
        with self.assertRaisesRegex(ValueError, "existing frame"):
            frames.restore_series(self.directory)
        self.assertEqual(self.images[1].read_bytes(), b"replacement")
        self.images[1].write_bytes(self.data)
        self.log.write_bytes(self.log.read_bytes().replace(b"phone", b"other"))
        with self.assertRaisesRegex(ValueError, "log"):
            frames.verify_series(self.directory)
        self.write_rows()
        self.index.write_bytes(json.dumps(dict(meta, original=meta["original"] + 1)).encode())
        with self.assertRaises(ValueError):
            frames.restore_series(self.directory)
        self.assertFalse(self.images[0].exists())

    def test_no_savings_or_interrupted_publication(self):
        original = os.link

        def collision(src, dest):
            if Path(dest) == self.index:
                self.index.write_bytes(b"also in use")
            original(src, dest)

        with patch.object(frames.os, "link", side_effect=collision):
            with self.assertRaises(FileExistsError):
                frames.pack_series(self.directory)
        self.assertEqual(self.index.read_bytes(), b"also in use")
        self.index.unlink()
        self.assert_raw()
        for file in self.images:
            file.write_bytes(b"tiny")
        with self.assertRaisesRegex(ValueError, "savings"):
            frames.pack_series(self.directory)
        self.assertEqual(set(self.directory.iterdir()), set(self.images + [self.log]))

    def test_source_changed_during_write(self):
        original = frames._check_tar

        def change(*args):
            original(*args)
            self.images[0].write_bytes(b"changed")

        with patch.object(frames, "_check_tar", side_effect=change):
            with self.assertRaisesRegex(ValueError, "changed"):
                frames.pack_series(self.directory)
        self.assertEqual(self.images[0].read_bytes(), b"changed")
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.index.exists())

    def test_truncated_corrupt_and_appended_stream(self):
        meta = frames.pack_series(self.directory)
        data = self.archive.read_bytes()
        for file in self.images:
            file.unlink()
        for bad in (data[:-1], data + b"x", data + data, data[:3] + bytes(8) + data[11:]):
            self.archive.write_bytes(bad)
            self.index.write_bytes(json.dumps(dict(meta, packed=len(bad),
                                                   archive=hashlib.sha256(bad).hexdigest())).encode())
            with self.assertRaises(ValueError):
                frames.restore_series(self.directory)
            self.assertEqual(set(self.directory.iterdir()), {self.archive, self.log, self.index})

    def test_legacy_tar_and_unsafe_members(self):
        meta = frames.pack_series(self.directory)
        del meta["log_sha256"]
        for file in self.images:
            file.unlink()
        for invalid in ("", "link", "order", "path", "extra", "modified"):
            with self.subTest(case=invalid):
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode="w") as tar:
                    for i, file in enumerate(self.images + (self.images[:1] if invalid == "extra" else [])):
                        el = tarfile.TarInfo(file.name)
                        el.size = len(self.data)
                        if i == 2:
                            if invalid == "link":
                                el.type = tarfile.SYMTYPE
                            if invalid == "order":
                                el.name = self.images[0].name
                            if invalid == "path":
                                el.name = "../" + file.name
                        body = bytes(el.size) if invalid == "modified" and i == 2 else self.data
                        tar.addfile(el, io.BytesIO(body))
                codec = frames._codec()
                if hasattr(codec, "CompressionParameter"):
                    data = codec.compress(buffer.getvalue())
                else:
                    data = codec.ZstdCompressor().compress(buffer.getvalue())
                self.archive.write_bytes(data)
                meta.update(packed=len(data), archive=hashlib.sha256(data).hexdigest())
                self.index.write_bytes(json.dumps(meta).encode())
                if invalid:
                    with self.assertRaises(ValueError):
                        frames.restore_series(self.directory)
                    self.assertEqual(set(self.directory.iterdir()), {self.log, self.archive, self.index})
                    self.assertFalse((self.directory.parent / self.images[2].name).exists())
                else:
                    self.assertEqual(frames.verify_series(self.directory), meta)

    def test_zstandard_fallback(self):
        try:
            import zstandard
        except ImportError:
            self.skipTest("optional package unavailable")
        with patch.dict(sys.modules, {"compression": None}):
            meta = frames.pack_series(self.directory)
            self.assertEqual(frames.verify_series(self.directory), meta)
        self.assertEqual(frames.verify_series(self.directory), meta)


if __name__ == "__main__":
    unittest.main()
