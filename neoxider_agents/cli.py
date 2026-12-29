"""CLI parsing and lazy command routing; Python 3.8, stdlib only."""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMMON = {"-e": "engine", "--engine": "engine", "-m": "model", "--model": "model", "-f": "effort", "--effort": "effort", "-C": "dir", "--dir": "dir", "-t": "name", "--task": "name", "-P": "parent", "--parent": "parent", "--prompt-file": "prompt_file", "-p": "prompt_file", "--owns": "owns"}
SWITCHES = {"--progress", "--no-progress", "--no-terse", "-v", "--verbose", "--terminal", "--log", "--strict-owns", "--notify"}
COMMANDS = {
    "temp": "inspect [TASK] | release|cleanup|pack|restore|rotate TASK [--digest HEX --confirm] | sweep [--reports] [--apply] | mcp",
    "run": "[-e ENGINE] [-m MODEL] [-f EFFORT] [-C DIR] [-t NAME] [--detach] [--progress] [-v] [--log] [--owns GLOBS] [--strict-owns] [--notify] (TEXT | -p FILE | -)",
    "ask": "[-e ENGINE] [-m MODEL] [-f EFFORT] [-C DIR] [-t NAME] (TEXT | -p FILE | -); prints only the final answer",
    "fan": "[-e ENGINE] [-m MODEL] [-f EFFORT] [-C DIR] [-t BASE] TEXT...",
    "reply": "NAME [--now | --interrupt | --queue | --if-running] [--detach] [-e ENGINE] [-m MODEL] [-f EFFORT] [-C DIR] (TEXT | --prompt-file F) | --flush NAME [--now [--sequence N]]",
    "send": "NAME [--now | --interrupt | --queue | --if-running] [--detach] [-e ENGINE] [-m MODEL] [-f EFFORT] [-C DIR] (TEXT | --prompt-file F) | --flush NAME [--now [--sequence N]]",
    "stop": "NAME|GLOB... | --all-mine", "restart": "NAME [TEXT | --prompt-file F] [--fresh] [--detach] [-C DIR]",
    "peek": "NAME [-n N] [-f] [--raw]", "watch": "NAME [-n N] [--raw] (follow activity with status)", "log": "[NAME] [-f] [-n N] [-l]",
    "last": "[NAME]", "result": "[NAME] [--json]",
    "transcript": "(NAME | --session PATH_OR_ID [-e claude|codex]) [-n N] [--role all|user|assistant] [--md|--json] [--max-chars N] [--out FILE]  (ordered prompts, follow-ups and answers; hand a session to another agent)",
    "handoff": "SOURCE --to ENGINE[/MODEL[/EFFORT]] [-t NEW] [-C DIR] [-n 30] [--budget 24000] [--message TEXT] [--stop-source] [--dry-run] [--json] | --session PATH_OR_ID [-e claude|codex] --to ...  (budgeted continuation file + tracked run in destination engine; MODEL may contain slashes, e.g. --to opencode/openrouter/meta/muse-ember-1.1:free/max)",
    "sessions": "[QUERY] [-e neoxider|claude|codex|all] [--since 30d|all] [--project TEXT] [--role all|user|assistant] [--regex] [-n N] [--json]  (list recent sessions, or find where something was discussed)",
    "status": "[NAME|GLOB...] [--active] [--state S,S] [--since 2h] [--here] [--json] [--detail] [--strict]  (several names, a glob or a filter print one table)",
    "list": "[LIMIT]",
    "top": "[NAME|GLOB...] [--active] [--state S,S] [--since 2h] [--here] [--once] [--json] [--interval SECONDS]", "dashboard": "(alias for top)",
    "diff": "NAME [--stat|--names] (changes since the task baseline)",
    "pending": "[--strict]", "wait": "[NAME|GLOB...] [--timeout SECONDS] [--poll SECONDS] [--strict] [--own]",
    "clean": "[--all] [--purge] [--dir DIR] [-n|--dry-run] [--json] [--space [--free] [--json] [--older-than 30d] [--kinds K,...]]  (--space reports sizes; only --free deletes; --dir needs --purge and deletes every settled session in DIR; live sessions are blocked, never deleted)", "prune": "[--all] [--purge] [--dir DIR] [-n|--dry-run] [--json]",
    "doctor": "[--deep|--json]", "provider-info": "ENGINE",
    "limits": "[-e ENGINE] [--probe [--force]] [--json]  (usage left on a provider without spending it: codex from its session logs, claude from the rate_limit_event in its task logs, other engines only their last recorded refusal; no -e lists codex, claude and opencode; --probe (codex only) spends one call after the recorded reset or once the refusal is older than AGENT_LIMITS_RECHECK_MIN, --force probes now)",
    "install": "ENGINE... [--method npm|script] [--force] [-n|--dry-run]  (install an agent CLI by its vendor's route)",
    "update": "[ENGINE...|--all] [-n|--dry-run]  (update agent CLIs the way they were installed)",
    "models": "[QUERY | --search TEXT] [-e ENGINE] [--provider ID] [-m EXACT_ID] [-f EFFORT] [--refresh] [--json]  (search names and IDs; -f filters advertised variants only)",
    "swarm": "record TASK --role ROLE --verdict pass|fail --gate review:pass|fail|n/a [--note TEXT] [--override TEXT] | score [--json] | map show|set ROLE ROUTE[,ROUTE...]|unset ROLE | plan OBJECTIVE [--route ENGINE/MODEL] [--json]",
    "ultra": "(alias for swarm)",
    "probe": "[-e ENGINE] -m MODEL [-f EFFORT] [-t NAME] [--timeout SECONDS] [--standard (OpenCode)] [--json]",
    "test-api": "--base-url URL --goal TEXT [--out F] [-e ENGINE] [-m MODEL] [-f EFFORT] [-C DIR] [-t NAME]",
    "gui": "[PORT] [--lan] [--localhost] [--token SECRET]",
    "openai-server": "[start [--detach]] [-e ENGINE] [-m MODEL | -m ENGINE/MODEL ...] [-f EFFORT] [-p PORT|0] [--api-key SECRET] [--check] | list | stop PORT|NAME|all | check -m ... (see openai_server.py --help)",
    "config": "get KEY | set KEY VALUE | list (keys: engine, model, effort, auto_clean_days, chat_retention_days, max_running)",
    "brief": "--outcome TEXT [--owns GLOBS] [--not-touch GLOBS] [--return TEXT] [--context-file FILE]",
    "workspace": "tidy DIR [--dry-run]  (move legacy PROGRESS.*.md files from DIR root into DIR/.neoxider_agents/progress/)",
    "completion": "[powershell|bash|zsh] [--install] [--profile FILE]", "help": "[COMMAND]"}
COMMANDS.update({"receipt": "NAME [UUID] [--list] [--ack --evidence TEXT --source assistant] [--discard UUID] [--json]",
                 "recovery": "NAME [--json] (capture actual evidence for reviewed resume)",
                 "revive": "[NAME|GLOB...] [--state error,stopped] [--stale SECONDS] [--within 6h] [--cooldown SECONDS] [--max-attempts N] [--limit N] [--message TEXT] [--force] [--dry-run] [--json] [--watch [--interval SECONDS]]  (resume settled failed tasks in their saved session)"})


def usage(command=""):
    if command and command in COMMANDS:
        syntax = COMMANDS["swarm" if command == "ultra" else command]
        print("Usage: neoxider %s %s" % (command, syntax))
        if command in ("run", "ask", "fan", "test-api"):
            print("Defaults: current directory; prompt slug + 4-character id; configured or installed engine; provider model/effort.")
            print("Progress off, quiet output and bounded ephemeral raw logs. Use --progress, -v and --log to opt in. --debug shows tracebacks.")
        if command in ("run", "send", "reply", "restart"):
            print("Without --detach, run (and send/restart to a settled task) owns the turn in this process and blocks")
            print("until it settles; a send to a running task returns immediately. --detach spawns the owner detached")
            print("(like fan), prints its pid and returns after launch — for launching several tasks from one script.")
        if command == "config":
            print("Config: AGENT_CONFIG, else %APPDATA%/neoxider-agents/config.json on Windows; ~/.config/neoxider-agents/config.json elsewhere.")
        if command in ("swarm", "ultra"):
            print("Commands are available as swarm or ultra.")
            print("Map routes use ENGINE/MODEL/EFFORT (use 'default' for provider effort).")
            print("Record also accepts --gate verify:pass|fail|n/a. Plan is advisory only.")
        if command == "brief":
            print("Pipe the contract: neoxider brief --outcome TEXT --owns GLOBS | neoxider run -t NAME -")
        if command == "completion":
            print("Install once: neoxider completion powershell --install; open a new shell to activate.")
        if command == "transcript":
            print("NAME: the launch prompt, every send/reply follow-up with its delivery state (delivered, queued, attempting,")
            print("unknown) and each turn's final answer, oldest first. Text the pruned or trimmed raw log no longer holds is")
            print("marked, never invented. --session reads a Claude Code transcript (~/.claude/projects/*/ID.jsonl) or a Codex")
            print("rollout (~/.codex/sessions/**/rollout-*ID.jsonl) by path, id or unique id prefix; -e picks one when unsure.")
            print("Only human-written user text and assistant text are kept: tool calls and results, thinking, system and")
            print("developer messages, injected <system-reminder>-style wrappers and image data are dropped ([image] marks one).")
            print("Defaults: the newest -n 30 messages after --role (0 = all), --role all, --md; --max-chars N truncates each; --out writes UTF-8.")
            print("Handoff: neoxider handoff NAME --to ENGINE/MODEL launches a continuation in another engine.")
        if command == "sessions":
            print("Without QUERY: the newest sessions first, one row each: engine, last activity, message count, the id")
            print("transcript accepts (task NAME, or a Claude/Codex session id), title and working directory.")
            print("With QUERY: a case-insensitive search (literal; --regex for a pattern) over the same text transcript keeps")
            print("(user and assistant messages only). Sessions are searched newest first and the scan stops at N matching")
            print("sessions (-n 0 searches all in scope); those are ranked by hits then recency, with up to two snippets and")
            print("the exact transcript command to read each. Sources: neoxider tasks (AGENT_CLI_LOGS), Claude Code transcripts")
            print("(CLAUDE_CONFIG_DIR or ~/.claude/projects/*/*.jsonl), Codex rollouts (CODEX_HOME or ~/.codex/sessions).")
            print("Defaults: -e all, --since 30d (files older by mtime are not opened; 'all' disables it), -n 20 (0 = all).")
            print("--project TEXT keeps sessions whose working directory (or Claude project folder) contains TEXT. Read-only.")
        if command == "revive":
            print("Resumes each eligible task with `send NAME` in its SAVED session (detached owner); defaults --state error,stopped.")
            print("Never revives running/idle/done/waiting tasks, a live owner/provider process (pid + start stamp, even with")
            print("--force) or a deliberate stop; an ambiguous stop, an auth failure or an unreset provider limit needs --force.")
            print("--stale 600 quiet seconds applies only when no pid is recorded (--force skips it); --within 6h (older tasks only")
            print("when named); --cooldown 300; --max-attempts 3 revives since the last run; --limit 10 per sweep (0 = unlimited).")
            print("A bulk sweep needs AGENT_PARENT or a glob. Preview with --dry-run; --watch repeats every --interval s until Ctrl+C.")
        return
    print("neoxider — tracked CLI agents (PowerShell / cmd / POSIX; Python >=3.8)")
    for name, args in COMMANDS.items():
        print("  neoxider %-15s %s" % (name, args))
    print("No subcommand: neoxider \"prompt\" | neoxider -p FILE | neoxider - (stdin). --debug shows error tracebacks.")
    print("Exit: 0 success, 1 usage/preflight, 2 wait timeout, 3 empty/error, 124 timeout, 125 silent, 126 provider failure, 130 stopped.")


def parse(command, argv):
    operands = {}
    switches = set()
    if command in ("run", "ask", "fan", "reply", "send", "restart", "test-api"):
        operands.update(COMMON)
        switches.update(SWITCHES)
    if command in ("reply", "send"):
        switches.update(("--now", "--interrupt", "--queue", "--flush", "--pending-only", "--if-running"))
        operands["--message-id"] = "message_id"
        operands["--sequence"] = "sequence"
    if command in ("reply", "send", "restart"):
        operands["--reviewed-report-sha"] = "reviewed_report_sha"
        switches.add("--reviewed")
    if command in ("run", "ask", "fan", "test-api"):
        switches.add("--isolate-runtime")
        operands.update({"--runtime-profile-root": "runtime_profile_root",
                         "--credential-env-keys": "credential_env_keys", "--hard-cost-cap": "hard_cost_cap"})
    if command == "receipt":
        switches.update(("--list", "--ack", "--discard", "--json"))
        operands.update({"--evidence": "evidence", "--source": "source"})
    if command == "recovery":
        switches.add("--json")
    if command == "revive":
        switches.update(("--dry-run", "-n", "--json", "--force", "--watch"))
        operands.update({"--state": "state", "--stale": "stale", "--cooldown": "cooldown", "--max-attempts": "max_attempts",
                         "--within": "within", "--limit": "limit", "--interval": "interval", "--message": "message"})
    if command in ("run", "reply", "send", "restart"):
        switches.add("--detach")
    if command == "restart":
        switches.add("--fresh")
    if command == "test-api":
        operands.update({"--base-url": "base_url", "--goal": "goal", "--out": "out"})
    if command in ("log", "peek", "watch"):
        operands["-n"] = "-n"
        switches.add("-f")
        switches.add("--raw" if command in ("peek", "watch") else "-l")
    if command in ("top", "dashboard"):
        switches.update(("--once", "--json"))
        operands["--interval"] = "interval"
    if command in ("top", "dashboard", "status"):
        switches.update(("--active", "--here"))
        operands.update({"--state": "state", "--since": "since"})
    if command == "status":
        switches.update(("--json", "--detail", "--strict"))
    if command == "result":
        switches.add("--json")
    if command == "sessions":
        switches.update(("--json", "--regex"))
        operands.update({"-n": "count", "--role": "role", "--since": "since", "--project": "project",
                         "-e": "engine", "--engine": "engine"})
    if command == "transcript":
        switches.update(("--md", "--json"))
        operands.update({"-n": "count", "--role": "role", "--out": "out", "--max-chars": "max_chars",
                         "--session": "session", "-e": "engine", "--engine": "engine"})
    if command == "handoff":
        switches.update(("--stop-source", "--dry-run", "--json"))
        operands.update({"--to": "to", "--session": "session", "--budget": "budget", "--message": "message",
                         "-n": "count", "-e": "engine", "--engine": "engine", "-m": "model", "--model": "model",
                         "-f": "effort", "--effort": "effort", "-t": "name", "--task": "name",
                         "-C": "dir", "--dir": "dir"})
    if command == "swarm":
        operands.update({"--role": "role", "--verdict": "verdict", "--gate": "gate",
                         "--note": "note", "--override": "override", "--route": "route"})
        switches.add("--json")
    if command == "diff":
        switches.update(("--stat", "--names"))
    if command == "brief":
        operands.update({"--outcome": "outcome", "--owns": "owns", "--not-touch": "not_touch", "--return": "return", "--context-file": "context_file"})
    if command == "completion":
        switches.add("--install")
        operands["--profile"] = "profile"
    if command == "workspace":
        switches.add("--dry-run")
    if command == "stop":
        switches.add("--all-mine")
    if command == "wait":
        operands.update({"--timeout": "timeout", "--poll": "poll"})
        switches.update(("--strict", "--own"))
    if command == "pending":
        switches.add("--strict")
    if command in ("clean", "prune"):
        switches.update(("--all", "--purge", "-n", "--dry-run", "--space", "--free", "--json"))
        operands.update({"--older-than": "older_than", "--kinds": "kinds", "--dir": "dir", "-C": "dir"})
    if command == "doctor":
        switches.update(("--deep", "--json"))
    if command == "limits":
        switches.update(("--probe", "--json", "--force"))
        operands.update({"-e": "engine", "--engine": "engine"})
    if command in ("install", "update"):
        switches.update(("-n", "--dry-run", "--force" if command == "install" else "--all"))
        if command == "install":
            operands["--method"] = "method"
    if command in ("models", "probe"):
        operands.update({"-e": "engine", "--engine": "engine", "-m": "model", "--model": "model"})
        switches.add("--json")
        if command == "models":
            operands.update({"--provider": "provider", "--search": "search", "-f": "effort", "--effort": "effort"})
            switches.add("--refresh")
        else:
            operands.update({"-f": "effort", "--effort": "effort", "-t": "name", "--task": "name", "--timeout": "timeout"})
            switches.add("--standard")
    result, args, ended = {}, [], False
    iterator = iter(argv)
    while True:
        try:
            argument = next(iterator)
        except StopIteration:
            break
        if ended:
            args.append(argument)
        elif argument == "--":
            ended = True
        elif argument in ("--help", "-h"):
            usage(command)
            return None, None
        elif argument in operands:
            try:
                value = next(iterator)
            except StopIteration:
                if argument == "-p":
                    result["--progress"] = True
                    continue
                raise ValueError("%s: option '%s' needs an operand" % (command, argument))
            if argument == "-p" and value.startswith("-"):
                from itertools import chain
                result["--progress"] = True
                iterator = chain([value], iterator)
                continue
            if value.startswith("-") and value != "-":
                raise ValueError("%s: option '%s' needs an operand (got option '%s')" % (command, argument, value))
            key = operands[argument]
            if command == "swarm" and key in ("gate", "override"):
                result.setdefault(key, []).append(value)
            else:
                result[key] = value
        elif argument in switches:
            result[argument] = True
        elif argument.startswith("-") and argument != "-":
            import difflib
            suggestion = difflib.get_close_matches(argument, list(operands) + list(switches), n=1, cutoff=0.65)
            fix = "did you mean '%s'?" % suggestion[0] if suggestion else "use neoxider %s --help, or -- before literal option-like text" % command
            raise ValueError("%s: unknown option '%s'; %s" % (command, argument, fix))
        else:
            args.append(argument)
    return result, args


def integer(value, label, default=0):
    try:
        number = int(value if value is not None else default)
    except ValueError:
        raise ValueError(label + " must be a non-negative integer")
    if number < 0:
        raise ValueError(label + " must be a non-negative integer")
    return number


def text_prompt(opts, args, index=0):
    if "prompt_file" in opts:
        if len(args) > index:
            raise ValueError("use TEXT or --prompt-file, not both")
        from .state import native_path
        try:
            return Path(native_path(opts["prompt_file"])).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise ValueError("--prompt-file '%s' is not readable; supply an existing UTF-8 file; for progress use --progress TEXT" % opts["prompt_file"])
    if len(args) > index + 1:
        raise ValueError("quote the message as one argument")
    text = args[index] if len(args) > index else ""
    if text == "-":
        return sys.stdin.read()
    return text


def task_name(store, prompt):
    """Reserve a prompt-derived name atomically so concurrent launches cannot collide."""
    import re
    import unicodedata
    import uuid
    russian = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", ("a", "b", "v", "g", "d", "e", "yo", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya")))
    from activity import redact
    text = "".join(russian.get(c, c) for c in redact(prompt).lower())
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:36].rstrip("-") or "task"
    for _ in range(1024):
        name = slug + "-" + uuid.uuid4().hex[:4]
        reservation = store.path(name, ".reserve")
        if store.path(name, ".meta").exists():
            continue
        try:
            fd = os.open(str(reservation), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        if store.path(name, ".meta").exists():
            reservation.unlink()
            continue
        return name, reservation
    raise ValueError("could not reserve a task name; choose an explicit unique name with -t NAME")


def _detach_wanted(opts):
    """--detach honored only at the outer launcher; the detached child (AGENT_DETACHED=1) owns in-process."""
    return bool(opts.get("--detach")) and os.environ.get("AGENT_DETACHED") != "1"


def _launch_detached(store, name, argv, opts):
    """Spawn the foreground owner (run/send/restart child argv) detached, fan-style; return 0 at once."""
    from .fan import spawn_detached
    keep_output = bool(opts.get("--log")) or os.environ.get("AGENT_KEEP_LOGS") == "1"
    process = spawn_detached(store, name, argv, keep_output)
    print("[agent.sh] ⇉ launched %s detached (pid %s)" % (name, process.pid), file=sys.stderr)
    return 0


def _detach_common_argv(opts, flags=()):
    argv = []
    for key, flag in (("engine", "-e"), ("model", "-m"), ("effort", "-f"), ("dir", "-C"), ("parent", "-P")):
        if opts.get(key):
            argv += [flag, opts[key]]
    if opts.get("owns"):
        argv += ["--owns", opts["owns"]]
    for flag in flags:
        if opts.get(flag):
            argv.append(flag)
    return argv


def dispatch(command, opts, args, store):
    if command == "swarm":
        from .swarm import command as swarm
        return swarm(store, args, opts)
    from . import views
    from .state import valid_name
    opts["terminal"] = opts.get("--terminal", False)
    if opts.get("-v"):
        opts["--verbose"] = True
    if command == "receipt":
        if not args or len(args) > 2:
            raise ValueError("receipt: needs NAME [UUID]")
        name = store.resolve(args[0])
        if opts.get("--ack") and opts.get("--discard"):
            raise ValueError("receipt --ack and --discard are mutually exclusive")
        if opts.get("--list") or len(args) == 1:
            if opts.get("--ack"):
                raise ValueError("receipt --ack needs UUID and explicit assistant evidence")
            if opts.get("--discard"):
                raise ValueError("receipt --discard needs UUID")
            data = store.receipts(name)
        elif opts.get("--discard"):
            data = store.discard_message(name, args[1])
        elif opts.get("--ack"):
            data = store.acknowledge_message(name, args[1], source=opts.get("source", "assistant"),
                                             text=opts.get("evidence", ""))
        else:
            data = store.receipt(name, args[1])
        print(json.dumps(data, ensure_ascii=False))
        return 0
    if command == "recovery":
        if len(args) != 1:
            raise ValueError("recovery: needs NAME")
        from .lifecycle import inspect_recovery
        report = inspect_recovery(store, store.resolve(args[0]))
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if command == "workspace":
        if len(args) != 2 or args[0] != "tidy":
            raise ValueError("workspace: needs 'tidy DIR [--dry-run]'")
        from .workspace import tidy
        dry = bool(opts.get("--dry-run"))
        for source, target in tidy(args[1], dry_run=dry):
            print(("would move " if dry else "moved ") + "%s -> %s" % (source, target))
        return 0
    if command == "revive":
        from .revive import command as revive
        return revive(store, args, opts)
    if command in ("top", "dashboard"):
        names = None
        if args or any(key in opts for key in ("--active", "--here", "state", "since")):
            from . import selection
            selection.select(store, args, opts)
            names = lambda: selection.select(store, args, opts)[0]
        if "interval" in opts:
            try:
                interval = float(opts["interval"])
            except ValueError:
                raise ValueError("top: --interval must be a positive number")
            if interval <= 0:
                raise ValueError("top: --interval must be a positive number")
        from .ux_tracking import top
        return top(store, opts, names)
    if command in ("list", "pending", "wait", "clean", "prune"):
        if command == "list":
            if len(args) > 1:
                raise ValueError("list: needs at most one limit")
            return views.task_list(store, integer(args[0] if args else None, "list: limit", 20))
        if command == "pending":
            return views.pending(store, opts.get("--strict", False))
        if command == "wait":
            poll = integer(opts.get("poll", os.environ.get("AGENT_WAIT_POLL", 5)), "wait: --poll", 5)
            from . import selection
            return views.wait(store, selection.expand(store, args), integer(opts.get("timeout", os.environ.get("AGENT_WAIT_TIMEOUT", 0)), "wait: --timeout"), max(0.1, poll), strict=bool(opts.get("--strict")), own=bool(opts.get("--own")))
        return views.clean(store, opts)
    if command == "status":
        from . import selection
        if selection.wants_selection(args, opts):
            return views.status_many(store, args, opts)
    if command in ("last", "result", "status", "log", "peek", "watch", "diff"):
        if len(args) > 1:
            raise ValueError(command + ": needs at most one NAME")
        name = store.resolve(args[0] if args else "")
        if command == "last":
            return views.last(store, name)
        if command in ("result", "diff"):
            from . import ux_tracking
            return getattr(ux_tracking, command)(store, name, opts)
        if command == "status":
            return views.status(store, name)
        if command == "log":
            if "-n" in opts:
                integer(opts["-n"], "log: -n")
            return views.log(store, name, opts)
        if "-n" in opts:
            integer(opts["-n"], command + ": -n")
        from . import logs
        return getattr(logs, command)(store, name, opts)
    if command in ("doctor", "provider-info"):
        from .diagnostics import doctor
        return doctor(store, opts, args, command == "provider-info")
    if command in ("models", "probe"):
        from .model_catalog import command as model_command
        return model_command(command, opts, args, store)
    from . import lifecycle
    if command == "stop":
        if opts.get("--all-mine"):
            if args:
                raise ValueError("stop: --all-mine cannot be combined with names")
            if not (os.environ.get("AGENT_PARENT") or os.environ.get("AGENT_ORCHESTRATOR_ID")):
                raise ValueError("stop: --all-mine requires AGENT_PARENT or AGENT_ORCHESTRATOR_ID; ownership is unknown")
            args = [name for name, meta, _ in store.scan() if views.mine(meta)]
        elif not args:
            raise ValueError("stop: needs NAME... or --all-mine")
        else:
            from . import selection
            args = selection.expand(store, args)
        for name in args:
            lifecycle.stop(store, name, os.environ.get("AGENT_STOP_BY", os.environ.get("AGENT_CONTROL_BY", "orchestrator")))
        return 0
    if command in ("send", "reply", "restart"):
        if command == "reply" and len(args) == 1 and not opts.get("prompt_file") and not opts.get("--flush"):
            ref, text = "", args[0]
        else:
            ref = args[0] if args else ""
            text = text_prompt(opts, args, 1)
        if command == "restart":
            if not ref:
                raise ValueError("restart needs NAME [TEXT]")
            if _detach_wanted(opts):
                from .state import atomic_write
                name = store.resolve(ref)
                argv = ["restart", name] + _detach_common_argv(opts)
                if opts.get("--fresh"):
                    argv.append("--fresh")
                if text:
                    prompt_file = store.path(name, ".fan.prompt")
                    atomic_write(prompt_file, text)
                    argv += ["--prompt-file", str(prompt_file)]
                if opts.get("--reviewed"):
                    argv.append("--reviewed")
                if opts.get("reviewed_report_sha"):
                    argv += ["--reviewed-report-sha", opts["reviewed_report_sha"]]
                return _launch_detached(store, name, argv, opts)
            return lifecycle.restart(store, ref, text, opts)
        if opts.get("--flush"):
            if text or len(args) != 1:
                raise ValueError("--flush needs only NAME")
        elif not text:
            raise ValueError("needs a message text")
        if opts.get("--interrupt"):
            opts["--now"] = True  # --now is the alias of --interrupt (C3)
        if (opts.get("--now") and opts.get("--if-running") and not opts.get("--flush")) or (
                opts.get("--queue") and (opts.get("--now") or opts.get("--if-running"))):
            raise ValueError("--now/--interrupt, --queue and --if-running are mutually exclusive")
        if "sequence" in opts:
            value = opts["sequence"]
            if not opts.get("--flush") or not opts.get("--now") or not re.fullmatch(r"[1-9][0-9]{0,15}", value):
                raise ValueError("--sequence needs a positive inbox number and --flush --now")
            opts["sequence"] = int(value)
        if _detach_wanted(opts) and ref:
            # A send to a running task returns at once in-process; only a settled/error task would
            # block here as its owner — spawn that owner detached instead (see usage note).
            name = store.resolve(ref)
            state = lifecycle.effective(store, name) if store.read(name) else ""
            if state not in ("running", "idle"):
                from .state import atomic_write
                flush = opts.get("--flush")
                explicit_now = bool(opts.get("--now") or opts.get("--interrupt"))
                selected = opts.get("sequence")
                argv = ["send", name]
                if flush:
                    argv.append("--flush")
                    if explicit_now:
                        argv.append("--now")
                    if selected:
                        argv += ["--sequence", str(selected)]
                else:
                    prompt_file = store.path(name, ".fan.prompt")
                    atomic_write(prompt_file, text)
                    argv += ["--prompt-file", str(prompt_file)]
                    if explicit_now:
                        argv.append("--now")
                    elif opts.get("--queue"):
                        argv.append("--queue")
                    elif opts.get("--if-running"):
                        argv.append("--if-running")
                    if opts.get("--pending-only"):
                        argv.append("--pending-only")
                    if opts.get("message_id"):
                        argv += ["--message-id", opts["message_id"]]
                argv += _detach_common_argv(opts)
                if opts.get("--reviewed"):
                    argv.append("--reviewed")
                if opts.get("reviewed_report_sha"):
                    argv += ["--reviewed-report-sha", opts["reviewed_report_sha"]]
                return _launch_detached(store, name, argv, opts)
        return lifecycle.send(store, ref, text, opts)
    if command in ("run", "ask", "test-api", "fan"):
        from .config import launch_options
        opts["ask"] = command == "ask"
        opts["terminal"] = opts.get("--terminal", False)
        if command == "fan":
            from .fan import fan
            if not args:
                raise ValueError("fan: supply quoted prompts to launch")
            opts = launch_options(opts)
            reservation = None
            name = opts.get("name")
            if not name:
                name, reservation = task_name(store, args[0])
            valid_name(name)
            try:
                return fan(store, name, args, opts)
            finally:
                if reservation:
                    reservation.unlink(missing_ok=True)
        if command == "test-api":
            if not opts.get("base_url") or not opts.get("goal"):
                raise ValueError("test-api: needs --base-url URL and --goal TEXT")
            prompt = ('Exercise the HTTP API at %s using real HTTP requests. Goal: %s. '
                      'Return only strict JSON {"base_url":"...","goal":"...","overall":"pass|fail|partial",'
                      '"endpoints":[{"method":"...","path":"...","assertion":"...","result":"pass|fail","reason":"..."}],'
                      '"summary":{"total":1,"passed":1,"failed":0}}. '
                      'Never invent a passed request. Do NOT run git commit. Do NOT modify any files unless the goal explicitly requires it.') % (opts["base_url"], opts["goal"])
        else:
            prompt = text_prompt(opts, args)
        if not prompt.strip():
            raise ValueError(command + ": needs a prompt; use TEXT, -p FILE or - for stdin")
        opts = launch_options(opts)
        reservation = None
        name = opts.get("name")
        if not name:
            name, reservation = task_name(store, prompt)
        valid_name(name)
        opts["name"] = name
        if _detach_wanted(opts):
            if opts.get("terminal") or opts.get("--terminal"):
                raise ValueError("run: --detach cannot combine with --terminal")
            from .state import atomic_write
            prompt_file = store.path(name, ".fan.prompt")
            atomic_write(prompt_file, prompt)
            argv = ["run", "-t", name]
            argv += _detach_common_argv(opts, flags=("--no-progress", "--no-terse", "--verbose", "--progress",
                                                     "--log", "--notify", "--strict-owns", "-v"))
            if opts.get("--isolate-runtime"):
                argv.append("--isolate-runtime")
            for key, flag in (("runtime_profile_root", "--runtime-profile-root"),
                              ("credential_env_keys", "--credential-env-keys"), ("hard_cost_cap", "--hard-cost-cap")):
                if opts.get(key):
                    argv += [flag, opts[key]]
            argv += ["--prompt-file", str(prompt_file)]
            try:
                return _launch_detached(store, name, argv, opts)
            finally:
                if reservation:
                    reservation.unlink(missing_ok=True)
        try:
            code = lifecycle.run(store, name, prompt, opts)
        finally:
            if reservation:
                reservation.unlink(missing_ok=True)
        if command == "test-api":
            store.update(name, kind="api-test", base_url=opts["base_url"])
            if opts.get("out"):
                from .logs import answer_text
                answer = answer_text(store, name)
                try:
                    body = json.loads(answer[answer.index("{"):answer.rindex("}") + 1])
                    answer = json.dumps(body, ensure_ascii=False, indent=2)
                except (ValueError, IndexError):
                    pass
                Path(opts["out"]).write_text(answer, encoding="utf-8")
        return code
    raise ValueError("unknown command: " + command)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    debug = False
    before_end = argv.index("--") if "--" in argv else len(argv)
    for index in range(before_end - 1, -1, -1):
        if argv[index] == "--debug":
            debug = True
            argv.pop(index)
    first = argv[0] if argv else "help"
    command = argv.pop(0) if first in COMMANDS or first in ("--help", "-h") else "run"
    if command in ("--help", "-h", "help"):
        usage(argv[0] if argv else "")
        return 0
    if any(arg in ("--help", "-h") for arg in argv[:argv.index("--") if "--" in argv else len(argv)]):
        usage(command)
        return 0
    if command == "ultra":
        command = "swarm"
    store = None
    opts, args = {}, []
    try:
        if first not in COMMANDS and not first.startswith("-") and not any(character.isspace() for character in first):
            import difflib
            suggestion = difflib.get_close_matches(first, COMMANDS, n=1, cutoff=0.8)
            if suggestion:
                raise ValueError("unknown command '%s'; did you mean '%s'? Use neoxider run -- '%s' for a literal prompt" % (first, suggestion[0], first))
        if command in ("gui", "openai-server"):
            from .services import launch_service
            return launch_service(command, argv)
        if command == "temp":
            from .state import Store
            from .temp_storage import command as temp_command
            return temp_command(Store(), argv)
        opts, args = parse(command, argv)
        if opts is None:
            return 0
        if command == "config":
            from .config import command as configure
            return configure(args)
        if command == "brief":
            if args:
                raise ValueError("brief: use --outcome TEXT and the contract flags; remove extra arguments")
            from .brief import build
            print(build(opts), end="")
            return 0
        if command == "completion":
            from .completion import complete
            return complete(opts, args)
        if command == "limits":
            from .limits import command as limits_command
            return limits_command(opts, args)
        if command in ("install", "update"):
            from .installer import command as install_command
            return install_command(command, opts, args)
        if command == "transcript":
            # Read-only: never builds a Store through paths that prune raw logs.
            from .transcript import command as transcript_command
            return transcript_command(opts, args)
        if command == "sessions":
            from .sessions import command as sessions_command
            return sessions_command(opts, args)
        if command == "handoff":
            from .state import Store
            from .handoff import command as handoff_command
            return handoff_command(Store(), opts, args)
        from .state import Store
        store = Store()
        return dispatch(command, opts, args, store)
    except (BrokenPipeError, KeyboardInterrupt):
        raise
    except Exception as error:
        if store:
            # A storage/receipt failure after this wrapper became owner must never
            # leave exit=0 or synthesize completion by treating owner death as success.
            ref = opts.get("name") or (args[0] if args and command in ("send", "reply", "restart") else "")
            meta = {}
            try:
                meta = store.read(ref) if ref else {}
                if meta.get("pid") == str(os.getpid()) and meta.get("state") == "running":
                    from .diagnostics import classify_failure
                    from dataclasses import asdict
                    failure = classify_failure(str(error), 1, source="wrapper")
                    store.update(ref, failure_json=json.dumps(asdict(failure)))
                    store.terminal_event(ref, state="error", exit=1, reason=failure.reason)
                    store.lifecycle_event(ref, "error", dict(failure=asdict(failure)))
            except (OSError, ValueError, RuntimeError):
                if ref and meta.get("pid") == str(os.getpid()):
                    store.update(ref, state="error", exit=1, event_pending=1,
                                 event_error="terminal capture failed; recovery inspection required")
        if command in ("send", "reply", "restart") and store:
            ref = "" if command == "reply" and len(args) == 1 and not opts.get("prompt_file") and not opts.get("--flush") else args[0] if args else ""
            try:
                name = store.resolve(ref)
                if store.read(name):
                    from activity import redact
                    fields = dict(last_send_error=redact(" ".join(str(error).split()))[:500])
                    if opts.get("message_id"):
                        fields["last_send_error_id"] = opts["message_id"]
                    store.update(name, **fields)
            except (ValueError, OSError):
                pass
        if debug:
            import traceback
            traceback.print_exc()
        else:
            message = " ".join(str(error).split()) or type(error).__name__
            from activity import redact
            message = redact(message)
            if isinstance(error, FileNotFoundError) and "CLI not found" in message:
                message += "; install that CLI or set AGENT_ENGINE_BIN to its executable"
            elif not any(hint in message.lower() for hint in (";", " use ", "fix ", "install ", "supply ", "remove ", "choose ", "add ", "must ")):
                message += "; use neoxider %s --help or --debug to diagnose" % command
            print("neoxider: " + message, file=sys.stderr)
        return 1
