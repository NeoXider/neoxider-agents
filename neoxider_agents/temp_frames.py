"""Lossless timed GameView capture archives. Callers hold the task lock.

No source is ever removed here. A caller reclaiming raw frames must additionally
check ownership, retention, pins and the source hashes at deletion time.
"""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import uuid

from .disk_guard import min_free_mb
from .state import sync_directory

ARCHIVE = "frames.tar.zst"
INDEX = "frames.sha256.json"
LOG = "times.ndjson"
MAX_FRAME = 64 * 1024 * 1024
MAX_LINE = 8 * 1024 * 1024
BLOCK = tarfile.BLOCKSIZE
CHUNK = 256 * 1024


def _codec():
    try:
        from compression import zstd
    except ImportError:
        try:
            import zstandard as zstd
        except ImportError:
            raise ValueError("QA archives need Python 3.14 with zstd or the optional zstandard package") from None
    return zstd


def _identity(path, directory=False):
    st = path.lstat()
    plain = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    if not plain or getattr(st, "st_file_attributes", 0) & 0x400:
        raise ValueError("unexpected link or non-regular entry: " + path.name)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _folder(folder):
    folder = Path(folder)
    if ".." in folder.parts:
        raise ValueError("expected canonical capture directory")
    folder = folder.absolute()
    for part in reversed((folder,) + tuple(folder.parents)):
        _identity(part, directory=True)
    return folder


@contextmanager
def _read(path):
    stamp = _identity(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(str(path), flags), "rb") as source:
        st = os.fstat(source.fileno())
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != stamp[:2]:
            raise ValueError("capture file changed during open")
        yield source
    if _identity(path) != stamp:
        raise ValueError("capture file changed while reading")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in frame metadata")
        result[key] = value
    return result


def _json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except RecursionError:
        raise ValueError("frame metadata nested too deeply") from None


def _log(folder):
    digest = hashlib.sha256()
    names = []
    previous = None
    with _read(folder / LOG) as source:
        for i, raw in enumerate(iter(lambda: source.readline(MAX_LINE + 1), b"")):
            if len(raw) > MAX_LINE or i >= 100000:
                raise ValueError("oversized capture log")
            digest.update(raw)
            row = _json(raw.decode("utf-8-sig" if not i else "utf-8"))
            if not isinstance(row, dict):
                raise ValueError("expected a frame record")
            name = row.get("file")
            if name not in ("{:05d}{}".format(i, ext) for ext in (".jpg", ".jpeg", ".png")):
                raise ValueError("expected consecutive frame filenames in capture order")
            key = "tag" if "tag" in row else "name"
            identity = (row.get("revision"), row.get("profile"), key)
            if (not i and (not isinstance(identity[0], str) or not re.fullmatch("[0-9a-f]{40}", identity[0])
                           or not isinstance(identity[1], str) or not identity[1].strip())):
                raise ValueError("expected full Git revision and profile")
            if i == 0:
                expected = identity
            if identity != expected or row.get(key) != folder.name:
                raise ValueError("mixed revision, profile or capture name")
            n, t, game = row.get("frame"), row.get("t"), row.get("game")
            if (type(n) is not int or n < 0 or any(type(v) not in (int, float) or not 0 <= v < math.inf
                                                     for v in (t, game))):
                raise ValueError("invalid frame or timestamp")
            if previous and (n <= previous[0] or t <= previous[1] or game < previous[2]
                             or (key == "tag" and n != previous[0] + 1)):
                raise ValueError("invalid capture order")
            previous = (n, t, game)
            names.append(name)
    if not names:
        raise ValueError("empty capture log")
    return expected[0], names, digest.hexdigest()


def _snapshot(folder, skip=()):
    _folder(folder)
    return {p.name: _identity(p) for p in folder.iterdir() if p not in skip}


def _digest(source):
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(CHUNK), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _available(folder):
    return shutil.disk_usage(folder).free - min_free_mb() * 1024 * 1024


@contextmanager
def _stage(folder, initial):
    # Publish only complete, fsynced files. Hard-link creation fails on existing
    # targets including dangling links. Never rename over a concurrent writer.
    staged = {}
    linked = []

    @contextmanager
    def output(name):
        tmp = folder / (".pack-" + uuid.uuid4().hex)
        with open(str(tmp), "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            staged[tmp] = (name, os.fstat(stream.fileno()))
            yield stream
            stream.flush()
            os.fsync(stream.fileno())

    def same(path, original):
        try:
            return os.path.samestat(path.lstat(), original)
        except FileNotFoundError:
            return False

    try:
        yield output
        if _snapshot(folder, staged) != initial:
            raise ValueError("capture changed before publication")
        for path, (name, original) in staged.items():
            dest = folder / name
            if not same(path, original):
                raise ValueError("staged file changed")
            os.link(str(path), str(dest))
            linked.append((dest, original))
        sync_directory(folder)
    except BaseException:
        for dest, original in reversed(linked):
            if same(dest, original):
                dest.unlink()
        raise
    finally:
        for path, (_, original) in staged.items():
            if same(path, original):
                path.unlink()


def _write_tar(folder, stream, names, initial, limit):
    codec = _codec()
    if hasattr(codec, "CompressionParameter"):
        param = codec.CompressionParameter
        encoder = codec.ZstdCompressor(options={param.compression_level: 7, param.checksum_flag: 1})
    else:
        encoder = codec.ZstdCompressor(level=7, write_checksum=True).compressobj()
    digests = {}
    packed = hashlib.sha256()

    def write(data):
        if stream.tell() + len(data) >= limit:
            raise ValueError("not enough free space or no savings")
        stream.write(data)
        packed.update(data)

    try:
        for name in names:
            size = initial[name][2]
            info = tarfile.TarInfo(name)
            info.size = size
            write(encoder.compress(info.tobuf(format=tarfile.USTAR_FORMAT)))
            digest = hashlib.sha256()
            with _read(folder / name) as source:
                for chunk in iter(lambda: source.read(CHUNK), b""):
                    digest.update(chunk)
                    write(encoder.compress(chunk))
                if source.tell() != size:
                    raise ValueError("changed frame size")
            digests[name] = digest.hexdigest()
            write(encoder.compress(bytes(-size % BLOCK)))
        write(encoder.compress(bytes(BLOCK * 2)))
        write(encoder.flush())
    except codec.ZstdError as exc:
        raise ValueError("failed zstd compression: " + str(exc)) from exc
    return packed.hexdigest(), digests


def _reader(source, codec):
    if hasattr(codec, "DecompressionParameter"):
        decoder = codec.ZstdDecompressor(options={codec.DecompressionParameter.window_log_max: 26})
    else:
        decoder = codec.ZstdDecompressor(max_window_size=MAX_FRAME).decompressobj()
    pending = bytearray()

    def read(size):
        while len(pending) < size and not decoder.eof:
            chunk = source.read(512)
            if not chunk:
                raise ValueError("truncated zstd stream")
            pending.extend(decoder.decompress(chunk))
        if decoder.unused_data or (decoder.eof and source.read(1)):
            raise ValueError("trailing zstd data")
        block = pending[:size]
        del pending[:size]
        return block

    return read


def _check_tar(archive, meta, names, save=None):
    codec = _codec()
    with _read(archive) as source:
        if _digest(source) != meta["archive"] or source.tell() != meta["packed"]:
            raise ValueError("archive size or SHA-256 mismatch")
        source.seek(0)
        read = _reader(source, codec)
        total = 0
        try:
            for name in names:
                # Decode fixed plain headers only. Never let a tar member select an output path.
                info = tarfile.TarInfo.frombuf(bytes(read(BLOCK)), "utf-8", "strict")
                if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or info.name != name:
                    raise ValueError("unexpected archive member or order")
                total += info.size
                if not 0 < info.size <= MAX_FRAME or total > meta["original"]:
                    raise ValueError("invalid frame size")
                digest = hashlib.sha256()
                remaining = info.size
                with (save(name) if save else nullcontext()) as target:
                    while remaining:
                        chunk = read(min(CHUNK, remaining))
                        if not chunk:
                            raise ValueError("truncated frame")
                        remaining -= len(chunk)
                        digest.update(chunk)
                        if target is not None:
                            target.write(chunk)
                if digest.hexdigest() != meta["files"][name]:
                    raise ValueError("frame SHA-256 mismatch: " + name)
                padding = -info.size % BLOCK
                if read(padding) != bytes(padding):
                    raise ValueError("invalid tar padding")
            tail_limit = 2 * BLOCK + tarfile.RECORDSIZE
            tail = read(tail_limit)
            if (total != meta["original"] or not 2 * BLOCK <= len(tail) < tail_limit
                    or len(tail) % BLOCK or any(tail)):
                raise ValueError("unexpected tar contents or byte count")
        except (tarfile.TarError, codec.ZstdError, EOFError) as exc:
            raise ValueError("invalid frame archive: " + str(exc)) from exc


def pack_series(folder):
    """Build and verify a strictly smaller archive and index. Keep all raw frames."""
    folder = _folder(folder)
    initial = _snapshot(folder)
    if ARCHIVE in initial or INDEX in initial:
        return verify_series(folder)
    revision, names, log_sha = _log(folder)
    if set(initial) != set(names) | {LOG}:
        raise ValueError("raw inventory differs from log")
    if any(not 0 < initial[name][2] <= MAX_FRAME for name in names):
        raise ValueError("invalid frame size")
    original = sum(initial[name][2] for name in names)
    limit = min(_available(folder) - 8192, original)
    if limit <= 0:
        raise ValueError("not enough free space for archive")
    with _stage(folder, initial) as output:
        with output(ARCHIVE) as stream:
            arc_path = Path(stream.name)
            sha, files = _write_tar(folder, stream, names, initial, limit)
            meta = dict(revision=revision, files=files, archive=sha, packed=stream.tell(),
                        original=original, log_sha256=log_sha)
        index = json.dumps(meta, separators=(",", ":")).encode()
        if meta["packed"] + len(index) >= limit:
            raise ValueError("not enough free space or no savings including index")
        with output(INDEX) as stream:
            stream.write(index)
        _check_tar(arc_path, meta, names)
    return meta


def _verify(folder, restore):
    initial = _snapshot(folder)
    revision, names, log_sha = _log(folder)
    if not {LOG, ARCHIVE, INDEX} <= set(initial) or set(initial) - {LOG, ARCHIVE, INDEX} - set(names):
        raise ValueError("incomplete or unexpected archive contents")
    with _read(folder / INDEX) as source:
        limit = 1024 + 256 * len(names)
        raw = source.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("oversized frame index")
        meta = _json(raw)
    if (not isinstance(meta, dict) or meta.get("revision") != revision
            or meta.get("log_sha256", log_sha) != log_sha
            or not isinstance(meta.get("files"), dict) or set(meta["files"]) != set(names)
            or any(type(meta.get(k)) is not int or meta[k] <= 0 for k in ("packed", "original"))
            or meta["original"] > len(names) * MAX_FRAME or meta["packed"] != initial[ARCHIVE][2]
            or not isinstance(meta.get("archive"), str)):
        raise ValueError("wrong archive index, revision or log")
    present = set(names) & set(initial)
    for name in present:
        with _read(folder / name) as source:
            if _digest(source) != meta["files"][name]:
                raise ValueError("existing frame differs: " + name)
    missing = len(names) - len(present)
    if restore and missing:
        required = meta["original"] - sum(initial[name][2] for name in present)
        if required + missing * 4096 > _available(folder):
            raise ValueError("not enough free space to restore frames")
        with _stage(folder, initial) as output:
            _check_tar(folder / ARCHIVE, meta, names,
                       lambda name: nullcontext() if name in present else output(name))
    else:
        _check_tar(folder / ARCHIVE, meta, names)
        if initial != _snapshot(folder):
            raise ValueError("capture changed while checking")
    return meta, missing


def verify_series(folder):
    """Verify the archive, log and any retained originals."""
    return _verify(_folder(folder), False)[0]


def restore_series(folder):
    """Republish missing frames without overwriting existing files. Leave archive intact."""
    return _verify(_folder(folder), True)[1]
