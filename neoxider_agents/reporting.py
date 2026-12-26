"""File deltas and persistent, launcher-visible termination results."""
import json
import hashlib
import fnmatch
import os
import re
import shutil
import stat
import time
import uuid
from datetime import datetime
from pathlib import Path
from .state import Lock, atomic_write, last_output, read_meta, tail

STOP_EXIT = 130
IGNORED_DIRS = frozenset((".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
                          ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", "dist", "build",
                          ".neoxider_agents"))
FALLBACK_IGNORED_DIRS = IGNORED_DIRS | frozenset((
    "Library", "Temp", "obj", "Logs", ".vs", ".idea", ".gradle", ".next", "coverage"))
TEXT_LIMIT = 2 * 1024 * 1024
WALK_FILE_LIMIT = 20000
WALK_BYTE_LIMIT = 512 * 1024 * 1024
SNAPSHOT_SECONDS = 30
BASELINE_TEXT_LIMIT = 16 * 1024 * 1024
SPACE_KINDS = ("baselines", "raw_logs", "activity", "journals", "leftovers")
_LIVE_STATES = frozenset(("running", "idle", "waiting", "orphaned", "queued"))
_SETTLED_STATES = frozenset(("done", "error", "stopped", "limited", "silent", "stalled"))
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z", re.IGNORECASE)
_TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def _valid_sha(value):
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Snapshot(dict):
    """Mapping-compatible snapshot with optional completeness metadata."""
    partial = False
    reason = ""
    not_tracked = 0
    source = "walk"


def _limit(name, default, integer=False):
    try:
        value = float(os.environ.get(name, default))
        if value >= 0 and value < float("inf"):
            return int(value) if integer else value
    except (ValueError, OverflowError):
        pass
    return default


def _git_listed_files(root, timeout=SNAPSHOT_SECONDS):
    if not os.environ.get("GIT_DIR") and not any((parent / ".git").exists() for parent in (root,) + tuple(root.parents)):
        return None
    import subprocess
    from .process import hidden_kwargs
    try:
        proc = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=max(0.001, min(10, timeout)), **hidden_kwargs())
        if proc.returncode == 0:
            return list(dict.fromkeys(os.fsdecode(path) for path in proc.stdout.split(b"\0") if path))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _ownership_patterns(root, owns):
    """Use the same fnmatch language as reported ownership, within this root."""
    def normalize(value):
        value = os.path.normpath(os.path.join(str(root), value)).replace("\\", "/")
        return value.casefold() if os.name == "nt" else value
    return [normalize(pattern.strip().replace("\\", "/"))
            for pattern in (owns or "").split(",") if pattern.strip()]


def _linked_directory(path):
    """Reject directory redirects, not unrelated Windows/cloud reparse tags."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None and is_junction():
        return True
    # Path.is_junction was added after Python 3.8. lstat has exposed this
    # Windows tag since 3.8; inspect the tag instead of rejecting every reparse.
    if os.name != "nt":
        return False
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False  # A removed normal parent is a known deletion, not partial.
    return getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def snapshot(directory, excluded=(), capture=None, previous=None, owns=""):
    """Bounded candidate scan; optional stat reuse is for rebuilding baselines only.

    Delta scans rehash small files so restored timestamps still detect content edits.
    Large files use a size/mtime plus first/last 64 KiB fingerprint.
    """
    result = Snapshot()
    if not directory:
        return result
    deadline = time.monotonic() + _limit("AGENT_BASELINE_BUDGET_SEC", SNAPSHOT_SECONDS)
    size_cap = _limit("AGENT_BASELINE_SIZE_CAP_BYTES", 8 * 1024 * 1024, True)
    root = Path(directory).resolve()
    excluded = tuple(os.path.normcase(str(Path(path).resolve())) for path in excluded)
    patterns = _ownership_patterns(root, owns)

    def normalized(path):
        value = str(path).replace("\\", "/")
        return value.casefold() if os.name == "nt" else value

    def selected(path):
        return not patterns or any(fnmatch.fnmatchcase(normalized(path), pattern) for pattern in patterns)

    prefixes = [pattern[:min((pattern.find(char) for char in "*?[" if char in pattern), default=len(pattern))].rstrip("/")
                for pattern in patterns]

    def descend(path):
        value = normalized(path).rstrip("/") + "/"
        # The prefix may end inside a directory component (src/fe?/*.py).
        # Keep that subtree conservatively; only selected files are hashed.
        return not patterns or any(prefix.startswith(value) or value.startswith(prefix) for prefix in prefixes)

    def ignored(path):
        value = os.path.normcase(str(path))
        return any(value == item or value.startswith(item + os.sep) for item in excluded)

    candidates = _git_listed_files(root, max(0, deadline - time.monotonic()))
    if candidates is not None and patterns:
        scoped = []
        for relative in candidates:
            if time.monotonic() >= deadline:
                result.partial, result.reason, result.not_tracked = True, "wall time budget exhausted", None
                break
            if selected(root / relative):
                scoped.append(relative)
        candidates = scoped
    result.source = "git" if candidates is not None else "walk"
    maximum = _limit("AGENT_BASELINE_MAX_FILES", 200000 if candidates is not None else WALK_FILE_LIMIT, True)
    byte_limit = _limit("AGENT_BASELINE_MAX_BYTES", WALK_BYTE_LIMIT, True)
    safe_parents = {root: True}

    def safe_parent(parent):
        if parent not in safe_parents:
            safe_parents[parent] = not _linked_directory(parent) and safe_parent(parent.parent)
        return safe_parents[parent]

    def walk_error(error):
        result.partial, result.reason, result.not_tracked = True, "directory read failed", None

    def paths():
        if candidates is not None:
            for index, relative in enumerate(candidates):
                if time.monotonic() >= deadline:
                    result.partial, result.reason = True, "wall time budget exhausted"
                    result.not_tracked = None if result.not_tracked is None else len(candidates) - index
                    return
                path = root / relative
                # Reject traversal and linked ancestors (the final symlink itself is safe).
                if Path(relative).is_absolute() or ".." in Path(relative).parts:
                    continue
                if any(part in IGNORED_DIRS for part in Path(relative).parts[:-1]):
                    continue
                try:
                    safe = safe_parent(path.parent)
                except OSError:
                    result.partial, result.reason, result.not_tracked = True, "directory verification failed", None
                    continue
                if not safe:
                    result.partial, result.reason, result.not_tracked = True, "linked ancestor excluded", None
                    continue
                yield path
        else:
            for parent, dirs, files in os.walk(str(root), onerror=walk_error):
                descend_dirs = []
                for name in dirs:
                    if time.monotonic() >= deadline:
                        result.partial, result.reason, result.not_tracked = True, "wall time budget exhausted", None
                        return
                    child = Path(parent) / name
                    if name in FALLBACK_IGNORED_DIRS or ignored(child) or not descend(child):
                        continue
                    try:
                        if _linked_directory(child):
                            result.partial, result.reason, result.not_tracked = True, "linked directory excluded", None
                            continue
                    except OSError:
                        result.partial, result.reason, result.not_tracked = True, "directory verification failed", None
                        continue
                    descend_dirs.append(name)
                dirs[:] = descend_dirs
                if time.monotonic() >= deadline:
                    result.partial, result.reason, result.not_tracked = True, "wall time budget exhausted", None
                    return
                for name in files:
                    if time.monotonic() >= deadline:
                        result.partial, result.reason, result.not_tracked = True, "wall time budget exhausted", None
                        return
                    path = Path(parent) / name
                    if selected(path):
                        yield path

    seen = 0
    total = 0
    for path in paths():
        name = path.name
        if name.startswith("PROGRESS.") and name.endswith(".md") or name.startswith(".agent") or ignored(path):
            continue
        if seen >= maximum or time.monotonic() >= deadline:
            result.partial = True
            result.reason = "file limit exhausted" if seen >= maximum else "wall time budget exhausted"
            result.not_tracked = max(0, len(candidates) - seen) if candidates is not None and result.not_tracked is not None else None
            break
        seen += 1
        try:
            info = path.lstat()
            if candidates is None:
                total += info.st_size
                if total > byte_limit:
                    result.partial, result.reason, result.not_tracked = True, "byte limit exhausted", None
                    break
            key = path.relative_to(root).as_posix()
            old = (previous or {}).get(key)
            if (stat.S_ISREG(info.st_mode) and isinstance(old, dict) and old.get("type") == "file"
                    and (old.get("size"), old.get("mtime_ns")) == (info.st_size, info.st_mtime_ns)
                    and bool(old.get("fingerprint")) == (info.st_size > size_cap)):
                result[key] = dict(old)
                continue
            if stat.S_ISLNK(info.st_mode):
                data = os.readlink(str(path)).encode("utf-8", "surrogateescape")
                digest = hashlib.sha256(data).hexdigest()
                entry = dict(sha256=digest, size=len(data), mtime_ns=info.st_mtime_ns, type="symlink")
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                data = bytearray() if capture is not None and info.st_size <= min(TEXT_LIMIT, size_cap) else None
                with path.open("rb") as source:
                    if info.st_size > size_cap:
                        digest.update(("%s:%s:" % (info.st_size, info.st_mtime_ns)).encode("ascii"))
                        digest.update(source.read(65536))
                        source.seek(max(0, info.st_size - 65536))
                        digest.update(source.read(65536))
                    else:
                        for block in iter(lambda: source.read(65536), b""):
                            if time.monotonic() >= deadline:
                                result.partial, result.reason = True, "wall time budget exhausted"
                                result.not_tracked = max(0, len(candidates) - len(result)) if candidates is not None else None
                                return result
                            digest.update(block)
                            if data is not None:
                                if len(data) + len(block) <= TEXT_LIMIT:
                                    data.extend(block)
                                else:
                                    data = None  # A file may grow after lstat.
                entry = dict(sha256=digest.hexdigest(), size=info.st_size, mtime_ns=info.st_mtime_ns, type="file")
                if info.st_size > size_cap:
                    entry["fingerprint"] = True
                if data is not None:
                    capture(entry, bytes(data))
            else:
                continue
            result[key] = entry
        except OSError:
            # Missing files are deletions; unreadable files leave an incomplete view.
            if path.exists():
                result.partial, result.reason, result.not_tracked = True, "file read failed", None
    return result


def _git_status(directory, timeout=10):
    """Git is sampled once at task start; dashboard polling never spawns it."""
    root = Path(directory).resolve()
    if timeout <= 0:
        return None
    if not os.environ.get("GIT_DIR") and not any((parent / ".git").exists() for parent in (root,) + tuple(root.parents)):
        return None
    import subprocess
    from .process import hidden_kwargs
    try:
        proc = subprocess.run(["git", "--no-optional-locks", "-C", str(directory), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(10, timeout), **hidden_kwargs())
        return proc.stdout.decode("utf-8", "replace").split("\0")[:-1] if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _blobstore_dir(store):
    return Path(store.root) / "blobstore"


def _blob_path(store, sha):
    return _blobstore_dir(store) / sha[:2].lower() / sha.lower()


def baseline_blob_path(store, sha):
    """Shared content-addressed blob path for a baseline sha (S2)."""
    return _blob_path(store, sha)


def _store_blob(store, sha, data):
    dest = _blob_path(store, sha)
    if dest.is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with dest.open("xb") as stream:
            stream.write(data)  # No fsync: shared store, GC can rebuild refs.
    except FileExistsError:
        pass
    return dest


def _entry_blob_sha(entry):
    if isinstance(entry, dict):
        for key in ("blob", "content"):
            value = entry.get(key)
            if _valid_sha(value):
                return value.lower()
    return None


def _read_blob_bytes(store, entry):
    sha = entry if _valid_sha(entry) else _entry_blob_sha(entry)
    name = entry.get("content") if isinstance(entry, dict) else None
    if sha:
        path = _blob_path(store, sha)
        try:
            if path.is_file():
                return path.read_bytes()
        except OSError:
            return None
    try:
        task = entry.get("_task") if isinstance(entry, dict) else None
    except AttributeError:
        task = None
    if name and task:
        safe = Path(str(name)).name
        try:
            return (_task_path(store, task, ".baseline.files") / safe).read_bytes()
        except (OSError, ValueError):
            return None
    return None


def _baseline_blob_refs(baseline):
    refs = set()
    files = baseline.get("files") if isinstance(baseline, dict) else None
    if isinstance(files, dict):
        for entry in files.values():
            sha = _entry_blob_sha(entry)
            if sha:
                refs.add(sha)
    return refs


def _clear_meta_key(store, name, key):
    """Physically drop one meta key (B4 legacy changed_names) under the meta lock."""
    try:
        meta_path = _task_path(store, name, ".meta")
        with Lock(meta_path):
            data = read_meta(meta_path)
            if key not in data:
                return
            data.pop(key, None)
            atomic_write(meta_path, "".join("%s=%s\n" % item for item in data.items()))
    except Exception:
        try:
            store.update(name, **{key: ""})
        except Exception:
            pass


def _run_git(directory, args, env=None, timeout=10):
    import subprocess
    if timeout <= 0:
        return None
    from .process import hidden_kwargs
    try:
        proc = subprocess.run(["git", "-C", str(directory)] + list(args),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=max(0.001, min(10, timeout)), env=env, **hidden_kwargs())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc if proc.returncode == 0 else None


def _git_env(index_path):
    env = dict(os.environ)
    env["GIT_INDEX_FILE"] = str(index_path)
    return env


def _scratch_index(store, tag):
    folder = Path(store.root) / "scratch" / ("%s-%s" % (tag, uuid.uuid4().hex))
    folder.mkdir(parents=True, exist_ok=True)
    return folder, folder / "index"


def _remove_scratch(folder):
    try:
        shutil.rmtree(str(folder), ignore_errors=True)
    except OSError:
        pass


def _git_baseline_tree(store, name, directory, started):
    """Temp-index write-tree of the working tree; None when not a usable repo."""
    budget = _limit("AGENT_BASELINE_BUDGET_SEC", SNAPSHOT_SECONDS)

    def remaining():
        return budget - (time.monotonic() - started)

    top = _run_git(directory, ["rev-parse", "--show-toplevel"], timeout=min(10, remaining()))
    if top is None:
        return None
    try:
        toplevel = Path(os.fsdecode(top.stdout).strip()).resolve()
    except (OSError, ValueError):
        return None
    if not toplevel.is_dir():
        return None
    head_proc = _run_git(directory, ["rev-parse", "HEAD"], timeout=min(10, remaining()))
    head = os.fsdecode(head_proc.stdout).strip() if head_proc is not None else ""
    folder, index = _scratch_index(store, "baseline-%s" % name)
    try:
        env = _git_env(index)
        if head:
            if _run_git(directory, ["read-tree", head], env=env, timeout=min(10, remaining())) is None:
                return None
        if _run_git(directory, ["add", "-A", "--", "."], env=env, timeout=min(10, remaining())) is None:
            return None
        proc = _run_git(directory, ["write-tree"], env=env, timeout=min(10, remaining()))
        if proc is None:
            return None
        tree = os.fsdecode(proc.stdout).strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", tree):
            return None
        return dict(git_tree=tree, git_head=head, head=head, toplevel=toplevel.as_posix())
    finally:
        _remove_scratch(folder)


def _parse_name_status(data):
    tokens = [item for item in os.fsdecode(data).split("\0") if item != ""]
    result, index = [], 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if not status:
            continue
        code = status[0]
        if code in "RC" and index + 1 < len(tokens):
            result.append(("D", tokens[index]))
            result.append(("A", tokens[index + 1]))
            index += 2
        elif index < len(tokens):
            result.append((code, tokens[index]))
            index += 1
    return result


def _parse_numstat(data):
    tokens = os.fsdecode(data).split("\0")
    result, index = {}, 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        parts = token.split("\t")
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], parts[2]
        if path == "" and index + 1 < len(tokens):  # Rename/copy in -z form.
            result[tokens[index]] = (added, deleted)
            result[tokens[index + 1]] = (added, deleted)
            index += 2
        else:
            result[path] = (added, deleted)
    return result


def _hash_current_file(path):
    try:
        info = path.lstat()
    except OSError:
        return None
    digest = hashlib.sha256()
    try:
        if stat.S_ISLNK(info.st_mode):
            digest.update(os.readlink(str(path)).encode("utf-8", "surrogateescape"))
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as source:
                for block in iter(lambda: source.read(65536), b""):
                    digest.update(block)
        else:
            return None
    except OSError:
        return None
    return digest.hexdigest()


def _filter_owned(directory, paths, owns):
    patterns = [pattern.strip().replace("\\", "/") for pattern in (owns or "").split(",") if pattern.strip()]
    if not patterns:
        return sorted(paths)
    root = str(Path(directory).resolve())

    def normalize(value, absolute=False):
        candidate = value if absolute else os.path.join(root, value)
        out = os.path.normpath(candidate).replace("\\", "/")
        return out.casefold() if os.name == "nt" else out

    def _is_absolute(pattern):
        return bool(re.match(r"(?:[A-Za-z]:)?[/\\]", pattern)) or pattern.startswith(str(Path(root)).replace("\\", "/"))

    normalized = [normalize(pattern, absolute=_is_absolute(pattern)) for pattern in patterns]
    return sorted(path for path in paths
                  if any(fnmatch.fnmatchcase(normalize(path), pattern) for pattern in normalized))


def _git_delta(store, name, directory, baseline, detailed=True, timeout=10):
    """Delta against the recorded git tree via a temp index; None when unavailable.

    Per-step cap is min(10, timeout); callers pass the remaining baseline
    budget so a slow tree degrades to unknown instead of a fixed 10 s/step.
    (Scratch-index seeding by copying the repo index was skipped: opt-in only.)
    """
    step_timeout = max(0.001, min(10, float(timeout or 10)))
    tree = baseline.get("git_tree")
    if not tree or not directory:
        return None
    root = Path(directory).resolve()
    top_proc = _run_git(root, ["rev-parse", "--show-toplevel"], timeout=step_timeout)
    if top_proc is None:
        return None
    try:
        toplevel = Path(os.fsdecode(top_proc.stdout).strip()).resolve()
        prefix = root.relative_to(toplevel).as_posix()
    except (OSError, ValueError):
        return None
    if prefix == ".":
        prefix = ""
    folder, index = _scratch_index(store, "delta-%s" % name)
    try:
        env = _git_env(index)
        if _run_git(root, ["read-tree", str(tree)], env=env, timeout=step_timeout) is None:
            return None
        if _run_git(root, ["add", "-A", "--", "."], env=env, timeout=step_timeout) is None:
            return None
        proc = _run_git(root, ["diff", "--cached", "--name-status", "-z", str(tree), "--"],
                        env=env, timeout=step_timeout)
        if proc is None:
            return None
        statuses = _parse_name_status(proc.stdout)
        numstat = {}
        if detailed:
            nproc = _run_git(root, ["diff", "--cached", "--numstat", "-z", str(tree), "--"],
                             env=env, timeout=step_timeout)
            if nproc is None:
                return None
            numstat = _parse_numstat(nproc.stdout)
        store_root = Path(store.root).resolve()
        try:
            store_rel = store_root.relative_to(root).as_posix() if root != store_root else ""
        except ValueError:
            store_rel = ""
        owns = baseline.get("owns", "")

        def task_relative(repo_path):
            repo_path = repo_path.replace("\\", "/")
            if prefix:
                if repo_path == prefix:
                    return ""
                if not repo_path.startswith(prefix + "/"):
                    return None
                return repo_path[len(prefix) + 1:]
            return repo_path

        def allowed(rel):
            if not rel:
                return False
            parts = Path(rel).parts
            if any(part in IGNORED_DIRS for part in parts[:-1]):
                return False
            if rel.startswith(".agent") or (parts[0].startswith("PROGRESS.") and rel.endswith(".md")):
                return False
            if store_rel and (rel == store_rel or rel.startswith(store_rel + "/")):
                return False
            return True

        by_path = {}
        for code, repo_path in statuses:
            rel = task_relative(repo_path)
            if rel is None or not allowed(rel):
                continue
            status = "added" if code == "A" else "deleted" if code == "D" else "modified"
            by_path[rel] = status
        result = []
        for rel in _filter_owned(root, sorted(by_path), owns):
            entry = dict(path=rel, status=by_path[rel], insertions=None, deletions=None,
                         binary=False, after_sha256=None)
            if detailed:
                added, deleted = numstat.get(rel if not prefix else prefix + "/" + rel, (None, None))
                if added is None and prefix:
                    added, deleted = numstat.get(rel, (None, None))
                if added == "-" or deleted == "-":
                    entry["binary"] = True
                elif added is not None and deleted is not None:
                    try:
                        entry["insertions"], entry["deletions"] = int(added), int(deleted)
                    except ValueError:
                        entry["binary"] = True
                else:
                    entry["binary"] = True
                if entry["status"] != "deleted":
                    entry["after_sha256"] = _hash_current_file(root / rel)
            result.append(entry)
        return result
    finally:
        _remove_scratch(folder)


def _remove_legacy_baseline_folder(store, name):
    folder = _task_path(store, name, ".baseline.files")
    try:
        if folder.is_symlink():
            folder.unlink()
        elif folder.is_dir():
            shutil.rmtree(str(folder), ignore_errors=False)
    except OSError:
        pass


def _task_path(store, name, suffix):
    path = getattr(store, "path", None)
    if callable(path):
        try:
            return Path(path(name, suffix))
        except Exception:
            pass
    return Path(store.root) / (str(name) + suffix)


def begin_snapshot(store, name, directory, force=False):
    """One task baseline survives send/restart; a new run must pass force=True.

    Default (all directories): per-file sha/size/mtime manifest plus a
    shared content-addressed blob store; .baseline.files holds hardlinks
    to those blobs for legacy readers, so no second physical copy exists.
    Opt-in AGENT_GIT_TREE_BASELINE=1: HEAD + temp-index write-tree, zero
    blob copies, no .baseline.files (existing git-tree baselines remain
    readable by the delta paths below).
    """
    baseline = store.path(name, ".baseline.json")
    started = time.monotonic()
    if baseline.is_file() and not force:
        return
    previous = read_baseline(store, name)
    owns = store.read(name).get("owns", "")
    if (previous.get("directory") != Path(directory).resolve().as_posix()
            or previous.get("owns", "") != owns):
        previous = {}
    folder = store.path(name, ".baseline.files")
    if folder.exists() or folder.is_symlink():
        try:
            inside = Path(store.root).resolve() in folder.resolve().parents
        except OSError:
            inside = False
        if not inside:
            raise ValueError("baseline path leaves the task state directory; remove the linked baseline folder before running")
    if force:
        try:
            store.path(name, ".changes.json").unlink()
        except OSError:
            pass
    git_info = None
    if os.environ.get("AGENT_GIT_TREE_BASELINE", "").strip().lower() in ("1", "true", "yes", "on"):
        try:
            git_info = _git_baseline_tree(store, name, directory, started)
        except Exception:
            git_info = None
    if git_info:
        _remove_legacy_baseline_folder(store, name)
        data = dict(version=3, directory=Path(directory).resolve().as_posix(), created_epoch=time.time(),
                    git_status=_git_status(directory, max(0, _limit("AGENT_BASELINE_BUDGET_SEC", SNAPSHOT_SECONDS) - (time.monotonic() - started))),
                    files={}, git_tree=git_info["git_tree"], git_head=git_info["git_head"], head=git_info["head"],
                    partial=False, reason="", not_tracked=0, source="git-tree", owns=owns)
        atomic_write(baseline, json.dumps(data, ensure_ascii=False))
        store.update(name, delta_known=1, baseline_partial=0, baseline_warning=partial_warning(data), delta_pending=0)
        return
    retained = {entry["content"]: entry.get("size", 0) for entry in previous.get("files", {}).values()
                if isinstance(entry, dict) and entry.get("content")}
    remaining = [max(0, BASELINE_TEXT_LIMIT - sum(retained.values()))]

    def capture(entry, data):
        if b"\0" in data:
            return
        try:
            data.decode("utf-8")
        except UnicodeError:
            return
        blob = entry["sha256"]
        if not _valid_sha(blob):
            return
        dest = _blob_path(store, blob)
        if dest.is_file():
            entry["content"] = entry["blob"] = blob.lower()
            return
        if len(data) > remaining[0]:
            return
        _store_blob(store, blob, data)
        remaining[0] -= len(data)
        entry["content"] = entry["blob"] = blob.lower()

    files = snapshot(directory, (store.root,), capture, previous=previous.get("files"), owns=owns)
    # Migrate wanted legacy-only blobs (pre-blobstore baselines) before the
    # per-task folder is rebuilt as a hardlink view of the shared store.
    wanted = {_entry_blob_sha(entry) for entry in files.values()} - {None}
    if folder.is_dir() and not folder.is_symlink():
        for sha in wanted:
            dest = _blob_path(store, sha)
            legacy = folder / sha
            if not dest.is_file() and legacy.is_file():
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dest.with_name(sha + ".tmp." + uuid.uuid4().hex)
                    shutil.copyfile(str(legacy), str(tmp))
                    os.replace(str(tmp), str(dest))
                except OSError:
                    pass
    data = dict(version=3, directory=Path(directory).resolve().as_posix(), created_epoch=time.time(),
                git_status=_git_status(directory, max(0, _limit("AGENT_BASELINE_BUDGET_SEC", SNAPSHOT_SECONDS) - (time.monotonic() - started))), files=files,
                partial=files.partial, reason=files.reason, not_tracked=files.not_tracked, source=files.source,
                owns=owns)
    atomic_write(baseline, json.dumps(data, ensure_ascii=False))
    if wanted:
        _remove_legacy_baseline_folder(store, name)
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            for sha in sorted(wanted):
                src = _blob_path(store, sha)
                if not src.is_file():
                    continue
                dst = folder / sha
                try:
                    os.link(str(src), str(dst))
                except OSError:
                    try:
                        shutil.copyfile(str(src), str(dst))
                    except OSError:
                        pass
        except OSError:
            pass
    else:
        _remove_legacy_baseline_folder(store, name)
    store.update(name, delta_known=1, baseline_partial=int(bool(files.partial)),
                 baseline_warning=partial_warning(data), delta_pending=0)


def read_baseline(store, name):
    try:
        data = json.loads(store.path(name, ".baseline.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return data
    except (OSError, ValueError):
        return {}


def _different(initial, current):
    if isinstance(initial, list):  # Phase 2A baselines remain readable.
        return initial != ([current["size"], current["mtime_ns"]] if current else None)
    if not initial or not current:
        return initial != current
    return (initial.get("sha256"), initial.get("type"), bool(initial.get("fingerprint"))) != (current.get("sha256"), current.get("type"), bool(current.get("fingerprint")))


def partial_warning(baseline, current=None):
    parts = []
    if baseline.get("partial"):
        count = baseline.get("not_tracked")
        parts.append("baseline partial: %s files not tracked (%s)" %
                     (count if count is not None else "unknown number of", baseline.get("reason", "budget exhausted")))
    if current is not None and getattr(current, "partial", False):
        parts.append("current snapshot partial: changes may be incomplete (%s)" % current.reason)
    return "; ".join(parts)


def _delta_keys(baseline, initial, current):
    # Unseen start files cannot safely be called created. Unseen current files
    # cannot safely be called deleted. Incomplete scans only compare known pairs.
    keys = set(initial) & set(current)
    if not baseline.get("partial"):
        keys.update(set(current) - set(initial))
    if not getattr(current, "partial", False):
        keys.update(set(initial) - set(current))
    return keys


def _warn_partial(store, name, baseline, current):
    warning = partial_warning(baseline, current)
    store.update(name, baseline_warning=warning)
    if warning:
        import sys
        print("[neoxider] " + warning, file=sys.stderr)


def owned_paths(store, name, directory, paths):
    """A declared ownership scope excludes other workers' disjoint workspace edits."""
    owns = store.read(name).get("owns", "")
    return _filter_owned(directory, paths, owns)


def _read_frozen_changes(store, name):
    """Detailed entries from .changes.json (legacy list or B4 names/changes dict)."""
    try:
        saved = json.loads(store.path(name, ".changes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(saved, list):
        return saved
    if isinstance(saved, dict):
        if saved.get("unknown"):
            return None  # Unknown delta: never served as a frozen empty list.
        changes = saved.get("changes")
        if isinstance(changes, list):
            return changes
        names = saved.get("names")
        if isinstance(names, list):
            return [dict(path=str(path), status="modified", insertions=None, deletions=None,
                         binary=False, after_sha256=None) for path in names]
    return None


def _changes_names(store, name, meta=None):
    """Changed paths for display: .changes.json first, legacy meta as fallback."""
    try:
        saved = json.loads(store.path(name, ".changes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = None
    if isinstance(saved, dict) and isinstance(saved.get("names"), list):
        return [str(path) for path in saved["names"]]
    if isinstance(saved, list):
        return [entry["path"] for entry in saved if isinstance(entry, dict) and entry.get("path")]
    if isinstance(saved, dict) and isinstance(saved.get("changes"), list):
        return [entry["path"] for entry in saved["changes"] if isinstance(entry, dict) and entry.get("path")]
    meta = meta or {}
    legacy = meta.get("changed_names", "")
    return [path for path in str(legacy).split(" | ") if path]


def _freeze_changes(store, name, result):
    """B4: names live in .changes.json; meta keeps only the changed count."""
    names = [entry["path"] for entry in result]
    payload = {"names": names, "changes": result}
    atomic_write(store.path(name, ".changes.json"), json.dumps(payload, ensure_ascii=False))
    store.update(name, files=len(result), changed_count=len(result), delta_pending=0, delta_known=1)
    _clear_meta_key(store, name, "changed_names")


# N3(a) unknown-delta shape: .changes.json {"unknown": true, "names": null,
# "changes": null}; meta files="unknown", changed_count="unknown",
# delta_known=0, delta_pending=0. Never frozen as an empty/zero delta.
UNKNOWN_CHANGES = {"unknown": True, "names": None, "changes": None}


def _changes_unknown(store, name):
    try:
        saved = json.loads(store.path(name, ".changes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(saved, dict) and bool(saved.get("unknown"))


def _write_unknown_changes(store, name):
    atomic_write(store.path(name, ".changes.json"), json.dumps(UNKNOWN_CHANGES, ensure_ascii=False))


def _freeze_unknown(store, name):
    _write_unknown_changes(store, name)
    store.update(name, files="unknown", changed_count="unknown", delta_known=0, delta_pending=0)
    _clear_meta_key(store, name, "changed_names")


def _git_partial_current():
    current = Snapshot()
    current.partial, current.reason, current.not_tracked = True, "git delta unavailable", None
    return current


def changed_files(store, name, directory, scope=True):
    baseline = read_baseline(store, name)
    if not baseline:
        return []
    if baseline.get("git_tree"):
        detailed = _git_delta(store, name, directory, baseline, detailed=False,
                              timeout=_limit("AGENT_BASELINE_BUDGET_SEC", SNAPSHOT_SECONDS))
        if detailed is None:
            _warn_partial(store, name, baseline, _git_partial_current())
            return []
        _warn_partial(store, name, baseline, Snapshot())
        names = [entry["path"] for entry in detailed]
        return names if scope else names
    initial = baseline.get("files", baseline)
    current = snapshot(directory, (store.root,), owns=baseline.get("owns", "")) if directory and Path(directory).is_dir() else {}
    _warn_partial(store, name, baseline, current)
    names = sorted(key for key in _delta_keys(baseline, initial, current) if _different(initial.get(key), current.get(key)))
    return owned_paths(store, name, directory, names) if scope else names


def file_changes(store, name, directory, freeze=False, frozen=True):
    """Detailed deltas against the task start, with bounded text reads for line counts."""
    import difflib
    if frozen and not freeze:
        saved = _read_frozen_changes(store, name)
        if saved is not None:
            return saved
    baseline = read_baseline(store, name)
    if not baseline:
        return []
    if baseline.get("git_tree"):
        started = time.monotonic()
        remaining = _limit("AGENT_BASELINE_BUDGET_SEC", SNAPSHOT_SECONDS) - (time.monotonic() - started)
        result = _git_delta(store, name, directory, baseline, detailed=True,
                            timeout=max(0.001, remaining))
        if result is None:
            _warn_partial(store, name, baseline, _git_partial_current())
            if freeze:
                try:
                    _freeze_unknown(store, name)  # N3(a): never freeze None as empty.
                except OSError:
                    pass
            return []
        _warn_partial(store, name, baseline, Snapshot())
        if freeze:
            try:
                _freeze_changes(store, name, result)
            except OSError:
                pass
        return result
    initial = baseline.get("files", baseline)
    current = snapshot(directory, (store.root,), owns=baseline.get("owns", "")) if directory and Path(directory).is_dir() else {}
    _warn_partial(store, name, baseline, current)
    result = []
    for key in owned_paths(store, name, directory, _delta_keys(baseline, initial, current)):
        before, after = initial.get(key), current.get(key)
        if not _different(before, after):
            continue
        entry = dict(path=key, status="added" if before is None else "deleted" if after is None else "modified",
                     insertions=None, deletions=None, binary=False, after_sha256=after.get("sha256") if after else None)
        old_text, new_text = "" if before is None else None, "" if after is None else None
        try:
            if isinstance(before, dict) and before.get("content"):
                marker = dict(before)
                marker["_task"] = name
                raw_old = _read_blob_bytes(store, marker)
                if raw_old is not None:
                    old_text = raw_old.decode("utf-8")
            if after and after.get("type") == "file" and after.get("size", TEXT_LIMIT + 1) <= TEXT_LIMIT:
                raw = (Path(directory) / key).read_bytes()
                if len(raw) <= TEXT_LIMIT and b"\0" not in raw:
                    new_text = raw.decode("utf-8")
        except (OSError, UnicodeError):
            pass
        if old_text is not None and new_text is not None:
            old_lines, new_lines = old_text.splitlines(keepends=True), new_text.splitlines(keepends=True)
            additions = removals = 0
            for kind, i, j, a, b in difflib.SequenceMatcher(None, old_lines, new_lines).get_opcodes():
                if kind != "equal":
                    removals += j - i
                    additions += b - a
            entry.update(insertions=additions, deletions=removals)
        else:
            entry["binary"] = True
        result.append(entry)
    if freeze:
        try:
            _freeze_changes(store, name, result)
        except OSError:
            pass
    return result


def stop_block(store, name, meta=None):
    data = meta or store.read(name)
    try:
        return store.path(name, ".stop").read_text(encoding="utf-8")
    except OSError:
        return make_stop_block(store, name, data)


def make_stop_block(store, name, data):
    from activity import redact
    from .logs import answer_text
    partial = data.get("partial_result") or answer_text(store, name)[-1200:].strip()
    digest = data.get("last_activity") or tail(store.path(name, ".log"), 4096).strip().splitlines()[-1:] or ["none"]
    if isinstance(digest, list):
        digest = digest[0]
    partial, digest = redact(partial), redact(digest)
    started = data.get("task_started_epoch") or data.get("started_epoch")
    if not started:
        try:
            started = datetime.strptime(data.get("started", ""), "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            started = time.time()
    duration = max(0, time.time() - float(started))
    unknown = _changes_unknown(store, name) or data.get("changed_count") == "unknown" or data.get("files") == "unknown"
    changed = "" if unknown else " | ".join(_changes_names(store, name, data))
    files = data.get("files", "0") if data.get("delta_known") != "0" else "unknown (legacy task; no start snapshot)"
    if unknown:
        files = "unknown (changes unknown; delta unavailable)"
    elif data.get("delta_pending") == "1" or (data.get("state") == "running" and data.get("core_version")):
        files = "pending (use stop, result or diff to compute)"
    if data.get("baseline_warning"):
        files = str(files) + "; " + data["baseline_warning"]
    return ("■ STOPPED task=%s by=%s at %s reason=%s\n"
            "· ran %.1fs · last activity: %s\n"
            "· files changed by this agent (delta since start): %s%s\n"
            "· partial result: %s\n· session=%s\n"
            "· resume: neoxider send %s \"...\" / neoxider restart %s\n"
            "OUTCOME task=%s state=%s exit=%s\n") % (
                name, data.get("stopped_by", "orchestrator"), data.get("stopped_at") or now(),
                redact(data.get("reason") or "launcher stopped"), duration, digest,
                files, " " + changed if changed else "", partial or "(none)",
                store.session(name, data) or "(unavailable)", name, name,
                name, data.get("state", "stopped"), data.get("exit", STOP_EXIT))


def _bounded_changes(store, name, directory):
    """File delta for a stop record, bounded so a slow tree can never delay the terminal state.

    WHY: the stop/failure record is what tells an orchestrator the task ended (for example on a usage
    limit); the delta is advisory, so after AGENT_STOP_SNAPSHOT_SEC it is reported as unknown instead.
    """
    import threading
    box = {}

    def work():
        try:
            box["changes"] = file_changes(store, name, directory, freeze=True)
        except Exception as error:  # advisory data: the stop record must still be written
            box["error"] = error

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    try:
        limit = float(os.environ.get("AGENT_STOP_SNAPSHOT_SEC", "45"))
    except ValueError:
        limit = 45.0
    worker.join(limit if limit > 0 else None)
    if "changes" in box:
        return box["changes"], True
    return [], False


def record_stop(store, name, by="orchestrator", reason="stopped by orchestrator", code=STOP_EXIT,
                state="stopped", partial="", activity=""):
    meta = store.read(name)
    changes, delta_known = _bounded_changes(store, name, meta.get("dir", ""))
    # N3(a): a worker that froze unknown (git delta None) or timed out must
    # not be recorded as zero changes.
    unknown = (not delta_known) or _changes_unknown(store, name)
    names = [] if unknown else [entry["path"] for entry in changes]
    from activity import redact
    from .ux_tracking import record_history
    # Provider error pages can span lines. Keep their redacted diagnosis in
    # the single-line metadata format without masking the original failure.
    reason = " ".join(redact(reason).split())
    has_baseline = store.path(name, ".baseline.json").is_file()
    if unknown:
        fields = dict(state=state, exit=code, reason=reason, stopped_by=by, stopped_at=now(), finished_epoch=time.time(),
                      files="unknown", changed_count="unknown", delta_known=0, delta_pending=0,
                      session=store.session(name, meta))
    else:
        fields = dict(state=state, exit=code, reason=reason, stopped_by=by, stopped_at=now(), finished_epoch=time.time(),
                      files=len(names), changed_count=len(names), delta_known=int(has_baseline), session=store.session(name, meta))
    if not delta_known:
        fields["baseline_warning"] = "file delta not computed in time; use diff to compute it"
    elif unknown:
        fields["baseline_warning"] = "file delta unavailable (changes unknown); use diff to compute it"
    if partial:
        fields["partial_result"] = redact(" ".join(partial[-1200:].split()))
    if activity:
        fields["last_activity"] = redact(" ".join(activity.split()))[:500]
    data = store.update(name, **fields)
    if unknown:
        try:
            _write_unknown_changes(store, name)
        except OSError:
            pass
    _clear_meta_key(store, name, "changed_names")
    data = store.read(name)
    record_history(store, name, "stop", by=by, reason=reason, exit=code, state=state)
    block = make_stop_block(store, name, data)
    atomic_write(store.path(name, ".stop"), block)
    return block


def _iter_tasks(store):
    root = Path(store.root)
    result = []
    try:
        entries = list(os.scandir(str(root)))
    except OSError:
        return result
    for entry in entries:
        if not entry.name.endswith(".meta"):
            continue
        name = entry.name[:-5]
        if not _TASK_RE.fullmatch(name):
            continue
        try:
            if not entry.is_file():
                continue
            result.append((name, read_meta(entry.path), entry.stat().st_mtime))
        except OSError:
            continue
    return sorted(result)


def _task_epoch(meta, mtime):
    for key in ("finished_epoch", "ended_epoch"):
        try:
            if meta.get(key):
                return float(meta[key])
        except (TypeError, ValueError):
            pass
    stopped = meta.get("stopped_at") or meta.get("finished_at") or meta.get("ended_at")
    if stopped:
        try:
            return datetime.strptime(stopped, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            pass
    return mtime


def _has_undelivered(store, name):
    inbox = getattr(store, "inbox", None)
    if callable(inbox):
        try:
            if inbox(name):
                return True
        except Exception:
            pass
    box = _task_path(store, name, ".inbox")
    try:
        return box.is_dir() and any(child.is_file() and child.name.endswith(".msg") for child in box.iterdir())
    except OSError:
        return False


def _eligible_tasks(store, older_than_days=0):
    cutoff_age = max(0.0, float(older_than_days or 0)) * 86400
    eligible, skipped_live = [], 0
    now_epoch = time.time()
    for name, meta, mtime in _iter_tasks(store):
        state = meta.get("state", "")
        if state in _LIVE_STATES:
            skipped_live += 1
            continue
        if state not in _SETTLED_STATES and not state:
            continue
        if state not in _SETTLED_STATES and state in _LIVE_STATES:
            continue
        if now_epoch - _task_epoch(meta, mtime) < cutoff_age:
            continue
        if _has_undelivered(store, name):
            continue
        eligible.append((name, meta))
    return eligible, skipped_live


def _is_leftover_rest(rest):
    if ".tmp." in rest or rest.endswith(".tmp"):
        return True
    if rest.startswith(("md.tmp.", "answer.tmp.")):
        return True
    if rest == "meta.lock.d" or rest.startswith(("meta.lock.d.candidate.", "meta.lock.d.retired.")):
        return True
    if rest == "meta.lock.d.reap":
        return True
    if rest in ("fan.prompt", "reserve"):
        return True
    if re.fullmatch(r"\d+-[0-9a-f]{8,}\..+", rest):
        return True
    if ".torn." in rest and rest.endswith(".bak"):
        return True
    if rest.endswith(".bak") or ".bak." in rest:
        return True
    return False


def _leftover_paths(store, name):
    root = Path(store.root)
    prefix = name + "."
    result = []
    try:
        entries = list(os.scandir(str(root)))
    except OSError:
        return result
    for entry in entries:
        if entry.name.startswith(prefix) and _is_leftover_rest(entry.name[len(prefix):]):
            result.append(Path(entry.path))
    return sorted(result)


def _files_under(path):
    path = Path(path)
    try:
        if path.is_symlink() or path.is_file():
            return [path]
        if path.is_dir():
            found = []
            for parent, _dirs, files in os.walk(str(path)):
                for item in files:
                    found.append(Path(parent) / item)
            return found
    except OSError:
        return []
    return []


def _kind_files(store, name, kind):
    if kind == "baselines":
        result = []
        manifest = _task_path(store, name, ".baseline.json")
        if manifest.is_file():
            result.append(manifest)
        legacy = _task_path(store, name, ".baseline.files")
        if legacy.is_dir() and not legacy.is_symlink():
            result.extend(_files_under(legacy))
        baseline = read_baseline(store, name)
        for sha in sorted(_baseline_blob_refs(baseline)):
            blob = _blob_path(store, sha)
            if blob.is_file():
                result.append(blob)
        return result
    if kind == "raw_logs":
        return [p for p in (_task_path(store, name, ".log"), _task_path(store, name, ".launcher.log")) if p.is_file()]
    if kind == "activity":
        path = _task_path(store, name, ".activity.jsonl")
        return [path] if path.is_file() else []
    if kind == "journals":
        path = _task_path(store, name, ".dialog.jsonl")
        return [path] if path.is_file() else []
    if kind == "leftovers":
        result = []
        for path in _leftover_paths(store, name):
            result.extend(_files_under(path))
        return result
    return []


def _remove_path(path):
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
            return True
        if path.is_dir():
            shutil.rmtree(str(path), ignore_errors=False)
            return True
    except OSError:
        return False
    return False


def _scandir_file_stats(path):
    """(size, (dev, ino)) for every file under path in one scandir walk.

    DirEntry.stat is called once per entry (no Path.stat/resolve per file);
    symlinked dirs are not descended, matching the previous os.walk sizing.
    """
    result = []
    stack = [Path(path)]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(str(current)))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_symlink() and entry.is_dir(follow_symlinks=True):
                    continue  # Symlinked dirs were not descended/counted before.
                elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                    info = entry.stat(follow_symlinks=False)
                    if info.st_ino:
                        key = (info.st_dev, info.st_ino)
                    elif _valid_sha(entry.name):
                        # Windows DirEntry stat reports ino 0; sha-named
                        # hardlink views dedup against blobstore blobs by name.
                        key = ("blob", entry.name.lower())
                    else:
                        key = ("path", entry.path)
                    result.append((info.st_size, key))
            except OSError:
                continue
    return result


def _one_file_stat(path):
    try:
        info = os.stat(str(path))
    except OSError:
        return None
    return (info.st_size, (info.st_dev, info.st_ino))


def _blob_file_stats(store, shas):
    """Stats for wanted blobs via one scandir per shard dir (not per-file stat)."""
    result = []
    by_shard = {}
    for sha in shas:
        by_shard.setdefault(sha[:2], set()).add(sha)
    blob_root = _blobstore_dir(store)
    for prefix, wanted in by_shard.items():
        shard = blob_root / prefix
        try:
            entries = list(os.scandir(str(shard)))
        except OSError:
            continue
        for entry in entries:
            if entry.name not in wanted:
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    key = (info.st_dev, info.st_ino) if info.st_ino else ("blob", entry.name.lower())
                    result.append((info.st_size, key))
            except OSError:
                continue
    return result


def space_report(store, older_than_days=0):
    """Size reclaimable files of settled tasks, by kind (never live/inbox tasks).

    Directory kinds are aggregated with single os.scandir walks summing
    DirEntry stats; numbers match the previous per-file stat sizing.
    """
    eligible, _skipped = _eligible_tasks(store, older_than_days)
    kinds = {kind: {"files": 0, "bytes": 0} for kind in SPACE_KINDS}
    seen = set()

    def add(kind, stats):
        for size, key in stats:
            if key in seen:
                continue
            seen.add(key)
            kinds[kind]["files"] += 1
            kinds[kind]["bytes"] += size

    blob_refs = set()
    for name, _meta in eligible:
        manifest = _one_file_stat(_task_path(store, name, ".baseline.json"))
        if manifest:
            add("baselines", [manifest])
        legacy = _task_path(store, name, ".baseline.files")
        try:
            is_dir = legacy.is_dir() and not legacy.is_symlink()
        except OSError:
            is_dir = False
        if is_dir:
            add("baselines", _scandir_file_stats(legacy))
        blob_refs.update(_baseline_blob_refs(read_baseline(store, name)))
        for kind, suffixes in (("raw_logs", (".log", ".launcher.log")),
                               ("activity", (".activity.jsonl",)),
                               ("journals", (".dialog.jsonl",))):
            add(kind, [stat for stat in (_one_file_stat(_task_path(store, name, suffix)) for suffix in suffixes) if stat])
        leftover_stats = []
        for path in _leftover_paths(store, name):
            if path.is_dir() and not path.is_symlink():
                leftover_stats.extend(_scandir_file_stats(path))
            else:
                one = _one_file_stat(path)
                if one:
                    leftover_stats.append(one)
        add("leftovers", leftover_stats)
    add("baselines", _blob_file_stats(store, blob_refs))
    return {"kinds": kinds, "tasks": [name for name, _ in eligible],
            "total_bytes": sum(item["bytes"] for item in kinds.values())}


def _all_blob_refs(store):
    """Refs from every manifest + legacy folder names; None when any manifest is unreadable."""
    root = Path(store.root)
    refs = set()
    try:
        entries = list(os.scandir(str(root)))
    except OSError:
        return refs
    for entry in entries:
        if entry.name.endswith(".baseline.json") and _TASK_RE.fullmatch(entry.name[:-len(".baseline.json")] or ""):
            name = entry.name[:-len(".baseline.json")]
            try:
                baseline = json.loads(Path(entry.path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if isinstance(baseline, dict):
                refs.update(_baseline_blob_refs(baseline))
        elif entry.name.endswith(".baseline.files"):
            folder = Path(entry.path)
            if folder.is_dir():
                try:
                    for child in folder.iterdir():
                        if _valid_sha(child.name):
                            refs.add(child.name.lower())
                except OSError:
                    pass
    return refs


def _gc_unreferenced_blobs(store, max_age_days=7, dry=False):
    refs = _all_blob_refs(store)
    if refs is None:
        return {"files": 0, "bytes": 0}
    cutoff = time.time() - max(0.0, float(max_age_days or 0)) * 86400
    folder_root = _blobstore_dir(store)
    files = total = 0
    try:
        shards = list(folder_root.iterdir()) if folder_root.is_dir() else []
    except OSError:
        shards = []
    for shard in shards:
        if not shard.is_dir():
            continue
        try:
            children = list(shard.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name in refs or not _valid_sha(child.name) or not child.is_file():
                continue
            try:
                info = child.stat()
            except OSError:
                continue
            if info.st_mtime > cutoff:
                continue
            files += 1
            total += info.st_size
            if not dry:
                _remove_path(child)
        if not dry:
            try:
                shard.rmdir()
            except OSError:
                pass
    return {"files": files, "bytes": total}


def gc_baselines(store, older_than_days=0, dry=False):
    """Remove old settled baselines; drop unreferenced blobs older than 7 days."""
    eligible, _skipped = _eligible_tasks(store, older_than_days)
    removed, files, total = [], 0, 0
    deleting = set()
    for name, _meta in eligible:
        targets = []
        manifest = _task_path(store, name, ".baseline.json")
        if manifest.is_file():
            targets.append(manifest)
        legacy = _task_path(store, name, ".baseline.files")
        had_legacy = legacy.is_dir() or legacy.is_symlink()
        if had_legacy and not legacy.is_symlink():
            targets.extend(_files_under(legacy))
        if not targets and not had_legacy:
            continue
        seen = set()
        for path in targets:
            try:
                info = path.stat()
                key = (info.st_dev, info.st_ino)
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            files += 1
            total += info.st_size
        deleting.add(name)
        removed.append(name)
        if not dry:
            if manifest.is_file():
                _remove_path(manifest)
            if had_legacy:
                _remove_path(legacy)
    blobs = _gc_unreferenced_blobs(store, max_age_days=7, dry=dry)
    return {"tasks": removed, "baselines_removed": len(deleting), "blobs_removed": blobs["files"],
            "files": files + blobs["files"], "bytes": total + blobs["bytes"],
            "freed": {"files": files + blobs["files"], "bytes": total + blobs["bytes"]}}


def free_space(store, kinds, older_than_days=0, dry=False):
    """Delete chosen kinds for settled tasks only; meta/answer/dialog stay unless chosen."""
    if isinstance(kinds, str):
        kinds = [kinds]
    requested = [kind for kind in (kinds or []) if kind in SPACE_KINDS]
    eligible, skipped_live = _eligible_tasks(store, older_than_days)
    freed = {kind: {"files": 0, "bytes": 0} for kind in SPACE_KINDS}
    deleting_baselines = {name for name, _ in eligible} if "baselines" in requested else set()
    # Dry-run blob estimate: blobs referenced only by baselines being deleted.
    dry_blobs = {"files": 0, "bytes": 0}
    if dry and deleting_baselines:
        refs_by_task = {}
        all_refs = _all_blob_refs(store)
        if all_refs is not None:
            keep = set()
            for name, _meta, _ in _iter_tasks(store):
                if name not in deleting_baselines:
                    keep.update(_baseline_blob_refs(read_baseline(store, name)))
            for name in deleting_baselines:
                refs_by_task[name] = _baseline_blob_refs(read_baseline(store, name))
            doomed = set().union(*refs_by_task.values()) - keep if refs_by_task else set()
            for sha in doomed:
                blob = _blob_path(store, sha)
                try:
                    info = blob.stat()
                except OSError:
                    continue
                dry_blobs["files"] += 1
                dry_blobs["bytes"] += info.st_size
    for name, _meta in eligible:
        for kind in requested:
            if kind == "baselines":
                targets = []
                manifest = _task_path(store, name, ".baseline.json")
                if manifest.is_file():
                    targets.append(manifest)
                legacy = _task_path(store, name, ".baseline.files")
                dirs = []
                if legacy.is_dir() or legacy.is_symlink():
                    dirs.append(legacy)
                    if not legacy.is_symlink():
                        targets.extend(_files_under(legacy))
                seen = set()
                for path in targets:
                    try:
                        info = path.stat()
                        key = (info.st_dev, info.st_ino)
                    except OSError:
                        continue
                    if key in seen:
                        continue
                    seen.add(key)
                    freed[kind]["files"] += 1
                    freed[kind]["bytes"] += info.st_size
                if not dry:
                    if manifest.is_file():
                        _remove_path(manifest)
                    for folder in dirs:
                        _remove_path(folder)
                continue
            paths = _leftover_paths(store, name) if kind == "leftovers" else _kind_files(store, name, kind)
            files = []
            for path in paths:
                files.extend(_files_under(path))
            seen = set()
            for path in files:
                try:
                    info = path.stat()
                    key = (info.st_dev, info.st_ino)
                except OSError:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                freed[kind]["files"] += 1
                freed[kind]["bytes"] += info.st_size
            if not dry:
                for path in paths:
                    _remove_path(path)
        if not dry and "baselines" in requested and name in deleting_baselines:
            pass
    if "baselines" in requested:
        if dry:
            freed["baselines"]["files"] += dry_blobs["files"]
            freed["baselines"]["bytes"] += dry_blobs["bytes"]
        else:
            blobs = _gc_unreferenced_blobs(store, max_age_days=max(0.0, float(older_than_days or 0)), dry=False)
            freed["baselines"]["files"] += blobs["files"]
            freed["baselines"]["bytes"] += blobs["bytes"]
    return {"freed": freed, "skipped_live": skipped_live}


def render_md(store, name):
    data = store.read(name)
    path = store.path(name, ".md")
    temporary = path.with_suffix(".md.tmp.%s" % os.getpid())
    with temporary.open("w", encoding="utf-8", newline="\n") as out:
        out.write("# Subagent task: %s\n\n" % name)
        for key in ("state", "engine", "model", "dir", "session", "exit", "files", "reason"):
            out.write("- **%s:** %s\n" % (key.title(), data.get(key, "")))
        out.write('- **Resume:** `neoxider send %s "..."`\n\n```text\n' % name)
        try:
            with store.path(name, ".answer").open("r", encoding="utf-8", errors="replace") as answer:
                for chunk in iter(lambda: answer.read(65536), ""):
                    out.write(chunk)
        except OSError:
            from .state import output_chunks
            try:
                for chunk in output_chunks(store.path(name, ".log")):
                    out.write(chunk)
            except OSError:
                pass
        out.write("\n```\n")
    os.replace(str(temporary), str(path))
