"""JetBrains Junie CLI through its non-interactive mode (neoxider_agents.junie_cli).

Tasks run `junie --input-format text --output-format json-stream` with the prompt on stdin and
`--session-id` for follow-ups. `acp_server` (`junie --acp=true`) stays for ACP clients; on accounts
without an IDE licence that server refuses every prompt, so tasks no longer use it.

On Windows `junie` is a managed `junie.bat` shim that picks a version from %JUNIE_DATA%\\current and
starts versions\\<version>\\junie\\junie.exe; a batch file cannot be launched without a command shell,
so the provider reads the same files and starts that junie.exe itself.
"""
import os
from pathlib import Path
import sys
from neoxider_agents.providers import BaseProvider, ROOT, capture, executable, which_native

DEFAULT_MODEL = "junie-lite"


def junie_data():
    if os.environ.get("JUNIE_DATA_DIR"):
        return Path(os.environ["JUNIE_DATA_DIR"])
    if os.environ.get("JUNIE_DATA"):
        return Path(os.environ["JUNIE_DATA"])
    return Path.home() / ".local" / "share" / "junie"


def managed_executable(data=None):
    """junie.exe of the version the managed shim would start, or None."""
    data = Path(data or junie_data())
    version = os.environ.get("JUNIE_VERSION", "").strip()
    if not version:
        try:
            version = (data / "current").read_text(encoding="utf-8-sig").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            return None
    if not version or any(part in ("", ".", "..") for part in Path(version).parts) or len(Path(version).parts) != 1:
        return None
    name = "junie.exe" if os.name == "nt" else "junie"
    candidate = data / "versions" / version / "junie" / name
    return str(candidate) if candidate.is_file() else None


def junie_argv():
    override = os.environ.get("AGENT_JUNIE_BIN")
    if override:
        return executable("junie")
    found = which_native("junie")
    if os.name == "nt" and found and Path(found).suffix.lower() in (".bat", ".cmd"):
        managed = managed_executable()
        if managed:
            return [managed]
    if os.name == "nt" and not found:
        managed = managed_executable()
        if managed:
            return [managed]
    return executable("junie")


class Provider(BaseProvider):
    engine = "junie"
    supports_interrupt = False
    supports_steer = False

    def resolve(self, model="", effort=""):
        # Junie takes the effort as its own `--effort` flag (valid values depend on the model,
        # see `junie list-models`); without it gpt-6-luna and gpt-6.2-sol run at their default `low`.
        # Default model: Junie Lite (GPT-6 Luna), the one model an unlicensed account can use. With no -f
        # the adapter picks the model's highest effort from `junie list-models` (owner's rule: maximum).
        return {"default": ""}.get(model, model) or DEFAULT_MODEL, effort

    def acp_server(self, model="", chat_only=False, cwd=""):
        args = junie_argv() + ["--acp=true", "--skip-update-check"]
        if model:
            args += ["--model", model]
        env = dict(os.environ)
        if cwd:
            env["EJ_RUNNER_PWD"] = str(cwd)
        return args, env

    def command(self, model, effort, cwd, session="", chat_only=False):
        junie_argv()  # a missing CLI fails here, before a task is created
        from neoxider_agents.junie_cli import mcp_flags
        mcp_flags(str(cwd), os.environ)  # an unknown AGENT_JUNIE_LEAN_MCP name fails here too
        # The non-interactive CLI, not ACP: Junie's ACP server refuses prompts ("No models are currently
        # available for submission") on accounts without an IDE licence, Junie Lite included.
        args = [sys.executable, "-u", "-m", "neoxider_agents.junie_cli", "--cwd", str(cwd), "--model", model]
        if effort:
            args += ["--effort", effort]
        if session:
            args += ["--session", session]
        if chat_only or os.environ.get("AGENT_CHAT_ONLY") == "1":
            args += ["--chat-only"]
        return args, {"PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT)}

    def doctor(self):
        try:
            base = junie_argv()
        except FileNotFoundError:
            return {"engine": self.engine, "version": "NOT_FOUND", "available": False, "login": "", "limits": None, "note": ""}
        except (OSError, ValueError):
            return {"engine": self.engine, "version": "?", "available": None, "login": "", "limits": None,
                    "state": "error", "note": "executable resolution failed"}
        code, raw = capture(base + ["--version", "--skip-update-check"])
        lines = [line for line in (raw or "").splitlines() if "version" in line.lower() and "log file" not in line.lower()]
        if code or not lines:
            return {"engine": self.engine, "version": "?", "available": None, "login": "", "limits": None,
                    "state": "timeout" if code == 124 else "error", "note": "CLI version probe did not succeed"}
        authed = bool(os.environ.get("JUNIE_API_KEY")) or (Path.home() / ".junie").is_dir()
        return {"engine": self.engine, "version": lines[-1].split(":", 1)[-1].strip(), "available": True,
                "login": "configured" if authed else "login required: run junie, or set JUNIE_API_KEY", "limits": None,
                "note": "Junie ACP; update with `neoxider update junie`."}
