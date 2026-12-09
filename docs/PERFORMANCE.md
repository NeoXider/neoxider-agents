# Performance

## Per-agent memory: shared provider servers and lean workers (2026-12-09)

Question from the owner: an OpenCode agent costs 200-600 MB, so can one PC run hundreds of agents?

**Method.**
- Each engine was measured with 5 identical agents started together.
- Every agent got the same small task: read three files, write `SUMMARY.md`, run `git status --short`, and reply
  `DONE`.
- A sampler read Windows private bytes (`PrivateUsage`) and CPU time of each task owner's whole process tree every
  2 s: the owner Python process, the provider and its children.
- The memory gate ran before each launch, so the 5 launches spread over 6-8 s.
- Tokens are the provider's own usage numbers.
- Timing comparisons use pairs: the per-task run and the switched run started at the same moment, so both met the
  same network and provider latency.

OpenCode tasks now use the shared service by default; `AGENT_OPENCODE_TRANSPORT=client` restores the per-task
client.

| Engine, switch | Per agent, peak / mean (private MB) | 5 agents, total peak | Shared process | First activity | Turn | Failures |
|---|---|---|---|---|---|---|
| OpenCode 2.4.0, per-task client | 232-250 / 206-226 (owner 18-19, `opencode.exe` 211-220) | 1202 MB | background service 1.8-2.3 GB, shared by every OpenCode session on the PC | 21.7-28.3 s | 39.5-81.3 s | 0/5 |
| OpenCode 2.4.0, shared service (now the default) | 22-23 / 21 (owner only) | 110 MB | the same service | 21.6-28.6 s | 43.0-76.4 s | 0/5 |
| OpenCode 2.5.0, per-task client | 234-245 / 207-214 | 706 MB | service 1.3-1.6 GB | 28.3-59.0 s | 76.5-168.6 s | 0/5 |
| OpenCode 2.5.0, shared service (default) | 22-26 / 21 | 66 MB | the same service | 34.4-73.1 s | 73.3-171.7 s | 0/5 |
| Devin, per-task chain (owner + ACP adapter + `devin acp`) | 159-207 / 98-120 (2 Pythons 32, `devin.exe` 42-60, `node.exe` 65-82) | 735-797 MB | - | 6.0-13.6 s | 13.3-22.8 s | 0/5 |
| Devin, `AGENT_DEVIN_TRANSPORT=server` | 19-26 / 15-18 | 279-344 MB | one ACP host, 198-224 MB peak (host Python 15, `devin.exe` 46-120, `node.exe` 65-82) | 3.5-12.8 s | 12.3-22.5 s | 0/5 |
| Devin, `AGENT_DEVIN_TRANSPORT=inprocess` | 130-157 / 74-116 | 702 MB | - | 15.6-25.2 s | 17.3-34.1 s | 0/5 |
| Claude Code, default (idle worker, see the notes) | 485-508 steady (`claude.exe` 419-441, MCP `node.exe` 64-66) | 2530-2563 MB | - | - | - | - |
| Claude Code, `AGENT_CLAUDE_LEAN=1` (idle, no MCP servers named) | 421-437 steady (`claude.exe` only) | 2168 MB | - | - | - | - |
| Junie, default (`junie-lite`, one JVM per turn) | 644-829 / 539-660 (2 Pythons 32, `junie.exe` 473-649, MCP `node.exe` 65) | 3445 MB | - | 55.8-64.8 s | 134.9-288.7 s | 0/5 |
| Junie, `AGENT_JUNIE_LEAN=1` + `AGENT_JUNIE_LEAN_MCP=none` | 505-526 / 408-423 (`junie.exe` 401-425, no MCP `node.exe`) | 2458 MB | - | 51.7-62.9 s | 120.5-137.6 s | 0/5 |
| Codex, `AGENT_CODEX_TRANSPORT=server` | owner only (Python, about 20 MB, expected) | not measured yet | `codex app-server` 63 MB idle, about +3.5 MB per loaded thread | - | - | - |

Notes:

- **OpenCode memory.** The sessions, tools, MCP servers and skills run inside the background service in both
  modes, so the service grows the same way: by about 100-170 MB during a 5-agent run. The service number is noisy
  because other sessions use it too. The `opencode run` client is the part that goes away, about 210-220 MB per
  task.
- **OpenCode timing and tokens.** Starting that client costs about 0.3 s (`opencode run --help`), so the model,
  not the transport, sets the first-activity time. Tokens per agent were the same in both modes.
- **100 agents.** They would need about 2.2 GB of owners instead of about 23 GB of owners plus clients; the shared
  service is needed in both cases.
- **OpenCode version change.** The service on this machine updated from 2.4.0 to 2.5.0 during the measurements.
  Tasks that started afterwards correctly fell back to the client, because 2.5 was not yet in the supported
  range. In 2.5, the endpoints and event payloads the transport uses are unchanged; only event types were added.
  2.5.0 passed a live smoke and the pair above, and is now supported.
- **OpenCode fan-out, 20 concurrent agents** (11 on the shared service; the rest started after the 2.5.0 update,
  on the client):
  - Each owner received 165-569 type-filtered events for 43-50 events of its own session, about 4 to 12 times as
    many.
  - Session lookups: 0.
  - Owner CPU per turn: 1.2-3.0 s, including Python start-up.
  - Service CPU grew by 94 s over the 665 s run, together with other users of the service.
  - 20/20 tasks finished.
  - Extrapolated to 100 agents, each owner would parse about 2,500 events per turn, about 0.1 s of CPU. A
    per-session filter in OpenCode, or one relay process per machine, would remove this growth with the square
    of the agent count if fleets grow much larger.
- **OpenCode stop.** With the per-task client, `stop` kills the client, but the session keeps running on the
  service. It was still `running` 20 s later, finishing its shell command and burning tokens. With the shared
  service, `stop` interrupts the session, and the service reports it idle within 2 s.
- **OpenCode under load.**
  - In one run the service took more than 3 s to answer `/api/info`, and one task fell back to its client. The
    health check now waits up to 15 s (`AGENT_OPENCODE_SERVER_CONNECT_SEC`).
  - In another run, openrouter.ai DNS failed for about 2.5 minutes. OpenCode retried 6 times in every session,
    the retries reached the task logs, and all 5 tasks finished.
- **Devin.**
  - The `server` rows count the host separately from the first owner, which starts it as a child. `devin.exe`
    memory grows by about 12 MB per concurrent session.
  - From a shell whose job forbids breakaway, the shared host is not started and the per-task chain runs, unless
    `AGENT_SHARED_SERVER_IN_JOB=1` is set.
  - Kimi was not measured, because `kimi acp` asks for `kimi login` on this machine.
- **Claude Code.**
  - The CLI on this machine is logged out, so no model turn could run. The rows show 5 workers started with
    `--input-format stream-json` and an open stdin: they load settings, plugins, skills and MCP servers, then wait.
  - Lean mode now changes only MCP servers. It saves the 64 MB `node.exe` of each MCP server not named in
    `AGENT_CLAUDE_LEAN_MCP`; settings, plugins, hooks and skills are identical (verified on the session `init`
    event).
  - Earlier versions of the switch also dropped user settings, hooks and skills, and set
    `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. They reached 326-403 MB, but that variable also removed tools
    (PowerShell, Artifact), skills and slash commands, so it was dropped.
- **Junie.**
  - Shell tool children (`powershell.exe`, 33-95 MB) appear in both modes.
  - An earlier preset also limited the JIT to C1 and shrank the code cache and thread stacks. It saved about 15 MB
    more per agent, but the shell step of a turn took about 45 s instead of about 16 s, so it was dropped.
  - Of the memory saved, about 65 MB per agent comes from `AGENT_JUNIE_LEAN_MCP=none`; the rest comes from the JVM
    cap.
- **Codex.** Usage limits are exhausted until 2026-12-10 15:08, so no turn was run. The app-server facts were
  measured on a live server without spending quota.

## Fleet panel and idle owner polling

The panel reuses settled task summaries while artifact metadata is unchanged. Raw log
expiry still invalidates the cache. Legacy task titles read at most 16 KiB of the log
prefix, and hidden browser tabs suspend recurring panel requests. Chat snapshots in
browser storage are bounded and live updates are written at most once per five seconds
for the selected task.

Idle Python owners refresh task metadata every two seconds instead of every half second.
Control requests still use the owner signal and are checked at the original polling
interval if a signal is missed. This limits launcher overhead. Each active provider still
has its own process tree and memory budget.

## Bounded baselines and orphan reads

### Ограниченный doctor (R2-H, 2026-10-11)

`doctor` и public `provider-info` выполняют resolution/local scan/network/version/auth
в отдельных helper trees через existing `process.spawn`/Windows Job Objects/POSIX groups.
Default whole deadline15s, perprovider10s (`AGENT_DOCTOR_TIMEOUT_SEC` и
`AGENT_DOCTOR_PROVIDER_TIMEOUT_SEC`); deadline включает запуск/чтение. Cleanup margin
до0.4s наhelper (reap+stdoutEOF), пятьhelper дают до2s сверхwalldeadline в худшемслучае.
Ни ThreadPoolExecutor context join, ни зависший plugin resolver не блокируют весьdoctor.
Stdout+stderr каждогоhelper ограничены256KiB; неполный/malformed/error result получает
state error/timeout и Unknown availability/limits, rawauthstderr не публикуется.
Healthy engines сохраняются. JSON inventory exit0 сам по себе не означает healthyroute:
caller проверяет engine state/availability; unknown quota не показывается как0%.

Claude optional transcript estimate:1.5s/1024files/16MiB с partial observed-count marker.
Codex latestsession inventory:1.5s/2048paths, только8latesttails; если inventory partial,
limits Unknown, stale subset не выдаётсяза latest. Эти cooperative budgets не заменяют
hardhelperdeadline: stuck filesystem/DNS/HTTP завершаются вместе с ownedhelper tree.
Diagnostic helpers не AIagents, не меняют routing/taskstate и не создают сервис/daemon.

### Сканирование области владения (2026-10-11)

Явный `--owns` теперь ограничивает хеширование start/delta snapshot, а также пути
в отчёте. Git-кандидаты фильтруются до чтения файлов; вне Git обход отсекает поддеревья
вне буквальных префиксов ownership и сохраняет прежний fnmatch (`*` может пересекать
разделители пути). Scope сохраняется в baseline v2 и переживает follow-up. Старые
baseline без scope сравнивают весь workspace. Forced новый baseline с другим scope
не переиспользует старую область. Partial count относится к scoped кандидатам;
незавершённая фильтрация сообщает неизвестное число оставшихся. Обычный delta scan
по-прежнему хеширует маленькие файлы и обнаруживает восстановленный timestamp.

Scoped tracking доказывает только assigned files, даже при `scope=False`; история
ненаблюдавшегося workspace не восстанавливается. Интегратор независимо читает полный
Git diff. Git enumeration и start Git-status остаются bounded subprocess operations.
Dashboard по-прежнему использует shared whole-workspace scan: ускорение GUI этим
изменением не заявлено. Start metadata публикует actual resolved model/effort до
baseline. Provider failure, process lifetime, retries и budgets здесь не меняются.

Git working trees enumerate candidates with one hidden, timeout-bounded
`git ls-files -z --cached --others --exclude-standard` call per snapshot. This includes dirty
tracked and unignored untracked files while excluding ignored Unity/dependency trees.
Git failures use a bounded walk. The fallback additionally skips `Library`, `Temp`, `obj`,
`Logs`, `.vs`, `.idea`, `.gradle`, `.next` and `coverage`; ordinary `bin` and `Builds` directories
remain visible unless Git ignores them.

| Setting | Default | Meaning |
|---|---:|---|
| `AGENT_BASELINE_BUDGET_SEC` | 30 | Snapshot wall-time budget, including candidate enumeration |
| `AGENT_BASELINE_MAX_FILES` | 200000 Git / 20000 fallback | Maximum candidate files inspected |
| `AGENT_BASELINE_MAX_BYTES` | 536870912 | Maximum total candidate bytes in fallback scans |
| `AGENT_BASELINE_SIZE_CAP_BYTES` | 8388608 | Full-hash limit; larger files fingerprint size, mtime and first/last 64 KiB |

Version 2 baselines remain readable. Optional `partial`, `reason`, `not_tracked` and `source`
keys describe completeness. Git candidate exhaustion reports a remaining count; an interrupted
walk reports an unknown count because discovering the total would violate the budget.
Diff/result/dashboard report partial tracking explicitly. Files missing from an incomplete
start snapshot are never called added, and files missing from an incomplete current snapshot
are never called deleted. A partial result is evidence of observed changes, not a complete
workspace audit.

Forced baselines reuse hashes and retained text blobs when size and nanosecond mtime match.
Normal small-file delta scans still rehash contents, preserving restored-timestamp edit
detection. Reuse can miss same-size edits with restored mtimes during a forced baseline;
fingerprints can miss middle-only edits when size/mtime and sampled edges are unchanged.
Large-file mtime changes count as fingerprint changes. Full text capture remains limited to
2 MiB per file and 16 MiB of referenced text per task. Forced-run blob cleanup uses only
remaining budget; unused blobs may remain until housekeeping removes the task. Metadata publication occurs after the scan;
a blocking filesystem operation cannot be interrupted by a cooperative wall-time check.

`effective()` only checks metadata and process identity. List/status/pending/wait and ownership
checks do not snapshot an orphan's directory or persist a stop report. Such reports say the
delta is pending until explicit stop/result/diff computes and freezes it in `.changes.json`.
The global ownership lock never contains this scan. Live dashboard scans are separately
bounded; unreconciled dead tasks show unknown counts without scanning.

Locks record PID/start stamps and retire dead-owner generations by atomic rename before
cleanup. A persistent one-byte `.lock.d.reap` file serializes reapers using OS locks, which
release on process death. Live or unidentifiable holders are retained; timeout errors identify
known holder PIDs and liveness. Failed retirement cleanup may leave a `.retired.*` directory
without preventing acquisition. Avoid mixing older and newer launchers in one active state
directory during rollout; existing baseline layout and provider sessions need no migration.
The comparison policy changes for pre-fix baselines: previously captured paths that are now
ignored can appear deleted, and switching a large file from a full hash to a fingerprint can
appear modified. Start a fresh task baseline after rollout to compare under one policy.

Merge verification on Windows/Python 3.14 retains the original benchmark thresholds. The final
run passes seven of nine gates; the process-count gate expects 60 processes for 30 tasks but observes
60 Python processes plus 60 console hosts. The benchmark launches both owners and providers
through the provider-console helper, so upstream's shared hidden consoles add hosts to its
raw inventory. This fixture/accounting mismatch remains explicit; hidden-console behavior
and the process budget have not been weakened.
The waiter reports zero audited spawns, but the final sampler sees one new child during
startup (the earlier run saw none). Delayed console-host creation is consistent with this
observation, but the benchmark does not retain that child's identity; this gate remains
unresolved rather than being relaxed.

## Phase 2B acceptance

Phase 2B keeps every existing budget unchanged. Reproduce from this clone with
`python tests/bench_agent.py --scratch D:/Temp/agents-ux/bench --out D:/Temp/agents-ux/bench/acceptance-final.json --check`.
The Windows acceptance uses 200 completed tasks plus 30 running fake providers, five samples,
and CI margin 1. All nine gates pass. Evidence includes the copied runtime fingerprint,
process inventory and cleanup result; budget-defect proofs catch 9/9 planted violations at
`D:/Temp/agents-ux/bench/budget-defects.json`.

| Measurement | Phase 2A | Phase 2B |
|---|---:|---:|
| Warm list | 48.093 ms | 76.449 ms |
| Warm status | 0.586 ms | 1.172 ms |
| Warm pending | 48.541 ms | 76.442 ms |
| Idle wait, one CPU core | 0.15572% | 0.31104% |
| Idle wait child spawns | 0 | 0 |
| Python startup median | 48.687 ms | 59.737 ms |
| 11 MiB log tail peak traced allocation | 198,864 B | 198,862 B |
| Task owners | 30 | 30 |

The compact digest and final answer remain available after raw-log pruning. Raw writes use a
locked tail writer capped at 2 MiB by default, trimming with half-cap slack to avoid rewriting
the tail on every line. Only `--log` retains the full provider stream. State reads perform
lazy TTL cleanup without a timer process; running tasks and persistent logs are protected.
Final-answer reads stream in chunks. Empty-change results avoid scanning unrelated tasks;
dashboard refresh shares a bounded workspace scan across tasks; Git candidate enumeration
spawns a hidden helper for Git workspaces. Baselines copy bounded text once at start; git uses `--no-optional-locks`,
and directories without a git marker avoid invoking git.
Baseline scan costs are bounded independently of command polling budgets.

The earlier Phase 2A measurements and platform limitations below remain historical evidence.

The Python core removes Git Bash forks from state reads, polling and watchdogs. Each running task has one Python owner plus its provider tree. Windows providers start hidden, detached and suspended, join a Job Object before executing, and inherit a launcher lifetime job. Both jobs use `KILL_ON_JOB_CLOSE`; POSIX owners use a separate process group. Prompts go through a UTF-8 file, avoiding shell encoding and command-line limits.

The migration keeps the thin `agent.sh` entry point for Linux/macOS and existing scripts. PowerShell and cmd invoke Python directly. A PowerShell rewrite would add Windows-only behavior and startup overhead. Git Bash on Windows has expensive forks, has failed under memory pressure, may resolve through WSL, and makes hidden launch/tree cancellation harder to guarantee.

## Reproduce

Run from the worktree after freezing its runtime sources. The benchmark copies the core and fixture dependencies to an isolated snapshot before starting tasks; it never calls a provider service or changes the live checkout.

```powershell
python tests/bench_agent.py --out D:/Temp/agents-core/bench/core.json --check
python tests/bench_agent.py --engine legacy --root D:/Temp/agents-core/baseline `
  --baseline-timings D:/Temp/agents-core/baseline/timings.json `
  --out D:/Temp/agents-core/bench/baseline-runtime.json --repeat 1
```

The legacy root must be a separate `git archive main` snapshot. The baseline was captured from `main:agent.sh` under `D:/Temp/agents-core/baseline`; neither the live checkout nor its active scripts were used. All state and provider work directories are under `D:/Temp/agents-core/`. On other operating systems, the default scratch directory is under the system temporary directory.

Defaults are 200 completed task fixtures plus 30 real task owners/providers. Completed entries use the compatible `.meta`/`.log` layout. Each running fake provider blocks in its own directory, producing a session and partial output. The benchmark measures CLI process startup separately from warm in-process command dispatch. It records medians over five core command samples and preserves output, timings, source fingerprint and process inventory in JSON.

## Wave nxa1 scale work (2026-12-09)

| Mechanism | Behaviour |
|---|---|
| Active-task registry (`store.active/`) | Launch preflight / ownership checks read only live tasks (`active_tasks()`); full `store.scan()` remains for listings. Measured on a 2,000-settled synthetic store: `guard_ownership` 4.81 ms (best) vs full-scan proxy 3744.9 ms |
| Baselines | Default: shared content-addressed blob store for every directory (`blobstore/<2>/<sha>`, no fsync, stat-reuse deltas), mtime GC via `clean`. Git-tree baselines (`HEAD` + temp-index `git write-tree`, zero blob copies, no `.baseline.files/`) are opt-in with `AGENT_GIT_TREE_BASELINE=1` |
| Hot write path | Heartbeat fields go to lock-free `NAME.live.json` (≥1 s cadence); `.meta` is rewritten only on state transitions — heartbeat meta writes measured 2/s → 0. Activity rows coalesce (kept-open fd), one JSON parse per provider line |
| Dialog journal | Append-only `NAME.dialog.jsonl` (contract C1) survives the 2 MiB raw-log tail trimming; GUI chat and handoff read it |
| `wait` | Native Toolhelp32 process snapshot (`windows.processes()`, 45 s cache in views), cmdline on demand; observe-only by default (`--own` to own) |
| Admission | `AGENT_MAX_RUNNING` env or config `max_running` caps concurrent runners; excess tasks sit at `state=queued` |
| Disk | `clean --space` reports settled bulk by kind; `--free` deletes (never live tasks/undelivered inboxes). Auto-clean off by default (`AGENT_AUTO_CLEAN_DAYS`/`auto_clean_days`, hourly-throttled) |

## Measurements

Windows, Python 3.14.5, 2026-10-07. These are observations on the development machine, not portable latency guarantees. Bash cold timings use 200 completed tasks; the final core snapshot adds 30 running tasks. Cold includes process startup; warm is direct dispatch with imports loaded. Core medians use five samples, except mutating `stop`, which uses one per path.

| Command | Bash main cold, seconds | Python core cold, seconds | Python core warm, seconds |
|---|---:|---:|---:|
| `list` | 5.400 | 0.208 | 0.048093 |
| `status finished-000` | 7.143 | 0.187 | 0.000586 |
| `pending` | 185.956 (exit 1) | 0.196 | 0.048541 |
| `last finished-000` | 0.763 | 0.155 | 0.000560 |
| `wait finished-000` | 2.850 | 0.160 | 0.001002 |
| `peek finished-000` | unavailable | 0.179 | 0.000847 |
| `result finished-000` | unavailable | 0.121 | 0.000684 |
| `send` while running | unavailable | 0.178 | 0.004816 |
| `stop` while running | unavailable | 0.253 | 0.127407 |

The `pending` exit of 1 is the archived Bash command's observed result, not a successful exit silently reclassified. Original evidence is `D:/Temp/agents-core/baseline/timings.json`, with command output alongside it. `peek`, `send`, `stop` and `result` were absent from that `main` snapshot; they cannot receive invented baseline timings.

The archived Bash run also reached 30 running fake providers. Its final native snapshot counted 200 processes (6.67 per task) and 1,816,363,008 bytes of working sets across those trees. Median owner RSS was 6,664,192 bytes. A previous sequential wave took about 150 seconds from first to last task start; the final five-task batches took 57.589 seconds. `wait --timeout 10` exceeded a bounded 100-second observation in one attempt; the final attempt hit Windows paging-file exhaustion (`WinError 1455`) before the wait process could start. Owned wrappers were stopped and no more Bash stress attempts were made. Consequently, baseline idle CPU/spawn rate is unavailable, with the failure retained in `D:/Temp/agents-core/bench/baseline-runtime.json`.

| 30 running tasks | Bash main | Final Python core |
|---|---:|---:|
| Time to start all tasks, seconds | 57.589 | 6.900 |
| Native processes including fake providers | 200 | 60 (exactly 2 per task) |
| Median owner RSS, bytes | 6,664,192 | 22,874,112 |
| Sum of tree working sets, bytes | 1,816,363,008 | 1,138,532,352 |
| Idle wait CPU, seconds / elapsed seconds | unavailable | 0.015625 / 10.03393 |
| Idle wait CPU, one core | unavailable | 0.15572% |
| Child spawns during observed wait | unavailable | 0 audited, 0 sampled (10 s; 0/min rate) |
| Empty Python startup median, seconds | unavailable | 0.048687 |
| 11 MiB log read, seconds / traced peak bytes | unavailable | 0.010521 / 198,864 |

The Python owner has higher individual RSS than Bash, while its task tree has fewer processes and a smaller summed working set. Working-set sums include shared pages and describe this fixture run, not private physical memory. The final core gate run passed all nine checks at CI margin 1, with no eager heavy imports and no surviving owned wrappers after cleanup. Its source fingerprint is `bf32c79a4331d08f5cbf212c621c0c3ceb1efb7059543f72469f954aadd67caa`; exact measurements and executable/parent/PID-generation inventory are in `D:/Temp/agents-core/bench/core-final.json`.

The first core snapshot failed two checks: 120 native processes for 30 tasks, and 1.59% CPU including final answer formatting. A native image/parent inventory proved that `CREATE_NO_WINDOW` allocated an invisible `conhost.exe` for each Python owner and provider on this machine. A flag probe showed `DETACHED_PROCESS | CREATE_NO_WINDOW` removed those hosts and still produced zero visible windows. The core now uses that combination with hidden `STARTUPINFO`; jobs and control events handle cancellation. Windows ignores `CREATE_NO_WINDOW` when detached, while explicit standard handles preserve prompt/output pipes. The opt-in terminal mode retains its process group. [Microsoft process creation flags](https://learn.microsoft.com/en-us/windows/win32/procthread/process-creation-flags).

PowerShell helpers are an executable-specific exception: Windows PowerShell5.1 exited0 without executing a simple `[Console]::WriteLine('ECHO')` when detached on this host. `hidden_kwargs(..., executable=...)` and provider `spawn` therefore use `CREATE_NO_WINDOW` plus hidden `STARTUPINFO`, without `DETACHED_PROCESS`, for `powershell.exe`/`pwsh.exe`. A real helper-output regression and an argv-propagation mutation prove that it executes. Python and the measured Codex/OpenCode provider roots retain detached launch behavior; a PowerShell helper may have an invisible console host in its own tree.

The wait benchmark reports the idle phase up to the timeout notice separately from final answer formatting, retaining both total CPU and duration for comparison. The original failure is preserved in `D:/Temp/agents-core/bench/core-initial-failed.json`; native tree/flag probes are in `bench/probe/`. Budgets were not raised.

A later compatibility audit added tracked-wait ownership. Its first benchmark regressed to 1.0827% idle CPU because it opened waiter locks for all 30 ordinary foreground tasks. The core now checks eligibility before opening those per-task locks and rechecks eligible tasks under the lock. That failure remains in `core-audit-wait-failed.json`, with a separate optional diagnostic profile in `core-wait-profile.json`; the earlier passing snapshot is `core-pre-audit-pass.json`. The final run includes registration/setup in the idle measurement and takes 0.046875 CPU seconds over 10.33599 seconds including answer formatting. The preceding pass before the PowerShell helper correction is retained as `core-pre-powershell-pass.json`.

## Budgets and measurement limits

`--check` enforces the following budgets. It prints both the nominal limit and the selected CI margin; the local acceptance run uses margin 1. CI may set `--ci-margin 3` for noisy shared hosts without changing the reported measurements.

| Check | Nominal limit |
|---|---:|
| Warm `list` with 200 completed + 30 running tasks | <0.5 s |
| Warm `status` | <0.15 s |
| Warm `pending` | <0.5 s |
| Idle `wait` observing 30 running owners | <1% of one CPU core |
| Child process creation by idle `wait` | 0 |
| Python empty process startup, median | <0.25 s |
| Peak traced allocation reading an 11 MiB log tail | <1 MiB |
| Task owner processes | 1 per task, plus provider tree |

The wait worker warms imports before measuring `time.process_time()`. Its idle boundary is the timeout notice before the 30 result blocks are formatted. A Python audit hook counts subprocess/OS spawn calls throughout the entire wait, including formatting; the benchmark also samples native descendants. The audit gives an exact zero for the core's stdlib spawn paths. Legacy descendant counts are sampled every 50 ms and are a lower bound: short-lived forks between samples may be missed. Legacy owner CPU excludes missed child CPU and is not directly equivalent to the core's in-process total.

RSS comes from the Windows process memory API (Linux uses `/proc`); the benchmark records owner/tree RSS, per-task process counts, executable parents and PID-generation stamps. Provider memory belongs to the provider tree. `python -X importtime` output is retained, and importing the CLI is checked for eager `ctypes`, `subprocess`, HTTP server and runtime modules. The final import trace is `D:/Temp/agents-core/bench/core-5p_irrcn/importtime.txt`.

State listing uses one `os.scandir` pass. State updates publish a temporary file with `os.replace`; contention is per task and never a global lock. Tail reads seek from the end, and running output uses bounded chunks and incremental offsets. The 11 MiB fixture checks both the final answer and traced peak memory.

`python tests/bench_agent.py --prove-budgets --out D:/Temp/agents-core/bench/budget-defects.json` plants a violation of each of nine budget gates. All nine must fail their expected gate; this exercises latency, CPU, process creation, startup imports, log allocation and process count without changing production sources.

Window/process lifecycle verification is separate from latency acceptance. `tests/check_windows.py` provides a 100 ms sampler for fake and real engine runs; `tests/test_process_core.py` proves hard launcher death, suspended-start cancellation, descendant cleanup and closed stdout. Performance results do not prove a real engine's availability or absence of provider-created UI.

Window sampling schedules deadlines every 100 ms rather than adding a 100 ms delay after enumeration. Reports retain actual sample gaps, snapshot durations and skipped intervals when enumeration overruns the deadline; transient windows shorter than a sampling gap can still escape observation.

The final fake-provider/PowerShell window/lifecycle suite passed 27 tests and caught 27 planted defects. Its 49 samples had a median 95.066 ms gap, a maximum 110.184 ms gap and a maximum 9.180 ms snapshot duration, with no missed intervals or new visible/console windows. Evidence is `D:/Temp/agents-core/process/windows-powershell-final.json`; real-engine availability and window evidence are reported separately.

Windows Job Objects kill descendants even when the launcher is forcibly terminated. On Linux/macOS, process groups support `stop`, SIGTERM/SIGHUP and detected stdout closure, but SIGKILL or a crash cannot run Python cleanup and does not automatically kill the provider group. A later `status`/`list` detects the orphan and `stop` cancels it. Guaranteed immediate lifetime cancellation for an arbitrary POSIX provider tree would require an external supervisor; a Linux parent-death signal alone protects only the direct child, and macOS offers no equivalent Job Object. This release does not add a supervisor process, so POSIX hard-kill lifetime parity remains a limitation.
