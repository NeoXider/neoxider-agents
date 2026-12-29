"""Bounded stdio MCP transport for the task-scoped Temp operations (Python 3.8+)."""
import json
import re
import sys

from . import __version__
from .state import NAME, valid_name


_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_MODERN = "2026-07-28"
_META = "io.modelcontextprotocol/"
_SERVER = {"name": "neoxider-agents-temp", "version": __version__}
_MAX_FRAME = 64 * 1024
_MAX_DATA = 16 * 1024  # Leaves room for the text and structured representations.
_TASK = {"type": "string", "pattern": NAME.pattern, "description": "Exact NeoXider task name. No paths or patterns."}
_DIGEST = {"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "Fresh digest from the reviewed plan."}
_CONFIRM = {"type": "boolean", "default": False, "description": "True only after reviewing the matching digest."}


def _tool(name, description, required=()):
    properties = {"task": _TASK}
    readonly = name == "temp_inspect"
    if not readonly:
        properties["digest"] = _DIGEST
        properties["confirm"] = {"type": "boolean", "enum": [True]} if name == "temp_release" else _CONFIRM
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties,
                        "required": list(required), "additionalProperties": False},
        "annotations": {"readOnlyHint": readonly, "destructiveHint": not readonly,
                        "idempotentHint": readonly, "openWorldHint": False},
    }


_TOOLS = [
    _tool("temp_inspect", "Inspect managed Temp usage and protection reasons. Omit task for an overview."),
    _tool("temp_cleanup", "Preview eligible Temp cleanup for one task. To delete only the reviewed disposable "
          "files repeat with the preview digest and confirm=true.", ("task",)),
    _tool("temp_release", "Mark unneeded scratch of a completed task as released for later housekeeping. "
          "Requires its inspection digest and confirm=true. Does not delete files.",
          ("task", "digest", "confirm")),
    _tool("temp_rotate", "Preview verified older GameView frame packing and expiry of the explicit "
          "disposable/qa-media buffer. Requires a reviewed digest and confirm=true to apply.", ("task",)),
    _tool("temp_pack", "Preview lossless zstd packing of verified QA frames from a completed, explicitly "
          "released task. A confirmed call requires the preview digest. Originals are replaced only after "
          "full archive verification.", ("task",)),
]
_BY_NAME = {entry["name"]: entry["inputSchema"] for entry in _TOOLS}


def _encode(data):
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("ambiguous request")
        result[key] = value
    return result


def _error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


def _tool_result(data, failed=False):
    # Only compact task summaries come from the storage API. Avoid an unlimited
    # list response and keep a complete, actionable task entry when truncated.
    if isinstance(data.get("tasks"), list):
        tasks = data["tasks"]
        if len(tasks) > 50 or len(_encode(data)) > _MAX_DATA:
            data = dict(data, tasks=[], hint="Use temp_inspect with an exact task name for its complete plan.")
            size = len(_encode(data)) + 64
            for item in tasks[:50]:
                size += len(_encode(item)) + 1
                if size > _MAX_DATA:
                    break
                data["tasks"].append(item)
            data["omitted_tasks"] = len(tasks) - len(data["tasks"])
    if len(_encode(data)) > _MAX_DATA:
        data = {"error": "Report exceeds MCP limit. Inspect the task locally before retrying."}
        failed = True
    return {"content": [{"type": "text", "text": _encode(data)}],
            "structuredContent": data, "isError": failed or data.get("ok") is False}


def _invoke(store, name, args):
    schema = _BY_NAME[name]
    if (not isinstance(args, dict) or args.keys() - schema["properties"].keys()
            or not set(schema["required"]) <= args.keys()):
        raise ValueError("Supply only the named arguments from tools/list.")
    if "task" in args:
        try:
            valid_name(args["task"])
        except ValueError:
            raise ValueError("Expected an exact NeoXider task name.") from None
    if "digest" in args and (not isinstance(args["digest"], str)
                             or not re.fullmatch("[0-9a-f]{64}", args["digest"])):
        raise ValueError("Expected the complete digest from a fresh plan.")
    confirm = args.get("confirm", False)
    if type(confirm) is not bool or (confirm and "digest" not in args) or (name == "temp_release" and not confirm):
        raise ValueError("Changes require the matching digest and boolean confirm=true.")

    from . import temp_storage
    if name == "temp_inspect":
        return temp_storage.inspect_temp(store, task=args.get("task"))
    if name == "temp_rotate":
        from .qa_retention import rotate
        return rotate(store, args["task"], args.get("digest"), confirm)
    if name == "temp_release":
        return temp_storage.release_temp(store, args["task"], digest=args["digest"], confirm=True)
    operation = temp_storage.cleanup_temp if name == "temp_cleanup" else temp_storage.pack_temp
    return operation(store, args["task"], digest=args.get("digest"), confirm=confirm)


class _Session:
    def __init__(self, store):
        self.store = store
        self.version = None
        self.ready = False

    def handle(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Invalid Request")
        method = request.get("method")
        params = request.get("params", {})
        if "id" not in request:
            # Notifications (including tools/call without an ID) never execute operations.
            if method == "notifications/initialized" and self.version and isinstance(params, dict):
                self.ready = True
            return None
        ident = request["id"]
        if not ((type(ident) is int and ident.bit_length() <= 64)
                or (isinstance(ident, str) and len(ident) <= 128)):
            return _error(None, -32600, "Invalid request ID")
        if (not isinstance(method, str) or not method or method == "notifications/initialized"
                or request.keys() - {"jsonrpc", "id", "method", "params"}):
            return _error(ident, -32600, "Invalid Request")
        if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
            return _error(ident, -32602, "Expected object parameters")

        meta = params.get("_meta", {})
        modern = _META + "protocolVersion" in meta
        if modern and (meta[_META + "protocolVersion"] != _MODERN
                       or not isinstance(meta.get(_META + "clientCapabilities"), dict)):
            return _error(ident, -32602, "Unsupported per-request MCP version or missing client capabilities")
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str) or not version or modern:
                return _error(ident, -32602, "Expected protocolVersion in initialize")
            self.version = version if version in _VERSIONS else _VERSIONS[0]
            self.ready = False
            result = {"protocolVersion": self.version, "serverInfo": _SERVER, "capabilities": {"tools": {}}}
        elif method == "ping":
            result = {}
        elif modern and method == "server/discover":
            result = {"supportedVersions": [_MODERN] + list(_VERSIONS), "capabilities": {"tools": {}}}
        elif method not in ("tools/list", "tools/call"):
            return _error(ident, -32601, "Method not found")
        elif not (self.ready or modern):
            return _error(ident, -32602, "Complete the MCP initialization handshake before tool use")
        elif method == "tools/list":
            if params.keys() - {"_meta", "cursor"} or params.get("cursor") is not None:
                return _error(ident, -32602, "The complete catalog fits on one page")
            result = {"tools": _TOOLS}
        else:
            name = params.get("name")
            if (not isinstance(name, str) or name not in _BY_NAME
                    or params.keys() - {"name", "arguments", "_meta"}):
                return _error(ident, -32602, "Unknown tool or parameter. See tools/list.")
            try:
                result = _tool_result(_invoke(self.store, name, params.get("arguments", {})))
            except (ValueError, RuntimeError) as error:
                result = _tool_result({"error": str(error)[:300]}, True)
            except OSError:
                result = _tool_result({"error": "Temp operation unavailable. Inspect again before retrying."}, True)
            if not modern and self.version in ("2024-11-05", "2025-03-26"):
                result.pop("structuredContent")
        if modern:
            result.update(resultType="complete", _meta={_META + "serverInfo": _SERVER})
            if method in ("tools/list", "server/discover"):
                result.update(ttlMs=0, cacheScope="private")
        return {"jsonrpc": "2.0", "id": ident, "result": result}


def serve(store, stdin=None, stdout=None):
    """Serve one client on binary streams, consuming one UTF-8 JSON object per line."""
    source = sys.stdin.buffer if stdin is None else stdin
    sink = sys.stdout.buffer if stdout is None else stdout
    session = _Session(store)
    while True:
        line = source.readline(_MAX_FRAME + 1)
        if not line:
            return 0
        if len(line) > _MAX_FRAME:
            while line and not line.endswith(b"\n"):
                line = source.readline(_MAX_FRAME + 1)
            reply = _error(None, -32700, "MCP request exceeds 64 KiB")
        else:
            try:
                request = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
                _encode(request)  # Reject non-finite numbers, including overflowing exponents.
            except (UnicodeError, ValueError, RecursionError):
                reply = _error(None, -32700, "Parse error")
            else:
                try:
                    reply = session.handle(request)
                except Exception:
                    reply = _error(None, -32603, "Internal error")
        if reply is not None:
            payload = _encode(reply)
            if len(payload) > _MAX_FRAME:
                payload = _encode(_error(None, -32603, "Reply exceeds 64 KiB"))
            sink.write(payload.encode("ascii") + b"\n")
            sink.flush()
