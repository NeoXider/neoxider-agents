"""Bounded model discovery and explicit tracked provider probes."""
import contextlib
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from threading import Event

from .providers import ROOT, executable, get_provider

MAX_BYTES = 4 * 1024 * 1024
ID = re.compile(r"^[A-Za-z0-9._:-]+/[A-Za-z0-9._:~/\-]+$")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

_CODEX_ROUTE_KEYS = ("profile", "openai_base_url", "chatgpt_base_url", "include", "includes")
_CLAUDE_ROUTE_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_MODEL",
                      "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")


def _known_settings(path, decode):
    """Read only stock native settings files, with no route configuration in output."""
    try:
        with path.open("rb") as stream:
            data = stream.read(256 * 1024 + 1)
    except FileNotFoundError:
        return {}
    if len(data) > 256 * 1024:
        raise ValueError("native settings too large")
    value = decode(data.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("invalid native settings")
    return value


def _codex_settings(text):
    import tomllib
    return tomllib.loads(text)


def probe_available(adapter):
    if adapter.supports_model_probe is not True:
        return False
    engine, env = adapter.engine, os.environ
    if engine not in ("codex", "claude"):
        return True
    try:
        workspace = Path(env.get("AGENT_MODEL_PROBE_WORKSPACE") or os.getcwd()).resolve()
        ancestors = (workspace, *workspace.parents)
        if engine == "codex":
            home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
            files = [home / "config.toml", *(place / ".codex/config.toml" for place in ancestors)]
            if env.get("AGENT_CODEX_USER_CONFIG") == "1" or env.get("OPENAI_BASE_URL") or env.get("OPENAI_API_BASE"):
                return False
            for path in dict.fromkeys(files):
                settings = _known_settings(path, _codex_settings)
                if (settings.get("model_provider", "openai") != "openai"
                        or any(settings.get(key) for key in _CODEX_ROUTE_KEYS)
                        or "openai" in settings.get("model_providers", {})):
                    return False
        else:
            home = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            files = [home / "settings.json", *(place / ".claude" / name for place in ancestors
                                              for name in ("settings.json", "settings.local.json"))]
            if any(env.get(key) for key in _CLAUDE_ROUTE_ENV):
                return False
            for path in dict.fromkeys(files):
                settings = _known_settings(path, json.loads)
                if (any(settings.get(key) for key in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport"))
                        or any(key in settings.get("env", {}) for key in _CLAUDE_ROUTE_ENV)):
                    return False
    except (ImportError, OSError, ValueError, TypeError):
        return False
    return True


def bounded_capture(argv, timeout=20, tolerate_exit=False, *, env=None):
    from .process import spawn
    from .providers import close_diagnostic_tree, drain_diagnostic_pipe
    data, sleeper = bytearray(), Event()
    deadline = time.monotonic() + timeout
    tree = spawn(argv, os.devnull, env=env) if env is not None else spawn(argv, os.devnull)
    problem = ""
    try:
        while True:
            problem = drain_diagnostic_pipe(tree.process.stdout, data, MAX_BYTES, deadline)
            if problem or tree.process.poll() is not None:
                break
            sleeper.wait(min(0.02, max(0, deadline - time.monotonic())))
        code = tree.process.returncode
        if not problem:
            problem = drain_diagnostic_pipe(tree.process.stdout, data, MAX_BYTES, deadline)
    finally:
        cleanup = close_diagnostic_tree(tree)
    if "deadline" in problem:
        raise TimeoutError("model catalogue timed out")
    if problem or cleanup:
        raise RuntimeError(problem or cleanup)
    if code and not tolerate_exit:
        # CLI diagnostics may contain credentials; never return their raw bytes.
        raise RuntimeError("model catalogue CLI failed (exit %s)" % code)
    return data.decode("utf-8-sig", "replace")


def _numbers(value):
    if not isinstance(value, dict):
        return {}
    return {key: number for key, number in value.items()
            if key in ("input", "output", "context") and isinstance(number, (int, float))
            and not isinstance(number, bool) and 0 <= number <= 10 ** 15 and math.isfinite(number)}


def _flags(value):
    return {key: flag for key, flag in value.items() if isinstance(flag, bool)} if isinstance(value, dict) else {}


def normalize(model_id, record, source="cli-advertised"):
    caps = record.get("capabilities", {})
    caps = caps if isinstance(caps, dict) else {}
    variants = record.get("variants")
    modes = []
    if isinstance(variants, dict):
        modes = [key for key in variants if re.fullmatch(r"[A-Za-z0-9._-]+", key)]
        if source != "opencode-api":
            modes.sort()
    cost = _numbers(record.get("cost"))
    return {"id": model_id, "name": str(record.get("name") or model_id)[:160],
            "provider": model_id.split("/", 1)[0], "source": source,
            "capabilities": {key: caps[key] for key in ("reasoning", "toolcall", "attachment", "temperature")
                             if isinstance(caps.get(key), bool)},
            "input": _flags(caps.get("input")), "output": _flags(caps.get("output")),
            "limits": _numbers(record.get("limit")), "cost": cost,
            "free_advertised": cost.get("input") == 0 and cost.get("output") == 0 if
                               "input" in cost and "output" in cost else None,
            "efforts": modes, "effort_source": "cli-advertised" if modes else "unknown",
            "availability": "unprobed", "quota": None}


def parse_verbose(text):
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("model catalogue exceeded output limit")
    text = ANSI.sub("", text)
    decoder, result, offset = json.JSONDecoder(), [], 0
    while offset < len(text):
        newline = text.find("\n", offset)
        end = newline if newline >= 0 else len(text)
        model_id = text[offset:end].strip()
        offset = end + 1
        if not ID.fullmatch(model_id):
            continue
        start = offset
        while start < len(text) and text[start].isspace():
            start += 1
        try:
            record, consumed = decoder.raw_decode(text, start)
        except ValueError as error:
            raise ValueError("invalid verbose model record: " + model_id) from error
        if not isinstance(record, dict):
            raise ValueError("model record must be an object: " + model_id)
        result.append(normalize(model_id, record))
        offset = consumed
        if len(result) > 10000:
            raise ValueError("model catalogue exceeded record limit")
    if not result:
        raise ValueError("CLI returned no verbose model records")
    return result


def parse_plain(text):
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("model catalogue exceeded output limit")
    text = ANSI.sub("", text)
    result = [normalize(line.strip(), {}, source="cli-list") for line in text.splitlines()
              if ID.fullmatch(line.strip())]
    if not result:
        raise ValueError("CLI returned no plain model ids")
    return result


def parse_api_models(text):
    """OpenCode 2.x returns a location-scoped list. Keep only public model metadata."""
    payload = json.loads(text)
    records = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(records, list) or not 0 < len(records) <= 10000:
        raise ValueError("invalid OpenCode model list")
    models = []
    for record in records:
        if not isinstance(record, dict) or record.get("enabled") is False:
            continue
        model_id = "%s/%s" % (record.get("providerID") or "", record.get("id") or "")
        if not ID.fullmatch(model_id):
            continue
        caps = record.get("capabilities")
        caps = dict(caps) if isinstance(caps, dict) else {}
        if "tools" in caps:
            caps["toolcall"] = caps["tools"]
        for key in ("input", "output"):
            if isinstance(caps.get(key), list):
                caps[key] = {kind: True for kind in caps[key] if isinstance(kind, str)}
        variants = record.get("variants")
        if isinstance(variants, list):
            variants = {v["id"]: {} for v in variants if isinstance(v, dict)
                        and isinstance(v.get("id"), str) and v.get("enabled") is not False}
        cost = record.get("cost")
        if isinstance(cost, list):
            # A single price cannot describe a tiered schedule.
            cost = cost[0] if len(cost) == 1 else {}
        item = normalize(model_id, dict(record, capabilities=caps, variants=variants, cost=cost),
                         source="opencode-api")
        models.append(item)
    if not models:
        raise ValueError("no enabled OpenCode models")
    return models


def catalogue(engine="opencode", provider="", refresh=False, timeout=20):
    adapter = get_provider(engine)
    if provider and not re.fullmatch(r"[A-Za-z0-9._-]+", provider):
        raise ValueError("invalid provider id")
    if engine == "opencode":
        base = executable(engine)
        if os.environ.get("AGENT_OPENCODE_STANDALONE") == "1":
            base = [*base, "--standalone"]
        argv = base + ["models"] + ([provider] if provider else []) + ["--verbose"]
        if refresh:
            argv.append("--refresh")
        source = "cli-advertised"
        note = "Advertised data; availability, remaining quota and effective reasoning require separate evidence."
        try:
            models = parse_verbose(bounded_capture(argv, timeout))
        except RuntimeError as error:
            if "failed (exit" not in str(error):
                raise
            try:
                models = parse_api_models(bounded_capture(base + ["api", "GET", "/api/model"], timeout))
                source = "opencode-api"
            except (RuntimeError, ValueError, TimeoutError):
                models = parse_plain(bounded_capture(base + ["models"], timeout, True))
                source, note = "cli-list", "IDs only; efforts, capabilities, limits and cost are unknown."
            if refresh:
                note += " The installed CLI did not accept verbose refresh; using its current catalog."
        if provider:
            models = [model for model in models if model["provider"] == provider]
        return {"engine": engine, "source": source, "models": models, "note": note,
                "probe": probe_available(adapter)}
    if provider:
        raise ValueError("--provider is supported by OpenCode only")
    config = json.loads((ROOT / "providers" / engine / "provider.json").read_text(encoding="utf-8"))
    labels = config.get("model_labels", {})
    models = [{"id": model, "name": labels.get(model, model), "provider": engine, "source": "configured",
               "efforts": [], "effort_source": "unknown", "availability": "unprobed", "quota": None}
              for model in config.get("models", [])]
    return {"engine": engine, "source": "configured", "models": models, "engine_efforts": config.get("efforts", []),
            "probe": probe_available(adapter),
            "note": "Configured hints only; this engine has no model discovery adapter."}


def probe_status(code, meta, answer):
    reason = probe_reason(meta.get("reason", ""))
    if code == 0 and answer.strip() == "OK":
        return "ok"
    if code == 124:
        return "timeout"
    if code == 125:
        return "silent"
    if "free tier can only be used from within OpenCode" in reason:
        return "route-rejected"
    if re.search(r"rate.?limit|quota|429|credit|payment", reason, re.I):
        return "limited"
    if re.search(r"unauthoriz|auth|api.?key|log.?in|token expired", reason, re.I):
        return "auth-error"
    if re.search(r"model.*(unavailable|unknown|not found)|unrecognized_model", reason, re.I):
        return "model-error"
    if code == 3 and "empty answer" in reason:
        return "empty"
    if code:
        return "provider-error"
    return "empty" if not answer.strip() else "unexpected-answer"


def probe_reason(reason):
    """Surface the error message, never response headers/bodies or auth config."""
    from activity import redact
    try:
        record = json.loads(reason)
        message = record.get("data", {}).get("message") if isinstance(record, dict) else None
        reason = message if isinstance(message, str) else "Provider returned a structured error; see retained task logs."
    except (ValueError, AttributeError):
        pass
    return redact(reason)[:300]


def run_probe(store, opts):
    """One explicitly requested call. Never switch models or retry a failed probe."""
    from . import lifecycle
    from .cli import task_name
    from .logs import answer_text
    from .state import valid_name
    engine = opts.get("engine") or "opencode"
    standard = bool(opts.get("--standard"))
    if standard and engine != "opencode":
        raise ValueError("probe --standard is available only for OpenCode")
    provider = get_provider(engine)
    if provider.supports_model_probe is not True:
        raise ValueError("probe: this engine has no verified chat-only mode")
    if not standard and not probe_available(provider):
        raise ValueError("probe: the isolated launcher cannot verify this native provider configuration")
    if not opts.get("model"):
        raise ValueError("probe requires an explicit -m MODEL; no fallback model is selected")
    timeout = int(opts.get("timeout", 200))
    if not 1 <= timeout <= 600:
        raise ValueError("probe --timeout must be between 1 and 600 seconds")
    model, effort = provider.resolve(opts["model"], opts.get("effort", ""))
    name, reservation = opts.get("name"), None
    if not name:
        name, reservation = task_name(store, "probe " + model)
    valid_name(name)
    if reservation is None:
        reservation = store.path(name, ".reserve")
        try:
            fd = os.open(str(reservation), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as error:
            raise ValueError("probe task name is reserved; choose a new -t NAME") from error
        os.close(fd)
    started = time.monotonic()
    # WHY: a probe is one call bounded by --timeout. Every lifecycle retry (provider, transport, free-tier wait)
    # must be off: on 2026-11-25 `probe --timeout 120` hit `429 provider.free-limit`, the free-limit wait added
    # in 0d66dbd scheduled a 300 s pause and the probe hung 212 s past its own timeout.
    env = {"AGENT_CHAT_ONLY": "0" if standard else "1", "AGENT_MODEL_PROBE": "0" if standard else "1",
           "AGENT_CODEX_IMAGE_PATHS": "", "AGENT_OPENCODE_IMAGE_PATHS": "", "AGENT_TIMEOUT_SEC": str(timeout),
           "AGENT_OPENCODE_TIMEOUT_SEC": str(timeout),
           "AGENT_SILENCE_SEC": str(timeout), "AGENT_OPENCODE_RETRIES": "0",
           "AGENT_RETRIES": "0", "AGENT_TRANSPORT_RETRIES": "0", "AGENT_FREE_LIMIT_RETRIES": "0",
           "AGENT_PROGRESS": "0"}
    if not standard:
        env["AGENT_OPENCODE_BRIDGE_CONFIG"] = ""
    previous = {key: os.environ.get(key) for key in env}
    try:
        meta = answer = None
        try:
            if store.path(name, ".meta").exists():
                raise ValueError("probe task already exists; choose a new -t NAME")
            # GUI must invoke this CLI in a separate process, never mutate server-thread env.
            os.environ.update(env)
            with tempfile.TemporaryDirectory(prefix="neoxider-probe-") as folder:
                run_opts = dict(engine=engine, model=model, effort=effort, dir=folder, ask=True,
                                parent=opts.get("parent", os.environ.get("AGENT_PARENT", "")))
                run_opts["--no-progress"] = True
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    code = lifecycle.run(store, name, "Reply OK", run_opts)
                meta, answer = store.read(name), answer_text(store, name)
        except OSError as cleanup:
            # Windows: a reparented helper may still hold a handle inside the scratch dir after the
            # provider answered (observed live 2026-11-24, WinError 32). Cleanup must not decide a
            # verdict the answer already recorded.
            if meta is None:
                raise
        status = probe_status(code, meta, answer)
        if meta.get("resolved_model") != model or meta.get("effort") != effort:
            status = "route-mismatch"
        result = {"task": name, "engine": engine, "model_input": opts["model"], "model_requested": model,
                  "model_forwarded": meta.get("resolved_model"), "effort_requested": effort,
                  "effort_forwarded": meta.get("effort"), "effective_effort": None,
                  "effective_effort_source": "not-reported", "status": status,
                  "reply_ok": status == "ok", "exit_code": code,
                  "duration_s": round(time.monotonic() - started, 3),
                  "reason": probe_reason(meta.get("reason", "")),
                  "profile": "standard" if standard else "chat-only",
                  "scope": ("standard OpenCode in empty workspace; tools available; " if standard else
                            "isolated chat-only profile in empty workspace; ") +
                           "only chat response checked; tool execution and remaining quota are unverified"}
        store.update(name, kind="model-probe", probe_status=status)
        return result, code if code else (0 if status == "ok" else 3)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if reservation:
            reservation.unlink(missing_ok=True)


def command(command_name, opts, args, store):
    if args and command_name == "probe":
        raise ValueError(command_name + ": use options; remove extra arguments")
    if command_name == "probe":
        payload, code = run_probe(store, opts)
        if opts.get("--json"):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("%s: %s / %s, forwarded effort=%s, effective effort=unknown; task=%s" %
                  (payload["status"], payload["engine"], payload["model_forwarded"],
                   payload["effort_forwarded"] or "default", payload["task"]))
            if payload["reason"]:
                print(payload["reason"])
        return code
    if args and "search" in opts:
        raise ValueError("models: use QUERY or --search, not both")
    query = opts.get("search", " ".join(args))
    terms = [re.sub(r"[\W_]", "", word) for word in query.casefold().split()]
    terms = [term for term in terms if term]
    if (args or "search" in opts) and not terms:
        raise ValueError("models: enter a model name or ID to search")
    payload = catalogue(opts.get("engine", "opencode"), opts.get("provider", ""),
                        opts.get("--refresh", False))
    if opts.get("model"):
        model = opts["model"]
        if payload["engine"] == "opencode":
            model, unused = get_provider(payload["engine"]).resolve(model, "")
        payload["models"] = [item for item in payload["models"] if item["id"] == model]
        if not payload["models"]:
            raise ValueError("model not found in catalogue: " + model)
    if terms:
        def matches(item):
            label = re.sub(r"[\W_]", "", (item["id"] + " " + item.get("name", "")).casefold())
            return all(term in label for term in terms)
        payload["models"] = [item for item in payload["models"] if matches(item)]
    if opts.get("effort"):
        effort = opts["effort"].casefold()
        payload["models"] = [item for item in payload["models"]
                             if any(mode.casefold() == effort for mode in item["efforts"])]
    if opts.get("--json"):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if not payload["models"]:
            print("No matching catalog entries. An effort filter excludes models with unknown variants.")
        if payload.get("engine_efforts"):
            print("Configured engine efforts (model support unknown): " + ", ".join(payload["engine_efforts"]))
        for item in payload["models"]:
            print("%s | efforts=%s | reasoning=%s | tools=%s | free=%s | context=%s | availability=unprobed" %
                  (item["id"], ",".join(item["efforts"]) or "unknown",
                   item.get("capabilities", {}).get("reasoning", "unknown"),
                   item.get("capabilities", {}).get("toolcall", "unknown"),
                   item["free_advertised"] if item.get("free_advertised") is not None else "unknown",
                   item.get("limits", {}).get("context", "unknown")))
        print(payload["note"])
    return 0
