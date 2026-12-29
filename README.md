<div align="center">

# neoxider-agents

![Task prompts flow through the orchestrator to parallel Codex, Claude Code, and Kimi Code workers, each returning a result.](docs/assets/cover-02-parallel.png)

**A tiny local control room for AI coding subagents.**

One Python core, native PowerShell/cmd/POSIX launchers, a zero-dependency web panel, and an OpenAI-compatible HTTP bridge —
across **Codex · Claude Code · Kimi Code · opencode · Gemini CLI**.

[![zero dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen)](#installation)
[![python stdlib only](https://img.shields.io/badge/python-stdlib%20only-blue)](#installation)
[![tests](https://img.shields.io/badge/tests-offline%20suites-success)](#development)
[![license MIT](https://img.shields.io/badge/license-MIT-lightgrey)](LICENSE)

</div>

## Integrated orchestration contracts (2026-10-15)

The typed [Python SDK](docs/ORCHESTRATOR_API.md) and CLI share the
[core lifecycle](docs/CORE_INTEGRATION.md): durable message UUIDs/receipts,
parent events and named callback replay, reviewed recovery, optional retained
Codex/OpenCode runtime profiles, and typed failure/cost/verification evidence.
The [Fleet GUI](docs/FLEET_UI.md) reads the same receipts and event journals.
The [native parity report](docs/NATIVE_PARITY_REPORT.md) is a historical snapshot.
The accepted source gate and its scoped live evidence are recorded in
[release verification](docs/RELEASE_VERIFICATION_20261015.md); this does not make
ordinary provider execution an OS-enforced sandbox.

Acceptance means durable queue/journal persistence; delivery means successful
invocation completion with a nonempty answer; acknowledgment requires explicit
assistant evidence. None proves semantic application. SDK `subscribe(callback)`
is ephemeral; `subscribe(callback, consumer="stable-parent")` persists event
progress only after callback success. Reconnect with the same parent/consumer,
then `attach(NAME)`. `wait_any(handles, timeout=30)` returns settled results;
an observation timeout leaves workers running.

```powershell
neoxider send TASK --message-id 12345678-1234-4234-8234-123456789abc "Follow-up"
neoxider receipt TASK --list --json
neoxider receipt TASK 12345678-1234-4234-8234-123456789abc --json
neoxider recovery TASK --json
neoxider restart TASK --reviewed --reviewed-report-sha SHA "Continue reviewed work"
```

Reviewed resume refuses stale/incomplete evidence, unknown message attempts and
unresolved external effects. Manual legacy restart/flush retains at-least-once
retry risks. `run --isolate-runtime` (SDK `isolate_runtime=True`) is optional for
Codex/OpenCode only; reuse the same profile on resume. Credentials require explicit
`--credential-env-keys` / `credential_env_keys`; no authentication file is copied.
A private unauthenticated profile is not evidence of a live provider route.

Completed SDK process resources are reaped immediately on exit; lingering settled
owned launchers are identity-checked and released within 300 seconds of observed
settlement. Retain the task/session/profile/results for resume; no keepalive prompts.
GUI-owned children are reaped on exit; visible terminal lifetime belongs to its host.
`owns` remains a declaration/diff contract. Public ordinary-provider enforcement is
false/fail closed. The rejected outside-AAP baseline and the accepted detached-helper
gate are distinct; helper acceptance does not enable ordinary-provider enforcement.
Hosted-chat injection and hard billing caps remain
unsupported. Provider exit zero is not tests/QA; estimates and reported usage are
not confirmed billing. Free OpenCode routes were rate limited in this effort
(historical); on 2026-10-14 OpenCode 1.18.27 SpaceBunny and Muse Spark 1.3
each completed one measured file task (see the native parity report) — that
exact case only, not all models or stable free quota. A fallback requires permission
from the current user/session; historical permission is not reusable authorization.
Do not label a catalogue, launch, fixture
or rate-limited call as live provider success.

---

## PowerShell quick start

Install Python 3.8+ from python.org with **Add Python to PATH**, clone this repository,
and install the command with `powershell -NoProfile -ExecutionPolicy Bypass -File .\bin\install.ps1`.
Open a new shell and use these three commands:

```powershell
neoxider ask "Explain this project in two sentences"
neoxider -t fix-readme "Fix the README typo and report the change"
neoxider result fix-readme --json
```

Run these from your project directory. No subcommand means `run`; `ask` prints only the final
answer and returns the task exit code. `run` stays in the foreground until the answer is ready,
printing one start line and a final-result block. Track that command as a background
job through your orchestrator's harness to receive completion notifications. From another
shell use `neoxider peek fix-readme`, `neoxider stop fix-readme` or `neoxider restart fix-readme`.
Without installing PATH, use `.\agent.ps1` or `.\bin\neoxider.cmd`.

No agent CLI yet, or an old one? `neoxider install devin` installs a CLI by its vendor's route (`--method npm`
where a package exists), and `neoxider update --all` updates every installed CLI the way it was installed: npm,
its own self-update command, or the vendor installer again. Each command is printed first; `--dry-run` only plans.
Engines: `codex`, `claude`, `kimi`, `opencode`, `gemini`, `devin` (through its ACP server), `junie` (through its
non-interactive CLI with `--output-format json-stream`; use `-m junie-lite`, GPT-6 Luna, when the account has no
licence), and
`glm`, the Z.ai GLM Coding Plan through Claude Code at Z.ai's endpoint (set `ZAI_API_KEY`; your own Claude Code
login and settings are untouched).

### Models, reasoning modes and a bounded availability check

```powershell
neoxider models -e opencode --provider opencode --json
neoxider models "muse ember" --provider openrouter
neoxider models --search "muse ember" -f max
neoxider models -m "openrouter/meta/muse-ember-1.1:free" --json
neoxider probe -m "openrouter/meta/muse-ember-1.1:free" -f xhigh -t muse-check --timeout 200 --json
neoxider probe -m "openrouter/meta/muse-ember-1.1:free" -f xhigh -t muse-standard --standard --json
```

`models` reads OpenCode’s verbose catalog or the v2 model API: IDs, reasoning/tool/image capabilities,
token limits, advertised input/output cost and model-specific variant names. It makes no
inference about remaining quota, availability or model quality. Empty variants mean
**unknown modes**. Other engines expose configured IDs and engine-wide effort hints. The GUI's run and bridge forms
use model-specific modes; generic provider hints are labelled `unverified`.

`probe` makes one explicit `Reply OK` call through the tracked harness in an empty
temporary working directory. Select an engine that advertises `probe: true` in
`models --json`: OpenCode, Codex, Claude, Kimi or GLM. The default engine is OpenCode.
It requires a model, preserves its alias resolution and requested effort, never substitutes
another model, and disables retries. Timeout defaults to 200 seconds (range 1–600).
The JSON result separates forwarded effort from effective effort, which stays unknown when
the provider does not report it. Status distinguishes `ok`, `limited`, `auth-error`,
`model-error`, `route-rejected`, `route-mismatch`, `timeout`, `silent`, `empty`,
`unexpected-answer` and `provider-error`.
Success verifies a chat response; it does not verify tool execution or remaining quota.
Use a fresh task name for each probe. The call may consume provider quota or credits;
catalogue discovery and normal GUI refresh never run a model probe automatically.
If OpenCode rejects the custom chat-only profile, `route-rejected` describes that route,
not the model's remaining quota. Separately select `--standard` to check ordinary OpenCode
in an empty workspace with tools available. The profile never changes automatically.
Use the modes returned by your current catalogue; the examples are not a permanent mode list.
For configured custom providers, preserve the exact `provider/model` ID. A doctor/catalogue
timeout leaves that diagnostic unknown; it does not disprove the selected route. A bounded
real tool task with independently checked output verifies that case; `/models` reachability
or a chat-only response does not prove file/tool execution. Preserve explicit native/CLI and
model choices; task-local route diagnostics do not authorize global configuration changes.

### Ultra / swarm mode

Use `/ultra <objective>` or `ultra: <objective>` in a harness with the
[neoxider-agents skill](SKILL.md). The coordinator can also activate ultra for
three or more independent pieces that each justify 15 minutes of worker effort,
or when the work requires independent review or verification across providers.

```powershell
neoxider swarm score
neoxider swarm map set reviewer codex/spark/medium
neoxider swarm plan "Review and verify the release changes"
neoxider swarm record release-review --role reviewer --verdict pass --gate review:pass
```

`swarm plan` previews role routes, local memory hints and a token/cost estimate.
The coordinator shows the plan before launching via `run` or `fan`, checks fresh
reviewer and verifier gates, and records the evidence. See [Swarm memory and routing](docs/SWARM.md).

### Improvement cycle

Use `/cycle <objective>` to audit a workflow, fix confirmed defects and rerun the original
scenarios after each change. Type `/cycle` to resume the active objective. The cycle works
locally or with an existing team and ends at verified acceptance or a documented blocker.
[Workflow](docs/modes/cycle.md) · [Client commands](commands/README.md)

### Defaults and files

| Setting | Default | Change it |
|---|---|---|
| Working directory | Current directory | `-C DIR` |
| Task name | Short prompt slug plus four random characters; collision checked | `-t NAME` |
| Engine/model/effort | Flags, then `AGENT_ENGINE` / `AGENT_MODEL` / `AGENT_EFFORT`, then config; otherwise installed-engine detection | `config set engine codex`, `config set model MODEL`, `config set effort low` |
| Project progress file | Off | `--progress` or `AGENT_PROGRESS=1` → `.neoxider_agents/progress/<task>.md`; `--no-progress` remains accepted |
| Auto-clean of settled bulky files | Off | `AGENT_AUTO_CLEAN_DAYS=N` or `config set auto_clean_days N` (0 = off) |
| [Managed Temp](docs/TEMP_STORAGE.md) | Daily sweep when scheduled | Inspect with `neoxider temp inspect`. Archive opted-in QA series after 24 hours and remove disposable buffers after 168 hours. CLI and local stdio MCP. |
| Local chat retention | 60 days | Storage → Delete local chats, or `config set chat_retention_days N` (0 = off) |

The GUI task list and CLI task-list commands check retention at most once an hour.
Expired settled chats and their local conversation files are removed from the Neoxider
task store. Active and queued tasks, tasks with pending messages, and history stored
by the provider are kept. Set `chat_retention_days` to `0` before opening the task
list if you want to keep local chats indefinitely.
| Max concurrently running tasks | Unlimited (0) | `AGENT_MAX_RUNNING=N` or `config set max_running N`; excess tasks wait as `state=queued` |
| Terminal output | One start line and one final block; `ask` is answer only | `-v` / `--verbose` streams output; `--no-terse` changes prompt concision |
| Raw provider logs | Ephemeral tail, at most 2 MiB per task, expires after 24 hours | `--log` / `AGENT_KEEP_LOGS=1` keeps full logs; `AGENT_LOG_MAX_BYTES` / `AGENT_LOG_TTL_HOURS` |
| Desktop notifications | Off | `--notify` / `AGENT_NOTIFY=1`, best effort |

The wrapper writes only the self-ignoring `.neoxider_agents/` folder in the working directory
(its `.gitignore` contains `*`): `progress/<task>.md` (only with `--progress`, which asks the
worker to maintain it), `scratch/<task>/` (terse runs), `handoff/`, `waves/<wave>/`,
`ledger/<task>/`. `--no-terse`/`-v` runs get no workspace note and no scratch folder.
`neoxider workspace tidy DIR [--dry-run]` moves legacy root `PROGRESS.*.md` files into
`progress/`. Provider work can still change the files the task requests.
All task state lives under `AGENT_CLI_LOGS` (default `~/.claude/agent-cli-logs`): `.meta`
(state/session/ownership), `.answer` (final answer), `.activity.jsonl` (compact redacted digest),
baseline/history/control sidecars, original prompt and `.inbox/` (durable messages). The `.log`
tail is optional diagnostic data: `peek`, `top`, `diff`, `result`, `last`, controls and `wait`
continue working after it is pruned. TTL pruning is lazy: it occurs on the next CLI or GUI
state read, without a background deletion daemon;
`clean` removes settled raw logs immediately. `--log` skips automatic TTL pruning until cleaned.
Snapshots (`.md`) summarize retained results; they do not preserve a second raw transcript.
The provider's own native sessions remain in its normal provider directories.

| State artifact (prefix = task name) | Purpose / retention |
|---|---|
| `.meta`, `.answer`, `.activity.jsonl` | Task state/session ID, clean final or partial answer, compact redacted activity; kept while listed |
| `.baseline.json`, `.baseline.files/` | Start status/hashes; by default a shared content-addressed blob store GC'd by mtime for every directory. Git-tree baselines (`HEAD` + temp-index `write-tree`, zero blob copies) are opt-in with `AGENT_GIT_TREE_BASELINE=1` |
| `.dialog.jsonl`, `.live.json` | Append-only dialog journal (survives raw-log trimming; the GUI chat reads it) and lock-free heartbeat sidecar (`last_activity`/partial tokens; `.meta` changes only on state transitions) |
| `.changes.json`, `.history.jsonl` | Frozen final deltas and allowlisted redacted send/stop/restart metadata; history excludes prompts |
| `.original.prompt`, `.prompt`, `.fan.prompt` | Original/resume/provider input, kept in state rather than provider argv |
| `.inbox/` | Ordered queued messages, including in-flight messages preserved for recovery |
| `.stop`, `.seen`, `.md` | Cancellation report, result-read marker and final-result Markdown summary |
| `.log` | Ephemeral raw tail by default; `--log` retains full output; `clean` removes settled raw logs |
| `.launcher.log` | Fan launcher output only with `--log`; default fan stdout is discarded; `clean` removes settled launcher logs |
| `.control`, lock/reservation/answer-spool files | Transient control, atomic publication and streaming transport; normally removed by the owner |

Baseline hashes cover binary/large files, with line counts unavailable beyond snapshot limits.
The manifest ignores VCS/dependency/cache/build directories (`.git`, `.hg`, `.svn`,
`node_modules`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`,
`.cache`, `dist`, `build`), `PROGRESS.*.md`, `.neoxider_agents`, `.agent*` and the configured state subtree.
Declared `--owns` scopes reported file paths. `clean --purge` also removes settled task state;
undelivered inboxes are protected unless `--all` / `--purge` is explicit.

Config lives in `%APPDATA%/neoxider-agents/config.json` on Windows or
`$XDG_CONFIG_HOME/neoxider-agents/config.json` or `~/.config/neoxider-agents/config.json` on POSIX.
`AGENT_CONFIG` selects a different config file. Config keys are `engine`, `model`, `effort`,
`auto_clean_days` and `max_running` (the last two also have `AGENT_AUTO_CLEAN_DAYS` /
`AGENT_MAX_RUNNING` env overrides); an explicit different engine skips that config's model/effort. Without an engine setting,
local detection prefers installed Claude and otherwise the first installed provider.
Use `neoxider config list`,
`neoxider config get engine`, and `neoxider config set engine codex`.
Install completions once with `neoxider completion powershell --install`
(`bash` and `zsh` are also supported).

Prompts can come from `neoxider -p prompt.txt`, `neoxider --prompt-file prompt.txt`, or
`Get-Content -Raw prompt.txt | neoxider -`. Provider prompts always travel through a file or
stdin, preserving Unicode and avoiding Windows' command-line length limit. Use a prompt file
or stdin for large inputs. Errors fit on one line with a fix; `--debug` exposes diagnostics.

```powershell
neoxider brief --outcome "Fix the parser; all parser tests pass" --owns "src/parser.py,tests/test_parser.py" --not-touch "providers/**" --return "Changed files and test evidence" | neoxider run -t parser -
neoxider top --once
neoxider status 'parser-*'      # several tasks in one table; also --active, --state failed, --since 2h, --here, --json, --strict
neoxider diff parser --stat
```

`top` (alias `dashboard`) shows your orchestrator's tasks; `--json` emits a snapshot.
`watch NAME` follows readable activity with a status footer. `diff NAME` compares file content
with the start baseline, including pre-existing dirty files; `--names` and `--stat` summarize it.
In a shared directory these are changes during the task's lifetime, not proof of authorship.
`--owns "glob,glob"` warns about running ownership overlaps; `--strict-owns` refuses them.
Observed shared-file changes also warn. Use disjoint ownership or isolated worktrees when
several agents may edit at once.

No daemon, database or dependency install. Python uses only the standard library; Windows
needs no Git Bash or WSL, and Linux/macOS launch through the POSIX shim.

By [NeoXider](https://github.com/NeoXider).

### Three ways to drive it

| Surface | Command | What it's for |
|---|---|---|
| 🖥️ **CLI** | `agent.sh run / fan / send / peek / stop / restart / status / doctor` | scripting, orchestration, CI |
| 🌐 **Web panel** | `agent.sh gui` → http://127.0.0.1:8765 | a project tree of subagents, chat with each one, launch new tasks, live limits |
| 🔌 **OpenAI API** | `agent.sh openai-server -e claude -m sonnet -p 8801` | point any OpenAI client / benchmark / phone app at your CLI subscription |

### Why it exists

Every mature multi-agent "manager" (claude-squad, Vibe Kanban, Uzi, Crystal, CliDeck,
agent-of-empires…) is built for *interactive* parallel development in git worktrees, with a
TUI/GUI on top of Node/Go/Rust tooling. None gives a clean **headless** contract — launch a
task, log it as one readable thread, reply/resume by name, read back machine-readable state —
that you can script against with zero dependencies and a rate-limit panel that adapts to
whichever provider you picked. That gap is what this fills.

---

## POSIX quick start

```sh
git clone https://github.com/NeoXider/neoxider-agents.git
cd neoxider-agents
./agent.sh doctor
./agent.sh run -t hello -C . "Say hello"
./agent.sh gui
```

**Free lane, no OpenRouter API key.** With OpenCode authenticated locally, its Zen free tier works through the same wrapper, and
`opencode/space-bunny-free` is a current free model (verified 2026-09-29) with no short alias — pass
the id verbatim, `opencode/` prefix included:

```bash
bash agent.sh run -e opencode -m opencode/space-bunny-free -t spot-check -C . \
  "Summarize what changed in the last commit"
bash agent.sh log -f spot-check          # watch it work, same as any other engine
```

An unknown `-m` is passed through to the CLI unchanged rather than rejected, so brand-new Zen ids
work the day they appear without touching any provider file. Free-tier liveness is uneven, so keep
a bounded timeout and read the log rather than assuming silence means failure. Measured
2026-10-14: one OpenCode 1.18.27 SpaceBunny and one Muse Spark 1.3 file task each completed —
that exact case only (see the native parity report), not stable free quota.

<a id="installation"></a>
<details>
<summary><b>Installation options & requirements</b></summary>

**No package manager, no dependencies to install.** There is no `requirements.txt`, no
`pip install`, no `npm install`, nothing to build.

**Option A — as a Claude Code plugin** (recommended if you use Claude Code):

```
/plugin marketplace add NeoXider/neoxider-agents
/plugin install neoxider-agents@neoxider-agents
```

That registers `SKILL.md` for you automatically — no manual file copying.

**Option B — plain git clone** (works regardless of which CLI(s) you use it from):

```bash
git clone https://github.com/NeoXider/neoxider-agents.git
cd neoxider-agents
```

Requirements (you already have these if you use any of the CLIs below):

- Python 3.8+, standard library only, for core, GUI and bridge
- A POSIX shell on Linux/macOS; native PowerShell 5.1/7 or cmd on Windows
- At least one of the wrapped CLIs: [Codex CLI](https://github.com/openai/codex),
  [Claude Code](https://github.com/anthropics/claude-code),
  [Kimi Code](https://github.com/MoonshotAI/kimi-code), opencode, or the Gemini CLI —
  install and log in to whichever you plan to use; `agent.sh doctor` reports what it can see.

Optional one-time setup: the [`neoxider`](bin/README.md) command, a one-word launcher usable
from bash or PowerShell. Bare `neoxider` prints usage (a bare invocation should be help, not a
side effect); `neoxider gui [port]` opens the panel; everything else passes straight through to
`agent.sh`.

</details>

---

## Native task controls

### Ограниченная проверка окружения

`doctor --json` и `provider-info ENGINE` имеют whole15s/perprovider10s deadlines
(env `AGENT_DOCTOR_TIMEOUT_SEC`, `AGENT_DOCTOR_PROVIDER_TIMEOUT_SEC`) плюс до0.4scleanup
наhelper. Resolution/localusage/network изолированы в ownedhiddenprocess trees.
Healthy engines сохраняются при зависании другого. Timeout/error не означает
«не установлен» или нулевую квоту: соответствующие данные остаются Unknown.
JSON inventory с exit0 не подтверждает рабочий model/tool route; проверяйте `state`
и выполняйте отдельную bounded tool-пробу. `--deep` остаётся opt-in и не вызывает
AIprovider за пределами прежнего diagnostic workflow.

| Action | Native task contract | neoxider contract |
|---|---|---|
| Start / resume | Tracked job completes with its answer | `run`, `reply` and `send` block; track the invocation in your harness |
| Follow-up | Deliver to the same worker | `send NAME TEXT` resumes immediately where supported. `--queue` waits for the turn boundary. |
| Interrupt | Completion reaches the launcher | `stop NAME` stops the tree and the owner prints `■ STOPPED`; owner and tracked `wait` exit 130 |
| Change direction | Keep the worker identity | `send NAME --now TEXT` interrupts and resumes inside the existing wrapper |
| Launcher cancelled | No abandoned worker | Job Object / process group kills descendants; recovery reports `launcher stopped` |
| Recover | Continue saved context | `restart NAME`, or `restart NAME --fresh` for a new session; `revive` for settled provider failures |
| Quick answer | Foreground answer with task exit code | `ask TEXT`; output contains only the final answer |
| Observe a wave | Activity and queued messages | `top [--once] [--json]`, `peek NAME`, `watch NAME` |
| Review changes | Compare with the task's starting tree | `diff NAME [--names or --stat]`; dirty trees and non-git directories supported |
| Review completion | Retained structured report | `result NAME [--json]`, including answer, files, duration, usage when known and control history |
| Hand a session to another agent | Ordered prompts, follow-ups and answers | `transcript NAME [-n N] [--role user] [--json] [--out FILE]`; `transcript --session ID` reads a Claude Code or Codex session |
| Find a session | Where something was discussed, or what ran lately | `sessions [QUERY] [-e neoxider\|claude\|codex\|all] [--since 30d] [--project TEXT] [--role user] [-n N] [--json]`; each row ends with its `transcript` command |

Command reference (native PowerShell/cmd: `neoxider`; POSIX: `./agent.sh`):

| Commands | Arguments / purpose |
|---|---|
| `run`, `ask` | `[task options] TEXT`, `-p FILE` / `--prompt-file FILE`, or `-` stdin; no subcommand also runs; ask prints only the final answer |
| `brief` | `--outcome TEXT --owns GLOBS --not-touch GLOBS --return TEXT [--context-file FILE]`; prints a contract for piping to `run -` |
| `fan` | `[task options] TEXT...`; launch a wave, then track `wait` |
| `send`, `reply`, `restart` | `NAME [TEXT or --prompt-file FILE]`; send/reply accept `--now`/`--flush`, restart accepts `--fresh` |
| `stop`, `peek`, `log` | `stop NAME...` / `--all-mine`; `peek NAME [-n N] [-f] [--raw]`; `log [NAME] [-f] [-n N] [-l]` |
| `last`, `status`, `list` | `[NAME]` for final answer/status; `list [LIMIT]` defaults to 20 |
| `top`, `dashboard`, `watch` | `top [--once] [--json]`; `watch NAME` follows digest and status |
| `diff`, `result` | `diff NAME [--stat or --names]`; `result NAME [--json]` returns structured completion |
| `pending`, `wait` | `pending [--strict]`; `wait [NAME...] [--timeout SEC] [--poll SEC] [--strict]` |
| `clean`, `prune` | `[--all] [--purge] [-n or --dry-run]`; `prune` aliases `clean` |
| `doctor`, `provider-info` | `doctor [--json or --deep]`; `provider-info ENGINE` prints one provider's diagnostic JSON |
| `test-api` | `--base-url URL --goal TEXT [--out FILE] [task options]` |
| `gui`, `openai-server` | `gui [PORT] [--localhost or --lan --token SECRET]`; `openai-server [start [--detach]] [-e ENGINE] [-m MODEL or -m ENGINE/MODEL ...] [-f EFFORT] [-p PORT or 0] [--api-key SECRET] [--check]`; `openai-server list`, `stop PORT or NAME or all`, `check -m ...` |
| `config`, `completion`, `help` | `config get KEY`, `config set KEY VALUE`, `config list`; `completion powershell or bash or zsh [--install]`; `help [COMMAND]` / `COMMAND --help` |

Task options: `-e ENGINE -m MODEL -f EFFORT -C DIR -t NAME -P PARENT`.
`-P` sets ownership. `--owns GLOBS` / `--strict-owns` guard declared ownership. Progress is
opt-in (`--progress`); legacy bare `-p` remains a compatibility flag when trailing or followed
by another option, while `-p FILE` reads a prompt. Ambiguous old `-p TEXT` gives a fix to use
`--progress TEXT`. `--no-progress` is accepted silently. `--no-terse` suppresses the terse directive;
`-v` / `--verbose` streams output, `--log` keeps full logs, and `--notify` enables optional
desktop notifications. `--terminal` explicitly permits a visible provider console.
Service `openai-server -p` sets its port (`-p 0` picks a free one). See [SKILL.md](SKILL.md) for examples.

### Python core and migration

Python 3.8+ and its standard library now implement the engine. PowerShell 5.1/7 and cmd
invoke it natively; Linux and macOS keep the thin POSIX `agent.sh` shim. Git Bash and WSL
are not Windows dependencies. Bash forks were expensive on Windows and failed under memory
pressure; its launcher could expose terminal windows, select the WSL stub, or leave provider
children alive. Python uses in-process polling/watchdogs, `CREATE_NO_WINDOW` and hidden
startup info, Windows Job Objects with `KILL_ON_JOB_CLOSE`, and POSIX process groups.
PowerShell carries arguments as UTF-8 JSON through stdin, preserving Cyrillic, embedded
quotes and newlines without storing tokens in a transport file.

The existing `AGENT_CLI_LOGS/<task>.meta`, `.log`, `.md` and `.inbox` layout remains readable
across engines. Keep the existing state directory to resume old sessions. Logs retain
`session id:` and `---------- output ----------`; exit 124/125/126 still identify deadline,
silence and provider failures. Exit 130 identifies explicit cancellation, including `wait` on
stopped tasks (`WAIT_DONE rc=130`); this deliberately replaces the Phase 1 wait exit 0. Watchdog termination
also publishes a STOPPED report with its reason while retaining those existing codes/states.
During this release the previous Bash implementation lives in `legacy/`: on POSIX use
`AGENT_LEGACY=1 ./agent.sh ...`; on PowerShell set `$env:AGENT_LEGACY='1'` and explicitly
invoke Git Bash on `agent.sh`. The native PowerShell/cmd entry always uses the Python core.
Do not replace files in a checkout whose legacy wrapper is currently running: deploy the
completed checkout after its launchers finish, or launch the new core from a separate checkout
pointed at the same state directory. Running legacy tasks keep their legacy process lifetime
until restarted by the new core.

---

## Working from another computer 🌍

This is the question everyone asks, so here is the honest answer up front. **The agent always
runs on the machine hosting the server, and every file it touches is a file on that machine.**

| What you want | Do this |
|---|---|
| An LLM endpoint for an app / benchmark / phone, backed by your CLI subscription | `agent.sh openai-server … --api-key SECRET` — the client sends messages, gets text back. It is chat-only by design: it answers, it does not edit code. |
| **Edit files that live on the server**, driven from another PC | `agent.sh gui 8765 --lan --token SECRET` — open `http://<host>:8765/?token=SECRET` on the other machine and launch tasks in the browser. |
| **Edit files that live on the other PC** | Install this repo *there* and run agents locally on it. No API can do this — an agent has no access to the caller's disk. |

Both servers refuse to be careless about it:

- **API bridge** (`openai-server`) binds `127.0.0.1` by default. LAN access is explicit via
  `--lan` and is refused without `--api-key SECRET` (or `$AGENT_OPENAI_KEY`); every caller must
  send the standard `Authorization: Bearer SECRET` header — any OpenAI client already does, it's
  just the `api_key` field. `/health` stays open for liveness probes; everything that can spend
  tokens returns 401 without the key. Codex/Gemini bridges remain loopback-only because their
  CLI restrictions still permit host reads.
- **Web panel** (`gui`) is loopback-only by default, because it *launches full-auto subagents in
  any directory a caller names* — an open LAN panel is remote code execution. `--lan` therefore
  **refuses to start** without `--token` (or `$AGENT_GUI_TOKEN`). The token is accepted as
  `?token=` once (then redirected to a clean URL and stored in an HttpOnly cookie), as an
  `X-Agent-Token` header, or from the cookie. When configured, it is required even on loopback,
  so a reverse proxy cannot bypass it; tokenless local POSTs enforce JSON and same-origin headers.
- **Over the actual internet:** technically just a port-forward, but neither server speaks TLS,
  so a bearer token would cross the network in clear text. Put it behind a VPN/overlay
  (Tailscale, WireGuard, ZeroTier) or an HTTPS reverse proxy (Caddy/nginx) that forwards to
  `127.0.0.1:<port>`, and keep the key/token on as a second lock.

---

## Features

- **Control a running agent.** `send` persists follow-ups and interrupts the turn where supported. `peek` shows readable activity,
  `stop` interrupts a task by name, and `restart` continues its saved session. `reply` is an
  alias for `send`.
- **One identity per task.** Metadata, final answers, redacted activity and durable messages
  outlive the bounded raw log. `--log` retains the complete diagnostic transcript.
- **Live state, not just logs.** `running` / `running (no output for Nm)` (alive but quiet) /
  `waiting` (the agent asked a question) / `done` / `error` / `stalled` (process died — e.g. the
  machine was turned off) / `stopped` (`⏹`, stopped by the orchestrator) / `limited` (provider
  limit/auth/model failure) / `silent` (no-output watchdog). The GUI shares the owner-liveness
  rule; the CLI additionally checks engine descendants for legacy quiet tasks (see [GUI notes](docs/GUI.md)).
- **Optional watchdogs.** Set `AGENT_SILENCE_SEC=600` to stop a step after 10 minutes without output
  and record `silent` exit 125. The default is `0` (off), so the GUI shows quiet live tasks as
  `running`. A wall-clock deadline per step (`AGENT_TIMEOUT_SEC`) is
  off by default so long, active turns run to the end; when set, expiry kills the whole process tree
  — including the native Windows grandchildren a plain `timeout` leaves orphaned — the log gets an
  explicit `!! TIMEOUT …` line and the task ends as `error` exit 124.
- **Durable checkpoints.** A markdown snapshot (`<name>.md`) after every step, plus the CLI's own
  resumable sessions: a task survives a reboot, and `agent.sh reply <name> "continue"` picks up
  where it left off. Each task also keeps its own `.neoxider_agents/progress/<task>.md` checklist
  only with `--progress` or `AGENT_PROGRESS=1`.
- **`fan` — parallel batches in one call.** `agent.sh fan -t audit -C dir "p1" "p2" "p3"` launches
  each prompt as its own background task (`audit-01`, `audit-02`, …) and returns immediately.
- **`doctor` — pre-flight before you fan out.** Which CLIs are installed, login state, and live
  rate-limit bars (window, % used, time to reset). Claude exposes no remaining-limit API, so it
  shows a clearly-labelled **local usage estimate** (5h and 7d, in+out and cache separately) from
  the CLI's own transcripts. `doctor --deep` goes further and makes an engine **actually execute a
  shell command** in a throwaway directory — the only check that catches a CLI that answers
  normally while every command it runs hangs forever.
- **Web GUI.** Project tree of subagents (activity + topic emoji), a full-dialog chat view
  (Claude-Code-style: every run/reply step in order, tool calls collapsed to one line and
  expandable, thinking blocks hidden by default, per-step and per-tool durations, basic markdown),
  a provider/model/**effort** picker with a cached refreshable limits panel, a folder browser,
  resizable panels, toasts with history, an optional "open in a real terminal" checkbox, an
  **API tab** that starts/stops bridges from the browser, and English/Russian (more via one
  dropped-in locale file).
- **Plugin providers.** A CLI provider — invocation, model/effort resolution, `doctor` info, GUI
  metadata — is one `providers/<name>/` directory. Adding one means creating that directory, with
  zero edits to `agent.sh`, `gui.py` or `gui.html`.
- **Model and effort are separate.** `-m <model> -f <effort>` (or two dropdowns), not baked into
  one alias string, for every provider that has an effort concept.
- **`test-api` mode.** `agent.sh test-api --base-url <url> --goal "<what to verify>"` points an
  agent at a local HTTP API and returns one strict JSON pass/fail report — the agent exercises it
  with real HTTP calls via its own shell/curl. The GUI's API tab wraps the same endpoint with a
  form, a results view, and ready-made curl / C# (Unity `UnityWebRequest`) snippets.

<details>
<summary><b>A real HTTP API, not just a GUI backend</b> — <code>/api/thread</code>, <code>/api/stream</code>, <code>/api/wait</code></summary>

`/api/thread?task=<name>` exposes the available raw log tail. `--log` retains the full
multi-turn transcript; with default retention old turns can be truncated or expire.
`/api/dialog` falls back to the retained final answer after raw pruning. Queue, activity,
failure reason and stop/send controls remain available.

- **`/api/stream?task=<name>`** — a Server-Sent Events (`text/event-stream`) endpoint that tails a
  task's `.log` in real time and pushes each new line as a `data: …` event, instead of making the
  client poll. It ends (an `event: done`, then closes) once the task leaves the live states
  (`running`/`idle`), or after a fixed idle timeout. Consumable from anything that can read an SSE
  or chunked HTTP stream — `EventSource` in JS, a line-buffered GET in curl/Python/C#.
- **`/api/wait?task=<name>&timeout=<sec>`** — a blocking-poll convenience: holds the response open
  (checking the task's state server-side every ~0.5 s) until the task leaves the live states or
  `timeout` seconds elapse (capped at 300), then returns one JSON object
  `{"name", "state", "model", "log"}`. Turns a kick-off call plus one wait into a synchronous
  round-trip for a test harness that doesn't want to hand-roll a polling loop.

</details>

<details>
<summary><b>Shared state, multiple installs, GUI port behaviour</b></summary>

All state (metadata, answer, digest, baseline, raw tail and inbox) lives under `AGENT_CLI_LOGS`
(`~/.claude/agent-cli-logs` by default) — shared on purpose, so one GUI shows every subagent no
matter which provider or which install launched it; concurrent writes to the same task are made
safe by a portable file lock. For strict isolation (two people on one machine, "personal" vs
"CI"), point installs at different directories: `export AGENT_CLI_LOGS="$HOME/.neoxider-ci-logs"`.

`gui.py` listens on a stable, documented port: an explicit CLI arg, else `$AGENT_GUI_PORT`, else
`8765` — so the URL stays bookmarkable across restarts. If the port is taken, the panel first
checks **who** holds it: its own running instance → it just opens the browser there; anything else
(8765 is popular — an unrelated WebSocket server squatting on it used to make `gui` claim success
while the tab failed with `invalid Connection header`) → it moves to the next free port and prints
the URL it actually bound in a banner you cannot miss.

</details>

<details>
<summary><b>Using this repo from other AI coding CLIs</b></summary>

The usage instructions are duplicated across the conventions different tools read automatically:
[`SKILL.md`](SKILL.md) (Agent Skills), [`AGENTS.md`](AGENTS.md) (Codex CLI and opencode natively;
Claude Code as secondary context), and [`GEMINI.md`](GEMINI.md) (Gemini CLI, which hasn't adopted
the shared `AGENTS.md` convention). Whichever CLI you're chatting with picks up the same baseline
with no extra setup.

The default [worker effort gate](SKILL.md#decide-whether-to-create-a-worker) reserves native
and CLI subagents for tasks estimated at 15 minutes or more of useful work per worker.
Shorter work stays local; explicit worker requests and required independent review are exceptions.

</details>

Start with the [agent workflow](SKILL.md). For CLI options, model aliases and environment
variables, use the [CLI reference](docs/CLI_REFERENCE.md). The [OpenCode launch guide](docs/OpenCodeModelRoute.md)
covers OpenRouter IDs and launcher syntax for PowerShell, cmd.exe and Bash.

---

## Control a running agent

```text
agent.sh send NAME [--interrupt|--now|--queue|--if-running] [-C dir] (TEXT | --prompt-file F)
agent.sh reply NAME [--interrupt|--now|--queue|--if-running] [-C dir] (TEXT | --prompt-file F)
agent.sh send --flush NAME [--now [--sequence N]]
agent.sh stop NAME... | --all-mine
agent.sh restart NAME [TEXT | --prompt-file F] [--fresh]
agent.sh peek NAME [-n N] [-f] [--raw]
agent.sh wait NAME... [--timeout SECONDS] [--poll SECONDS] [--strict] [--own]
agent.sh clean --space [--older-than 30d] [--kinds K,...] [--json] [--free]
```

`send` writes messages atomically to `AGENT_CLI_LOGS/NAME.inbox/`. For a live task the default
order is: **interrupt + resume** (codex, opencode, kimi, devin, and claude/glm by default —
prints `[agent.sh] resuming (#N)`), else **queue** for turn end (junie, gemini, or no session
id yet — prints `queued (#N) task=NAME delivers when the current turn ends`). Steering is
**off by default**: `AGENT_STEER=1` opts in for claude/glm only (prints `steered (#N)`).
A plain send never errors because of the engine. Flags: `--interrupt` forces interrupt + resume
(errors if impossible), `--now` is its alias, `--queue` forces turn-end delivery, `--if-running`
queues only into a running/idle task (returns 3, sending nothing, when settled).
`reply` is an alias and accepts `--prompt-file F`.

Provider capabilities live in `providers/<engine>/provider.json` and are exposed by the GUI as
`capabilities` (`gui.py: provider_capabilities()`): `supports_steer` (false for every engine by
default; claude and glm steer only when the task was launched with `AGENT_STEER=1` in the owner's
environment, and `send` steers only into a turn the owner marked with `steer_channel=1`),
`supports_interrupt` (false: junie, gemini; default true), `supports_resume` (default true).

Delivery is durable and at least once: a crash after provider execution but before inbox
acknowledgement can replay the batch. Inspect partial edits before recovery. The drain is bounded
by `AGENT_INBOX_MAX_TURNS` (default 32); reaching the limit leaves the task `waiting`, retains the
inbox and requires `send --flush NAME` to continue delivery.

```bash
bash agent.sh peek fix-readme -n 25 -f
bash agent.sh send fix-readme --queue "Add a regression test for the reported case"
bash agent.sh send fix-readme --now "Stop the current approach; inspect partial edits and use option B"
bash agent.sh stop fix-readme
bash agent.sh restart fix-readme "Keep the existing edits and finish the tests"
bash agent.sh wait fix-readme
```

Explicit `--interrupt`/`--now` requires an interruptible Python owner with a saved session; it
errors when that is impossible (a plain send queues instead). The owner stops the current
process tree and resumes the same session with the pending inbox and any batch interrupted by
this request. Once the message is durably enqueued and the interrupt requested, `send` reports
success — the receipt is the source of truth, so a slow owner confirmation is not a failure.
`send` to an `orphaned` task kills the orphan's provider tree first (never a second provider on
the same session); re-running an existing task name while its inbox has undelivered messages is
refused until they are delivered. Queued
`-m MODEL` and `-f EFFORT` apply on delivery, with or without `--now`. The latest explicit
value for each option in inbox order wins. An interruption can leave partial edits on disk.
Plain `stop` preserves the session ID, inbox, log and
any opt-in `.neoxider_agents/progress/<task>.md`; repeated stops are harmless. Stop uses process-tree termination and cannot
guarantee graceful native cancellation. `stop --all-mine` uses `AGENT_PARENT`, or
`AGENT_ORCHESTRATOR_ID` when parent ownership is absent; it refuses if no ownership is available.
Set ownership consistently when launching and controlling tasks. `restart` normally keeps the
same session; without text it asks the agent to inspect
`git status/diff` and continue unfinished work. `restart --fresh` starts a new session from the
stored original prompt, engine, model, effort and directory, retaining `previous_session` in meta.

`peek` shows recent commands and exit codes, file/tool activity, short assistant text, thinking
markers, errors, retries and turn usage where the stream provides them. It defaults to 25 entries;
`--raw` shows redacted source lines. Plain-text providers fall back to a labelled text tail.
`list` and `status` show the last activity and queued count. If a wrapper dies before delivery,
they and `pending` report `N undelivered message(s)`; use `send --flush NAME` or `restart NAME` to
recover them. `pending` also flags stopped tasks, and `wait` treats `stopped` as settled with
exit 130 and `WAIT_DONE rc=130`. `wait` is observe-only by default and never stops watched
tasks; `--own` registers the waiter so an owned wait interrupted by a tool timeout stops its
tree (never use `--own` in team-lead loops). `clean` protects an undelivered inbox unless
`--all` or `--purge` explicitly overrides it. `clean --space [--older-than 30d]
[--kinds baselines,raw_logs,activity,leftovers,journals] [--json]` only reports sizes by kind;
add `--free` to delete (never live tasks or undelivered inboxes; journals only when chosen).

Gemini resumes by the full UUID stored from its headless stream. Resume preflight failures preserve the task's previous state, exit
and answer and record `last_send_error` in meta. Options work before or after positionals;
`--` ends option parsing, unknown flags fail, and `<command> --help` starts no task.

When upgrading, let old launchers settle or stop them before switching to the complete new
installation, including its helpers. Do not replace an executing `agent.sh` in place. Wrappers
already running before the upgrade cannot auto-drain newly queued messages; their inbox remains
visible, and `send --flush NAME` delivers it after the old turn settles.

### Usage limits

Authoritative provider usage/rate-limit or quota evidence ends the task as
`state=limited` with exit 126 and the provider's message in `reason=`. Auth,
unavailable-model, OOM, TLS and network failures retain distinct `error` categories.
Every place a task result is read says so explicitly: the last output line of
`run`/`reply`/`restart`, of each `wait` per-task section, and of `last`/`result` for a limited
task is the canonical marker
`LIMIT_HIT task=<name> engine=<engine> model=<model> resets="<text>"`.
`resets` is parsed conservatively from the reason (`try again at <date/time>`,
`resets in <…>`, `retry after <…>`, `available again <…>`, else `resets=unknown`) and redacted.
`last`/`result` also print the STOPPED block for limited tasks, so an empty answer is never
silent; `status`/`list` show `resets="…"` next to the reason; `result --json` gains a `limit`
object (`{"hit": true, "resets": "…"}`) only for limited tasks. `wait` prints
`WAIT_DONE tasks=N rc=R ok=a limited=b failed=c` (`rc=0` still means "all settled", `rc=2`
timeout); `wait --strict` returns 3 when limited+failed > 0 and rc would otherwise be 0.
The tool NEVER silently switches engine/model: `reply`/`restart` on the same task retries the
same engine/model and hits the same limit until it resets. Warning: piping
`agent.sh run … | tail/head` hides `run`'s exit code in the pipeline — match on the printed
`LIMIT_HIT` line, or check `status NAME` / `${PIPESTATUS[0]}`.
The last limit each engine reported is remembered in `limits.json` (agent logs dir): `doctor` shows
`LIMITED ... resets <time>` while it is in force and a new `run`/`send` to that engine warns once
on stderr (it never blocks; a completed turn clears the note). A limit the provider already
reported wins over a racing stop, so the task still ends `limited`/126 with its terminal event.

`limits` reads what is left without spending a call (exit 0 available, 3 limited, 1 unknown):
`limits -e codex` from Codex's session logs; `limits -e claude` from the newest `rate_limit_event`
Claude Code printed into a Claude task's raw log (each window, `five_hour` / `seven_day`, with used
percent and reset, the source log and when it was seen; a reading whose windows have all reset since
is reported `stale`); any other engine, OpenCode included, keeps no usage windows locally, so it shows
only the last refusal recorded in `limits.json`. A bare `limits` lists codex, claude and opencode. See
[usage checks](docs/CLI_REFERENCE.md#check-how-much-usage-a-provider-has-left).

---

## Memory per agent: shared servers and lean workers

Every task used to own a whole provider process tree: an `opencode run` client, a `codex exec`, a Kimi or Devin ACP
adapter plus server, a Claude Code process, or a Junie JVM. OpenCode tasks now use the shared OpenCode service by
default. The other switches are opt-in. Measured numbers are in [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

| Switch | Engine | What changes |
|---|---|---|
| `AGENT_OPENCODE_TRANSPORT` (default `server`; `client` opts out) | OpenCode | The task owner talks to the OpenCode background service over HTTP (session, environment, events, prompt, permission replies, interrupt) instead of spawning an `opencode run` client per task. The agent loop, tools, permissions, skills and MCP servers are the same; they already ran in that service. Chat-only turns, `AGENT_OPENCODE_STANDALONE=1` and isolated runtime profiles always use the per-task client. A service that does not answer, or whose `/api/info` version is outside the supported 2.4.x, also gets the per-task client for that turn, and the task log gets one `[server-transport]` line saying why. `stop` interrupts the session on the service; with the per-task client, the session kept running after `stop`. Variables whose names contain TOKEN, KEY, SECRET, PASSWORD, PASSWD, CREDENTIAL(S), COOKIE, PRIVATE, AUTH or PAT as a word (`GH_TOKEN`, `OPENAI_API_KEY`, `SERVICE_AUTH`) are not uploaded as session variables, so worker shells see the service's own values for them; `AGENT_OPENCODE_SERVER_ENV_PASS=GH_TOKEN,NPM_TOKEN` hands named ones over anyway. Names without such a word (`DATABASE_URL` with a password inside) still go up. The `small_model` pin the per-task client gets is inert on the service: OpenCode 2.4/2.5 configs have no small model and sessions carry their own model. `AGENT_OPENCODE_SERVER_URL` / `AGENT_OPENCODE_SERVER_PASSWORD` point at another `opencode serve`; a plain-http server that is not on this machine is refused unless `AGENT_OPENCODE_SERVER_INSECURE=1`. `AGENT_OPENCODE_SERVER_CONNECT_SEC` (15) bounds the health check. |
| `AGENT_CODEX_TRANSPORT=server` | Codex | Turns run as threads of one shared `codex app-server` (loopback WebSocket, capability token). The first owner starts it and records it in `~/.claude/neoxider-codex-app-server/*.json` (owner-only file); `python -m neoxider_agents.codex_server status\|start\|stop` manages it. Each thread disables the MCP servers, plugins and notify hook of `config.toml`, as `--ignore-user-config` does (`AGENT_CODEX_USER_CONFIG=1` keeps them), and gets the `AGENT_CODEX_MCP` servers and the task variables. `AGENT_CODEX_SERVER_URL` / `AGENT_CODEX_SERVER_TOKEN` use an existing server; `AGENT_CODEX_SERVER_AUTOSTART=0` disables the start. |
| `AGENT_KIMI_TRANSPORT`, `AGENT_DEVIN_TRANSPORT` = `server` or `inprocess` | Kimi, Devin | `server` shares one `<engine> acp` per (engine, model, flags) through a local host (`neoxider_agents/acp_host.py`; discovery in `<logs>/acp-hosts`; idle exit after `AGENT_ACP_HOST_IDLE_SEC`, default 300; finished sessions are closed unless `AGENT_ACP_HOST_KEEP_SESSIONS=1`). `inprocess` keeps one ACP server per task but drops the per-task Python adapter. One owner that falls `AGENT_ACP_HOST_PEER_BUFFER_MB` (16) behind, or receives a single message larger than that, is disconnected. Tools of a shared server do not see the per-task `AGENT_TASK` / `AGENT_PARENT`, and `stop` sends `session/cancel` instead of killing a process tree. |
| `AGENT_CLAUDE_LEAN=1` | Claude Code | Only MCP servers change. A lean worker starts the MCP servers named in `AGENT_CLAUDE_LEAN_MCP` (for example `unityMCP,playwright`; default none), copied from your own Claude config for the task directory (local, then project `.mcp.json`, then user scope). They go into a private `--strict-mcp-config` file; an unknown name fails before the task starts and lists the configured servers. `AGENT_CLAUDE_MCP_CONFIG` gives a ready file instead. Settings of every scope, permissions, hooks, plugins and skills stay as they are; MCP servers that come from plugins are not started unless the file names them. `AGENT_CLAUDE_SETTING_SOURCES` restricts setting sources only when you set it. |
| `AGENT_JUNIE_LEAN=1` | Junie | Caps the JVM (`-XX:+UseSerialGC -Xmx512m -XX:MaxMetaspaceSize=256m`; `AGENT_JUNIE_JVM_OPTS` replaces the preset). Reuses `junie list-models` for a day (`AGENT_JUNIE_MODELS_TTL_SEC`) instead of starting a second JVM before every turn. MCP servers are untouched. |
| `AGENT_JUNIE_LEAN_MCP` = `none` or names | Junie | `none` starts no MCP server from Junie's default locations. A list of names keeps only those servers, taken from `~/.junie/mcp/mcp.json` and the project's `.junie/mcp/mcp.json` into a private generated location. An unknown name fails before the task starts. |

Shared servers (the Codex app-server and the ACP hosts) are started outside the starting owner's Windows job and
recorded in `~/.claude/neoxider-shared-servers`, so a forced stop of that owner does not kill a server other tasks
use. If the owner runs inside a job that forbids breakaway (some IDE and agent shells do), no shared server is
started from it, and the turn uses the per-task path with a log line. In that case, start the server once from a
normal terminal, for example with `python -m neoxider_agents.codex_server start`, or set
`AGENT_SHARED_SERVER_IN_JOB=1`: the server is then started inside that enclosing job and lives as long as it, which
is refused when the owner has already joined its own kill-on-close lifetime job (the server would die with the
owner).

---

## OpenAI-compatible bridge (`openai-server`)

```bash
agent.sh openai-server -e claude -m sonnet -f low -p 8801 --api-key "$(openssl rand -hex 16)"
# then: base_url = http://127.0.0.1:8801/v1 , api_key = <that secret>

# several models, parallel conversations, in ONE background process on a free port:
agent.sh openai-server start --detach -m codex/6-luna -m codex/6-sol -m claude/sonnet -p 0 --check
agent.sh openai-server list                 # running bridges, health, sessions, queue
agent.sh openai-server stop 8801            # or: stop NAME (--name at start) | stop all
```

A standalone, zero-dependency HTTP server exposing `POST /v1/chat/completions` (plus
`GET /health`, `GET /v1/models`, `GET /v1/sessions`, `GET /`, `POST /reset`) backed by CLI
subagents. Point any OpenAI-compatible client at it and it drives your CLI subscription as the
"model" — no separate provider API key needed.

> ⚠️ **It is a wire-compatible shim, not a low-latency native LLM backend.** Read the trade-offs
> below before pointing production-ish things at it.

**At a glance**

| | |
|---|---|
| Routing | one process serves one or many `engine/model` routes; the request's `model` field picks one (`codex/6-luna`, its label, or a unique alias) |
| Reasoning effort | the request's `reasoning_effort` (default: `-f`) maps to the engine's effort flag, is part of the conversation's identity, and is reported back in `neoxider.reasoning_effort` |
| Session model | a pool of **independent conversations**; each one resumes its OWN CLI session via `agent.sh reply` when `messages` is an exact extension of it; anything else gets a new session |
| Concurrency | independent conversations run in parallel (`--max-concurrency`, `--engine-limit`, bounded queue); one conversation stays strictly sequential |
| Errors | OpenAI-style JSON with a real status: 401/403/402/404/429 (+`Retry-After`)/400/502/503/504, provider text included, `retryable` hint |
| Operations | `start --detach`, `list`, `stop PORT\|NAME\|all` (whole process tree), `-p 0`, `--check`, `check` |
| Streaming | real token deltas on `claude`; word-sized replay of the finished answer elsewhere |
| Tool calling | emulated via prompting, parsing every call spelling real models emit |
| Auth | `--api-key` / `$AGENT_OPENAI_KEY` → `Authorization: Bearer …`; open if unset |
| Lockdown | every engine but `gemini` runs with real CLI flags that remove shell/file/MCP access |
| `usage` | estimated (~4 chars/token), flagged `"neoxider_estimated": true` |

<details>
<summary><b>Session continuation, reset, and idle expiry</b></summary>

The bridge remembers every conversation separately: its exact `messages` array, its own CLI
task (task name, `.log`/`.meta`, the provider's session id) and its own scratch working directory
(`Temp/neoxider-openai-bridge/session-<port>-<id>`). When a new call's `messages` is a known
conversation's array **plus** one or more messages appended at the end (a deterministic prefix
check, not a model guessing), only the new tail goes to *that* conversation's CLI session via
`agent.sh reply`, instead of re-serializing the whole growing history into a brand-new
`agent.sh run`. That saves the resend cost and lets the provider's own prompt caching actually
apply. A new or different conversation never overwrites, resumes or evicts another one's entry:
interleaved calls `A1, B1, A2, B2, A3` continue A and B in their own sessions (covered by an offline
test, and verified live on `codex/6-luna`: two concurrent first turns, then each second turn was a
`[reply]` on its own task with its own codex session id and recalled only its own codeword).

API-вызовы отключают инструкции вести `.neoxider_agents/progress/<task>.md` как при запуске, так и при
продолжении: текстовый endpoint не должен просить модель менять файлы. Служебные `.log`,
`.meta` и `.md` самого wrapper сохраняются. Повторное использование сессии само по себе
не доказывает попадание в кеш: это проверяется по данным провайдера, а `usage` этого API
остаётся оценкой.

Служебные поля одной фазы (`run`, выбор модели, завершение) записываются одним атомарным
обновлением metadata. Это сокращает запуск вспомогательных процессов на Windows и позволяет
панели прочитать согласованные `state`, `exit` и `reason`. Конкурентные одиночные и групповые
записи используют общую блокировку; новое состояние публикуется только после подготовки всей
группы. Многострочные значения и повторяющиеся ключи отклоняются до записи.

Any mismatch — edited/rolled-back history, a genuinely different conversation, the first call, or
a previous session that ended `error`/`stalled` — falls back safely to a fresh run with the full
history; it never resumes onto a session that might disagree with the caller. Continuation is
the per-provider capability `supports_resume` (default true; see the capability table above).
opencode resumes the recorded session with `-s`
and preserves the selected model and effort via `-m` and `--variant`.
Verified live: Claude's task log showed one `[run]`
block followed by a `[reply]` block containing only the new tail, the task count stayed at 1
across 4 sequential calls, and an unrelated conversation sent next correctly started a new session.

**Parallel conversations, sequential turns.** Independent conversations run concurrently, up to
`--max-concurrency` CLI turns at once (default 8; `0` = unlimited; `1` restores the historic
one-at-a-time bridge) and optional per-engine caps (`--engine-limit claude=1`, repeatable). Extra
requests wait in a bounded queue (`--max-queue`, default 64) for at most `--queue-timeout` seconds
(default 300) and then get `503 bridge_busy` with `Retry-After`. Two requests for the SAME
conversation never overlap: the second waits for the first (a per-conversation lock) and, if its
history is no longer an exact extension afterwards, gets its own new session. Every CLI turn gets a
unique task name, so the core's task files and locks never collide.

**`POST /reset`** forgets every remembered conversation (body `{"model": "codex/6-luna"}` limits it
to one route): their tasks are dropped and their scratch dirs wiped unless `--dir` pinned a real
project. **Eviction** happens by idle TTL (`--session-ttl`, default 600 s), the capacity bound
(`--max-sessions`, default 16), or memory pressure (`--min-free-memory-mb`, default 2048 MiB;
`0` disables). Before CLI turns and on each 30-second reaper tick, low memory evicts the least
recently used IDLE sessions one at a time until headroom recovers. Busy sessions and the current
conversation are protected. Windows uses the smaller of available physical memory and available
commit; Linux reads `MemAvailable`; macOS uses psutil if installed, otherwise skips. No dependency
is required. An unknown probe skips memory eviction. If no idle session can be evicted, requests
continue with a warning at most once per minute. Explicit TTL/capacity settings still work;
each eviction is logged. `GET /health` lists the conversations — id, route,
turns, idle seconds, never message content — plus `session_count`, `queue_depth`, per-model
readiness and the historic `session_active`/`session_turns`/`session_idle_seconds`/
`session_ttl_seconds`, plus `memory_free_mb` (null when unknown) and `min_free_memory_mb`.
`GET /v1/sessions` (behind the API key) adds each conversation's task name
and provider session id.

</details>

<details>
<summary><b>Latency and streaming</b></summary>

**First-token latency depends on the engine.** On `claude` the bridge keeps ONE persistent
`claude -p` process (stream-json), so the ~7–11 s agent-environment boot is paid once and each
turn afterwards costs only inference (~3.5 s measured on Opus), keeping the provider prompt cache
warm across turns (`CLAUDE_NO_NATIVE=1` opts out). The other engines spawn a fresh CLI subprocess
per completion; both process startup and wrapper bookkeeping add latency before the response.
For Codex, `stream: true` replays the completed answer as SSE; it does not expose live model tokens.

**`stream: true` is REAL token streaming on `claude`:** the CLI runs with `--output-format
stream-json --include-partial-messages` piped through `stream_text_filter.py`, so the task log
grows while the model generates; the bridge tails it and forwards each new piece as an SSE
`delta.content` chunk. Tool calls in the canonical fenced `{"tool_calls":[...]}` format become
native `delta.tool_calls` chunks **as each call's JSON object closes** — a 100-call build turn
streams its calls one by one instead of dumping them at the end (verified: ~0.2 s spacing on
haiku). Safety valves: the first ~350 chars are held back so a provider limit banner can still
become an HTTP 429 (impossible once SSE headers are out); a full end-of-turn parse reconciles any
spelling the incremental scanner missed; invisible retries are only allowed while nothing has
reached the client. `--no-live-stream` is the emergency switch back to the legacy behaviour, which
non-live engines use anyway: the finished answer replayed as word-sized chunks ending in
`data: [DONE]`. The connection is explicitly closed after `[DONE]` so plain HTTP clients that
don't know that sentinel don't hang.

</details>

<details>
<summary><b>Tool calling (emulated) — every spelling it accepts</b></summary>

When a request includes an OpenAI `tools` array, the bridge instructs the agent (in the prompt) to
answer with either prose or a tool call, then parses the call into a real `tool_calls` response.
It accepts every spelling seen from real models:

- a fenced or bare JSON `{"tool_calls":[...]}` block (plus the wrapper aliases models substitute:
  `actions`, `calls`, `function_calls`, `commands`, `requests`);
- **one fenced JSON block per call** shaped like an OpenAI tool-call object (Sonnet 5's habit),
  or the flat `{"name":…, "arguments":{…}}` / `{"tool":…}` / `{"name":…, "parameters":{…}}` forms
  — only KNOWN tool names are consumed, so a plain JSON answer survives as content;
- a fenced JSON **array** of call objects (Opus 4.8) or of bare argument objects (Fable 5), and
  JSONL one call per line;
- literal call lines: `name(arg=value, …)`, `name({"arg": "value"})` with one positional JSON
  object (gpt-5.5's SDK-style habit), or `name("scalar")` mapped onto a one-parameter schema;
- the **nameless** spelling — the whole message is bare JSON argument objects, one per line, whose
  keys fit exactly one tool (spark's habit in single-tool scenarios).

Each of these, before it was supported, silently zeroed whole live benchmark groups. A malformed
element inside an array is salvaged object-by-object rather than dropping every good call with it.

**Echo protection:** after a tool-result round-trip models tend to restate the calls they already
made, in exactly the `name({…})` style the rendered history shows them. A call-syntax line that
exactly repeats an already-executed call (same name, same canonical arguments) is treated as
summary prose, not re-executed — fenced `{"tool_calls":[...]}` stays exempt as a deliberate format.
The prompt also warns that *describing* an action in prose does nothing. The instructions are
re-sent on every call that includes `tools`, including continuations — a deliberate
simplicity/robustness choice over tracking whether the schema already "stuck".

</details>

<details>
<summary><b>The chat-only lockdown (why an exposed bridge is not a shell)</b></summary>

Every subprocess the bridge launches gets `AGENT_CHAT_ONLY=1`, which the provider scripts turn
into **real CLI-level restrictions**, not a prompt request:

| Engine | What chat-only actually does |
|---|---|
| `codex` | `--sandbox read-only --ignore-user-config` — blocks writes and user MCP config, but still permits host reads; therefore Codex bridges are loopback-only |
| `claude` | `--strict-mcp-config --tools ""` — no MCP or native tools |
| `kimi` | an explicit `tools: []` agent profile |
| `opencode` | an agent profile whose tool map is `{"*": false}` (`providers/opencode/chat-only.json`, via `OPENCODE_CONFIG` + `--agent neoxider-chat-only`) — disables built-ins **and** MCP tools |
| `gemini` | `--approval-mode plan` instead of `--yolo` — no writes/exec, but read tools remain; therefore Gemini bridges are loopback-only |

This mode ignores `AGENT_CODEX_SANDBOX` and `AGENT_CLAUDE_PERMISSION` on purpose: the HTTP endpoint
turns arbitrary callers into CLI invocations, so environment overrides must never grant it write,
shell, or permission-bypass access. The restrictions apply **only** to bridge subprocesses — a
normal `agent.sh run` keeps full access for real coding work.

Why it matters: without it a model can reach for a REAL tool (an actual Unity Editor via
`unityMCP`) instead of answering in the expected `tool_calls` format — silently mutating live state
outside the calling application's control. Verified live: `-c mcp_servers={}` on the codex command
line did NOT stop a real `unityMCP.manage_tools` call from succeeding against a live Unity Editor,
but `--ignore-user-config` does.

`opencode` used to be the hole here, and it was a big one (fixed in 0.2.0): the bridge's
default `opencode serve` path had `bash`, `write`, `edit`, `webfetch` plus 40 live `unityMCP`
tools, and a plain "create notes.txt" request really created the file — in the repository's own
checkout, because that path also ignored the working directory. Since the server path does not
honour a chat-only agent (measured on opencode 1.18.16: identical profile answers `NONE` through
`opencode run --agent`, but still lists every tool over HTTP), `opencode` now goes through the CLI
path by default. `AGENT_OPENCODE_NATIVE_UNSAFE=1` opts back into the faster native path, with a
loud banner, for a loopback-only bridge.

The prompt was also reframed to avoid "You are acting as X, NOT as an autonomous agent"
identity-override phrasing — Claude Code's own prompt-injection defenses refused that framing live.
The current wording (`BASE_INSTRUCTIONS` in `openai_server.py`) states the restriction as plain
fact, which it genuinely is.

</details>

<details>
<summary><b>Routing several models, operations, and the stream watchdog</b></summary>

**Routes.** `-e X -m Y` (one model) is the historic single-route bridge: every request is served by
that route whatever its `model` says. Repeat `-m ENGINE/MODEL[@EFFORT]` (or pass
`--models a,b,c`) to serve several routes from one process; bare `-m` values use `-e` (default
`codex`). The request's `model` selects a route by id (`codex/6-luna`), by label
(`codex/GPT-6 Luna`) or by a unique bare alias (`6-luna`); the first route is the default.
`@EFFORT` is split off only when it is one of that provider's efforts (`claude/sonnet@low`). An
OpenCode Zen id keeps its provider segment (`opencode/space-bunny-free` runs `opencode run -m
opencode/space-bunny-free`), while bundled aliases stay aliases (`opencode/muse`).

**Reasoning effort per request.** The OpenAI field `reasoning_effort`
(`none|minimal|low|medium|high|xhigh|max`; `reasoning: {"effort": …}` and a model id suffix such as
`codex/6-luna@high` work too) sets the effort for that conversation; without it the route's
configured `-f`/`@EFFORT` applies (or the provider's own default, e.g. codex `medium`). It is mapped
to the engine's effort flag (`-f` → codex `model_reasoning_effort`, claude `--effort`, opencode
`--variant`). A level the engine does not advertise in `provider.json` is clamped to the nearest one
it does (codex advertises `medium`/`high`, so `xhigh` runs as `high`); engines without an effort
setting (`kimi`, `gemini`) ignore it. The effort is part of a conversation's identity: a request
with another effort runs on the route variant `codex/6-luna@high` and never resumes a session
started with a different effort. Every response proves what ran: `model` is the label with the
effort (`codex/GPT-6 Luna (high)`), `neoxider_route` the variant id, and a `neoxider` object carries
`reasoning_effort` (applied), `reasoning_effort_requested`, `_source` (request/model/default),
`_supported`, `_clamped`, a note and the session id (in streaming: on the final chunk). `/health`
lists the variants with `variant_of`, `applied_effort` and `effort_supported`.

**Strictness (decided).** A multi-route bridge is strict by default: an unknown `model` is
`404 model_not_found` listing the available ids, never a silent substitution that would corrupt a
model comparison. A single-route bridge stays lenient like before (the default serves any `model`).
`--strict-models` / `--no-strict-models` override either default. `--allow-any` additionally
creates a route on demand for any `ENGINE/MODEL` of a known engine (validated, at most 32; refused
on non-loopback binds). Responses carry the route's real label in `model` and its id in
`neoxider_route`; `GET /v1/models` lists every route with `label`, `default` and live `state`.

**Operations.**

| Command | What it does |
|---|---|
| `openai-server [start] …` | foreground server, as before (`start` is optional) |
| `openai-server start --detach … [--name N] [--json]` | background server; output goes to `~/.claude/agent-cli-logs/bridges/bridge-<port>.log`, the registry entry records pid, creation stamp, port, models and log; prints the URL |
| `-p 0` | bind a free port and print it (`port=…` in the banner, `port` in `--json`) |
| `--check` / `--probe` | after binding, send one tiny completion per route and print `ok` or the mapped error; `/health` shows each route's state (`probing` → `ok`/`error`) |
| `openai-server check -m … [--json]` | the same probes without a server; exit 0 only when every route answered |
| `openai-server list [--json]` | registered bridges with live `/health`: status, sessions, active turns, queue, uptime, models; dead entries are pruned |
| `openai-server stop PORT\|NAME\|all [--force] [--wait S]` | identity-checked (`/health` instance id or the recorded process creation stamp) graceful stop via a loopback-only `POST /admin/shutdown`, then the whole process tree is killed if it is still alive (Windows and POSIX); the registry entry is removed |

All of these go through every launcher (`agent.sh`, `agent.ps1`, `agent.cmd`, `agent.py`) exactly like
`openai-server` itself. A foreground bridge whose launcher is interrupted (Ctrl-C) now takes its
server and CLI children down with it instead of leaving an orphaned tree.

**Stream watchdog and cancellation.** `--stall-timeout N` (default 180 s, `0` = off) is handed to the
core's no-output watchdog (`AGENT_SILENCE_SEC`) for every bridge turn, with a bridge-side backstop
30 s later and the same rule on the native Claude path: a provider that prints nothing for N
seconds — the known "stream hangs with the process alive and ~0 CPU" quirk — has its CLI process
tree stopped and the request gets `504 provider_stalled`. A client that disconnects mid-turn cancels
that turn's CLI tree (the socket is polled while the turn runs; a failed SSE write does the same),
and its conversation will not resume past the unacknowledged turn. Request bodies are capped by
`--max-request-mb` (default 64 → `413`). Shutdown (Ctrl-C, SIGTERM, SIGBREAK, `stop`) closes every
session and kills every registered provider tree.

</details>

<details>
<summary><b>Reliability: errors, retries, 429s, clean output</b></summary>

**Provider failures become OpenAI-style errors with a meaningful status**, never a bare 500 after a
silent retry:

```json
{"error": {"message": "opencode: OpenCode's free tier can only be used from within OpenCode. … (provider HTTP 403, FreeTierError)",
           "type": "permission_error", "code": "provider_forbidden", "param": null,
           "retryable": false, "incident_id": "2809014e4139"}}
```

| Status | `code` | When | `retryable` |
|---|---|---|---|
| 401 | `provider_auth_failed` | not logged in, invalid key, expired token | no |
| 403 | `provider_forbidden` | refused by the provider: permission, region, OpenCode free tier outside OpenCode | no |
| 402 | `provider_billing` | payment required, insufficient credits | no |
| 429 | `rate_limit_exceeded` | rate/usage limit (`state=limited`, a limit banner); `Retry-After` when the provider says when | yes |
| 404 | `model_not_found` | the provider does not know the model, or no route serves the request's `model` | no |
| 400 | `provider_bad_request` | the provider rejected the request (e.g. context too long) | no |
| 502 | `provider_failed` / `provider_crashed` / `empty_completion` | CLI crashed, unknown failure, empty answer | yes |
| 503 | `provider_unavailable` / `bridge_busy` | network/overload, CLI missing (not retryable), bridge queue full (`Retry-After`) | mostly |
| 504 | `provider_timeout` / `provider_stalled` | `--timeout` or the stream watchdog fired | yes |

The status comes from the core's task record (`state`, `exit`, `failure_json`: the provider's own
redacted error, e.g. opencode's `statusCode: 403` and `FreeTierError` body), the wrapper's stderr
and the bridge's watchdog flags — never from the model's answer text (except the exact limit banner).
Each failure logs one `provider incident <id> status=… code=… model=… retryable=…` line carrying the
mapped status; the response quotes the same `incident_id`. `/health` keeps each route's
`last_error`. Verified live on 2026-10-15: `opencode/space-bunny-free` came back as this 403 JSON
after one CLI attempt (the OpenCode CLI itself needed ~40 s to fail), where it used to be a bare
`500 Internal Server Error` after a retry. The refusal is reported, not worked around.

**Retries.** Only transient failures are re-run inside the bridge (`--retries`, default 1): an empty
answer, a crash, a network blip, an unknown provider error (unless the provider marked it
`isRetryable: false`). Auth, billing, limit, model and bad-request refusals and timeouts/stalls are
returned at once — a 403 used to be retried, doubling the wait. A resume that "succeeds" but
produces an empty answer still falls back to a fresh run; a resume that was refused is not replayed
as a fresh full-history run. An unexpected bridge exception returns `500 bridge_failure` naming the
exception class and an incident id (details stay in the log), never a bare connection reset. A CLI
answer that IS the provider's usage-limit banner ("You've hit your session limit · resets …")
becomes an HTTP 429 `rate_limit_error`, so a rate-limited account reads as an environment problem
rather than a model that suddenly scores zero.

The bridge disables `agent.sh`'s inner retry layer (`AGENT_RETRIES=0`) for its child calls, so
`--retries N` means exactly one initial provider call plus at most N bridge retries rather than a
hidden multiplication of both retry loops.

`content` is a clean answer for every bundled engine. `codex`'s non-interactive `exec` mode
otherwise mixes its startup banner/session-id/error-log/"tokens used" chrome (and, on Windows, a
cp866-mojibake OS-notification line) into the same stream as the answer — so the codex provider
runs `codex exec --json` and extracts just the final agent message, which also cleaned up
`agent.sh last` and the GUI chat view.

**Images are attached for real on two engines.** Most engines still get an `[image omitted]` note
in place of the picture, but a `codex` or `opencode` route (the safe CLI path) accepts OpenAI `image_url` data URLs and hands the actual file to the model — `codex exec -i`
or `opencode run -f` — so the turn is genuinely multimodal:

```jsonc
{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo…"}}
```

| Rule | Behaviour |
|---|---|
| Formats | `data:image/png`, `data:image/jpeg`, `data:image/webp` — **`image/jpg` is rejected** |
| Per turn | at most **8 images**, at most **4 MiB** of decoded data per image → HTTP **413** |
| Remote URLs | unsupported on purpose (a data URL needs no outbound fetch of an untrusted link) |
| Bad input | unsupported format, `http(s)://` URL, broken base64, or bytes not matching the declared format → HTTP **400** naming the exact `messages[i].content[j].image_url` |
| Cleanup | images live in a per-turn temp dir deleted after normal completion or a handled timeout; abrupt process termination may leave a temp file |
| Transcript | the prompt keeps an `[image attached to Codex CLI]` / `[image attached to OpenCode CLI]` marker so the text record stays honest |
| Not covered | `claude`, `kimi`, `gemini`; opencode's opt-in `AGENT_OPENCODE_NATIVE_UNSAFE=1` HTTP path; the safe path stays under the same `AGENT_CHAT_ONLY=1` gate that strips tools |

Both the fresh-run and the resumed-session turn honour this (on resume only the new message tail is
validated), so an image can arrive mid-conversation.
Camera tools that return an `ok` JSON result with `camera` and `dataUrl` are also lifted into an
image part automatically. The CLI receives the pixels, while its text prompt keeps the camera
summary without the base64 payload.

GPT-6 Luna/Sol require Codex CLI 0.156.1 or newer; select them with `-e codex -m 6-luna`, or
serve both from one process with `-m codex/6-luna -m codex/6-sol`.

**Each route keeps its engine/model/effort** for the process lifetime, and each conversation stays
on the route it started with (the same transcript sent to another model is a different
conversation). `codex` resume preserves its pinned model/effort
(`provider_codex_resume_cmd` re-sends `-m` and `model_reasoning_effort`) — fixing a real drift found
live, where a session started with `-m spark` silently ran under `gpt-5.5` on resume.

</details>

<details>
<summary><b>Motivating use case: a Unity benchmark on a CLI subscription</b></summary>

CoreAI's Unity Game-Creation Benchmark can point its live PlayMode test suite at any
OpenAI-compatible provider via env vars. One benchmark scenario is one ongoing conversation, so the
session-continuation model turns into real token/cache savings over the scenario's lifetime, not
just wire compatibility:

```bash
# terminal 1, from this repo:
agent.sh openai-server -e claude -m sonnet -f low -p 8801

# env for the Unity test run:
export COREAI_TEST_BASE_URL=http://127.0.0.1:8801/v1
export COREAI_TEST_MODEL=claude-sonnet-5
export COREAI_TEST_API_KEY=
```

To compare several models, one bridge can now serve all of them in parallel:
`openai-server start --detach -m codex/6-luna -m codex/6-sol -m claude/sonnet -p 8801 --check`,
then point each run at the same `/v1` with its own `COREAI_TEST_MODEL` (the route id). Parallel
scenarios are independent conversations, so they no longer need one port each; `openai-server stop
8801` ends the whole thing. One bridge per port still works exactly as before.

</details>

---

## Adding a provider

Create `providers/<name>/provider.py` and `providers/<name>/provider.json`. The core lazily
loads providers; the GUI reads their JSON metadata. Keep `provider.sh` only if that provider
must also work with the retained legacy engine.

- `provider.json` supplies `label`, `models`, `efforts`, `default_model`, `default_effort`,
  `limits` and `supports_resume`, used by both the GUI and bridge.
- `provider.py` exports a `Provider` subclass of `neoxider_agents.providers.BaseProvider`.
  Set `engine` and `supports_resume`; implement `command(model, effort, cwd, session='',
  chat_only=False)` to return argv. Optional hooks are `resolve`, `prepare_resume`, `doctor`,
  `retry_reason` and `retry_delay`.

Prompts reach providers through a UTF-8 file on stdin, never command-line arguments. The core
owns hidden process launch, output filtering, watchdogs and control polling. Every provider
must use unattended flags because interactive permission prompts cannot be answered:

| Provider | Full-auto flag | Chat-only (bridge) |
|---|---|---|
| Codex | `--sandbox danger-full-access --skip-git-repo-check` (opt down: `AGENT_CODEX_SANDBOX`) | `--sandbox read-only --ignore-user-config` |
| Claude Code | `--dangerously-skip-permissions` (opt down: `AGENT_CLAUDE_PERMISSION`) | `--strict-mcp-config --tools ""` |
| Kimi Code | `-p` uses the built-in auto policy (`--auto` must not be combined with it) | `--agent-file chat-only-agent.md` |
| opencode | `--auto` | `--agent neoxider-chat-only` + `OPENCODE_CONFIG` |
| Gemini CLI | `--yolo` | `--approval-mode plan` (read tools remain) |

Codex's full-access default is the repository owner's explicit standing decision for Windows: its
sandbox helper rejected every write with `patch rejected: writing is blocked by read-only sandbox`
(and earlier `windows sandbox: helper_unknown_error`), so the agent could run commands and report a
fix but never apply it.

See `providers/codex/`, `providers/claude/` and `providers/kimi/` for worked examples (alias
resolution, effort suffixes, codex's rate-limit JSON parsing). The opencode provider keeps its JSON
stdout clean while forwarding prefixed stderr diagnostics and throttled activity heartbeats; its
runs have a 30-minute hard timeout (`AGENT_OPENCODE_TIMEOUT_SEC`, `0` disables).

---

## Troubleshooting: codex answers but every shell command hangs

If a codex task replies normally yet never finishes — no log growth, `state=running` for hours —
the cause is almost certainly `~/.codex/config.toml`. On a machine with the ChatGPT desktop app
installed, that file is owned by the app and declares a stdio MCP "code-mode host" (`node_repl`,
under `AppData\Local\OpenAI\Codex\runtimes\cua_node\…`) plus HTTP MCP servers that only answer
while the app is running. Launched from a plain shell, codex's tool router blocks on the first exec
call forever (`ERROR codex_core::tools::router: error=code-mode host closed its stdout`).

The wrapper therefore runs codex with `--ignore-user-config` by default (auth is unaffected — that
flag skips `config.toml` only). Confirm with `agent.sh doctor --deep`. To bring one MCP server
back: `AGENT_CODEX_MCP="unityMCP=http://127.0.0.1:8040/mcp"`. To restore the old behaviour
entirely (not recommended): `AGENT_CODEX_USER_CONFIG=1`.

Unrelated but often seen on the same machines: `codex doctor` itself may die with
`memory allocation of … bytes failed` on a stale models cache, and `~/.codex/` can accumulate
multi-megabyte orphaned `..codex-global-state.json.tmp-*` files. Neither affects agent.sh; this
tool never touches your `~/.codex/`.

---

## Development

```powershell
$env:AGENT_CLI_LOGS = 'D:/Temp/agents-core/test-state'
python -m unittest discover -s tests -p 'test_*.py'
powershell -NoProfile -ExecutionPolicy Bypass -File tests/test_powershell_entry.ps1
python tests/bench_agent.py
```

The Python core, GUI, bridge and launcher suites use the standard library, fake providers
and isolated state. Legacy Bash scenarios remain under `tests/test_agent_sh.sh`; run them
with the legacy switch. Planted quote/encoding defects prove that Windows entry checks detect
PowerShell 5.1 argument corruption. Performance evidence is in [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

[GitHub Actions CI](.github/workflows/ci.yml) runs the offline Python, Bash and Node
suites on Windows, Ubuntu and macOS with Python 3.8 and 3.14. Windows also exercises
`agent.ps1` in PowerShell 5.1 and 7 and `agent.sh` in Git Bash. macOS uses Homebrew
Bash and installs and loads zsh completion in a temporary home. The **Release gate**
requires every matrix job to pass and validates the plugin and marketplace manifests
and `SKILL.md` frontmatter with `python scripts/validate_plugin.py`.

For a real end-to-end check against a live CLI subagent (health, error codes, auth, fresh
completion, session continuation, tool round-trip, divergence, `/reset`, idle expiry, streaming,
concurrency):

```bash
python tests/live_smoke_openai_server.py --engine codex   --model spark             --api-key k1
python tests/live_smoke_openai_server.py --engine claude  --model sonnet -f low     --api-key k1
python tests/live_smoke_openai_server.py --engine opencode --model opencode/big-pickle --api-key k1
```

That one costs real time and real usage against your subscription, so it is deliberately not part
of the automatic suites. Add `--no-native` to also cover the task-count assertions for `claude`
(which otherwise runs through its persistent process and writes no `agent.sh` task).

See [`tests/README.md`](tests/README.md).

---

## Roadmap

[`TODO.md`](TODO.md) for planned work (diff rendering, macOS support…) and
[`docs/IDEAS.md`](docs/IDEAS.md) for open design questions (subagents spawning subagents as a real
tree, ideas borrowed from CliDeck/agent-of-empires). Release history: [`CHANGELOG.md`](CHANGELOG.md).

## Author

[NeoXider](https://github.com/NeoXider) · [MIT](LICENSE)
