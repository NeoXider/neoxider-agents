#!/usr/bin/env python3
"""Start-on-demand gate for the OpenAI bridge (openai_server.py).

The gate owns the public port (for example 8801). The real bridge lives on a private
backend port (for example 18801). When a client connects and the backend is not up, the
gate starts it, waits until /v1/models answers, then pipes the bytes both ways. It is a
plain TCP pipe, so streaming (SSE) and keep-alive work unchanged.

    python lazy_gate.py -p 8801 --backend-port 18801 -- -m opencode/hy4-flash-free --name neoxider-api

Everything after ``--`` goes to openai_server.py; ``-p`` / ``--port`` / ``--host`` there are
set by the gate. The backend is started detached, so restarting the gate keeps it alive
and a backend that already runs is reused. With ``--idle-exit MIN`` the gate stops the
backend it started after MIN minutes without connections (default: keep running).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_CREATE_NO_WINDOW = 0x08000000
_DETACHED = 0x00000008
_NEW_GROUP = 0x00000200


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _models_ok(host: str, port: int, timeout: float = 2.0) -> bool:
    import http.client
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", "/v1/models")
        ok = conn.getresponse().status == 200
        conn.close()
        return ok
    except Exception:  # noqa: BLE001 - the backend is simply not ready yet
        return False


class Gate:
    def __init__(self, host, port, backend_port, bridge_args, server=None, wait_s=120.0, idle_min=0.0):
        self.host, self.port, self.backend_port = host, port, backend_port
        self.bridge_args = list(bridge_args)
        self.server = server or str(HERE / "openai_server.py")
        self.wait_s = wait_s
        self.idle_min = idle_min
        self._lock = asyncio.Lock()
        self._proc: subprocess.Popen | None = None
        self._active = 0
        self._last_use = time.monotonic()

    def backend_command(self):
        return [sys.executable, self.server, *self.bridge_args, "-p", str(self.backend_port), "--host", "127.0.0.1"]

    def _spawn(self):
        flags = 0
        if os.name == "nt":
            flags = _CREATE_NO_WINDOW | _DETACHED | _NEW_GROUP
        self._proc = subprocess.Popen(self.backend_command(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True,
                                      start_new_session=(os.name != "nt"))
        print(f"[lazy_gate] started backend pid={self._proc.pid} on :{self.backend_port}", flush=True)

    async def ensure_backend(self) -> bool:
        """True when the backend answers. One start at a time; later callers wait on the same start."""
        async with self._lock:
            if await asyncio.to_thread(_models_ok, "127.0.0.1", self.backend_port):
                return True
            if self._proc is None or self._proc.poll() is not None:
                if not await asyncio.to_thread(_port_open, "127.0.0.1", self.backend_port):
                    self._spawn()
            deadline = time.monotonic() + self.wait_s
            while time.monotonic() < deadline:
                if await asyncio.to_thread(_models_ok, "127.0.0.1", self.backend_port):
                    return True
                if self._proc is not None and self._proc.poll() is not None:
                    print(f"[lazy_gate] backend exited early rc={self._proc.returncode}", flush=True)
                    return False
                await asyncio.sleep(0.5)
            return False

    async def handle(self, reader, writer):
        self._active += 1
        self._last_use = time.monotonic()
        try:
            if not await self.ensure_backend():
                body = b'{"error":{"message":"the bridge did not start in time","type":"gate_unavailable"}}'
                writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                             b"Connection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                await writer.drain()
                return
            up_r, up_w = await asyncio.open_connection("127.0.0.1", self.backend_port)

            async def pipe(src, dst):
                try:
                    while True:
                        chunk = await src.read(65536)
                        if not chunk:
                            break
                        self._last_use = time.monotonic()
                        dst.write(chunk)
                        await dst.drain()
                except (ConnectionError, OSError):
                    pass
                finally:
                    try:
                        dst.close()
                    except Exception:  # noqa: BLE001
                        pass

            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
        except (ConnectionError, OSError):
            pass
        finally:
            self._active -= 1
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def idle_watch(self):
        while self.idle_min > 0:
            await asyncio.sleep(30)
            if (self._proc is not None and self._proc.poll() is None and self._active == 0
                    and time.monotonic() - self._last_use > self.idle_min * 60):
                print("[lazy_gate] idle: stopping the backend", flush=True)
                self._proc.terminate()
                self._proc = None

    async def serve(self):
        srv = await asyncio.start_server(self.handle, self.host, self.port)
        print(f"[lazy_gate] listening on {self.host}:{self.port} -> backend :{self.backend_port}", flush=True)
        asyncio.create_task(self.idle_watch())
        async with srv:
            await srv.serve_forever()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rest = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", type=int, required=True, help="public port the gate listens on")
    ap.add_argument("--backend-port", type=int, default=0, help="private port of the real bridge (default: port + 10000)")
    ap.add_argument("--host", default="127.0.0.1", help="interface of the public port (default 127.0.0.1)")
    ap.add_argument("--wait", type=float, default=120.0, help="seconds to wait for the backend to answer (default 120)")
    ap.add_argument("--idle-exit", type=float, default=0.0, metavar="MIN",
                    help="stop the backend after MIN minutes without connections (default 0 = keep it running)")
    ap.add_argument("--server", default="", help="path of openai_server.py (default: next to this file)")
    a = ap.parse_args(argv)
    bp = a.backend_port or a.port + 10000
    if bp == a.port:
        ap.error("--backend-port must differ from the public port")
    gate = Gate(a.host, a.port, bp, rest, server=a.server or None, wait_s=a.wait, idle_min=a.idle_exit)
    try:
        asyncio.run(gate.serve())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
