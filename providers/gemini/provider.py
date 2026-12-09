"""Gemini headless stdin execution and saved-session continuation."""
import os
import uuid
from neoxider_agents.providers import BaseProvider, executable


class Provider(BaseProvider):
    engine = "gemini"
    supports_interrupt = False
    supports_steer = False

    def resolve(self, model="", effort=""):
        return model, ""

    def command(self, model, effort, cwd, session="", chat_only=False):
        args = executable(self.engine)
        if session:
            if str(uuid.UUID(session)) != session:
                raise ValueError("Gemini resume requires a full saved session UUID")
            args += ["--resume", session]
        if model:
            args += ["-m", model]
        args += ["--approval-mode", "plan"] if chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1" else ["--yolo"]
        return args + ["--output-format", "stream-json", "-p", ""], {"GEMINI_CLI_NO_RELAUNCH": "1"}
