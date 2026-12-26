"""Usage left on an agent provider, without spending it.

Codex keeps no command that prints the limits outside its terminal UI (``codex doctor`` prints nothing headless), but
every session log records them: ``token_count`` events carry ``rate_limits`` (used percent and reset of the short and
the weekly window) and a refused turn says "try again at <time>". ``limits`` reads the newest logs; with ``--probe`` it
spends one tiny call to confirm the provider answers again: once the recorded reset time has passed, and also when the
refusal is older than the re-check interval (``AGENT_LIMITS_RECHECK_MIN``, default 10), because a provider can lift the
limit earlier than it said (credits bought, a plan change, a shifted window). ``--force`` probes at once. A refusal
followed by a successful turn, in the same log or a newer one, is stale and is ignored; a turn counts as successful
when its token_count spent tokens (``info`` set) or reported windows, so a credits plan with null
``primary``/``secondary`` still counts, while a refused turn's own token_count (``info`` null) does not. ``--probe``
is safe to poll: it spends nothing while the last turn answered, probes at most once per re-check interval, and a probe
that answers clears the engine's recorded refusal in ``limits.json`` so ``revive`` and schedulers resume at once.

Claude Code prints a ``rate_limit_event`` into its stream-json during a turn: ``rate_limit_info.unifiedWindows`` maps
each window it reports (``five_hour``, ``seven_day``) to ``utilization`` (a fraction, 0.41 = 41%) and ``resetsAt``
(epoch seconds), next to the request's overall ``status`` (``allowed``, ``allowed_warning``, ``rejected``). neoxider
keeps that stream in each Claude task's raw log (``NAME.log`` in the agent logs directory), so ``limits -e claude``
reads the newest such reading. OpenCode reads the Go allowance from its local CLI server.
For engines without usage windows, ``limits`` reports the last refusal a
task recorded in ``limits.json`` (the note ``doctor`` also reads), if any.
"""
import glob
import json
import math
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone

AVAILABLE, LIMITED, UNKNOWN = "available", "limited", "unknown"
# 2026-12-03: Codex lifted a weekly limit days before the stated reset; with an hourly re-check (and callers that did
# not probe at all) the team sat idle for hours. Ten minutes bounds that idle time for one tiny call per interval.
RECHECK_MINUTES = 10
_RESET = re.compile(r"try again at ([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th)?, (\d{4}) (\d{1,2}:\d{2} ?[AP]M)")
# Window lengths of the Claude windows seen in rate_limit_event records; any other window keeps an unknown length.
CLAUDE_WINDOW_MINUTES = {"five_hour": 300, "seven_day": 7 * 24 * 60}
WINDOW_NAMES = {"primary": "short window", "secondary": "weekly", "five_hour": "five-hour", "seven_day": "weekly"}
CLAUDE_LOG_TAIL = 4 * 1024 * 1024
UNTIMED_REFUSAL_SECONDS = 6 * 3600  # same horizon as providers.known_limits for a refusal without a reset time
NO_LOCAL_WINDOWS = {
    "opencode": "OpenCode does not record usage limits locally (free routes report refusals only)",
}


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


def _event_time(line, fallback):
    """The event's own local time from its ISO ``timestamp``; the log's modification time otherwise."""
    try:
        stamp = json.loads(line).get("timestamp")
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment
    except (ValueError, TypeError, AttributeError):
        return fallback


def _window_passed(window, seen):
    """A window whose own reset moment is behind us no longer limits anything."""
    seconds = window.get("resets_in_seconds")
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seen is not None:
        return seen + timedelta(seconds=seconds) <= datetime.now()
    at = window.get("resets_at")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return datetime.fromtimestamp(at, tz=timezone.utc).astimezone().replace(tzinfo=None) <= datetime.now()
    return False


def _reverse_jsonl(handle, block_size=65536):
    """Read a fixed snapshot backwards. Keep at most a block and one split event in memory."""
    offset = handle.seek(0, os.SEEK_END)
    fragments = []
    while offset:
        length = min(offset, block_size)
        offset -= length
        handle.seek(offset)
        chunk = handle.read(length)
        if len(chunk) != length:
            raise OSError("Session log changed during quota read")
        parts = chunk.split(b"\n")
        if len(parts) == 1:
            fragments.append(chunk)
            continue
        fragments.append(parts.pop())
        last = b"".join(reversed(fragments))
        fragments.clear()
        if last:
            yield last.rstrip(b"\r").decode("utf-8", "replace")
        for line in reversed(parts[1:]):
            if line:
                yield line.rstrip(b"\r").decode("utf-8", "replace")
        fragments.append(parts[0])
    if fragments:
        first = b"".join(reversed(fragments))
        if first:
            yield first.rstrip(b"\r").decode("utf-8", "replace")


def read_codex(home=None, newest=20, details=None):
    """The latest recorded Codex limits: the windows' use, and a reset time when a turn was refused.

    DETAILS, a dict when given, receives ``answered_at``: the epoch of the answering token_count itself (a later
    write to the same log, such as a follow-up prompt, is not an answer). The report keeps its public fields.
    """
    report = {"engine": "codex", "state": UNKNOWN, "windows": {}, "reset": None, "refused_at": None, "source": None}
    for path in reversed(_sessions(home or codex_home(), newest)):
        refused = refused_at = windows = windows_seen = None
        refused_index = windows_index = None
        reached = answered = False
        try:
            modified = datetime.fromtimestamp(os.path.getmtime(path))
            with open(path, "rb") as handle:
                for index, line in enumerate(_reverse_jsonl(handle)):
                    if refused is None and "try again at" in line:
                        match = _RESET.search(line)
                        if match:
                            month, day, year, clock = match.groups()
                            refused = datetime.strptime("%s %s %s %s" % (month, day, year, clock.replace(" ", "")),
                                                        "%b %d %Y %I:%M%p")
                            refused_at, refused_index = _event_time(line, modified), index
                    if windows is None and '"rate_limits"' in line:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        found = _find(event, "rate_limits")
                        if found is not None:
                            windows, windows_index, windows_seen = _windows(found), index, _event_time(line, modified)
                            reached = isinstance(found, dict) and bool(found.get("rate_limit_reached_type"))
                            # Answered: the turn spent tokens (``info`` set) or reported windows. A refused turn also logs a
                            # token_count, with ``info`` null and, on a credits plan, null windows (2026-12-03 logs, 108/108).
                            payload = event.get("payload") if isinstance(event, dict) else None
                            answered = bool(windows) or (isinstance(payload, dict) and payload.get("info") is not None)
                    # Older refusals cannot invalidate an uncapped, newer answer.
                    if (answered and refused is None and not reached and
                            all(w["used_percent"] < 100 for w in windows.values())):
                        break
                    if refused is not None and windows is not None:
                        break
        except OSError:
            continue
        # A newer answered session is the latest evidence and wins over an older refusal, even when a credits plan
        # reports no windows; a session whose last token_count did not answer says nothing on its own.
        if refused is None and not answered and not reached:
            continue
        report["source"] = path
        report["windows"] = windows or {}
        live = {key: window for key, window in report["windows"].items() if not _window_passed(window, windows_seen)}
        capped = reached or any(window["used_percent"] >= 100 for window in live.values())
        if refused is not None and answered and windows_index < refused_index and not capped:
            refused = None  # a successful turn came after the refusal: the limit was lifted
        if refused is not None:
            report["reset"] = refused.strftime("%Y-%m-%d %H:%M")
            report["refused_at"] = refused_at.strftime("%Y-%m-%d %H:%M")
            report["state"] = LIMITED if datetime.now() < refused else UNKNOWN
        elif capped:
            report["state"] = LIMITED
        elif answered:
            report["state"] = AVAILABLE
            if details is not None and windows_seen is not None:
                details["answered_at"] = windows_seen.timestamp()
        return report
    return report


def recheck_minutes():
    try:
        return max(5, int(os.environ.get("AGENT_LIMITS_RECHECK_MIN", RECHECK_MINUTES)))
    except ValueError:
        return RECHECK_MINUTES


def _due_for_recheck(report):
    """An old refusal is re-checked even before its stated reset: providers lift limits early."""
    refused_at = report.get("refused_at")
    if not refused_at:
        return True
    moment = datetime.strptime(refused_at, "%Y-%m-%d %H:%M")
    return datetime.now() - moment >= timedelta(minutes=recheck_minutes())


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


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _local(epoch):
    try:
        return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return None


def logs_dir(root=None):
    from .providers import limits_path
    return str(limits_path(root).parent)


def _claude_window(data, fallback=None):
    """One window of a rate_limit_event: used percent from the ``utilization`` fraction, and its reset."""
    fallback = fallback or {}
    utilization = data.get("utilization", fallback.get("utilization"))
    resets_at = data.get("resetsAt", fallback.get("resetsAt"))
    status = data.get("status")
    if _number(utilization) and 0 <= utilization <= 1:
        used = round(float(utilization) * 100, 2)
    elif status == "rejected":
        used = 100.0  # the provider refuses this window: it is at its cap
    else:
        return None
    window = {"used_percent": used, "resets_at": resets_at if _number(resets_at) else None}
    if status:
        window["status"] = status
    return window


def _claude_reading(line, fallback_seen):
    """A Claude ``rate_limit_event`` stream line as a reading, or None for any other line.

    Only whole event lines count: an activity line or a tool result can quote the same words."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    info = event.get("rate_limit_info") if isinstance(event, dict) and event.get("type") == "rate_limit_event" else None
    if not isinstance(info, dict):
        return None
    unified = info.get("unifiedWindows") if isinstance(info.get("unifiedWindows"), dict) else {}
    kind = info.get("rateLimitType") if isinstance(info.get("rateLimitType"), str) else ""
    windows = {}
    for key, data in unified.items():
        window = _claude_window(data, info if key == kind else None) if isinstance(data, dict) else None
        if window:
            windows[key] = window
    if kind and kind not in windows:
        window = _claude_window({"utilization": info.get("utilization"), "resetsAt": info.get("resetsAt")})
        if window:
            windows[kind] = window
    for key, window in windows.items():
        window["window_minutes"] = CLAUDE_WINDOW_MINUTES.get(key)
    try:
        seen = datetime.fromisoformat(str(event.get("written_at")).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        seen = fallback_seen
    resets_at = info.get("resetsAt")
    return {"windows": windows, "status": info.get("status") if isinstance(info.get("status"), str) else None,
            "resets_at": resets_at if _number(resets_at) else None, "seen": seen}


def _last_claude_reading(path, modified, tail=CLAUDE_LOG_TAIL):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - tail))
            data = handle.read()
    except OSError:
        return None
    for raw in reversed(data.split(b"\n")):
        if b'"rate_limit_event"' in raw and raw.lstrip().startswith(b"{"):
            reading = _claude_reading(raw.decode("utf-8", "replace"), modified)
            if reading is not None:
                return reading
    return None


def _task_logs(root, deadline=None):
    """Raw task logs (``NAME.log``) in the agent logs directory, newest first."""
    logs = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if deadline is not None and time.monotonic() >= deadline:
                    return []
                if entry.name.endswith(".log"):
                    try:
                        logs.append((entry.stat().st_mtime, entry.path, entry.name[:-len(".log")]))
                    except OSError:
                        continue
    except OSError:
        return []
    return sorted(logs, reverse=True)


def _recorded_limits(root=None):
    from .providers import limits_path
    try:
        known = json.loads(limits_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return known if isinstance(known, dict) else {}


def _refusal(engine, recorded, now):
    """The last refusal a task of ENGINE recorded (kept until a later turn of that engine completes)."""
    row = recorded.get(engine)
    if engine == "opencode" and isinstance(row, dict) and row.get("by_model"):
        from .providers import active_refusal
        row = active_refusal(row, now) or row
    if not isinstance(row, dict) or not _number(row.get("recorded_epoch")):
        return None
    from .providers import refusal_deadline
    until = refusal_deadline(row)
    return {"at": _local(row["recorded_epoch"]), "epoch": row["recorded_epoch"], "model": row.get("model") or None,
            "resets": row.get("resets") or None, "in_force": until > now, "reason": row.get("reason") or None}


def _public_refusal(refusal):
    return {key: value for key, value in refusal.items() if key != "epoch"}


def read_claude(root=None, newest=200, recorded=None, deadline=None):
    """The newest rate_limit_event across Claude task logs: each window's use and reset, its log and moment."""
    from .state import read_meta
    root = logs_dir(root)
    now = time.time()
    report = {"engine": "claude", "state": UNKNOWN, "windows": {}, "reset": None, "refused_at": None, "source": None,
              "task": None, "seen_at": None, "status": None, "stale": False}
    best, examined = None, 0
    for modified, path, name in _task_logs(root, deadline):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if examined >= newest or (best is not None and modified < best["seen"]):
            break  # every event in an older log was written before the reading already found
        if read_meta(os.path.join(root, name + ".meta")).get("engine") != "claude":
            continue  # glm also runs Claude Code, but against Z.ai: its windows are not Claude's
        examined += 1
        reading = _last_claude_reading(path, modified)
        if reading is not None and (best is None or reading["seen"] > best["seen"]):
            best = dict(reading, source=path, task=name)
    refusal = _refusal("claude", _recorded_limits(root) if recorded is None else recorded, now)
    if best is None:
        report["note"] = "no rate_limit_event in recent Claude task logs; the next Claude task records one"
    else:
        report.update(source=best["source"], task=best["task"], seen_at=_local(best["seen"]), status=best["status"],
                      windows=best["windows"])
        for window in report["windows"].values():
            resets_at = window["resets_at"]
            window["reset"] = _local(resets_at) if resets_at is not None else None
            window["stale"] = resets_at is not None and resets_at <= now
        live = [window for window in report["windows"].values() if not window["stale"]]
        capped = [window for window in live if window["used_percent"] >= 100 or window.get("status") == "rejected"]
        until = best["resets_at"] if best["resets_at"] is not None else best["seen"] + UNTIMED_REFUSAL_SECONDS
        rejected = best["status"] == "rejected" and until > now
        if capped or rejected:
            resets = [window["resets_at"] for window in capped if window["resets_at"] is not None]
            if rejected and best["resets_at"] is not None:
                resets.append(best["resets_at"])
            report["state"], report["refused_at"] = LIMITED, report["seen_at"]
            report["reset"] = _local(max(resets)) if resets else None
        elif live:
            report["state"] = AVAILABLE
        elif report["windows"]:
            report["stale"] = True  # every window has reset since: the reading no longer tells today's use
    if refusal and refusal["in_force"] and report["state"] != LIMITED and (
            best is None or refusal["epoch"] >= best["seen"]):
        report.update(state=LIMITED, reset=refusal["resets"], refused_at=refusal["at"],
                      refusal=_public_refusal(refusal))
    return report


def read_recorded(engine, root=None, recorded=None):
    """An engine that keeps no usage windows locally: only the last refusal one of its tasks recorded."""
    from .providers import limits_path
    report = {"engine": engine, "state": UNKNOWN, "windows": {}, "reset": None, "refused_at": None, "source": None,
              "note": NO_LOCAL_WINDOWS.get(engine, "%s does not record usage limits locally" % engine)}
    refusal = _refusal(engine, _recorded_limits(root) if recorded is None else recorded, time.time())
    if refusal is None:
        report["note"] += "; no refusal recorded since its last completed turn"
        return report
    report.update(state=LIMITED if refusal["in_force"] else UNKNOWN, refused_at=refusal["at"],
                  reset=refusal["resets"] if refusal["in_force"] else None, source=str(limits_path(root)),
                  refusal=_public_refusal(refusal))
    return report


GO_WINDOWS = {"rolling": "5-hour", "weekly": "Weekly", "monthly": "Monthly"}


def _opencode_usage_env():
    """Keep the caller's account and providers, without attaching to a shared server or starting MCP."""
    redirects = {"OPENCODE_ATTACH", "OPENCODE_SERVER", "OPENCODE_SERVER_URL",
                 "AGENT_OPENCODE_ATTACH", "AGENT_OPENCODE_SERVER_URL"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in redirects}
    config = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
    if not isinstance(config, dict) or not isinstance(config.get("policies", []), list):
        raise ValueError("Invalid OpenCode configuration")
    # OpenCode merges configuration. An empty servers map alone still inherits user MCP entries.
    config.setdefault("policies", []).append({"action": "mcp.use", "resource": "*", "effect": "deny"})
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config, ensure_ascii=False)
    return env


def opencode_go_limits(timeout=4):
    """Query Go through an isolated, bounded diagnostic process without invoking a model."""
    from .model_catalog import bounded_capture
    from .providers import executable
    try:
        deadline = float(os.environ.get("AGENT_DIAGNOSTIC_DEADLINE", "inf"))
        budget = min(timeout, deadline - time.monotonic())
        if not math.isfinite(budget) or budget <= 0:
            return None
        argv = [*executable("opencode"), "--standalone", "api", "get", "/api/experimental/usage/limits"]
        payload = json.loads(bounded_capture(argv, budget, env=_opencode_usage_env()))
        go = payload["data"]["go"]
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(go, dict):
        return None
    now = time.time()
    windows = []
    for key, label in GO_WINDOWS.items():
        bucket = go.get(key)
        if not isinstance(bucket, dict):
            continue
        percent, reset = bucket.get("percent"), bucket.get("resetsAt")
        if not _number(percent) or not 0 <= percent <= 100:
            continue
        reset = reset / 1000 if _number(reset) and reset > 0 else None
        windows.append(dict(id=key, label=label, used_percent=percent,
                            resets_at=reset, limited=bucket.get("limited") is True,
                            stale=reset is not None and reset <= now))
    return dict(plan_type="OpenCode Go", source="provider", fetched_at=now,
                windows=windows) if windows else None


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
    state = report["state"]
    if report.get("opencode_go"):
        state = "recorded route status " + state
    parts = ["%s: %s" % (report["engine"], state)]
    refusal = report.get("refusal")
    if report.get("reset") and not (refusal and report["reset"] == refusal.get("resets")):
        parts.append("reset %s" % report["reset"])
    go = report.get("opencode_go")
    if go:
        parts.append(go["plan_type"])
        for window in go["windows"]:
            remaining = 100 - window["used_percent"]
            line = "%s %.1f%% used, %.1f%% left" % (window["label"], window["used_percent"], remaining)
            if window["stale"]:
                line = window["label"] + " (reading expired)"
            elif window["resets_at"] and (reset := _local(window["resets_at"])):
                line += " (resets %s)" % reset
            parts.append(line)
    for key, window in sorted(report.get("windows", {}).items()):
        text = "%s %.0f%%" % (WINDOW_NAMES.get(key, key), window["used_percent"])
        if window.get("stale"):
            text += " (reset %s has passed)" % window["reset"]
        elif window.get("reset"):
            text += " (resets %s)" % window["reset"]
        parts.append(text)
    if report.get("seen_at"):
        parts.append("seen %s in task %s" % (report["seen_at"], report.get("task")))
    if report.get("stale"):
        parts.append("stale: every window has reset since this reading")
    if refusal:
        details = [detail for detail in (refusal.get("model"), refusal.get("resets") and "resets " + refusal["resets"])
                   if detail]
        parts.append("last refusal %s%s%s" % (refusal["at"], " (%s)" % "; ".join(details) if details else "",
                                              "" if refusal.get("in_force") else ", no longer in force"))
    if report.get("note"):
        parts.append(report["note"])
    if report.get("probe"):
        parts.append("probe: %s" % report["probe"])
    return ", ".join(parts)


# Listed by a bare `limits`; another engine joins them once one of its tasks recorded a refusal.
LISTED = ("codex", "claude", "opencode")


def _probe_path():
    from .providers import limits_path
    return limits_path().with_name("codex-probe.json")


def _last_probe():
    """The last probe's moment and answer ({} when none): it rate-limits probes and outranks an older refusal."""
    try:
        data = json.loads(_probe_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and isinstance(data.get("at"), (int, float)) else {}


def _remember_probe(state, detail):
    path = _probe_path()
    temporary = path.with_name("%s.tmp.%s" % (path.name, os.getpid()))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"at": time.time(), "state": state, "detail": str(detail)[:200]}),
                             encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass  # rate limiting is best effort: a lost stamp only allows one more tiny probe
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _probe_now():
    """Run one probe; the stamp is taken first so a second process polling meanwhile skips instead of probing."""
    _remember_probe("probing", "started")
    state, detail = probe_codex()
    _remember_probe(state, detail)
    if state == AVAILABLE:
        from .providers import clear_limit
        clear_limit(None, "codex")  # revive and schedulers read limits.json: let them resume now
    return state, detail


def _refused_epoch(report):
    try:
        return datetime.strptime(report["refused_at"], "%Y-%m-%d %H:%M").timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _codex_report(opts, details=None):
    report = read_codex(details=details)
    last = _last_probe()
    refused = _refused_epoch(report)
    # The probe answered after this refusal (its own session may record no turn). refused_at keeps only the minute,
    # so the probe must come a full minute later to be surely after it.
    if (report["state"] == LIMITED and last.get("state") == AVAILABLE and refused is not None
            and last["at"] >= refused + 60):
        report["state"], report["reset"], report["refused_at"] = AVAILABLE, None, None
    if opts.get("--probe"):
        force, recorded_reset = opts.get("--force"), report.get("reset")
        since = time.time() - float(last.get("at") or 0)
        if report["state"] == AVAILABLE and not force:
            report["probe"] = "not needed: the last turn answered"
        elif report["state"] == LIMITED and recorded_reset and not force and not _due_for_recheck(report):
            report["probe"] = "skipped until %s (re-checked every %d min; --force probes now)" % (
                recorded_reset, recheck_minutes())
        elif not force and since < recheck_minutes() * 60:
            report["probe"] = "skipped: probed %d min ago (at most every %d min; --force probes now)" % (
                since // 60, recheck_minutes())
        else:
            state, detail = _probe_now()
            if state == AVAILABLE:
                report["reset"] = report["refused_at"] = None
            report["state"], report["probe"] = state, detail
    return report


def _answered_at(details, last):
    """When Codex last answered as far as we know: the answering token_count's own time, or an answering probe."""
    moment = last["at"] if last.get("state") == AVAILABLE else 0.0
    return max(moment, float(details.get("answered_at") or 0.0))


def codex_answers_again(root=None, probe=True):
    """For schedulers holding work behind a recorded Codex refusal: True once Codex answered after that refusal.

    The answer must be newer than the refusal recorded under ROOT (a task with its own CODEX_HOME can be refused
    after an older answer in ~/.codex); otherwise one throttled probe decides. With PROBE false (a dry run) nothing
    is spent or cleared; with it, an answer clears the refusal under ROOT too."""
    from .providers import clear_limit, known_limits
    since = float((known_limits(root).get("codex") or {}).get("recorded_epoch") or 0)
    details = {}
    report = _codex_report({"--probe": True} if probe else {}, details)
    if report["state"] != AVAILABLE:
        return False
    last = _last_probe()
    if _answered_at(details, last) <= since:
        if not probe or time.time() - float(last.get("at") or 0) < recheck_minutes() * 60:
            return False
        if _probe_now()[0] != AVAILABLE:
            return False
    if probe:
        clear_limit(root, "codex")
    return True


def _report(engine, opts, recorded):
    if engine == "codex":
        return _codex_report(opts)
    if engine == "claude":
        return read_claude(recorded=recorded)
    report = read_recorded(engine, recorded=recorded)
    if engine == "opencode" and (go := opencode_go_limits()):
        report["opencode_go"] = go
        report["note"] = "OpenCode Go allowance is separate from recorded model refusals"
    return report


def command(opts, args):
    from .providers import ENGINES
    engine = opts.get("engine") or (args[0] if args else "")
    if engine and engine not in ENGINES:
        raise ValueError("limits: unknown engine '%s'; use one of %s" % (engine, ", ".join(ENGINES)))
    if opts.get("--probe") and engine not in ("", "codex"):
        raise ValueError("limits: --probe spends a call on codex only; run 'limits -e %s' without --probe" % engine)
    recorded = _recorded_limits()
    engines = [engine] if engine else list(LISTED) + [name for name in ENGINES if name not in LISTED and name in recorded]
    reports = [_report(name, opts, recorded) for name in engines]
    if opts.get("--json"):
        print(json.dumps(reports[0] if engine else {"engines": reports}, ensure_ascii=False))
    else:
        for report in reports:
            print(describe(report))
    # Without -e the exit code still follows codex, listed first: scheduled checks keep their meaning.
    return {AVAILABLE: 0, LIMITED: 3}.get(reports[0]["state"], 1)
