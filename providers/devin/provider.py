"""Devin CLI (Cognition) through its ACP server: the prompt never rides on argv.

`devin -p` prints plain text only and takes the prompt as an argument or a file; `devin acp` streams
messages, tool calls and the session id, and resumes a session, so Devin runs like Kimi through the
shared ACP client (neoxider_agents.acp). Permission prompts are answered by that client: approved for
unattended work, refused for a chat-only run.
"""
import os
import sys
from neoxider_agents.providers import BaseProvider, ROOT, capture, executable

DEFAULT_MODEL = "swe-2-flash"
EFFORTS = ("xhigh", "low", "medium", "high", "max")  # xhigh before high: suffix match
SWE_PREFIXES = ("swe-2",)


class Provider(BaseProvider):
    engine = "devin"

    def resolve(self, model="", effort=""):
        # Devin takes fuzzy names (`opus`, `swe-2.1`) and the effort inside the id (`glm-5-3-high`).
        # Default (owner's rule): SWE-2 Flash at maximum thinking. The SWE families list -low…-max ids
        # (`devin models`), so a bare SWE id gets `-max` unless -f names another effort.
        aliases = {"default": "", "swe": "swe-2-1", "flash": "swe-2-flash", "glm": "glm-5-3-high",
                   "opus55": "claude-opus-5-5-high", "fable": "claude-fable-5-2-high"}
        base = aliases.get(model, model) or DEFAULT_MODEL
        lightning = base.endswith("-lightning")
        stem = base[:-len("-lightning")] if lightning else base
        current = next((level for level in EFFORTS if stem.endswith("-" + level)), "")
        wanted = effort or ("" if current or not stem.startswith(SWE_PREFIXES) else "max")
        if wanted and wanted != current:
            stem = (stem[:-len(current) - 1] if current else stem) + "-" + wanted
        return stem + ("-lightning" if lightning else ""), ""

    def acp_server(self, model="", chat_only=False, cwd=""):
        args = executable(self.engine) + ["acp"]
        if model:
            args += ["--model", model]
        # The ACP server logs every internal span at INFO on stderr; errors are what a task log needs.
        env = dict(os.environ)
        env.setdefault("RUST_LOG", "error")
        return args, env

    def server_wanted(self, chat_only=False):
        """True when non-chat-only turns skip the per-task adapter (AGENT_DEVIN_TRANSPORT=server|inprocess)."""
        from neoxider_agents.acp_shared import mode
        return bool(mode(self.engine)) and not (chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1")

    def server_launch(self, model, effort, cwd, session="", chat_only=False):
        if not self.server_wanted(chat_only):
            return None
        from neoxider_agents import acp_shared
        return acp_shared.launch(self, model, cwd, session, chat_only, {"PYTHONIOENCODING": "utf-8"})

    def command(self, model, effort, cwd, session="", chat_only=False):
        self.acp_server(model)  # a missing CLI fails here, before a task is created
        args = [sys.executable, "-u", "-m", "neoxider_agents.acp", "--engine", self.engine, "--cwd", str(cwd), "--model", model]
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
            code, raw = capture(executable(self.engine) + ["auth", "status"])
            text = (raw or "").lower()
            info["login"] = ("logged in" if "logged in" in text and "not logged in" not in text
                             else "login required: run devin auth login" if code != 124 else "")
            info["note"] = "Devin ACP; models from `devin models list`; update with `neoxider update devin`."
        return info
