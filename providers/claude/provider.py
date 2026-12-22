"""Claude Code command policy and alias resolution."""
import json
import math
import os
import re
import shlex
from pathlib import Path
from neoxider_agents.providers import BaseProvider, capture, executable


def _usage_windows(usage):
    windows = []
    for key, label, minutes in (("five_hour", "5h", 300), ("seven_day", "7d", 10080)):
        window = usage.get(key)
        if not isinstance(window, dict):
            continue
        percent = window.get("utilization")
        if percent is None:
            percent = window.get("used_percentage")
        if type(percent) in (float, int) and 0 <= percent <= 100:
            windows.append({"label": label, "used_percent": percent, "window_minutes": minutes,
                            "resets_at": window.get("resets_at")})
    return windows


def _cached_usage(home):
    config = (home if os.environ.get("CLAUDE_CONFIG_DIR") else home.parent) / ".claude.json"
    try:
        with config.open(encoding="utf-8-sig") as file:
            data = json.loads(file.read(4 * 1024 * 1024 + 1))
        account = (data.get("oauthAccount") or {}).get("accountUuid")
        cache = data.get("cachedUsageUtilization") or {}
        if not account or account != cache.get("accountUuid"):
            return None
        fetched = cache.get("fetchedAtMs")
        if type(fetched) not in (int, float) or not math.isfinite(fetched) or fetched <= 0:
            return None
        windows = _usage_windows(cache.get("utilization") or {})
        return {"source": "claude_cache", "fetched_at": fetched / 1000, "windows": windows} if windows else None
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def claude_config_file(env=None):
    """~/.claude.json, or .claude.json inside CLAUDE_CONFIG_DIR (where Claude Code keeps MCP servers)."""
    base = (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
    return Path(base) / ".claude.json" if base else Path.home() / ".claude.json"


def _read_json(path):
    try:
        with open(str(path), encoding="utf-8-sig") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _same_dir(left, right):
    try:
        return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))
    except (TypeError, ValueError):
        return False


def available_mcp_servers(cwd="", env=None):
    """{name: (scope, definition)} Claude Code would load in CWD: local (per project in ~/.claude.json)
    overrides project (<cwd>/.mcp.json), which overrides user scope, as in Claude Code itself."""
    found = {}
    data = _read_json(claude_config_file(env))
    for name, item in (data.get("mcpServers") or {}).items():
        found[name] = ("user", item)
    if cwd:
        for name, item in (_read_json(Path(cwd) / ".mcp.json").get("mcpServers") or {}).items():
            found[name] = ("project", item)
        for key, project in (data.get("projects") or {}).items():
            if isinstance(project, dict) and _same_dir(key, cwd):
                for name, item in (project.get("mcpServers") or {}).items():
                    found[name] = ("local", item)
    return found


def lean_mcp_config(names_text, cwd="", env=None):
    """--mcp-config value with only the named servers: inline when empty, else a private generated file.

    WHY a file: server definitions can carry tokens in env/headers, which must not ride on a command line."""
    names = [name.strip() for name in str(names_text or "").split(",") if name.strip()]
    if not names or names == ["none"]:
        return '{"mcpServers":{}}'
    env = os.environ if env is None else env
    available = available_mcp_servers(cwd, env)
    unknown = [name for name in names if name not in available]
    if unknown:
        raise ValueError("AGENT_CLAUDE_LEAN_MCP names MCP servers Claude Code does not know here: %s "
                         "(configured for %s: %s)" % (", ".join(unknown), cwd or "this user",
                                                      ", ".join(sorted(available)) or "none"))
    text = json.dumps({"mcpServers": {name: available[name][1] for name in names}}, sort_keys=True)
    import hashlib
    root = Path(env.get("AGENT_CLI_LOGS") or Path.home() / ".claude" / "agent-cli-logs") / "claude-mcp"
    path = root / (hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] + ".json")
    if not path.is_file():
        root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".%s.tmp" % os.getpid())
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(str(temporary), str(path))
    return str(path)


class Provider(BaseProvider):
    supports_model_probe = True
    engine = "claude"
    # --print --input-format stream-json accepts further user lines on the
    # still-open stdin pipe, so a follow-up can be steered into the live
    # turn instead of killing it (runtime.Turn.steer). Default command()
    # (steer=False) is byte-identical to the historical one-shot argv.
    supports_steer = True

    def resolve(self, model="", effort=""):
        match = re.fullmatch(r"(.*)-(low|medium|high|xhigh|max)", model)
        base, inferred = (match.group(1), match.group(2)) if match else (model, "")
        aliases = {"": "claude-opus-5", "default": "claude-opus-5", "opus5": "claude-opus-5",
                   "sonnet": "claude-sonnet-5", "sonnet55": "claude-sonnet-5-5",
                   "opus55": "claude-opus-5-5"}
        return aliases.get(base, base), effort or inferred or ("high" if base in ("sonnet", "sonnet55") else "")

    def command(self, model, effort, cwd, session="", chat_only=False, steer=False):
        chat_only = chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1"
        args = executable(self.engine) + ["-p", "--model", model]
        # Steering is opt-in (root decision): AGENT_STEER=1 required,
        # AGENT_NO_STEER=1 wins, and never without stream-json output
        # (AGENT_STREAM_TEXT=0) — input-format stream-json alone never
        # produces the result events the runtime waits for.
        if (steer and self.supports_steer and os.environ.get("AGENT_STEER") == "1"
                and os.environ.get("AGENT_NO_STEER") != "1"
                and os.environ.get("AGENT_STREAM_TEXT") != "0"):
            args += ["--input-format", "stream-json"]
        if effort:
            args += ["--effort", effort]
        if session:
            args += ["--resume", session]
        if chat_only:
            args += ["--permission-mode", "acceptEdits", "--strict-mcp-config", "--tools", ""]
            if os.environ.get("AGENT_MODEL_PROBE") == "1":
                args += ["--setting-sources", "", "--settings", '{"disableAllHooks":true}']
        else:
            args += shlex.split(os.environ.get("AGENT_CLAUDE_PERMISSION") or "--dangerously-skip-permissions")
            args += self.lean_args(cwd)
        if os.environ.get("AGENT_STREAM_TEXT") != "0":
            args += ["--output-format", "stream-json", "--include-partial-messages", "--verbose"]
        # WHY lean does not set CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC (~5% less memory): with it Claude Code
        # 2.1 also dropped tools (PowerShell, Artifact), skills (design, artifact-diagramming) and slash commands.
        return args, {"PYTHONIOENCODING": "utf-8"}

    @staticmethod
    def lean_on():
        return os.environ.get("AGENT_CLAUDE_LEAN", "").strip().lower() not in ("", "0", "off", "false", "no")

    def lean_args(self, cwd=""):
        """Per-process trimming for worker turns (opt-in AGENT_CLAUDE_LEAN=1), [] when off.

        Claude Code has no shared server, so every task pays for its own claude process plus one process
        per MCP server it starts. A lean worker starts only the MCP servers named in AGENT_CLAUDE_LEAN_MCP
        (default none), taken from the user's own Claude config for this directory, through
        `--strict-mcp-config` and a generated config (AGENT_CLAUDE_MCP_CONFIG gives a file instead).
        Settings of every scope, permissions, hooks, plugins and skills stay as they are;
        AGENT_CLAUDE_SETTING_SOURCES restricts setting sources only when set. `--bare` is not used: it
        refuses OAuth/subscription logins."""
        if not self.lean_on():
            return []
        config = (os.environ.get("AGENT_CLAUDE_MCP_CONFIG", "").strip()
                  or lean_mcp_config(os.environ.get("AGENT_CLAUDE_LEAN_MCP", ""), cwd, os.environ))
        args = ["--strict-mcp-config", "--mcp-config", config]
        sources = os.environ.get("AGENT_CLAUDE_SETTING_SOURCES", "").strip()
        if sources:
            args += ["--setting-sources", sources]
        return args

    def doctor(self):
        info = super().doctor()
        auth = {}
        if info["available"]:
            code, raw = capture(executable(self.engine) + ["auth", "status", "--json"])
            try:
                auth = json.loads(raw)
            except ValueError:
                auth = None
            if not isinstance(auth, dict) or not isinstance(auth.get("loggedIn"), bool):
                auth = {}
                info.update(state="timeout" if code == 124 else "error", login="",
                            note="Authentication status unknown: CLI probe did not return valid status")
            else:
                info["login"] = "CLI ok" if auth["loggedIn"] else "not logged in"
                info["note"] = ""
        limits, usage, note = self._usage(info["version"], auth)
        info.update(limits=limits, usage=usage, note=" ".join(filter(None, (info.get("note"), note))))
        return info

    @staticmethod
    def _usage(version, auth):
        import time
        import urllib.request
        from neoxider_agents.limits import read_claude
        from neoxider_agents.transcript import claude_home

        home = claude_home()
        now = time.time()
        deadline = float(os.environ.get("AGENT_DIAGNOSTIC_DEADLINE", "inf"))
        try:
            creds = json.loads((home / ".credentials.json").read_text(encoding="utf-8"))
            oauth = creds.get("claudeAiOauth") or {}
            remaining = deadline - time.monotonic()
            if auth.get("loggedIn") and oauth.get("accessToken") and (oauth.get("expiresAt") or 0) / 1000 > now + 30 and remaining > 0:
                request = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
                    "Authorization": "Bearer " + oauth["accessToken"], "anthropic-beta": "oauth-2025-04-20",
                    "User-Agent": "claude-code/" + version.split()[0]})
                with urllib.request.urlopen(request, timeout=min(5, remaining / 2)) as response:
                    live = json.load(response)
                windows = _usage_windows(live)
                if windows:
                    return {"source": "provider", "plan_type": oauth.get("subscriptionType") or auth.get("subscriptionType") or "?",
                            "windows": windows}, None, "Current utilization from the provider."
        except (OSError, ValueError, TypeError, AttributeError):
            pass

        cached = _cached_usage(home)
        if cached and 0 <= now - cached["fetched_at"] < 300:
            return cached, None, "Cached utilization from Claude Code."
        recorded = read_claude(deadline=min(time.monotonic() + 1.5, deadline))
        windows = [dict(window, label=key) for key, window in recorded["windows"].items()]
        if windows:
            return {"source": "task_logs", "windows": windows}, None, "Last recorded Claude rate-limit event."
        if cached:
            return cached, None, "Cached utilization from Claude Code."
        usage, note = Provider._transcript_usage(home, now)
        return None, usage, note

    @staticmethod
    def _transcript_usage(home, now):
        import datetime
        import glob
        import json
        import time

        deadline = min(time.monotonic() + 1.5, float(os.environ.get("AGENT_DIAGNOSTIC_DEADLINE", "inf")))
        scanned_files = scanned_bytes = 0
        partial = False
        totals = {"5h": [0, 0], "7d": [0, 0]}
        for name in glob.iglob(str(home / "projects/**/*.jsonl"), recursive=True):
            if time.monotonic() >= deadline or scanned_files >= 1024 or scanned_bytes >= 16 * 1024 * 1024:
                partial = True
                break
            scanned_files += 1
            try:
                if os.path.getmtime(name) < now - 7 * 86400:
                    continue
                with open(name, "rb") as stream:
                    while True:
                        if time.monotonic() >= deadline or scanned_bytes >= 16 * 1024 * 1024:
                            partial = True
                            break
                        raw = stream.readline(min(4000001, 16 * 1024 * 1024 - scanned_bytes))
                        scanned_bytes += len(raw)
                        if not raw:
                            break
                        if len(raw) > 4000000:
                            while raw and not raw.endswith(b"\n"):
                                if time.monotonic() >= deadline or scanned_bytes >= 16 * 1024 * 1024:
                                    partial = True
                                    break
                                raw = stream.readline(min(4000001, 16 * 1024 * 1024 - scanned_bytes))
                                scanned_bytes += len(raw)
                            continue
                        if b'"usage"' not in raw or b'"assistant"' not in raw:
                            continue
                        try:
                            event = json.loads(raw)
                            stamp = datetime.datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
                        except (ValueError, KeyError, TypeError):
                            continue
                        usage = (event.get("message") or {}).get("usage") or {}
                        for label, seconds in (("5h", 18000), ("7d", 604800)):
                            if stamp >= now - seconds:
                                totals[label][0] += (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
                                totals[label][1] += (usage.get("cache_read_input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)
            except OSError:
                continue
        usage = {"source": "local_transcripts", "estimated": True, "partial": partial, "windows": [
            {"label": label, "window_minutes": minutes, "input_output_tokens": totals[label][0], "cache_tokens": totals[label][1]}
            for label, minutes in (("5h", 300), ("7d", 10080))]}
        note = "Local transcript estimate (usage so far, not a provider limit)."
        if partial:
            note += " Partial scan: observed counts only; complete usage unknown."
        return usage, note
