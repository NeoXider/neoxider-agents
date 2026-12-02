"""Install and update the agent CLIs themselves: `neoxider install ENGINE...`, `neoxider update [ENGINE...|--all]`.

Each engine has its vendor's own install route. An update follows how the CLI was installed:
- a CLI under npm's global prefix is updated with `npm install -g PACKAGE@latest`;
- otherwise its own self-update command (`claude update`, `kimi upgrade`, ...) when its `--help` lists it;
- otherwise the vendor installer runs again, which installs the latest release.

Nothing runs without being printed first; `--dry-run` prints the plan only. glm has no binary of its own
(it runs Claude Code against Z.ai), so it installs and updates Claude Code.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from .providers import ENGINES, capture, executable

POWERSHELL = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command"]

# Vendor install routes (checked 2026-12-02 against each vendor's install page). `script` is the official
# installer for Windows (PowerShell) and POSIX (sh); `package` the official npm package, when there is one;
# `update` the CLI's own self-update subcommand; `prefer` the route a fresh install takes by default.
RECIPES = {
    "codex": {"package": "@openai/codex", "update": ["update"], "prefer": "script",
              "script": {"nt": "irm https://chatgpt.com/codex/install.ps1 | iex", "posix": "curl -fsSL https://chatgpt.com/codex/install.sh | sh"}},
    "claude": {"package": "@anthropic-ai/claude-code", "update": ["update"], "prefer": "script",
               "script": {"nt": "irm https://claude.ai/install.ps1 | iex", "posix": "curl -fsSL https://claude.ai/install.sh | bash"}},
    "kimi": {"package": "@moonshot-ai/kimi-code", "update": ["upgrade"], "prefer": "script",
             "script": {"nt": "irm https://code.kimi.com/kimi-code/install.ps1 | iex", "posix": "curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash"}},
    "opencode": {"package": "@opencode/cli", "update": ["upgrade"], "prefer": "npm",
                 "script": {"posix": "curl -fsSL https://opencode.ai/install | bash"}},
    "gemini": {"package": "@google/gemini-cli", "update": ["update"], "prefer": "npm", "script": {}},
    "devin": {"package": None, "update": ["update"], "prefer": "script",
              "script": {"nt": "irm https://static.devin.ai/cli/setup.ps1 | iex", "posix": "curl -fsSL https://cli.devin.ai/install.sh | bash"}},
    "junie": {"package": "@jetbrains/junie", "update": ["update"], "prefer": "script",
              "script": {"nt": "iex (irm 'https://junie.jetbrains.com/install.ps1')", "posix": "curl -fsSL https://junie.jetbrains.com/install.sh | bash"}},
    "glm": {"via": "claude"},
}


def platform_key():
    return "nt" if os.name == "nt" else "posix"


def recipe(engine):
    if engine not in RECIPES:
        raise ValueError("unknown engine '%s'; known: %s" % (engine, ", ".join(ENGINES)))
    entry = RECIPES[engine]
    return recipe(entry["via"]) if entry.get("via") else entry


def target_engine(engine):
    return RECIPES.get(engine, {}).get("via") or engine


def installed_path(engine):
    try:
        if engine == "junie":
            # The managed junie.bat shim resolves to a versioned junie.exe (providers/junie/provider.py).
            from .providers import get_provider
            get_provider("junie")
            return sys.modules["neoxider_provider_junie"].junie_argv()[0]
        return executable(engine)[0]
    except (OSError, ValueError, ImportError, AttributeError):
        return ""


def npm_command():
    return shutil.which("npm")


def npm_global_root():
    """npm's global prefix (the folder its global CLIs are linked in), or ""."""
    npm = npm_command()
    if not npm:
        return ""
    code, text = capture([npm, "prefix", "-g"], timeout=20)
    return text.strip().splitlines()[-1] if code == 0 and text.strip() else ""


def under(path, root):
    try:
        return bool(path and root) and Path(path).resolve().is_relative_to(Path(root).resolve())
    except AttributeError:  # Python 3.8
        resolved, base = str(Path(path).resolve()).lower(), str(Path(root).resolve()).lower()
        return resolved == base or resolved.startswith(base.rstrip("\\/") + os.sep)
    except (OSError, ValueError):
        return False


def script_argv(source):
    return POWERSHELL + [source] if platform_key() == "nt" else ["sh", "-c", source]


def lists_subcommand(binary, words):
    """True when BINARY's --help names WORDS[0] as a command."""
    code, text = capture([binary, "--help"], timeout=20)
    return bool(text) and re.search(r"(?m)^\s+(?:\S+\s+)?%s\b" % re.escape(words[0]), text) is not None


def install_plan(engine, method=""):
    """[(description, argv)] that installs ENGINE (or its host CLI) by METHOD (npm|script|"" = vendor default)."""
    target = target_engine(engine)
    entry = recipe(engine)
    method = method or entry.get("prefer", "script")
    if method == "script" and not entry.get("script", {}).get(platform_key()):
        method = "npm"
    if method == "npm":
        if not entry.get("package"):
            raise ValueError("%s has no npm package; install it with --method script" % target)
        npm = npm_command()
        if not npm:
            raise ValueError("npm was not found: install Node.js, or use --method script")
        return [("%s from npm (%s)" % (target, entry["package"]), [npm, "install", "-g", entry["package"] + "@latest"])]
    if method == "script":
        return [("%s vendor installer" % target, script_argv(entry["script"][platform_key()]))]
    raise ValueError("--method must be npm or script")


def update_plan(engine):
    target = target_engine(engine)
    entry = recipe(engine)
    path = installed_path(target)
    if not path:
        return install_plan(engine)
    if entry.get("package") and under(path, npm_global_root()):
        return [("%s from npm (%s)" % (target, entry["package"]), [npm_command(), "install", "-g", entry["package"] + "@latest"])]
    if entry.get("update") and lists_subcommand(path, entry["update"]):
        # Junie updates through its managed shim, which owns the versions folder and `current`.
        shim = shutil.which("junie") if target == "junie" else ""
        return [("%s self-update" % target, [shim or path] + entry["update"])]
    if entry.get("script", {}).get(platform_key()):
        return [("%s vendor installer (no self-update)" % target, script_argv(entry["script"][platform_key()]))]
    if entry.get("package") and npm_command():
        return [("%s from npm (%s)" % (target, entry["package"]), [npm_command(), "install", "-g", entry["package"] + "@latest"])]
    raise ValueError("no update route for %s on this platform" % target)


def version_of(engine):
    path = installed_path(target_engine(engine))
    if not path:
        return ""
    code, text = capture([path, "--version"], timeout=20)
    lines = [line for line in (text or "").splitlines() if line.strip() and "log file" not in line.lower()]
    return lines[-1].strip() if code == 0 and lines else "?"


def run_plan(plan, runner=None):
    runner = runner or (lambda argv: subprocess.call(argv))
    for description, argv in plan:
        print("+ %s: %s" % (description, " ".join(argv)), flush=True)
        code = runner(argv)
        if code:
            return code
    return 0


def command(name, opts, args, runner=None):
    dry = bool(opts.get("--dry-run") or opts.get("-n"))
    method = opts.get("method", "")
    if name == "update" and opts.get("--all"):
        if args:
            raise ValueError("update: --all cannot be combined with engine names")
        args = [engine for engine in ENGINES if engine != "glm" and installed_path(engine)]
    if not args:
        raise ValueError("%s: needs ENGINE... (%s)%s" % (name, ", ".join(ENGINES), " or --all" if name == "update" else ""))
    seen, failures = set(), 0
    for engine in args:
        target = target_engine(engine)
        if target in seen:
            continue
        seen.add(target)
        if name == "install" and installed_path(target) and not opts.get("--force"):
            print("%s is already installed (%s); `neoxider update %s` updates it" % (target, version_of(target) or "?", engine))
            continue
        plan = install_plan(engine, method) if name == "install" else update_plan(engine)
        if dry:
            for description, argv in plan:
                print("would run %s: %s" % (description, " ".join(argv)))
            continue
        before = version_of(target)
        code = run_plan(plan, runner)
        after = version_of(target)
        if code:
            failures += 1
            print("%s: %s failed (exit %s)" % (target, name, code), file=sys.stderr)
        else:
            print("%s: %s" % (target, ("%s -> %s" % (before, after)) if before and before != after else (after or "done")))
        if engine == "glm" and not os.environ.get("ZAI_API_KEY") and not os.environ.get("GLM_API_KEY"):
            print("glm: set ZAI_API_KEY to your Z.ai API key before `neoxider run -e glm`")
    return 1 if failures else 0
