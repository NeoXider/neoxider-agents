#!/usr/bin/env python3
"""Minimalist local web GUI over agent.sh — one dashboard for all CLI providers.

Run:  agent.sh gui [port] [--lan] [--token SECRET]   (or: python gui.py [port] ...)
Opens http://127.0.0.1:8765 by default -- a stable port so a browser tab can stay pinned
across restarts. Override with $AGENT_GUI_PORT or an explicit [port] arg.
Zero dependencies (stdlib).

LOOPBACK BY DEFAULT, AND A TOKEN IS MANDATORY OFF IT. Unlike openai_server.py (a text-only
completion bridge, safe enough to expose on a LAN), this panel LAUNCHES REAL SUBAGENTS: every
`run`/`reply` it starts inherits the provider's full-auto mode (`--dangerously-skip-permissions`,
`--sandbox danger-full-access`, `--yolo`, `--auto`) in any directory the caller names. Reachable
from the network without authentication, that is unauthenticated remote code execution on this
machine, so `--lan` REFUSES TO START without `--token SECRET` (or $AGENT_GUI_TOKEN). The token is
accepted as `?token=` (once -- it is then stored in a cookie), an `X-Agent-Token` header, or the
`agent_gui_token` cookie. When configured, the token is required even on loopback (including behind
a reverse proxy); tokenless loopback POSTs enforce JSON plus same-origin browser headers.

The backend reads <name>.meta / <name>.log directly (fast, no parsing of `list`'s text),
while actions (run/reply/doctor) invoke the Python core so all the logic lives in one place.
Provider metadata (label/models/limits) is glob-loaded from providers/*/provider.json, and
per-provider info (version/login/rate limits) is fetched by shelling out to
`agent.sh provider-info <engine>` — the plugin's own provider.py owns that logic, gui.py
does not hardcode any per-engine behavior.
"""
import hashlib, ipaddress, json, math, logging, os, re, sys, time, subprocess, socket, urllib.parse, urllib.request, glob, threading, tempfile, shutil, uuid
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import openai_server as _bridge_runtime
import activity as _activity
from neoxider_agents.logs import enabled as _logs_enabled, prune_task as _prune_task, retention_seconds
from neoxider_agents.state import Store as _StateStore, native_path
from neoxider_agents.config import chat_retention_days
from neoxider_agents import events as _events, message_receipts as _message_receipts
from neoxider_agents.transcript import strip_neoxider_suffix as _strip_neoxider_suffix, split_messages as _split_messages

# Opt-in diagnostics, same convention as openai_server.py: quiet (WARNING) unless AGENT_LOG_LEVEL
# says otherwise -- request lines at DEBUG, a bridge kill that could not go through at WARNING,
# expected failed health probes / stale-registry cleanups at DEBUG. Never logged anywhere:
# request bodies, prompts, answers, auth headers, the GUI token or API keys.
LOG = logging.getLogger("neoxider.gui")
if not LOG.handlers:  # a re-import must not stack duplicate handlers
    _lh = logging.StreamHandler()  # stderr
    _lh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(_lh)
try:
    LOG.setLevel(os.environ.get("AGENT_LOG_LEVEL", "WARNING").upper())
except ValueError:  # garbage in AGENT_LOG_LEVEL -> stay quiet rather than refuse to start
    LOG.setLevel(logging.WARNING)
LOG.propagate = False

def to_git_bash_path(p):
    """C:/Git/CoreAI or C:\\Git\\CoreAI -> /c/Git/CoreAI — the canonical form agent.sh
    (git-bash) itself stores as dir= in .meta. Without this, GUI-launched tasks would be
    grouped separately from CLI-launched tasks in the same folder (different keys for the
    same directory)."""
    p = (p or "").replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    return "/%s/%s" % (m.group(1).lower(), m.group(2)) if m else p

HERE = os.path.dirname(os.path.abspath(__file__))
# Invoke the Python core directly; no shell or Windows bash selection.
SK = os.path.join(HERE, "agent.py")
HTML = os.path.join(HERE, "gui.html")
STATIC_DIR = os.path.join(HERE, "static")
LOCALES_DIR = os.path.join(HERE, "locales")
PROVIDERS_DIR = os.path.join(HERE, "providers")
PYTHON = sys.executable
BASH = PYTHON  # Historical integrations imported this launcher executable name.
LOGDIR = os.environ.get("AGENT_CLI_LOGS") or os.path.expanduser("~/.claude/agent-cli-logs")
PROJECTS_FILE = os.path.join(LOGDIR, "projects.json")
BRIDGES_DIR = os.path.join(LOGDIR, "bridges")
DOCTOR_CACHE_FILE = os.path.join(LOGDIR, "gui-doctor-cache.json")
GUI_DIALOG_SCOPE = uuid.uuid4().hex
STALE_SEC = int(os.environ.get("AGENT_STALE_SEC") or 300)
MAX_BODY_BYTES = 10 * 1024 * 1024
DEFAULT_WAIT_TIMEOUT = 60.0
WAIT_TIMEOUT_CAP = 300.0
_PROJECTS_LOCK = threading.Lock()
_SPAWN_LOCK = threading.Lock()
_SPAWNED = {}  # Only Popen objects created here; never a foreign PID/terminal sweep.
_PROMPT_FILES = {}  # Private file -> owned directory, transferred to the spawned waiter.
PROMPT_BODY_CAP = 1024 * 1024
FLEET_TASK_CAP = 200
FLEET_JSON_CAP = 512 * 1024
EVENT_BODY_CAP = 4096
TASKS_PAGE_DEFAULT = 200
TASKS_PAGE_CAP = 1000
DIALOG_RECORDS_DEFAULT = 200
DIALOG_RECORDS_CAP = 1000
STOP_TIMEOUT_SEC = 120  # generous bound: ~2x the owner's <=45s stop-recording window + slack
STORAGE_REPORT_TIMEOUT_SEC = 300  # GET /api/storage report only (stats every baseline on huge stores); free stays 120
_DRAIN_CAP_BYTES = 1024 * 1024  # bounded body drained before early POST rejections (B12)

_DEFAULT_PROVIDERS = {
    "codex":   {"label": "Codex", "models": ["5.5", "5.5-high", "spark"], "limits": "codex"},
    "claude":  {"label": "Claude", "models": ["sonnet", "opus", "haiku"], "limits": None},
    "kimi":    {"label": "Kimi Code", "models": ["k3", "k3-256k", "coding", "highspeed"], "limits": None},
    "opencode":{"label": "opencode", "models": [], "limits": None},
    "gemini":  {"label": "Gemini", "models": [], "limits": None},
    "devin":   {"label": "Devin", "models": [], "limits": None},
    "junie":   {"label": "Junie", "models": [], "limits": None},
    "glm":     {"label": "GLM (Z.ai Coding Plan)", "models": ["glm-5.3", "glm-5.3-flash"], "limits": None},
}
def load_providers():
    """Glob-load providers/*/provider.json for display metadata (label/models/default_model/
    limits-flag). Falls back to a small built-in default set if the providers/ dir is missing
    or empty, so the GUI still works from a partial checkout."""
    out = {}
    for pf in sorted(glob.glob(os.path.join(PROVIDERS_DIR, "*", "provider.json"))):
        name = os.path.basename(os.path.dirname(pf))
        try:
            with open(pf, encoding="utf-8") as f:
                out[name] = json.load(f)
        except Exception:
            continue
    return out or _DEFAULT_PROVIDERS
PROVIDERS = load_providers()
ENGINES = list(PROVIDERS.keys())

def provider_capabilities(engine):
    """C3 capabilities from the provider descriptor (providers/*/provider.json).
    Defaults mirror BaseProvider: interrupt/resume True, steer False (not in descriptors yet)."""
    desc = PROVIDERS.get(engine) or {}
    def flag(key, default):
        return desc[key] is True if key in desc else default
    return {"supports_interrupt": flag("supports_interrupt", True),
            "supports_steer": flag("supports_steer", False),
            "supports_resume": flag("supports_resume", True)}

def list_locales():
    """Scan locales/*.json for available UI languages -- dropping in one more file is
    enough to add a locale, no code change needed (the picker reads this list)."""
    out = []
    for lf in sorted(glob.glob(os.path.join(LOCALES_DIR, "*.json"))):
        code = os.path.splitext(os.path.basename(lf))[0]
        try:
            with open(lf, encoding="utf-8") as f:
                data = json.load(f)
            out.append({"code": code, "label": data.get("_label", code)})
        except Exception:
            continue
    return out

def _load_projects_unlocked():
    try:
        with open(PROJECTS_FILE, encoding="utf-8") as f:
            value = json.load(f)
            return value if isinstance(value, list) else []
    except Exception:
        return []

def load_projects():
    with _PROJECTS_LOCK:
        return _load_projects_unlocked()

def register_project(project_dir):
    """Locked read-modify-write used by both /api/project and /api/run."""
    tmp = ""
    try:
        with _PROJECTS_LOCK:
            projects = _load_projects_unlocked()
            if project_dir in projects:
                return projects
            projects.append(project_dir)
            os.makedirs(os.path.dirname(PROJECTS_FILE), exist_ok=True)
            tmp = "%s.tmp.%d.%d" % (PROJECTS_FILE, os.getpid(), threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(projects, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, PROJECTS_FILE)
            return projects
    except OSError:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return load_projects()


def safe_task_name(value):
    """Return a task basename safe for argv and files below LOGDIR, else ``None``.

    Task names are identifiers, never paths.  Reject Windows drives/UNC even when this module
    is tested on POSIX, all separators/traversal, control characters, and option-looking names.
    The final common-path check is deliberately repeated in ``safe_task_path`` at the boundary.
    """
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or len(name) > 128 or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) is None:
        return None
    return name


def safe_task_path(value, suffix, must_exist=False):
    """Resolve one task artifact under LOGDIR; never return a path outside that directory."""
    name = safe_task_name(value)
    if name is None or suffix not in (".log", ".meta", ".answer", ".original.prompt", ".activity.jsonl", ".md", ".dialog.jsonl", ".changes.json"):
        return None
    root = os.path.abspath(LOGDIR)
    path = os.path.abspath(os.path.join(root, name + suffix))
    try:
        if os.path.commonpath((root, path)) != root:
            return None
    except ValueError:
        return None
    if must_exist and not os.path.isfile(path):
        return None
    return path


def task_exists(name):
    return safe_task_path(name, ".meta", True) is not None or \
           safe_task_path(name, ".log", True) is not None

def task_state(name):
    """Effective state + raw meta for one task, for the /api/wait convenience endpoint --
    a lighter-weight lookup than list_tasks() since it only needs a single named task."""
    meta = read_meta(name)
    return eff_state(name, meta), meta


def live_meta(name, meta, store=None):
    """Meta overlaid with the heartbeat sidecar (C7): Store.live() wins per-key
    when the Store class provides it; absent/malformed/exceptions -> meta unchanged.
    Pre-merge Stores without live() cost no I/O. The default store is the cached
    _state_store() singleton, so loops never construct a Store per row."""
    if not isinstance(meta, dict):
        return {}
    try:
        live_fn = getattr(store or _state_store(), "live", None)
        if not callable(live_fn):
            return dict(meta)
        live = live_fn(name)
    except Exception:
        return dict(meta)
    if not isinstance(live, dict) or not live:
        return dict(meta)
    merged = dict(meta)
    merged.update(live)
    return merged


def activity_mtime(name, meta):
    """Use retained activity when a bounded raw log has expired or rotated."""
    meta = live_meta(name, meta)
    stamps = [0]
    try:
        epoch = float(meta.get("activity_epoch") or 0)
        if math.isfinite(epoch) and epoch > 0:
            stamps.append(epoch)
    except (TypeError, ValueError):
        pass
    for suffix in (".log", ".activity.jsonl"):
        path = safe_task_path(name, suffix)
        try:
            if path:
                stamps.append(os.path.getmtime(path))
        except OSError:
            pass
    return max(stamps)

def read_meta(name, store=None):
    d = {}
    name = safe_task_name(name)
    if name is None:
        return d
    path = safe_task_path(name, ".meta")
    if path is None:
        return d
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    d[k] = v
    except OSError:
        pass
    if d:
        try:
            _prune_task(store or _StateStore(LOGDIR), name, d)
        except OSError:
            # A read-only/busy state directory must not break the panel's read path.
            pass
    return d

def _win_pid_alive(pid):
    """Windows process liveness WITHOUT os.kill: on Windows python's os.kill(pid, 0) does NOT
    probe, it calls TerminateProcess -- using it as a liveness check would kill the task it asks
    about. OpenProcess+GetExitCodeProcess is the read-only equivalent."""
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE, ERROR_ACCESS_DENIED = 0x1000, 259, 5
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
    if not h:
        return k32.GetLastError() == ERROR_ACCESS_DENIED  # exists, just not queryable by us
    try:
        code = ctypes.c_ulong()
        if k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return True
    finally:
        k32.CloseHandle(h)

def pid_alive(meta):
    """True / False / None (= unknown, e.g. a .meta written by an older version with no winpid).
    agent.sh records BOTH pid= (its own msys/unix pid) and winpid= (the Windows pid of the very
    same process) precisely so this side can check the same process the CLI checks."""
    if meta.get("core_version") and meta.get("pid_start"):
        from neoxider_agents.lifecycle import owner_alive
        return owner_alive(meta)
    if os.name == "nt":
        wp = str(meta.get("winpid") or "").strip()
        if not wp.isdigit():
            return None
        try:
            return _win_pid_alive(int(wp))
        except Exception:
            return None
    p = str(meta.get("pid") or "").strip()
    if not p.isdigit():
        return None
    try:
        os.kill(int(p), 0)          # POSIX only: signal 0 is a real, harmless probe there
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return None

_STATE_STORE_CACHE = {}

def _state_store():
    store = _STATE_STORE_CACHE.get(LOGDIR)
    if store is None:
        store = _StateStore(LOGDIR)
        _STATE_STORE_CACHE[LOGDIR] = store
    return store

def eff_state(name, meta=None, _log_mtime=None, _nowt=None):
    """Effective task state via the core lifecycle (single source of truth, B3).

    Accepts the legacy ``eff_state(meta, log_mtime, nowt)`` call shape too, but the
    derivation is always ``lifecycle.effective()`` (which reconcile-persists dead
    owners); the extra legacy args are ignored."""
    if isinstance(name, dict):
        meta, name = name, str(name.get("name") or "unknown-task")
    if not isinstance(meta, dict):
        meta = {}
    from neoxider_agents.lifecycle import effective
    return effective(_state_store(), name, meta)

# states that mean "this task has not finished yet" (used by /api/wait and the SSE log stream)
LIVE_STATES = ("running", "idle")

def clamp_wait_timeout(raw, default=DEFAULT_WAIT_TIMEOUT, cap=WAIT_TIMEOUT_CAP):
    """Finite seconds in [0, cap] from an untrusted ?timeout= value; garbage/NaN -> default."""
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return default
    if math.isnan(t):
        return default
    if not math.isfinite(t):
        return cap if t > 0 else 0.0
    return min(max(t, 0.0), cap)

def first_prompt(name):
    """First line of the first PROMPT — used as the "chat" title in the tree."""
    path = safe_task_path(name, ".original.prompt")
    try:
        if path:
            with open(path, encoding="utf-8", errors="replace") as handle:
                title = " ".join(handle.read(512).split())
                if title:
                    return _activity.redact(title)[:90]
    except OSError:
        pass
    # Legacy logs lack the original-prompt sidecar. A list poll only needs a
    # short prefix, even when the retained transcript is hundreds of megabytes.
    path = safe_task_path(name, ".log")
    if path:
        try:
            with open(path, "rb") as handle:
                prefix = handle.read(16 * 1024).decode("utf-8", "replace")
            prompt = re.search(r"(?m)^\s*> (?:PROMPT|ANSWER):[ \t]*\r?$", prefix)
            if prompt:
                text = prefix[prompt.end():].split("----------", 1)[0]
                return _activity.redact(" ".join(text.split()))[:90]
        except OSError:
            pass
    return ""

ACT_BY_STATE = {"done": "✅", "waiting": "⏳", "error": "❌", "stalled": "⚠️", "stopped": "⏹",
                "limited": "⚠️", "silent": "⏱"}
ACT_RULES = [  # for running — based on the log's last line: what it's doing right now
    (("read", "open", "cat ", "grep", "ls "), "📖"),
    (("edit", "appl", "writ", "patch", "creat", "wrote"), "✏️"),
    (("test", "pytest", "npm test", "dotnet test"), "🧪"),
    (("run", "exec", "$ ", "bash", "compil", "build"), "🔧"),
    (("token", "usage"), "🧮"),
]
# TOPIC_RULES: task topic guessed from the first prompt's text. Keyword lists intentionally
# include Russian keywords (исправ/почин/etc.) alongside English ones, since chats may be in
# either language — these are matched data, not comments, so they stay untranslated.
TOPIC_RULES = [
    (("fix", "bug", "race", "crash", "исправ", "почин"), "🐛"),
    (("readme", "doc", "docs", "документ", "коммент"), "📖"),
    (("test", "тест", "spec"), "🧪"),
    (("refactor", "cleanup", "рефактор", "упрост"), "♻️"),
    (("audit", "review", "check", "verify", "аудит", "провер"), "🔍"),
    (("ui", "uitk", "panel", "window", "layout", "интерфейс"), "🎨"),
    (("benchmark", "perf", "бенчмарк"), "📊"),
    (("security", "secret", "token", "безопас"), "🔒"),
    (("add", "create", "implement", "feature", "добав", "созда", "реализ"), "✨"),
]

def activity_emoji(name, state, activity=None):
    if state in ACT_BY_STATE:
        return ACT_BY_STATE[state]
    if state in LIVE_STATES:   # idle is still a live task, just a quiet one
        if activity is None:
            activity = _activity.summary(os.path.join(LOGDIR, name + ".log"))
        kind = activity.get("kind")
        known = {"read": "📖", "edited": "✏️", "created": "✏️", "command": "🔧", "thinking": "💭"}
        if kind in known:
            return known[kind]
        log_path = safe_task_path(name, ".log")
        tail = _activity.read_tail_snapshot(Path(log_path), 8192)[0] if log_path else []
        last = next((l.lower() for l in reversed(tail) if l.strip()), "")
        for kws, em in ACT_RULES:
            if any(k in last for k in kws):
                return em
        return "💭"
    return "•"

def topic_emoji(title):
    t = (title or "").lower()
    for kws, em in TOPIC_RULES:
        if any(k in t for k in kws):
            return em
    return "📝"

def queued_messages(name):
    """Include claimed messages while a resume is in flight; ignore atomic-write temp files."""
    if safe_task_name(name) is None:
        return 0
    try:
        with os.scandir(os.path.join(LOGDIR, name + ".inbox")) as entries:
            return sum(1 for entry in entries if entry.is_file() and
                       re.fullmatch(r"\d+\.msg(?:\.inflight)?", entry.name))
    except OSError:
        return 0


def task_started_at(meta):
    for key in ("task_started_epoch", "started_epoch"):
        try:
            stamp = float(meta.get(key, ""))
        except (TypeError, ValueError):
            continue
        if math.isfinite(stamp) and stamp > 0:
            return stamp
    return _ts_epoch(meta.get("started", ""))


def task_age(meta, now):
    stamp = task_started_at(meta)
    return max(0, int(now - stamp)) if stamp is not None else None


def task_paths(name, meta, files=None):
    def exists(suffix):
        return suffix in files if files is not None else safe_task_path(name, suffix, True) is not None

    directory = meta.get("dir", "")
    journal = next((suffix for suffix in (".md", ".activity.jsonl", ".answer", ".meta") if exists(suffix)), None)
    return {"workdir": os.path.abspath(native_path(directory)) if directory else "",
            "log": safe_task_path(name, ".log"), "log_available": exists(".log"),
            "journal": safe_task_path(name, journal) if journal else ""}


def recent_task_activity(name, meta, count=1):
    """Use retained events, wrapper activity metadata and the live log tail as evidence."""
    meta = live_meta(name, meta)
    log = Path(safe_task_path(name, ".log"))
    digest, digest_mtime, digest_size = _activity.read_tail_snapshot(log.with_suffix(".activity.jsonl"), 8192)
    records = []

    def add(stamp, kind, detail):
        if detail:
            records.append({"epoch": stamp, "kind": kind, "detail": detail[:240]})

    def tail_events(lines, mtime, limit):
        found = 0
        for line in reversed(lines):
            for stamp, kind, detail, _ in reversed(list(_activity.entries((line,), mtime))):
                add(stamp, kind, detail)
                found += 1
                if found >= limit:
                    return

    tail_events(digest, digest_mtime, count)
    try:
        stamp = float(meta.get("activity_epoch") or 0)
    except ValueError:
        stamp = 0
    detail = _activity.compact(meta.get("last_activity") or "", 240)
    if detail and math.isfinite(stamp) and stamp > 0:
        kind = detail.partition(" ")[0]
        add(stamp, kind if kind in ("read", "edited", "created", "command", "tool", "thinking", "text", "error", "retry")
            else "activity", detail)
    try:
        raw_mtime = log.stat().st_mtime
    except OSError:
        raw_mtime = 0
    if raw_mtime and (not records or not digest_size or raw_mtime > max(row["epoch"] for row in records) + 1):
        lines, raw_mtime, _ = _activity.read_tail_snapshot(log, 8192)
        if _OUT_MARK in lines:
            last_marker = max(i for i, line in enumerate(lines) if line == _OUT_MARK)
            lines = lines[last_marker + 1:]
        elif any(line in ("> PROMPT:", "> ANSWER:") for line in lines):
            lines = []
        prefix = "[agent-activity] "
        tail_events([line[len(prefix):] if line.startswith(prefix) else line for line in lines
                     if line.strip() and not line.startswith("session id: ")], raw_mtime, count)
    unique = {}
    for row in sorted(records, key=lambda row: row["epoch"], reverse=True):
        unique.setdefault(row["detail"], row)
    return list(unique.values())[:count]


_TASK_LIST_CACHE = (None, {})
_TASK_LIST_SUFFIX = re.compile(r"^(.+)(\.activity\.jsonl|\.original\.prompt|\.meta|\.log|\.inbox|\.answer|\.md)$")


def _all_task_rows():
    global _TASK_LIST_CACHE
    nowt = time.time()
    artifacts, out, cached = {}, [], {}
    root, previous = _TASK_LIST_CACHE
    log_ttl = retention_seconds()
    if root != LOGDIR:
        previous = {}
    try:
        store = _StateStore(LOGDIR)
        store.maybe_expire_chats()
    except OSError:
        store = None
    try:
        with os.scandir(LOGDIR) as entries:
            for entry in entries:
                match = _TASK_LIST_SUFFIX.fullmatch(entry.name)
                if match is None:
                    continue
                name, suffix = match.groups()
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                artifacts.setdefault(name, {})[suffix] = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return []
    for name, files in artifacts.items():
        if ".meta" not in files or safe_task_name(name) is None:
            continue
        hit = previous.get(name)
        if hit and hit[0] == files:
            _, row, sampled, retained = hit
            log_stamp = files.get(".log", (0, 0))[0] / 1e9
            if log_stamp and not retained and nowt - log_stamp >= log_ttl:
                hit = None
        if hit and hit[0] == files:
            last = row["last_activity"]
            out.append(dict(row, idle_sec=int(nowt - row["updated"]),
                            last_activity=dict(last, age_sec=last["age_sec"] + int(nowt - sampled)) if last else {}))
            cached[name] = hit
            continue
        meta = read_meta(name, store)
        logp = os.path.join(LOGDIR, name + ".log")
        if ".log" in files and not os.path.isfile(logp):
            files.pop(".log")
        lm = activity_mtime(name, meta) or files[".meta"][0] / 1000000000
        st = eff_state(name, meta)
        title = first_prompt(name)
        recent = recent_task_activity(name, meta) if meta.get("state") in LIVE_STATES else []
        activity = (dict(recent[0], age_sec=max(0, int(nowt - recent[0]["epoch"])))
                    if recent else _activity.summary(logp) if meta.get("state") not in LIVE_STATES else {})
        started = task_started_at(meta)
        row = {
            "name": name,
            "state": st,
            "capabilities": provider_capabilities(meta.get("engine", "")),
            "engine": meta.get("engine", "?"),
            "model": meta.get("model", "?"),
            "model_resolved": meta.get("resolved_model") or None,
            "effort": meta.get("effort"),
            "dir": meta.get("dir", ""),
            "parent": meta.get("parent", ""),
            "handoff_from": meta.get("handoff_from", ""),
            "handoff_to": meta.get("handoff_to", ""),
            "title": title,
            "act": activity_emoji(name, st, activity),
            "topic": topic_emoji(title),
            "files": meta.get("files", "0"),
            "exit": meta.get("exit", ""),
            "session": (meta.get("session", "") or "")[:8],
            "started": meta.get("started", ""),
            "started_at": started,
            "age_sec": max(0, int(nowt - started)) if st in LIVE_STATES and started is not None else None,
            "kind": meta.get("kind", ""),  # "api-test" for agent.sh test-api tasks, else ""
            "timeout": meta.get("timeout", ""),  # set when the step watchdog killed the task (exit 124)
            "reason": _activity.redact(meta.get("reason", ""))[:500],
            "idle_sec": int(nowt - lm) if lm else None,
            "updated": lm,
            "queued": queued_messages(name),
            "last_activity": activity,
            "paths": task_paths(name, meta, files),
        }
        out.append(row)
        # Live rows need process checks. Settled rows can reuse parsed metadata
        # and transcript summaries until an artifact changes or the log expires.
        if meta and meta.get("state") not in LIVE_STATES:
            cached[name] = (files, dict(row), nowt, _logs_enabled(meta.get("keep_logs", "0")))
    _TASK_LIST_CACHE = (LOGDIR, cached)
    out.sort(key=lambda t: t["updated"] or 0, reverse=True)
    return resolve_tree(out)


def _page_params(limit, offset):
    try:
        limit = TASKS_PAGE_DEFAULT if limit is None else int(limit)
    except (TypeError, ValueError):
        limit = TASKS_PAGE_DEFAULT
    try:
        offset = 0 if offset is None else int(offset)
    except (TypeError, ValueError):
        offset = 0
    return max(0, min(limit, TASKS_PAGE_CAP)), max(0, offset)


def task_list_page(limit=TASKS_PAGE_DEFAULT, offset=0, older_than=None):
    """Live tasks always (first page only) + newest settled page. ``offset`` pages
    settled tasks only, newest-updated first; ``next_offset`` continues older.
    ``older_than`` is an accepted alias cursor (epoch of the last settled row of
    the previous page, or a small integer offset); explicit ``offset`` wins."""
    rows = _all_task_rows()
    live = [r for r in rows if r["state"] in LIVE_STATES]
    settled = [r for r in rows if r["state"] not in LIVE_STATES]
    if offset is None and older_than is not None:
        raw = str(older_than).strip()
        if re.fullmatch(r"\d{1,6}", raw):
            offset = int(raw)
        else:
            try:
                cursor = float(raw)
            except ValueError:
                cursor = 0.0
            offset = sum(1 for r in settled if (r["updated"] or 0) >= cursor)
    limit, offset = _page_params(limit, 0 if offset is None else offset)
    page = settled[offset:offset + limit]
    selected = (live + page) if offset == 0 else list(page)
    selected.sort(key=lambda t: t["updated"] or 0, reverse=True)
    consumed = offset + len(page)
    has_more = consumed < len(settled)
    return {"tasks": selected, "limit": limit, "offset": offset,
            "total_tasks": len(rows), "live_count": len(live),
            "settled_count": len(settled), "has_more_older": has_more, "has_older": has_more,
            "older_than": page[-1]["updated"] if (page and has_more) else None,
            "next_offset": consumed if has_more else None}


def list_tasks(limit=TASKS_PAGE_DEFAULT, offset=0):
    return task_list_page(limit, offset)["tasks"]


def resolve_tree(tasks):
    """Annotate each task row for the subagent tree, in place, and return the list.

    tree_parent    -- the parent to nest under ("" = a root), always an existing task;
    parent_missing -- meta names a parent that is not a task here (deleted, pruned, or an
                      external orchestrator id): the row is shown as a root with a hint;
    parent_cycle   -- the row's parent chain loops back (A->B->A); the loop is cut at its
                      lexically smallest member, which becomes a root;
    depth          -- 0 for roots. Arbitrary depth; never recursion, never an endless walk."""
    rows = {t["name"]: t for t in tasks}
    up = {}
    for t in tasks:
        p = t.get("parent") or ""
        t["parent_missing"] = bool(p) and p not in rows
        t["parent_cycle"] = False
        up[t["name"]] = p if p in rows and p != t["name"] else ""
        t["parent_cycle"] = p == t["name"]
    done = set()
    for start in sorted(rows):
        path, index, cur = [], {}, start
        while cur and cur not in done and cur not in index:
            index[cur] = len(path)
            path.append(cur)
            cur = up[cur]
        if cur and cur in index:  # found a loop: path[index[cur]:]
            loop = path[index[cur]:]
            cut = min(loop)
            up[cut] = ""
            rows[cut]["parent_cycle"] = True
        done.update(path)
    depth = {}
    for name in rows:
        chain, cur = [], name
        while cur and cur not in depth:
            chain.append(cur)
            cur = up[cur]
        base = depth[cur] + 1 if cur else 0
        for item in reversed(chain):
            depth[item] = base
            base += 1
    for name, t in rows.items():
        t["tree_parent"] = up[name]
        t["depth"] = depth[name]
    return tasks

def list_dirs(path):
    try:
        return sorted(e for e in os.listdir(path)
                      if os.path.isdir(os.path.join(path, e)) and not e.startswith("."))
    except OSError:
        return []

def browse(raw):
    """Mini file browser (directories only) for picking a project working dir from the GUI."""
    base = os.path.abspath(raw.strip() or os.path.expanduser("~"))
    if not os.path.isdir(base):
        base = os.path.expanduser("~")
    parent = os.path.dirname(base)
    if parent == base:
        parent = ""
    return {
        "path": base.replace("\\", "/"),
        "parent": parent.replace("\\", "/") if parent else "",
        "dirs": list_dirs(base),
        "shortcuts": [p.replace("\\", "/") for p in
                      [os.path.expanduser("~"), "C:/Git", "C:/", HERE] if os.path.isdir(p)],
    }

def read_log(name):
    path = safe_task_path(name, ".log")
    if path is None:
        return ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""

# ---- Full-dialog parsing (/api/dialog) ---------------------------------------------------
# The chat tab shows the WHOLE conversation of a task, Claude-Code-style: every run/reply
# step in order, tool calls as collapsed one-liners, thinking blocks present in the data but
# hidden by default, and real durations wherever the log actually carries timestamps.
# Engines log very differently, so the parser is layered and ALWAYS degrades to raw text:
#   1. current agent.sh format:  "========== [run] <ts> | engine=.. ==========" steps with
#      "> PROMPT:" / "> ANSWER:" and "---------- output ----------" sections;
#   2. legacy codex plaintext inside the output: block marker lines "user"/"codex"/
#      "thinking"/"exec", tool results ending in "Wall time: N seconds" / "succeeded in Nms:";
#   3. raw structured JSONL (codex `exec --json`, kimi/claude stream-json) — possible verbatim
#      in a log when a provider's python cleanup layer is missing and it cats the raw stream;
#   4. anything else -> one raw text block, never an empty pane, never an exception.

def fmt_dur(sec):
    """Short human duration: 1.2s / 45s / 3m 20s / 1h 5m. None or negative -> "" (the caller
    shows NOTHING rather than a made-up number when the log has no timestamps)."""
    if sec is None:
        return ""
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        return ""
    if sec < 0:
        return ""
    if sec < 9.95:
        return "%.1fs" % sec
    n = int(round(sec))
    if n < 60:
        return "%ds" % n
    m, s = divmod(n, 60)
    if m < 60:
        return "%dm %ds" % (m, s) if s else "%dm" % m
    h, m = divmod(m, 60)
    return "%dh %dm" % (h, m) if m else "%dh" % h

_STEP_HDR = re.compile(r"^=+\s*\[(\w+)\]\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*\|\s*(.*?)\s*=+\s*$")
_OUT_MARK = "---------- output ----------"
_CODEX_MARKS = ("user", "codex", "thinking", "exec")
_NOISE_LINE = re.compile(r"^(?:\[agent-activity\] |\[[a-z]+\] activity: |session id: \S+$)")

def _ts_epoch(ts):
    try:
        return time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None

def _dur_ms_from_result(text):
    """Per-tool-call duration from codex's own report lines, if present ('Wall time:
    63.5 seconds' / 'succeeded in 1115ms:' / 'in 1.2s:'). None when absent."""
    m = re.search(r"Wall time:\s*([\d.]+)\s*seconds", text)
    if m:
        return int(float(m.group(1)) * 1000)
    # codex prints "succeeded in 1115ms:" / "failed in 1.2s:" around the command's output
    m = re.search(r"(?:succeeded|failed)\s+in\s+([\d.]+)\s*ms\b", text)
    if m:
        return int(float(m.group(1)))
    m = re.search(r"(?:succeeded|failed)\s+in\s+([\d.]+)\s*s\b", text)
    if m:
        return int(float(m.group(1)) * 1000)
    return None

def _text_block(blocks, text):
    """Append/merge a text block (consecutive text fragments become one block)."""
    text = (text or "").strip("\n")
    if not text.strip():
        return
    if blocks and blocks[-1]["type"] == "text":
        blocks[-1]["text"] += "\n" + text
    else:
        blocks.append({"type": "text", "text": text})

def _tool(name, arg="", result="", status="", code=None, dur_ms=None, ident=None):
    """One tool-call block. status: ok | error | running | "" (unknown); code: exit code."""
    return {"type": "tool", "name": name or "tool", "arg": arg or "", "result": result or "",
            "dur_ms": dur_ms, "status": status, "code": code, "id": ident}

def _jtext(value):
    if isinstance(value, str):
        return value
    if value in (None, ""):
        return ""
    return json.dumps(value, ensure_ascii=False)

def _parse_jsonl(lines):
    """Structured JSONL streams. Returns None when nothing recognisable was found (caller then
    tries the next format). Recognises codex `exec --json` events, opencode `run --format json`
    parts, kimi stream-json roles and claude stream-json message envelopes; unknown event kinds
    are skipped, never fatal. A tool call that has started but not finished yet is shown with
    status "running" and completed in place when its result arrives."""
    blocks, recognized, last_tool, by_id = [], 0, None, {}
    claude_deltas = []
    def add_tool(block):
        nonlocal last_tool
        ident = block.get("id")
        if ident and ident in by_id:  # item.completed for an item.started we already showed
            by_id[ident].update({k: v for k, v in block.items() if v not in (None, "")})
            last_tool = by_id[ident]
            return last_tool
        blocks.append(block)
        if ident:
            by_id[ident] = block
        last_tool = block
        return block
    def close(target, result, status):
        target["result"] = result
        target["status"] = status
    for line in lines:
        s = line.strip()
        if not s or s[0] != "{":
            continue
        try:
            o = json.loads(s)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        t = o.get("type")
        part = o.get("part") if isinstance(o.get("part"), dict) else None
        # --- codex exec --json: {"type":"item.completed","item":{...}}
        if t in ("item.started", "item.completed") and isinstance(o.get("item"), dict):
            recognized += 1
            it = o["item"]
            it_t = it.get("type")
            ident = "codex:" + str(it.get("id")) if it.get("id") is not None else None
            if t != "item.completed":
                if it_t == "command_execution":
                    add_tool(_tool("exec", it.get("command") or "", status="running", ident=ident))
                continue
            if it_t == "agent_message":
                _text_block(blocks, it.get("text") or "")
            elif it_t == "reasoning":
                txt = it.get("text") or ""
                if txt.strip():
                    blocks.append({"type": "thinking", "text": txt.strip("\n")})
            elif it_t == "command_execution":
                code = it.get("exit_code")
                code = code if isinstance(code, int) and not isinstance(code, bool) else None
                status = "error" if (code not in (None, 0) or it.get("status") == "failed") else "ok"
                add_tool(_tool("exec", it.get("command") or "",
                               (it.get("aggregated_output") or "").strip("\n"), status, code, ident=ident))
            elif it_t in ("mcp_tool_call", "custom_tool_call", "web_search"):
                failed = it.get("status") == "failed" or bool(it.get("error"))
                add_tool(_tool(it.get("tool") or it.get("name") or it_t,
                               _jtext(it.get("arguments") or it.get("input") or it.get("query")),
                               _jtext(it.get("result") or it.get("output") or it.get("error")),
                               "error" if failed else "ok", ident=ident))
            elif it_t == "file_change":
                ch = it.get("changes") or []
                arg = ", ".join(str(c.get("path") or "") for c in ch if isinstance(c, dict))
                add_tool(_tool("file_change", arg, status="error" if it.get("status") == "failed" else "ok",
                               ident=ident))
            elif it_t == "error":
                blocks.append({"type": "system", "text": str(it.get("message") or "error")})
        elif t in ("thread.started", "turn.started", "turn.completed"):
            recognized += 1  # codex session chrome -- known, but nothing to render
        elif t == "turn.failed":
            recognized += 1
            err = o.get("error")
            msg = err.get("message") if isinstance(err, dict) else err
            blocks.append({"type": "system", "text": "turn failed: " + str(msg or "unknown error")})
        # --- opencode run --format json: {"type":"text"|"tool_use"|"reasoning"|..., "part":{...}}
        elif part is not None and t in ("text", "tool_use", "reasoning", "step_start", "step_finish", "error"):
            recognized += 1
            if t == "text":
                _text_block(blocks, part.get("text") or "")
            elif t == "reasoning":
                txt = part.get("text") or ""
                if txt.strip():
                    blocks.append({"type": "thinking", "text": txt.strip("\n")})
            elif t == "tool_use":
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                st = state.get("status")
                status = {"completed": "ok", "error": "error", "running": "running", "pending": "running"}.get(st, "")
                result = state.get("output") if st != "error" else (state.get("error") or state.get("output"))
                tm = state.get("time") if isinstance(state.get("time"), dict) else {}
                dur = None
                if isinstance(tm.get("start"), (int, float)) and isinstance(tm.get("end"), (int, float)):
                    dur = max(0, int(tm["end"] - tm["start"]))
                add_tool(_tool(part.get("tool") or "tool", _jtext(state.get("input")), _jtext(result),
                               status, dur_ms=dur,
                               ident=("oc:" + str(part.get("callID"))) if part.get("callID") else None))
            elif t == "error":
                blocks.append({"type": "system", "text": _jtext(part.get("error") or part.get("message") or "error")})
        elif t == "error":
            recognized += 1
            err = o.get("error") if o.get("error") is not None else o.get("message")
            if isinstance(err, dict):
                err = err.get("message") or (err.get("data") or {}).get("message") or json.dumps(err, ensure_ascii=False)
            blocks.append({"type": "system", "text": str(err or "error")})
        # --- kimi stream-json: {"role":"assistant","content":...,"tool_calls":[...]}
        elif o.get("role") == "assistant":
            recognized += 1
            content = o.get("content")
            if isinstance(content, list):  # claude-style content blocks inside a kimi/claude line
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "text":
                        _text_block(blocks, c.get("text") or "")
                    elif c.get("type") == "thinking":
                        blocks.append({"type": "thinking", "text": (c.get("thinking") or "").strip("\n")})
                    elif c.get("type") == "tool_use":
                        add_tool(_tool(c.get("name"), _jtext(c.get("input")), status="running",
                                       ident=("cl:" + c["id"]) if isinstance(c.get("id"), str) else None))
            elif isinstance(content, str):
                if t == "acp.delta" and content:
                    if blocks and blocks[-1]["type"] == "text":
                        blocks[-1]["text"] += content
                    else:
                        blocks.append({"type": "text", "text": content})
                elif t in ("acp.partial", "acp.final"):
                    _append_dialog_answer(blocks, content)
                else:
                    _text_block(blocks, content)
            for tc in (o.get("tool_calls") or []):
                fn = (tc or {}).get("function") or {}
                add_tool(_tool(fn.get("name"), str(fn.get("arguments") or ""), status="running",
                               ident=("km:" + tc["id"]) if isinstance((tc or {}).get("id"), str) else None))
        elif o.get("role") == "tool":
            recognized += 1
            res = _jtext(o.get("content")).strip("\n")
            target = by_id.get("km:" + o["tool_call_id"]) if isinstance(o.get("tool_call_id"), str) else None
            if target is None and last_tool is not None and not last_tool["result"]:
                target = last_tool
            if target is not None:
                close(target, res, "ok")
            else:
                blocks.append(_tool(o.get("name"), "", res, "ok"))
        elif o.get("role") in ("meta", "user", "system"):
            recognized += 1  # session hints / echoed input -- not rendered
        # --- claude stream-json envelope: {"type":"assistant","message":{"content":[...]}}
        elif t in ("assistant", "user") and isinstance(o.get("message"), dict):
            recognized += 1
            if t == "assistant":
                claude_deltas.clear()
            content = (o["message"] or {}).get("content")
            if isinstance(content, list):
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    ct = c.get("type")
                    if ct == "text" and t == "assistant":
                        _text_block(blocks, c.get("text") or "")
                    elif ct == "thinking":
                        blocks.append({"type": "thinking", "text": (c.get("thinking") or "").strip("\n")})
                    elif ct == "tool_use":
                        add_tool(_tool(c.get("name"), _jtext(c.get("input")), status="running",
                                       ident=("cl:" + c["id"]) if isinstance(c.get("id"), str) else None))
                    elif ct == "tool_result":
                        res = c.get("content")
                        if isinstance(res, list):  # [{"type":"text","text":...}, ...]
                            res = "\n".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in res)
                        res = _jtext(res).strip("\n")
                        target = by_id.get("cl:" + c["tool_use_id"]) if isinstance(c.get("tool_use_id"), str) else None
                        if target is None and last_tool is not None and not last_tool["result"]:
                            target = last_tool
                        if target is not None:
                            close(target, res, "error" if c.get("is_error") else "ok")
            elif isinstance(content, str) and t == "assistant":
                _text_block(blocks, content)
        elif t == "result" and isinstance(o.get("result"), str):
            recognized += 1
            if o.get("is_error"):
                blocks.append({"type": "system", "text": o["result"]})
            else:
                claude_deltas.clear()
                _append_dialog_answer(blocks, o["result"])
        elif t == "stream_event" and isinstance(o.get("event"), dict):
            recognized += 1
            event = o["event"]
            if event.get("type") == "message_start":
                claude_deltas.clear()
            delta = event.get("delta")
            if (event.get("type") == "content_block_delta" and isinstance(delta, dict) and
                    delta.get("type") == "text_delta" and isinstance(delta.get("text"), str)):
                claude_deltas.append(delta["text"])
        elif t in ("system", "result", "rate_limit_event"):
            recognized += 1
    _text_block(blocks, "".join(claude_deltas))
    return blocks if recognized else None


def _parse_codex_plaintext(lines):
    """Legacy codex `exec` plaintext: bare marker lines user/codex/thinking/exec delimit blocks;
    an exec block's first line is the command, the rest is its output (ending in a duration
    line). Banner/chrome before the first marker and the trailing 'tokens used' block are
    dropped. 'user' blocks are returned as user_text so the caller can use them as the step
    prompt when the log has no > PROMPT: section (very old logs have no step headers at all)."""
    blocks, mode, buf = [], None, []
    def flush():
        nonlocal buf
        text = "\n".join(buf).strip("\n")
        buf = []
        if mode in (None, "user", "skip"):
            if mode == "user" and text.strip():
                blocks.append({"type": "user_text", "text": text})
            return
        if mode == "thinking":
            if text.strip():
                blocks.append({"type": "thinking", "text": text})
            return
        if mode == "exec":
            parts = text.split("\n", 1)
            cmd = parts[0].strip()
            result = parts[1] if len(parts) > 1 else ""
            blocks.append({"type": "tool", "name": "exec", "arg": cmd,
                           "result": result.strip("\n"),
                           "dur_ms": _dur_ms_from_result(result)})
            return
        _text_block(blocks, text)  # mode == "codex"
    for line in lines:
        if line in _CODEX_MARKS:
            flush()
            mode = line
        elif line.startswith("tokens used"):
            flush()
            mode = "skip"
        else:
            buf.append(line)
    flush()
    return blocks

def parse_output_blocks(text, engine=None, keep_noise=True):
    """One step's raw output -> ordered blocks (text / tool / thinking / user_text).
    Never raises; unrecognised content comes back as a single raw text block."""
    try:
        lines = text.split("\n")
        blocks = _parse_jsonl(lines)
        if blocks:
            return blocks
        if engine in (None, "", "?", "codex") and any(l in _CODEX_MARKS for l in lines):
            blocks = _parse_codex_plaintext(lines)
            if blocks:
                return blocks
        blocks = []
        # Launcher chrome (activity echoes) is not part of the conversation.
        kept = [l for l in lines if not _NOISE_LINE.match(l)]
        _text_block(blocks, "\n".join(kept) if any(l.strip() for l in kept) else text if keep_noise else "")
        return blocks
    except Exception:
        return [{"type": "text", "text": text}] if text else []

def parse_dialog(text, log_mtime=0, now=None, engine=None):
    """Whole .log -> ordered step list. A step is one run/reply: its prompt, its parsed output
    blocks, its start timestamp and (when derivable) its duration. Duration sources, in order:
    the NEXT step's header timestamp (real measured interval), else the log's mtime for the
    final step of a finished task. A log with no step headers at all becomes one synthetic
    'log' step over the raw content — the unrecognised-format fallback."""
    now = time.time() if now is None else now
    steps, cur, section = [], None, None
    def new_step(kind, ts="", info=""):
        return {"kind": kind, "ts": ts, "epoch": _ts_epoch(ts) if ts else None,
                "info": info, "prompt_label": "", "prompt_lines": [], "out_lines": []}
    for line in text.split("\n"):
        m = _STEP_HDR.match(line)
        if m:
            cur = new_step(m.group(1), m.group(2), m.group(3))
            steps.append(cur)
            section = None
            continue
        if cur is None:
            if not line.strip():
                continue  # hdr() writes a leading blank line before the first step header
            cur = new_step("log")  # no header (legacy/foreign log): everything is output
            steps.append(cur)
            section = "out"
        if line in ("> PROMPT:", "> ANSWER:"):
            section = "prompt"
            cur["prompt_label"] = line[2:-1]
        elif line == _OUT_MARK:
            if section == "out" and cur["kind"] != "log":
                cur["out_lines"].append(line)
            section = "out"
        elif section == "prompt":
            cur["prompt_lines"].append(_OUT_MARK if line == _OUT_MARK + " " else line)
        elif section == "out":
            cur["out_lines"].append(line)
    for i, st in enumerate(steps):
        st["prompt"] = "\n".join(st.pop("prompt_lines")).strip()
        output = "\n".join(st.pop("out_lines"))
        # A wrapper turn writes the canonical answer after a second output marker.
        # It can follow structured tool events and may itself contain literal JSON.
        stream, marker, answer = ("\n" + output + "\n").rpartition("\n" + _OUT_MARK + "\n")
        blocks = parse_output_blocks(stream.strip("\n") if marker else output, engine,
                                     keep_noise=not bool(marker and answer.strip()))
        if marker:
            answer = "\n".join(_OUT_MARK if line == _OUT_MARK + " " else line
                               for line in answer.strip("\n").split("\n"))
            _append_dialog_answer(blocks, answer)
        if not st["prompt"] and blocks and blocks[0]["type"] == "user_text":
            st["prompt"] = blocks.pop(0)["text"]  # legacy log: the 'user' block IS the prompt
        st["blocks"] = [b for b in blocks if b["type"] != "user_text"] or blocks
        end = steps[i + 1]["epoch"] if i + 1 < len(steps) else (log_mtime or None)
        dur = (end - st["epoch"]) if (st["epoch"] and end) else None
        st["duration_s"] = max(0.0, dur) if dur is not None else None
        st["duration"] = fmt_dur(st["duration_s"])
        for b in st["blocks"]:
            if b.get("dur_ms") is not None:
                b["duration"] = fmt_dur(b["dur_ms"] / 1000.0)
    return steps


def _append_dialog_answer(blocks, answer):
    answer = answer.strip("\n")
    normalized = answer.strip()
    if not normalized:
        return
    for block in reversed(blocks):
        if block["type"] == "text":
            text = block["text"].strip()
            if text.endswith(normalized):
                return
            if text and normalized.endswith(text):
                block["text"] = answer
                return
            break
    blocks.append({"type": "text", "text": answer})

_DIALOG_BLOCK_CAP = 20000  # chars per block in the default (non-full) payload
_DIALOG_STEP_LIMIT = 30    # steps in the default payload; full=1 lifts both caps
_DIALOG_CACHE = OrderedDict()
_DIALOG_CACHE_LOCK = threading.Lock()
_DIALOG_CACHE_BYTES = 16 * 1024 * 1024
_DIALOG_CACHE_ENTRIES = 12
_DIALOG_PAGE_CAP = 1000    # largest explicit ?limit= page ("load earlier" grows it by 30)
_PENDING_CAP = 20          # queued inbox messages shown under the chat
_PENDING_TEXT_CAP = 4000

def _dialog_file_stamp(path):
    try:
        stat = os.stat(path)
        return stat.st_mtime_ns, stat.st_size, stat.st_ino
    except OSError:
        return 0, 0, 0


def _dialog_file_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def dialog_payload(name, full=False, offset=None, limit=None, since=None):
    """Structured conversation for the chat tab. Default payload = the LAST
    _DIALOG_STEP_LIMIT steps with oversized blocks capped (has_more flags the rest);
    full=1 returns every step and every byte — the 'show the whole dialog' control.
    Parsed steps are cached keyed by (mtime, size) so the 3s auto-refresh re-parses only
    when the log actually changed."""
    logp = safe_task_path(name, ".log")
    if logp is None:
        raise ValueError("invalid task name")
    now = time.time()
    meta = read_meta(name)
    state = eff_state(name, meta)
    answer_path = safe_task_path(name, ".answer")
    prompt_path = safe_task_path(name, ".original.prompt")
    log_key, answer_key, prompt_key = map(_dialog_file_stamp, (logp, answer_path, prompt_path))
    mtime, size = log_key[0] / 1000000000, log_key[1]
    engine, model = meta.get("engine", "?"), meta.get("model", "?")
    parent = meta.get("parent", "")
    paths = task_paths(name, meta)
    activity_key = _dialog_file_stamp(safe_task_path(name, ".activity.jsonl"))
    merged_meta = live_meta(name, meta)
    activity_meta = tuple(merged_meta.get(field, "") for field in ("last_activity", "activity_epoch", "partial_result"))
    pending = pending_messages(name)
    outcome = None if state in LIVE_STATES else {"state": state, "exit": meta.get("exit", ""),
                "reason": _activity.redact(meta.get("reason", ""))[:500]}
    key = (logp, log_key, answer_key, prompt_key, engine, state in LIVE_STATES)
    revision = hashlib.sha256(json.dumps((key, state, model, parent, pending, outcome, paths, activity_key, activity_meta,
                                         full, offset, limit)).encode("utf-8")).hexdigest()
    if since == revision:
        return {"name": name, "unchanged": True, "revision": revision, "now": now}
    with _DIALOG_CACHE_LOCK:
        hit = _DIALOG_CACHE.get(key)
        if hit is not None:
            _DIALOG_CACHE.move_to_end(key)
    if hit is not None:
        steps = hit[0]
    else:
        steps = parse_dialog(read_log(name), mtime, now, engine)
        if not any(step["kind"] == "run" and step["prompt"] for step in steps):
            prompt = _dialog_file_text(prompt_path) if prompt_key[1] else ""
        else:
            prompt = ""
        answer = ""
        if answer_key[1] and (not steps or (state not in LIVE_STATES and
                                             not any(b["type"] == "text" for b in steps[-1]["blocks"]))):
            answer = _dialog_file_text(answer_path)
        if not steps and (prompt or answer):
            steps.append({"kind": "run" if prompt else "result", "prompt": prompt, "blocks": [],
                          "epoch": None, "ts": "", "info": "", "prompt_label": "PROMPT" if prompt else "",
                          "duration_s": None, "duration": ""})
        elif prompt:
            steps.insert(0, {"kind": "run", "prompt": prompt, "blocks": [], "epoch": None,
                             "ts": "", "info": "", "prompt_label": "PROMPT", "duration_s": None, "duration": ""})
        if answer:
            _append_dialog_answer(steps[-1]["blocks"], answer)
        steps = _redact_steps(steps)
        weight = size + answer_key[1] + prompt_key[1]
        if weight <= _DIALOG_CACHE_BYTES:
            with _DIALOG_CACHE_LOCK:
                _DIALOG_CACHE[key] = (steps, weight)
                _DIALOG_CACHE.move_to_end(key)
                while (len(_DIALOG_CACHE) > _DIALOG_CACHE_ENTRIES or
                       sum(entry[1] for entry in _DIALOG_CACHE.values()) > _DIALOG_CACHE_BYTES):
                    _DIALOG_CACHE.popitem(last=False)
    activity = recent_task_activity(name, merged_meta, count=8) if activity_key[1] or activity_meta[0] or state in LIVE_STATES else []
    preview = ""
    if meta.get("state") in LIVE_STATES and activity_meta[2]:
        candidate = _activity.redact(activity_meta[2])
        answer = " ".join(block["text"] for block in steps[-1]["blocks"] if block["type"] == "text") if steps else ""
        if candidate not in " ".join(answer.split()):
            preview = candidate
    total = len(steps)
    if full:
        off, lim = 0, total
    else:
        lim = max(1, min(int(limit), _DIALOG_PAGE_CAP)) if limit is not None else _DIALOG_STEP_LIMIT
        off = max(0, min(int(offset), total)) if offset is not None else max(0, total - lim)
    out = []
    for i in range(off, min(total, off + lim)):
        st = dict(steps[i])
        st["i"] = i
        if not full:
            blocks = []
            for b in st["blocks"]:
                b = dict(b)
                for fld in ("text", "arg", "result"):
                    v = b.get(fld)
                    if isinstance(v, str) and len(v) > _DIALOG_BLOCK_CAP:
                        b[fld] = v[:_DIALOG_BLOCK_CAP]
                        b["truncated"] = True
                blocks.append(b)
            st["blocks"] = blocks
        out.append(st)
    return {"name": name, "state": state, "engine": engine, "capabilities": provider_capabilities(engine), "revision": revision,
            "model": model, "total_steps": total, "offset": off,
            "has_more": off > 0, "steps": out, "now": now,
            "mtime": mtime or (answer_key[0] / 1000000000), "log_size": size,
            "raw_log_available": bool(size), "limit": lim,
            "parent": parent, "pending": pending, "outcome": outcome, "paths": paths,
            "handoff_from": meta.get("handoff_from", ""), "handoff_to": meta.get("handoff_to", ""),
            "activity": activity, "partial_reply": preview}


def _redact_steps(steps):
    """Every string that reaches the chat pane goes through the shared secret redactor once,
    when the parse is cached (not on every 3 s poll)."""
    for st in steps:
        st["prompt"] = _activity.redact(st.get("prompt") or "")
        for b in st.get("blocks") or []:
            for fld in ("text", "arg", "result"):
                if isinstance(b.get(fld), str) and b[fld]:
                    b[fld] = _activity.redact(b[fld], preserve_diff_markers=fld in ("text", "result"))
    return steps


def pending_messages(name, cap=_PENDING_CAP):
    """Messages still waiting in the task inbox (queued while it runs), oldest first, each
    with its persisted receipt id/state when the journal has one. Text is redacted and capped."""
    name = safe_task_name(name)
    if name is None:
        return []
    box = os.path.join(LOGDIR, name + ".inbox")
    if os.path.islink(box):
        return []
    try:
        with os.scandir(box) as entries:
            files = sorted((int(m.group(1)), entry.path, bool(m.group(2))) for entry in entries
                           for m in [re.fullmatch(r"(\d+)\.msg(\.inflight)?", entry.name)]
                           if m and entry.is_file(follow_symlinks=False))
    except OSError:
        return []
    receipts = {}
    if files:
        view = _receipt_view(_StateStore(LOGDIR), name)
        for item in view.get("items") or []:
            receipts[item.get("sequence")] = item
    out = []
    for sequence, path, inflight in files[:cap]:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read(_PENDING_TEXT_CAP + 1)
        except OSError:
            continue
        receipt = receipts.get(sequence) or {}
        out.append({"sequence": sequence, "inflight": inflight or receipt.get("delivery_status") == "attempting",
                    "text": _activity.redact(text[:_PENDING_TEXT_CAP]),
                    "truncated": len(text) > _PENDING_TEXT_CAP,
                    "id": receipt.get("id"), "receipt_state": receipt.get("state"),
                    "delivery_status": receipt.get("delivery_status")})
    return out

_JOURNAL_CACHE = OrderedDict()
_JOURNAL_CACHE_LOCK = threading.Lock()
_JOURNAL_CACHE_CAP = 128


def _parse_journal_chunk(data):
    """Complete lines in ``data`` -> (records, bytes_consumed). The unterminated
    tail (after the last newline) is left unconsumed so a torn record is parsed
    exactly once when its newline later arrives."""
    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        return [], 0
    records = []
    for line in data[:last_nl + 1].decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue  # corrupt complete line: never a record, never fatal
        if isinstance(record, dict) and type(record.get("seq")) is int:
            records.append(record)
    return records, last_nl + 1


def _dialog_journal_records(name):
    """C1 journal records, passed through intact. None when no journal exists.
    Tail-cached per task by (path, ino, size, mtime_ns): unchanged -> cached copy;
    append-only growth -> only bytes from the last complete line are re-read."""
    path = safe_task_path(name, ".dialog.jsonl")
    if path is None:
        return None, (0, 0, 0)
    stamp = _dialog_file_stamp(path)
    if not stamp[1] and not os.path.isfile(path):
        with _JOURNAL_CACHE_LOCK:
            _JOURNAL_CACHE.pop(path, None)
        return None, stamp
    mtime_ns, size, ino = stamp
    with _JOURNAL_CACHE_LOCK:
        entry = _JOURNAL_CACHE.get(path)
        if entry is not None and entry["ino"] == ino and entry["size"] == size \
                and entry["mtime_ns"] == mtime_ns:
            _JOURNAL_CACHE.move_to_end(path)
            return [dict(r) for r in entry["records"]], stamp
        try:
            with open(path, "rb") as handle:
                if entry is not None and entry["ino"] == ino and size >= entry["offset"] \
                        and size >= entry["size"]:
                    handle.seek(entry["offset"])
                    chunk = handle.read()
                    fresh, consumed = _parse_journal_chunk(chunk)
                    records = entry["records"] + fresh
                    offset = entry["offset"] + consumed
                else:
                    data = handle.read()
                    records, offset = _parse_journal_chunk(data)
                    records.sort(key=lambda r: r["seq"])
        except OSError:
            _JOURNAL_CACHE.pop(path, None)
            return None, stamp
        _JOURNAL_CACHE[path] = {"ino": ino, "size": size, "mtime_ns": mtime_ns,
                                "offset": offset, "records": records}
        _JOURNAL_CACHE.move_to_end(path)
        while len(_JOURNAL_CACHE) > _JOURNAL_CACHE_CAP:
            _JOURNAL_CACHE.popitem(last=False)
        return [dict(r) for r in records], stamp


def _clean_user_texts(name, prompt, step_kind):
    """[(sequence|None, human text)] for one step prompt: Message #N blocks via
    transcript.split_messages, wrapper suffixes stripped (D6)."""
    prompt = prompt or ""
    try:
        blocks = _split_messages(prompt, name)
    except Exception:
        blocks = []
    if blocks:
        return [(seq, _strip_neoxider_suffix(text).strip()) for seq, text in blocks]
    text = _strip_neoxider_suffix(prompt).strip()
    return [(None, text)] if text else []


def _fallback_dialog_records(name, steps):
    """Legacy raw-log steps -> C1-shaped records (seq assigned 1..N in order)."""
    records = []
    def append(record, at, turn):
        record = dict(record)
        record["seq"] = len(records) + 1
        record["at"] = at
        record["turn"] = turn
        records.append(record)
        return record
    for turn, step in enumerate(steps):
        at = step.get("epoch") if isinstance(step.get("epoch"), (int, float)) else 0.0
        step_kind = step.get("kind") or "run"
        for sequence, text in _clean_user_texts(name, step.get("prompt") or "", step_kind):
            source = "send" if sequence is not None else ("send" if step_kind == "reply" else "run")
            record = {"kind": "user", "text": text, "source": source}
            if sequence is not None:
                record["sequence"] = sequence
            append(record, at, turn)
        blocks = step.get("blocks") or []
        text_idx = [i for i, b in enumerate(blocks) if b.get("type") == "text"]
        last_text = text_idx[-1] if text_idx else -1
        for i, block in enumerate(blocks):
            btype = block.get("type")
            if btype == "text":
                append({"kind": "assistant", "text": block.get("text") or "", "final": i == last_text}, at, turn)
            elif btype == "thinking":
                append({"kind": "thinking", "chars": len(block.get("text") or "")}, at, turn)
            elif btype == "tool":
                status = block.get("status") or ""
                if status not in ("running", "ok", "error"):
                    status = "ok" if (block.get("result") or block.get("code") == 0) else "running"
                dur = (block["dur_ms"] / 1000.0) if isinstance(block.get("dur_ms"), (int, float)) else None
                record = {"kind": "tool", "id": block.get("id") or ("t%d" % (len(records) + 1)),
                          "name": block.get("name") or "tool", "arg": str(block.get("arg") or "")[:300],
                          "status": status, "exit": block.get("code") if type(block.get("code")) is int else None,
                          "duration": dur, "update": bool(block.get("update", False))}
                if block.get("result"):
                    record["result"] = block["result"]  # fallback only: journal tools carry no output (C1)
                append(record, at, turn)
            elif btype == "system":
                append({"kind": "system", "text": block.get("text") or ""}, at, turn)
    return records


def dialog_records_payload(name, after=None, before=None, limit=None):
    """C2 dialog API: journal records when present, raw-log fallback otherwise.
    after omitted -> newest ``limit``; before=SEQ -> newest limit older than SEQ;
    after=SEQ -> oldest limit newer than SEQ. Revision ignores heartbeat fields."""
    name = safe_task_name(name)
    if name is None:
        raise ValueError("invalid task name")
    if limit is None:
        limit = DIALOG_RECORDS_DEFAULT
    limit = max(1, min(int(limit), DIALOG_RECORDS_CAP))
    meta = read_meta(name)
    state = eff_state(name, meta)
    engine = meta.get("engine", "?")
    model = meta.get("model", "?")
    parent = meta.get("parent", "")
    paths = task_paths(name, meta)
    outcome = None if state in LIVE_STATES else {"state": state, "exit": meta.get("exit", ""),
                "reason": _activity.redact(meta.get("reason", ""))[:500]}
    activity_key = _dialog_file_stamp(safe_task_path(name, ".activity.jsonl"))
    merged_meta = live_meta(name, meta)
    activity = recent_task_activity(name, merged_meta, count=8) if activity_key[1] or merged_meta.get("last_activity") or state in LIVE_STATES else []
    records_all, stamp = _dialog_journal_records(name)
    if records_all is None:
        steps = dialog_payload(name, full=True)["steps"]
        records_all = _fallback_dialog_records(name, steps)
        stamp = tuple(_dialog_file_stamp(safe_task_path(name, suffix))
                      for suffix in (".log", ".answer", ".original.prompt"))
    if records_all is not None:
        first_user = next((r for r in records_all if r.get("kind") == "user"), None)
        covers_launch = first_user is not None and first_user.get("source") == "run"
        if not covers_launch:
            # Pre-upgrade journal (R3-2/N6): the real writer always starts at turn 0
            # with source="send" on resume, so turn==0 does NOT prove launch coverage.
            # Prepend earlier raw-log fallback records (by time, seam-deduped); journal
            # seqs stay unchanged and pre records are numbered below the first journal seq.
            steps = dialog_payload(name, full=True)["steps"]
            fallback = _fallback_dialog_records(name, steps)
            if not records_all:
                pre = list(fallback)
            else:
                first_at = records_all[0].get("at")
                if isinstance(first_at, (int, float)) and not isinstance(first_at, bool) \
                        and math.isfinite(first_at) and first_at > 0:
                    pre = [r for r in fallback
                           if (r.get("at") if isinstance(r.get("at"), (int, float)) else 0) < first_at]
                else:
                    first_turn = records_all[0].get("turn") if type(records_all[0].get("turn")) is int else 0
                    pre = [r for r in fallback if type(r.get("turn")) is int and r["turn"] < first_turn]
                def _seam_text(record):
                    return str(record.get("text") or "").strip()
                # WHY: the raw log keeps receiving the journaled turns, so the fallback can hold the
                # journal's first turn and later ones. Cut it at the last fallback user record that is
                # the journal's first user message (by inbox sequence, else by text) and drop the rest.
                if pre and first_user is not None:
                    def _is_first_user(record):
                        if record.get("kind") != "user":
                            return False
                        if type(record.get("sequence")) is int and type(first_user.get("sequence")) is int:
                            return record["sequence"] == first_user["sequence"]
                        return bool(_seam_text(record)) and _seam_text(record) == _seam_text(first_user)
                    cut = None
                    for index, record in enumerate(pre):
                        if _is_first_user(record):
                            cut = index
                    if cut is not None:
                        seam_turn = pre[cut].get("turn")
                        # the cut user record opens its fallback step; drop that whole step too
                        pre = [r for r in pre[:cut] if seam_turn is None or r.get("turn") != seam_turn]
            if pre:
                if records_all:
                    first_seq = records_all[0]["seq"]
                    numbered = []
                    for index, record in enumerate(pre):
                        copied = dict(record)
                        copied["seq"] = first_seq - len(pre) + index
                        numbered.append(copied)
                    records_all = numbered + [dict(r) for r in records_all]
                else:
                    records_all = [dict(r) for r in pre]
                stamp = (stamp,) + tuple(_dialog_file_stamp(safe_task_path(name, suffix))
                                          for suffix in (".log", ".answer", ".original.prompt"))
    last_seq = records_all[-1]["seq"] if records_all else 0
    shown = {r["sequence"] for r in records_all
             if r.get("kind") == "user" and type(r.get("sequence")) is int}
    pending = [p for p in pending_messages(name) if p["sequence"] not in shown]
    pending_sig = tuple((p["sequence"], p.get("id"), p.get("receipt_state"),
                         p.get("delivery_status"),
                         hashlib.sha256((p.get("text") or "").encode("utf-8", "replace")).hexdigest()[:12])
                        for p in pending)
    revision = hashlib.sha256(json.dumps(
        (name, state, last_seq, stamp, pending_sig), sort_keys=True).encode("utf-8")).hexdigest()
    if before is not None:
        page = [r for r in records_all if r["seq"] < int(before)][-limit:]
    elif after is not None:
        page = [r for r in records_all if r["seq"] > int(after)][:limit]
    else:
        page = records_all[-limit:]
    first_seq = page[0]["seq"] if page else None
    has_more_before = bool(page and records_all and page[0]["seq"] > records_all[0]["seq"])
    has_more_after = bool(page and last_seq > page[-1]["seq"])
    return {"name": name, "state": state, "records": page, "last_seq": last_seq,
            "has_more_before": has_more_before, "has_more_after": has_more_after,
            "first_seq": first_seq,
            "pending": pending, "capabilities": provider_capabilities(engine),
            "revision": revision,
            # legacy-parity fields (as dialog_payload computes them); none feed revision
            "outcome": outcome, "paths": paths, "now": time.time(), "engine": engine,
            "model": model, "parent": parent, "activity": activity,
            "handoff_from": meta.get("handoff_from", ""), "handoff_to": meta.get("handoff_to", "")}


def dialog_tool_payload(name, tool_id):
    """One tool call's input/output from the raw log while it exists (N16, C1 on-demand).
    Matching tiers: exact parsed-block id, fallback-record id (t<seq> synthesized only
    for id-less log blocks), then block-id suffix after a known prefix (journal raw
    provider ids vs legacy prefixed log ids). Blocks come from the mtime-cached
    dialog parse and are already redacted; values are re-redacted and block-capped."""
    name = safe_task_name(name)
    if name is None or not isinstance(tool_id, str) or not tool_id or len(tool_id) > 128 or "\0" in tool_id:
        raise ValueError("invalid task or tool id")
    steps = dialog_payload(name, full=True)["steps"]
    tool_blocks = [b for step in steps for b in (step.get("blocks") or []) if b.get("type") == "tool"]
    fallback_tools = [r for r in _fallback_dialog_records(name, steps) if r.get("kind") == "tool"]
    block = None
    for candidate in tool_blocks:
        if candidate.get("id") == tool_id:
            block = candidate
            break
    if block is None:
        for candidate, record in zip(tool_blocks, fallback_tools):
            if record.get("id") == tool_id:
                block = candidate
                break
    if block is None:
        for candidate in tool_blocks:
            bid = candidate.get("id") or ""
            if ":" in bid and bid.rsplit(":", 1)[-1] == tool_id:
                block = candidate
                break
    if block is None:
        return {"id": tool_id, "available": False, "error": "no longer available"}
    def capped(value):
        text = _activity.redact(str(value or ""))[:_DIALOG_BLOCK_CAP]
        return text, len(str(value or "")) > _DIALOG_BLOCK_CAP
    arg, arg_trunc = capped(block.get("arg"))
    result, result_trunc = capped(block.get("result"))
    out = {"id": tool_id, "available": True, "name": block.get("name") or "tool",
           "arg": arg, "input": arg, "output": result, "result": result,
           "status": block.get("status") or ""}
    if type(block.get("code")) is int:
        out["exit"] = block["code"]
    if block.get("duration"):
        out["duration"] = block["duration"]
    if arg_trunc or result_trunc:
        out["truncated"] = True
    return out


def _hidden_windows_kwargs(new_process_group=False):
    """Popen/run kwargs that prevent Windows' default terminal from creating a visible tab."""
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    flags = subprocess.CREATE_NO_WINDOW
    if new_process_group:
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP
    return {"creationflags": flags, "startupinfo": startupinfo}


def spawn(args, terminal=False, extra_env=None):
    """Launch the Python core hidden; terminal=True explicitly opens a live console."""
    kw = dict(cwd=HERE)
    child_env = os.environ.copy()
    child_env.pop("AGENT_LAUNCHER_PID", None)
    if child_env.pop("AGENT_TASK", None):
        # This panel was itself started from inside an agent task, whose AGENT_PARENT names
        # that task. GUI actions are the user's own: never file them under that agent.
        child_env.pop("AGENT_PARENT", None)
    if extra_env:
        child_env.update(extra_env)
    if args and args[0] in ("run", "send", "restart"):
        # The panel is an observer/controller, not the lifetime owner of its
        # agent launchers. DevNull stdio also leaves no pipe tied to the panel.
        if os.environ.get("AGENT_GUI_KEEP_WORKERS") == "0":
            child_env.pop("AGENT_DETACHED", None)
            child_env["AGENT_LAUNCHER_PID"] = str(os.getpid())
        else:
            child_env["AGENT_DETACHED"] = "1"
    kw["env"] = child_env
    if terminal and os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_CONSOLE  # explicit live-chat opt-in
    elif os.name == "nt":
        kw.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        kw.update(_hidden_windows_kwargs(new_process_group=True))
    else:
        kw.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        kw["start_new_session"] = True
    proc = subprocess.Popen([PYTHON, SK] + args, **kw)
    with _SPAWN_LOCK:
        cleanup = [_PROMPT_FILES.pop(value) for value in args if value in _PROMPT_FILES]
    _track_spawn(proc, cleanup)
    return proc


def _track_spawn(proc, cleanup=()):
    """Reap our own child at exit, without killing it or closing any user terminal.

    The opted-in Windows console runs Python directly (no shell / NoExit). Console
    lifetime belongs to Windows; reaping proves resource release, not tab closure.
    """
    if not callable(getattr(proc, "wait", None)):
        return  # Lightweight historical test doubles are not processes.
    with _SPAWN_LOCK:
        _SPAWNED[id(proc)] = proc

    def reap():
        try:
            proc.wait()
        finally:
            try:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                # Popen owns its Windows handle. Dropping our reference releases it
                # naturally; manually closing it races other legitimate wait/poll callers.
            finally:
                with _SPAWN_LOCK:
                    _SPAWNED.pop(id(proc), None)
                for directory in cleanup:
                    shutil.rmtree(directory)
    threading.Thread(target=reap, daemon=True, name="gui-child-reaper").start()


def spawn_prompt(args, text, terminal=False):
    """Keep UTF-8 text out of argv; delete only after the owned wrapper exits."""
    directory = tempfile.mkdtemp(prefix="neoxider-gui-")
    path = os.path.join(directory, "prompt.txt")
    with _SPAWN_LOCK:
        _PROMPT_FILES[path] = directory
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        return spawn(args + ["--prompt-file", path, "--"], terminal=terminal)
    finally:
        # Real spawn transfers ownership before its waiter starts. Failed launches and
        # synchronous test doubles retain the registration and can clean up here.
        with _SPAWN_LOCK:
            unclaimed = _PROMPT_FILES.pop(path, None)
        if unclaimed is not None or not os.path.exists(path):
            shutil.rmtree(directory, ignore_errors=True)


def prompt_text(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("prompt/message must be nonempty UTF-8 text without NUL")
    if len(value.encode("utf-8")) > PROMPT_BODY_CAP:
        raise ValueError("prompt/message exceeds the 1 MiB UTF-8 body limit")
    return value

def run_sync(args, timeout=30):
    try:
        p = subprocess.run([PYTHON, SK] + args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, cwd=HERE,
                           **_hidden_windows_kwargs())
        return (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return "error: %s" % e


_OPTION_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,199}")


def continuation_options(data):
    """Optional model/effort switch for the next turn (CLI `send|restart -m MODEL -f EFFORT`).
    Values become argv operands, so they must look like model ids, never like options."""
    args = []
    for field, flag in (("model", "-m"), ("effort", "-f")):
        value = data.get(field)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or not _OPTION_VALUE.fullmatch(value):
            raise ValueError("invalid %s" % field)
        args += [flag, value]
    return args


def _cli_tail(stdout, stderr, cap=500):
    def text(value):
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return value or ""
    combined = (text(stderr) + text(stdout)).strip()
    return _activity.redact(combined[-cap:]) if combined else ""


_CLI_TIMEOUT_OVERRIDE = threading.local()


def _run_cli_json(args, timeout=None):
    """Run the core CLI capturing JSON stdout. Returns (exit_code, parsed|None, redacted_tail);
    timeout/unparseable/non-object JSON map to exit_code 502. Never a shell string.
    Timeout: explicit kwarg, else the thread-local override (storage report), else 120.
    The override keeps one-argument _run_cli_json fakes/mocks working."""
    if timeout is None:
        timeout = getattr(_CLI_TIMEOUT_OVERRIDE, "value", None) or STOP_TIMEOUT_SEC
    try:
        result = subprocess.run([PYTHON, SK] + list(args), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout, cwd=HERE,
                                **_hidden_windows_kwargs())
    except subprocess.TimeoutExpired as exc:
        return 502, None, _cli_tail(getattr(exc, "stdout", ""), getattr(exc, "stderr", ""))
    except (OSError, ValueError) as exc:
        return 502, None, _activity.redact(str(exc))[:500]
    tail = _cli_tail(result.stdout, result.stderr)
    if result.returncode != 0:
        return result.returncode, None, tail
    parsed = None
    try:
        candidate = json.loads(result.stdout or "")
        if isinstance(candidate, dict):
            parsed = candidate
    except ValueError:
        pass
    if parsed is None:
        # Tolerant scan (N4): some CLIs print a preamble block before the JSON
        # (handoff --stop-source STOPPED block) — take the last parseable object line.
        for line in reversed((result.stdout or "").splitlines()):
            text = line.strip()
            if not text.startswith("{"):
                continue
            try:
                candidate = json.loads(text)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                parsed = candidate
                break
    if parsed is None:
        return 502, None, tail
    return 0, parsed, tail


def handoff_task(data):
    """POST /api/task/handoff (C5): build the `handoff ... --json` argv and run it."""
    source = safe_task_name(data.get("task"))
    if source is None:
        return 400, {"error": "invalid task name"}
    if not task_exists(source):
        return 404, {"error": "task no longer exists"}
    engine = data.get("engine")
    if not isinstance(engine, str) or engine not in PROVIDERS:
        return 400, {"error": "unknown provider"}
    model, effort = data.get("model") or "", data.get("effort") or ""
    for field, value in (("model", model), ("effort", effort)):
        if value and (not isinstance(value, str) or not _OPTION_VALUE.fullmatch(value)):
            return 400, {"error": "invalid %s" % field}
    if effort and not model:
        return 400, {"error": "effort requires a model"}
    new_name = data.get("name") or ""
    if new_name and safe_task_name(new_name) is None:
        return 400, {"error": "invalid task name"}
    messages = data.get("messages")
    if messages is not None and (type(messages) is not int or not 1 <= messages <= 1000):
        return 400, {"error": "messages must be an integer in 1..1000"}
    stop_source, dry_run = data.get("stop_source", False), data.get("dry_run", False)
    if not isinstance(stop_source, bool) or not isinstance(dry_run, bool):
        return 400, {"error": "stop_source and dry_run must be booleans"}
    message = data.get("message") or ""
    if message and (not isinstance(message, str) or "\0" in message or len(message) > 4096):
        return 400, {"error": "invalid message"}
    dest = engine
    if model:
        dest = "%s/%s" % (engine, model)
        if effort:
            dest += "/%s" % effort
    args = ["handoff", source, "--to", dest]
    if new_name:
        args += ["-t", new_name]
    if messages is not None:
        args += ["-n", str(messages)]
    if message:
        args += ["--message", message]
    if stop_source:
        args.append("--stop-source")
    if dry_run:
        args.append("--dry-run")
    args.append("--json")
    code, parsed, tail = _run_cli_json(args)
    if code == 0:
        return 200, dict(parsed, ok=True)
    if code == 2:
        return 409, {"error": tail or "source task is live; stop it or retry with stop_source",
                     "refused": True}
    return 502, {"error": tail or "handoff failed"}


STORAGE_KINDS = ("baselines", "raw_logs", "activity", "journals", "leftovers")


def _older_than_arg(value):
    """Normalize an older-than value to '<days>d'; raises ValueError."""
    if value in (None, ""):
        return None
    if type(value) is int:  # bool excluded (type(True) is bool)
        if value < 0:
            raise ValueError("older_than must be non-negative")
        return "%dd" % value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d{1,6}", text):
            return "%dd" % int(text)
        if re.fullmatch(r"\d{1,6}d", text):
            return text
    raise ValueError("older_than must be days or '<days>d'")


def storage_space(older_arg=None):
    """GET /api/storage: PERF `clean --space --json` report, returned as-is."""
    # WHY: a report only; `clean --space` deletes nothing without --free, and --dry-run says so twice.
    args = ["clean", "--space", "--json", "--dry-run", "--older-than", older_arg or "0d"]
    _CLI_TIMEOUT_OVERRIDE.value = STORAGE_REPORT_TIMEOUT_SEC
    try:
        code, parsed, tail = _run_cli_json(args)
    finally:
        _CLI_TIMEOUT_OVERRIDE.value = None
    if code == 0:
        return 200, parsed
    return 502, {"error": tail or "storage report failed"}


def storage_free(data):
    """POST /api/storage/free: PERF `clean --space --json` with kind/dry-run filters."""
    kinds = data.get("kinds")
    kinds_csv = None
    if kinds is not None:
        if not isinstance(kinds, list) or not kinds or \
                any(not isinstance(kind, str) or kind not in STORAGE_KINDS for kind in kinds):
            return 400, {"error": "kinds must be a subset of: " + ",".join(STORAGE_KINDS)}
        kinds_csv = ",".join(kinds)
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return 400, {"error": "dry_run must be a boolean"}
    try:
        older_arg = _older_than_arg(data.get("older_than"))
    except ValueError as exc:
        return 400, {"error": str(exc)}
    args = ["clean", "--space", "--json"]
    args.append("--dry-run" if dry_run else "--free")
    if kinds_csv:
        args += ["--kinds", kinds_csv]
    args += ["--older-than", older_arg or "0d"]  # panel default: all settled, not PERF's 30d
    code, parsed, tail = _run_cli_json(args)
    if code == 0:
        return 200, parsed
    return 502, {"error": tail or "storage clean failed"}


def storage_autoclean(data, key="auto_clean_days"):
    """Persist a storage policy (0=off) via the core config."""
    days = data.get("days")
    if type(days) is not int or not 0 <= days <= 3650:
        return 400, {"error": "days must be an integer in 0..3650"}
    args = ["config", "set", key, str(days)]
    try:
        result = subprocess.run([PYTHON, SK] + args, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=STOP_TIMEOUT_SEC, cwd=HERE,
                                **_hidden_windows_kwargs())
    except subprocess.TimeoutExpired as exc:
        return 502, {"error": _cli_tail(getattr(exc, "stdout", ""), getattr(exc, "stderr", "")) or "config set timed out"}
    except (OSError, ValueError) as exc:
        return 502, {"error": _activity.redact(str(exc))[:500]}
    if result.returncode != 0:
        return 502, {"error": _cli_tail(result.stdout, result.stderr) or "config set failed"}
    return 200, {"ok": True, "days": days}


def project_free(data):
    """POST /api/project/free: folder wipe via core `clean --dir --purge --all --json`.

    The dir arrives exactly as the tree renders it (task meta dir); the core
    resolves both sides identically and still blocks every live session.
    """
    folder = data.get("dir")
    if not isinstance(folder, str) or not folder.strip() or "\0" in folder or len(folder) > 4096:
        return 400, {"error": "dir must be a non-empty string"}
    if data.get("confirm") is not True:
        return 400, {"error": "folder delete requires confirm: true"}
    args = ["clean", "--dir", folder.strip(), "--purge", "--all", "--json"]
    _CLI_TIMEOUT_OVERRIDE.value = STORAGE_REPORT_TIMEOUT_SEC
    try:
        code, parsed, tail = _run_cli_json(args)
    finally:
        _CLI_TIMEOUT_OVERRIDE.value = None
    if code == 0:
        return 200, parsed
    return 502, {"error": tail or "folder clean failed"}


def control_task(data, action):
    """Validate the HTTP boundary; agent.sh remains the sole owner of sessions/process trees."""
    task = safe_task_name(data.get("task"))
    if task is None:
        return 400, {"error": "invalid task name"}
    if not task_exists(task):
        return 404, {"error": "task no longer exists"}
    if action == "flush":
        args = ["send", task, "--flush", "--pending-only"]  # no --now: core C3 default decides
        sequence = data.get("sequence")
        if sequence is not None:
            if type(sequence) is not int or not 1 <= sequence <= 2**53 - 1:
                return 400, {"error": "sequence must be a positive inbox number"}
            args += ["--sequence", str(sequence)]
        state, meta = task_state(task)
        try:
            if state not in LIVE_STATES:
                spawn(args)
                return 200, {"ok": True, "launcher_started": True, "status": "pending", "mode": "settled"}
            mode = "interrupt" if provider_capabilities(meta.get("engine", ""))["supports_interrupt"] else "queue"
            if mode == "interrupt":
                args.append("--interrupt")
            result = subprocess.run([PYTHON, SK] + args + ["--if-running"], capture_output=True, text=True, cwd=HERE,
                                    encoding="utf-8", errors="replace", timeout=10,
                                    **_hidden_windows_kwargs())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return 500, {"error": "could not confirm queue flush"}
        if result.returncode:
            message = _activity.redact((result.stderr or result.stdout).strip())[:500]
            return 409, {"error": message or "could not flush the queue"}
        return 200, {"ok": True, "status": "resuming", "mode": mode}
    if action in ("send", "resume"):
        try:
            choice = continuation_options(data)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if action == "resume":
            terminal = data.get("terminal", False)
            if not isinstance(terminal, bool):
                return 400, {"error": "terminal must be a boolean"}
            try:
                spawn(["restart", task] + choice, terminal=terminal)
            except (OSError, ValueError):
                return 500, {"error": "could not launch task resume"}
            return 200, {"ok": True, "launcher_started": True, "status": "pending"}
        message = data.get("message", data.get("answer"))
        try:
            message = prompt_text(message)
            identifier = data.get("message_id", uuid.uuid4().hex)
            if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
                raise ValueError("message_id must be a 32-character UUID hex string")
        except (ValueError, UnicodeError):
            return 400, {"error": "invalid message/UUID or message exceeds the 1 MiB UTF-8 body limit"}
        now, terminal = data.get("now"), data.get("terminal", False)  # None = absent: core C3 default
        if ("now" in data and not isinstance(now, bool)) or not isinstance(terminal, bool) or not isinstance(data.get("progress", False), bool):
            return 400, {"error": "now and terminal must be booleans"}
        if now is True:
            state, meta = task_state(task)
            if state in LIVE_STATES:
                from neoxider_agents.lifecycle import immediate_send_blocker
                from neoxider_agents.providers import get_provider
                try:
                    blocker = immediate_send_blocker(_StateStore(LOGDIR), task, meta, get_provider(meta.get("engine", "")))
                except (OSError, ValueError) as exc:
                    return 409, {"error": _activity.redact(str(exc))}
                if blocker:
                    return 409, {"error": blocker}
        args = ["send", task]
        if now is True:
            args.append("--now")
        elif now is False:
            args.append("--queue")  # absent now: neither flag, core decides (C3)
        args += ["--message-id", identifier] + choice
        if data.get("progress"):
            args.append("--progress")
        try:
            spawn_prompt(args, message, terminal=terminal)
        except (OSError, ValueError):
            return 500, {"error": "could not launch task send"}
        return 200, {"ok": True, "launcher_started": True, "status": "pending",
                     "accepted": False, "message_id": identifier,
                     "receipt_note": "Poll persisted receipts; launcher start is not durable acceptance."}
    try:
        result = subprocess.run([PYTHON, SK, "stop", task], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=STOP_TIMEOUT_SEC, cwd=HERE,
                                env=dict(os.environ, AGENT_STOP_BY="gui"),
                                **_hidden_windows_kwargs())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 500, {"error": "could not complete task stop"}
    if result.returncode != 0:
        return 409, {"error": "task stop failed; inspect task status"}
    return 200, {"ok": True}


def _fleet_file(name, suffix, cap=None):
    """Read a state sidecar, refusing links outside the state directory. No cap by
    default: big metas are read whole (B1); a cap, when given, only bounds the read."""
    path = os.path.join(LOGDIR, name + suffix)
    root = os.path.realpath(LOGDIR)
    try:
        inside = os.path.commonpath((root, os.path.realpath(path))) == root
    except ValueError:
        inside = False
    if os.path.islink(path) or not inside:
        raise ValueError("unsafe fleet sidecar")
    with open(path, "rb") as stream:
        data = stream.read() if cap is None else stream.read(cap + 1)
    if cap is not None and len(data) > cap:
        raise ValueError("fleet sidecar exceeds read limit")
    return data.decode("utf-8")


_RECEIPT_CACHE = {}
_RECEIPT_CACHE_LOCK = threading.Lock()

def _receipt_records_tail(store, name):
    """Lock-free single-pass fold of the receipt journal (S8): message_receipts.rows()
    validates each snapshot once and folds latest-per-id without taking the .inbox
    lock; a torn tail is detected by the last byte only (no second validation)."""
    path = store.path(name, ".receipts.jsonl")
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1
                                                or path.stat().st_size > 2 * 1024 * 1024)):
        raise ValueError("unsafe or oversized receipt journal")
    inbox = store.path(name, ".inbox")
    if inbox.is_symlink():
        raise ValueError("unsafe receipt inbox")
    if path.exists() and path.stat().st_size:
        with open(path, "rb") as stream:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                raise ValueError("incomplete receipt journal tail")
    if isinstance(store, _StateStore):
        records = _message_receipts.rows(store, name)
    else:
        records = store.receipts(name)
    if not isinstance(records, list):
        raise ValueError("unsupported receipt schema")
    return sorted(records, key=lambda r: (r.get("sequence") or 0, r.get("updated_epoch") or 0, r.get("rev") or 0))


def _receipt_copy(view):
    out = dict(view)
    out["items"] = [dict(item) for item in view.get("items") or []]
    if isinstance(view.get("counts"), dict):
        out["counts"] = dict(view["counts"])
    return out


def _receipt_view(store, name, reference=None):
    """Cached-by-journal-stamp view (S8): unchanged journals are not re-read or
    re-validated on every Fleet poll. ``reference`` derives from the full view."""
    stamp = None
    try:
        path = store.path(name, ".receipts.jsonl")
        stamp = (str(path), 0, 0, 0)
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except (OSError, ValueError):
        pass  # missing journal caches under the zero stamp; creation changes it
    except AttributeError:
        stamp = None
    full = None
    if stamp is not None:
        with _RECEIPT_CACHE_LOCK:
            hit = _RECEIPT_CACHE.get(stamp)
            if hit is not None:
                full = hit
    if full is None:
        full = _receipt_view_compute(store, name, None)
        if stamp is not None:
            with _RECEIPT_CACHE_LOCK:
                if len(_RECEIPT_CACHE) > 512:
                    _RECEIPT_CACHE.clear()
                _RECEIPT_CACHE[stamp] = _receipt_copy(full)
    if reference is None:
        return _receipt_copy(full)
    items = [dict(item) for item in full.get("items") or [] if item.get("id") == reference]
    derived = dict(full)
    derived["items"] = items
    derived["omitted"] = 0
    if "pending" in full:
        derived["pending"] = sum(1 for item in items
                                  if item.get("accepted") and item.get("delivery_status") == "pending")
    return derived


def _receipt_view_compute(store, name, reference=None):
    """Only persisted evidence counts. Unknown schemas/damage do not become zeros."""
    unknown = {"status": "unavailable", "items": [], "counts": None, "omitted": None}
    if not callable(getattr(store, "receipts", None)):
        return unknown
    try:
        records = _receipt_records_tail(store, name)
        counts = {"accepted": 0, "delivered": 0, "acknowledged": 0}
        items, seen = [], set()
        for record in records:
            if not isinstance(record, dict):
                raise ValueError("unsupported receipt schema")
            if type(record.get("schema")) is not int or record["schema"] != 1 or record.get("task") != name \
                    or type(record.get("sequence")) is not int or record["sequence"] <= 0:
                raise ValueError("unsupported receipt schema/binding")
            for key in ("queued_epoch", "delivered_epoch", "acknowledged_epoch"):
                stamp = record.get(key)
                if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0:
                    raise ValueError("unsupported receipt evidence")
            identifier, state = record.get("id"), record.get("state")
            if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier) \
                    or identifier in seen or state not in ("intent", "rolled_back", "accepted", "delivered", "acknowledged"):
                raise ValueError("unsupported receipt identity/state")
            seen.add(identifier)
            delivery = record.get("delivery_status")
            if delivery not in ("pending", "attempting", "unknown", "delivered"):
                raise ValueError("unsupported receipt delivery state")
            accepted = state in ("accepted", "delivered", "acknowledged")
            if accepted and (not record["queued_epoch"] or not isinstance(record.get("digest"), str)
                             or not re.fullmatch(r"sha256:[0-9a-f]{64}", record["digest"])):
                raise ValueError("acceptance lacks persisted evidence")
            delivered = accepted and bool(record.get("delivered_epoch"))
            source = record.get("ack_source")
            acknowledged = state == "acknowledged" and isinstance(source, str) \
                and bool(re.fullmatch(r"assistant(?::[A-Za-z0-9_.:-]+)?", source)) \
                and bool(record.get("acknowledged_epoch")) \
                and bool(record.get("ack_digest") or record.get("ack_note"))
            if (state == "acknowledged" and not acknowledged) or (state == "delivered" and not delivered) \
                    or (delivery == "delivered" and not delivered):
                raise ValueError("receipt lacks evidence")
            counts["accepted"] += int(accepted)
            counts["delivered"] += int(delivered)
            counts["acknowledged"] += int(acknowledged)
            if reference is not None and identifier != reference:
                continue
            items.append({"id": identifier, "sequence": record.get("sequence"), "state": state,
                          "accepted": accepted, "delivered": delivered, "acknowledged": acknowledged,
                          "delivery_status": delivery, "ack_source": source if acknowledged else None})
        pending = [item for item in items if item["accepted"] and item["delivery_status"] == "pending"]
        other = [item for item in items if not item["accepted"] or item["delivery_status"] != "pending"]
        latest = (list(reversed(pending)) + list(reversed(other)))[:24]
        return {"status": "ok", "items": list(reversed(latest)), "counts": counts, "pending": len(pending),
                "omitted": max(0, len(items) - 24)}
    except Exception:
        # Deliberately omit journal contents/errors: those can include messages or secrets.
        return dict(unknown, status="unavailable", error="Receipt journal corrupt, unsupported, oversized or unreadable; counts unknown.")


def _fleet_changed_paths(name, meta):
    """Changed-file paths for conflict hints: NAME.changes.json {"names":[...]} wins
    (meta changed_names is no longer maintained); absent/corrupt -> meta fallback."""
    fallback = [path[:512] for path in meta.get("changed_names", "").split(" | ") if path]
    path = safe_task_path(name, ".changes.json")
    if path is None or not os.path.isfile(path):
        return fallback
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return fallback
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, list):
        return fallback
    return [item[:512] for item in names[:100] if isinstance(item, str) and item]


def fleet_payload(parent=None, group=None, limit=100, engine=None):
    """Bounded, cached metadata only: never scan a workspace or launch a provider."""
    from neoxider_agents.ux_tracking import globs_overlap
    def absolute_pattern(directory, pattern):
        # Lexical only: do not resolve/stat a project or reach a UNC/network share.
        value = os.path.normpath(os.path.join(os.path.abspath(directory or HERE), pattern)).replace("\\", "/")
        return value.casefold() if os.name == "nt" else value
    if parent is not None:
        _events.valid_parent(parent)
    if group is not None and (not isinstance(group, str) or len(group) > 512):
        raise ValueError("invalid group filter")
    if engine is not None and (not isinstance(engine, str) or not re.fullmatch(r"[A-Za-z0-9._?-]{1,64}", engine)):
        raise ValueError("invalid engine filter")
    limit = min(_events.bounded_limit(limit), FLEET_TASK_CAP)
    candidates, incomplete = [], False
    try:
        with os.scandir(LOGDIR) as entries:
            for entry in entries:
                if entry.name.endswith(".meta") and not entry.is_symlink() and entry.is_file():
                    name = safe_task_name(entry.name[:-5])
                    if name:
                        try:
                            candidates.append((name, entry.stat().st_mtime_ns))
                        except OSError:
                            candidates.append((name, 0))
    except FileNotFoundError:
        pass
    store, rows, parents, groups, engines = _StateStore(LOGDIR), [], set(), set(), set()
    evaluated = []
    for name, mtime_ns in candidates:
        try:
            meta = dict(line.split("=", 1) for line in _fleet_file(name, ".meta").splitlines() if "=" in line)
        except (OSError, ValueError, UnicodeError):
            incomplete = True
            continue
        par, directory = meta.get("parent", ""), meta.get("dir", "")
        provider = meta.get("engine", "unknown")[:64]
        parents.add(par[:128])
        groups.add(directory[:512])
        engines.add(provider)
        evaluated.append({"name": name, "meta": meta, "mtime_ns": mtime_ns,
                          "state": eff_state(name, meta), "parent": par,
                          "dir": directory, "engine": provider})
    evaluated.sort(key=lambda r: (0 if r["state"] in LIVE_STATES else 1, -r["mtime_ns"], r["name"]))
    filtered = [r for r in evaluated
                if not ((parent is not None and r["parent"] != parent)
                        or (group is not None and r["dir"] != group)
                        or (engine is not None and r["engine"] != engine))]
    if len(filtered) > limit:
        incomplete = True
    for cand in filtered[:limit]:
        name, meta, state = cand["name"], cand["meta"], cand["state"]
        par, directory, provider = cand["parent"], cand["dir"], cand["engine"]
        paths = _fleet_changed_paths(name, meta)
        owns = [pattern.strip()[:128] for pattern in meta.get("owns", "").split(",") if pattern.strip()]
        try:
            cost = float(meta["cost_usd"])
            if not math.isfinite(cost) or cost < 0:
                raise ValueError("invalid cost")
        except (KeyError, TypeError, ValueError):
            cost = None
        rows.append({"name": name, "state": state, "parent": par[:128], "group": directory[:512],
                     "paths": task_paths(name, meta),
                     "engine": provider,
                     "model_requested": (meta.get("model_requested", meta.get("requested_model")) or "")[:128] or None,
                     "model_resolved": (meta.get("resolved_model") or "")[:128] or None,
                     "model_legacy": meta.get("model", "")[:128],
                     "cost": {"amount": cost, "currency": "USD" if cost is not None else None,
                              "provenance": meta.get("cost_source", "Stored task cost_usd telemetry; billing unverified")[:200]
                              if cost is not None else "unknown"},
                     "delta": {"count": int(meta["files"]) if re.fullmatch(r"[0-9]{1,9}", meta.get("files", "")) and meta.get("delta_known") == "1" else None,
                               "paths": paths[:16], "omitted": max(0, len(paths) - 16),
                               "pending": meta.get("delta_pending") == "1", "source": "cached task metadata",
                               "warning": _activity.redact(meta.get("baseline_warning", ""))[:240]},
                     "owns": owns[:4], "owns_omitted": max(0, len(owns) - 4), "declared_overlap": [],
                     "conflicts": [], "receipts": _receipt_view(store, name),
                      "capabilities": provider_capabilities(provider),
                      "handoff_from": meta.get("handoff_from", "")[:128],
                      "handoff_to": meta.get("handoff_to", "")[:128],
                     "reason": _activity.redact(meta.get("reason", ""))[:240],
                     "controls": {"send": True, "stop": state in LIVE_STATES,
                                  "flush": state not in LIVE_STATES or bool(
                                      meta.get("core_version") and meta.get("session") and
                                      PROVIDERS.get(provider, {}).get("supports_interrupt", True)),
                                  "resume": state not in LIVE_STATES},
                     "_paths": set(paths), "_meta": meta})
    comparisons = 0
    comparison_incomplete = any(row["owns_omitted"] or any(len(pattern.strip()) > 128
                                for pattern in row["_meta"].get("owns", "").split(","))
                                or len(row["_meta"].get("dir", "")) > 512 for row in rows)
    for index, left in enumerate(rows):
        for right in rows[index + 1:]:
            comparisons += 1
            if comparisons > 2000:
                comparison_incomplete = True
                break
            # Declarations are possible overlaps, not write enforcement or authorship proof.
            if left["state"] in LIVE_STATES and right["state"] in LIVE_STATES \
                    and len(left["_meta"].get("dir", "")) <= 512 and len(right["_meta"].get("dir", "")) <= 512 and any(
                    globs_overlap(absolute_pattern(left["_meta"].get("dir", ""), a.strip()),
                                  absolute_pattern(right["_meta"].get("dir", ""), b.strip()))
                    for a in left["_meta"].get("owns", "").split(",")[:4]
                    for b in right["_meta"].get("owns", "").split(",")[:4]
                    if a.strip() and b.strip() and len(a.strip()) <= 128 and len(b.strip()) <= 128):
                for one, other in ((left, right), (right, left)):
                    if len(one["declared_overlap"]) < 8:
                        one["declared_overlap"].append(other["name"])
            shared = left["_paths"] & right["_paths"] if left["_meta"].get("dir") == right["_meta"].get("dir") else set()
            if shared:
                for one, other in ((left, right), (right, left)):
                    if len(one["conflicts"]) < 8:
                        one["conflicts"].append({"task": other["name"], "paths": sorted(shared)[:8],
                                                 "note": "Shared cached delta; authorship/timing unverified"})
        if comparisons > 2000:
            break
    summary = {"active": 0, "done": 0, "attention": 0, "error": 0}
    for row in rows:
        row.pop("_paths")
        row.pop("_meta")
        state = row["state"]
        bucket = "done" if state == "done" else "error" if state in ("error", "limited", "silent") \
            else "active" if state in ("running", "idle") else "attention"
        summary[bucket] += 1
    payload = {"tasks": rows, "summary": summary, "summary_scope": "returned page",
               "parents": sorted(parents)[:64], "groups": sorted(groups)[:64], "engines": sorted(engines)[:64],
               "incomplete": incomplete or len(parents) > 64 or len(groups) > 64 or len(engines) > 64,
               "comparison_incomplete": comparison_incomplete,
               "attribution": "Cached deltas and declared scopes do not prove authorship or enforce writes."}
    while rows and len(json.dumps(payload).encode("utf-8")) > FLEET_JSON_CAP:
        rows.pop()
        payload["incomplete"] = True
        # Recompute page counts after byte bounding; no discarded task remains counted.
        summary.update({key: 0 for key in summary})
        for row in rows:
            state = row["state"]
            summary["done" if state == "done" else "error" if state in ("error", "limited", "silent")
                    else "active" if state in ("running", "idle") else "attention"] += 1
    return payload


def task_events_payload(task, after=None, limit=16, consumer=None):
    if after is None:
        after = {"task": task, "seq": 0}
    if not isinstance(after, dict):
        raise ValueError("after must be a task-bound cursor object")
    after = {"task": task, "seq": _events.cursor_value(after, task)}
    if consumer is not None:
        if not isinstance(consumer, str):
            raise ValueError("consumer must be text")
        _events.valid_consumer(consumer)
    store = _events.EventStore(LOGDIR)
    page = store.read(task, after=after, limit=min(_events.bounded_limit(limit), 32)).to_dict()
    if after["seq"] > page["head"]:
        raise ValueError("event cursor is ahead of task head")
    while page["events"] and len(json.dumps(page).encode("utf-8")) > FLEET_JSON_CAP:
        page["events"].pop()
        page["cursor"] = {"task": task, "seq": page["events"][-1]["seq"] if page["events"] else after["seq"]}
        page["more"] = page["cursor"]["seq"] < page["head"]
        page["truncated"] = True
    return page

# Doctor/provider-info both shell out to agent.sh, which is not cheap (subprocess + the
# provider's own CLI --version/login calls) -- cache each by key with a short TTL so switching
# providers or an idle poll doesn't re-shell-out every few seconds. A manual "refresh" button in
# the GUI bypasses the cache via ?force=1. Read-through: return the cached value if still fresh,
# otherwise recompute and repopulate -- and always keep the last-good value even on a failed
# recompute, so a transient error doesn't blank out a panel that was showing good data.
_CACHE = {}
_CACHE_TTL = 30
_DOCTOR_REFRESHING = False
_DOCTOR_LOCK = threading.Lock()

def _cached(key, compute, force=False):
    now = time.time()
    hit = _CACHE.get(key)
    if not force and hit and (now - hit["at"]) < _CACHE_TTL:
        return hit["value"], True
    value = compute()
    _CACHE[key] = {"value": value, "at": now}
    return value, False

def provider_info(engine, force=False):
    """Info for one provider, for the right-hand panel (limits where the CLI exposes them).
    Shells out to `agent.sh provider-info <engine>`, which loads providers/<engine>/provider.py
    and calls its provider_<engine>_doctor — all per-engine logic lives in the plugin, not here."""
    def compute():
        raw = run_sync(["provider-info", engine], timeout=25)
        try:
            return json.loads(raw)
        except ValueError:
            return {"engine": engine, "version": "NOT_FOUND", "available": False,
                    "login": "", "limits": None, "note": "provider-info returned invalid JSON"}
    info, cached = _cached("provider:" + engine, compute, force)
    info = dict(info)
    info["now"] = time.time()
    info["cached"] = cached
    return info

def parse_doctor_text(text):
    """Best-effort parser for pre-JSON doctor output and old persistent caches. New agent.sh
    returns structured JSON, but keeping this makes upgrades cache-safe and prevents a malformed
    probe from turning into a raw error box."""
    payload = {"generated_at": time.time(), "engines": [], "raw": text or "",
               "deep_engines": []}
    by_name = {}
    in_engines = False
    current_limit_engine = None
    for line in (text or "").splitlines():
        if line.startswith("=== engines"):
            in_engines = True; current_limit_engine = None; continue
        if line.startswith("==="):
            in_engines = False
            m = re.match(r"===\s+(codex|claude)\s+", line)
            current_limit_engine = m.group(1) if m else None
            continue
        if in_engines:
            m = re.match(r"\s*(\w+)\s+(ok|-|—)\s+(.*)", line)
            if m:
                name, marker, version = m.groups()
                info = by_name.setdefault(name, {"engine": name, "version": "", "available": True,
                                                  "login": "", "limits": None, "note": ""})
                info["available"] = marker == "ok"
                info["version"] = version if marker == "ok" else "NOT_FOUND"
                info["state"] = "ok" if marker == "ok" else "not_installed"
                continue
            m = re.match(r"\s*(\w+)\s+auth\s+(.*)", line)
            if m and m.group(1) in by_name:
                info = by_name[m.group(1)]; info["login"] = m.group(2)
                if re.search(r"required|not logged|logged out", info["login"], re.I):
                    info["state"] = "not_logged_in"
        elif current_limit_engine:
            m = re.match(r"\s*(\w+)\s+\[[#-]+\]\s+([\d.]+)%\s+\(window\s+(\d+)([dhm])\)(?:\s+resets in\s+(\d+)h(\d+)m)?", line)
            if m and current_limit_engine in by_name:
                label, used, amount, unit, hours, minutes = m.groups()
                scale = {"m": 1, "h": 60, "d": 1440}[unit]
                win = {"label": label, "used_percent": float(used),
                       "window_minutes": int(amount) * scale, "resets_at": None}
                if hours is not None:
                    win["resets_at"] = time.time() + int(hours) * 3600 + int(minutes) * 60
                limits = by_name[current_limit_engine].setdefault("limits", None)
                if not limits:
                    limits = {"source": "legacy_text", "plan_type": "?", "windows": []}
                    by_name[current_limit_engine]["limits"] = limits
                limits["windows"].append(win)
    payload["engines"] = list(by_name.values())
    return payload

def _doctor_valid(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("raw"), str):
        return False
    rows = payload.get("engines")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False
    return any(
        (row.get("state") not in ("timeout", "error", "checking") and isinstance(row.get("available"), bool))
        or any(row.get(key) for key in ("limits", "usage", "limit_refusal")) for row in rows)

def _load_doctor_cache(path=None):
    path = path or DOCTOR_CACHE_FILE
    try:
        with open(path, encoding="utf-8") as f:
            hit = json.load(f)
        if isinstance(hit, dict) and isinstance(hit.get("at"), (int, float)) and _doctor_valid(hit.get("value")):
            _CACHE["doctor"] = hit
            return True
    except (OSError, ValueError, TypeError):
        pass
    return False

def _save_doctor_cache(hit, path=None):
    path = path or DOCTOR_CACHE_FILE
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hit, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        pass                         # memory cache still works on a read-only/unavailable log dir

def _compute_doctor():
    raw = run_sync(["doctor", "--json"], timeout=60)
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = parse_doctor_text(raw)
    if not _doctor_valid(payload) or not payload["engines"] or raw.startswith("error:"):
        raise ValueError("doctor returned no usable data")
    return payload

def _refresh_doctor_worker():
    global _DOCTOR_REFRESHING
    try:
        payload = _compute_doctor()
        with _DOCTOR_LOCK:
            old = {row["engine"]: row for row in _CACHE.get("doctor", {}).get("value", {}).get("engines", [])
                   if isinstance(row, dict) and "engine" in row}
            for row in payload["engines"]:
                previous = old.get(row.get("engine"), {})
                if row.get("state") in ("timeout", "error") and not row.get("limits") and previous.get("limits"):
                    row["limits"] = {**previous["limits"], "source": "doctor_cache"}
            hit = {"value": payload, "at": time.time()}
            _CACHE["doctor"] = hit
        _save_doctor_cache(hit)
    except Exception:
        pass                         # never replace last-known-good data with an error/timeout
    finally:
        with _DOCTOR_LOCK:
            _DOCTOR_REFRESHING = False

def _start_doctor_refresh(force=False):
    global _DOCTOR_REFRESHING
    hit = _CACHE.get("doctor")
    if not force and hit and time.time() - hit["at"] < _CACHE_TTL:
        return False
    with _DOCTOR_LOCK:
        if _DOCTOR_REFRESHING:
            return False
        _DOCTOR_REFRESHING = True
    threading.Thread(target=_refresh_doctor_worker, daemon=True).start()
    return True

def _empty_doctor_payload():
    return {"generated_at": 0, "engines": [
        {"engine": eng, "version": "", "available": None, "login": "", "limits": None,
         "note": "", "state": "checking"} for eng in ENGINES],
        "raw": "", "deep_engines": []}

def doctor_cached_only(refresh=False, force=False):
    """Return last-known-good structured data immediately, including across panel restarts.
    Optionally start a refresh in a daemon thread; this function itself never waits for a CLI."""
    if "doctor" not in _CACHE:
        _load_doctor_cache()
    if refresh:
        _start_doctor_refresh(force)
    hit = _CACHE.get("doctor")
    value = dict(hit["value"]) if hit else _empty_doctor_payload()
    age = max(0, time.time() - hit["at"]) if hit else None
    value.update({"cached": bool(hit), "stale": age is None or age >= _CACHE_TTL,
                  "age_seconds": age, "refreshing": _DOCTOR_REFRESHING})
    return value

def doctor_text(force=False):
    """Synchronous compatibility helper used by tests/older callers; timeout is deliberately
    well above measured runtime and errors never overwrite a good cache."""
    if not force and "doctor" in _CACHE and time.time() - _CACHE["doctor"]["at"] < _CACHE_TTL:
        return _CACHE["doctor"]["value"]["raw"], True
    try:
        payload = _compute_doctor()
        hit = {"value": payload, "at": time.time()}
        _CACHE["doctor"] = hit; _save_doctor_cache(hit)
        return payload["raw"], False
    except Exception:
        hit = _CACHE.get("doctor")
        return (hit["value"]["raw"], True) if hit else ("", True)

def engine_model_details(engine, force=False):
    """Read-only advertised metadata. A discovery failure is explicit, never availability."""
    from neoxider_agents.model_catalog import catalogue
    try:
        payload, unused = _cached("model-details:" + engine, lambda: catalogue(engine), force)
        return payload
    except (OSError, ValueError, RuntimeError, TimeoutError):
        return {"engine": engine, "source": "configured", "discovery_state": "error",
                "note": "Discovery failed; configured hints only, modes and availability unknown.",
                "models": [{"id": model, "efforts": [], "effort_source": "unknown", "availability": "unprobed"}
                           for model in (PROVIDERS.get(engine) or {}).get("models", [])]}


def engine_models(engine, force=False):
    return [model["id"] for model in engine_model_details(engine, force)["models"]]

def codex_limits():
    """primary/secondary codex rate-limits only, via the same provider-info plugin path
    (kept for the standalone /api/limits endpoint)."""
    return provider_info("codex").get("limits")

# ---- OpenAI-compatible bridges (agent.sh openai-server) ---------------------------------
# Each running bridge self-registers a bridge-<port>.json in BRIDGES_DIR (see openai_server.py).
# The GUI lists them, probes /health for live status, and can start/stop them.

def _bridge_health(base_url, timeout=1.5):
    """GET <base_url>/health. Returns the parsed dict if the bridge answers, else None
    (unreachable = dead/stale)."""
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # expected for a dead/busy bridge -- DEBUG-gated, type only
        LOG.debug("health probe failed (%s)", type(e).__name__)
        return None

def list_bridges():
    """All known bridges with a live/stale flag. A file whose port no longer answers /health
    and is older than a few seconds is pruned (the process died without cleaning up, e.g. it
    was force-killed) so the panel doesn't accumulate ghosts."""
    out = []
    try:
        files = sorted(glob.glob(os.path.join(BRIDGES_DIR, "bridge-*.json")))
    except OSError:
        files = []
    nowt = time.time()
    for bf in files:
        try:
            with open(bf, encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            continue
        # each bridge request (claude/codex/gemini engines) spawns an `openai-<port>-<hex>` task
        # whose full transcript lands in LOGDIR -- surface the count so the user knows requests
        # are logged and can jump to them. opencode proxies to `opencode serve` and logs nothing here.
        port = rec.get("port", 0)
        try:
            rec["requests"] = len(glob.glob(os.path.join(LOGDIR, "openai-%d-*.log" % port)))
        except Exception:
            rec["requests"] = 0
        health = _bridge_health(rec.get("base_url") or "")
        if health is not None:
            rec["live"] = True
            rec["health"] = health
        elif not port_available(port):
            # /health didn't answer but the port is still bound -> the bridge is ALIVE but busy
            # handling a request (a completion holds its lock; /health is momentarily slow). Do
            # NOT prune it -- that was deleting live bridges mid-request. Show it as busy instead.
            rec["live"] = True
            rec["busy"] = True
        elif (nowt - rec.get("started", 0)) > 5:
            # port is genuinely free (nothing listening) and it's not a just-launched bridge
            # still binding -> the process is gone; remove the stale registry file.
            try:
                os.remove(bf)
            except OSError:
                pass
            LOG.debug("pruned stale bridge registry (port %d no longer answers /health)", port)
            continue
        else:
            rec["live"] = False
        out.append(rec)
    out.sort(key=lambda r: r.get("started", 0), reverse=True)
    return out

def port_available(port, host="0.0.0.0"):
    """True if the port is genuinely free right now. Binds 0.0.0.0 with SO_EXCLUSIVEADDRUSE on
    Windows so the test fails if ANYTHING already holds the port -- a bridge bound to 127.0.0.1
    (localhost mode) OR to 0.0.0.0 (LAN mode). WHY not 127.0.0.1: Windows lets you bind
    127.0.0.1:P even while 0.0.0.0:P is in use, so a loopback bind-test missed LAN bridges and
    reported a busy port as free. Also catches Windows reserved ranges (WinError 10013)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        s.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()

def lan_ips():
    """This host's non-loopback IPv4 addresses, for printing a URL the other device can actually
    open (mirrors openai_server.py's _lan_ips). Connect-less UDP socket: no packets are sent."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        finally:
            s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return ips


def kill_pid(pid):
    """Terminate a bridge process by pid. taskkill /T on Windows (the core launches
    python, so the recorded pid IS python, but /T also reaps any stragglers); SIGTERM elsewhere."""
    if isinstance(pid, bool) or isinstance(pid, float):
        # JSON true would coerce to pid 1 and 1.9/1.0 would silently truncate to 1 -- refuse
        # the type confusion before any numeric conversion (also covers nan/inf OverflowError).
        LOG.warning("kill_pid: refusing non-integer pid %r", pid)
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        # 0 and negative pids are signal targets for whole process groups (or every
        # killable process) on POSIX -- never hand one to os.kill or taskkill.
        LOG.warning("kill_pid: refusing non-positive pid %s", pid)
        return False
    try:
        if os.name == "nt":
            proc = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                  capture_output=True, timeout=10,
                                  **_hidden_windows_kwargs())
            if proc.returncode != 0:
                LOG.warning("kill_pid: could not terminate pid %s (taskkill status=%s)",
                            pid, proc.returncode)
                return False
        else:
            os.kill(pid, 15)
        return True
    except Exception as e:  # exception type/status only -- never the surrounding command line
        status = getattr(e, "returncode", getattr(e, "winerror", None))
        LOG.warning("kill_pid: could not terminate pid %s (%s%s)", pid, type(e).__name__,
                    "" if status is None else " status=%s" % status)
        return False

def coerce_port(value, default=None):
    """An integer TCP port in 1..65535, or `default`; every user-supplied bridge port goes
    through this so garbage can't become bridge--1.json or a 70000 bind."""
    if isinstance(value, bool) or isinstance(value, float):
        return default
    if isinstance(value, int):
        p = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        p = int(value.strip())
    else:
        return default
    return p if 1 <= p <= 65535 else default


def _read_bridge_registration(port):
    path = os.path.join(BRIDGES_DIR, "bridge-%d.json" % port)
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) and coerce_port(rec.get("port")) == port else None
    except (OSError, ValueError, TypeError):
        return None


def _windows_process_descends_from(child_pid, ancestor_pid):
    """Use the native process snapshot to prove a Windows child belongs to our bash wrapper."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W))
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W))
        kernel32.Process32NextW.restype = wintypes.BOOL
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if snapshot == wintypes.HANDLE(-1).value:
            return False
        try:
            parents = {}
            entry = ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)
        current = child_pid
        seen = set()
        while current and current not in seen:
            if current == ancestor_pid:
                return True
            seen.add(current)
            current = parents.get(current)
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return False


def _registration_belongs_to_process(rec, proc):
    """Return whether this exact spawned child wrote the registry record.

    Two concurrent starts can both observe a free port before either binds it. The losing child
    may remain alive just long enough to observe the winner's registry and occupied socket, so
    liveness plus port ownership alone is not proof that *our* child became ready.
    """
    expected_pid = getattr(proc, "pid", None)
    registered_pid = rec.get("pid") if isinstance(rec, dict) else None
    if not (isinstance(expected_pid, int) and not isinstance(expected_pid, bool)
            and expected_pid > 0 and isinstance(registered_pid, int)
            and not isinstance(registered_pid, bool) and registered_pid > 0):
        return False
    return (registered_pid == expected_pid
            or _windows_process_descends_from(registered_pid, expected_pid))


def _await_bridge_ready(port, proc, timeout=15.0):
    """Wait until this exact child is alive, bound, and owns the registry for the port."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and hasattr(proc, "poll") and proc.poll() is not None:
            return None, "bridge process exited before it became ready"
        rec = _read_bridge_registration(port)
        if (rec is not None and _registration_belongs_to_process(rec, proc)
                and not port_available(port)):
            # Registration is written after bind. Recheck child liveness after both observations
            # so a process that exited during the probe is never reported as ready.
            if proc is not None and hasattr(proc, "poll") and proc.poll() is not None:
                return None, "bridge process exited while registering"
            return rec, ""
        time.sleep(0.1)
    return None, "bridge did not bind and register within %.1fs" % timeout


@dataclass(frozen=True)
class BridgeLaunchConfig:
    engine: str
    port: int
    model: str
    effort: str
    dir: str
    terminal: bool
    api_key: str
    localhost: bool
    lan: bool
    host: str


def _bridge_text_error(field, value, option_operand=False):
    """Return why a form string cannot survive the argv/env boundaries, or ``None``.

    ``Popen`` rejects NUL outright. Lone UTF-16 surrogates cannot be encoded reliably across
    POSIX argv, Windows command lines, and Git Bash. Newlines would corrupt agent.sh's line-based
    task metadata (and cannot form a usable HTTP API-key header). Model/effort/dir are operands to
    parsers that deliberately treat a leading dash as another option.
    """
    if "\0" in value:
        return "%s must not contain NUL" % field
    if "\r" in value or "\n" in value:
        return "%s must not contain line breaks" % field
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        return "%s contains text that cannot be passed to a child process" % field
    if option_operand and value.startswith("-"):
        return "%s must not look like a command-line option" % field
    return None


def _bridge_native_dir(path):
    """Translate the supported GUI directory forms to a path native Python can inspect.

    The child still receives the canonical Git-Bash form. This conversion exists only for the
    no-shell preflight: on Windows, ``/c/Work`` must be checked as ``C:/Work`` rather than against
    the current drive's root. Relative paths are resolved exactly where ``spawn`` launches the
    bridge (``HERE``), so validation and eventual execution agree.
    """
    candidate = path.replace("\\", "/")
    if os.name == "nt":
        drive_path = re.match(r"^/([A-Za-z])(?:/(.*))?$", candidate)
        if drive_path:
            candidate = "%s:/%s" % (drive_path.group(1).upper(), drive_path.group(2) or "")
    if not os.path.isabs(candidate):
        candidate = os.path.join(HERE, candidate)
    return candidate


_BRIDGE_PORTABLE_PROCESS_TEXT_LIMIT = 30000


def _bridge_command_args(cfg, port):
    """The one argv contract shared by preflight sizing and the actual launch."""
    args = ["openai-server", "-e", cfg.engine, "-p", str(port)]
    if cfg.model:
        args += ["-m", cfg.model]
    if cfg.effort:
        args += ["-f", cfg.effort]
    if cfg.dir:
        args += ["-C", cfg.dir]
    args += ["--localhost"] if cfg.localhost else ["--lan"]
    return args


def _bridge_process_payload_error(cfg):
    """Reject payloads beyond a conservative cross-platform argv/environment boundary."""
    command_line = subprocess.list2cmdline([PYTHON, SK] + _bridge_command_args(cfg, cfg.port))
    if len(command_line) > _BRIDGE_PORTABLE_PROCESS_TEXT_LIMIT:
        return "bridge command-line values are too long to launch portably"
    if cfg.api_key:
        child_env = os.environ.copy()
        child_env["AGENT_OPENAI_KEY"] = cfg.api_key
        environment_size = 1 + sum(
            len(key) + len(value) + 2 for key, value in child_env.items())
        if environment_size > _BRIDGE_PORTABLE_PROCESS_TEXT_LIMIT:
            return "api_key is too long to pass in the child environment"
    return None


def _bridge_preflight(data):
    """Normalize and fully validate one bridge launch before stopping/spawning anything."""
    if not isinstance(data, dict):
        return None, "bridge configuration must be a JSON object"
    engine_value = data.get("engine", "codex")
    if engine_value is None or engine_value == "":
        engine_value = "codex"
    if not isinstance(engine_value, str):
        return None, "provider must be a known provider id"
    engine = engine_value.strip()
    if engine.startswith("-") or engine not in PROVIDERS:
        return None, "unknown provider: %s" % engine[:80]
    asked_raw = data.get("port")
    port = 8801 if asked_raw in (None, "") else coerce_port(asked_raw)
    if port is None:
        return None, "port must be an integer in 1..65535"
    localhost_only = data.get("localhost", True)
    if not isinstance(localhost_only, bool):
        return None, "localhost must be a boolean"
    host = "127.0.0.1" if localhost_only else "0.0.0.0"
    terminal = data.get("terminal", False)
    if not isinstance(terminal, bool):
        return None, "terminal must be a boolean"
    normalized = {}
    for field in ("model", "effort", "dir", "api_key"):
        value = data.get(field, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            return None, "%s must be a string" % field
        normalized[field] = value.strip()
    for field in ("model", "effort", "dir", "api_key"):
        text_error = _bridge_text_error(
            field, normalized[field], option_operand=field in ("model", "effort", "dir"))
        if text_error:
            return None, text_error
    launch_dir = to_git_bash_path(normalized["dir"])
    if launch_dir:
        try:
            usable_dir = os.path.isdir(_bridge_native_dir(launch_dir))
        except (OSError, ValueError, UnicodeError):
            usable_dir = False
        if not usable_dir:
            return None, "dir must name an existing directory"
    api_key = normalized["api_key"]
    if not localhost_only and not api_key:
        return None, "LAN bridge requires an API key"
    cfg = BridgeLaunchConfig(
        engine=engine, port=port, model=normalized["model"], effort=normalized["effort"],
        dir=launch_dir, terminal=terminal, api_key=api_key,
        localhost=localhost_only, lan=not localhost_only, host=host)
    payload_error = _bridge_process_payload_error(cfg)
    if payload_error:
        return None, payload_error
    refusal = _bridge_runtime.validate_network_config(cfg)
    if refusal:
        return None, refusal
    return cfg, ""


def _launch_bridge(cfg, allow_port_reassignment=True):
    """Launch an already-preflighted config without reinterpreting untrusted form values."""
    port = cfg.port
    # A busy/reserved port used to fail silently ("clicked start, nothing appeared"). Instead,
    # walk up to the next free port so the click always launches something; tell the client which
    # port was actually used (and whether it differs from what was asked).
    asked = port
    if not port_available(port):
        if not allow_port_reassignment:
            return {"error": "port %d is still in use -- no new bridge was started" % port,
                    "port": port, "asked_port": asked}
        found = None
        for cand in range(port + 1, port + 50):
            if port_available(cand):
                found = cand
                break
        if found is None:
            return {"error": "no free port near %d" % asked}
        port = found
    # A free port proves any same-port registry is stale. Remove it before launch so readiness
    # cannot accidentally accept an old record once the new child binds.
    stale_registry = os.path.join(BRIDGES_DIR, "bridge-%d.json" % port)
    try:
        os.remove(stale_registry)
    except OSError:
        pass
    args = _bridge_command_args(cfg, port)
    # An empty key is permitted only for a loopback bridge.  LAN starts are rejected above unless
    # authentication is configured, before any child process is created.
    # Secrets never go in argv (visible to process listings and diagnostics). openai-server
    # already supports AGENT_OPENAI_KEY, so give it only to the child environment.
    child_env = {"AGENT_OPENAI_KEY": cfg.api_key} if cfg.api_key else None
    try:
        proc = spawn(args, terminal=cfg.terminal, extra_env=child_env)
    except (OSError, ValueError) as error:
        # Keep diagnostics useful without echoing argv or the environment (which may carry the
        # API key). Predictable form failures should already have been refused by preflight.
        LOG.warning("bridge launch failed before process creation (%s)", type(error).__name__)
        return {"error": "could not launch bridge (%s)" % type(error).__name__,
                "port": port, "asked_port": asked}
    rec, ready_error = _await_bridge_ready(port, proc)
    if rec is None:
        if proc is not None and getattr(proc, "pid", None):
            kill_pid(proc.pid)
        return {"error": ready_error, "port": port, "asked_port": asked}
    shown = "127.0.0.1" if cfg.host in ("0.0.0.0", "::") else cfg.host
    return {"ok": True, "base_url": "http://%s:%d" % (shown, port),
            "port": port, "asked_port": asked, "reassigned": port != asked,
            "auth": bool(cfg.api_key)}


def start_bridge(data):
    """Preflight and spawn `agent.sh openai-server` from the GUI bridge form."""
    cfg, error = _bridge_preflight(data)
    if cfg is None:
        return {"error": error}
    return _launch_bridge(cfg)

def stop_bridge(port, expected_instance_id=None):
    """Stop the bridge on <port> and drop its registry file -- FAIL-CLOSED: kill_pid runs only
    when the registry record and the live GET /health carry the same non-empty instance_id.
    A supplied expected_instance_id must exactly equal the registry id (a missing registry id
    counts as a mismatch). Unreachable /health never kills: on a still-held port the bridge is
    alive but unverifiable (busy/wedged) -> keep the registry and report ok:false so the user can
    retry; only a genuinely free port proves the process is gone and lets the stale file go.
    Even with matching identity, a missing/unusable pid or a failed kill keeps the registry and
    reports ok:false -- never claim a bridge was stopped when its termination is unconfirmed."""
    coerced = coerce_port(port)
    if coerced is None:
        return {"ok": False, "killed": False, "error": "port must be an integer in 1..65535",
                "port": port}
    port = coerced
    bf = os.path.join(BRIDGES_DIR, "bridge-%d.json" % port)
    rec = {}
    try:
        with open(bf, encoding="utf-8") as f:
            rec = json.load(f)
    except Exception:
        pass
    rec_id = rec.get("instance_id")
    if expected_instance_id is not None and expected_instance_id != rec_id:
        return {"ok": False, "killed": False, "port": port,
                "error": "instance mismatch -- the bridge list is stale, refresh it"}
    health = _bridge_health(rec.get("base_url") or "")
    if health is None:
        if not port_available(port):
            # alive but /health unverifiable (a completion holds its lock, or it is wedged):
            # identity cannot be proven, so never kill AND never drop the registry -- the
            # record is the only thing left to identify this bridge after a retry.
            return {"ok": False, "killed": False, "stale_registry": False, "port": port,
                    "error": "bridge on port %d did not answer /health while the port is "
                             "still in use -- identity unavailable, retry once it is idle" % port}
        # nothing listens -> the recorded process is gone; remove the stale registry safely.
        try:
            os.remove(bf)
        except OSError:
            pass
        LOG.debug("pruned stale bridge registry for port %d (unreachable, port free)", port)
        return {"ok": True, "killed": False, "stale_registry": True, "port": port}
    live_id = health.get("instance_id")
    if rec_id and live_id and live_id != rec_id:
        # someone else owns this port/pid now -- only the stale file may go
        try:
            os.remove(bf)
        except OSError:
            pass
        LOG.debug("dropped stale registry for port %d (another instance owns the port now)", port)
        return {"ok": True, "killed": False, "stale_registry": True, "port": port}
    if not rec_id or not live_id:
        # reachable but identity missing/unprovable on either side -> keep the registry,
        # refuse to kill (fail closed), let the panel surface the error.
        return {"ok": False, "killed": False, "stale_registry": False, "port": port,
                "error": "could not verify the bridge identity on port %d -- "
                         "refresh the list and retry" % port}
    pid = rec.get("pid")
    if not pid or not kill_pid(pid):
        # identity matched, but the kill could not be confirmed (missing/unusable pid, or
        # kill_pid failed) -- the bridge may still be running: keep the registry (it is the
        # only handle left for a retry) and fail closed so a restart never spawns on top.
        reason = ("no usable process id in its registry entry" if not pid
                  else "its recorded process did not terminate")
        LOG.warning("stop_bridge: refusing to drop registry for port %d -- %s", port, reason)
        return {"ok": False, "killed": False, "stale_registry": False, "port": port,
                "error": "could not stop the bridge on port %d -- %s, "
                         "refresh the list and retry" % (port, reason)}
    try:
        os.remove(bf)
    except OSError:
        pass
    return {"ok": True, "killed": True, "port": port}

def restart_bridge(data):
    """Stop the bridge on <port> and relaunch it on the SAME port with new engine/model/effort/
    localhost/dir -- lets the GUI switch a running bridge's model (and local/LAN binding) in place
    without retyping the whole form. Aborts with the stop error when stopping failed (held or
    unverifiable bridge) and never silently launches on another port."""
    cfg, error = _bridge_preflight(data)
    if cfg is None:
        return {"ok": False, "error": error}
    port = cfg.port
    old = _read_bridge_registration(port)
    if old and old.get("auth") and not cfg.api_key:
        return {"ok": False, "error": "this bridge is authenticated; re-enter its API key "
                                             "before restarting so protection is not dropped",
                "port": port}
    stopped = stop_bridge(port, data.get("instance_id"))
    if not stopped.get("ok"):
        return {"ok": False, "error": stopped.get("error")
                or "could not stop the bridge on port %d" % port,
                "port": port, "stopped": stopped}
    for _ in range(20):  # give the kernel up to ~3s to free the port after the kill
        if port_available(port):
            break
        time.sleep(0.15)
    else:
        # stopping claimed success but the port never freed (e.g. a foreign live bridge owns
        # it): launching now would silently reassign ports -- refuse instead.
        return {"ok": False, "error": "port %d is still in use -- the old bridge did not "
                                      "release it, no new bridge was started" % port,
                "port": port}
    return _launch_bridge(cfg, allow_port_reassignment=False)

# Set by main(): when non-empty, the shared secret required from every client, including loopback.
GUI_TOKEN = ""
TOKEN_COOKIE = "agent_gui_token"


def is_loopback(addr):
    """True for 127.0.0.0/8 and ::1 (incl. the IPv4-mapped ::ffff:127.0.0.1 form)."""
    a = (addr or "").strip()
    if a.startswith("::ffff:"):
        a = a[7:]
    return a == "::1" or a.startswith("127.")


def presented_token(headers, path):
    """The token this request carries, from (in order) ?token=, X-Agent-Token, or the cookie."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(path or "").query)
    tok = (q.get("token") or [""])[0].strip()
    if tok:
        return tok
    tok = (headers.get("X-Agent-Token") or "").strip()
    if tok:
        return tok
    cookie = headers.get("Cookie") or ""
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k == TOKEN_COOKIE:
            return urllib.parse.unquote(v.strip())
    return ""


def gui_authorized(client_addr, headers, path):
    """Token authentication, independent of the peer address.

    A reverse proxy normally makes every request appear to come from loopback, so a configured
    token must never be bypassed just because ``client_addr`` is local.
    """
    if not GUI_TOKEN:
        return True
    import hmac
    return hmac.compare_digest(presented_token(headers, path), GUI_TOKEN)


def loopback_host_allowed(headers):
    """Host header names localhost or a loopback IP (the tokenless allow-list, B11)."""
    host = (headers.get("Host") or "").strip()
    if not host or any(ch in host for ch in ("/", "\\", "@", ",")):
        return False
    try:
        hostname = (urllib.parse.urlsplit("//" + host).hostname or "").lower()
    except ValueError:
        return False
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False  # e.g. 127.evil.com / 127.999.x.x DNS-rebinding shapes


def tokenless_post_is_same_origin(client_addr, headers):
    """CSRF guard for the historic tokenless loopback mode.

    Non-browser local clients remain usable with ``Host: 127.0.0.1:<port>`` and
    ``Content-Type: application/json``. Browsers additionally send Origin and/or
    Sec-Fetch-Site; if present those headers must prove a same-origin navigation.
    """
    if GUI_TOKEN or not is_loopback(client_addr):
        return bool(GUI_TOKEN)
    host = (headers.get("Host") or "").strip()
    if not loopback_host_allowed(headers):
        return False
    fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if fetch_site and fetch_site not in ("same-origin", "none"):
        return False
    origin = (headers.get("Origin") or "").strip()
    if origin:
        try:
            origin_url = urllib.parse.urlsplit(origin)
        except ValueError:
            return False
        if origin_url.scheme not in ("http", "https") or origin_url.netloc.lower() != host.lower():
            return False
    return True


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):  # request lines at DEBUG only (AGENT_LOG_LEVEL); token/key
        # Omit the complete query string. Redaction by key is insufficient because names and
        # separators can be percent-encoded, and unknown future secret parameters must be safe.
        line = fmt % a if a else fmt
        line = re.sub(r'("(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)(\S+)(\s+HTTP/)',
                      lambda m: m.group(1) + urllib.parse.urlsplit(m.group(2)).path + m.group(3),
                      line, count=1)
        LOG.debug("%s %s", self.address_string(), line)

    def _drain_request_body(self):
        """Discard up to _DRAIN_CAP_BYTES of request body so an early rejection does
        not reset the socket with unread data (Windows 10053, B12)."""
        rfile = getattr(self, "rfile", None)
        if rfile is None:
            return
        raw = (self.headers.get("Content-Length") or "").strip()
        if not raw:
            return
        if not (raw.isascii() and raw.isdigit()) or len(raw) > 10:
            # Untrusted length: best-effort opportunistic drain of whatever has
            # already arrived (bounded), so closing does not RST the response.
            request = getattr(self, "request", None)
            if request is None:
                try:
                    rfile.read(_DRAIN_CAP_BYTES)
                except (OSError, ValueError):
                    pass
                return
            import select
            drained = 0
            while drained < _DRAIN_CAP_BYTES:
                try:
                    ready, _, _ = select.select([request], [], [], 0.05)
                except (OSError, ValueError):
                    break
                if not ready:
                    break
                try:
                    chunk = rfile.read1(min(65536, _DRAIN_CAP_BYTES - drained))
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                drained += len(chunk)
            return
        remaining = min(int(raw), _DRAIN_CAP_BYTES)
        request = getattr(self, "request", None)
        if request is not None:
            try:
                request.settimeout(2.0)
            except (OSError, ValueError, AttributeError):
                pass
        while remaining > 0:
            try:
                chunk = rfile.read(remaining)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            remaining -= len(chunk)

    def _reject_bad_host(self):
        """Tokenless loopback mode: Host allow-list on EVERY request (GET included, B11).
        Configured-token mode is unchanged (the token check decides)."""
        if GUI_TOKEN:
            return False
        client = self.client_address[0] if self.client_address else ""
        if is_loopback(client) and loopback_host_allowed(self.headers):
            return False
        H._drain_request_body(self)
        self._send(403, json.dumps({"error": "Host header must name a loopback host"}))
        return True

    def _reject_unauthorized(self):
        """401 for a network client with no/!wrong token. Returns True when the caller must stop."""
        if gui_authorized(self.client_address[0] if self.client_address else "", self.headers,
                          self.path):
            return False
        H._drain_request_body(self)
        self._send(401, json.dumps({"error": "missing or invalid token -- open this panel as "
                                             "http://<host>:<port>/?token=<secret>"}))
        return True

    def _reject_mutation(self):
        """Authenticate every POST, enforce JSON, and protect tokenless localhost from CSRF."""
        if self._reject_unauthorized():
            return True
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            H._drain_request_body(self)
            self._send(415, json.dumps({"error": "Content-Type application/json required"}))
            return True
        if not GUI_TOKEN and not tokenless_post_is_same_origin(
                self.client_address[0] if self.client_address else "", self.headers):
            H._drain_request_body(self)
            self._send(403, json.dumps({"error": "tokenless POST requires a loopback Host and "
                                                "same-origin browser headers"}))
            return True
        return False

    def _task_from_query(self, q, must_exist=True):
        raw = (q.get("task") or [""])[0]
        name = safe_task_name(raw)
        if name is None:
            self._send(400, json.dumps({"error": "invalid task name"}))
            return None
        if must_exist and not task_exists(name):
            self._send(404, json.dumps({"error": "task no longer exists"}))
            return None
        return name

    def _maybe_set_token_cookie(self):
        """After a successful ?token=... page load, remember it in a cookie so the page's own
        fetch() calls (which carry no query string) keep working without touching any JS."""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        tok = (q.get("token") or [""])[0].strip()
        if GUI_TOKEN and tok and tok == GUI_TOKEN:
            self.send_header("Set-Cookie",
                             "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=604800"
                             % (TOKEN_COOKIE, urllib.parse.quote(tok, safe="")))

    def _redirect_without_token_query(self, parsed):
        """Bootstrap the auth cookie, then immediately remove the secret from browser history."""
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not any(key == "token" for key, _ in pairs):
            return False
        clean_query = urllib.parse.urlencode([(key, value) for key, value in pairs if key != "token"])
        location = parsed.path or "/"
        if clean_query:
            location += "?" + clean_query
        self.send_response(303)
        self.send_header("Location", location)
        self._maybe_set_token_cookie()
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        if ctype == "text/html" or self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'",
        )
        self.send_header("Content-Length", str(len(b)))
        for key, value in getattr(self, "_pending_headers", {}).items():
            self.send_header(key, value)
        if hasattr(self, "_pending_headers"):
            del self._pending_headers
        self._maybe_set_token_cookie()
        self.end_headers()
        try:
            self.wfile.write(b)
        except ConnectionError:
            pass  # browser navigation or switching tasks cancelled the request

    def do_GET(self):
        if H._reject_bad_host(self):
            return
        if self._reject_unauthorized():
            return
        u = urllib.parse.urlparse(self.path)
        if GUI_TOKEN and H._redirect_without_token_query(self, u):
            return
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            try:
                with open(HTML, "rb") as f:
                    self._send(200, f.read().replace(b"__GUI_DIALOG_SCOPE__", GUI_DIALOG_SCOPE.encode("ascii")),
                               "text/html")
            except OSError:
                self._send(500, "gui.html not found")
        elif u.path == "/api/tasks":
            raw_limit = (q.get("limit") or [""])[0]
            raw_offset = (q.get("offset") or [""])[0]
            raw_older = (q.get("older_than") or [""])[0]
            if (raw_limit and not (raw_limit.isascii() and raw_limit.isdigit() and len(raw_limit) <= 6)) or \
                    (raw_offset and not (raw_offset.isascii() and raw_offset.isdigit() and len(raw_offset) <= 6)):
                return self._send(400, json.dumps({"error": "limit/offset must be non-negative integers"}))
            if raw_older:
                try:
                    float(raw_older)
                except ValueError:
                    return self._send(400, json.dumps({"error": "older_than must be a cursor value"}))
                if len(raw_older) > 32:
                    return self._send(400, json.dumps({"error": "older_than must be a cursor value"}))
            page = task_list_page(int(raw_limit) if raw_limit else TASKS_PAGE_DEFAULT,
                                  int(raw_offset) if raw_offset else None,
                                  raw_older or None)
            body = json.dumps({**page, "engines": ENGINES,
                               "providers": {k: {**v, "capabilities": provider_capabilities(k)}
                                             for k, v in PROVIDERS.items()},
                               "projects": load_projects(),
                               "cwd": to_git_bash_path(os.getcwd())}).encode("utf-8")
            etag = '"%s"' % hashlib.sha256(body).hexdigest()
            _inm = (self.headers.get("If-None-Match") or "").strip()
            if_none = _inm[2:] if _inm.startswith("W/") else _inm
            if if_none == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._pending_headers = {"ETag": etag}
            self._send(200, body)
        elif u.path == "/api/storage":
            try:
                older_arg = _older_than_arg((q.get("older_than") or [None])[0])
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}))
            code, result = storage_space(older_arg)
            if code == 200:
                result["chat_retention_days"] = chat_retention_days()
            self._send(code, json.dumps(result))
        elif u.path == "/api/fleet":
            try:
                result = fleet_payload((q.get("parent") or [None])[0],
                                       (q.get("group") or [None])[0], (q.get("limit") or ["100"])[0],
                                       (q.get("engine") or [None])[0])
                self._send(200, json.dumps(result))
            except (ValueError, OSError):
                self._send(400, json.dumps({"error": "invalid fleet filter or unreadable state"}))
        elif u.path == "/api/task/events":
            name = H._task_from_query(self, q)
            if name is None:
                return
            try:
                raw = (q.get("after") or [None])[0]
                if raw is not None and len(raw) > 512:
                    raise ValueError("cursor too large")
                after = json.loads(raw) if raw is not None else None
                if raw is not None and not isinstance(after, dict):
                    raise ValueError("after must be a task-bound cursor")
                result = task_events_payload(name, after, (q.get("limit") or ["16"])[0],
                                             (q.get("consumer") or [None])[0])
                self._send(200, json.dumps(result))
            except _events.EventError:
                self._send(409, json.dumps({"error": "Durable event journal unreadable or corrupt; cursor unchanged."}))
            except (ValueError, OSError, RecursionError):
                self._send(400, json.dumps({"error": "invalid task-bound cursor, consumer or event page"}))
        elif u.path == "/api/task/receipt":
            name = H._task_from_query(self, q)
            if name is None:
                return
            identifier = (q.get("message_id") or [""])[0]
            if not re.fullmatch(r"[0-9a-f]{32}", identifier):
                return self._send(400, json.dumps({"error": "invalid message UUID"}))
            store = _StateStore(LOGDIR)
            view = _receipt_view(store, name, identifier)
            meta = store.read(name)
            submission_error = meta.get("last_send_error") if meta.get("last_send_error_id") == identifier else None
            self._send(200, json.dumps({"task": name, "message_id": identifier, "status": view["status"],
                                       "receipt": view["items"][0] if view["items"] else None,
                                       "submission_error": _activity.redact(submission_error) if submission_error else None,
                                       "error": view.get("error")}))
        elif u.path == "/api/providers":
            self._send(200, json.dumps({"providers": {k: {**v, "capabilities": provider_capabilities(k)}
                                                      for k, v in PROVIDERS.items()}}))
        elif u.path == "/api/browse":
            self._send(200, json.dumps(browse((q.get("path") or [""])[0])))
        elif u.path == "/api/thread":
            name = H._task_from_query(self, q)
            if name is None:
                return
            self._send(200, json.dumps({"name": name, "log": read_log(name)}))
        elif u.path == "/api/dialog/tool":
            name = H._task_from_query(self, q)
            if name is None:
                return
            tool_id = (q.get("id") or [""])[0]
            try:
                self._send(200, json.dumps(dialog_tool_payload(name, tool_id)))
            except ValueError:
                self._send(400, json.dumps({"error": "invalid task or tool id"}))
        elif u.path == "/api/dialog":
            name = H._task_from_query(self, q)
            if name is None:
                return
            full = (q.get("full") or ["0"])[0] == "1"
            raw_limit = (q.get("limit") or [""])[0]
            since = (q.get("since") or [""])[0]
            raw_after = (q.get("after") or [""])[0]
            raw_before = (q.get("before") or [""])[0]
            if raw_limit and not (raw_limit.isascii() and raw_limit.isdigit() and len(raw_limit) <= 6):
                return self._send(400, json.dumps({"error": "limit must be a positive integer"}))
            for raw_seq in (raw_after, raw_before):
                digits = raw_seq[1:] if raw_seq.startswith("-") else raw_seq
                if raw_seq and not (raw_seq.isascii() and digits.isdigit() and len(digits) <= 12):
                    # merged pre-journal records legitimately carry seq <= 0 (R3-2)
                    return self._send(400, json.dumps({"error": "after/before must be integers"}))
            if full or since or "offset" in q:
                # Legacy step payload (pre-C2 frontend / "show whole dialog").
                try:
                    self._send(200, json.dumps(dialog_payload(name, full=full, offset=(q.get("offset") or [None])[0],
                                                              since=since,
                                                              limit=int(raw_limit) if raw_limit else None)))
                except Exception:  # keep a redacted fallback for damaged provider logs
                    fallback = _activity.redact(read_log(name))
                    self._send(200, json.dumps({"name": name, "state": "?", "engine": "?",
                                                "model": "?", "total_steps": 1, "offset": 0,
                                                "has_more": False, "now": time.time(),
                                                "mtime": 0, "log_size": 0,
                                                "steps": [{"kind": "log", "ts": "", "epoch": None,
                                                           "info": "", "i": 0, "prompt": "",
                                                           "prompt_label": "", "duration_s": None,
                                                           "duration": "",
                                                           "blocks": [{"type": "text", "text": fallback if full else
                                                                       fallback[:_DIALOG_BLOCK_CAP], "truncated":
                                                                       not full and len(fallback) > _DIALOG_BLOCK_CAP}]}],
                                                "parse_error": "Unable to read structured dialog"}))
            else:
                try:
                    self._send(200, json.dumps(dialog_records_payload(
                        name, after=int(raw_after) if raw_after else None,
                        before=int(raw_before) if raw_before else None,
                        limit=int(raw_limit) if raw_limit else None)))
                except Exception:
                    self._send(500, json.dumps({"error": "dialog records unavailable"}))
        elif u.path == "/api/doctor":
            if (q.get("deep") or ["0"])[0] == "1":
                # Explicit user action only: this costs a real model call and may take minutes.
                self._send(200, json.dumps({"raw": run_sync(["doctor", "--deep"], timeout=240)}))
            else:
                force = (q.get("force") or ["0"])[0] == "1"
                cached_only = (q.get("cached") or ["0"])[0] == "1"
                # Always return immediately. The normal/force route merely starts a background
                # refresh; browser polling paints the new snapshot when it is ready.
                self._send(200, json.dumps(doctor_cached_only(not cached_only, force)))
        elif u.path == "/api/limits":
            self._send(200, json.dumps({"limits": codex_limits(), "now": time.time()}))
        elif u.path == "/api/provider":
            eng = (q.get("engine") or ["codex"])[0]
            if eng not in PROVIDERS:
                return self._send(400, json.dumps({"error": "unknown provider"}))
            force = (q.get("force") or ["0"])[0] == "1"
            self._send(200, json.dumps(provider_info(eng, force)))
        elif u.path == "/api/bridges":
            self._send(200, json.dumps({"bridges": list_bridges(), "now": time.time()}))
        elif u.path == "/api/models":
            eng = (q.get("engine") or ["codex"])[0]
            if eng not in PROVIDERS:
                return self._send(400, json.dumps({"error": "unknown provider"}))
            force = (q.get("force") or ["0"])[0] == "1"
            details = engine_model_details(eng, force)
            self._send(200, json.dumps({"engine": eng, "capabilities": provider_capabilities(eng),
                                        "models": [model["id"] for model in details["models"]],
                                        "details": details["models"], "source": details["source"],
                                        "note": details["note"], "discovery_state": details.get("discovery_state", "ok")}))
        elif u.path == "/api/locales":
            self._send(200, json.dumps({"locales": list_locales()}))
        elif u.path == "/api/wait":
            name = H._task_from_query(self, q)
            if name is None:
                return
            timeout = clamp_wait_timeout((q.get("timeout") or [""])[0])
            deadline = time.time() + timeout
            st, meta = task_state(name)
            while st in LIVE_STATES and time.time() < deadline:
                time.sleep(0.5)
                st, meta = task_state(name)
            self._send(200, json.dumps({"name": name, "state": st, "model": meta.get("model", "?"),
                                        "log": read_log(name)}))
        elif u.path == "/api/stream":
            name = H._task_from_query(self, q)
            if name is None:
                return
            self._stream_log(name)
        elif u.path.startswith("/locales/") and u.path.endswith(".json"):
            self._serve_static(LOCALES_DIR, u.path[len("/locales/"):], "application/json")
        elif u.path.startswith("/static/"):
            self._serve_static(STATIC_DIR, u.path[len("/static/"):])
        else:
            self._send(404, "not found")

    def _serve_static(self, root, rel, ctype=None):
        """Serve a file from `root`, rejecting any path that resolves outside it
        (directory traversal via ../ or an absolute path)."""
        rel = urllib.parse.unquote(rel)
        full = os.path.normpath(os.path.join(root, rel))
        root_abs = os.path.abspath(root)
        try:
            inside = os.path.commonpath([root_abs, full]) == root_abs
        except ValueError:
            return self._send(404, "not found")  # e.g. /static/D:/x on Windows (B18)
        if not inside:
            return self._send(403, "forbidden")
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            return self._send(404, "not found")
        if not ctype:
            ext = os.path.splitext(full)[1]
            ctype = {".js": "text/javascript", ".css": "text/css",
                     ".json": "application/json", ".png": "image/png"}.get(ext, "application/octet-stream")
        self._send(200, data, ctype)

    def _stream_log(self, name):
        """Server-Sent Events: tail a task's .log in real time instead of making the client
        poll /api/thread. Sends each new line as its own `data:` event as soon as it's written,
        and a final `event: done` once the task leaves the "running" state (or after ~60s of
        no new output, so a stream never hangs open forever on a stuck/forgotten task)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        sent = 0
        idle = 0
        try:
            while idle < 120:  # 120 * 0.5s = 60s of silence -> give up and close
                text = read_log(name)
                if len(text) > sent:
                    for line in text[sent:].splitlines():
                        self.wfile.write(("data: " + json.dumps(line) + "\n\n").encode("utf-8"))
                    sent = len(text)
                    idle = 0
                    self.wfile.flush()
                else:
                    idle += 1
                st, _ = task_state(name)
                if st not in LIVE_STATES:   # idle = alive but quiet -> keep the stream open
                    self.wfile.write(b"event: done\ndata: {}\n\n")
                    self.wfile.flush()
                    break
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionAbortedError, OSError):
            pass

    def _read_json_object_body(self, max_bytes=None):
        """Request body as a JSON object; answers 400/413 itself, None = caller must stop."""
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len and not (raw_len.isascii() and raw_len.isdigit()):
            self._send(400, json.dumps({"error": "malformed Content-Length header"}))
            return None
        if len(raw_len) > 10:
            self._send(413, json.dumps({"error": "request body too large"}))
            return None
        n = int(raw_len) if raw_len else 0
        if n > (MAX_BODY_BYTES if max_bytes is None else max_bytes):
            H._drain_request_body(self)
            self._send(413, json.dumps({"error": "request body too large"}))
            return None
        try:
            data = json.loads(self.rfile.read(n) if n else b"{}")
        except (ValueError, RecursionError):
            self._send(400, json.dumps({"error": "invalid JSON body"}))
            return None
        if not isinstance(data, dict):
            self._send(400, json.dumps({"error": "request body must be a JSON object"}))
            return None
        return data

    def do_POST(self):
        if H._reject_mutation(self):
            return
        u = urllib.parse.urlparse(self.path)
        data = H._read_json_object_body(self, EVENT_BODY_CAP) if u.path == "/api/task/events/ack" \
            else self._read_json_object_body()
        if data is None:
            return
        if u.path == "/api/task/events/ack":
            name = safe_task_name(data.get("task"))
            if name is None:
                return self._send(400, json.dumps({"error": "invalid task name"}))
            if not task_exists(name):
                return self._send(404, json.dumps({"error": "task no longer exists"}))
            try:
                if set(data) != {"task", "consumer", "cursor"} or not isinstance(data.get("cursor"), dict):
                    raise ValueError("ack requires task, consumer and task-bound cursor")
                _events.cursor_value(data["cursor"], name)
                if not isinstance(data["consumer"], str):
                    raise ValueError("consumer must be text")
                consumer = _events.valid_consumer(data["consumer"])
                result = _events.EventStore(LOGDIR).ack(name, consumer, data["cursor"])
                self._send(200, json.dumps(dict(result, cursor={"task": name, "seq": result["cursor"]})))
            except _events.EventError:
                self._send(409, json.dumps({"error": "Durable event journal unreadable or corrupt; acknowledgment refused."}))
            except (ValueError, OSError):
                self._send(400, json.dumps({"error": "invalid task-bound cursor, consumer or acknowledgment"}))
        elif u.path == "/api/run":
            try:
                prompt = prompt_text(data.get("prompt"))
            except (ValueError, UnicodeError):
                return self._send(400, json.dumps({"error": "invalid prompt or prompt exceeds 1 MiB UTF-8 body limit"}))
            for field in ("dir", "model", "effort"):
                value = data.get(field)
                if value is not None and (not isinstance(value, str) or "\0" in value or len(value) > 4096):
                    return self._send(400, json.dumps({"error": "invalid run option"}))
            rdir = to_git_bash_path(data.get("dir") or "")
            task_name = data.get("name")
            parent_name = data.get("parent")
            if task_name not in (None, "") and safe_task_name(task_name) is None:
                return self._send(400, json.dumps({"error": "invalid task name"}))
            if parent_name not in (None, "") and safe_task_name(parent_name) is None:
                return self._send(400, json.dumps({"error": "invalid parent task name"}))
            engine = data.get("engine") or "codex"
            if not isinstance(engine, str) or engine not in PROVIDERS:
                return self._send(400, json.dumps({"error": "unknown provider"}))
            terminal = data.get("terminal", False)
            if not isinstance(terminal, bool):
                return self._send(400, json.dumps({"error": "terminal must be a boolean"}))
            args = ["run", "-e", engine]
            if data.get("model"):    args += ["-m", data["model"]]
            if data.get("effort"):   args += ["-f", data["effort"]]
            if rdir:                 args += ["-C", rdir]
            if task_name:             args += ["-t", task_name]
            if parent_name:           args += ["-P", parent_name]
            if data.get("progress"): args += ["--progress"]
            try:
                spawn_prompt(args, prompt, terminal=terminal)
            except (OSError, ValueError):
                return self._send(500, json.dumps({"error": "could not launch task"}))
            if rdir:  # remember the project
                register_project(rdir)
            self._send(200, json.dumps({"ok": True, "launcher_started": True, "accepted": False, "status": "pending"}))
        elif u.path in ("/api/task/send", "/api/task/stop", "/api/task/resume", "/api/task/flush"):
            code, result = control_task(data, u.path.rsplit("/", 1)[1])
            self._send(code, json.dumps(result))
        elif u.path == "/api/task/handoff":
            code, result = handoff_task(data)
            self._send(code, json.dumps(result))
        elif u.path == "/api/storage/free":
            code, result = storage_free(data)
            self._send(code, json.dumps(result))
        elif u.path == "/api/storage/autoclean":
            code, result = storage_autoclean(data)
            self._send(code, json.dumps(result))
        elif u.path == "/api/storage/chat-retention":
            code, result = storage_autoclean(data, "chat_retention_days")
            self._send(code, json.dumps(result))
        elif u.path == "/api/reply":
            code, result = control_task(dict(data, message=data.get("answer")), "send")
            self._send(code, json.dumps(result))
        elif u.path == "/api/project":
            d = to_git_bash_path((data.get("dir") or "").strip())
            if not d:
                return self._send(400, json.dumps({"error": "dir required"}))
            pr = register_project(d)
            self._send(200, json.dumps({"ok": True, "projects": pr}))
        elif u.path == "/api/project/free":
            code, result = project_free(data)
            self._send(code, json.dumps(result))
        elif u.path == "/api/bridge/start":
            self._send(200, json.dumps(start_bridge(data)))
        elif u.path == "/api/bridge/stop":
            port = data.get("port")
            if port in (None, ""):
                return self._send(400, json.dumps({"error": "port required"}))
            self._send(200, json.dumps(stop_bridge(port, data.get("instance_id"))))
        elif u.path == "/api/bridge/restart":
            self._send(200, json.dumps(restart_bridge(data)))
        else:
            self._send(404, "not found")

class Srv(ThreadingHTTPServer):
    allow_reuse_address = False  # so we detect "already running" instead of starting a second server on top

def prewarm_cache():
    """Start only one doctor refresh on startup. Doctor already probes every provider, while
    eagerly launching five separate provider-info calls duplicates Windows process creation and
    can exhaust a busy machine; the right-panel provider cache remains lazy."""
    def run():
        # Disk cache is loaded synchronously and the expensive probe starts in its own thread.
        doctor_cached_only(refresh=True)
    threading.Thread(target=run, daemon=True).start()

def is_our_panel(port, token=None):
    """True only if whatever holds <port> answers like THIS panel. The default port is a popular
    one -- it was found occupied by an unrelated WebSocket server, and because the old code treated
    ANY bind failure as "already running", `agent.sh gui` printed a success line and opened a tab
    that could only fail with "invalid Connection header". Identity is checked by asking /api/tasks
    for its shape (works against older panel versions too, unlike a version header)."""
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/api/tasks" % port)
        if token:
            req.add_header("X-Agent-Token", token)
        with urllib.request.urlopen(req, timeout=2) as r:
            o = json.loads(r.read().decode("utf-8", "replace") or "{}")
        return isinstance(o, dict) and "tasks" in o and "engines" in o
    except Exception:
        return False

def choose_port(asked):
    """Decide which port to actually serve on. Returns (port, status):
         "asked" — the requested port is free, use it;
         "ours"  — OUR panel already answers there (caller just opens the browser, no second
                   server: the GUI is shared across providers, so a running one is reused);
         "moved" — the port is held by SOMETHING ELSE; `port` is the next free one;
         "none"  — busy and nothing free nearby.
    The "moved" case is the one that used to be invisible: any bind failure was read as "already
    running", so `agent.sh gui` claimed success while the browser tab hit a foreign server."""
    if port_available(asked):
        return asked, "asked"
    if is_our_panel(asked, GUI_TOKEN):
        return asked, "ours"
    for cand in range(asked + 1, asked + 50):
        if port_available(cand):
            return cand, "moved"
    return asked, "none"

def parse_argv(argv, env):
    """(port, host, token) from the CLI arguments + environment. Kept as a pure function so the
    LAN/token rules are unit-testable without binding a socket.
      - a bare positional number is the port (explicit arg > $AGENT_GUI_PORT > 8765);
      - --lan / $AGENT_GUI_HOST=0.0.0.0 binds all interfaces, --localhost forces loopback back;
      - --token SECRET / $AGENT_GUI_TOKEN is the shared secret for every client.
    Raises SystemExit with an explanation when LAN is requested without a token -- an
    unauthenticated LAN panel is remote code execution, so it must not start (see the docstring)."""
    port = None
    host = (env.get("AGENT_GUI_HOST") or "").strip() or "127.0.0.1"
    token = (env.get("AGENT_GUI_TOKEN") or "").strip()
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--lan":
            host = "0.0.0.0"
        elif a == "--localhost":
            host = "127.0.0.1"
        elif a == "--token":
            token = (argv[i + 1] if i + 1 < len(argv) else "").strip()
            i += 1
        elif a.startswith("--token="):
            token = a.split("=", 1)[1].strip()
        elif a.isdigit():
            port = int(a)
        else:
            raise SystemExit("[agent-gui] unknown argument %r (usage: gui [port] [--lan] "
                             "[--token SECRET] [--localhost])" % a)
        i += 1
    if port is None:
        port = int(env.get("AGENT_GUI_PORT") or 8765)
    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        raise SystemExit(
            "[agent-gui] REFUSING to bind %s without a token.\n"
            "            This panel starts real subagents in full-auto mode in any directory a\n"
            "            caller names -- exposed to the network unauthenticated, that is remote\n"
            "            code execution on this machine.\n"
            "            Start it as:  agent.sh gui %d --lan --token <secret>\n"
            "            (or set AGENT_GUI_TOKEN=<secret>), then open\n"
            "            http://<this-host>:%d/?token=<secret> on the other device." % (host, port, port))
    return port, host, token


def main():
    # explicit CLI arg > $AGENT_GUI_PORT env var > 8765 default -- keeping the port stable
    # across restarts (rather than only ever accepting a positional arg) is what lets a
    # browser tab stay pinned to the same URL run after run. That priority is unchanged; only
    # what happens when the chosen port is BUSY changed (see choose_port).
    global GUI_TOKEN
    asked, host, GUI_TOKEN = parse_argv(sys.argv[1:], os.environ)
    port, how = choose_port(asked)
    if how == "ours":
        url = "http://127.0.0.1:%d" % port
        print("[agent-gui] already running at %s - opening browser" % url)
        try:
            import webbrowser; webbrowser.open(url)
        except Exception:
            pass
        return
    if how == "none":
        print("[agent-gui] ERROR: port %d is busy (held by another program, not this panel) "
              "and no free port in %d..%d - free it or set AGENT_GUI_PORT"
              % (asked, asked + 1, asked + 49))
        return
    if how == "moved":
        print("!" * 72)
        print("[agent-gui] port %d is BUSY - held by another program, not this panel." % asked)
        print("[agent-gui] STARTED ON PORT %d INSTEAD -> http://127.0.0.1:%d" % (port, port))
        print("[agent-gui] (pin that URL, or free port %d / set AGENT_GUI_PORT to pick another)" % asked)
        print("!" * 72)
    url = "http://127.0.0.1:%d" % port
    try:
        srv = Srv((host, port), H)
    except OSError as e:
        # lost a race for the port between the check and the bind (or it is reserved by Windows)
        print("[agent-gui] could not bind %s:%d: %s" % (host, port, e))
        return
    print("[agent-gui] %s  (logs: %s)  Ctrl-C to stop" % (url, LOGDIR))
    if host not in ("127.0.0.1", "localhost", "::1"):
        for ip in lan_ips():
            print("[agent-gui] LAN: http://%s:%d/?token=<your token>  (other devices use THIS url)"
                  % (ip, port))
        print("[agent-gui] the token is required for every request; open the ?token= "
              "url once and the panel stores it in a cookie.")
    prewarm_cache()
    try:
        import webbrowser; webbrowser.open(url)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[agent-gui] stopped")

if __name__ == "__main__":
    main()
