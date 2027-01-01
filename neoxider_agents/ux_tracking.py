"""Ownership checks and task reports; no subprocess polling or provider dependencies."""
import json
import os
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from threading import Event

from .reporting import changed_files, file_changes, owned_paths, read_baseline, snapshot, stop_block
from .state import Lock, last_output

ATTRIBUTION = ("Changes are measured against this task's start in its working directory; "
               "concurrent writers cannot be distinguished. Declared --owns limits reported paths; "
               "overlap warnings identify possible shared files.")
MAX_CHAR = 0x10FFFF
ACTIVE = ("running", "idle", "orphaned")


def _redact(text):
    from activity import redact
    return redact(str(text))


def record_history(store, name, kind, **fields):
    """Keep control metadata only: prompts, message text and secrets never enter history."""
    allowed = ("by", "reason", "exit", "state", "sequence", "queued", "now", "fresh", "session")
    entry = dict(kind=kind, at_epoch=time.time())
    entry.update({key: _redact(value) if isinstance(value, str) else value
                  for key, value in fields.items() if key in allowed})
    path = store.path(name, ".history.jsonl")
    with Lock(path):
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            out.write(json.dumps(entry, ensure_ascii=False) + "\n")


def owns_list(value):
    if isinstance(value, (list, tuple)):
        return [str(item).strip().replace("\\", "/") for item in value if str(item).strip()]
    return [item.strip().replace("\\", "/") for item in str(value or "").split(",") if item.strip()]


def _absolute_pattern(directory, pattern):
    value = os.path.normpath(os.path.join(str(Path(directory).resolve()), pattern)).replace("\\", "/")
    return value.casefold() if os.name == "nt" else value


def _class_intervals(body):
    negated = body.startswith(("!", "^"))
    if negated:
        body = body[1:]
    intervals = []
    position = 0
    while position < len(body):
        if position + 2 < len(body) and body[position + 1] == "-":
            lower, upper = ord(body[position]), ord(body[position + 2])
            if lower <= upper:
                intervals.append((lower, upper))
            position += 3
        else:
            intervals.append((ord(body[position]), ord(body[position])))
            position += 1
    intervals.sort()
    merged = []
    for lower, upper in intervals:
        if merged and lower <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(upper, merged[-1][1]))
        else:
            merged.append((lower, upper))
    if not negated:
        return merged
    result, start = [], 1
    for lower, upper in merged:
        if start < lower:
            result.append((start, lower - 1))
        start = max(start, upper + 1)
    if start <= MAX_CHAR:
        result.append((start, MAX_CHAR))
    return result


def _glob_tokens(pattern):
    result = []
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "*":
            if not result or result[-1] != "*":
                result.append("*")
        elif character == "?":
            result.append([(1, MAX_CHAR)])
        elif character == "[":
            end = index + 1
            if end < len(pattern) and pattern[end] == "!":
                end += 1
            if end < len(pattern) and pattern[end] == "]":
                end += 1
            end = pattern.find("]", end)
            if end >= 0:
                result.append(_class_intervals(pattern[index + 1:end]))
                index = end
            else:
                result.append([(ord(character), ord(character))])
        else:
            result.append([(ord(character), ord(character))])
        index += 1
    return result


def globs_overlap(first, second):
    """Decide whether two fnmatch-style glob languages share a possible path."""
    left, right = _glob_tokens(first), _glob_tokens(second)
    pending, visited = deque([(0, 0)]), set()
    while pending:
        i, j = pending.popleft()
        if (i, j) in visited:
            continue
        visited.add((i, j))
        if i == len(left) and j == len(right):
            return True
        if i < len(left) and left[i] == "*":
            pending.append((i + 1, j))
        if j < len(right) and right[j] == "*":
            pending.append((i, j + 1))
        if i == len(left) or j == len(right):
            continue
        a = [(1, MAX_CHAR)] if left[i] == "*" else left[i]
        b = [(1, MAX_CHAR)] if right[j] == "*" else right[j]
        if any(max(lo, low) <= min(hi, high) for lo, hi in a for low, high in b):
            pending.append((i if left[i] == "*" else i + 1, j if right[j] == "*" else j + 1))
    return False


def guard_ownership(store, name, directory, owns, strict=False):
    """Caller holds the shared ownership lock through guard and task publication."""
    from .lifecycle import effective
    patterns = owns_list(owns)
    if any(len(pattern) > 512 for pattern in patterns):
        raise ValueError("--owns glob is too long; use shorter directory globs")
    warnings = []
    # S1: only the small active registry is consulted, never a full store scan.
    entries = store.active_tasks() if hasattr(store, "active_tasks") else store.scan()
    for other, meta, _ in entries:
        if other == name or effective(store, other, meta) not in ACTIVE:
            continue
        matches = []
        for pattern in patterns:
            left = _absolute_pattern(directory, pattern)
            for foreign in owns_list(meta.get("owns", "")):
                if globs_overlap(left, _absolute_pattern(meta.get("dir", directory), foreign)):
                    matches.append("%s intersects %s" % (pattern, foreign))
        if matches:
            warnings.append("ownership overlap with running task '%s': %s; choose disjoint --owns or wait/stop %s" %
                            (other, "; ".join(sorted(set(matches))), other))
    if warnings and strict:
        raise ValueError("--strict-owns refused: " + " | ".join(warnings))
    for warning in warnings:
        print("[neoxider] warning: " + warning, file=sys.stderr)
    return warnings


def _epoch(meta, key, fallback=0):
    try:
        return float(meta.get(key) or fallback)
    except (TypeError, ValueError):
        return float(fallback)


def _start(meta, fallback=0):
    stamp = _epoch(meta, "task_started_epoch") or _epoch(meta, "started_epoch")
    if not stamp:
        try:
            stamp = datetime.strptime(meta.get("started", ""), "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            stamp = fallback
    return stamp


def _number(value):
    try:
        number = float(value)
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        return None


def _usage(meta):
    data = {}
    for key in ("usage", "usage_json"):
        try:
            parsed = json.loads(meta.get(key, "{}"))
            if isinstance(parsed, dict):
                data.update(parsed)
        except (ValueError, TypeError):
            pass
    for key in ("input_tokens", "output_tokens", "total_tokens", "tokens", "cache_read_tokens", "cache_write_tokens"):
        value = _number(meta.get(key))
        if value is not None:
            data[key] = value
    total = data.get("total_tokens", data.get("tokens"))
    if total is None and isinstance(data.get("input_tokens"), (int, float)) and isinstance(data.get("output_tokens"), (int, float)):
        total = data["input_tokens"] + data["output_tokens"]
    cost = _number(meta.get("cost", meta.get("total_cost_usd", meta.get("cost_usd"))))
    if cost is None:
        cost = _number(data.get("cost", data.get("total_cost_usd")))
    return data or None, total, cost


def _read_changes_json(store, name):
    """Changed paths from the frozen .changes.json cache (B4 coop); None when absent/bad.

    reporting writes the dict shape {"names": [...], "changes": [...]}; the
    legacy bare-list shape (entries or path strings) is still accepted.
    """
    try:
        data = json.loads(store.path(name, ".changes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        names_raw = data.get("names")
        if isinstance(names_raw, list):
            return [entry for entry in names_raw if isinstance(entry, str)]
        data = data.get("changes")
    if not isinstance(data, list):
        return None
    names = []
    for entry in data:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            names.append(entry["path"])
        elif isinstance(entry, str):
            names.append(entry)
    return names


def _cached_change_names(store, name, meta):
    """Settled-task changed names from meta, else .changes.json; None when unknown."""
    if meta.get("state") in ACTIVE:
        return None
    if meta.get("changed_names") is not None:
        return [path for path in meta.get("changed_names", "").split(" | ") if path]
    return _read_changes_json(store, name)


def _delta_names(store, name, meta, current=None):
    if current is not None:
        from .reporting import _different, _delta_keys
        baseline = read_baseline(store, name)
        if not baseline:
            return []
        initial = baseline.get("files", baseline)
        names = [path for path in _delta_keys(baseline, initial, current) if _different(initial.get(path), current.get(path))]
        return owned_paths(store, name, meta.get("dir", ""), names)
    cached = _cached_change_names(store, name, meta)
    if cached is not None:
        return cached
    return changed_files(store, name, meta.get("dir", ""))


def _baseline_partial(store, name, meta, fast):
    """(partial, warning) for a dashboard row.

    Fast rows take the flag from meta (`baseline_partial` key) and only fall
    back to the baseline.json partial flag when meta lacks the key; the
    snapshot rows keep the historical baseline/current computation.
    """
    from .reporting import partial_warning
    if fast and "baseline_partial" in meta:
        return meta.get("baseline_partial", "").strip().lower() in ("1", "true", "yes"), meta.get("baseline_warning", "")
    baseline = read_baseline(store, name)
    return bool(baseline.get("partial")), partial_warning(baseline, None) or meta.get("baseline_warning", "")


def dashboard_data(store, names=None, fast=False):
    """Dashboard rows. `fast` (status --active / top, S4) never snapshots a
    workspace: changed-file counts come from meta/.changes.json caches and
    unknown counts are None. Without `fast` the historical snapshot counts
    are kept for exact-name/full listings. A names list is read directly
    per task (the caller already scanned/selected); names=None is one scan.
    """
    from .lifecycle import effective
    from .views import mine
    rows, scans = [], {}
    now = time.time()
    if names is not None:
        entries = []
        for name in names:
            meta = store.read(name)
            if not meta:
                continue
            try:
                stamp = store.path(name, ".meta").stat().st_mtime
            except OSError:
                stamp = now
            entries.append((name, meta, stamp))
    else:
        entries = [(name, meta, stamp) for name, meta, stamp in store.scan() if mine(meta)]
    for name, meta, stamp in entries:
        state = effective(store, name, meta)
        directory = meta.get("dir", "")
        current = None
        unreconciled = state not in ACTIVE and meta.get("state") in ACTIVE
        if fast:
            if unreconciled:
                change_names = [path for path in meta.get("changed_names", "").split(" | ") if path]
            else:
                change_names = _cached_change_names(store, name, meta)
            files_changed = len(change_names) if change_names is not None and meta.get("delta_known") != "0" and not unreconciled else None
            partial, warning = _baseline_partial(store, name, meta, True)
        else:
            if state in ACTIVE and directory and Path(directory).is_dir():
                normalized = str(Path(directory).resolve())
                if normalized not in scans:
                    scans[normalized] = snapshot(directory, (store.root,))
                current = scans[normalized]
            change_names = [path for path in meta.get("changed_names", "").split(" | ") if path] if unreconciled else _delta_names(store, name, meta, current)
            files_changed = len(change_names) if meta.get("delta_known") != "0" and not unreconciled else None
            from .reporting import partial_warning
            baseline = read_baseline(store, name)
            partial = bool(baseline.get("partial"))
            warning = partial_warning(baseline, current) or meta.get("baseline_warning", "")
        # N2: heartbeat fields live in NAME.live.json; overlay for active tasks.
        merged = store.meta_live(name, meta) if state in ACTIVE and hasattr(store, "meta_live") else meta
        activity_epoch = _epoch(merged, "last_activity_epoch") or _epoch(merged, "activity_epoch")
        if not activity_epoch:
            try:
                activity_epoch = store.path(name, ".log").stat().st_mtime
            except OSError:
                activity_epoch = stamp
        from .running_usage import needs_recount, refresh, api_estimate
        if needs_recount(meta):
            meta = refresh(store, name, meta)  # one-time recount of a total an older neoxider summed per turn
        usage, tokens, cost = _usage(meta)
        api = api_estimate(meta)
        from .views import failure_cause
        rows.append(dict(name=name, state=state, engine=meta.get("engine", ""), model=meta.get("model", ""),
                         cause="" if state in ACTIVE else failure_cause(store, name, meta, state),
                         age_sec=max(0, round(now - _start(meta, stamp), 1)),
                         last_activity=_redact(merged.get("last_activity", ""))[:160],
                         activity_age_sec=max(0, round(now - activity_epoch, 1)),
                         files_changed=files_changed,
                         baseline_partial=partial, baseline_warning=warning,
                         queued=len(store.inbox(name)), usage=usage, tokens=tokens, cost_usd=cost,
                         api_equivalent_usd=api[0] if api else None,
                         api_unpriced_requests=api[1] if api else 0))
        if os.environ.get("AGENT_LIVE_FOLLOWUP_STATUS") == "1":
            # Use task metadata, never a delayed heartbeat from a former launch.
            for field in ("generation", "pid"):
                if meta.get(field):
                    rows[-1][field] = meta[field]
    return rows


def describe_usage(data):
    """``usage: 266.8M tokens (input 266.5M, cached 264.4M, output 252.2k); API-equivalent ~$47.80 ...`` or ''."""
    usage = data.get("usage") or {}
    parts = []
    for key, label in (("input_tokens", "input"), ("cached_input_tokens", "cached"), ("cache_read_tokens", "cache read"),
                       ("cache_write_tokens", "cache write"), ("output_tokens", "output"),
                       ("reasoning_output_tokens", "reasoning")):
        if isinstance(usage.get(key), (int, float)):
            parts.append("%s %s" % (label, _count(usage[key])))
    pieces = ["usage: %s tokens (%s)" % (_count(data.get("tokens")), ", ".join(parts))] if data.get("tokens") is not None else []
    if data.get("cost_usd"):
        pieces.append("cost $%.4f" % data["cost_usd"])
    estimate = data.get("api_equivalent_usd")
    unpriced = data.get("api_unpriced_requests", 0)
    if estimate is not None:
        label = "API-equivalent priced subset" if unpriced else "API-equivalent"
        pieces.append("%s ~$%.2f (%s)" % (label, estimate, data.get("api_prices", "")))
    if unpriced:
        pieces.append("%d unpriced request%s" % (unpriced, "" if unpriced == 1 else "s"))
    return "; ".join(pieces)


def _cost_cell(row):
    """Reported cost; for free or subscription usage (no cost, or 0) the API-equivalent estimate marked with ~."""
    cost, api = row.get("cost_usd"), row.get("api_equivalent_usd")
    unpriced = row.get("api_unpriced_requests")
    if api is not None and not cost:
        return "~$%.2f%s" % (api, "+" if unpriced else "")
    if cost is not None:
        return "$%.4f" % cost
    return "unpriced" if unpriced else "-"


def _age(seconds):
    return "%ss" % int(seconds) if seconds < 60 else "%sm" % int(seconds / 60) if seconds < 3600 else "%.1fh" % (seconds / 3600)


def _count(value):
    if value is None:
        return "-"
    return str(value) if value < 10000 else "%.1fk" % (value / 1000) if value < 1000000 else "%.1fM" % (value / 1000000)


def _short_model(model):
    return str(model or "?").rsplit("/", 1)[-1]


def brief_activity(text, limit=60):
    """One readable line for the last-activity column: usage dumps and JSON error envelopes are condensed."""
    text = " ".join(str(text or "").split())
    if text.startswith("end turn ended"):
        text = "turn ended"
    elif text.startswith("error {"):
        try:
            data = json.loads(text[6:])
            info = data.get("data") or {}
            text = "error %s: %s" % (data.get("name", ""), info.get("message", "")) if isinstance(info, dict) else "error " + str(data.get("name", ""))
        except ValueError:
            pass
    elif text.startswith("[opencode] activity:"):
        text = text[len("[opencode] activity:"):].strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def attention(rows):
    """Tasks that need the orchestrator: failed or waiting ones, and queued messages nobody will deliver."""
    from .selection import FAILED_STATES
    result = []
    for row in rows:
        reasons = []
        if row["state"] in FAILED_STATES + ("orphaned", "waiting"):
            reasons.append(row["state"] + (": " + row["cause"] if row.get("cause") else ""))
        if row["queued"] and row["state"] not in ("running", "idle"):
            reasons.append("%s undelivered" % row["queued"])
        if row["state"] == "stopped" and not reasons:
            continue
        if reasons:
            result.append((row["name"], ", ".join(reasons)))
    return result


def render_table(rows, out=None):
    out = out or sys.stdout
    from .views import ICONS
    width = max([len(row["name"]) for row in rows] + [10])
    model = max([len(_short_model(row["model"])) for row in rows] + [5])
    line = "%-2s %-{w}s %-9s %-{m}s %-6s %-8s %-6s %-5s %-7s %-9s %s".format(w=width, m=model)
    print(line % ("", "TASK", "STATE", "MODEL", "AGE", "ACTIVITY", "FILES", "QUEUE", "TOKENS", "COST USD", "LAST ACTIVITY"), file=out)
    partial = 0
    for row in rows:
        files = "?" if row["files_changed"] is None else str(row["files_changed"]) + ("*" if row["baseline_partial"] else "")
        partial += 1 if row["baseline_partial"] or row["baseline_warning"] else 0
        print(line % (ICONS.get(row["state"], "•"), row["name"], row["state"], _short_model(row["model"]), _age(row["age_sec"]),
                      _age(row["activity_age_sec"]), files, row["queued"], _count(row["tokens"]),
                      _cost_cell(row), brief_activity(row["last_activity"])), file=out)
    if rows:
        counts = {}
        for row in rows:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        print("%d task(s): %s" % (len(rows), ", ".join("%d %s" % (count, state) for state, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])))), file=out)
        if partial:
            print("* partial baseline on %d task(s): FILES may be incomplete" % partial, file=out)
        if any(_cost_cell(row).startswith("~") for row in rows):
            from .pricing import AS_OF
            print("~ API-equivalent estimate at OpenAI list prices as of %s, not a bill" % AS_OF, file=out)
            if any(_cost_cell(row).endswith("+") for row in rows):
                print("+ Priced subset with additional unpriced requests", file=out)
        needs = attention(rows)
        if needs:
            print("needs attention: " + "; ".join("%s (%s)" % item for item in needs), file=out)
    return rows


def top(store, opts=None, names=None):
    opts = opts or {}
    once = opts.get("--once") or opts.get("--json") or not sys.stdout.isatty()
    try:
        interval = float(opts.get("interval", opts.get("--interval", 2)))
    except (ValueError, TypeError):
        raise ValueError("top: --interval must be a positive number")
    if interval <= 0:
        raise ValueError("top: --interval must be a positive number")
    sleeper = Event()
    try:
        while True:
            maybe = getattr(store, "maybe_auto_clean", None)
            if maybe is not None:
                try:
                    maybe()
                except Exception:
                    pass
            rows = dashboard_data(store, names() if callable(names) else names, fast=True)
            if opts.get("--json"):
                print(json.dumps(rows, ensure_ascii=False))
            else:
                if not once:
                    print("[2J[H", end="")
                render_table(rows)
                if not rows:
                    print("No tasks for this orchestrator." if names is None else "No tasks match.")
                if not once:
                    print("Refreshing every %ss; Ctrl+C to exit." % interval, flush=True)
            if once:
                return 0
            sleeper.wait(interval)
    except KeyboardInterrupt:
        return 0


def overlaps(store, name, names):
    """Report possible shared writers, rather than assert unobservable authorship."""
    if not names:
        return []
    from .lifecycle import effective
    data = store.read(name)
    directory = data.get("dir", "")
    if not directory:
        return []
    ours = {_absolute_pattern(directory, path) for path in names}
    result = []
    ours_start, ours_end = _start(data), _epoch(data, "finished_epoch", time.time())
    for other, meta, _ in store.scan():
        if other == name or not meta.get("dir"):
            continue
        other_start, other_end = _start(meta), _epoch(meta, "finished_epoch", time.time())
        if ours_end < other_start or other_end < ours_start:
            continue
        state = effective(store, other, meta)
        foreign = _delta_names(store, other, meta)
        shared = ours & {_absolute_pattern(meta["dir"], path) for path in foreign}
        if shared:
            relative = [path for path in names if _absolute_pattern(directory, path) in shared]
            result.append(dict(task=other, state=state, files=sorted(relative)))
    return result


def diff(store, name, opts=None):
    opts = opts or {}
    meta = store.read(name)
    if not meta:
        raise ValueError("diff: no such task '%s'; use neoxider list" % name)
    if not read_baseline(store, name):
        raise ValueError("diff: task '%s' has no start baseline; start a new task to track changes" % name)
    meta, state = _explicit_state(store, name, meta)
    changes = _explicit_changes(store, name, meta, state)
    warning = store.read(name).get("baseline_warning", "")
    if warning:
        print("[neoxider] " + warning, file=sys.stderr)
    names = [entry["path"] for entry in changes]
    for conflict in overlaps(store, name, names):
        print("[neoxider] warning: task '%s' also changed %s during overlapping task lifetimes; authorship is ambiguous" %
              (conflict["task"], ", ".join(conflict["files"])), file=sys.stderr)
    if opts.get("--names"):
        for path in names:
            print(path)
    elif opts.get("--stat"):
        for entry in changes:
            lines = "line counts unavailable" if entry["insertions"] is None else "+%s -%s" % (entry["insertions"], entry["deletions"])
            print("%-9s %s | %s" % (entry["status"], entry["path"], lines))
        print("%s file(s) changed" % len(changes))
    else:
        import difflib
        from .reporting import TEXT_LIMIT
        baseline = read_baseline(store, name)
        initial = baseline.get("files", baseline)
        print(ATTRIBUTION)
        for entry in changes:
            old, new = "" if entry["status"] == "added" else None, "" if entry["status"] == "deleted" else None
            before = initial.get(entry["path"], {})
            try:
                if isinstance(before, dict) and before.get("content"):
                    old = (store.path(name, ".baseline.files") / before["content"]).read_bytes().decode("utf-8")
                path = Path(meta["dir"]) / entry["path"]
                if entry["status"] != "deleted" and not path.is_symlink() and path.stat().st_size <= TEXT_LIMIT:
                    import hashlib
                    raw = path.read_bytes()
                    if b"\0" not in raw and len(raw) <= TEXT_LIMIT and hashlib.sha256(raw).hexdigest() == entry.get("after_sha256"):
                        new = raw.decode("utf-8")
            except (OSError, UnicodeError):
                pass
            if old is None or new is None:
                print("%s %s (text patch unavailable)" % (entry["status"], entry["path"]))
                continue
            patch = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                         fromfile="a/" + entry["path"], tofile="b/" + entry["path"])
            for line in patch:
                print(line, end="" if line.endswith("\n") else "\n")
        print("%s file(s) changed" % len(changes))
    return 0


def _explicit_state(store, name, meta):
    from .lifecycle import effective
    state = effective(store, name, meta)
    if state == "stopped" and meta.get("state") == "running":
        from .reporting import record_stop
        record_stop(store, name, by="user", reason="launcher stopped")
        meta = store.read(name)
    return meta, state


def _explicit_changes(store, name, meta, state):
    settled = state not in ACTIVE
    cache = store.path(name, ".changes.json")
    return file_changes(store, name, meta.get("dir", ""), freeze=settled and not cache.is_file(), frozen=settled)


def _limit_object(meta, state):
    """A `limit` object exists ONLY for state=limited; every other state is untouched."""
    if state != "limited":
        return {}
    from .providers import parse_limit_reset
    return {"limit": {"hit": True, "resets": _redact(parse_limit_reset(meta.get("reason", "")))}}


def collect_result(store, name, verification_receipts=(), current_source_hash=None, cost_facts=(), cost_decision=None):
    meta = store.read(name)
    if not meta:
        raise ValueError("result: no such task '%s'; use neoxider list" % name)
    meta, state = _explicit_state(store, name, meta)
    try:
        answer = store.path(name, ".answer").read_text(encoding="utf-8")
    except OSError:
        answer = last_output(store.path(name, ".log"))
    if state in ACTIVE:
        answer = ""  # A previous turn's retained answer never describes this running turn.
    stopped = stop_block(store, name, meta) if state in ("stopped", "limited") else None
    changes = _explicit_changes(store, name, meta, state)
    baseline = read_baseline(store, name)
    warning = store.read(name).get("baseline_warning", "")
    start = _start(meta)
    end = _epoch(meta, "finished_epoch") or _epoch(meta, "ended_epoch")
    if not end and state not in ACTIVE:
        try:
            end = datetime.strptime(meta.get("stopped_at", ""), "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            end = store.path(name, ".meta").stat().st_mtime
    from .running_usage import refresh, api_estimate
    meta = refresh(store, name, meta)  # Codex/Junie: the provider's own per-request records, stopped turns included
    usage, tokens, cost = _usage(meta)
    api = api_estimate(meta)
    history = []
    try:
        with store.path(name, ".history.jsonl").open(encoding="utf-8") as source:
            for line in source:
                try:
                    entry = json.loads(line)
                    if isinstance(entry, dict):
                        history.append(entry)
                except ValueError:
                    pass
    except OSError:
        pass
    data = dict(task=name, state=state, exit_code=_number(meta.get("exit")), final_answer=answer, stop_report=stopped,
                engine=meta.get("engine", ""), model=meta.get("model", ""), session=store.session(name, meta),
                directory=meta.get("dir", ""), changed_files=changes, baseline_known=bool(read_baseline(store, name)),
                baseline_partial=bool(baseline.get("partial")), baseline_warning=warning,
                duration_sec=max(0, round((end or time.time()) - start, 3)) if start else None,
                usage=usage, tokens=tokens, cost_usd=cost, history=history,
                overlaps=overlaps(store, name, [entry["path"] for entry in changes]), attribution=ATTRIBUTION,
                **_limit_object(meta, state))
    if api:
        data["api_equivalent_usd"] = round(api[0], 4) if api[0] is not None else None
        if api[0] is not None:
            data["api_prices"] = api[2]
        if api[1]:
            data["api_unpriced_requests"] = api[1]
    from .diagnostics import compact_result, FailureReport, CostFact
    failure = FailureReport(**json.loads(meta["failure_json"])) if meta.get("failure_json") else None
    facts = list(cost_facts)
    if usage or cost is not None:
        window = (str(meta.get("task_started_epoch") or ""),
                  str(meta.get("finished_epoch") or meta.get("ended_epoch") or ""))
        facts.append(CostFact(kind="provider_reported", amount=cost, currency="USD" if cost is not None else None,
                     provenance="provider output for task " + name,
                     measurement_window=window if all(window) else None,
                     input_tokens=(usage or {}).get("input_tokens"), output_tokens=(usage or {}).get("output_tokens")))
    if api and api[0] is not None:
        facts.append(CostFact(kind="catalog_estimate", amount=round(api[0], 6), currency="USD",
                              provenance="API-equivalent %sof task %s at %s" %
                                         ("priced subset " if api[1] else "", name, api[2]),
                              input_tokens=None if api[1] else (usage or {}).get("input_tokens"),
                              output_tokens=None if api[1] else (usage or {}).get("output_tokens")))
    data["diagnostics"] = compact_result(dict(data, scope_declared=owns_list(meta.get("owns", ""))),
         receipts=verification_receipts, current_source_hash=current_source_hash, failure=failure,
         cost_facts=facts, cost_decision=cost_decision)
    data.update(tests_status=data["diagnostics"]["tests_status"], qa_status=data["diagnostics"]["qa_status"],
                verification=data["diagnostics"].get("verification"), event_pending=meta.get("event_pending") == "1")
    return data


def result(store, name, opts=None):
    opts = opts or {}
    data = collect_result(store, name)
    if opts.get("--json"):
        print(json.dumps(data, ensure_ascii=False))
    else:
        if data.get("baseline_warning"):
            print("[neoxider] " + data["baseline_warning"])
        print("task=%s state=%s exit=%s duration=%ss files=%s" %
              (name, data["state"], data["exit_code"], data["duration_sec"], len(data["changed_files"])))
        answer = data["stop_report"] or data["final_answer"]
        print(answer, end="" if answer.endswith("\n") else "\n")
        usage_line = describe_usage(data)
        if usage_line:
            print(usage_line)
        if data.get("limit"):
            from .providers import format_limit_hit
            print(format_limit_hit(name, data["engine"], data["model"], data["limit"]["resets"]))
        if data["overlaps"]:
            print("warning: shared files with " + ", ".join(entry["task"] for entry in data["overlaps"]), file=sys.stderr)
    store.seen(name)
    return 0
