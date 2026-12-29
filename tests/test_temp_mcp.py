"""MCP wire tests use byte streams and a stub store. No task, Temp or network access."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import neoxider_agents
from neoxider_agents import temp_mcp


DIGEST = "de" * 32
VERSION = "2025-11-25"


def rpc(method, params=None, ident=1):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": {} if params is None else params}


def invoke(name, **args):
    return rpc("tools/call", {"name": name, "arguments": args})


def hello(version=VERSION):
    return [rpc("initialize", {"protocolVersion": version}, 0),
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]


class TempMcpTests(unittest.TestCase):
    def setUp(self):
        self.store = object()
        self.api = Mock(spec=["inspect_temp", "cleanup_temp", "release_temp", "pack_temp"])
        self.api.inspect_temp.return_value = {"tasks": [{"task": "report", "bytes": 200, "digest": DIGEST}]}
        self.api.cleanup_temp.return_value = {"dry_run": True}
        self.api.release_temp.return_value = {"released": True}
        self.api.pack_temp.return_value = {"packed": True}
        stub = patch.object(neoxider_agents, "temp_storage", self.api, create=True)
        stub.start()
        self.addCleanup(stub.stop)

    def wire(self, *messages):
        lines = [m if isinstance(m, bytes) else json.dumps(m).encode("utf-8") for m in messages]
        source, sink = io.BytesIO(b"\n".join(lines) + b"\n"), io.BytesIO()
        self.assertEqual(temp_mcp.serve(self.store, source, sink), 0)
        result = []
        for line in sink.getvalue().splitlines():
            self.assertLessEqual(len(line), 65536)
            reply = json.loads(line.decode("utf-8"))
            self.assertEqual(reply["jsonrpc"], "2.0")
            result.append(reply)
        return result

    def test_handshake_and_discovery(self):
        init, ping, listing = self.wire(*hello(), rpc("ping", ident="ping"), rpc("tools/list"))
        self.assertEqual(init["id"], 0)
        self.assertEqual(init["result"]["protocolVersion"], VERSION)
        self.assertIn("tools", init["result"]["capabilities"])
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": "ping", "result": {}})
        tools = {t["name"]: t for t in listing["result"]["tools"]}
        self.assertEqual(set(tools), {"temp_inspect", "temp_cleanup", "temp_release", "temp_pack", "temp_rotate"})
        for name, tool in tools.items():
            hints = tool["annotations"]
            self.assertFalse(hints["openWorldHint"])
            self.assertEqual(hints["readOnlyHint"], name == "temp_inspect")
            self.assertEqual(hints["destructiveHint"], name != "temp_inspect")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
        self.assertEqual(tools["temp_release"]["inputSchema"]["required"], ["task", "digest", "confirm"])
        self.assertEqual(self.api.mock_calls, [])

    def test_scoped_inspection_preview_release_pack_and_cleanup(self):
        reviewed = dict(task="report", digest=DIGEST, confirm=True)
        responses = self.wire(*hello(), invoke("temp_inspect"), invoke("temp_inspect", task="report"),
                              invoke("temp_release", **reviewed), invoke("temp_pack", task="report"),
                              invoke("temp_cleanup", task="report", confirm=False),
                              invoke("temp_pack", **reviewed), invoke("temp_cleanup", **reviewed))
        self.assertEqual(self.api.mock_calls, [
            call.inspect_temp(self.store, task=None), call.inspect_temp(self.store, task="report"),
            call.release_temp(self.store, "report", digest=DIGEST, confirm=True),
            call.pack_temp(self.store, "report", digest=None, confirm=False),
            call.cleanup_temp(self.store, "report", digest=None, confirm=False),
            call.pack_temp(self.store, "report", digest=DIGEST, confirm=True),
            call.cleanup_temp(self.store, "report", digest=DIGEST, confirm=True)])
        for response in responses[1:]:
            result = response["result"]
            self.assertFalse(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_legacy_and_per_request_clients(self):
        init, old = self.wire(*hello("2024-11-05"), invoke("temp_inspect"))
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertNotIn("structuredContent", old["result"])
        self.assertEqual(json.loads(old["result"]["content"][0]["text"]), self.api.inspect_temp.return_value)
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {}}
        discover, result = self.wire(rpc("server/discover", {"_meta": meta}),
                                     rpc("tools/call", {"_meta": meta, "name": "temp_inspect"}))
        self.assertIn("2026-07-28", discover["result"]["supportedVersions"])
        self.assertEqual(discover["result"]["cacheScope"], "private")
        self.assertEqual(result["result"]["resultType"], "complete")
        self.assertEqual(result["result"]["structuredContent"], self.api.inspect_temp.return_value)

    def test_no_execution_from_notifications_invalid_envelopes_or_uninitialized_clients(self):
        op = invoke("temp_cleanup", task="report", digest=DIGEST, confirm=True)
        notification = dict(op)
        del notification["id"]
        replies = self.wire(op, *hello(), notification, dict(op, id=None), dict(op, id=True),
                            dict(op, result={}), rpc("tools/call", dict(op["params"], path="x")),
                            rpc("tools/call", dict(op["params"], _meta={"io.modelcontextprotocol/protocolVersion": "x"})),
                            rpc("tools/call", []), invoke("temp_clean"), rpc("unknown"))
        self.assertEqual(self.api.mock_calls, [])
        self.assertEqual([r["error"]["code"] for r in replies if "error" in r],
                         [-32602, -32600, -32600, -32600, -32602, -32602, -32602, -32602, -32601])
        self.assertEqual(len(replies), 10)

    def test_only_exact_tasks_and_strict_confirmations(self):
        bad = [invoke("temp_inspect", task=x) for x in
               ["", ".", "..", "*", "t?", "/root", "a\\b", "../test", "NUL", "end.", None, 2, ["a"]]]
        bad += [invoke("temp_inspect", digest=DIGEST),
                invoke("temp_release", task="name", digest=DIGEST, confirm=False),
                invoke("temp_release", task="name", digest=DIGEST)]
        for name in ("temp_cleanup", "temp_release", "temp_pack"):
            bad.extend([invoke(name), invoke(name, task="abc", confirm=True),
                        invoke(name, task="abc", confirm=True, digest="f"*63),
                        invoke(name, task="abc", confirm=True, digest="x"*64)])
            for wrong in ("true", 1, [], None):
                bad.append(invoke(name, task="abc", digest=DIGEST, confirm=wrong))
            for key in ("path", "age", "older_than", "force", "tasks", "confrim"):
                bad.append(invoke(name, task="abc", digest=DIGEST, confirm=True, **{key: True}))
        responses = self.wire(*hello(), *bad)
        self.assertEqual(self.api.mock_calls, [])
        self.assertEqual(len(responses), len(bad) + 1)
        self.assertTrue(all(r["result"]["isError"] for r in responses[1:]))

    def test_corrupt_and_oversize_frames_recover_on_next_message(self):
        duplicate = (b'{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"temp_cleanup",'
                     b'"arguments":{"task":"a","digest":"' + DIGEST.encode() + b'","confirm":false,"confirm":true}}}')
        oversized = b" " * (65536 * 3) + json.dumps(invoke("temp_inspect")).encode()
        responses = self.wire(*hello(), duplicate, oversized, b"\xff", b'{"a":NaN}', b"[]", rpc("ping"))
        self.assertEqual([r["error"]["code"] for r in responses[1:-1]], [-32700]*4 + [-32600])
        self.assertEqual(responses[-1]["result"], {})
        self.assertEqual(self.api.mock_calls, [])

    def test_bound_inventory_and_preserve_exact_lookup(self):
        tasks = [dict(task="task-%d" % i, reason="Идёт запись" * 40) for i in range(500)]
        self.api.inspect_temp.side_effect = [{"tasks": tasks, "total_bytes": 100}, {"tasks": [tasks[-1]]}]
        _, many, last = self.wire(*hello(), invoke("temp_inspect"), invoke("temp_inspect", task="task-499"))
        data = many["result"]["structuredContent"]
        self.assertEqual(data["total_bytes"], 100)
        self.assertGreater(len(data["tasks"]), 0)
        self.assertGreater(data["omitted_tasks"], 0)
        self.assertEqual(data["omitted_tasks"] + len(data["tasks"]), len(tasks))
        self.assertEqual(last["result"]["structuredContent"]["tasks"], [tasks[-1]])

    def test_storage_errors_are_bounded_and_recoverable(self):
        self.api.cleanup_temp.side_effect = [ValueError("stale plan"), OSError("private file"),
                                             RuntimeError("active task"), KeyError("private file")]
        responses = self.wire(*hello(), *[invoke("temp_cleanup", task="a") for _ in range(4)], rpc("ping"))
        self.assertTrue(all(r["result"]["isError"] for r in responses[1:4]))
        self.assertIn("stale plan", responses[1]["result"]["content"][0]["text"])
        self.assertEqual(responses[4]["error"]["code"], -32603)
        self.assertNotIn("private file", str(responses))
        self.assertEqual(responses[-1]["result"], {})


if __name__ == "__main__":
    unittest.main()
