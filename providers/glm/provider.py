"""GLM Coding Plan (Z.ai) through Claude Code pointed at Z.ai's Anthropic-compatible endpoint.

Z.ai ships no headless CLI that bills the Coding Plan: its own ZCode CLI mints a pay-as-you-go key in
`-p` mode (zai-org/zai-coding-plugins#34). Z.ai documents Claude Code for the plan instead, with
ANTHROPIC_BASE_URL=https://api.z.ai/api/anthropic and a Coding Plan key in ANTHROPIC_AUTH_TOKEN.

Everything is set on this task's process only, and Claude Code gets its own config directory, so the
owner's Claude Code login, settings and history are never touched or redirected. The key comes from
ZAI_API_KEY (or GLM_API_KEY): a Coding Plan key draws on the plan's quota; any other Z.ai key bills per token,
except the models Z.ai lists as free (`free` = glm-4.7-flash), which cost nothing.
"""
import os
from pathlib import Path
from neoxider_agents.providers import BaseProvider, executable, get_provider

ENDPOINT = "https://api.z.ai/api/anthropic"
KEY_VARIABLES = ("ZAI_API_KEY", "GLM_API_KEY")
DEFAULT_MODEL = "glm-5.3"
FAST_MODEL = "glm-5.3-flash"


def coding_plan_key():
    return next((os.environ[name] for name in KEY_VARIABLES if os.environ.get(name, "").strip()), "").strip()


def config_dir():
    base = os.environ.get("AGENT_GLM_CLAUDE_CONFIG_DIR")
    if base:
        return Path(base)
    root = os.environ.get("AGENT_CLI_LOGS") or str(Path.home() / ".claude/agent-cli-logs")
    return Path(root) / "glm-claude-config"


class Provider(BaseProvider):
    engine = "glm"
    supports_model_probe = True
    supports_steer = True  # GLM runs through Claude Code; see claude provider

    def resolve(self, model="", effort=""):
        aliases = {"": DEFAULT_MODEL, "default": DEFAULT_MODEL, "5.3": DEFAULT_MODEL, "flash": FAST_MODEL,
                   "5.3-flash": FAST_MODEL, "5.2": "glm-5.2", "free": "glm-4.7-flash"}
        return aliases.get(model, model), ""

    def command(self, model, effort, cwd, session="", chat_only=False, steer=False):
        key = coding_plan_key()
        if not key:
            raise ValueError("glm needs a Z.ai API key: set ZAI_API_KEY (a Coding Plan key, or any key for the free -m free model)")
        claude = get_provider("claude")
        args, env = claude.command(model or DEFAULT_MODEL, "", cwd, session=session, chat_only=chat_only,
                                   steer=steer and self.supports_steer)
        directory = config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        fast = FAST_MODEL if (model or DEFAULT_MODEL).startswith("glm-5.3") else (model or DEFAULT_MODEL)
        env = dict(env)
        env.update({
            "ANTHROPIC_BASE_URL": os.environ.get("GLM_BASE_URL") or ENDPOINT,
            "ANTHROPIC_AUTH_TOKEN": key,
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_MODEL": model or DEFAULT_MODEL,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model or DEFAULT_MODEL,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model or DEFAULT_MODEL,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": fast,
            "CLAUDE_CODE_SUBAGENT_MODEL": model or DEFAULT_MODEL,
            "API_TIMEOUT_MS": "3000000",
            "CLAUDE_CONFIG_DIR": str(directory),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        })
        return args, env

    def doctor(self):
        try:
            base = executable("claude")
        except FileNotFoundError:
            return {"engine": self.engine, "version": "NOT_FOUND", "available": False, "login": "",
                    "limits": None, "note": "glm runs through Claude Code: install it with `neoxider install claude`."}
        except (OSError, ValueError):
            return {"engine": self.engine, "version": "?", "available": None, "login": "", "limits": None,
                    "state": "error", "note": "executable resolution failed"}
        from neoxider_agents.providers import capture
        code, version = capture(base + ["--version"])
        if code or not version:
            return {"engine": self.engine, "version": "?", "available": None, "login": "", "limits": None,
                    "state": "timeout" if code == 124 else "error", "note": "Claude Code version probe did not succeed"}
        return {"engine": self.engine, "version": "Claude Code " + version.splitlines()[0], "available": True,
                "login": "Coding Plan key set" if coding_plan_key() else "set ZAI_API_KEY (GLM Coding Plan key)",
                "limits": None, "note": "Z.ai GLM Coding Plan via Claude Code at %s (own config dir)." % (os.environ.get("GLM_BASE_URL") or ENDPOINT)}
