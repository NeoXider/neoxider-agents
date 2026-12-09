"""Long-lived provider servers shared by many task owners (Codex app-server, ACP hosts).

A shared server must outlive the owner that happened to start it and must survive that owner's forced stop.
On Windows a forced stop kills the owner's process tree by walking parent pids, and an owner can sit in a
KILL_ON_JOB_CLOSE job; a server started from it would die with it and take every other task's turn along.
So shared servers are started only outside the owner's job (CREATE_BREAKAWAY_FROM_JOB; refused -> the caller
falls back to its per-task path). AGENT_SHARED_SERVER_IN_JOB=1 accepts the lifetime of the enclosing job (the shell
or IDE that launched the fleet) instead, but only while this owner has not joined its own kill-on-close lifetime
job. Servers are recorded in a per-user registry that `kill_tree` skips when it walks an owner's descendants. Stopping a server on purpose (`stop_server`) kills it as the root of the walk.
"""
import json
import os
import subprocess
from pathlib import Path


class DetachRefused(RuntimeError):
    """The server could not be started outside the caller's job; use the per-task path instead."""


def registry_dir():
    return Path(os.environ.get("AGENT_SHARED_SERVER_REGISTRY") or Path.home() / ".claude" / "neoxider-shared-servers")


def register(pid, kind, stamp=""):
    from .process import pid_stamp
    folder = registry_dir()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(folder), 0o700)
    except OSError:
        pass
    data = json.dumps({"pid": int(pid), "stamp": stamp or pid_stamp(pid), "kind": kind})
    path = folder / ("%d.json" % int(pid))
    temporary = path.with_name(path.name + ".%d.tmp" % os.getpid())
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(data)
    os.replace(str(temporary), str(path))


def unregister(pid):
    try:
        (registry_dir() / ("%d.json" % int(pid))).unlink()
    except (OSError, ValueError, TypeError):
        pass


def protected():
    """{pid: stamp} of live registered shared servers; stale entries are removed."""
    from .process import pid_alive
    result = {}
    folder = registry_dir()
    try:
        entries = list(folder.glob("*.json"))
    except OSError:
        return result
    for path in entries:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid, stamp = int(data["pid"]), str(data.get("stamp") or "")
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if pid_alive(pid, stamp):
            result[pid] = stamp
        else:
            try:
                path.unlink()
            except OSError:
                pass
    return result


def spawn_detached(argv, env, log_path=None, cwd=None, kind="server"):
    """Start ARGV outside the caller's job and session, register it, return the Popen.

    Raises DetachRefused when Windows refuses CREATE_BREAKAWAY_FROM_JOB: inside such a job the server
    would die with this owner, so the caller must not share it."""
    log = open(str(log_path), "ab") if log_path else None
    try:
        options = {"stdin": subprocess.DEVNULL, "stdout": log or subprocess.DEVNULL,
                   "stderr": subprocess.STDOUT if log else subprocess.DEVNULL, "env": env, "close_fds": True,
                   "cwd": str(cwd) if cwd else None}
        if os.name == "nt":
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                     | 0x01000000)  # CREATE_BREAKAWAY_FROM_JOB
            try:
                process = subprocess.Popen(argv, creationflags=flags, **options)
            except PermissionError as error:
                if os.environ.get("AGENT_SHARED_SERVER_IN_JOB") != "1":
                    raise DetachRefused("this owner runs in a job that forbids breakaway; a %s started here would "
                                        "die with that job (%s); set AGENT_SHARED_SERVER_IN_JOB=1 when the job is the "
                                        "shell or IDE that launched the whole fleet" % (kind, error)) from error
                from . import windows
                if windows._lifetime_job is not None:
                    # WHY: a child that cannot break away joins every job of this owner, including its own
                    # kill-on-close lifetime job, so it would die when this owner exits.
                    raise DetachRefused("this owner already runs in its own lifetime job and the enclosing job "
                                        "forbids breakaway; a %s started here would die with this owner" % kind) from error
                # WHY opt-in: the server then lives exactly as long as the enclosing job (the agent shell or IDE
                # that launched the fleet), and kill_tree still spares it when one owner is force-stopped.
                process = subprocess.Popen(argv, creationflags=flags & ~0x01000000, **options)
        else:
            process = subprocess.Popen(argv, start_new_session=True, **options)
    finally:
        if log:
            log.close()
    register(process.pid, kind)
    return process


def stop(pid, stamp=""):
    """Kill a registered shared server and its children on purpose."""
    from .process import kill_tree
    try:
        return kill_tree(pid, stamp=stamp)
    finally:
        unregister(pid)
