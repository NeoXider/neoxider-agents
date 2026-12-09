"""In-process provider turns that look like a provider process tree to the turn runner.

A transport that talks to a shared provider server (OpenCode HTTP, Codex app-server, an ACP host)
runs its turn on a thread inside the task owner and writes the provider's JSON lines into a
LineStream. InProcessTree/InProcessProcess expose the subset of `process.ProcessTree` and
`subprocess.Popen` that `runtime.Turn` drives (pid, stamp, job_name, kill, close; poll, wait,
returncode, stdout.read1), so watchdogs, control polling, logs and the dialog journal stay the same.

A turn object provides: `stdout` (LineStream), `thread`, `alive()`, `abort()`, `returncode` and
`label`, and optionally `join(timeout)` when stopping involves more than its thread. The provider "process" is the owner itself, so a forced kill of the provider pid ends the
owner, which is what a forced stop does anyway.
"""
import os
import threading


class LineStream:
    """The facade process's stdout: bytes written by the turn thread, read by the runner's pump."""

    def __init__(self):
        self.condition = threading.Condition()
        self.buffer = bytearray()
        self.closed = False

    def write(self, data):
        with self.condition:
            if self.closed:
                return
            self.buffer.extend(data)
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def read1(self, size=-1):
        with self.condition:
            while not self.buffer and not self.closed:
                self.condition.wait(0.5)
            if not self.buffer:
                return b""
            size = len(self.buffer) if size is None or size < 0 else min(size, len(self.buffer))
            chunk = bytes(self.buffer[:size])
            del self.buffer[:size]
            return chunk

    read = read1



class InProcessProcess:
    """The subset of `subprocess.Popen` the turn runner uses, backed by an in-process turn thread."""

    def __init__(self, turn):
        self.turn = turn
        self.pid = os.getpid()
        self.stdin = None
        self.stdout = turn.stdout

    @property
    def returncode(self):
        return None if self.turn.alive() else self.turn.returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        (getattr(self.turn, "join", None) or self.turn.thread.join)(timeout)
        if self.turn.alive():
            import subprocess
            raise subprocess.TimeoutExpired(self.turn.label, timeout)
        return self.turn.returncode

    def kill(self):
        self.turn.abort()

    terminate = kill


class InProcessTree:
    """The subset of `process.ProcessTree` the turn runner uses: the provider is this owner process."""

    def __init__(self, turn):
        from .process import _trees, pid_stamp
        self.turn = turn
        self.process = InProcessProcess(turn)
        self.pid = self.process.pid
        self.stamp = pid_stamp(self.pid)
        self.job_name = ""
        self._closed = False
        # WHY: launcher signals and atexit kill every registered tree; here that interrupts the session.
        _trees.add(self)

    def kill(self):
        if not self._closed:
            self.turn.abort()

    def close(self):
        if self._closed:
            return
        self._closed = True
        from .process import _trees
        _trees.discard(self)
        if self.turn.alive():
            self.turn.abort()
            (getattr(self.turn, "join", None) or self.turn.thread.join)(5)
        self.turn.stdout.close()
