"""Kimi stdin prompt transport through its native ACP server."""
import os
import sys
from neoxider_agents.providers import BaseProvider, ROOT, capture, executable


class Provider(BaseProvider):
    engine = "kimi"
    supports_model_probe = True

    def resolve(self, model="", effort=""):
        aliases = {"": "kimi-code/k3", "default": "kimi-code/k3", "k3": "kimi-code/k3", "kimi-k3": "kimi-code/k3",
                   "k3-256k": "kimi-code/k3-256k", "coding": "kimi-code/kimi-for-coding", "kimi-for-coding": "kimi-code/kimi-for-coding",
                   "highspeed": "kimi-code/kimi-for-coding-highspeed", "kimi-for-coding-highspeed": "kimi-code/kimi-for-coding-highspeed"}
        return aliases.get(model, model), ""

    def acp_server(self, model="", chat_only=False, cwd=""):
        """argv and environment of `kimi acp` (also used by providers/kimi/acp_adapter.py)."""
        args = executable(self.engine)
        if model:
            args += ["-m", model]
        if chat_only:
            args += ["--agent-file", str(ROOT / "providers/kimi/chat-only-agent.md")]
        else:
            args += ["--auto"]
        return args + ["acp"], dict(os.environ)

    def server_wanted(self, chat_only=False):
        """True when non-chat-only turns skip the per-task adapter (AGENT_KIMI_TRANSPORT=server|inprocess)."""
        from neoxider_agents.acp_shared import mode
        return bool(mode(self.engine)) and not (chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1")

    def server_launch(self, model, effort, cwd, session="", chat_only=False):
        if not self.server_wanted(chat_only):
            return None
        from neoxider_agents import acp_shared
        return acp_shared.launch(self, model, cwd, session, chat_only, {"PYTHONIOENCODING": "utf-8"})

    def command(self, model, effort, cwd, session="", chat_only=False):
        executable(self.engine)
        args = [sys.executable, "-u", str(ROOT / "providers/kimi/acp_adapter.py"), "--cwd", str(cwd), "--model", model]
        if session:
            args += ["--session", session]
        if chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1":
            args += ["--chat-only"]
        return args, {"PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT)}

    # The per-task chain; the turn runner uses it when the shared transport cannot start.
    process_command = command

    def doctor(self):
        info = super().doctor()
        if info["available"]:
            import json
            _, raw = capture(executable(self.engine) + ["provider", "list", "--json"])
            try:
                data = json.loads(raw)
                configured = bool(data.get("default_model") or data.get("defaultModel") or data.get("models"))
            except (ValueError, AttributeError):
                configured = False
            info["login"] = "configured" if configured else "login required: run kimi login"
            info["note"] = "K3 default; no CLI limits endpoint."
        return info
