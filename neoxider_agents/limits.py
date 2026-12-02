"""Usage left on an agent provider, without spending it.

Codex keeps no command that prints the limits outside its terminal UI (``codex doctor`` prints nothing headless), but
every session log records them: ``token_count`` events carry ``rate_limits`` (used percent and reset of the short and
the weekly window) and a refused turn says "try again at <time>". ``limits`` reads the newest logs; with ``--probe`` it
spends one tiny call, and only once the recorded reset time has passed, to confirm the provider answers again.
"""
import glob
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime

AVAILABLE, LIMITED, UNKNOWN = "available", "limited", "unknown"
_RESET = re.compile(r"try again at ([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th)?, (\d{4}) (\d{1,2}:\d{2} ?[AP]M)")


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _sessions(home, newest):
    paths = glob.glob(os.path.join(home, "sessions", "**", "*.jsonl"), recursive=True)
    return sorted(paths, key=os.path.getmtime)[-newest:]


def _windows(rate_limits):
    windows = {}
    for key in ("primary", "secondary"):
        window = rate_limits.get(key) if isinstance(rate_limits, dict) else None
        if isinstance(window, dict) and window.get("used_percent") is not None:
            windows[key] = {"used_percent": float(window["used_percent"]),
                            "window_minutes": window.get("window_minutes"),
                            "resets_at": window.get("resets_at"), "resets_in_seconds": window.get("resets_in_seconds")}
    return windows


def read_codex(home=None, newest=20):
    """The latest recorded Codex limits: the windows' use, and a reset time when a turn was refused."""
    report = {"engine": "codex", "state": UNKNOWN, "windows": {}, "reset": None, "source": None}
    for path in reversed(_sessions(home or codex_home(), newest)):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            continue
        refused, windows = None, None
        for line in reversed(lines):
            if refused is None and "try again at" in line:
                match = _RESET.search(line)
                if match:
                    month, day, year, clock = match.groups()
                    refused = datetime.strptime("%s %s %s %s" % (month, day, year, clock.replace(" ", "")),
                                                "%b %d %Y %I:%M%p")
            if windows is None and '"rate_limits"' in line:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                found = _find(event, "rate_limits")
                if found is not None:
                    windows = _windows(found)
            if refused is not None and windows is not None:
                break
        if refused is None and not windows:
            continue
        report["source"] = path
        report["windows"] = windows or {}
        if refused is not None:
            report["reset"] = refused.strftime("%Y-%m-%d %H:%M")
            report["state"] = LIMITED if datetime.now() < refused else UNKNOWN
        elif any(window["used_percent"] >= 100 for window in report["windows"].values()):
            report["state"] = LIMITED
        elif report["windows"]:
            report["state"] = AVAILABLE
        return report
    return report


def _find(value, key):
    if isinstance(value, dict):
        if key in value:
            return value[key]
        for child in value.values():
            found = _find(child, key)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find(child, key)
            if found is not None:
                return found
    return None


def probe_codex(timeout=180):
    """One tiny read-only turn in an empty folder; the answer or the refusal decides."""
    with tempfile.TemporaryDirectory() as empty:
        try:
            run = subprocess.run(["codex", "exec", "--skip-git-repo-check", "-s", "read-only",
                                  "Reply with the single word OK"], cwd=empty, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            return UNKNOWN, str(error)
    text = (run.stdout or "") + (run.stderr or "")
    if "usage limit" in text.lower() or "try again at" in text:
        match = _RESET.search(text)
        return LIMITED, match.group(0) if match else "usage limit"
    if run.returncode == 0 and "OK" in (run.stdout or ""):
        return AVAILABLE, "answered"
    return UNKNOWN, text.strip()[-200:]


def describe(report):
    parts = ["%s: %s" % (report["engine"], report["state"])]
    if report.get("reset"):
        parts.append("reset %s" % report["reset"])
    names = {"primary": "short window", "secondary": "weekly"}
    for key, window in sorted(report.get("windows", {}).items()):
        parts.append("%s %.0f%%" % (names.get(key, key), window["used_percent"]))
    if report.get("probe"):
        parts.append("probe: %s" % report["probe"])
    return ", ".join(parts)


def command(opts, args):
    engine = opts.get("engine") or (args[0] if args else "codex")
    if engine != "codex":
        raise ValueError("limits: only codex records its limits locally; got '%s'" % engine)
    report = read_codex()
    if opts.get("--probe"):
        recorded_reset = report.get("reset")
        if report["state"] == LIMITED and recorded_reset:
            report["probe"] = "skipped until %s" % recorded_reset
        else:
            state, detail = probe_codex()
            report["state"], report["probe"] = state, detail
    if opts.get("--json"):
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(describe(report))
    return {AVAILABLE: 0, LIMITED: 3}.get(report["state"], 1)
