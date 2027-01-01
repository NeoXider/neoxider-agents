# neoxider-agents — agent instructions

## Post-merge cleanup

After merging into `main` and passing the merge checks, the coordinator
cleans up in the same step:

- Remove the branch's clean worktree with `git worktree remove <path>` and
  prune stale registrations.
- Delete the merged branch locally and on `origin` if it was pushed.
- Remove temporary copies, build and test outputs, caches, and scratch created
  for that branch. Preserve any records needed for audit or recovery in the
  project's ignored `.neoxider_agents/` directory.
- Verify with `git worktree list`, `git branch --list`, and
  `git ls-remote --heads origin`. The default end state is one checkout on
  `main` and only `main` on both local and remote.

Keep branches with unmerged commits and worktrees with uncommitted changes or
active consumers. Report their path, branch tip SHA, reason, and removal
condition. Include these cleanup rules in every worker brief that authorizes a
merge.

## Integrated orchestration contracts (2026-10-15)

The typed [Python SDK](docs/ORCHESTRATOR_API.md) and CLI share the
[core lifecycle](docs/CORE_INTEGRATION.md): durable message UUIDs/receipts,
parent events and named callback replay, reviewed recovery, optional retained
Codex/OpenCode runtime profiles, and typed failure/cost/verification evidence.
The [Fleet GUI](docs/FLEET_UI.md) reads the same receipts and event journals.
The [native parity report](docs/NATIVE_PARITY_REPORT.md) is a historical snapshot.
See [release verification](docs/RELEASE_VERIFICATION_20261015.md) for the accepted
2026-10-15 source gate and scoped live evidence. Use the [agent workflow](SKILL.md)
and [CLI reference](docs/CLI_REFERENCE.md) for current operating guidance.
Dated evidence does not guarantee a current provider route.

Acceptance means durable queue/journal persistence; delivery means successful
invocation completion with a nonempty answer; acknowledgment requires explicit
assistant evidence. None proves semantic application. SDK `subscribe(callback)`
is ephemeral; `subscribe(callback, consumer="stable-parent")` persists event
progress only after callback success. Reconnect with the same parent/consumer,
then `attach(NAME)`. `wait_any(handles, timeout=30)` returns settled results;
an observation timeout leaves workers running.

```powershell
& $SK send TASK --message-id 12345678-1234-4234-8234-123456789abc "Follow-up"
& $SK receipt TASK --list --json
& $SK receipt TASK 12345678-1234-4234-8234-123456789abc --json
& $SK recovery TASK --json
& $SK restart TASK --reviewed --reviewed-report-sha SHA "Continue reviewed work"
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
false/fail closed. The rejected outside-AAP baseline and accepted detached-helper
gate are distinct; helper acceptance does not enable ordinary-provider enforcement.
Hosted-chat injection and hard billing caps remain
unsupported. Provider exit zero is not tests/QA; estimates and reported usage are
not confirmed billing. Free OpenCode routes were rate limited in this effort
(historical); on 2026-10-14 OpenCode 1.18.27 SpaceBunny and Muse Spark 1.3
each completed one measured file task (see the native parity report) — that
exact case only, not all models or stable free quota. Fallback authorization must
come from the current user/session; historical permission is not reusable.
Do not label a catalogue, launch, fixture
or rate-limited call as live provider success.

For cost reports, keep `cost_usd` separate from `api_equivalent_usd`.
`api_unpriced_requests` identifies unknown prices. A numeric estimate with
unpriced requests covers the priced subset.

This repo is the Python `neoxider_agents/` core + native launchers + `gui.py`/`gui.html`: a non-interactive wrapper for launching
and managing CLI coding subagents (Codex, Claude Code, Kimi Code, opencode, Gemini CLI, Devin, Junie, GLM via Z.ai) across a
tracked task state and a redacted activity digest, plus an optional zero-dependency local web GUI.

For orchestration, start with [`SKILL.md`](SKILL.md). Its linked
[CLI reference](docs/CLI_REFERENCE.md) covers detailed commands, model aliases and
trade-offs. This file exists so Codex CLI and opencode (which
read `AGENTS.md` natively) and Claude Code (which reads it as secondary context) all
pick up the same baseline instructions without extra setup.

## Temporary work and cleanup

Use [Temp housekeeping](docs/TEMP_STORAGE.md) for large temporary recordings.
Separate disposable buffers from retained evidence. After verifying delivery,
inspect the exact finished child, release only unnecessary raw material and
confirm the matching cleanup or lossless packing plan. Never erase a scratch
tree, follow links, override pins or assume an interrupted job is disposable.
CLI `neoxider temp inspect` and MCP `temp_inspect` are read only. Start the
stdio server with `neoxider temp mcp`.

Keep the latest full QA report accessible. Put GameView captures under
`LA-<card number>-<full Git SHA>/raw/` in managed task scratch. Only temporary
image and video copies belong in `disposable/qa-media/`. Use `temp rotate TASK`
to preview older footage and disposable media. See the retention guide before
confirming a digest. A stop, failure or pending review is never a cleanup signal.

## Quick reference

For ultra activation and the plan-before-launch protocol, see
[Ultra / swarm mode](docs/modes/ultra.md). P0 adds `swarm score`,
`swarm map`, advisory `swarm plan` and coordinator-only `swarm record`.
`/cycle [objective]` uses the [improvement cycle](docs/modes/cycle.md) for audit,
fixes and rechecks of the current or stated objective.

```powershell
$SK = './agent.ps1'
& $SK "<prompt>"                            # implicit run; cwd/config/detected engine
& $SK ask "<prompt>"                        # final answer only; exit code = task result
& $SK -p prompt.txt                          # file prompt; or pipe text into & $SK -
& $SK run  -t <name> -C <dir> "<prompt>"     # tracked foreground task
& $SK run  -e kimi -t <name> -C <dir> "..."  # Kimi Code, Kimi K3 by default
& $SK run  -e claude -t <name> -C <dir> "..." # -e: codex|claude|kimi|opencode|gemini|devin|junie|glm
& $SK fan  -t <base> -C <dir> "p1" "p2" ...   # N parallel background tasks (<base>-01, -02, ...)
& $SK send <name> "<message>"                 # live task: interrupt+resume -> queue (steer only AGENT_STEER=1, claude/glm; reply is an alias)
& $SK send <name> --queue "<message>"         # force deliver after the current turn
& $SK send <name> --prompt-file F             # options also work after the task name
& $SK send <name> --now "<message>"           # force interrupt+resume (--interrupt alias); errors if impossible
& $SK send --flush <name> --now [--sequence N] # deliver pending messages or one by number
& $SK clean --space [--free] [--older-than 30d] [--kinds K,...] [--json] # report sizes; --free deletes
& $SK clean --dir DIR --purge --all [--dry-run] [--json] # delete every settled session recorded in DIR (folder wipe; needs --purge; live sessions are blocked and reported, never deleted)
& $SK workspace tidy DIR [--dry-run]          # move legacy PROGRESS.*.md into .neoxider_agents/progress/
& $SK stop <name>...                          # stop by name; --all-mine uses current ownership
& $SK restart <name> ["<message>"]            # resume saved session; --fresh replays original prompt
& $SK revive ['arb-*'] [--dry-run] [--json]  # resume settled error/stopped tasks in their saved session; --watch repeats
& $SK peek <name> [-n N] [-f] [--raw]          # readable activity; default last 25 entries
& $SK watch <name>                           # follow activity with a status footer
& $SK top --once                             # orchestrator tasks; --json or dashboard alias
& $SK diff <name> --stat                      # baseline delta; --names for paths only
& $SK result <name> --json                    # structured completion report
& $SK receipt <name> --list --json            # durable message UUIDs; receipt UUID --json for one
& $SK recovery <name> --json                  # reviewed-resume inspection; restart --reviewed needs its report SHA
& $SK brief --outcome "Tests pass" --owns "src/**" --not-touch "providers/**" --return "Files and evidence" | & $SK run -t fix --owns "src/**" -
& $SK config list                            # config get KEY / config set KEY VALUE
& $SK completion powershell --install       # task/flag/engine/model completion; also bash/zsh
& $SK log  -f <name>                          # follow a task live
& $SK status <name>                           # state / current step / needs a reply?
& $SK status 'wave-*' | a b c | --active      # several tasks in ONE table; filters --state S --since 2h --here; --json --detail --strict
& $SK doctor                                   # foreign CLI availability + limits, when needed
& $SK doctor --deep                            # + one REAL run per engine that must EXECUTE a shell command
& $SK limits [-e ENGINE] [--json]             # usage windows without a call: codex sessions, claude task logs; opencode refusals only
& $SK gui                                      # web GUI (stable default port 8765; or: ./bin/neoxider gui)
```

Windows launchers use Python 3.8+ directly (PowerShell 5.1/7 or cmd), without Git Bash/WSL.
POSIX `agent.sh` is a thin shim; `AGENT_LEGACY=1 ./agent.sh ...` selects the retained Bash
engine for this release. Existing state files remain compatible. `stop` reaches the owning
launcher with a STOPPED report and exit 130; cancelling the launcher kills its provider tree.
See the [Windows CLI reference](docs/CLI_REFERENCE.md#windows--powershell-invocation)
for native-parity and migration details.

**Phase 2B defaults.** Directory = cwd; name = prompt slug plus collision-checked four-character
ID; engine/model/effort = flags, then `AGENT_ENGINE` / `AGENT_MODEL` / `AGENT_EFFORT`, then config.
Choosing an explicit different engine skips configured model/effort. Detection prefers installed
Claude, otherwise the first installed provider. Config lives at
`%APPDATA%/neoxider-agents/config.json` or `~/.config/neoxider-agents/config.json`;
`XDG_CONFIG_HOME` is respected and `AGENT_CONFIG` overrides the file. Keys: engine/model/effort/
auto_clean_days/max_running (`AGENT_AUTO_CLEAN_DAYS` / `AGENT_MAX_RUNNING` env override the last two).
The wrapper writes only the self-ignoring `.neoxider_agents/` folder (`progress/`, `scratch/`,
`handoff/`, `waves/`, `ledger/`; `.gitignore`=`*`). `--progress` / `AGENT_PROGRESS=1` opts into
`progress/<task>.md`; `--no-progress` is accepted silently. Output is one start line plus a final
block; `-v` / `--verbose` restores the stream. Raw logs are a bounded 2 MiB state-directory tail,
removed by `clean` or after 24 h on the next CLI/GUI state read (`AGENT_LOG_MAX_BYTES`,
`AGENT_LOG_TTL_HOURS`); TTL pruning is lazy, not a daemon. Default `fan` discards launcher
stdout; only `--log` creates `.launcher.log`.
`--log` / `AGENT_KEEP_LOGS=1` keeps full raw logs. Metadata, final `.answer`, compact redacted
`.activity.jsonl`, baseline/history, prompts, session ID and inbox remain under `AGENT_CLI_LOGS`
(default `~/.claude/agent-cli-logs`); provider-native sessions remain in provider storage.
`peek`/`top`/`diff`/`result` and lifecycle commands continue working after raw pruning.
`--notify` / `AGENT_NOTIFY=1` requests best-effort hidden desktop notifications.
Provider prompts always travel via file/stdin; use `-p FILE` / `--prompt-file FILE` or stdin for
large Unicode inputs. Trailing `-p` or `-p` followed by another option still enables progress;
ambiguous old `-p TEXT` gives a fix to use `--progress TEXT`. Ordinary errors are one line with
a fix; `--debug` enables traces.

Record file ownership with `run --owns "glob,glob"`; `--strict-owns` refuses running declaration
overlaps. `brief --owns` writes contract text only. Baseline deltas include initially dirty
trees and non-git directories; concurrent edits in a shared directory cannot prove authorship.
Observed shared-file changes warn. Use disjoint ownership or isolated worktrees.

Baselines enumerate Git tracked/unignored candidates; fallback scans skip Unity caches.
`AGENT_BASELINE_BUDGET_SEC` defaults to 30 seconds. `AGENT_BASELINE_MAX_FILES` defaults to
200000 Git candidates or 20000 fallback files; fallback scans also stop at
`AGENT_BASELINE_MAX_BYTES` (536870912 bytes). `AGENT_BASELINE_SIZE_CAP_BYTES` (8388608)
selects size/mtime plus first/last 64 KiB fingerprints.
Partial baselines report incomplete tracking explicitly. Dead-launcher reads never scan the
workspace; explicit stop/result/diff caches deltas. Dead-owner task/global locks recover and
lock errors name the holder PID. See [performance limits](docs/PERFORMANCE.md).

**Control running workers.** Prefer `send`/`peek`/`stop`/`restart` over blind waiting.
A running `send` saves the message atomically, then in order: interrupt+resume
(codex/opencode/kimi/devin, and claude/glm by default, `[agent.sh] resuming (#N)`), else queue
for turn end (junie/gemini/no session id, `queued (#N) task=NAME delivers when the current
turn ends`). Steering is off by default: `AGENT_STEER=1` opts in for claude/glm only
(`steered (#N)`). A plain send never errors for engine reasons; `--interrupt`/`--now` forces
interrupt (errors if impossible), `--queue` forces queue. Once enqueued + interrupt requested, send succeeds
— the receipt is the truth. `send` to an orphaned task kills the orphan tree first; re-running
a task name with undelivered inbox messages is refused.
`wait NAME` is observe-only by default (never stops watched tasks; `--own` opts into ownership)
and includes the drain. `reply` has identical behavior.
`send --if-running` queues only into a running or idle task and returns 3 without enqueueing for a
settled one, so a scheduler never starts a new turn by accident.
Use `--queue` to let the current work finish. An interrupted tool can leave partial edits.
On a Python-owned task, queued `-m` and
`-f` apply on delivery, including with `--now`. The latest explicit value for each
option in inbox order wins. `stop` is idempotent and
preserves session, retained results/activity, inbox and any opt-in `.neoxider_agents/progress/<task>.md`, with state `⏹ stopped`.
`restart` defaults to checking `git status/diff` and continuing unfinished work;
`--fresh` uses the stored original prompt/engine/model/effort/directory in a new session.
Keep `AGENT_PARENT` consistent for ownership-based `stop --all-mine`/`wait`/`pending`;
`AGENT_ORCHESTRATOR_ID` is the fallback, and `--all-mine` refuses without ownership.
Stop uses process-tree termination and cannot guarantee graceful native cancellation.
`list`/`status` show last activity and queued count; `pending` flags stopped tasks and
`N undelivered message(s)` if the wrapper died. Recover those with `send --flush NAME`
or `restart NAME`. `clean` protects undelivered inboxes unless `--all`/`--purge` is explicit.
A plain immediate send to a live task never fails for engine reasons (no session id or a
non-interruptible Junie/Gemini turn queues visibly instead); only explicit `--interrupt`/`--now`
errors when interruption is impossible. All commands accept `--help` without starting work, reject unknown flags,
and accept options before/after positionals; `--` ends option parsing. Failed send/reply
preflight preserves the previous state/exit/answer and records `last_send_error`.

**Optional watchdogs.** Native steps default to `AGENT_TIMEOUT_SEC=0`. Set a positive
deadline to stop the whole process tree and record `state=error exit=124` on expiry.
`AGENT_SILENCE_SEC` defaults to `0` for native and legacy launches. Set a positive
threshold in seconds to stop the tree and record `state=silent exit=125` when no new log
activity arrives within the threshold. Claude tasks stream by default (`--output-format stream-json` piped through
`stream_text_filter.py`) so the log grows while the model works and a partial answer
survives a killed turn: plain `claude -p` prints nothing until the turn ends, which made
healthy workers look stuck. That filter also writes one `[agent-activity] tool <Name>`
line per tool call, so a long tool-only stretch counts as activity; those lines show in
`log` and are stripped from `last`/`status`. `AGENT_STREAM_TEXT=0` restores the buffered
path.
A task that is alive but quiet longer than `AGENT_STALE_SEC` (300s, reporting
only) is reported as `running (no output for Nm)` in the CLI. The GUI shows that label
only when the task has a silence watchdog enabled.
Authoritative provider quota/rate-limit evidence ends the task as `state=limited`
(exit 126). Auth, unavailable-model, OOM, TLS and network failures remain distinct
`error` categories, with the provider's message retained in meta `reason=`.
Only ENGINE output is scanned for it — the log after the last
`---------- output ----------` marker, never the echoed prompt/reply above it — and while
the step is still running only the explicit `AGENT_PROVIDER_ERROR:` tag from the
codex/kimi/opencode filters counts; the generic wording regex runs post-mortem (rc != 0)
only, so a prompt or an answer that merely discusses a "rate limit" does not kill the
task. Codex runs are isolated from `~/.codex/config.toml`
(`--ignore-user-config`), because the ChatGPT desktop app's config there hangs codex's
tool router on the first shell command; re-add a specific MCP server with
`AGENT_CODEX_MCP="name=url"`, or opt out entirely with `AGENT_CODEX_USER_CONFIG=1`.

**Self-testing your own work.** If you (the agent reading this) just built or modified
a local web service/API, you can verify it yourself before declaring the task done:

```bash
bash agent.sh test-api --base-url http://127.0.0.1:<port> \
  --goal "<what to verify>" --out result.json
```

This spawns another agent that exercises your API with real HTTP calls and reports
structured pass/fail JSON — a quick self-check before you say a task is finished.

**Need an OpenAI-compatible LLM backend pinned to a specific model?** Use
`agent.sh openai-server` instead of wiring up a real provider API key — e.g. when
another tool's test harness only knows how to point at an OpenAI-style base URL:

```bash
bash agent.sh openai-server -e claude -m sonnet -f low -p 8801
# then point any OpenAI-compatible client's base_url at http://127.0.0.1:8801/v1
```

This is a wire-compatible shim, not a real low-latency LLM API — know the trade-offs
before relying on it: it keeps **a pool of ongoing chat sessions, one per conversation**, not a fresh
agent every call — when a new call's `messages` is a deterministic extension of a known
conversation (exact prefix match, not a guess), it resumes *that* conversation's CLI
session via `agent.sh reply` with only the new tail; anything else (edited history,
an unrelated conversation, the first call, or a dead/errored session) gets its own new
session with a fresh `agent.sh run` of the full history and never overwrites or evicts
another conversation (own history, CLI session id, task files and scratch dir each).
`claude`/`codex`/`kimi`/`opencode` support resume (`gemini` always takes the fresh-run
path). Unrelated conversations run **in parallel** (`--max-concurrency`, default 8;
`--engine-limit ENGINE=N`; bounded queue, then 503 with `Retry-After`) while one
conversation's turns stay sequential; `POST .../reset` drops the remembered sessions
(body `{"model": …}`: one route's), and `GET /health` lists sessions (id, route, turns,
idle seconds — no content) plus per-model readiness and queue depth. Sessions are evicted
after `--session-ttl` idle seconds (default 600 = 10 min), by `--max-sessions`
(default 16, LRU of idle sessions), or under memory pressure. `--min-free-memory-mb`
(default 2048; 0 disables) checks before CLI turns and every 30 s, evicting LRU idle
sessions until headroom recovers; busy sessions and the current conversation are protected.
Windows headroom is the smaller of available physical memory and commit; Linux uses
`MemAvailable`; macOS uses optional psutil (otherwise skips). Unknown memory skips eviction;
low memory with no evictable session logs at most once per minute and requests continue.
Every eviction is logged. `/health` adds `memory_free_mb` (null if unknown) and
`min_free_memory_mb`. **One process can serve several
models**: repeat `-m ENGINE/MODEL[@EFFORT]` (e.g. `-m codex/6-luna -m claude/sonnet`) and
the request's `model` field picks the route (unknown model -> 404 when several routes are
configured; a single `-e X -m Y` route still serves every request). A request's
`reasoning_effort` selects the effort per conversation (default `-f`; clamped to the levels the
engine advertises, ignored by engines without effort; a different effort is a different session)
and the response reports it in `model` and `neoxider.reasoning_effort`. Provider failures are
OpenAI-style errors with a real status (401/403 incl. the provider's own refusal text,
402, 429 + `Retry-After`, 404, 400, 502/503, 504 on timeout or a `--stall-timeout`
stall) and a `retryable` hint; refusals are never retried inside the bridge.
`openai-server start --detach [-p 0] [--check]`, `openai-server list` and
`openai-server stop PORT|NAME|all` manage background bridges and their whole process trees. Beyond that: latency is a
**full CLI subprocess invocation** (seconds to low minutes, not a token stream);
`stream: true` **is REAL per-token streaming on the `claude` engine** (deltas stream as SSE
chunks while the model generates); non-live engines (codex/kimi/opencode/gemini) and
`--no-live-stream` instead **replay an already-finished answer** as word-sized SSE chunks;
`tools`/function-calling is **emulated via prompting**
(best-effort; the bridge accepts the call as EITHER a JSON `{"tool_calls":[...]}` block
OR literal `name(arg=value, ...)` lines — codex tends to write the latter — and the
prompt warns that prose describing an action is ignored; re-sent on every `tools` call);
`usage` token counts are an **explicit approximate estimate** (~4 chars/token, flagged
"neoxider_estimated": true) — not billing-grade; and **`content` is a clean answer for every bundled engine** (`codex` would
otherwise mix its banner/session-id/error-log/"tokens used" chrome into the answer, so its
provider runs `codex exec --json` and extracts only the final agent message — this also
cleaned up `agent.sh last`/the GUI for codex). Each route keeps a fixed
engine/model/effort — configure several routes, or run one process per port, to compare models. **The wrapped CLI is locked to
chat-only execution for bridge calls**: `AGENT_CHAT_ONLY=1` makes codex run
`--sandbox read-only --ignore-user-config`, claude keeps `--permission-mode acceptEdits`
and runs `--strict-mcp-config --disallowedTools
Bash,Edit,Write,NotebookEdit,Task,WebFetch,WebSearch`, Kimi uses a
`tools: []` agent profile, and opencode uses an agent profile whose tool map is
`{"*": false}` (`providers/opencode/chat-only.json` via `OPENCODE_CONFIG`), so the bridge can't
reach a real MCP server (verified live against a configured `unityMCP`) or write files
instead of answering in the expected format — a normal `agent.sh run` outside the
bridge is unaffected. `gemini` is the exception: chat-only downgrades it to
`--approval-mode plan` (no writes/exec) but its READ tools cannot be removed, so don't expose a
gemini bridge on a network. opencode's native `serve` path is OFF by default for the same
reason — it does not honour that profile over HTTP (`AGENT_OPENCODE_NATIVE_UNSAFE=1` opts in,
loopback only). Chat-only ignores `AGENT_CODEX_SANDBOX` and
`AGENT_CLAUDE_PERMISSION`: this HTTP-to-CLI boundary must never let arbitrary callers
gain write, shell, or permission-bypass access through the environment.

**Exposing either server off this machine.** The bridge takes `--api-key SECRET`
(`$AGENT_OPENAI_KEY`) and then requires `Authorization: Bearer SECRET` on everything except
`/health`. The GUI is loopback-only unless started as `gui <port> --lan --token SECRET`, and it
REFUSES to bind the network without that token because it launches full-auto subagents. Remember
which machine does the work: the agent always runs on the host, so the caller's own files are
never touched.

### Recipe: standing in for a local model server

A test suite that needs a live OpenAI-compatible model does not need LM Studio or a
provider key. Bring the bridge up and point the suite at it:

```bash
SK=~/.claude/skills/neoxider-agents/agent.sh
bash "$SK" openai-server -e opencode -m muse -p 8801 # foreground; track in the harness
curl -s http://127.0.0.1:8801/health     # {"ok": true, "engine": "opencode", ...}
curl -s http://127.0.0.1:8801/v1/models  # the id the client must ask for
```

Verified end to end on 2026-09-10 against CoreAI's PlayMode suite, which until then
failed with "No models loaded" from LM Studio:

```bash
export COREAI_PLAYMODE_LLM_BACKEND=http
export COREAI_TEST_BASE_URL="http://127.0.0.1:8801/v1"
export COREAI_TEST_MODEL="opencode/muse"
```

`RuntimeBackendSwitchLivePlayModeTests` went from failing to passing in 55 s.

Know what this proves and what it does not. It proves the code path works against a real
OpenAI-compatible endpoint. It is NOT a substitute for a run against the real backend:
every call spawns a CLI subprocess, so a fixture that makes nine role calls or builds a
whole scene takes many minutes and can hit its own timeouts (independent conversations do
run in parallel, up to `--max-concurrency`); and tool calling is emulated through prompting
rather than native, so a test whose subject IS the tool-call protocol may behave differently
than it would on a real provider. Unrelated suites no longer overwrite each other's
sessions; `POST /v1/reset` still clears them all, and `/health` lists them.

## Model discovery and explicit probes

Search with `neoxider models "muse ember" --provider openrouter`. Add `-f max` to filter
advertised variants. Preserve the full ID including `:free` and pass effort separately.
Use `neoxider models -m "openrouter/meta/muse-ember-1.1:free" --json` for advertised capabilities,
limits, cost and model-specific reasoning variants; empty variants mean unknown modes.
Configured IDs/provider hints do not prove availability, remaining quota or model quality.
Use `neoxider probe -m "openrouter/meta/muse-ember-1.1:free" -f xhigh -t muse-check --timeout 200 --json` for one tracked
OpenCode chat-only `Reply OK` call with tools disabled, no retry and no fallback model.
Use a fresh task name. A probe can consume provider quota/credits; never run paid probes
automatically. Forwarded effort and effective reasoning are distinct; unreported effective
effort remains unknown. A custom-profile `route-rejected` error is not a quota claim.
Explicit `--standard` checks ordinary OpenCode with tools available, still in an empty directory;
no automatic profile fallback. Discover current modes before choosing one.
See the canonical [SKILL.md](SKILL.md) for status and GUI behavior.

## Rules for using this tool as a subagent orchestrator

Follow the ownership, routing and verification loop and
[worker effort gate](SKILL.md#decide-whether-to-create-a-worker) in the canonical skill.
By default, create native or CLI workers only for tasks estimated at 15 minutes or more
of useful work per worker; handle shorter work directly. Apply the canonical exceptions
for explicit worker/model-comparison requests and required independent review.
Honor explicit model choices and serialize shared runtime mutations.
For Windows launches or shared-service changes, read [runtime discipline](docs/RUNTIME-DISCIPLINE.md).
Native workers do not require CLI `doctor`; a worker report alone is not acceptance.

- Give coordinated tasks a stable name via `-t`; the auto-generated prompt slug plus
  four-character ID is collision checked.
- Always `reply` by task name (or session id) — never rely on "last task" when more
  than one subagent might be running, or you'll answer into the wrong session.
- Every provider runs fully unattended: Codex defaults to `--sandbox danger-full-access`,
  Claude to `--dangerously-skip-permissions`, Gemini to `--yolo`, opencode to `--auto`,
  and Kimi to its auto policy (see `providers/*/provider.py`
  and the "Adding a provider" section of [`README.md`](README.md) for the exact flag
  and the Codex/Claude opt-down variables). Do not remove those flags; a subagent's stdin
  is always closed, so a provider that blocks on a prompt hangs forever instead of failing loudly.
- Keep this file, `GEMINI.md`, and `SKILL.md` in sync when the tool's interface changes
  — they intentionally overlap so every CLI convention picks up the same instructions.
