"""One Junie turn through its non-interactive CLI (`junie --input-format text --output-format json-stream`).

Junie's ACP server (`junie --acp=true`) logs in but refuses every prompt with "No models are currently
available for submission" on accounts without an IDE licence (Junie Lite included), while the same account
works in the non-interactive CLI. This adapter runs that CLI and re-emits its events as the JSON lines the
output filter reads for the ACP engines (neoxider_agents.output): `session.resume_hint`, `tool_use`,
`acp.final`, `result` with usage, and `error`.

The prompt is read from stdin and piped to Junie (`--input-format text`), so no prompt-bearing command
line is built (Windows caps argv near 32 KB). A follow-up passes `--session-id`; Junie then replays the
earlier steps first, which are skipped by their timestamps.

    python -m neoxider_agents.junie_cli --cwd DIR [--model M] [--effort E] [--session ID] [--chat-only] < prompt
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
import time

from neoxider_agents.providers import get_provider, hidden_options

DETAIL_LIMIT = 600
STDERR_KEEP = 200  # a wrong -m prints the whole model list after its "Invalid model" line
# Junie writes JSON in the console code page unless the JVM is told otherwise.
UTF8_OPTIONS = "-Dstdout.encoding=UTF-8 -Dstderr.encoding=UTF-8 -Dfile.encoding=UTF-8"
NOISE = ("Picked up JAVA_TOOL_OPTIONS", "log file: ")


def emit(event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def build_argv(base, cwd, model="", effort="", session=""):
    args = list(base) + ["--input-format", "text", "--output-format", "json-stream", "--skip-update-check",
                         "--project", str(cwd)]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    if session:
        args += ["--session-id", session]
    return args


EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def lean(env=None):
    """AGENT_JUNIE_LEAN=1: cap the JVM and reuse the model list instead of a second JVM per turn.

    MCP servers are a separate switch (AGENT_JUNIE_LEAN_MCP, see mcp_flags); lean never drops them."""
    return (os.environ if env is None else env).get("AGENT_JUNIE_LEAN", "").strip().lower() in ("1", "true", "on", "yes")


def models_cache_path(base, env=None):
    env = os.environ if env is None else env
    root = Path(env.get("AGENT_CLI_LOGS") or Path.home() / ".claude" / "agent-cli-logs")
    try:
        info = os.stat(base[0])
        stamp = "%s-%s" % (info.st_size, info.st_mtime_ns)
    except (OSError, IndexError):
        stamp = "unknown"
    digest = hashlib.sha256(("%s|%s" % (base[0] if base else "", stamp)).encode("utf-8")).hexdigest()[:16]
    return root / "junie-models" / (digest + ".json")


def list_models(base, env=None, timeout=60):
    """`junie list-models` as JSON; with the lean switch cached per junie binary for a day.

    WHY: the lookup starts a second JVM before every turn (seconds and a few hundred MB, measured)."""
    path = models_cache_path(base, env) if lean(env) else None
    try:
        ttl = float((os.environ if env is None else env).get("AGENT_JUNIE_MODELS_TTL_SEC") or 86400)
    except ValueError:
        ttl = 86400.0
    if path is not None:
        try:
            if time.time() - path.stat().st_mtime < ttl:
                return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    try:
        done = subprocess.run(list(base) + ["list-models", "--skip-update-check"], input=b"", capture_output=True,
                              timeout=timeout, env=env, **hidden_options())
        data = json.loads(done.stdout.decode("utf-8", "replace"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if path is not None and isinstance(data, dict) and data.get("models"):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".%s.tmp" % os.getpid())
            temporary.write_text(json.dumps(data), encoding="utf-8")
            os.replace(str(temporary), str(path))
        except OSError:
            pass
    return data if isinstance(data, dict) else {}


def _read_mcp(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else {}


def available_mcp_servers(cwd="", env=None):
    """{name: definition} Junie loads from its default locations: user ~/.junie/mcp/mcp.json, then the
    project's .junie/mcp/mcp.json (project wins on a name clash)."""
    env = os.environ if env is None else env
    home = env.get("USERPROFILE") or env.get("HOME") or str(Path.home())
    found = dict(_read_mcp(Path(home) / ".junie" / "mcp" / "mcp.json"))
    if cwd:
        found.update(_read_mcp(Path(cwd) / ".junie" / "mcp" / "mcp.json"))
    return found


def mcp_flags(cwd="", env=None):
    """Junie MCP flags for AGENT_JUNIE_LEAN_MCP; [] when unset (every server of the default locations).

    `none` starts no MCP server; `a,b` starts only those, copied from Junie's own config into a private
    generated location. An unknown name raises ValueError. WHY: each Junie turn otherwise starts its own
    copy of every configured MCP server (a 65 MB node.exe per task, measured)."""
    env = os.environ if env is None else env
    names = [name.strip() for name in str(env.get("AGENT_JUNIE_LEAN_MCP") or "").split(",") if name.strip()]
    if not names:
        return []
    if names == ["none"]:
        return ["--mcp-default-locations=false"]
    available = available_mcp_servers(cwd, env)
    unknown = [name for name in names if name not in available]
    if unknown:
        raise ValueError("AGENT_JUNIE_LEAN_MCP names MCP servers Junie does not know here: %s (configured: %s)"
                         % (", ".join(unknown), ", ".join(sorted(available)) or "none"))
    text = json.dumps({"mcpServers": {name: available[name] for name in names}}, sort_keys=True)
    root = Path(env.get("AGENT_CLI_LOGS") or Path.home() / ".claude" / "agent-cli-logs") / "junie-mcp"
    folder = root / hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    target = folder / "mcp.json"
    if not target.is_file():
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / ("mcp.json.%s.tmp" % os.getpid())
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(str(temporary), str(target))
    return ["--mcp-default-locations=false", "--mcp-location=%s" % folder]


def max_effort(base, model, env=None, timeout=60):
    """The highest effort `junie list-models` lists for MODEL (owner's rule: maximum thinking by default)."""
    data = list_models(base, env, timeout)
    for entry in data.get("models") or []:
        if isinstance(entry, dict) and entry.get("id") == model:
            levels = [level for level in entry.get("efforts") or [] if level in EFFORT_ORDER]
            return max(levels, key=EFFORT_ORDER.index) if levels else ""
    return ""


# Lean JVM for one-shot Junie turns: serial GC with a bounded heap and metaspace.
# WHY not C1-only (-XX:TieredStopAtLevel=1) or a small code cache/stack: measured 15 MB less but the shell step
# of a turn took ~45 s instead of ~16 s.
LEAN_JVM_OPTIONS = "-XX:+UseSerialGC -Xmx512m -XX:MaxMetaspaceSize=256m"


def junie_env(base=None):
    env = dict(os.environ if base is None else base)
    current = env.get("JAVA_TOOL_OPTIONS", "")
    if "stdout.encoding" not in current:
        current = (current + " " + UTF8_OPTIONS).strip()
    extra = env.get("AGENT_JUNIE_JVM_OPTS", "").strip() or (LEAN_JVM_OPTIONS if lean(env) else "")
    if extra and extra not in current:
        current = (current + " " + extra).strip()
    env["JAVA_TOOL_OPTIONS"] = current
    return env


def usage_event(result):
    """Sum Junie's per-model llmUsage into the usage/cost fields the output filter records."""
    totals, cost = {}, None
    names = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
             "cacheInputTokens": "cache_read_tokens", "cacheCreateTokens": "cache_write_tokens"}
    models = []
    for entry in result.get("llmUsage") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("model"):
            models.append(str(entry["model"]))
        for source, target in names.items():
            if isinstance(entry.get(source), (int, float)):
                totals[target] = totals.get(target, 0) + entry[source]
        if isinstance(entry.get("cost"), (int, float)):
            cost = (cost or 0) + entry["cost"]
    if not totals and cost is None:
        return None
    event = {"type": "result", "usage": totals, "models": models}
    if cost is not None:
        event["cost"] = cost
    return event


class Stream:
    """Translate Junie json-stream lines into neoxider events."""

    def __init__(self, started_ms, resumed=False):
        self.started_ms = started_ms
        self.resumed = resumed
        self.session = ""
        self.final = None
        self.failed = ""

    def feed(self, raw):
        line = raw.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            emit({"type": "tool_use", "part": {"tool": "junie", "state": {"input": {"line": line[:DETAIL_LIMIT]}}}})
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        stamp = event.get("timestamp")
        replayed = self.resumed and isinstance(stamp, (int, float)) and stamp < self.started_ms
        if kind == "session" and event.get("sessionId"):
            self.session = str(event["sessionId"])
            emit({"role": "meta", "type": "session.resume_hint", "session_id": self.session})
        elif kind == "step" and not replayed:
            name = str(event.get("name") or "step")
            if name != "TASK RESULT":  # the closing `result` event carries the same text
                details = str(event.get("details") or "")
                emit({"type": "tool_use", "part": {"tool": name, "state": {
                    "input": {"details": details[:DETAIL_LIMIT]}, "status": "completed"}}})
        elif kind == "result":
            text = event.get("result")
            if isinstance(text, str) and text:
                self.final = text
                emit({"role": "assistant", "content": text, "type": "acp.final"})
            usage = usage_event(event)
            if usage:
                emit(usage)
        elif kind == "error" or "error" in event:
            value = event.get("error") or event.get("message") or line
            self.failed = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            emit({"type": "error", "message": self.failed})


def stderr_pump(process, kept):
    for raw in process.stderr:
        text = raw.decode("utf-8", "replace")
        sys.stderr.write("[junie] " + text)
        sys.stderr.flush()
        stripped = text.strip()
        if stripped and not any(marker in stripped for marker in NOISE):
            kept.append(stripped)
            del kept[:-STDERR_KEEP]


def failure_message(code, kept):
    """The useful part of Junie's stderr: its own failure line, else the last lines."""
    for line in reversed(kept):
        if line.startswith("Junie failed with the message:"):
            return line
    for index, line in enumerate(kept):
        if "Available models" in line or line.startswith("Invalid model"):
            listed = [item.lstrip("- ") for item in kept[index + 1:] if item.startswith("- ")]
            return (line + " " + ", ".join(listed))[:600]
    if kept:
        return " | ".join(kept[-3:])
    return "junie exited with code %s and no output" % code


def run(argv, cwd, prompt, session="", env=None, chat_only=False):
    if chat_only:
        emit({"type": "tool_use", "part": {"tool": "junie", "state": {"input": {
            "note": "chat-only is not enforced by the Junie CLI; tools stay available"}}}})
    started_ms = int(time.time() * 1000) - 1000
    try:
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env, **hidden_options())
    except OSError as error:
        emit({"type": "error", "message": "junie: %s" % error})
        return 1
    kept = []
    pump = Thread(target=stderr_pump, args=(process, kept), daemon=True)
    pump.start()
    stream = Stream(started_ms, resumed=bool(session))
    try:
        try:
            process.stdin.write(prompt.encode("utf-8"))
            if not prompt.endswith("\n"):
                process.stdin.write(b"\n")
        finally:
            process.stdin.close()
        for raw in process.stdout:
            stream.feed(raw.decode("utf-8", "replace"))
        code = process.wait()
    except (OSError, ValueError) as error:
        emit({"type": "error", "message": "junie: %s" % error})
        code = 1
    except KeyboardInterrupt:
        code = 130
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        pump.join(timeout=2)
    if code != 0 and not stream.failed:
        emit({"type": "error", "message": failure_message(code, kept)})
        return 1
    if code == 0 and stream.final is None and not stream.failed:
        emit({"type": "error", "message": "junie finished without a result event"})
        return 1
    return 0 if code == 0 and not stream.failed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m neoxider_agents.junie_cli")
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--effort", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--chat-only", action="store_true")
    options = parser.parse_args(argv)
    prompt = sys.stdin.buffer.read().decode("utf-8-sig")
    try:
        get_provider("junie")
        base = sys.modules["neoxider_provider_junie"].junie_argv()
    except (AttributeError, KeyError, OSError, ValueError) as error:
        emit({"type": "error", "message": "junie: %s" % error})
        return 1
    env = junie_env()
    effort = options.effort or (max_effort(base, options.model, env) if options.model else "")
    if effort and not options.effort:
        emit({"type": "tool_use", "part": {"tool": "junie", "state": {"input": {
            "note": "effort %s (highest listed for %s)" % (effort, options.model)}}}})
    try:
        extra = mcp_flags(options.cwd, env)
    except ValueError as error:
        emit({"type": "error", "message": "junie: %s" % error})
        return 1
    argv = build_argv(base, options.cwd, options.model, effort, options.session) + extra
    return run(argv, options.cwd, prompt, options.session, env, options.chat_only)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
