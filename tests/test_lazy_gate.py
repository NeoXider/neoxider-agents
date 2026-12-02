import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FAKE_BRIDGE = r'''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
args = sys.argv[1:]
port = int(args[args.index("-p") + 1])
pidfile = os.environ["FAKE_BRIDGE_PID"]
open(pidfile, "a").write(str(os.getpid()) + "\n")
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        body = json.dumps({"data": [{"id": "fake/model"}], "args": args}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
        self.send_response(200); self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
        for i in range(3):
            part = ("data: %d\n\n" % i).encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part)); self.wfile.flush(); time.sleep(0.05)
        self.wfile.write(b"0\r\n\r\n")
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _alive(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
        return True
    except OSError:
        return False


class LazyGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = Path(self.tmp.name) / "fake_bridge.py"
        self.fake.write_text(FAKE_BRIDGE, encoding="utf-8")
        self.pidfile = Path(self.tmp.name) / "pids.txt"
        self.port, self.backend = _free_port(), _free_port()
        env = dict(os.environ, FAKE_BRIDGE_PID=str(self.pidfile))
        self.gate = subprocess.Popen(
            [sys.executable, str(ROOT / "lazy_gate.py"), "-p", str(self.port), "--backend-port", str(self.backend),
             "--server", str(self.fake), "--wait", "20", "--", "-m", "x/y", "--name", "t"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while time.time() < deadline and not _alive(self.port):
            time.sleep(0.1)

    def tearDown(self):
        self.gate.terminate()
        try:
            self.gate.wait(5)
        except subprocess.TimeoutExpired:
            self.gate.kill()
        if self.pidfile.exists():
            for line in self.pidfile.read_text().split():
                try:
                    os.kill(int(line), signal.SIGTERM)
                except OSError:
                    pass
        time.sleep(0.3)
        self.tmp.cleanup()

    def test_backend_starts_on_first_request_and_is_reused(self):
        self.assertFalse(_alive(self.backend), "nothing runs before the first request")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", "/v1/models")
        data = json.loads(conn.getresponse().read())
        self.assertEqual(data["data"][0]["id"], "fake/model")
        self.assertIn("-p", data["args"])
        self.assertEqual(data["args"][data["args"].index("-p") + 1], str(self.backend))
        self.assertEqual(data["args"][:3], ["-m", "x/y", "--name"])
        conn.request("GET", "/v1/models")
        conn.getresponse().read()
        self.assertEqual(len(self.pidfile.read_text().split()), 1, "one backend process serves every request")

    def test_streaming_passes_through(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("POST", "/v1/chat/completions", body=b"{}", headers={"Content-Type": "application/json"})
        body = conn.getresponse().read().decode()
        self.assertEqual(body, "data: 0\n\ndata: 1\n\ndata: 2\n\n")

    def test_dead_backend_answers_503(self):
        port = _free_port()
        bad = subprocess.Popen(
            [sys.executable, str(ROOT / "lazy_gate.py"), "-p", str(port), "--backend-port", str(_free_port()),
             "--server", str(Path(self.tmp.name) / "missing.py"), "--wait", "5"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not _alive(port):
                time.sleep(0.1)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            conn.request("GET", "/v1/models")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 503)
            self.assertIn("gate_unavailable", resp.read().decode())
        finally:
            bad.kill()


if __name__ == "__main__":
    unittest.main()
