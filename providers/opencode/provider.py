"""OpenCode aliases, chat-only profile and bounded transient retry policy."""
import json
import os
import re
from pathlib import Path
from neoxider_agents.providers import BaseProvider, CONFLICT, FAILURE, ROOT, TRANSIENT, executable, model_variant_args, run_log_level, run_supports_flag


STAGE_KEY = "NEOXIDER_STAGE_FILES"  # read by runtime.Turn: {destination: bundled source}


class Provider(BaseProvider):
    supports_model_probe = True
    engine = "opencode"
    supports_steer = False

    # Reduced-tool agent for chat-only traffic on routes whose provider gate refuses
    # tool-less sessions (OpenCode free tier answers FreeTierError to {"*": false}).
    # chat-freetier.json keeps the session tooled enough to pass the gate while still
    # forbidding shell, writes, edits, prompts, subagents and MCP execution.
    FREETIER_AGENT = "neoxider-freetier"

    FREE_TIER_ROUTE = re.compile(r"(?:^|/)(?:[A-Za-z0-9._:-]*-free|big-pickle)$")

    @classmethod
    def is_free_tier_route(cls, model):
        """True for OpenCode Zen free-tier model ids (`opencode/<name>-free`, `big-pickle`)."""
        return bool(model) and ("/" not in model or model.startswith("opencode/"))             and bool(cls.FREE_TIER_ROUTE.search(model))

    @property
    def retry_limit(self):
        value = os.environ.get("AGENT_OPENCODE_RETRIES", "3")
        return int(value) if value.isdigit() else 3

    def resolve(self, model="", effort=""):
        # Zen free tier as listed by `opencode models` on 2026-10-23; Muse Spark, x-preview and hy3
        # have left it. `free` is the owner's pick (DeepSeek flash), not a benchmark ranking.
        aliases = {"free": "deepseek-v4.1-flash-free", "deepseek": "deepseek-v4.1-flash-free",
                   "ds-flash": "deepseek-v4.1-flash-free",
                   "pickle": "big-pickle", "big-pickle": "big-pickle", "mimo": "mimo-v2.6-flash-free",
                   "nemotron": "nemotron-3-ultra-free", "ultra": "nemotron-3-ultra-free",
                   "lightning": "nemotron-3.5-lightning-free", "nemotron-fast": "nemotron-3.5-lightning-free"}
        return ("opencode/" + aliases[model] if model in aliases else model), effort

    def server_wanted(self, chat_only=False):
        """True when turns run on the shared OpenCode server: the default; AGENT_OPENCODE_TRANSPORT=client opts out.

        Any value other than unset/`server` keeps the per-task `opencode run` client. Chat-only turns keep
        the client too: their agent profile is staged as <cwd>/opencode.json for a fresh client to
        discover. AGENT_OPENCODE_STANDALONE=1 asks for a private server per run, which only the client has."""
        if os.environ.get("AGENT_OPENCODE_TRANSPORT", "").strip().lower() not in ("", "server"):
            return False
        if chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1":
            return False
        return os.environ.get("AGENT_OPENCODE_STANDALONE") != "1"

    def server_launch(self, model, effort, cwd, session="", chat_only=False):
        """A ServerLaunch for this turn on the shared server, None when the switch is off.

        Raises opencode_server.ServerUnavailable when no server answers; the turn runner then falls
        back to `process_command` (whose `opencode run` starts the background service)."""
        if not self.server_wanted(chat_only):
            return None
        from neoxider_agents import opencode_server
        client = opencode_server.connect(os.environ)
        return opencode_server.ServerLaunch(client, model, effort, cwd, session, self.environment_overrides(model))

    def environment_overrides(self, model):
        env = {"AGENT_OPENCODE_WRAPPED": "1"}
        if (os.environ.get("AGENT_OPENCODE_KEEP_SMALL_MODEL") != "1" and not os.environ.get("OPENCODE_CONFIG_CONTENT")
                and re.fullmatch(r"[A-Za-z0-9._:/-]+", model or "")):
            env["OPENCODE_CONFIG_CONTENT"] = '{"small_model":"%s"}' % model
        return env

    def command(self, model, effort, cwd, session="", chat_only=False):
        # The per-task argv on both transports: preflight validates it, and the turn runner spawns it when
        # the shared server is off, unreachable or of an unsupported version.
        return self.process_command(model, effort, cwd, session=session, chat_only=chat_only)

    def process_command(self, model, effort, cwd, session="", chat_only=False):
        """`opencode run` argv and environment for one turn (the per-task client transport)."""
        chat_only = chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1"
        # Probes ask the binary this launch really runs (an isolated profile pins its own executable).
        base = executable(self.engine)
        args = base + ["run", "--auto", "--format", "json", "--print-logs",
                       "--log-level", run_log_level(self.engine, base=base)]
        if run_supports_flag(self.engine, "dir", base):
            # The pinned CLI decides: a build without --dir in its usage fails the launch on the flag;
            # the directory still arrives via subprocess cwd (runtime passes it) — see providers.run_supports_flag.
            args += ["--dir", str(cwd)]
        # A fresh v2 CLI still attaches to the background service by default. Its MCP
        # children then outlive the wrapper's Job/process group and inherit the wrong env.
        private = os.environ.get("AGENT_OPENCODE_STANDALONE") == "1"
        if private or chat_only:
            if run_supports_flag(self.engine, "standalone", base):
                args.append("--standalone")
            elif private:
                # Only a positively identified legacy client runs locally without the flag.
                # A failed help probe must never silently select the shared service.
                from neoxider_agents.providers import capture
                code, version = capture(base + ["--version"])
                if code != 0 or not re.fullmatch(r"v?1\.\d+\.\d+(?:[-+][\w.-]+)?", version.strip()):
                    raise ValueError("OpenCode isolation requires run --standalone; check the pinned CLI's run --help")
        args += model_variant_args(self.engine, model, effort, base)
        if session:
            args += ["-s", session]
        env = {"AGENT_OPENCODE_WRAPPED": "1"}
        if chat_only:
            # Routes of the OpenCode free tier refuse tool-less sessions (FreeTierError 403),
            # so chat-only traffic on them gets the reduced-tool profile automatically.
            # AGENT_OPENCODE_FREETIER_COMPAT=1 forces that profile on any route, =0 forces the
            # strict zero-tool profile everywhere. Routes behind the user's own login
            # (`opencode auth login`, OAuth/API key) are not gated and keep zero tools. Only
            # the two bundled profiles are reachable; the config path is never taken from the
            # environment, so this cannot weaken the lockdown to an arbitrary file.
            setting = os.environ.get("AGENT_OPENCODE_FREETIER_COMPAT")
            freetier = setting == "1" or (setting != "0" and self.is_free_tier_route(model))
            profile, agent = ("chat-freetier.json", self.FREETIER_AGENT) if freetier \
                else ("chat-only.json", "neoxider-chat-only")
            path = ROOT / "providers/opencode" / profile
            if not path.is_file():
                raise ValueError("bundled OpenCode chat-only config is unavailable")
            env["OPENCODE_CONFIG"] = str(path)
            # Some clients ignore inline profiles, so stage the bundled file for the turn.
            # A bridge owns an isolated config root, even for an operator-pinned project.
            # Other probes keep the existing cwd-based discovery and no-clobber semantics.
            config_root = os.environ.get("AGENT_OPENCODE_BRIDGE_CONFIG") or cwd
            if config_root:
                env[STAGE_KEY] = json.dumps({str(Path(config_root) / "opencode.json"): str(path)})
            args += ["--agent", agent]
            for image in os.environ.get("AGENT_OPENCODE_IMAGE_PATHS", "").splitlines():
                if image and os.path.isfile(image):
                    args += ["-f", image]
        if (os.environ.get("AGENT_OPENCODE_KEEP_SMALL_MODEL") != "1" and not os.environ.get("OPENCODE_CONFIG_CONTENT")
                and re.fullmatch(r"[A-Za-z0-9._:/-]+", model)):
            env["OPENCODE_CONFIG_CONTENT"] = '{"small_model":"%s"}' % model
        return args, env

    def retry_reason(self, text, code, session=""):
        if code in (0, 124, 125, 126) or FAILURE.search(text) or CONFLICT.search(text):
            return ""
        return "transient provider/network failure" if TRANSIENT.search(text) else ""
