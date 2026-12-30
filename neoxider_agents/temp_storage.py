"""Conservative housekeeping for NeoXider scratch in user temporary storage."""
import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from . import message_receipts
from .process import pid_alive
from .state import SETTLED_STATES, Lock, atomic_write, read_meta, valid_name
from .workspace import ROOT_NAME

KEEP = {".keep", ".no-clean", ".noclean", ".git"}
CACHE = {".tmp", ".cache", ".bgr", ".rgba", ".yuv"}
PRESERVE = re.compile(
    r"(?:^|[/._-])(?:backup|save\w*|report\w*|evidence|final|deliver\w*|credentials?|tokens?|secrets?|"
    r"password\w*|keys?|manifest|archive|session\w*|apk|aab|zip|pdf|json|ndjson|pem|pfx|keystore|jks)"
    r"(?:[/._-]|$)", re.I)
FRAME = re.compile(r"[0-9]{5,8}\.(?:png|jpe?g)\Z")
ARCHIVE = {"frames.tar.zst", "frames.sha256.json"}
RELEASE = ".temp-release.json"


def _hours(key, default):
    raw = os.environ.get(key, str(default))
    return int(raw) if re.fullmatch(r"[0-9]{1,6}", raw) else 0


def roots():
    """Only system temp and Windows local scratch. No directories supplied by tools."""
    bases = [Path(tempfile.gettempdir())]
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        bases.append(Path(os.environ["LOCALAPPDATA"]))
    return tuple(dict.fromkeys(base / ROOT_NAME / "scratch" for base in bases if base.is_absolute()))


def _link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _directory(folder):
    if not folder.is_absolute() or ".." in folder.parts:
        raise ValueError("invalid root")
    for item in reversed((folder,) + tuple(folder.parents)):
        st = item.lstat()
        if _link(st) or not stat.S_ISDIR(st.st_mode):
            raise ValueError("linked or unsafe directory")


def _regular(st):
    return stat.S_ISREG(st.st_mode) and not _link(st) and st.st_nlink == 1


def _present(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _stamp(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode


def _identity(path):
    st = path.lstat()
    if not _regular(st):
        raise ValueError("expected an unlinked regular file")
    return _stamp(st)


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _consumer(store, task, owner):
    """Unfinished descendants and work sharing this workspace can still read QA data."""
    project = owner.get("dir")
    project = os.path.normcase(os.path.realpath(project)) if project else None
    records = {name: meta for name, meta, _ in store.scan(prune_logs=False)}
    for name, meta in records.items():
        if name == task or meta.get("state") in SETTLED_STATES:
            continue
        if not meta:
            return True
        other = meta.get("dir")
        if project and other and os.path.normcase(os.path.realpath(other)) == project:
            return True
        parent = meta.get("parent")
        seen = set()
        while parent and parent not in seen:
            if parent == task:
                return True
            seen.add(parent)
            parent = records.get(parent, {}).get("parent")
        if name == owner.get("parent") and name != os.environ.get("AGENT_TASK"):
            return True
    return False


def _guard(store, task, locked):
    """Read without Store.read(), which also prunes provider logs."""
    meta_path = store.path(task, ".meta")
    if not _present(meta_path):
        return {}, "unknown_task"
    _identity(meta_path)
    meta = read_meta(meta_path)
    if meta.get("state") != "done" or meta.get("exit") != "0":
        return meta, "not_successful"
    try:
        end = float(meta["finished_epoch"])
    except (ValueError, KeyError):
        return meta, "unknown_completion"
    if not math.isfinite(end) or not 0 < end <= time.time() or not meta.get("generation"):
        return meta, "unknown_completion"
    if meta.get("keep_logs") not in (None, "", "0") or meta.get("event_pending") not in (None, "", "0"):
        return meta, "retained_or_unpublished"
    if meta.get("failure_json") or meta.get("partial_result"):
        return meta, "unresolved_result"
    if _consumer(store, task, meta):
        return meta, "active_consumer"
    if not locked and any(_present(store.path(task, suffix + ".lock.d"))
                          for suffix in (".owner", ".meta", ".inbox")):
        return meta, "busy"
    for field in ("pid", "winpid", "provider_pid"):
        if meta.get(field) and meta[field] != "0" and (
                not meta[field].isdigit() or pid_alive(meta[field], meta.get(
                    "provider_start" if field == "provider_pid" else "pid_start", ""))):
            return meta, "live_or_uncertain_process"
    inbox = store.path(task, ".inbox")
    if _present(inbox):
        _directory(inbox)
        if any(inbox.iterdir()):
            return meta, "pending_messages"
    receipts = store.path(task, ".receipts.jsonl")
    if _present(receipts):
        _identity(receipts)
        if message_receipts.torn_tail(store, task) or any(
                message_receipts.pending(r) for r in message_receipts.rows(store, task)):
            return meta, "unresolved_delivery"
    return meta, None


def _walk(folder):
    files, dirs = {}, {}
    block = None
    stack = [folder]
    while stack:
        here = stack.pop()
        _directory(here)
        dirs[here] = _stamp(here.lstat())
        with os.scandir(here) as entries:
            for entry in entries:
                path = here / entry.name
                st = path.lstat()  # DirEntry can omit Windows link count and inode.
                if entry.name.casefold() in KEEP:
                    block = "pinned"
                if _link(st):
                    block = "linked_entry"
                elif stat.S_ISDIR(st.st_mode):
                    if st.st_dev != dirs[here][0] or os.path.ismount(path):
                        block = "other_volume"
                    else:
                        stack.append(path)
                elif stat.S_ISREG(st.st_mode):
                    files[path] = _stamp(st)
                    if st.st_nlink != 1:
                        block = "multiple_links"
                else:
                    block = "special_or_multiple_links"
    return files, dirs, block


def _plan(store, task, locked=False):
    valid_name(task)
    files, dirs, disposable, series, archives = {}, {}, [], {}, []
    active_roots = []
    meta, blocked = {}, None
    try:
        _directory(store.root.absolute())
        meta, blocked = _guard(store, task, locked)
        for root in roots():
            try:
                _directory(root)
            except FileNotFoundError:
                continue
            base = root / task
            if not _present(base):
                continue
            _directory(base)
            if any(_present(root / key) or _present(root.parent / key) for key in KEEP):
                blocked = "pinned"
            active_roots.append(base)
            entries, folders, problem = _walk(base)
            files.update(entries)
            dirs.update(folders)
            blocked = blocked or problem
            for path in entries:
                rel = path.relative_to(base)
                if (len(rel.parts) >= 2 and rel.parts[0] == "disposable"
                        and path.suffix.lower() in CACHE and not any(p.startswith(".") for p in rel.parts)
                        and not PRESERVE.search(rel.as_posix())):
                    disposable.append(path)
                elif path.name == "times.ndjson":
                    series[path.parent] = []
        if not active_roots:
            blocked = blocked or "no_temp"
        for path in files:
            if path.parent in series and FRAME.fullmatch(path.name):
                series[path.parent].append(path)
        for folder in list(series):
            if all(folder / name in files for name in ARCHIVE):
                archives.append(folder)
            if not series[folder]:
                del series[folder]
        marker = store.path(task, RELEASE)
        release = {}
        if _present(marker):
            _identity(marker)
            if marker.stat().st_size > 4096:
                raise ValueError("invalid release")
            release = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(release, dict):
                raise ValueError("invalid release")
    except (OSError, ValueError, RuntimeError, RecursionError):
        blocked, release = "unsafe_or_incomplete", {}
    newest = max((x[3] / 1e9 for x in (*files.values(), *dirs.values())), default=0)
    if not blocked:
        newest = max(newest, float(meta["finished_epoch"]))
    # A same-size edit with restored mtime must invalidate the preview on Windows too.
    hashes = {}
    if not blocked:
        try:
            for path in disposable:
                _check_path(path, files[path])
                hashes[path] = _hash(path)
                _check_path(path, files[path])
        except (OSError, ValueError):
            blocked = "unsafe_or_incomplete"
    identity = _digest([task, meta.get("generation"), meta.get("finished_epoch"),
                        sorted((str(p), v) for p, v in hashes.items()),
                        sorted((str(p), v) for p, v in files.items()),
                        sorted((str(p), v) for p, v in dirs.items())])
    released = not blocked and release.get("identity") == identity
    opted_in = [f for f in series if any(root / "pack-ready" in f.parents for root in active_roots)]
    if not released:
        series = {f: series[f] for f in opted_in}
    age = time.time() - newest
    disposable_ttl = _hours("AGENT_TEMP_TTL_HOURS", 168)
    pack_ttl = _hours("AGENT_TEMP_PACK_HOURS", 24)
    old_cache = bool(disposable_ttl and age >= disposable_ttl * 3600)
    pack_due = bool(pack_ttl and age >= pack_ttl * 3600)
    summary = dict(task=task, state=meta.get("state", "unknown"), files=len(files),
                   bytes=sum(v[2] for v in files.values()), roots=len(active_roots),
                   distinct_bytes=sum({v[:2]: v[2] for v in files.values()}.values()),
                   newest_epoch=newest, protected=blocked, released=released,
                   disposable_files=len(disposable), disposable_bytes=sum(files[p][2] for p in disposable),
                   cleanup_eligible_bytes=(sum(files[p][2] for p in disposable)
                                           if not blocked and (released or old_cache) else 0),
                   pack_series=len(series), archives=len(archives),
                   cleanup_due=bool(not blocked and disposable and old_cache),
                   pack_due=bool(not blocked and series and pack_due),
                   qa_frames_bytes=sum(si[2] for p, si in files.items() if FRAME.fullmatch(p.name)),
                   pack_input_bytes=sum(files[p][2] for paths in series.values() for p in paths),
                   digest=_digest([identity, blocked, released, old_cache, pack_due]))
    return summary, identity, files, disposable, series, archives, hashes


def inspect_temp(store, task=None):
    """Return no file contents. Never chase a junction or prune old provider logs."""
    skipped = 0
    if task is None:
        tasks = set()
        for root in roots():
            try:
                _directory(root)
                for entry in root.iterdir():
                    try:
                        tasks.add(valid_name(entry.name))
                    except ValueError:
                        skipped += 1
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                skipped += 1
    else:
        tasks = {valid_name(task)}
    rows = sorted((_plan(store, n)[0] for n in sorted(tasks)), key=lambda r: -r["bytes"])
    return dict(tasks=rows, total_bytes=sum(r["bytes"] for r in rows), skipped=skipped,
                incomplete=bool(skipped or any(r["protected"] == "unsafe_or_incomplete" for r in rows)))


@contextlib.contextmanager
def _exclusive(store, task):
    _directory(store.root.absolute())
    # Same acquisition order as delivery and session expiry.
    with contextlib.ExitStack() as stack:
        for ext in (".owner", ".inbox", ".meta"):
            gate = Lock(store.path(task, ext), timeout=0)
            if _present(gate.path):
                raise ValueError("task busy")
            stack.enter_context(gate)
        yield


def _check_path(path, stamp):
    _directory(path.parent)
    if _identity(path) != stamp:
        raise ValueError("file changed since preview")


def _hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _check_fd(fd, digest):
    found = hashlib.sha256()
    for chunk in iter(lambda: os.read(fd, 1024 * 1024), b""):
        found.update(chunk)
    if found.hexdigest() != digest:
        raise ValueError("reviewed bytes changed")


def _remove(path, stamp, digest):
    """Delete an exact inventoried file, never a directory, link or glob."""
    _check_path(path, stamp)
    if os.name == "nt":
        from .temp_windows import remove_file
        remove_file(path, stamp, digest)
    else:
        fd = os.open(path.anchor, os.O_DIRECTORY | os.O_RDONLY)
        try:
            for part in path.parts[1:-1]:
                child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            data_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                if _stamp(os.fstat(data_fd)) != stamp:
                    raise ValueError("changed file")
                _check_fd(data_fd, digest)
                st = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                if not _regular(st) or _stamp(st) != stamp:
                    raise ValueError("changed file")
                os.unlink(path.name, dir_fd=fd)
            finally:
                os.close(data_fd)
        finally:
            os.close(fd)


class RetentionPin(ValueError):
    """An explicit keep marker protects a managed directory."""


def _unpin_guard(path, task, base=None):
    for root in (base,) if base is not None else roots():
        if root / task in path.parents:
            for parent in path.parents:
                if any(_present(parent / key) for key in KEEP):
                    raise RetentionPin("retention pin added")
                if parent == root.parent:
                    return
    raise ValueError("outside managed scratch")


@contextlib.contextmanager
def _hold_archive(path, stamp):
    _check_path(path, stamp)
    if os.name == "nt":
        from .temp_windows import hold_file
        with hold_file(path, stamp):
            yield
    else:
        import fcntl
        with path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if _stamp(os.fstat(stream.fileno())) != stamp:
                raise ValueError("archive replaced")
            yield


def _retire(store, task, files, digests, result, seals=None, base=None):
    paths = list(digests)
    # Do expensive compression without the global launch lock. Serialize only
    # small retirement batches against new task starts and recheck consumers.
    for pos in range(0, len(paths), 64):
        with Lock(store.root / "ownership", timeout=5):
            meta, reason = _guard(store, task, locked=True)
            if reason:
                raise ValueError("task protection changed")
            for path in paths[pos:pos + 64]:
                _unpin_guard(path, task, base)
                if seals and any(_identity(f) != seal for f, seal in seals.items()):
                    raise ValueError("archive or journal changed during retirement")
                _remove(path, files[path], digests[path])
                result["removed"] += 1


def _pack(folder, paths, files, task, store, result, base=None):
    from .temp_frames import pack_series, verify_series
    journal = folder / "times.ndjson"
    _check_path(journal, files[journal])
    for p in paths:
        _check_path(p, files[p])
    packed = pack_series(folder)
    seals = {p: _identity(p) for p in (journal, folder / "frames.tar.zst", folder / "frames.sha256.json")}
    with contextlib.ExitStack() as stack:
        for path, stamp in seals.items():
            stack.enter_context(_hold_archive(path, stamp))
        if seals[journal] != files[journal] or verify_series(folder) != packed:
            raise ValueError("archive changed before retirement")
        for p in paths:
            _check_path(p, files[p])
            if p.name not in packed["files"]:
                raise ValueError("unverified source")
        _retire(store, task, files, {p: packed["files"][p.name] for p in paths}, result, seals, base)


def _run(store, task, action, digest=None, confirm=False):
    valid_name(task)
    if type(confirm) is not bool:
        raise ValueError("confirm must be boolean")
    if confirm and (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("inspect this task before confirming")
    with _exclusive(store, task) if confirm else contextlib.nullcontext():
        row, identity, files, disposable, series, archives, hashes = _plan(store, task, locked=confirm)
        if confirm and digest != row["digest"]:
            raise ValueError("stale plan, inspect this task again")
        reason = row["protected"]
        if not reason and not row["released"] and (
                (action == "cleanup" and not row["cleanup_due"]) or (action == "pack" and not row["pack_due"])):
            reason = "release_required"
        if reason and confirm:
            raise ValueError("preserved: " + reason)
        result = dict(row, action=action, blocked=reason, applied=False, removed=0,
                      restored=0, packed=0, skipped_series=0)
        if not confirm:
            return result
        caller = os.environ.get("AGENT_TASK")
        if caller and caller != task and read_meta(store.path(task, ".meta")).get("parent") != caller:
            raise ValueError("a worker may manage only its own task or its direct children")
        if action == "release":
            atomic_write(store.path(task, RELEASE), json.dumps(dict(identity=identity, at=time.time())))
        elif action == "cleanup":
            try:
                _retire(store, task, files, hashes, result)
            except (OSError, ValueError, RuntimeError) as error:
                result.update(ok=False, first_error=type(error).__name__)
        elif action == "pack":
            for folder, paths in series.items():
                try:
                    _pack(folder, paths, files, task, store, result)
                    result["packed"] += 1
                except (OSError, ValueError, RuntimeError) as error:
                    result["skipped_series"] += 1
                    result["ok"] = False
                    result.setdefault("first_error", type(error).__name__)
        elif action == "restore":
            from .temp_frames import restore_series
            for folder in archives:
                _unpin_guard(folder / "times.ndjson", task)
                result["restored"] += restore_series(folder)
        else:
            raise ValueError("unknown temp operation")
        after = _plan(store, task, locked=True)[0]
        result.update(applied=True, bytes_after=after["bytes"], released=after["released"],
                      bytes_reduced=row["bytes"] - after["bytes"], digest=after["digest"])
        return result


def release_temp(store, task, *, digest, confirm=False):
    return _run(store, task, "release", digest, confirm)


def cleanup_temp(store, task, *, digest=None, confirm=False):
    return _run(store, task, "cleanup", digest, confirm)


def pack_temp(store, task, *, digest=None, confirm=False):
    return _run(store, task, "pack", digest, confirm)


def sweep(store, apply=False, reports=False):
    """Only age-qualified designated caches or explicitly eligible frame collections."""
    info = inspect_temp(store)
    results, failed = [], int(info["incomplete"])
    for row in info["tasks"]:
        if row["protected"]:
            continue
        task = row["task"]
        # A non-compressible capture must not starve an overdue cache.
        # Never reuse the same approval for two mutations of the inventory.
        action = "cleanup" if row["cleanup_due"] else "pack" if row["pack_due"] else None
        if not action:
            continue
        try:
            result = _run(store, task, action, row["digest"], apply)
            results.append(result)
            failed += int(result.get("ok") is False)
        except (ValueError, RuntimeError, OSError) as exc:
            results.append(dict(task=task, error=type(exc).__name__))
            failed += 1
    if reports:
        from .qa_retention import sweep_reports
        for row in sweep_reports(store, apply):
            results.append(row)
            failed += int(row.get("ok") is False)
    return dict(applied=apply, scanned=len(info["tasks"]), bytes=info["total_bytes"], actions=results,
                failed=failed, ok=not failed, bytes_reduced=sum(x.get("bytes_reduced", 0) for x in results))


def command(store, argv):
    if argv == ["mcp"]:
        from .temp_mcp import serve
        return serve(store)
    parser = argparse.ArgumentParser(prog="neoxider temp", allow_abbrev=False)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("inspect", allow_abbrev=False).add_argument("task", nargs="?")
    sweep_args = modes.add_parser("sweep", allow_abbrev=False)
    sweep_args.add_argument("--apply", action="store_true")
    sweep_args.add_argument("--reports", action="store_true")
    for action in ("cleanup", "pack", "release", "restore", "rotate"):
        p = modes.add_parser(action, allow_abbrev=False)
        p.add_argument("task")
        p.add_argument("--digest")
        p.add_argument("--confirm", action="store_true")
    opts = parser.parse_args(argv or ["inspect"])
    if opts.action == "inspect":
        result = inspect_temp(store, opts.task)
    elif opts.action == "rotate":
        from .qa_retention import rotate
        result = rotate(store, opts.task, opts.digest, opts.confirm)
    elif opts.action == "sweep":
        if opts.apply:
            _directory(store.root.absolute())
            with Lock(store.root / ".temp-sweep", timeout=0):
                result = sweep(store, True, opts.reports)
                atomic_write(store.root / ".temp-sweep.json", json.dumps(dict(result, at=time.time())))
        else:
            result = sweep(store, reports=opts.reports)
    else:
        result = _run(store, opts.task, opts.action, opts.digest, opts.confirm)
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return int(result.get("ok") is False)
