"""Opt-in rotation for completed GameView reports. No caller-supplied paths."""
import contextlib
import os
from pathlib import Path
import re
import shutil
import stat
import time

from . import temp_frames as frames, temp_storage as temp
from .state import read_meta, valid_name
from .workspace import ROOT_NAME

REPORT = re.compile(r"(LA-[1-9][0-9]*)-([a-f0-9]{40})\Z")
MEDIA = {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm", ".mov"}
ERRORS = (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError)


def _bases(meta):
    """Only Temp roots and the ignored scratch in the owner's Unity checkout."""
    yield from temp.roots()
    project = Path(meta.get("dir") or "")
    if not project.is_absolute() or ".." in project.parts:
        return
    root = project / ROOT_NAME
    try:
        temp._directory(root)
        temp._directory(project / "Assets")
        temp._directory(project / "ProjectSettings")
        temp._identity(project / "ProjectSettings" / "ProjectVersion.txt")
        marker = root / ".gitignore"
        if temp._identity(marker)[2] <= 16 and marker.read_bytes().strip() == b"*":
            yield root / "scratch"
    except FileNotFoundError:
        return


def _entry(path, base):
    """An existing report image may be a read-only hardlinked copy."""
    if not isinstance(path, str) or not path or "\\" in path or ":" in path or any(
            part.endswith((" ", ".")) for part in path.split("/")):
        raise ValueError("invalid capture path")
    name = Path(path)
    if name.anchor or ".." in name.parts or name.suffix.lower() not in MEDIA:
        raise ValueError("invalid capture path")
    image = base / name
    temp._directory(image.parent)
    st = image.lstat()
    if not stat.S_ISREG(st.st_mode) or temp._link(st) or not st.st_size:
        raise ValueError("missing capture")
    return image, temp._stamp(st)


def _coverage(raw, revision):
    """Require the complete state × GameView profile matrix, including any cutout set."""
    refs, coverage, clocks = {}, set(), []
    dirs = [raw / "paired"] if temp._present(raw / "paired") else [raw]
    if temp._present(raw / "cutout"):
        dirs.append(raw / "cutout")
    for folder in dirs:
        temp._directory(folder)
        path = folder / "gameview-review.json"
        identity = temp._identity(path)
        if identity[2] > 32 * 1024 * 1024:
            raise ValueError("oversized manifest")
        with frames._read(path) as stream:
            report = frames._json(stream.read().decode("utf-8-sig"))
        if (not isinstance(report, dict) or report.get("revision") != revision
                or not isinstance(report.get("profiles"), dict)
                or not isinstance(report.get("states"), list)
                or not isinstance(report.get("captures"), list)):
            raise ValueError("invalid revision")
        states = {state["id"] for state in report["states"]}
        profiles = {key for key in report["profiles"] if isinstance(key, str) and key.startswith("gameview")}
        if (not states or not profiles or len(states) != len(report["states"])
                or len(states) * len(profiles) != len(report["captures"])):
            raise ValueError("incomplete coverage")
        seen = set()
        for row in report["captures"]:
            if (row["revision"] != revision or row["target"] != "gameview"
                    or row["state"] not in states or row["profile"] not in profiles):
                raise ValueError("mismatched capture")
            image, stamp = _entry(row["image"], folder)
            refs[image] = stamp
            seen.add((row["state"], row["profile"]))
            coverage.add((folder.name, row["state"], row["profile"], row.get("locale")))
        if len(seen) != len(report["captures"]):
            raise ValueError("duplicate capture")
        refs[path] = identity
        clocks.append(identity[3])
    return max(clocks), coverage, refs


def _task_roots(meta, name):
    for base in dict.fromkeys(_bases(meta)):
        try:
            temp._directory(base / name)
        except FileNotFoundError:
            continue
        yield base / name


def _reports(task_dir):
    for folder in task_dir.iterdir():
        match = REPORT.fullmatch(folder.name)
        if not match:
            continue
        raw = folder / "raw"
        try:
            temp._directory(raw)
            clock, coverage, refs = _coverage(raw, match[2])
        except ERRORS:
            continue
        yield match[1], match[2], clock, coverage, refs, raw


def _candidates(store, name, meta):
    """Check siblings across jobs in the same project. Never use another game's submission."""
    project = meta.get("dir")
    if not project or not Path(project).is_absolute():
        return
    for other, record, _ in store.scan(prune_logs=False):
        if (other != name and record.get("dir") == project and record.get("state") == "done"
                and record.get("exit") == "0" and record.get("generation")):
            try:
                for task_dir in _task_roots(record, valid_name(other)):
                    yield from _reports(task_dir)
            except ERRORS:
                continue


def _inventory(folder):
    """Inspect only reserved subtrees. Never follow reparse points, even to another task."""
    pending = [folder]
    while pending:
        parent = pending.pop()
        temp._directory(parent)
        entries = list(parent.iterdir())
        if any(f.name.casefold() in temp.KEEP for f in entries):
            raise temp.RetentionPin("pinned")
        files = []
        device = parent.stat().st_dev
        for f in entries:
            st = f.lstat()
            if temp._link(st) or st.st_dev != device:
                raise ValueError("linked report")
            if stat.S_ISDIR(st.st_mode):
                pending.append(f)
            elif stat.S_ISREG(st.st_mode):
                files.append(f)
            else:
                raise ValueError("unsafe report entry")
        yield parent, files


def _due(folder, finished, stamps):
    hours = temp._hours("AGENT_QA_HOURS", 24)
    if not hours:
        return False
    if shutil.disk_usage(folder).free < temp._hours("AGENT_QA_LOW_GIB", 16) * 2**30:
        hours = min(hours, 2)
    newest = max(finished, folder.stat().st_mtime, max(s[3] / 1e9 for s in stamps))
    return time.time() - newest >= hours * 3600


def _plan(store, task, locked):
    meta, reason = temp._guard(store, task, locked)
    if reason:
        return {}, {}, {}, {}, reason
    files, groups, buffers, refs = {}, {}, {}, {}
    finished = float(meta["finished_epoch"])
    task_dirs = list(_task_roots(meta, task))
    reports = []
    for task_dir in task_dirs:
        temp._unpin_guard(task_dir / "report", task, task_dir.parent)
        reports.extend(_reports(task_dir))
        media = task_dir / "disposable" / "qa-media"
        if not temp._present(media):
            continue
        temp._unpin_guard(media / "frame", task, task_dir.parent)
        for folder, entries in _inventory(media):
            if not entries or any(f.suffix.lower() not in MEDIA or temp.PRESERVE.search(
                    f.relative_to(media).as_posix()) or any(p.startswith(".") for p in f.relative_to(media).parts)
                    for f in entries):
                continue
            stamps = {p: temp._identity(p) for p in entries}
            if _due(folder, finished, stamps.values()):
                files.update(stamps)
                buffers[folder] = (task_dir.parent, {p: temp._hash(p) for p in entries})

    others = reports + list(_candidates(store, task, meta)) if reports else []
    for card, revision, clock, coverage, old_refs, raw in reports:
        newer = [r for r in others if r[0] == card and r[1] != revision and r[2] > clock
                 and r[3] >= coverage and r[2] <= time.time_ns()]
        if not newer:
            continue
        refs.update(old_refs)
        refs.update(max(newer, key=lambda x: x[2])[4])
        base = raw.parents[2]
        temp._unpin_guard(raw / "frame", task, base)
        for folder, entries in _inventory(raw):
            if (folder / frames.LOG not in entries or folder / frames.ARCHIVE in entries
                    or folder / frames.INDEX in entries):
                continue
            try:
                rev, names, _ = frames._log(folder)
                if rev != revision or set(f.name for f in entries) != set(names) | {frames.LOG}:
                    continue
                stamps = {f: temp._identity(f) for f in entries}
            except ERRORS:
                continue  # Incomplete series or a hardlinked frame. Never retire it.
            if _due(folder, finished, stamps.values()):
                files.update(stamps)
                groups[folder] = (base, [folder / n for n in names])
    return files, groups, buffers, refs, None


def _run(store, task, digest=None, confirm=False):
    """No mutation without both an exact plan and the normal task locks."""
    valid_name(task)
    temp._directory(store.root.absolute())
    if type(confirm) is not bool:
        raise ValueError("confirm must be boolean")
    with temp._exclusive(store, task) if confirm else contextlib.nullcontext():
        caller = os.environ.get("AGENT_TASK")
        meta = read_meta(store.path(task, ".meta"))
        if confirm and caller and task != caller and meta.get("parent") != caller:
            raise ValueError("a worker may manage only its task or a direct child")
        files, groups, buffers, refs, reason = _plan(store, task, confirm)
        key = temp._digest([task, meta.get("generation"), meta.get("finished_epoch"), reason,
                            sorted((str(p), v) for p, v in files.items()),
                            sorted((str(p), v) for p, v in refs.items()),
                            sorted((str(p), h) for _, hashes in buffers.values() for p, h in hashes.items())])
        size = sum(files[p][2] for _, paths in (*groups.values(), *buffers.values()) for p in paths)
        result = dict(task=task, action="rotate", blocked=reason, digest=key, applied=False,
                      eligible_bytes=size, pack_series=len(groups), removed=0, packed=0,
                      disposable_media=sum(len(items) for _, items in buffers.values()),
                      bytes_reduced=0, skipped_series=0)
        if not confirm:
            return result
        if reason or not digest or digest != key:
            raise ValueError("protected or stale report plan")
        manifest_refs = {p: v for p, v in refs.items() if p.name == "gameview-review.json"}
        for folder, (base, paths) in groups.items():
            try:
                if any(temp._identity(p) != v for p, v in manifest_refs.items()):
                    raise ValueError("review changed during rotation")
                temp._unpin_guard(folder / frames.LOG, task, base)
                temp._pack(folder, paths, files, task, store, result, base)
                result["packed"] += 1
                saved = sum(files[p][2] for p in paths)
                result["bytes_reduced"] += saved - sum((folder / f).stat().st_size for f in temp.ARCHIVE)
            except ValueError as exc:
                if "no savings" not in str(exc) or "not enough free space" not in str(exc):
                    raise
                result["skipped_series"] += 1
        for base, hashes in buffers.values():
            temp._retire(store, task, files, hashes, result, base=base)
            result["bytes_reduced"] += sum(files[p][2] for p in hashes)
        result["applied"] = True
        return result


def rotate(store, task, digest=None, confirm=False):
    try:
        return _run(store, task, digest, confirm)
    except temp.RetentionPin:
        if confirm:
            raise
        # An intentional hold is a resolved, read-only decision. It has no
        # applicable digest, even if other report trees are already eligible.
        return dict(task=task, action="rotate", blocked="pinned", eligible_bytes=0,
                    applied=False, packed=0, removed=0, bytes_reduced=0, ok=True)
    except ERRORS as exc:
        if confirm:
            raise
        return dict(task=task, action="rotate", blocked="unsafe_or_incomplete", eligible_bytes=0,
                    ok=False, error=type(exc).__name__)


def _has_reports(store):
    """Index by actual worker metadata. Never scan an entire drive or Unity project."""
    for name, meta, _ in store.scan(prune_logs=False):
        if meta.get("state") != "done" or meta.get("exit") != "0":
            continue
        try:
            for task_dir in _task_roots(meta, valid_name(name)):
                if any(f.name == "disposable" or REPORT.fullmatch(f.name) for f in task_dir.iterdir()):
                    yield name
                    break
        except ERRORS:
            continue


def sweep_reports(store, apply=False):
    for task in _has_reports(store):
        try:
            row = rotate(store, task)
            if row["eligible_bytes"] and apply:
                row = rotate(store, task, row["digest"], True)
            if row.get("blocked") or row["eligible_bytes"]:
                yield row
        except ERRORS as exc:
            yield dict(task=task, action="rotate", ok=False, error=type(exc).__name__)
