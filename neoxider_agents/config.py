"""Small opt-in user configuration; reading defaults never writes a config file."""
import json
import os
from pathlib import Path

KEYS = ("engine", "model", "effort", "auto_clean_days", "chat_retention_days", "max_running")
NUMERIC_KEYS = ("auto_clean_days", "chat_retention_days", "max_running")
KEY_HINT = ", ".join(KEYS)
DEFAULT_CHAT_RETENTION_DAYS = 60


def chat_retention_days():
    """Use the local setting or the built-in default; invalid config fails closed."""
    try:
        raw = read().get("chat_retention_days", "")
        if not raw:
            return DEFAULT_CHAT_RETENTION_DAYS
        return int(raw) if raw.isdecimal() and len(raw) <= 6 else 0
    except (ValueError, OSError):
        return 0


class NoInstalledEngine(ValueError):
    pass


def config_path():
    if os.environ.get("AGENT_CONFIG"):
        return Path(os.environ["AGENT_CONFIG"]).expanduser()
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "neoxider-agents/config.json"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "neoxider-agents/config.json"


def read():
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ValueError("cannot read config %s; fix its JSON or set AGENT_CONFIG to another file" % path) from error
    if not isinstance(data, dict) or any(key not in KEYS or not isinstance(value, str) or "\n" in value or "\r" in value for key, value in data.items()):
        raise ValueError("invalid config %s; use string keys %s" % (path, KEY_HINT))
    return data


def installed_engine():
    # Same executable detection as doctor, without subprocess/version/auth probes.
    from .providers import ENGINES, executable
    found = []
    for engine in ENGINES:
        try:
            executable(engine)
            found.append(engine)
        except (OSError, ValueError):
            pass
    if "claude" in found:
        return "claude"
    if found:
        return found[0]
    raise NoInstalledEngine("no agent CLI found; install one with neoxider install ENGINE (codex, claude, kimi, opencode, gemini, devin or junie), then use neoxider config set engine ENGINE")


def launch_options(opts):
    result = dict(opts)
    data = read()
    configured_engine = os.environ.get("AGENT_ENGINE") or data.get("engine")
    engine = result.get("engine") or configured_engine or installed_engine()
    result["engine"] = engine
    use_defaults = not configured_engine or configured_engine == engine
    for key in ("model", "effort"):
        if key not in result and use_defaults:
            result[key] = os.environ.get("AGENT_" + key.upper()) or data.get(key, "")
    result.setdefault("dir", os.getcwd())
    return result


def command(args):
    if not args or args[0] not in ("get", "set", "list"):
        raise ValueError("config: use neoxider config get KEY, set KEY VALUE, or list")
    action = args[0]
    if action == "list":
        if len(args) != 1:
            raise ValueError("config list: remove extra arguments")
        print(json.dumps(read(), ensure_ascii=False, indent=2))
        return 0
    if len(args) != (3 if action == "set" else 2):
        raise ValueError("config %s: use neoxider config %s KEY%s" % (action, action, " VALUE" if action == "set" else ""))
    key = args[1]
    if key not in KEYS:
        raise ValueError("unknown config key '%s'; use %s" % (key, KEY_HINT))
    data = read()
    if action == "get":
        print(chat_retention_days() if key == "chat_retention_days" else data.get(key, ""))
        return 0
    value = args[2]
    if "\n" in value or "\r" in value:
        raise ValueError("config values must be one line; remove the newline")
    if key in NUMERIC_KEYS and value and not (value.isdigit() and len(value) <= 6):
        raise ValueError("config %s must be a whole number of 0 or more (0 = off)" % key)
    if key == "engine":
        import re
        provider_root = Path(os.environ.get("AGENT_PROVIDER_DIR") or Path(__file__).resolve().parents[1] / "providers")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value) or not (provider_root / value / "provider.py").is_file():
            raise ValueError("unknown engine '%s'; use neoxider provider-info ENGINE to inspect an installed provider" % value)
    from .state import Lock, atomic_write
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with Lock(path):
        data = read()
        data[key] = value
        atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    print("%s=%s" % (key, value))
    return 0
