"""Admission control (C7): cap concurrently running tasks at AGENT_MAX_RUNNING.

`slot(store, name, meta)` is a no-op context manager unless the cap is
positive. While waiting it marks the task `state=queued` (which also keeps
it out of the active registry, so queued tasks never count as running).
Count + queued/running transitions happen under a store-global lock so the
cap is exact under concurrency (N14); on acquire a queued task flips to
`running` under that lock (the caller's own turn-start update is then a
no-op merge).
"""
import contextlib
import os
import random
from threading import Event

from .state import Lock, lenient_config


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


def _admission_lock(store):
    """Store-global lock serializing the count + queued transition (N14):
    without it, concurrent waiters all pass the count check before any of
    them marks itself queued, and the cap overshoots."""
    return Lock(store.root / ".admission")


@contextlib.contextmanager
def slot(store, name, meta=None):
    limit = max_running()
    if limit <= 0:
        yield
        return
    sleeper = Event()
    while True:
        with _admission_lock(store):
            current = store.read(name) if hasattr(store, "read") else (meta or {})
            if count_running(store, exclude=name) < limit:
                # Flip queued->running under the same lock that counted, so the
                # holder is counted by every later waiter (exact cap, N14);
                # the caller's own running update at turn start is idempotent.
                if current.get("state") == "queued":
                    store.update(name, state="running")
                break
            if current.get("state") != "queued":
                store.update(name, state="queued")
        sleeper.wait(random.uniform(0.2, 0.5))
    yield
