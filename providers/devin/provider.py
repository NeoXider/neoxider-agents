"""Devin CLI (Cognition) through its ACP server: the prompt never rides on argv.

`devin -p` prints plain text only and takes the prompt as an argument or a file; `devin acp` streams
messages, tool calls and the session id, and resumes a session, so Devin runs like Kimi through the
shared ACP client (neoxider_agents.acp). Permission prompts are answered by that client: approved for
unattended work, refused for a chat-only run.
"""
import os
import sys
from neoxider_agents.providers import BaseProvider, ROOT, capture, executable


class Provider(BaseProvider):
    engine = "devin"

    def resolve(self, model="", effort=""):
        # Devin takes fuzzy names (`opus`, `swe-2.1`) and the effort inside the id (`glm-5-3-high`).
        aliases = {"default": "", "swe": "swe-2-1", "flash": "swe-2-flash-high", "glm": "glm-5-3-high",
                   "opus55": "claude-opus-5-5-high", "fable": "claude-fable-5-2-high"}
        base = aliases.get(model, model)
        if effort and base and not base.endswith("-" + effort):
            base = "%s-%s" % (base, effort)
        return base, ""

    def acp_server(self, model="", chat_only=False, cwd=""):
        args = executable(self.engine) + ["acp"]
        if model:
            args += ["--model", model]
        # The ACP server logs every internal span at INFO on stderr; errors are what a task log needs.
        env = dict(os.environ)
        env.setdefault("RUST_LOG", "error")
        return args, env

    def command(self, model, effort, cwd, session="", chat_only=False):
        self.acp_server(model)  # a missing CLI fails here, before a task is created
        args = [sys.executable, "-u", "-m", "neoxider_agents.acp", "--engine", self.engine, "--cwd", str(cwd), "--model", model]
        if session:
            args += ["--session", session]
        if chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1":
            args += ["--chat-only"]
        return args, {"PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT)}

    def doctor(self):
        info = super().doctor()
        if info["available"]:
            code, raw = capture(executable(self.engine) + ["auth", "status"])
            text = (raw or "").lower()
            info["login"] = ("logged in" if "logged in" in text and "not logged in" not in text
                             else "login required: run devin auth login" if code != 124 else "")
            info["note"] = "Devin ACP; models from `devin models list`; update with `neoxider update devin`."
        return info
