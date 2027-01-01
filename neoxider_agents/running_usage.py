"""Token usage and its API-equivalent price for engines that report a session's running total: Codex and Junie.

WHY: ``codex exec --json`` puts the thread's running total since the session began into ``turn.completed`` (it
survives ``exec resume``), and Junie's ``result`` ``llmUsage`` is likewise the whole session so far. Adding that
total after every turn counted earlier turns again (a 21-turn Codex task showed 516.9M input tokens where Codex
recorded 266.5M), and a Codex turn stopped before ``turn.completed`` added nothing. A task therefore keeps the
latest total per provider session and shows their sum. The total comes from the provider's own per-request records
when they can be read (``token_count`` events of a Codex rollout, which include stopped turns; the
``LlmResponseMetadataEvent`` rows of a Junie session's ``events.jsonl``), otherwise from the total the turn
reported. The same records price every request at OpenAI API list prices (``pricing``), because the per-request
input size decides the long-context column.
"""
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path

from . import pricing

RUNNING_TOTAL_ENGINES = ("codex", "junie")
CODEX_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
                "reasoning_output_tokens", "total_tokens")
JUNIE_FIELDS = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
                "cacheInputTokens": "cache_read_tokens", "cacheCreateTokens": "cache_write_tokens"}
COST, API, UNPRICED = "cost_usd", "api_usd", "api_unpriced_requests"
EXTRA = (COST, API, UNPRICED)
HEAD = 400  # bytes of a JSONL line that hold its type; the rest is never scanned for it


def _safe(session):
    return bool(session) and not any(c in session for c in "*?[]/\\:") and session not in (".", "..")


# ---- Codex ----------------------------------------------------------------------------------------------------

def codex_homes(store=None, name=""):
    """CODEX_HOME of the task's private runtime profile (``--isolate-runtime``) first, then the user's."""
    homes = []
    root = store.read(name).get("runtime_profile_root") if store is not None and name else ""
    if root:
        try:
            from .runtime_profiles import RuntimeProfiles
            state = RuntimeProfiles(root).validate(name)["paths"].get("state")
            if state:
                homes.append(Path(state))
        except Exception:  # an unreadable profile only loses that home; the default one is still tried
            pass
    homes.append(Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")))
    return homes


def _day_folders(session):
    """Codex thread ids are UUIDv7, whose first 48 bits are the creation time in Unix milliseconds; the rollout
    lives under that local day (the neighbours cover a session started around midnight)."""
    digits = session.replace("-", "")
    if len(digits) != 32 or len(session) != 36 or session[14] != "7":
        return []
    try:
        created = datetime.fromtimestamp(int(digits[:12], 16) / 1000.0)
    except (ValueError, OverflowError, OSError):
        return []
    return [(created + timedelta(days=shift)).strftime("%Y/%m/%d") for shift in (0, -1, 1)]


def rollout_for(session, homes):
    """The rollout file of SESSION: ``sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl`` or ``archived_sessions``."""
    if not _safe(session):
        return None
    pattern = "rollout-*%s.jsonl" % session
    for home in homes:
        for day in _day_folders(session):
            for found in (home / "sessions" / day).glob(pattern):
                return found
        for found in list(home.glob("sessions/*/*/*/" + pattern)) + list(home.glob("archived_sessions/" + pattern)):
            return found
        sessions = home / "sessions"
        if sessions.is_dir():
            for found in sessions.rglob(pattern):
                return found
    return None


def rollout_usage(path):
    """The last running total of a Codex rollout plus each request priced with the model of its turn."""
    total, model, api, unpriced = None, "", 0.0, 0
    try:
        with open(path, "rb") as source:
            for line in source:
                head = line[:HEAD]
                if b'"turn_context"' in head:
                    try:
                        model = (json.loads(line).get("payload") or {}).get("model") or model
                    except (ValueError, AttributeError):
                        pass
                    continue
                if b'"token_count"' not in head:
                    continue
                try:
                    info = (json.loads(line).get("payload") or {}).get("info") or {}
                except (ValueError, AttributeError):
                    continue
                current = info.get("total_token_usage")
                if isinstance(current, dict):
                    if current == total:
                        continue  # Codex repeats a token_count (same request, same total): price it once
                    total = current
                last = info.get("last_token_usage")
                if isinstance(last, dict):
                    sent = last.get("input_tokens") or 0
                    cached = last.get("cached_input_tokens") or 0
                    cost = pricing.request_cost(model, sent - cached, cached, last.get("cache_write_input_tokens") or 0,
                                                last.get("output_tokens") or 0)
                    if cost is None:
                        unpriced += 1
                    else:
                        api += cost
    except OSError:
        return None
    if not total:
        return None
    usage = {key: total[key] for key in CODEX_FIELDS if isinstance(total.get(key), (int, float))}
    usage[API] = round(api, 6)
    if unpriced:
        usage[UNPRICED] = unpriced
    return usage


# ---- Junie ----------------------------------------------------------------------------------------------------

def junie_home():
    return Path(os.environ.get("JUNIE_HOME") or str(Path.home() / ".junie"))


def _llm_usage(node):
    """The ``modelUsage`` rows of a ``LlmResponseMetadataEvent`` nested anywhere in one events.jsonl record."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get("kind") == "LlmResponseMetadataEvent":
                return item.get("modelUsage") or []
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return []


def junie_usage(session):
    """Every request of a Junie session (``~/.junie/sessions/<id>/events.jsonl``), any agent, summed and priced."""
    if not _safe(session):
        return None
    usage, cost, api, unpriced, seen = {}, None, 0.0, 0, False
    try:
        with (junie_home() / "sessions" / session / "events.jsonl").open("rb") as source:
            for line in source:
                if b"LlmResponseMetadataEvent" not in line:
                    continue
                try:
                    rows = _llm_usage(json.loads(line))
                except ValueError:
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    seen = True
                    counts = {target: row.get(source) or 0 for source, target in JUNIE_FIELDS.items()}
                    for key, value in counts.items():
                        usage[key] = usage.get(key, 0) + value
                    if isinstance(row.get("cost"), (int, float)):
                        cost = (cost or 0) + row["cost"]
                    price = pricing.request_cost(row.get("model"), counts["input_tokens"], counts["cache_read_tokens"],
                                                 counts["cache_write_tokens"], counts["output_tokens"])
                    if price is None:
                        unpriced += 1
                    else:
                        api += price
    except OSError:
        return None
    if not seen:
        return None
    if cost is not None:
        usage[COST] = cost
    usage[API] = round(api, 6)
    if unpriced:
        usage[UNPRICED] = unpriced
    return usage


# ---- task records ---------------------------------------------------------------------------------------------

def session_total(engine, session, store=None, name=""):
    if engine == "codex":
        path = rollout_for(session, codex_homes(store, name))
        return rollout_usage(path) if path else None
    if engine == "junie":
        return junie_usage(session)
    return None


def _numeric(usage):
    return {key: value for key, value in (usage or {}).items() if isinstance(value, (int, float))}


def _sessions(meta):
    try:
        data = json.loads(meta.get("usage_sessions_json") or "{}")
    except ValueError:
        return {}
    return {key: _numeric(value) for key, value in data.items() if isinstance(value, dict)} if isinstance(data, dict) else {}


def summed(per_session):
    total = {}
    for usage in per_session.values():
        for key, value in usage.items():
            total[key] = total.get(key, 0) + value
    return total


def record(store, name, engine, session, reported=None, reported_cost=None):
    """Store ENGINE's running total for SESSION; REPORTED (the total the turn printed) is the fallback."""
    meta = store.read(name)
    snapshot = session_total(engine, session, store, name)
    if not snapshot:
        snapshot = {key: value for key, value in _numeric(reported).items() if key not in EXTRA}
        if snapshot and isinstance(reported_cost, (int, float)):
            snapshot[COST] = reported_cost
    if not snapshot:
        return meta
    per = _sessions(meta)
    per[session or "unknown"] = snapshot
    total = summed(per)
    extra = {key: total.pop(key) for key in EXTRA if key in total}
    fields = dict(usage_sessions_json=json.dumps(per, sort_keys=True), usage_json=json.dumps(total, sort_keys=True))
    if COST in extra:
        fields["cost_usd"] = extra[COST]
    if API in extra:
        fields["api_usd"] = round(extra[API], 6)
        fields["api_unpriced_requests"] = extra.get(UNPRICED, 0)
    store.update(name, **fields)
    return dict(meta, **{key: str(value) for key, value in fields.items()})


def refresh(store, name, meta):
    """Recount a Codex or Junie task from the provider's session records (RESULT; a task an older neoxider summed)."""
    engine = meta.get("engine")
    if engine not in RUNNING_TOTAL_ENGINES:
        return meta
    session = store.session(name, meta)
    if not session:
        return meta
    try:
        return record(store, name, engine, session)
    except (OSError, ValueError):
        return meta


def needs_recount(meta):
    """A running-total task whose usage an older neoxider summed per turn."""
    return meta.get("engine") in RUNNING_TOTAL_ENGINES and "usage_sessions_json" not in meta and bool(meta.get("usage_json"))


def api_estimate(meta):
    """Return the priced subset and the unpriced count when either was measured."""
    try:
        value = float(meta.get("api_usd", ""))
    except (ValueError, TypeError):
        value = None
    try:
        unpriced = max(0, int(meta.get("api_unpriced_requests") or 0))
    except (ValueError, TypeError):
        unpriced = 0
    # Older task records store the empty priced subtotal as zero.
    if value is not None and (not math.isfinite(value) or value < 0 or value == 0 and unpriced):
        value = None
    if value is None and not unpriced:
        return None
    return value, unpriced, pricing.label()
