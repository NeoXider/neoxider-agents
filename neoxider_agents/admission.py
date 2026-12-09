"""Admission control (C7): cap concurrently running tasks at AGENT_MAX_RUNNING.

`slot(store, name, meta)` is a no-op context manager unless the cap is
positive. While waiting it marks the task `state=queued` (which also keeps
it out of the active registry, so queued tasks never count as running);
the caller (lifecycle, team CORE) runs the turn inside the slot and sets
the running state itself.
"""
import contextlib
import os
import random
from threading import Event

from .state import lenient_config


def max_running():
    """AGENT_MAX_RUNNING env, else config max_running, else 0 (unlimited)."""
    raw = os.environ.get("AGENT_MAX_RUNNING")
    if raw is None or not str(raw).strip():
        raw = lenient_config().get("max_running", "")
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def count_running(store, exclude=None):
    """Live running/idle tasks via the active registry (queued excluded)."""
    entries = store.active_tasks() if hasattr(store, "active_tasks") else store.scan()
    from .lifecycle import effective
    count = 0
    for name, meta, _ in entries:
        if exclude is not None and name == exclude:
            continue
        if meta.get("state") == "queued":
            continue
        if effective(store, name, meta, reconcile=False) in ("running", "idle"):
            count += 1
    return count


@contextlib.contextmanager
def slot(store, name, meta=None):
    limit = max_running()
    if limit <= 0:
        yield
        return
    sleeper = Event()
    while count_running(store, exclude=name) >= limit:
        current = store.read(name) if hasattr(store, "read") else (meta or {})
        if current.get("state") != "queued":
            store.update(name, state="queued")
        sleeper.wait(random.uniform(0.2, 0.5))
    yield
