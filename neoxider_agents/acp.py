"""One prompt over the Agent Client Protocol (ACP) to a CLI agent's stdio server.

Kimi, Devin and Junie all run an ACP server (`kimi acp`, `devin acp`, `junie --acp=true`). The prompt is
read from stdin and travels inside a JSON-RPC message, so its exact UTF-8 bytes survive and no
prompt-bearing command line is ever built (Windows caps argv near 32 KB). The agent's updates are
re-emitted on stdout as the JSON lines the output filter reads for the ACP engines
(neoxider_agents.output): `acp.delta` text, `tool_use`, `thinking`, `session.resume_hint`, `acp.final`.

    python -m neoxider_agents.acp --engine devin --cwd DIR [--model M] [--session ID] [--chat-only] < prompt
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from threading import Lock, Thread

from neoxider_agents.providers import get_provider, hidden_options

TEXT_LIMIT = 262144


def emit(event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class Adapter:
    def __init__(self, process, chat_only=False, label="acp", emitter=None):
        self.process = process
        self.chat_only = chat_only
        self.label = label
        self.sequence = 0
        self.prompting = False
        self.text = ""
        self.total_chars = 0
        self.last_message = None
        self.session = ""
        # An in-process turn passes its own emitter; the CLI adapter prints to stdout.
        self.emitter = emitter
        self.write_lock = Lock()

    def out(self, event):
        (self.emitter or emit)(event)

    def send(self, message):
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.write_lock:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def cancel(self):
        """Ask the agent to stop the running prompt (ACP `session/cancel` notification)."""
        if self.session:
            self.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session}})

    def handle(self, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method == "session/update" and self.prompting:
            update = params.get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                content = update.get("content") or {}
                if content.get("type") == "text":
                    identity = update.get("messageId")
                    delta = content.get("text") or ""
                    if identity and self.last_message and identity != self.last_message:
                        delta = "\n" + delta
                    self.last_message = identity or self.last_message
                    self.text = (self.text + delta)[-TEXT_LIMIT:]
                    self.total_chars += len(delta)
                    self.out({"role": "assistant", "content": delta, "type": "acp.delta"})
            elif kind in ("tool_call", "tool_call_update"):
                tool_id = update.get("toolCallId")
                self.out({"type": "tool_use", "toolCallId": tool_id,
                       "update": kind == "tool_call_update",
                       "part": {"tool": update.get("title") or update.get("kind") or "tool",
                                "toolCallId": tool_id,
                                "state": {"input": update.get("rawInput") or {}, "status": update.get("status")}}})
            elif kind == "agent_thought_chunk":
                thought = (update.get("content") or {}).get("text") or ""
                self.out({"type": "thinking", "chars": len(thought)})
        if method and "id" in message:
            if method == "session/request_permission":
                # Unattended work answers its own permission prompts; a chat-only run refuses every one.
                options = params.get("options") or []
                allows = [item for item in options if item.get("kind") in ("allow_once", "allow_always")]
                outcome = ({"outcome": "selected", "optionId": allows[0]["optionId"]}
                           if allows and not self.chat_only else {"outcome": "cancelled"})
                self.send({"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}})
            else:
                self.send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Client capability not enabled"}})

    def request(self, method, params):
        self.sequence += 1
        identity = self.sequence
        self.send({"jsonrpc": "2.0", "id": identity, "method": method, "params": params})
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError("%s ACP ended before responding to %s" % (self.label, method))
            try:
                message = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                self.out({"type": "error", "message": line.decode("utf-8", "replace").strip()})
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") == identity and "method" not in message:
                if message.get("error"):
                    error = message["error"]
                    raise RuntimeError(error.get("message") or str(error))
                return message.get("result") or {}
            self.handle(message)


def stderr_pump(process, label):
    for line in process.stderr:
        sys.stderr.write("[%s] %s" % (label, line.decode("utf-8", "replace")))
        sys.stderr.flush()


INITIALIZE = {"protocolVersion": 1, "clientInfo": {"name": "neoxider-agents", "version": "2"},
              "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}


class Cancelled(RuntimeError):
    """The turn was stopped before the next request went out."""


def exchange(adapter, cwd, prompt, session="", label="acp", stopped=None):
    """initialize, open or resume the session, send PROMPT; returns the prompt result (raises on failure).

    STOPPED (a callable) is asked before every request, so a stop never starts a prompt."""
    def check():
        if stopped is not None and stopped():
            raise Cancelled("%s turn stopped before the prompt" % label)

    check()
    init = adapter.request("initialize", INITIALIZE)
    check()
    params = {"cwd": str(Path(cwd).resolve()), "mcpServers": []}
    if session:
        capabilities = init.get("agentCapabilities") or {}
        if (capabilities.get("sessionCapabilities") or {}).get("resume") is not None:
            params["sessionId"] = session
            adapter.session = session
            adapter.request("session/resume", params)
        elif capabilities.get("loadSession"):
            params["sessionId"] = session
            adapter.session = session
            adapter.request("session/load", params)
        else:
            raise RuntimeError("%s ACP server does not support session resume/load" % label)
    else:
        session = adapter.request("session/new", params).get("sessionId")
    if not session:
        raise RuntimeError("%s ACP session/new returned no sessionId" % label)
    adapter.session = session
    adapter.out({"role": "meta", "type": "session.resume_hint", "session_id": session})
    check()
    adapter.prompting = True
    result = adapter.request("session/prompt", {"sessionId": session, "prompt": [{"type": "text", "text": prompt}]})
    if adapter.text and adapter.total_chars <= TEXT_LIMIT:
        adapter.out({"role": "assistant", "content": adapter.text, "type": "acp.final"})
    return result


def run(argv, cwd, prompt, session="", chat_only=False, label="acp", env=None):
    """Exchange PROMPT with the ACP server started by ARGV in CWD; 0 when the turn completed."""
    process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env, **hidden_options())
    pump = Thread(target=stderr_pump, args=(process, label), daemon=True)
    pump.start()
    adapter = Adapter(process, chat_only, label)
    try:
        exchange(adapter, cwd, prompt, session, label)
        return 0
    except (RuntimeError, OSError, ValueError) as error:
        emit({"type": "error", "message": str(error)})
        return 1
    finally:
        if process.stdin:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        pump.join(timeout=1)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m neoxider_agents.acp")
    parser.add_argument("--engine", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--chat-only", action="store_true")
    options = parser.parse_args(argv)
    prompt = sys.stdin.buffer.read().decode("utf-8-sig")
    try:
        provider = get_provider(options.engine)
        server, env = provider.acp_server(options.model, options.chat_only, options.cwd)
    except (AttributeError, OSError, ValueError) as error:
        emit({"type": "error", "message": "%s: %s" % (options.engine, error)})
        return 1
    return run(server, options.cwd, prompt, options.session, options.chat_only, options.engine, env)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
