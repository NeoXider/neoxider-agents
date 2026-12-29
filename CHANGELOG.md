# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Inspect managed Temp by task, release reviewed snapshots and clear designated cache files with CLI or stdio MCP.
- Schedule age-based housekeeping and pack timed QA frames losslessly with per-frame verification and restore.

### Fixed

- Exact-name status and revive requests now check only the named tasks, preserving filters and newest-first ordering even with large archives.

### Added

- One-response model route checks for Codex, Claude, Kimi and GLM alongside OpenCode. Model catalogues
  advertise compatible probe adapters. Each probe retains the requested and forwarded model IDs.
- **`/cycle` improvement mode.** Audit, fix and independently verify an objective across rounds.
  Available through the skill in Codex and command files for Claude Code and OpenCode.

## [0.6.1] - 2026-12-10

### Fixed

- **`--detach` for `run`/`send`/`reply`/`restart`.** Plain `run` (and `send`/`restart` to a settled
  task) owns the turn in-process and blocks until it settles, so a script launching several workers
  sequentially hangs on the first one; a `send` to a running task already returned immediately.
  `--detach` spawns the owner through the fan wrapper mechanism, prints its pid and returns after
  launch. Default foreground ownership is unchanged.
- **Transient free-pool route failures retry by default.** A prompt POST that times out against an
  overloaded shared server ("server unreachable … timed out") and `provider.no-route` ("Model
  unavailable" for a listed free model) matched no retry classifier and killed the turn at once
  (exit 126). Both now take the default transport retries (cap 5, short backoff); auth, payment,
  quota wording and unknown-model errors stay terminal.

## [0.6.0] - 2026-12-10

### Added

- **Folder-wide session delete in the GUI.** The 🗑 button on a project
  folder header (task tree) deletes every settled session recorded in that
  folder at once, after an in-page confirmation naming the folder and the
  session counts. Backed by the new `clean --dir DIR --purge --all [--json]`
  core filter (`POST /api/project/free`): live sessions are blocked and
  reported, never deleted; other folders and orphan leftovers are untouched.
  Plan: `PLAN_FOLDER_DELETE_SESSIONS.md`.

### Memory per agent: OpenCode on its shared service by default, opt-in shared servers and lean workers (measured)

Owner (2026-12-09): "each OpenCode agent takes 200-600 MB; hundreds of agents on one PC are in question." Measured
with 5 identical agents on a small task that uses tools; numbers and method are in `docs/PERFORMANCE.md`. An
independent audit (round 1) gated the OpenCode default; its findings are fixed below.

- **OpenCode tasks run on the shared OpenCode service by default; `AGENT_OPENCODE_TRANSPORT=client` opts out.**
  - **How it works.** The task owner talks to the OpenCode background service over its HTTP API instead of
    spawning an `opencode run` client per task: session and environment, `/api/event` SSE, prompt with delivery
    `steer`, permission replies, form cancel, interrupt, and reconcile from stored messages. Server events are
    re-emitted as `opencode run --format json` lines, so the output filter, dialog journal, usage and watchdogs are
    unchanged.
  - **Memory.** Per agent 232-250 MB peak becomes 22-26 MB (only the Python owner). Tokens and turn times are the
    same, measured in same-window pairs on OpenCode 2.4.0 and 2.5.0.
  - **When the per-task client is used instead:**
    - always for chat-only turns, `AGENT_OPENCODE_STANDALONE=1` and isolated runtime profiles;
    - for one turn when the service does not answer, or when its `/api/info` version is outside the supported
      2.4.x and 2.5.x; the task log then gets one `[server-transport]` line.
  - **`stop` really stops.** With the per-task client, `stop` killed the client, but the session kept running on
    the service (still `running` 20 s later). The server transport interrupts the session, which is idle within
    2 s.
  - **Never uploaded or sent:** variables whose names look secret (tokens, keys, passwords, credentials, cookies)
    are not uploaded as session variables. A plain-http server that is not on this machine is refused unless
    `AGENT_OPENCODE_SERVER_INSECURE=1`.
  - **New code:** `neoxider_agents/opencode_server.py`, the shared facade `neoxider_agents/inprocess.py`, and the
    runtime hook `provider.server_launch`.
  - **Tests:** `tests/test_opencode_server.py` has 42 tests against a fake OpenCode server: SSE drop, a lost
    outcome event, reconnect limit, error exits, stop during a blocking call, 5xx injection, two concurrent turns,
    and the version check.
- **Audit round 2 fixes in the OpenCode transport (gate for the default):**
  - **N1:** a permission request or form whose lookup or answer failed is kept and retried from the loop, and every
    probe re-lists pending permissions and forms for the session and its known descendants.
  - **N2:** a server without the job API (404/405/501) no longer blocks completion; completion checks that keep
    failing end the turn after 10 minutes with a clear error and interrupt the session.
  - **N3:** a stop during the prompt POST is honoured once the server admits the prompt: the POST's own thread
    deletes the queued item and interrupts the session.
  - **N4:** "ended without a recorded outcome" needs 3 quiet probes over at least 30 s and always interrupts the
    session. The active map is read precisely: live on 2.5.0 a session is listed `{"type": "running"}` from
    delivery until its execution ends. A stale listing of our own session after its outcome (no new
    `execution.started` within 3 s) no longer blocks.
  - **N5:** probes read only the newest page of stored messages; the full range only at settle time or after a
    reconnect.
  - **N6 (checked live on 2.5.0):** the `small_model` pin is inert on the service (no small model in its config, a
    bogus pin changed nothing); sessions carry their explicit model.
  - **N7:** AUTH and PAT count as secret words; `AGENT_OPENCODE_SERVER_ENV_PASS` passes named variables.
  - **N9:** a stream that connects after the turn gave up is closed; an `interrupted` outcome before our prompt's
    delivery never fails it.
  - **Other engines:** Codex treats a live but unhealthy app-server as "use `codex exec` this turn" and never kills
    it (N8). `AGENT_SHARED_SERVER_IN_JOB` is refused once the owner joined its own lifetime job. Lean Claude reads
    the environment its provider method sees.
- **Audit round 1 fixes in the OpenCode transport:**
  - **F1, events lost in a stream gap.** After every reconnect and every 15 s, promotion and outcome are read back
    from the server: the stored user message keeps the admission id, and the idle record is the outcome. Only the
    `server.connected` greeting is skipped.
  - **F2, sessions left running after an error.** Any exit after the prompt that did not see the session finish
    interrupts it. The reconnect budget resets after quiet periods. A resumed session that is still running an
    earlier execution is interrupted before the new prompt, so a retry never runs twice.
  - **F4, slow stop.** Calls and the subscription run on threads that the turn abandons on stop; the interrupt is
    sent from its own thread within 4 s.
  - **F5, failed lookups cached.** Failed lookups are retried instead of cached.
  - **F6, errors read as "done".** A failed check now means "not yet". The live service reports active sessions as
    objects, which is now handled.
  - **F11, stub argv.** `command()` always returns the full per-task argv.
  - **F13, smaller items.** Secret-looking variables are filtered, a plain-http remote server is refused, stop
    interrupts known descendant sessions, and a late outcome of an earlier execution no longer fails the new prompt.
- **Codex, `AGENT_CODEX_TRANSPORT=server` (opt-in).**
  - **How it works.** Turns run as threads of one shared `codex app-server` instead of a `codex exec` per task. It
    listens on a loopback WebSocket with a capability token, starts once, and is recorded in a 0600 state file;
    `python -m neoxider_agents.codex_server status|start|stop` manages it.
  - **Config.** Per-thread config replaces `--ignore-user-config`.
  - **Audit fixes:**
    - a dropped WebSocket fails every waiter (F3);
    - stop is prompt (F4);
    - the server starts outside the owner's job (F7);
    - the state file is private (F8);
    - a failed start kills the whole process tree (F9);
    - several health probes run before any replacement, and the writer-lock wait is kept on the exec fallback
      (F12);
    - secret-looking variables are filtered out (F13).
  - **Not yet measured live:** Codex usage limits reset on 2026-12-10 at 15:08.
  - **Tests:** `tests/test_codex_server.py`, 35 tests.
- **Kimi and Devin, `AGENT_<ENGINE>_TRANSPORT=server|inprocess` (opt-in).**
  - **How it works.** `server` shares one `<engine> acp` per (engine, model, flags) through a local host
    (`neoxider_agents/acp_host.py`). `inprocess` drops the per-task Python adapter.
  - **Measured on Devin with 5 agents:** per agent 159-207 MB drops to 19-26 MB, plus one host of about 200 MB.
  - **Audit fixes:**
    - stop is prompt (F4);
    - the host starts outside the owner's job (F7);
    - the discovery file is private (F8);
    - an initialize deadline applies and a failed start kills the engine tree (F9);
    - each owner gets its own bounded writer queue (F10);
    - the turn connects lazily, pre-auth input is bounded, redirector pids are accepted, and the idle exit no
      longer races new owners (F13).
  - **Tests:** `tests/test_acp_shared.py`, 28 tests.
- **Shared servers survive a forced stop of the owner that started them.** `neoxider_agents/shared_servers.py`
  starts them with `CREATE_BREAKAWAY_FROM_JOB` and records them in `~/.claude/neoxider-shared-servers`, and
  `kill_tree` skips them when it walks an owner's descendants. The owner's lifetime job now allows explicit
  breakaway. When the enclosing job forbids breakaway, as some agent shells and IDEs do, the turn uses the
  per-task path. `AGENT_SHARED_SERVER_IN_JOB=1` instead accepts that enclosing job's lifetime. Tests:
  `tests/test_shared_servers.py`.
- **Claude Code, `AGENT_CLAUDE_LEAN=1` (opt-in, only MCP changes).**
  - **What it does.** A lean worker starts only the MCP servers named in `AGENT_CLAUDE_LEAN_MCP` (default none).
    They are copied from the user's own Claude config for the task directory into a private
    `--strict-mcp-config` file, and an unknown name fails before launch.
  - **What it leaves alone.** Settings of every scope, permissions, hooks, plugins and skills stay as they are. The
    earlier `max` level and the nonessential-traffic variable were dropped, because they removed tools, skills and
    commands.
- **Junie (opt-in).**
  - **`AGENT_JUNIE_LEAN=1`:** caps the JVM (`-XX:+UseSerialGC -Xmx512m -XX:MaxMetaspaceSize=256m`) and reuses
    `junie list-models` for a day instead of starting a second JVM before every turn. Measured together with
    `AGENT_JUNIE_LEAN_MCP=none`: per agent 644-829 MB becomes 505-526 MB peak, and turns were not slower in a
    same-window pair.
  - **`AGENT_JUNIE_LEAN_MCP=none|names`:** controls MCP servers on its own.
  - **Tests:** `tests/test_lean_workers.py`.

## [0.5.0] - 2026-12-09

### Wave nxa1 (2026-12-09): stable at hundreds of agents, clean workdirs, handoff between harnesses

Built in `/teams` mode by four teams on `openrouter/meta/muse-ember-1.1:free`, from a Fable 5.2 audit of HEAD `4f8be14`.

- **Follow-ups reach every harness without an error.** `send` on a live task steers into the running turn where the
  engine allows it (Claude, GLM: stream-json input, the step is not killed; `steered (#N)`), else interrupts and resumes
  (Codex, OpenCode, Kimi, Devin), else queues for the end of the turn (Junie, Gemini, or before the session id exists:
  `queued (#N) task=NAME delivers when the current turn ends`). Before, Junie and Gemini refused with an error.
  `--interrupt` forces an interrupt (`--now` is its alias); `AGENT_NO_STEER=1` disables steering. A send no longer reports
  "could not confirm" after the message is durably queued; a send to an orphaned task stops the orphan first instead of
  starting a second provider on the same session; re-running a name with undelivered messages is refused; `stop` waits for
  a live owner to record its own stop. Tests: `tests/test_send_semantics.py`, `tests/test_steering.py`.
- **Nothing lands in the project root.** Workers keep notes, logs and captured output in
  `<workdir>/.neoxider_agents/scratch/<task>/`; the folder carries a `*` `.gitignore`, and also holds `progress/`
  (opt-in `--progress`, was `PROGRESS.<task>.md` in the root), `handoff/`, `waves/<wave>/` and `ledger/<task>/`.
  `neoxider workspace tidy DIR` moves old `PROGRESS.*.md` files in. OpenCode chat-only runs stage `<cwd>/opencode.json`
  for the turn only when it is absent and remove it afterwards (OpenCode 2.4.0 reads agents only from that file).
  The stray `bin/%SystemDrive%/` folder came from a child environment without `SystemDrive`; the allow-list now keeps
  the Windows system variables. Tests: `tests/test_workspace.py`, `tests/test_ux_storage.py`, `tests/test_launchers.py`.
- **Scale.** Launches check an active-task registry instead of scanning every task ever created (ownership check 4.8 ms
  on a 2,000-task store, was about 3.7 s); `status --active`/`top` take no workspace snapshot; `wait` uses a native process
  snapshot and is observe-only (`--own` keeps the old ownership); git baselines are a `write-tree` (no file copies; the
  owner's store held 5 GB of copies), non-git ones share a content-addressed blob store with GC; heartbeat fields moved to
  `NAME.live.json` (meta is rewritten only on state changes: 2 writes/s per streaming agent -> 0); activity rows are
  coalesced through a kept-open writer; admission control `AGENT_MAX_RUNNING` / `config set max_running N` queues extra
  tasks (`state=queued`). Dead owners are reconciled to `stopped` once instead of being re-read forever.
  Tests: `tests/test_scale.py`, `tests/test_cleanup.py`.
- **Disk space.** `neoxider clean --space` reports the state dir by kind (baselines, raw logs, activity, journals,
  leftovers); `--free` deletes the chosen kinds for settled tasks (never live tasks or undelivered inboxes; journals only
  when chosen). Auto-clean is off by default: `AGENT_AUTO_CLEAN_DAYS` or `config set auto_clean_days N`, at most once per
  hour, keeping meta, answer and the dialog journal. Tests: `tests/test_space_cli.py`, `tests/test_config_keys.py`.
- **Stable chat.** Each task writes `NAME.dialog.jsonl`, an append-only conversation journal that survives raw-log
  trimming; the GUI fetches only new records (`/api/dialog?after=`) and reconciles the DOM by key, so streaming no longer
  flickers, loses selection or jumps; tool calls, thinking and the activity log stay collapsed; user bubbles drop the
  wrapper suffixes; a sent message shows at once and keeps its text until accepted; the send button says whether it
  steers, interrupts or delivers after the turn. Fleet lists live tasks first without the 2,000-entry cap; `/api/tasks`
  pages with an ETag; every request checks the Host header in tokenless loopback mode. Storage panel: sizes, dry-run
  preview, free, auto-clean setting.
- **Session handoff between harnesses and models.** `neoxider handoff SOURCE --to ENGINE[/MODEL[/EFFORT]]` (or
  `--session ID` for a Claude Code or Codex session) writes a budgeted file to `.neoxider_agents/handoff/` (source pointer,
  objective, the last 30 user and agent messages without tool noise, changed files, git state, undelivered messages) and
  starts the new task with a short prompt that points at it; both tasks are linked. GUI: Transfer… in the chat header.
  Tests: `tests/test_handoff.py`.
- **`/ultra` and `/teams`.** Command files under `commands/` (Claude Code, OpenCode); the skill description names both
  triggers; teams mode documents the lead mechanics measured in this wave (detached `fan`, poll `status`, keep the turn
  alive, brief and REPORT templates, canary team, quota pause, numeric stop rules); `swarm plan` estimates from measured
  runs; scripted `ultra run` is marked not implemented.

- **Teams mode (`/teams`): lead-orchestrated squads.** A new standing mode in SKILL.md + `docs/TEAMS_MODE.md`: the root orchestrator owns the objective, cross-team contracts and shared gates, launches one **team lead** per team (default 5 teams × GD/Designer/QA/Developer×2), and each lead orchestrates its members via mailbox briefs and `send`, deciding in-team questions itself. Codifies the measured rules of the 2026-12-09 live run: delegated decision authority (centralization idled 3 of 5 leads), always-busy staffing with honest named gates only, mailbox-file reports (chat-only reports are a procedural FAIL), per-wave reviewer/verifier gates, and the single-checkout `--strict-owns` override of the worktree default. Trigger phrases: `/teams <objective>`, `teams: <objective>`, "teams mode", "режим команд".

- **Silence watchdog is opt-in.** `AGENT_SILENCE_SEC` defaults to `0` for native and legacy launches. Fleet shows quiet live tasks as running while the watchdog is off.

- **`send --if-running`: queue into a running turn or do nothing.** A plain `send` to a settled task resumes it, which is wrong for a scheduler's notice (LogicAtlas tells a running agent to wrap up for a soft pause). With `--if-running` the task state is checked under the inbox lock: a running or idle task gets the message queued (`queued (#N)`, delivered after the current turn), anything else returns 3 and enqueues nothing. Tests: `tests/test_agent_core.py`.

- **Codex limits are re-checked and work resumes on its own.** On 2026-12-03 Codex lifted a weekly limit days before the stated reset, yet the team stayed idle for hours: a newer answered session whose `rate_limits` carried no windows (a credits plan logs `primary`/`secondary` as null) was skipped, so the old "try again at" refusal kept reading `limited`; the re-check interval was an hour; and nothing re-probed the limit recorded in `limits.json`. Now any answered turn newer than the refusal lifts it (answered = the turn spent tokens, `info` set, or reported windows; a refused turn logs its own token_count with `info` null, which does not count; a `rate_limit_reached_type` still caps), `AGENT_LIMITS_RECHECK_MIN` defaults to 10, `--probe` is safe to poll (no call while the last turn answered, at most one per interval, the answer stamped in `codex-probe.json` next to `limits.json` and trusted over an older refusal), an answering probe clears the recorded Codex refusal, and `revive` runs the same throttled probe before skipping a Codex task as limited (only an answer newer than the recorded refusal counts; `--dry-run` never probes or clears), so `revive --watch` resumes. Concurrent pollers share one probe: the stamp is taken before the call. Tests: `tests/test_limits.py`.

- **Codex and Junie token usage is counted once, with an API-equivalent price.** `codex exec --json` puts the thread's running total since the session began into `turn.completed` (it survives `exec resume`), and Junie's `result` `llmUsage` is likewise the whole session so far; neoxider added that total after every turn, so a task's `usage`/`tokens` in `result`, `status`, `top` and the GUI grew with every follow-up: a 21-turn Codex GDD task showed 516.9M input and 651K output tokens where Codex recorded 266.5M and 252K (another: 63.5M vs 13.6M), and Codex turns stopped before `turn.completed` (`send --now`, watchdog) added nothing. These tasks now keep the latest total per provider session (`usage_sessions_json`) and show their sum. The total comes from the provider's own per-request records: a Codex rollout's `token_count` events (`~/.codex/sessions/YYYY/MM/DD/rollout-*ID.jsonl`, `archived_sessions`, the task's `--isolate-runtime` `CODEX_HOME` first; the UUIDv7 id names the day folder) including `reasoning_output_tokens` and `total_tokens`, or the `LlmResponseMetadataEvent` rows of `~/.junie/sessions/ID/events.jsonl` (every agent); the turn's reported total is the fallback. The same records price every request at OpenAI API Standard list prices (`neoxider_agents/pricing.py`, as of 2026-12-03: gpt-6.2-sol, gpt-6.1-sol, gpt-6.2-astra, gpt-6-luna, gpt-5.6-luna; the long-context column above 272K input per request; `AGENT_API_PRICES` JSON adds or replaces models): `result --json` adds `api_equivalent_usd`, `api_prices` (and `api_unpriced_requests` for models without a price) plus a `catalog_estimate` cost fact, plain `result` prints a `usage:` line, and `status`/`top` show `~$` in COST USD when the provider reports no cost or 0. An estimate, not a bill. `result` always recounts; `status`/`top` recount once a task an older neoxider summed. Other engines keep per-turn sums. Tests: `tests/test_running_usage.py`.

- **`sessions` finds the session to hand over.** `neoxider sessions [QUERY] [-e neoxider|claude|codex|all] [--since 30d|all] [--project TEXT] [--role all|user|assistant] [--regex] [-n N] [--json]` lists recent sessions newest first (neoxider tasks, Claude Code transcripts under `~/.claude/projects/*/`, Codex rollouts under `~/.codex/sessions/**`), one row each: engine, last activity, message count, the id `transcript` accepts, title (Claude's `custom-title`/`summary`, a task's first prompt line) and working directory. With QUERY it is a case-insensitive search (literal, Unicode letters included; `--regex` for a pattern) over exactly the text `transcript` keeps: user and assistant messages, never tool output, thinking, `<system-reminder>`-style wrappers or developer messages. Sessions are searched newest first and the scan stops at N matching sessions (`-n 0` searches everything in scope); those are ranked by hits then recency, each with up to two ±60-character snippets and the exact follow-up command (`neoxider transcript --session ID -e claude -n 40`). Files older than `--since` (default 30 days) are not opened; whole 16 MB chunks without a raw hit are skipped before any line is split or decoded, and only hit lines that `transcript`'s line classes mark as messages are parsed (its readers now share that byte-level classifier, `transcript.classify`). `--regex` cannot run on raw bytes, so it runs on the lines classified as messages only. Measured on this machine (7.6 GB of sessions in 30 days): `sessions "Junie" -n 5` 6 s, a 10-row listing 2 s; a query found nowhere reads everything in scope (64 s), so narrow it with `--since`, `-e` or `--project`. Read-only, no locks; titles and snippets are stripped of control characters and escape sequences. Tests: `tests/test_sessions.py`.

- **No per-turn wall-clock deadline by default.** `AGENT_TIMEOUT_SEC` now defaults to `0` (off) instead of 1800 s. Active hands-on turns were killed at 30 minutes with `step watchdog timeout` (exit 124) while still producing output. Set `AGENT_TIMEOUT_SEC` to cap a turn explicitly. The Codex resume writer-wait keeps its own 30-minute ceiling (`AGENT_CODEX_WRITER_WAIT_SEC`, else a positive `AGENT_TIMEOUT_SEC`, else 1800 s).

- **Junie and Devin default to maximum thinking.** A bare `-e devin` runs `swe-2-flash-max`; a SWE id without an effort gets `-max`, `-f` replaces an effort already in the id (`swe-2-flash-high -f max` → `swe-2-flash-max`, it used to become `swe-2-flash-high-max`), `-lightning` stays last, and other families keep the effort they name. A bare `-e junie` runs `junie-lite`, and without `-f` the adapter asks `junie list-models` for the model's highest effort (`high` for Junie Lite) and passes it as `--effort`. SKILL.md records the 2026-12-03 measurements (GDD audit, Goods Sort solver on 37 hidden levels) behind "Devin for depth, Junie for bulk". Tests: `tests/test_new_engines.py`.

- **`transcript` hands one session's conversation to another agent.** `neoxider transcript NAME [-n N] [--role all|user|assistant] [--md|--json] [--max-chars N] [--out FILE]` prints a task's launch prompt (`NAME.original.prompt`), every `send`/`reply` follow-up with its delivery state from the receipt journal (`delivered`, `queued`, `attempting`, `unknown`; queued text comes from the inbox) and each turn's final answer as the output filter wrote it after the `---------- output ----------` marker of that turn in `NAME.log` (`NAME.answer` for the newest one), oldest first. Follow-ups an interrupted turn re-delivered appear once; answer times come from the activity journal's `end` rows. When the raw log was trimmed (`AGENT_LOG_MAX_BYTES`) or pruned (`AGENT_LOG_TTL_HOURS`), the header says so and lost follow-up text is marked, never invented. `transcript --session PATH_OR_ID [-e claude|codex]` reads a Claude Code transcript (`~/.claude/projects/*/ID.jsonl`, honours `CLAUDE_CONFIG_DIR`) or a Codex rollout (`~/.codex/sessions/**/rollout-*ID.jsonl`, `CODEX_HOME`) by path, id or unique id prefix, keeping only human-written user text and assistant text: tool calls and results, thinking and reasoning, system/developer messages, `<system-reminder>`, `<task-notification>`, AGENTS.md/`<environment_context>` wrappers, sidechain (subagent) records and image data are dropped, slash commands read as `/name args`, and consecutive assistant texts of one turn form one message. Defaults: `-n 30` (0 = all), Markdown with a short header (source, engine, model, state, cwd, shown/total) and `### user · 2026-12-03 05:40 · #2 delivered` blocks; `--json` prints `[{role, at, text, state?, sequence?}]`; `--out` writes UTF-8. Strictly read-only: it reads metadata without the pruning `Store.read`/`scan` paths and takes no locks. A 230 MB Claude transcript reads in about 6 s (raw-line prefilter). Tests: `tests/test_transcript.py`.

- **Junie tasks run through Junie's non-interactive CLI instead of its ACP server.** Junie's ACP server logs in, then refuses every prompt with "No models are currently available for submission" on accounts without an IDE licence (Junie Lite included), so every `-e junie` task ended at exit 126 while the same account worked in Junie's own terminal. `neoxider_agents/junie_cli.py` runs `junie --input-format text --output-format json-stream --skip-update-check --project DIR` with the prompt on stdin (never on argv) and re-emits Junie's events in the ACP shape the output filter already reads: `session` → session id and resume hint, each `step` → activity, `result` → final answer plus usage and cost from `llmUsage`. A follow-up (`send`/`reply`) passes `--session-id`; the earlier turn's steps Junie replays are skipped by timestamp. A non-zero exit reports Junie's own failure line (or the available model list for a wrong `-m`) as the task reason, and a run without a `result` event fails instead of passing empty. `-f/--effort` now reaches Junie as `--effort` (it was dropped, so models ran at their default `low`), and the JVM writes UTF-8 (`JAVA_TOOL_OPTIONS`), so Cyrillic output is no longer mangled. On this account `junie list-models` lists every model but only `junie-lite` (GPT-6 Luna, cost 0) is usable. Verified live: a GDD audit task with `-e junie -m junie-lite -f high`. Tests: `tests/test_new_engines.py`.

- `limits` reads Claude Code too: `limits -e claude [--json]` returns the newest `rate_limit_event` Claude printed into a Claude task's raw stream log (`NAME.log` under `AGENT_CLI_LOGS`; `glm` tasks skipped), with each reported window (`five_hour`, `seven_day`) as used percent (from the `utilization` fraction), `resets_at` and local `reset`, plus the request `status`, the source log, task and `seen_at`. A capped or `rejected` window, or a Claude refusal recorded after the reading, reads `limited`; a window whose reset has passed is marked `stale`, and a reading whose every window has reset is `stale` with state `unknown`. OpenCode and the other engines record no usage windows locally (free OpenCode routes only refuse once limited), so `limits -e ENGINE` reports the last refusal recorded in `limits.json`, or says none was. A bare `limits` lists codex, claude and opencode (plus any engine with a recorded refusal; `--json` prints `{"engines": [...]}`) and keeps the codex exit code; `limits -e codex` output is unchanged. `--probe` stays codex only. Tests: `tests/test_limits.py`.

- `limits` no longer trusts a stale refusal: a successful turn logged after the "try again at" line makes it stale, a window whose own reset has passed no longer counts as capped, and `--probe` re-checks an old refusal every `AGENT_LIMITS_RECHECK_MIN` minutes (default 60) even before the stated reset, because a provider can lift the limit early. `--force` probes at once. Seen live: Codex said "try again at Dec 3rd 4:31 PM" yet answered again the same morning, while `limits --probe` kept skipping. Tests: `tests/test_limits.py`.

- Claude Code's `{"type":"system","subtype":"api_retry"}` backoff notice no longer stops a task: Claude repeats the request itself (up to its `max_retries`), and a real failure still arrives as an error result. The watchdog treated the notice's `"error": "unknown"` field as a provider failure, so busy unattended runs ended with `error unknown`, exit 126, after the first transient API hiccup. Activity logs now show it as `retry`. Test: `tests/test_claude_api_retry_signal.py`.

### Fixed

- Diagnostic cleanup verifies process identities after its polling budget expires.
  This avoids stale descendant-cleanup warnings after a successful reap.

- Python `send --now` retries control-file polling after Windows sharing violations and can
  interrupt retry backoff. It resumes the same session with the pending inbox and the interrupted
  delivery batch, and reports when the owner cannot confirm the handoff. Queued `-m` and `-f`
  apply to the delivering turn and appear in `status`. Tested with a fake Codex subprocess.

- A task that used up its automatic network retries keeps the provider's own error as its reason: only the retry note
  was left (`transient network transport failure; gave up after 5 automatic retries`), so a TLS handshake failure was
  recorded with category `unknown` instead of `tls`. This had kept CI red on every platform since the retries landed.

### Added

- **Devin and Junie engines.** `-e devin` runs Cognition's Devin CLI and `-e junie` JetBrains' Junie CLI, both through
  their ACP servers (`devin acp`, `junie --acp=true --skip-update-check`). The ACP client Kimi used is now shared
  (`neoxider_agents/acp.py`, `python -m neoxider_agents.acp --engine ENGINE`): the prompt travels inside JSON-RPC,
  never on argv; messages, tool calls and the session id stream back, `send`/`reply` resume the session, and
  permission prompts are approved for unattended work and refused for chat-only runs. On Windows the managed
  `junie.bat` shim is resolved to the versioned `junie.exe` it would start. Devin's INFO span logging is muted with
  `RUST_LOG=error` unless set. Verified live with Devin 3000.15.14 (`ask -e devin` → done, session saved); Junie
  26.11.4 answered over ACP but its account had no model available, which now classifies as an access failure.
- **`glm` engine: the Z.ai GLM Coding Plan.** Z.ai ships no headless CLI that bills the plan (its ZCode CLI mints a
  pay-as-you-go key in `-p` mode), and documents Claude Code with its Anthropic-compatible endpoint instead. `-e glm`
  runs Claude Code with `ANTHROPIC_BASE_URL=https://api.z.ai/api/anthropic`, the key from `ZAI_API_KEY` (or
  `GLM_API_KEY`) and GLM models (`glm-5.3` default, `flash` → `glm-5.3-flash`), set on that process only and with its
  own `CLAUDE_CONFIG_DIR`, so the owner's Claude Code login, settings and history are never redirected.
- **`neoxider install ENGINE...` and `neoxider update [ENGINE...|--all]`.** Install an agent CLI by its vendor's route
  (official installer script, or npm with `--method npm`), or update every installed one the way it was installed:
  npm under npm's global prefix, else the CLI's own self-update (`claude update`, `kimi upgrade`, `opencode upgrade`,
  `devin update`, `junie update`, `codex update`) when its `--help` lists it, else the vendor installer again. Every
  command is printed before it runs; `--dry-run` prints the plan only. `glm` installs and updates Claude Code.
- `lazy_gate.py`: a start-on-demand gate for the OpenAI bridge. It listens on the public port (for example 8801) and starts the real `openai_server.py` on a private port (default public + 10000) the first time a client connects, waits until `/v1/models` answers, then pipes the bytes both ways (streaming and keep-alive unchanged). The backend is started detached, a backend that already runs is reused, and a backend that died is started again by the next request; a backend that cannot start answers 503 `gate_unavailable`. `--idle-exit MIN` optionally stops the backend after MIN idle minutes. Example: `python lazy_gate.py -p 8801 --backend-port 18801 -- -m opencode/hy4-flash-free --name neoxider-api`. Tests: `tests/test_lazy_gate.py`.

- `wait` also sees a foreground OpenCode command (logged only when it completes, run under the shared pty daemon): a long job the daemon started within seconds of the task's last log write counts as the task's own, so a running release build is no longer stopped as a hang.

- `wait` does not stop a quiet worker when the Windows process table cannot be read (the query timed out under a Unity build and a waiting release build looked hung); the query timeout is now 90 s.

- `wait` no longer treats a worker that waits on its own build, test run or shared-slot queue as hung: a live job (background shell PID from the log, descendant, or a process naming the task directory or a logged `workdir`) suppresses the stop-and-resume and delays the alert to `AGENT_STALL_JOB_ALERT_SEC` (default 3600 s). The resumed turn after a stall now runs detached; before, it was stopped as "launcher stopped" the moment the wait that resumed it exited.

- `wait` resumes a task that ended its turn while its own build or test run is still going (`AGENT_LEFTOVER_CONTINUE`, Windows), instead of reporting it done.

- `wait` now alerts on a hung worker: no new log output for `AGENT_STALL_ALERT_SEC` (default 300 s) ends the wait with rc=5 and `STALLED task=… silent=…s`; the worker keeps running. Before alerting it stops the hung task once and resumes it with a continue message (`AGENT_STALL_NUDGE=0` to disable).

### Added

- `AGENT_OPENCODE_STANDALONE=1` runs `opencode run --standalone` when the CLI advertises the flag, so an MCP server
  started for the task sees the task's environment. OpenCode 2.x otherwise attaches to its shared background
  service, and a LogicAtlas dispatch runner's per-agent `LA_TOKEN` never reached the LogicAtlas MCP server
  (observed live 2026-11-27 with `opencode/hy4-flash-free`: the agent fell back to an unnamed profile).
- The free-limit wait honours the provider's `retryAfterMs`: a hint above `AGENT_FREE_LIMIT_MAX_WAIT` (1800 s)
  ends the task `limited` at once with the reset time in the reason and `limit_resets_at` in meta (live
  2026-11-25: `retryAfterMs: 46283000`, 12.9 h, where four 5-20 min waits would have held every worker ~50 min
  and still failed); a shorter hint is waited exactly. `probe` now switches off every lifecycle retry
  (`AGENT_RETRIES`, `AGENT_TRANSPORT_RETRIES`, `AGENT_FREE_LIMIT_RETRIES` = 0): a `probe --timeout 120` had hung
  212 s in the free-limit wait.
- The OpenCode free tier's rolling limit (`429 provider.free-limit`, no reset time) is waited out: the session is
  retried after 5, 10, 15 and 20 minutes (`AGENT_FREE_LIMIT_RETRIES`, `AGENT_FREE_LIMIT_DELAY`) before the task
  ends `limited` and notifies. Nine workers had been stopped together while the route answered again two minutes
  later. Paid quotas stay terminal at once.
- Network transport faults no longer kill a task. A turn the provider ends on `provider.transport`, DNS
  `ENOTFOUND`, `ECONNRESET`, `ETIMEDOUT` or `fetch failed` is retried in the same session with backoff, for every
  engine and also for a restarted or messaged turn (`AGENT_TRANSPORT_RETRIES`, default 5; a turn that worked for
  `AGENT_TRANSPORT_RESET_SEC` gets a fresh budget). When retries run out the task ends `state=error` with
  `gave up after N automatic retries`, logs `RETRIES EXHAUSTED` and raises a desktop notification
  (`AGENT_NOTIFY_RETRY_EXHAUSTED=0` mutes it). `AGENT_RETRIES=0` switches this retry off for callers that own
  retries. Seven OpenCode team leads had died together on one DNS blip.
- OpenCode: `-f EFFORT` is folded into the model id (`provider/model#variant`) when the pinned CLI has no
  `--variant` flag, so `-f high` no longer dies with `Unrecognized flag: --variant`.
- GitHub Actions release gate for Python 3.8 and 3.14 across Windows, Ubuntu and
  macOS, including PowerShell 5.1/7, Git Bash, Homebrew Bash and zsh completion.
  The gate checks plugin metadata and runs offline suites without provider credentials.
- The Tasks tab renders unified patches from assistant diff fences and tool output with per-file
  counts, old and new line numbers, and collapsible long hunks. A compact strip above the tree
  shows active tasks, their model, age and latest activity, and opens the selected task in chat.
- OpenCode free-tier routes (`opencode/<name>-free`, `big-pickle`) now get the reduced-tool chat profile (`neoxider-freetier`) automatically for bridge/probe traffic, so `openai-server -m opencode/deepseek-v4.1-flash-free` works without `AGENT_OPENCODE_FREETIER_COMPAT=1` instead of answering `FreeTierError` 403. Routes behind the user's own OpenCode login (`opencode auth login`, OAuth or API key) are not gated and keep the strict zero-tool profile; `AGENT_OPENCODE_FREETIER_COMPAT=1|0` still forces either profile. Tests in `tests/test_providers_core.py`.
- `revive [NAME|GLOB...]` resumes settled `error`/`stopped` tasks in their SAVED session through the ordinary
  `send` path (one detached owner per task), behind safety gates: never running/idle/done/waiting, never a
  deliberate stop (exact `NAME --force` only), `--force` for ambiguous stops, auth failures and unreset limits,
  `--stale 600`, `--within 6h`, `--cooldown 300`, `--max-attempts 3`, `--limit 10`, and a scope for bulk sweeps.
  `--dry-run`, `--json` (`resumed`/`skipped`/`candidates`/`summary` with session ids) and `--watch --interval`.
  New `neoxider_agents/revive.py`; tests in `tests/test_revive.py`.
- Failure causes in `list` (`cause=`), `status`, `status --json`/`top --json`, the needs-attention line and
  `doctor`: 124 task deadline, 125 silence watchdog, 126 provider failure/limit (overloaded, rate limit, stream
  dropped, api_retry xN), certificate (VPN?), network or auth. `doctor` adds a `revive` feasibility line per
  engine window, an exit-code legend and the newest failed tasks. Tests in `tests/test_failure_cause.py`.
- Check several tasks at once. `status` now takes several names, globs (`status 'wave-*'`) and filters
  (`--active`, `--state running,failed` with the groups `active` and `failed`, `--since 2h`, `--here`) and prints one
  table instead of one detail block per call: state, short model, age, quiet time, changed files, queued
  messages, tokens, a condensed last activity, a per-state count and a `needs attention` line (failed, waiting,
  orphaned, or undelivered messages on a finished task). `--json` returns the same rows as `top --json`, `--detail`
  appends the full per-task status, `--strict` exits 3 when anything needs attention. A single plain name keeps the
  old detail view. `top`, `stop` and `wait` accept the same globs; `top` also takes the filters and re-evaluates them
  on every refresh. Globs and filters see only tasks of the current orchestrator; an exact name is always honoured.
  New `neoxider_agents/selection.py`; tests in `tests/test_multi_status.py`.
- OpenCode bridge/probe traffic can use a reduced-tool agent profile on routes whose
  provider gate refuses tool-less sessions: `AGENT_OPENCODE_FREETIER_COMPAT=1` switches
  chat-only opencode calls from `--agent neoxider-chat-only` (`{"*": false}`) to
  `--agent neoxider-freetier` (`providers/opencode/chat-freetier.json` — file reads,
  todo/goal state and web reads stay; shell, writes, edits, prompts, subagents and every
  MCP server stay off). The OpenCode free tier answers zero-tool sessions with
  `FreeTierError` 403 while the same session with this tool set is served (verified live
  2026-10-16 on `opencode/space-bunny-free`, CLI 1.19.3). Default stays zero-tool, normal
  `run` tasks are unaffected, and only the two bundled profiles are reachable, so the
  lockdown cannot be weakened to an arbitrary config through the environment.

### Changed

- Skill guidance now creates native and CLI subagents by default only for tasks estimated
  at 15 minutes or more of useful work per worker. Smaller tasks stay local; explicit worker
  requests and required independent review remain exceptions. Agent entry points and the
  paste-ready orchestrator prompt use the same gate; CLI execution and timeouts are unchanged.

### Fixed

- OpenCode launches on Windows run the CLI the user's PATH runs. The executable lookup used to prefer an
  `opencode-real.exe` next to the shims unconditionally; a stale 1.18.27 copy stayed there after `opencode.cmd`
  and the `~/bin/opencode` shim moved to 2.0.32, so every launch ran the old CLI, which rejected
  `--log-level error` and printed its usage text (live 2026-11-26, `hy4-flash-free` and every other route). Now a
  `.cmd`/`.exe` on PATH wins (the `.cmd` is unwrapped to the exe it starts), an extensionless shim resolves to
  the file it `exec`s (MSYS `/c/...` paths included), and `<engine>-real.exe` is only the fallback for a shim
  whose target cannot be read. `AGENT_OPENCODE_BIN` still overrides everything.
- `--log-level` is spelled the way the installed CLI accepts it (`ERROR` for OpenCode 1.x, whose help lists
  capital choices; `error` otherwise).
- A shim is taken for the CLI only when it plainly `exec`s an exe (`exec "x.exe" "$@"`): a shim that runs an
  interpreter (`exec node.exe cli.js "$@"`) or passes fixed arguments is skipped and the PATH walk reaches the
  `.cmd` launcher. A `.cmd` that cannot be unwrapped (a bare `tool.exe %*`) falls back to `<engine>-real.exe`
  instead of failing with "Cannot launch ... without a command shell"; a `.cmd` naming an absolute quoted path
  (`"C:\...\tool.exe" %*`) is unwrapped.
- `run --help` is spawned once per CLI file (cache keyed by the resolved argv, size and mtime, so a long-lived
  GUI or API server notices an upgraded CLI) and shared by every probe (`--dir`, `--variant`, `--log-level`);
  it used to be spawned per probe on every turn. The probes ask the argv the launch really uses, so an
  isolated runtime profile pinned to another CLI version gets that version's flags.

- A usage limit is no longer easy to miss. The last limit each engine reported is remembered in
  `limits.json` (agent logs dir): `agent.sh doctor` prints `LIMITED ... resets <time>` while it is in
  force (it used to say "no rate-limit data"), and a new `run`/`send` to that engine warns once on
  stderr (never blocks; a completed turn clears the note). A provider limit already seen now wins over
  a racing stop or launcher-stopped, so the task ends as `state=limited`, exit 126 with `LIMIT_HIT` and
  a terminal event instead of being overwritten by `stopped`/130. The file delta in a stop record is
  bounded by `AGENT_STOP_SNAPSHOT_SEC` (default 45), so a slow tree can no longer delay the terminal
  state; the delta is then reported as not computed.
- OpenAI bridge idle CLI processes no longer accumulate under the old pool defaults:
  `--session-ttl` now defaults to 600 s and `--max-sessions` to 16; explicit values still work.
  New `--min-free-memory-mb` (default 2048 MiB; 0 disables) evicts LRU idle sessions before CLI
  turns and on every reaper tick, rechecking headroom after each eviction. Windows uses the
  smaller of available physical memory and commit; Linux uses `MemAvailable`; macOS uses
  optional psutil. Busy sessions and the current conversation are protected; probe failures
  skip eviction and low memory without idle sessions logs once per minute without refusing
  requests. `/health` adds `memory_free_mb` (null if unknown) and `min_free_memory_mb`.
- OpenAI bridge preserves undeclared names in emulated tool calls for client validation,
  including streaming responses, and returns the model's raw text when parsing would
  otherwise leave an assistant message without content or tool calls.
- OpenAI bridge errors: provider/CLI failures are OpenAI-style JSON
  `{"error": {"message", "type", "code", "param": null, "retryable"}}` with a mapped status
  (401/403 auth or tier refusal with the provider's own text, 402 billing, 429 + `Retry-After`,
  404 unknown model, 400 rejected request, 502/503 crashed/unavailable, 504 timeout/stall) instead
  of a bare `500 Internal Server Error`; non-retryable refusals are no longer retried (an OpenCode
  `FreeTierError` 403 used to be re-run, doubling the wait) and every failure logs one incident line
  with the mapped status. Verified live: `opencode/space-bunny-free` now returns this 403 after one
  attempt; the provider's restriction is reported, not bypassed.
- OpenAI bridge conversations no longer overwrite each other: each conversation keeps its own
  remembered history, CLI task/session id and scratch dir (`session-<port>-<id>`), so an unrelated
  request can no longer replace another conversation's continuation (and its prompt cache).
- A foreground `openai-server` whose launcher is interrupted stops its server and CLI children
  instead of leaving an orphaned process tree on Windows.

- Report provider usage limits consistently everywhere a task result is read: `last`/`result`
  print the STOPPED block for `limited` tasks (an empty answer is never silent again), and
  `status`/`list` show a parsed `resets="…"` next to the reason.
- Bound task baselines to Git's tracked/unignored candidates or a fallback scan capped at
  20000 files and 512 MiB, with a 30-second snapshot budget and configurable limits.
  Skip Unity caches, reuse unchanged baseline hashes, fingerprint files above 8 MiB, and
  report partial tracking in diff/result/dashboard while retaining version 2 compatibility.
- Classify dead launchers without workspace scans during list/status/pending/ownership checks;
  explicit stop/result/diff computes and caches the delta. Recover stamped dead-owner task and
  global locks atomically; lock timeout errors identify the holder PID and liveness.
- Make lazy log pruning and housekeeping tolerate filesystem races and sharing violations;
  preserve answers before expiry and report explicit cleanup failures without aborting state views.

### Added

- OpenAI bridge multi-model routing: repeat `-m ENGINE/MODEL[@EFFORT]` (or `--models a,b`) and
  the request's `model` selects the route by id, label or unique alias; `/v1/models` lists routes
  with labels and readiness; responses report the label and `neoxider_route`. Multi-route bridges
  answer 404 `model_not_found` for unknown models (`--no-strict-models` / `--strict-models`
  override); `--allow-any` routes any `ENGINE/MODEL` on demand (loopback only).
- OpenAI bridge conversation pool: independent conversations run concurrently
  (`--max-concurrency` 8, per-engine `--engine-limit`, `--max-queue`/`--queue-timeout` then 503
  `bridge_busy`), one conversation stays sequential, idle TTL / `--max-sessions` LRU-of-idle
  eviction is logged, `POST /reset` can target one route, `/health` lists sessions without content
  and `GET /v1/sessions` adds task names and provider session ids.
- OpenAI bridge operations: `openai-server start --detach` (log `bridges/bridge-<port>.log`,
  registry with pid stamp and models), `openai-server list`, `openai-server stop PORT|NAME|all`
  (identity-checked graceful stop via loopback `POST /admin/shutdown`, then the whole tree),
  `--port 0`, `--check`/`--probe` and the `check` subcommand; wired through every launcher.
- OpenAI bridge per-request reasoning effort: `reasoning_effort` (or `reasoning.effort`, or an
  `@effort` model suffix) maps to the engine's effort flag with `-f` as the default, is part of the
  conversation's session identity, is clamped to the levels `provider.json` advertises (reported),
  is ignored by engines without effort (reported), and every response carries the applied effort in
  its `model` label and a `neoxider` metadata object (also on the final streaming chunk).
- OpenAI bridge reliability: `--stall-timeout` stream watchdog (default 180 s, 504
  `provider_stalled`), CLI runs cancelled when the client disconnects, `--max-request-mb`, and
  graceful shutdown on SIGTERM/SIGBREAK that closes every session and provider tree.

- Phase 2B convenience: implicit `run`, answer-only `ask`, file/stdin prompts, config defaults,
  prompt-derived task names, `brief` contracts and one-command completion installation.
- `top` / `dashboard`, `diff` with dirty-tree/non-git baselines, ownership overlap warnings,
  structured `result`, `watch` and optional hidden desktop notifications.
- GUI retained-answer/title/activity fallbacks after raw-log pruning; explicit limited/silent
  states and failure reasons; existing queue and authenticated stop/send controls preserved.
- Canonical usage-limit reporting: a limited task (`state=limited`, exit 126) ends
  `run`/`reply`/`restart`, each `wait` per-task section and `last`/`result` with a final
  `LIMIT_HIT task=<name> engine=<engine> model=<model> resets="<text>"` line
  (`resets` parsed from `try again at` / `resets in` / `retry after` / `available again`,
  else `unknown`); `result --json` gains a `limit` object only for limited tasks.
  `wait` prints `WAIT_DONE tasks=N rc=R ok=a limited=b failed=c` and accepts `--strict`
  (exit 3 when limited+failed > 0 and rc would otherwise be 0).

### Changed

- OpenAI bridge defaults: requests are no longer serialized by one global lock (`--max-concurrency
  1` restores it); internal `--retries` apply only to transient failures (empty answer, crash,
  network), never to refusals or timeouts; `/v1/models` ids are route ids (`codex/6-luna`), and the
  previous label ids are still accepted; `-p 0` is now valid. Single `-e X -m Y` bridges keep their
  historic behaviour otherwise.

- Progress files are opt-in (`--progress`, `AGENT_PROGRESS=1`); `--no-progress` remains a silent
  compatibility flag. The wrapper writes no project files by default.
- Output defaults to one start line and a final block (`-v` / `--verbose` restores live output).
  Raw logs default to an ephemeral 2 MiB tail with a 24-hour TTL; `--log` / `AGENT_KEEP_LOGS=1`
  retains full logs. Metadata, final answer, compact redacted digest, baselines and inbox survive pruning.
- `ask` returns only the final answer; `result` now returns a structured report rather than aliasing `last`.

### Added (earlier phases)

- Python 3.8+ standard-library core, native PowerShell 5.1/7 and cmd entries, UTF-8 stdin
  argument transport, and PowerShell/bash/zsh completion. Windows no longer needs Git Bash.
- Per-task Windows Job Objects / POSIX process groups, hidden provider launch boundaries,
  launcher cancellation reports (exit 130), and legacy Bash migration switch.
- GUI and API bridge invoke `agent.py` directly; OpenCode/Claude native paths resolve Windows
  command shims without a Bash subprocess. State layout and provider result markers remain compatible.


- **Native-like controls for wrapper tasks.** `send` (with `reply` as an identical alias)
  queues ordered, durable follow-ups while a resume-capable engine runs; the owning wrapper
  drains its inbox before completion. `send --now` interrupts and resumes, `stop` preserves
  session/log/inbox/progress, `restart` resumes or uses `--fresh` to replay the original prompt,
  and `peek` shows a redacted, readable activity digest. Status/list expose activity and queued
  messages; pending flags stopped tasks and undelivered inboxes. Clean protects inboxes by
  default and wait treats stopped tasks as settled.
- GUI task controls use authenticated `POST /api/task/stop` and `/api/task/send`, with Stop and
  Send message controls and English/Russian labels.

- `tests/test_opencode_reliability.sh` (19 checks: pin env, the pin reaching the child and not leaking, retry continuing the same session, rate-limit and unknown failures not retried, retry bound, opt-out); verified to fail on a copy with the fix removed.

- **`agent.sh pending` and read-markers: a finished task can no longer be silently forgotten.** `last <name>` and `wait` write `<name>.seen`; `pending` lists tasks that finished within `AGENT_PENDING_HOURS` (default 24) with no newer marker (`--strict` exits 3). `fan` now prints the exact tracked-background-job instruction. SKILL.md gains a top-level rule: start agents with the harness's background mechanism (Claude Code: `run_in_background: true`), never with a bare `&`, which hides completion from the orchestrator.

- The OpenAI-compatible CLI bridge passes validated PNG, JPEG, and WebP image data URLs to Codex and OpenCode turns, including session continuations and camera tool results encoded as JSON. It limits each turn to eight images and each decoded image to 4 MiB, and returns a clear 400 or 413 for invalid input.
- Added GPT-6 Luna and Sol Codex aliases and documented the free `opencode/space-bunny-free` model.

- **Claude tasks stream by default, so a working agent stops looking like a stuck one.**
  `claude -p` prints nothing at all until the turn ends, so a worker that spent twenty minutes
  reading and editing files was byte-for-byte indistinguishable from a hung one — and two healthy
  workers were killed as `silent` on 2026-09-09 with their edits already on disk and their answer
  lost. The provider now runs `--output-format stream-json --include-partial-messages` and pipes it
  through `stream_text_filter.py`, so the log grows with the answer as it is generated and a partial
  answer survives any ending. Because a long stretch of tool work produces no assistant text either,
  the filter writes one `[agent-activity] tool <Name>` line per tool call when
  `AGENT_STREAM_ACTIVITY=1` (set for every background task; the `openai-server` bridge leaves it
  off). Those lines are progress, not answer: `log` shows them, `last` and `status` strip them.
  `AGENT_STREAM_TEXT=0` restores the old buffered path.
- **Claude tasks resume by session id, not by `--continue`.** The stream carries the real
  `session_id`, so `reply` targets the exact session instead of whatever was last touched in that
  directory — the failure mode the skill has warned about for parallel workers.

- **`agent.sh wait <names>` completion primitive.** Blocks until the named tasks (or every
  task currently running) leave `running`, prints each final state and the agent's last answer;
  exit code 2 on timeout. Lets an orchestrator with its own background-job mechanism get a
  completion notification — one background job per watched task.

### Fixed

- Windows tree termination kills the native root tree first, then only captured MSYS children
  whose PID generation still matches, avoiding termination of a reused PID.
- Without `/proc`, macOS process-identity checks fall back to `ps` start time (`lstart`) and
  command. Covered by mocks/fixtures; live macOS execution remains unverified.
- Serialize stop with automatic inbox-drain publication, so a drain cannot overwrite `stopped`.
- Fresh restart recovers provider session IDs only from the current generation, keeping prior
  retained transcripts from restoring an old session.
- `send --now` before a session ID is available fails without stopping the task and directs the
  orchestrator to a normal queued send.
- Parse CLI options before or after positionals, including `reply NAME --prompt-file F`;
  support `--` and per-command `--help`; reject unknown flags. A failed send/reply preflight
  records `last_send_error` without overwriting a task's previous state, exit or answer.
- Preserve the controlling step PID before command substitutions during resumed and fresh
  turns, so stop/restart targets the wrapper that actually owns the provider process tree.
- Capture guarded provider stdout and forward it on the watchdog tick (about once per second),
  preventing an orphaned descendant's inherited output pipe from hanging EOF/completion.

- **opencode: a dead `small_model` no longer kills a session.** opencode uses the *small model* from the user's `opencode.json` for background work even when `-m` names another model, so a `small_model` that pointed at a local server that was not running (LM Studio) ended healthy hosted-model sessions with `stream error ... small=true`. The provider now pins `small_model` to the model of the run through an inline `OPENCODE_CONFIG_CONTENT` override (verified with `opencode debug config`; the user's files are never edited). Opt out with `AGENT_OPENCODE_KEEP_SMALL_MODEL=1`; a caller-provided `OPENCODE_CONFIG_CONTENT` is respected.
- **opencode: transient provider/network failures are retried automatically.** Stream errors, connection resets, 502/503/504 and `Failed to execute` used to end the task as `state=error` and needed a human `reply`. The provider now retries up to `AGENT_OPENCODE_RETRIES` (default 3) times with 15s/30s/60s backoff, **continuing the same session** (`-s <id>`) with a short continue prompt so nothing already done is thrown away. Rate limits, watchdog timeouts and unrecognised failures are never retried.
- **opencode: long tool calls no longer look like a hung engine.** A `dotnet build` or a lift makes opencode emit no events for many minutes, and the no-output watchdog (`AGENT_SILENCE_SEC`) killed healthy agents as `state=silent` (four of eight in one hour). A keepalive now prints `[opencode] activity: tool running` every `AGENT_OPENCODE_KEEPALIVE_SEC` (60) seconds **only while a build/tool process exists in the task's process tree** (Windows), so a genuinely wedged engine is still caught. Disable with `AGENT_OPENCODE_TOOL_KEEPALIVE=0`.

- Codex now reads long prompts from stdin on initial and resumed turns, so a large benchmark transcript no longer fails at the Windows command-line length limit.
- OpenCode's image attachment no longer consumes the text prompt as another `-f` argument. Its final answer is kept clear of trailing CLI diagnostics, including `unknown format` messages.
- Live SSE responses filter provider bookkeeping lines before emitting content. Camera JSON lifting is restricted to CLI engines that can actually attach the image.
- OpenCode session identifiers are filtered from live SSE content. They remain in task logs for resume bookkeeping but no longer consume a benchmark turn as assistant text.

- **Баннер лимита больше не сливается со следующей строкой в логе.** В ветке итогового события
  фильтра потока, в отличие от двух соседних, не обновлялся признак начала строки, поэтому для
  прогона, где напечатан ТОЛЬКО итог (ровно случай баннера о лимите или отказа, который больше
  нигде не всплывает), финальный перевод строки не дописывался. Это не косметика: разбор отказов
  провайдера читает эти логи построчно, а слипшаяся строка — ровно то, на чём такой разбор
  промахивается. Тест на это существовал и падал.

- **A prompt that mentions a rate limit no longer kills its own task as `limited`.** The live
  provider-failure watchdog scanned the last 8000 bytes of the log from its first tick, and the log
  opens with the run header and the prompt echo — so on 2026-09-10 task `audit14`, a code review whose
  prompt discussed "a rate limiter disabled in a place that also serves other groups", was killed two
  seconds in with that sentence reported as the provider's message; the same prompt with "call
  throttle" in place of "rate limiter" ran normally. `_extract_provider_reason` now reads only ENGINE
  output — everything after the last `---------- output ----------` marker, which `hdr` writes after
  every `> PROMPT:`/`> ANSWER:` echo, so `reply` is covered too; an echoed line that equals the marker
  gets a trailing space so it cannot forge the boundary — and the live tick trusts only the explicit
  `AGENT_PROVIDER_ERROR:` tag. The generic wording regex is consulted post-mortem (rc ≠ 0) only, as
  its own comment always said it should be, so a claude answer that streams the words "rate limit"
  survives as well. Genuine failures still end the task at once: a rejected codex model was caught
  live 7s in via the tag, a real codex usage limit and kimi's monthly quota came back as `limited`
  with the provider's text, and claude's `There's an issue with the selected model (...)` wording was
  added to the post-mortem regex (it ended as a bare `error` before). `tests/test_agent_sh.sh` locks
  all of it in, including the silence watchdog's independence from the size of the prompt echo.
- **The activity heartbeat no longer fires on a run's first event.** The clock started at zero, so
  the first stream event of every codex/kimi run was more than ten seconds "since the last
  heartbeat" and printed one — even a one-second answer opened with a progress line the caller then
  had to strip, and the emitter's own session-id line stopped being the first thing in the output.

- **Combined gate is green again after the opencode-resume upstream.** `provider.json`
  now declares `supports_resume: true` and `provider_opencode_resume_cmd` continues
  sessions with `-s/--session`, so the shell expectation that an opencode reply dies
  with "cannot resume" is obsolete: the same exact-task-name probe now fails later
  with "could not find a session id", which still proves exact-name resolution wins
  over session-id lookup. The assertion was relaxed to `task 'ses_exact'` plus an
  explicit decoy check; stale `supports_resume=false` comments naming opencode in
  `agent.sh` and the `test_wipe_false` docstring now name gemini only.
  Evidence: `tests/test_agent_sh.sh` **325/325** via Git bash,
  `python -m unittest discover tests` **445 tests OK (3 skipped)**.
- **Windows installer test no longer runs under WSL bash.** `find_bash()` preferred
  whatever `bash` was first on PATH, which on these machines is WSL's
  `system32\bash.exe` — it mangles Windows paths (`C:UsersUser...`) and failed with
  exit 127. On Windows it now prefers Git bash (`ProgramFiles/Git/bin/bash.exe`)
  and skips the WSL binary when Git bash exists.

- **An opencode rate limit no longer masquerades as a 30-minute hang.** The free tier answered
  `AI_APICallError: Rate limit exceeded` **one second** into the request; opencode did not exit on the
  stream error, so the step sat until the watchdog killed it. Observed live 2026-09-04 on five tasks
  in a row: each was reported as `turn died — step watchdog timeout` with an empty log, while the
  reason had been available from the first second — nobody asked for it. `opencode run` now gets
  `--print-logs --log-level ERROR`, so provider errors reach the task log through the existing
  `[opencode]` stderr channel (logs go to stderr; the JSONL on stdout stays clean). A rate-limit
  signature is additionally called out by name on the timeout path, because an orchestrator must not
  mistake it for a broken task and retry straight into another watchdog window. The two argv-pinning
  tests were updated for the new flags; `tests/test_agent_sh.sh` is 310/310.

- **A long prompt no longer fails the spawn before the model is ever asked.** Windows caps an entire
  command line at 32767 characters, and every path here handed the prompt to the CLI as an argument,
  so a big conversation died in `CreateProcess` — as `Argument list too long` from bash, or as
  WinError 206 that Python raises as `FileNotFoundError`, which the OpenAI bridge could only report
  as an opaque `500 bridge_failure`. Reproduced live: an 18.5 KB payload worked, a 43 KB one did not,
  and the boundary sits at ~32 KB for a native CLI whether it is spawned from Python or from bash.
  Three parts to the fix. `agent.sh run` and `agent.sh reply` take `--prompt-file PATH`, so a caller
  can hand over text too long to pass as an argument. `claude` and `opencode` — the two CLIs that
  read a prompt from stdin — now receive an over-long prompt that way (from a file, so the headless
  "never block on an interactive stdin" guarantee is kept), with no prompt left in argv. `codex` and
  `gemini` take it only as an argument, so instead of failing opaquely they refuse up front, naming
  the size and pointing at the two engines that can. The threshold is `AGENT_ARGV_PROMPT_MAX`
  (default 16000), well under the platform ceiling to leave room for flags and quoting.
- **The OpenAI bridge stages a long prompt in a file** rather than in argv, using the new
  `--prompt-file`, and removes it afterwards even when the run raises.
- **`wait` no longer calls a live-but-quiet task "settled".** It counted only `running` as still
  going, so a task in the honest `idle` state — alive, but its log silent past `AGENT_STALE_SEC` —
  was reported as settled and `wait` returned while the agent was still mid-turn, handing the
  orchestrator an empty answer. That is the NORMAL case for codex and claude, whose steps flush the
  log only when the step ends, so `wait` was unreliable exactly where it is most useful. Both places
  now treat `idle` like `running`: the settle loop keeps blocking, and whole-wave mode (no names
  given) also picks up idle tasks instead of ignoring them. `clean` already had this right; `wait`
  did not. Regression test added with RED/GREEN evidence.

- **GUI polling error spam.** Consecutive identical error toasts within 60 seconds now share one
  bounded `×N` history record and only the first occurrence creates a visible popup.
- **Windows background launches opened terminal tabs.** GUI run/reply/bridge subprocesses now use
  `CREATE_NO_WINDOW` plus a hidden startup state by default; a visible console is created only when
  the user explicitly enables the terminal checkbox.
- **Windowless long-lived servers on Windows.** `gui` and `openai-server` now prefer a no-console
  interpreter (`pythonw.exe`, overridable via `$AGENT_PYTHON_W`) when one exists, so the server never
  parks in a visible command window; `gui-launcher.bat` starts from a hidden PowerShell host unless you
  set `NEOXIDER_GUI_VISIBLE=1`.

### Changed

- **A bridge bug is diagnosable again.** The catch-all logged only the exception's type
  (`exception=FileNotFoundError`), which is what made the failure above a dead end — the message
  naming the real cause was thrown away. It now logs the message too, and the traceback at debug
  level.

### Documentation

- **How to handle a turn the PROVIDER killed, as opposed to one the model failed.** The orchestrator
  loop said an `error` task should have "its log read and the task re-scoped", which is wrong advice
  for by far the most common cause: a transport failure (`403 Forbidden`, `tls handshake eof`,
  `stream disconnected before completion`, `os error 10054`) that ends the turn in seconds while the
  task itself was fine. Those sessions are still on disk and `agent.sh reply <name>` resumes them with
  full context, so re-running a fresh `run` with a re-pasted prompt discards work and pays twice.
  A new section documents this, plus the part that actually bites: a failed turn is NOT an atomic
  rollback, so the working tree must be inspected before resuming — observed live, a task had written
  its new failing tests but not the fix they existed to prove, leaving a deliberately red suite with
  nothing recording why. Also records the practical adaptation during an outage: split the work into
  several short `fan`-ed tasks, because short turns survive where one long turn keeps dying.
  The liveness table gains the matching `error` row.

## [0.4.0] - 2026-08-25

### Security

- **GUI request boundary hardened.** A configured token is now required even through loopback
  reverse proxies; tokenless local mutations require JSON and same-origin browser headers. Query
  token bootstrap redirects to a clean URL and uses an HttpOnly cookie. Task identifiers are
  bounded basenames, eliminating log/meta traversal and option injection.
- **API bridge is loopback-first and fail-closed.** The default bind is `127.0.0.1`; every LAN
  bridge requires an API key, while Codex/Gemini and unsafe native OpenCode remain loopback-only
  because their read/tool boundary is incomplete. Claude uses an empty native tool set.
- **Secrets and local state are private.** GUI-started bridge keys travel in the child environment,
  never argv; shell task state is created/repaired with owner-only permissions and HTTP diagnostics
  omit query strings and provider exception details.

### Fixed

- **shell lifecycle and retry correctness.** Validate task names before every file access, replace
  lock stealing with owner-aware recovery and per-writer temporary files, isolate retry attempts,
  stop retries after detectable session/side-effect activity, persist the successful session, and
  inherit the original model/effort on reply.
- **bridge session/protocol correctness.** Persist the exact client-visible assistant turn before
  resume, reject tampered history, invalidate sessions after hidden tool nudges, terminate process
  trees on timeout, validate request schemas as 400s, filter undeclared tools, report failed SSE
  streams without a false success terminator, and make `/health.busy` mean in-flight work.
- **GUI frontend correctness.** Remove inline-handler interpolation, fix whole-dialog selection and
  stale request races, bound bridge transcript caches/polling, handle deleted tasks and corrupt
  local storage, preserve i18n controls, and surface non-2xx/non-JSON responses.
- **cross-platform launchers.** Windows wrappers use Git's complete `bin/bash.exe` runtime and
  propagate native exit codes in cmd, Windows PowerShell 5.1, and PowerShell 7. The POSIX installer
  selects its rc file from `$SHELL`; the runtime now states and enforces Bash 4+.
- **gui bridge log: undefined `parseThread` + unsafe curl quoting.** Removed the stale parser call,
  load request details through `/api/dialog`, and quote copied curl commands safely for POSIX shells.
- **gui HTTP: body/route/port/wait hardening.** Validate request bodies, use exact routes, and
  reject malformed port and wait/timeout values with controlled errors.
- **bridge: fail-closed identity and PID termination.** Require matching live and registered
  instance identities, reject unsafe PID values, and preserve the registry while aborting restart
  whenever health, identity, or termination cannot be verified.
- **shell: shared Python/mtime/wait classifier.** Centralize Python discovery, portable file mtime,
  and closing-window input-request classification. All Python entrypoints use the same
  Windows-aware resolver and fail clearly when no interpreter runs.
- **shell: safe dispatch and retry state.** Validate engines before writing task artifacts, reject
  unknown task names in `reply`, validate retry delay, and replace broken control-byte boundaries
  in the transient-failure classifier.
- **openai-server: session and SSE recovery.** Synthetic tool-call nudges no longer poison later
  resume, and late streaming failures close with `[DONE]` instead of a second HTTP response.
- **openai-server: strict canonical POST routes.** Accept the four documented routes with at most
  one trailing slash; reject prefixes, network-path forms, and extra segments.
- **gui: honest legacy bridge restart.** Omit missing `instance_id` values so unverifiable legacy
  rows reach the existing fail-closed backend path without a misleading identity mismatch.

### Changed

- **distribution contracts refreshed.** Plugin metadata is versioned `0.4.0`, includes Kimi, passes
  strict Claude validation, resolves bundled files through `CLAUDE_PLUGIN_ROOT`, and no longer
  publishes stale hard-coded test totals. `TODO.md` now contains only open work.
- **retry ownership is explicit.** The OpenAI bridge disables the wrapper's inner retry layer, so
  its `--retries` value maps directly to provider call count instead of multiplying two loops.
- **cleanup: dead CSS/locale/parser state.** Remove unused CSS, stale locale keys, parser symbols,
  and duplicated provider helpers left from earlier iterations.
- **logging: safe diagnostics.** HTTP request diagnostics are DEBUG opt-in; default warnings expose
  failure type/status only and never log request bodies, prompts, auth headers, or API keys.

### Removed

- **gui: orphan `POST /api/test-api` endpoint.** Its panel tab was removed in 0.2.0 but the backend
  handler survived; the CLI `agent.sh test-api` command remains the supported path.

## [0.3.0] - 2026-08-13

### Security

- **openai-server: `-e opencode` was an unauthenticated remote shell, and it was the default the
  GUI offered.** The bridge's opencode path talked to `opencode serve` directly, which never goes
  through `providers/opencode/provider.sh` and therefore never saw `AGENT_CHAT_ONLY=1` — while the
  bridge binds `0.0.0.0` out of the box. Measured live (opencode 1.18.16, 2026-08-13): a plain
  `POST /v1/chat/completions` session listed `apply_patch, bash, edit, glob, grep, question, read,
  skill, todowrite, webfetch, websearch, write` **plus 40 live `unityMCP` tools**, and a simple
  "create notes.txt" request really created the file on disk. Two things changed:
  - a chat-only agent profile (`providers/opencode/chat-only.json`, tool map `{"*": false}`,
    applied through `OPENCODE_CONFIG` + `--agent neoxider-chat-only`) now locks the CLI path down —
    verified: the same question now answers `NONE`, and the same "create notes.txt" request writes
    nothing;
  - the native `opencode serve` path is **off by default**, because opencode does not honour an
    agent's tool map over HTTP (the identical profile answers `NONE` via `opencode run --agent` and
    still lists every tool via the server API, whether the agent is set on `POST /api/session` or
    switched with `POST /api/session/{id}/agent`). `AGENT_OPENCODE_NATIVE_UNSAFE=1` opts back into
    the faster path, with a banner, for a loopback-only bridge.
- **openai-server: optional API-key authentication** — `--api-key SECRET` / `$AGENT_OPENAI_KEY`.
  Callers present the standard `Authorization: Bearer SECRET` (what every OpenAI client already
  sends as `api_key`) or `X-Api-Key`. `/health` and `/` stay open for liveness probes and the GUI's
  bridge list; `/v1/models`, `/v1/chat/completions` and `/reset` return an OpenAI-shaped 401
  without it. Comparison is constant-time. With no key the bridge stays open exactly as before —
  fine on loopback — but the LAN banner now says so in as many words instead of implying safety.
  The bridge registry records only *whether* a key is required, never the key.
- **gui: `--lan` + mandatory `--token`.** The panel can now be driven from another computer or a
  phone (`agent.sh gui 8765 --lan --token SECRET`, or `$AGENT_GUI_HOST`/`$AGENT_GUI_TOKEN`), which
  is what you want when the files to edit live on the host. Because it launches full-auto
  subagents in any directory a caller names, `--lan` **refuses to start** without a token — an open
  LAN panel is remote code execution, not a convenience. The token is accepted as `?token=` (stored
  in a `SameSite=Strict` cookie on first load, so no frontend change was needed), an
  `X-Agent-Token` header, or that cookie; loopback clients never need it, which also keeps the
  "is our panel already up?" probe working.
- **gemini chat-only is now read-only** (`--approval-mode plan` instead of `--yolo`). Documented
  honestly as the one incomplete lockdown: Gemini CLI has no flag that removes the READ tools, so a
  gemini-backed bridge should not be exposed to a network.

### Fixed

- **openai-server: opencode ignored the working directory entirely.** `opencode serve` was spawned
  with no cwd and sessions were created with no `location`, so the agent operated in the *bridge
  process's* directory: `-C/--dir` did nothing and the scratch-dir isolation was void — the live
  repro wrote `notes.txt` into this repository's own checkout. Sessions now carry
  `location: {directory: …}`.
- **openai-server: the scratch working directory was wiped on every turn of a no-resume
  conversation.** `opencode`/`gemini` take the fresh-run path on *every* call, and that path
  unconditionally deleted and recreated the session directory — pointless within one conversation,
  and destabilising for a live `opencode serve` holding it as the project root (it reproducibly
  emptied the answer of the tool-result turn in the live smoke). It is now wiped only when the
  conversation actually changes.
- **tests: the live smoke reported phantom failures for `claude` and `opencode`.** Its session
  assertions counted `<task>.meta` files, which the native backends never write; a perfectly
  healthy run showed 3–4 FAILs. Those checks now print as `skip` with the reason (never a silent
  pass), `--no-native` forces both engines onto the agent.sh path to cover them for real, and a new
  backend-independent divergence check (`session_turns` drops back to 1) runs everywhere.
  `--api-key` additionally asserts the 401/open-`/health` split.

### Added

- `tests/`: 34 new offline regression tests (API-key auth incl. prefix rejection and the
  `/health` exemption, the opencode session payload, the GUI LAN/token rules and the
  query/header/cookie token sources) — 432 total, still zero dependencies.
- README rewritten: quick start first, a "working from another computer" decision table, and the
  long-form bridge internals folded into collapsible sections instead of one 500-line wall.

### Changed

- `agent.sh gui` forwards all arguments to `gui.py` verbatim (needed for `--lan`/`--token`), while
  still falling back to `$AGENT_GUI_PORT`/`8765` when given none.

## [0.2.0] - 2026-08-12

- gui/doctor: **limits are now usable at a glance.** `doctor` probes provider hooks concurrently
  and `doctor --json` supplies an ordered structured snapshot to the panel, cutting the measured
  Windows run from 32.637s to 8.885s. The modal is persistent cache-first/stale-while-revalidate:
  `gui-doctor-cache.json` survives a panel restart, refresh runs in the background, and an error never
  replaces last-known-good data. It renders Codex/Claude limits first (progress, percentage, window,
  reset), compact engine state/version/login rows next, and keeps raw output behind a toggle. Claude
  uses its authenticated `/api/oauth/usage` utilization only when an existing OAuth token is valid;
  otherwise it explicitly labels local transcript totals as usage-so-far, never as remaining quota.
  `doctor --deep` is available only from an explicit panel button.

- gui: **the chat tab now shows the whole subagent conversation, Claude-Code-style.** New
  `GET /api/dialog?task=<name>[&full=1]` parses a task's `.log` into ordered steps (every
  `run`/`reply` with its full prompt and output) and ordered blocks (text / tool call /
  thinking). Tool calls render collapsed to one compact line (name + short argument + duration)
  and expand on click, with expand-all/collapse-all buttons; the expansion state is kept in a
  `task:step:block` set so it survives the 3s auto-refresh instead of resetting on every poll.
  Thinking/reasoning blocks stay in the data but are hidden by default (💭 toggle in the header,
  off by default). Durations are visible per step (from step-header timestamps / log mtime, live
  ticking while the last step runs) and per tool call where the log records them (codex `Wall
  time` / `succeeded in Nms`), in one short format (`1.2s`, `45s`, `3m 20s`); no timestamps in
  the log → nothing shown, never an invented number. The parser handles every engine's log
  flavour — current step format, legacy codex plaintext (`user`/`codex`/`thinking`/`exec`
  markers), raw codex/kimi/claude JSONL — and any unrecognised content falls back to raw text:
  never an empty pane, never an exception. Long dialogs are bounded by default (last 30 steps,
  20k chars per block) with a "show the whole dialog" control that fetches everything. Raw
  `/api/thread` and the SSE `/api/stream` are unchanged. New labels added to both
  `locales/en.json` and `locales/ru.json`; 26 new regression tests in `tests/test_gui.py`.

- providers: **normal CLI tasks now use each engine's true unattended mode.** Every task runs with
  stdin closed, so a permission prompt can never be answered; without full auto the task only hangs
  until the watchdog kills it. Codex now defaults to `--sandbox danger-full-access` instead of
  `workspace-write`, with `AGENT_CODEX_SANDBOX` as an opt-down override (for example,
  `workspace-write` or `read-only`). This is the repository owner's explicit standing decision: on
  the owner Windows machine the sandbox helper independently rejected every write with
  `patch rejected: writing is blocked by read-only sandbox; rejected by user approval settings`
  (earlier, `windows sandbox: helper_unknown_error: setup refresh had errors`), leaving codex able to
  describe fixes but unable to apply them. Claude now defaults to `--dangerously-skip-permissions`
  instead of `--permission-mode acceptEdits`, which covered edits but could still prompt for other
  tools; `AGENT_CLAUDE_PERMISSION` overrides the normal-run permission arguments. This brings both
  providers in line with Gemini `--yolo`, opencode `--auto`, and Kimi's auto policy.
  `AGENT_CHAT_ONLY=1` is deliberately non-overridable: Codex remains `--sandbox read-only`, Claude
  remains `--permission-mode acceptEdits` with its tools disabled, and both ignore the new variables.
  That mode exposes an HTTP endpoint which turns arbitrary callers into CLI invocations, so it must
  never inherit write, shell, or permission-bypass access from the environment.

- agent.sh: **`clean` now treats `idle` exactly like `running`.** Even with `--purge`, it skips both
  live states, preventing deletion of `.log`, `.meta`, and generated Markdown files while a quiet
  process is still writing to them.

- codex: **stop every shell command from hanging forever — isolate codex from `~/.codex/config.toml`.**
  Symptom: `agent.sh run -e codex …` started, the model answered, and then every command it issued
  blocked forever; the task stayed `state=running` for hours with a log that never grew (sometimes
  reported as `windows sandbox: helper_unknown_error: setup refresh had errors`). Diagnosed live on
  codex-cli 0.144.0/Windows: the ChatGPT desktop app owns that config file and declares a stdio MCP
  `node_repl` — the "code-mode host" — plus a `notify` hook and HTTP MCP servers that only answer
  while the app runs. Started from a plain shell that host is unreachable and codex's tool router
  blocks on the first exec call (`error=code-mode host closed its stdout`); the identical command
  with `--ignore-user-config` returned in 360 ms. Normal runs AND resumes now pass
  `--ignore-user-config` (previously only chat-only/bridge runs did); auth is unaffected
  (`CODEX_HOME` still supplies it), and a trivial run also got ~2.5x faster (37s -> 15s). Escape
  hatches: `AGENT_CODEX_USER_CONFIG=1` restores the old behaviour, and
  `AGENT_CODEX_MCP="name=url,name2=url2"` re-adds only the MCP servers you actually want as
  `-c mcp_servers.<name>.url=…` (names validated, malformed entries reported on stderr).

- agent.sh: **a step can no longer hang silently — `AGENT_TIMEOUT_SEC` (default 1800s) watchdog.**
  Every `run`/`reply` provider call goes through `_guarded_run`, which enforces a wall-clock
  deadline, appends `!! TIMEOUT: step exceeded AGENT_TIMEOUT_SEC=<N>s and was killed` to the task
  log, and ends the task as `state=error exit=124` with `timeout=<N>` in `.meta` (surfaced by
  `status` as `⏱ killed by the step watchdog after <N>s`, and in the GUI as a pill/toast instead of
  a bare exit code). The kill is a real tree kill: on git-bash the CLI is a native Windows
  grandchild (`bash → npm shim → codex.exe → powershell.exe`) that plain `kill`/coreutils `timeout`
  leaves orphaned, so `_kill_tree` recurses over msys children AND `taskkill /F /T`s the process's
  Windows pid (`/proc/<pid>/winpid`). Verified live: a real codex run killed at 8s left no
  `codex.exe` behind. `AGENT_TIMEOUT_SEC=0` disables the deadline. `openai-server` now passes its
  own `--timeout` down (minus 5s), so a hung bridge call can no longer leave an orphaned CLI
  grandchild appending to the log.

- agent.sh/gui: **one liveness truth — the CLI and the panel cannot contradict each other anymore.**
  `agent.sh status` reported `▶ running (alive, pid N)` for the very same task the web panel showed
  as `stalled`: the CLI looked only at the pid, the GUI only at the log's mtime — and a codex step
  buffers its output, flushing the log only when the step ENDS, so every honest long task looked
  dead in the panel. Both sides now run the same state machine (`eff_state` in `agent.sh`, mirrored
  in `gui.py`): pid dead → `stalled`; pid alive but silent longer than `AGENT_STALE_SEC` (300s) →
  the new honest state `idle`, rendered identically on both sides as `running (no output for Nm)`
  (icon `▷`); otherwise `running`. `idle` counts as live everywhere (`/api/wait`, the SSE log
  stream, the tree spinner). The pid check crosses the git-bash↔python boundary through a new
  `winpid=` field in `.meta`, since a git-bash pid means nothing to native python — and
  `pid_alive()` probes it with `OpenProcess`/`GetExitCodeProcess`, never `os.kill(pid, 0)`, which
  on Windows *terminates* the process instead of probing it.

- doctor: **`agent.sh doctor --deep` — the check that actually catches a broken engine.** Everything
  the old doctor printed was metadata (binary, version, login, limits), none of which notices "the
  model answers but every shell command hangs". `--deep` runs one real, cheap, read-only one-shot
  per engine implementing the new `provider_<engine>_doctor_deep` hook (codex today): a throwaway
  temp dir holding one randomly-named file, and the model is asked to list the directory — the
  random name can only come back if the whole tool-call round trip works. Prints
  `codex shell: ok (…, 10s, real command executed)` or `codex shell: BROKEN — <reason>` plus the
  config-isolation hint, under a hard 60s deadline (`AGENT_CODEX_DOCTOR_TIMEOUT`/`_MODEL`). Plain
  `doctor` stays instant and just points at `--deep`. `agent.sh help` now prints its whole header
  comment instead of a hardcoded line range that silently truncated it as the header grew.

- gui: **`agent.sh gui` no longer pretends to have started on a port someone else owns.** Any bind
  failure used to be read as "the panel is already running", so with an unrelated WebSocket server
  squatting on the default 8765 the command printed success and opened a browser tab that died with
  `invalid Connection header`. `choose_port()` now identifies the occupant first (`is_our_panel()`
  probes `/api/tasks` for its shape, so an older running panel is still recognized) and either
  reuses it, or moves to the next free port and prints the real URL in an unmissable banner. Port
  priority is unchanged: CLI arg > `$AGENT_GUI_PORT` > 8765.

- provider: add Kimi Code CLI as a first-class engine (`-e kimi`) with Kimi K3 as the default,
  verified managed alternatives, clean stream-json output, resumable `ses_*` sessions, doctor/GUI
  metadata, and a no-tools profile for OpenAI-bridge calls. Session-id capture is now provider-
  agnostic. Added provider/parser/resume/model-label tests and refreshed stale default-model tests.

- gui: **make the bridge "logs" button a real toggle that survives the periodic refresh.** The
  request-log panel opened then vanished within a few seconds because the API tab rebuilds its
  whole list on a timer, wiping any expanded panel from the DOM. Open/expanded state now lives in
  module Sets (`BRG_OPEN_LOGS`/`BRG_OPEN_REQS`) and is re-applied after every rebuild, with content
  caches so the restore is flicker-free. Clicking again closes it and it stays closed.

- gui: **fix "clicked start, nothing appeared" + show the LAN address.** A busy default port
  (8801) used to fail silently; now `start_bridge` walks up to the next free port and the toast
  says which port it landed on, and the port field auto-bumps after each launch. The port-free
  check was also wrong on Windows for LAN bridges — it bind-tested 127.0.0.1, which Windows lets
  you bind even while 0.0.0.0 holds the port, so a busy LAN port read as free (two bridges raced
  for the same port and died). It now binds 0.0.0.0 with SO_EXCLUSIVEADDRUSE, a strict "is anything
  on this port" test. LAN bridges now record their reachable **LAN URLs** (`_lan_ips()`), shown per
  row with a copy button so a phone/other PC can reach the endpoint (127.0.0.1 only works locally).
  After launch the list polls a few times so a slower-binding opencode bridge still appears without
  a manual refresh. Also: `model_label` no longer doubles the prefix (`opencode/opencode/big-pickle`
  → `opencode/big-pickle`).

- gui: **fold the two API tabs into one.** Removed the standalone "Test API" tab from the GUI
  (the `agent.sh test-api` feature stays in the CLI) and renamed the bridge tab to just **"API"** —
  one place to serve models, no more confusing near-duplicate tabs. Each running bridge now
  **browses its own request logs inline**: the "logs (N)" button expands the port's requests under
  the row, and clicking one shows that call's full prompt+output in place (no jump to the Tasks
  tab). Default bridge model is now **opencode/big-pickle**.

- gui/openai-server: **fix live bridges vanishing mid-request.** `/health` acquired SESSION_LOCK,
  which a completion holds for its entire CLI call, so a status probe hung and the GUI pruned the
  (alive, busy) bridge from its registry. `/health` now reads session state lock-free (instant even
  mid-completion), and `list_bridges` only prunes a registry file when the port is genuinely free
  (nothing listening) — a bound-but-slow port is shown as **busy**, never deleted.

- gui: **new "LLM API" tab — start/stop OpenAI-compatible bridges from the web panel.** Pick a
  provider + model (+ effort, port, working dir, localhost-vs-LAN) and launch an
  `agent.sh openai-server` in the background; the running-bridges list shows each endpoint's
  live `/health` (session active/idle, turns), a copy-`/v1`-URL button, a ready curl snippet,
  and a stop button. The bridge port is bind-checked first, so a busy/reserved port (e.g.
  Windows WinError 10013) is rejected instantly instead of dying silently. opencode's dynamic
  model catalog (`opencode models`, 27+ ids across every configured backend) is fetched live to
  populate the model datalist; other engines use provider.json. New endpoints: `GET /api/bridges`,
  `GET /api/models?engine=`, `POST /api/bridge/start`, `POST /api/bridge/stop`. EN+RU localized.
  Renamed the old **"API" tab to "Test API"** so it no longer reads as a duplicate of "LLM API"
  (they are different: Test API drives an agent to *check* a local HTTP API; LLM API *serves* a
  model as one). Each running bridge now shows a live **request count** and a **"logs" button**
  that jumps to the Tasks tab and opens that call's full transcript — every bridge request
  (claude/codex/gemini) is already an `openai-<port>-<hex>` task with the whole prompt+answer
  logged; opencode proxies to `opencode serve` and is labelled as such (no per-request task log).

- openai-server: **self-register a `bridges/bridge-<port>.json` in LOGDIR on bind, remove it on
  clean exit** — so the GUI (and any tool) can discover, inspect and stop bridges it didn't
  launch. Records engine/model/effort/dir/pid/port/base_url; the GUI probes `/health` for
  liveness and prunes stale files whose port stopped answering.

- openai-server: accept "parameters"/"params"/"input" as argument-key aliases (Haiku 4.5 live:
  {"function": {"name": ..., "parameters": {...}}} silently produced EMPTY arguments -- every
  call failed schema validation, "9 failed, 0 spawns"). _call_shaped normalizes every accepted
  shape to flat {name, arguments}; _to_calls honors the aliases for the legacy tool_calls
  wrapper too. Also: drop SlashCommand from the chat-only --disallowedTools list (not a valid
  tool name -- the CLI prepended a warning line to every answer). +4 tests.

- openai-server: accept alias wrapper keys around the call array -- {"actions":[...]},
  {"calls":[...]}, {"function_calls":[...]} (Fable 5 live: the Dungeon-win-logic scenario came
  as {"actions":[OpenAI-shaped calls]} and scored tools=0). Stricter than "tool_calls": the
  dict must contain ONLY the wrapper key and every element must be call-shaped (or the list a
  bare-args array). The live emitter streams all wrapper spellings incrementally. +4 tests.

- openai-server: accept a fenced JSON ARRAY of BARE ARGUMENT OBJECTS (Fable 5 live: a 75-object
  G6 castle as ```json [ {"action":"spawn","targetName":...}, ... ] ``` with no function name
  anywhere scored tools=0). Same exactly-one-tool key-fit gate as the bare-object-lines
  spelling; the live emitter also streams plain-array fences OBJECT BY OBJECT (both Opus-style
  call objects and Fable-style bare argument objects), so this spelling now execute-as-streams
  too. +5 tests.

- openai-server: accept the {"action": "<tool>", "arguments": {...}} call spelling (Opus 4.8
  live: G5 Ordered spawn scored tools=0 on a perfectly-shaped 3-call array using "action"
  instead of "name"). Exact-keys rule as for {name, arguments}; normalized in _call_shaped so
  every consumer (fence loop, JSONL, arrays, live emitter) inherits it. +5 tests.

- openai-server: REAL token streaming for the `claude` engine. `stream: true` now forwards
  live deltas while the CLI generates instead of replaying the finished answer: the claude
  provider runs `--output-format stream-json --include-partial-messages` piped through the new
  `stream_text_filter.py` (events -> plain answer text, written incrementally), so the task log
  grows during generation; the bridge tails the log (`_tail_task_log`, byte-offset + incremental
  UTF-8 decode, CR-normalized) and emits each piece as an SSE `delta.content` chunk. Canonical
  fenced `{"tool_calls":[...]}` calls are converted into native `delta.tool_calls` chunks AS
  EACH CALL'S JSON OBJECT CLOSES (`LiveToolCallEmitter` — a 100-call build turn streams its
  calls one by one); non-canonical fences are parsed complete at fence close, and an
  end-of-turn full-parser reconciliation emits anything the incremental scanner missed (late
  but correct, no double emits — matched by name + canonical args). The first ~350 chars are
  held back so a provider limit banner can still surface as HTTP 429 (SSE headers are sent
  lazily on the first real chunk); invisible retries/resume-fallbacks are only permitted while
  nothing has reached the client (`LiveStreamDied` finalizes with what was already sent
  otherwise). `--no-live-stream` reverts to the legacy replay; non-live engines keep it.
  Verified live on haiku: ~0.2 s chunk spacing, per-call tool_calls chunks, clean resume turn.
  +29 tests (emitter, canonical-prefix matcher, JSON object scanner, stream filter, log tail).

- openai-server: prompt rewritten to prescribe ONE canonical tool-call format — a single fenced
  ```json {"tool_calls":[...]} block — instead of offering multiple. Reduces the format sprawl
  that kept surfacing new unparsed spellings, and drops the "write the call text for the
  application to run" framing (which Claude Code's policy layer flagged for some models as
  duplicating tool-use); the new wording asks for "a structured JSON request the application
  carries out", which reads as ordinary structured output.
- openai-server: also accept a JSON ARRAY of call objects in one fence
  (```json [ {"name":...,"arguments":...}, ... ] ```) — Opus 4.8's dominant spelling, which
  scored tools=0 across G1/G3/G4/G6/G7 before this. Consumed only when every element is
  call-shaped, so a plain data array survives as content. +2 tests.

- openai-server: a language-tagged fence that IS the whole answer (little/no prose outside)
  holds real calls, not an example — spark wraps its actual multiline world_command(...) calls
  in ```python. Tagged fences are masked as examples only when there is real prose (>=40 chars)
  outside them. +1 test.

- openai-server: accept the ONE-FENCED-JSON-PER-CALL spelling — each call in its own fenced
  block shaped like an OpenAI tool-call object ({"type":"function","function":{...}}), no
  `tool_calls` wrapper. Observed live from Sonnet 5: every world_command scenario scored
  tools=0 while the transcripts held perfectly-shaped calls (suite 56.3 → 76.1 after the fix).
  Fences are collected in order, the flat {"name":...,"arguments":{...}} shape is accepted too,
  the name must be a KNOWN tool (a plain JSON answer is never eaten), and an explicit
  `tool_calls` block still wins. +5 tests.

- openai-server: a CLI answer that IS the provider's usage-limit banner ("You've hit your
  session limit · resets 7:40am") now surfaces as an OpenAI-style HTTP 429 `rate_limit_error`
  instead of a normal 200 completion — a live benchmark run scored every scenario ~0 as a MODEL
  failure when the account was simply rate-limited. Narrow gate: short text matching the banner
  wording; prose that merely discusses limits is untouched. +4 tests.

- openai-server: recognize the NAMELESS call spelling — the entire message is bare JSON argument
  objects, one per line, with no function name at all. Observed live from gpt-5.3-codex-spark in
  the single-tool G6 scenario ({"action":"spawn","targetName":...} x~400 — the model "saved" the
  redundant tool name; the run scored tools=0/Fail 15.2 with a fully designed castle in the
  transcript). Deterministic gate, deliberately strict: EVERY non-blank, non-fence-marker line
  must parse as a non-empty JSON object AND the keys must fit (subset of schema parameter names)
  exactly ONE tool across all lines — any prose line or ambiguity rejects the whole message, so
  ordinary answers can never trigger it. Echo dedup applies. +6 tests (115 total), including the
  verbatim live-failure lines.

- doctor/GUI: the Claude limits panel now shows a LOCAL USAGE ESTIMATE instead of "no data" —
  tokens burned in the current 5h window and the last 7 days (in+out and cache separately),
  summed ccusage-style from the CLI's own transcript files (~/.claude/projects/**/*.jsonl usage
  blocks). The Claude CLI exposes no remaining-limit API, so this reports what was SPENT, not
  what remains (the plan cap isn't available locally); wired through the existing doctor `note`
  field, so the GUI needed no changes.

- openai-server: 8 parser/robustness defects fixed after an independent adversarial audit (every
  one reproduced live against the real functions before fixing):
  - **String argument ending in a backslash silently killed the whole call** (a JSON-escaped
    Windows path like `"C:\\Games\\"`): the quote scanner's single-char lookbehind couldn't tell
    `\"` from `\\"`, so the string "never closed" and the call was dropped. Now an odd/even
    backslash-run check (`_is_escaped`) in both the call scanner and `_split_top_level`.
  - **A known-tool name inside another call's string argument became a phantom second call**
    (`execute_lua(code="world_command(action=1)")` executed BOTH) — scan cursor now skips
    matches inside an already-accepted call's span.
  - **A malformed `tool_calls` fence swallowed a following valid one** (non-greedy DOTALL match
    ran past its own closing fence) — fence bodies now exclude backticks.
  - **Display-text corruption when stripping multiple fences** with leading whitespace (a
    mid-loop `.strip()` shifted the remaining reversed-match offsets) — strip once at the end.
  - **Format-2 call syntax inside a language-tagged code fence was executed** (a ```lua example
    mentioning `world_command(...)` ran for real) — tagged fences are masked (same-length, so
    spans stay valid) before the func-syntax scan; untagged fences still parse, since models
    often wrap genuine call lines in a bare fence.
  - **```JSON (uppercase tag) fences were not recognized** — fence regex is case-insensitive.
  - **Bare unfenced `{"tool_calls":...}` followed by trailing prose was lost** (`endswith("}")`
    gate) — `raw_decode` now takes the JSON object and keeps the prose as display text.
  - **Resume-after-timeout hole**: a session whose meta state was still `running` (wrapper
    killed by timeout, orphaned CLI grandchild possibly still appending to the log) counted as
    "healthy" and could be resumed, misattributing orphan output — healthy now means positively
    finished (`done`/`waiting`).
  - Dedup false-positive contract made explicit: a Format-2 line identical to an executed call
    is ALWAYS summary prose; the prompt now documents Format 1 (fenced JSON, dedup-exempt) as
    the deliberate-repeat escape hatch. `--retries` is clamped non-negative. +13 tests
    (109 total in test_openai_server.py) covering every defect above plus pins for
    multiline/two-per-line calls that already worked.

- openai-server stability (toward "almost a real OpenAI API" for benchmark use):
  - **Retry-on-empty**: a completion whose CLI invocation came back empty or in an `error` meta
    state is re-run (`--retries`, default 1, 2s backoff) before the bridge gives up — a real
    OpenAI endpoint effectively never returns an empty 200, and one transient CLI hiccup
    (rate-limit blip, session startup race) should not zero a whole benchmark scenario. A resume
    that "succeeds" but produces an EMPTY answer now also falls back to a fresh run instead of
    returning `""`.
  - **OpenAI-style error surface**: an unexpected exception inside the bridge now returns
    `{"error": {"message": ..., "type": "server_error"}}` with HTTP 500 instead of a bare
    connection reset the client can't distinguish from a network failure.
  - **Estimated `usage`**: responses now carry ~4-chars/token estimates (flagged
    `"neoxider_estimated": true`) instead of hardcoded `0/0/0` — useful for cost panels, not
    billing-grade.
  - **Anti-echo prompt**: `TOOLCALL_INSTRUCTIONS` now explicitly tells the model not to restate
    already-executed calls in call syntax after a tool result — the prompt-side half of the echo
    defense (the parser-side dedup landed earlier).
  - `GET /health` additionally reports `timeout_seconds`/`retries`. +9 tests (96 total in
    test_openai_server.py): retry/fallback behavior (H._run exercised unbound with fakes),
    usage estimates, anti-echo prompt regression guard.

- openai-server: the Format-2 call parser now accepts a single positional JSON object argument —
  `world_command({"action":"spawn","targetName":"Enemy1"})` — in addition to `name=value` pairs.
  This is gpt-5.5's DOMINANT spelling (literally how an OpenAI SDK call is written); before this,
  every such line was silently dropped as prose, which zeroed whole CoreAI benchmark groups
  (a live gpt-5.5 run scored G5 50/100 with 4 scenarios at `tools=0` whose transcripts contained
  perfectly good calls — replaying the fixed parser over those exact captured outputs recovers
  10/10 previously-dropped call-shaped messages, 0 still dropped). A single positional SCALAR now
  also maps onto the function's sole parameter when the OpenAI `tools` JSON schema says it has
  exactly one (`execute_lua("print(1)")` → `{"code":"print(1)"}`); a scalar that looks like a
  failed `{...}` parse is deliberately NOT wrapped that way (would double-wrap into nonsense).
  New `tool_param_names()` helper; `extract_tool_calls()` takes an optional `tools=` argument
  (old call sites without it keep working). `TOOLCALL_INSTRUCTIONS` documents the accepted
  spelling. +12 parser tests (79 total), including verbatim shapes from the live failing run.

- Security/correctness hardening (the bridge is now genuinely a chat-only completion endpoint,
  not just "a CLI told not to use its other tools"): every subprocess the bridge launches now gets
  `AGENT_CHAT_ONLY=1` in its env, which `providers/{codex,claude}/provider.sh` react to with REAL
  CLI-level restrictions rather than a prompt-only ask. codex runs with `--sandbox read-only
  --ignore-user-config` (blocks file writes/shell execution; skips `~/.codex/config.toml`, where
  this machine's real `[mcp_servers.*]` are defined). claude runs with `--strict-mcp-config` (zero
  MCP servers) plus `--disallowedTools Bash,Edit,Write,NotebookEdit,Task,WebFetch,WebSearch`.
  Motivation: a CLI subagent has its own real, separately-configured tool access (this machine has
  a live `unityMCP` registered for both codex and claude) — without this, a model could reach for
  the REAL tool instead of answering in the format the calling application expects, silently
  mutating live state the calling application never asked it to touch. Verified live:
  `-c mcp_servers={}` on the codex command line did NOT actually stop a real `unityMCP.manage_tools`
  call from succeeding against a live Unity Editor (list_groups came back with real data) --
  `--ignore-user-config` does (list_mcp_resources came back empty, and the model correctly reported
  no MCP tools available). Asking the hardened bridge directly to "use unityMCP" got a correct
  refusal from both engines, no side effects, no hang. A normal `agent.sh run`/`reply` OUTSIDE the
  bridge (AGENT_CHAT_ONLY unset) is completely unaffected and keeps full file/shell/MCP access,
  confirmed live (wrote a real file successfully). `openai_server.py`'s prompt was also rewritten:
  a new `BASE_INSTRUCTIONS` block (prepended to every prompt, tools or not) states plainly that the
  session has no MCP/skills/tools, and `TOOLCALL_INSTRUCTIONS` was reframed away from "You are
  acting as X, NOT an autonomous agent" -- that identity-override phrasing was OBSERVED LIVE to get
  refused by Claude Code as a prompt-injection attempt; the new framing ("the external application
  wants you to draft a call for its own downstream execution") does not. opencode/gemini have no
  equivalent restriction yet -- their CLIs weren't verified to have an analogous flag, documented
  as a known gap rather than guessed at. Tests: new `ChatOnlyEnvTests` (python) +
  "AGENT_CHAT_ONLY sandboxing" section (bash).
- Fix (tool-calling recognition — the big benchmark win): the bridge's tool-call reparser now
  ALSO recognizes literal `name(arg=value, ...)` call syntax, not only a JSON
  `{"tool_calls":[...]}` block. Root cause surfaced by running CoreAI's Game-Creation Benchmark
  through the bridge on `gpt-5.3-codex-spark`: the model actually SOLVED scenarios (e.g. a full
  50+ object castle in G6, `world_command`/`execute_lua` calls in G1–G5) but wrote the calls the
  way a CLI agent naturally would — `world_command(action="spawn", targetName="Tower_NW", x=-6,
  ...)` as plain text — instead of the prompted JSON, so the JSON-only reparser saw zero tool
  calls and scored those scenarios 0%. `extract_func_calls` parses every `name(...)` whose name
  is a known tool (parenthesis-balanced, quote-aware, top-level arg split so a value containing
  commas/braces like `"{10,20,30}"` stays intact; values typed via JSON→literal→bare-string), and
  `extract_tool_calls(text, names)` falls back to it after the JSON paths. Engine-agnostic (helps
  claude/opencode/gemini too). Verified live: a multi-object `world_command` build returned 3
  correct `tool_calls`. Covered by new `FuncCallSyntaxTests`.
- Stronger tool-calling prompt: it now states the model has no shell/filesystem and the ONLY way
  to act is to emit a call; that *describing* an action in prose ("I called X", "Execution
  succeeded") is IGNORED and treated as a failed turn; that it may emit as MANY calls as the task
  needs; and it advertises BOTH accepted formats (JSON block or `name(arg=value)` lines). Observed
  live steering codex to emit clean JSON on its own.
- Note on speed (asked about while benchmarking): each bridge turn is a full cold `codex`/`claude`
  CLI process (no warm daemon exists to reuse), so per-turn latency (~15–50s) is inference +
  process start, not something the bridge can cache away — measured `-c mcp_servers={}` made no
  difference. The existing session model already resumes (sends only the new tail) within one
  conversation; across the benchmark's many independent scenarios a fresh session per scenario is
  correct, not waste. The real throughput win here is fewer FAILED scenarios (hence fewer retries)
  from the tool-call fix above.
- Hardening (from a second independent codex audit of the fixes below):
  - The codex provider resolves a working `python3`/`python`/`py` (with a real smoke test, so a
    Windows WindowsApps alias stub is skipped; override via `AGENT_PYTHON`) and, if none works,
    degrades to a raw `cat` passthrough instead of hard-failing the whole codex run.
  - `_provider_codex_emit` now exits non-zero when there is no `agent_message` (auth/rate-limit/
    schema drift), so the `PIPESTATUS[1]` guard marks the task failed instead of "done with junk";
    and it neutralizes the pathological case where the answer itself contains a line exactly equal
    to `---------- output ----------` (a trailing space stops `last_output` truncating there).
  - `reply_agent` (bridge) additionally rejects a reply whose task did not end in a good state
    (`done`/`waiting`): agent.sh writes the reply header before dispatch, so a provider that fails
    AFTER the header grows the log — the earlier length-only guard would have returned that failed
    block as the answer. Now `_run` falls back to a fresh run.
  - `openai_server.last_output` is line-anchored (whole-line marker match) like agent.sh's awk,
    instead of a substring `rfind` that could truncate an answer containing the marker text
    mid-sentence.
  - Verified live after these changes against `gpt-5.3-codex-spark`: a 6-turn growing-history
    chain stayed ONE underlying session (1 `[run]` + 5 `[reply]` blocks) and recalled facts from
    turns 1–3 at turn 6; fresh/continuation/tool-calling all still clean. Tests: 84 python + 58
    bash.
- Fix (codex clean output): the `codex` provider now runs `codex exec --json` and extracts
  ONLY the final agent message (`_provider_codex_emit` in `providers/codex/provider.sh`),
  instead of letting codex's plaintext `exec` dump its startup banner / session id / ERROR-log
  lines / "tokens used" footer / cp866-mojibake OS-notification line into the same stream as the
  answer. This supersedes the earlier "documented, not fixed" codex-chrome and mojibake notes
  below: `agent.sh last`, the GUI chat view, and the openai-server bridge's `content` now all
  get a clean codex answer. The parser re-emits a `session id: <uuid>` line (so agent.sh's
  resume grep keeps working) plus a synthetic `---------- output ----------` marker so
  `last_output` slices to just the answer; on any failure with no agent message it passes the
  raw stream through so auth/rate-limit errors stay visible. Verified live end-to-end against
  `gpt-5.3-codex-spark`: fresh completion, multi-turn context recall via resume, and a
  divergent unrelated turn (new session) all returned clean one-word answers. Covered by new
  unit tests (`_provider_codex_emit` cases in `tests/test_agent_sh.sh`).
- Fix (bridge stale-answer guard): `reply_agent` in `openai_server.py` returned
  `last_output(read_log(name))` unconditionally, so if a resume appended nothing to the log
  (e.g. `agent.sh reply` died before writing a block because no session id resolved) the bridge
  silently echoed the PREVIOUS answer as if it were the new one. It now detects that the log
  didn't grow, returns `None`, and `_run` falls back to a fresh run with the full history.
  Covered by new `ReplyAgentStaleGuardTests` in `tests/test_openai_server.py`.
- Fix (codex provider exit code): `provider_codex_run_cmd`/`provider_codex_resume_cmd` now
  surface a `_provider_codex_emit` (Python parser) failure via `PIPESTATUS[1]` instead of
  masking it behind codex's own exit code, so a missing/crashed Python interpreter can't mark a
  task "done" with empty output.
- Known trade-off (accepted, systemic): the answer boundary is still the exact line
  `---------- output ----------`; a provider answer that literally contains that line on its own
  would be truncated by `last_output`. This has always been true for every provider (agent.sh
  writes one such marker per turn) — the codex `--json` path adds a second synthetic one but no
  new failure mode, since the trigger is the same never-observed literal string.
- Fix: `codex` sessions resumed via `agent.sh reply` silently drifted to a different
  model/effort than they started with (a `-m spark` session came back as `gpt-5.5` on
  resume) — `codex exec resume` does support `-m`/`-c model_reasoning_effort=`
  (confirmed via `--help`), it just wasn't being forwarded.
  `provider_codex_resume_cmd` now passes both, matching `claude`'s existing resume
  behavior (`PROVIDER_CODEX_RESUME_NEEDS_MODEL=1`). Verified live: the resumed
  session's own banner correctly reports the original model/effort after the fix.
  Caveat: a bare `reply` with no explicit `-m` still resolves to the provider's
  default rather than the task's original model — this was already true for
  `claude` and is now consistent for `codex` too.
- New `tests/live_smoke_openai_server.py`: a standalone, deliberately-manual end-to-end
  smoke test for `openai_server.py` against a real CLI subagent (not part of the fast
  unit suites, since it costs real subscription usage) — health/error responses, a
  fresh completion, session continuation with real context recall, a tool-call round
  trip, divergence, `/reset`, idle-timeout expiry, streaming, and concurrency, all
  against a scratch `AGENT_CLI_LOGS` that never touches the real one. Verified live:
  23/23 checks passed against `claude`.
- Stable, documented GUI port: `gui.py` resolves explicit CLI arg > `$AGENT_GUI_PORT`
  env var > `8765` default, instead of drifting across manual invocations.
- `neoxider` bare invocation now prints a usage summary instead of auto-opening the
  browser GUI; `neoxider gui [port]` opens it explicitly, `neoxider help` prints the
  full `agent.sh` command reference.
- New `/api/stream?task=<name>` (Server-Sent Events) and `/api/wait?task=<name>&timeout=<sec>`
  endpoints — real-time log tailing and a synchronous blocking-poll convenience call,
  so the API can be consumed without a manual polling loop.
- Provider plugin architecture: `providers/<name>/provider.sh` + `provider.json`,
  `agent.sh provider-info <engine>` — adding a provider is now one new directory, zero
  edits to `agent.sh`/`gui.py`.
- GUI refactor: modular `static/*.js`/`static/style.css` instead of one large
  `gui.html`, i18n (English default, Russian second locale, easy to add more),
  cached + manually-refreshable doctor/rate-limit panels, dropped the redundant
  status dot, prettier scrollbars.
- Concurrency-safety fixes for shared `LOGDIR` access from multiple concurrent
  processes/installs (atomic `meta_set`, collision-resistant auto task names).
- Separate model + effort selectors in the GUI (today effort is baked into the model
  alias string).
- Audited full-auto/non-interactive flags for every provider; documented in the README.
- New `agent.sh openai-server` command + standalone `openai_server.py`: an
  OpenAI-compatible `/v1/chat/completions` HTTP bridge backed by a CLI subagent
  (claude/codex/opencode/gemini), so any OpenAI-compatible client can use a CLI-agent
  subscription as its "model" instead of a real provider API key.
- `stream: true` and `tools`/function-calling support in the bridge, both emulated on
  top of the underlying CLI: streaming replays an already-finished answer as
  word-sized SSE chunks (connection closed after `data: [DONE]`); tool-calling is
  prompted (fenced JSON tool-call block) and reparsed into a real OpenAI `tool_calls`
  response.
- One bridge process = one fixed engine/model/effort; run several instances on
  different ports to compare models/providers side by side.
- Verified live: non-streaming, streaming, tool-calling, multi-turn history, and a
  full tool-call → tool-result → final-answer round-trip against a real CLI subagent
  (Claude) all confirmed working end-to-end via curl, including two concurrent
  requests with no task-name collision. Wire-compatibility with CoreAI's
  Game-Creation Benchmark integration point (`COREAI_TEST_BASE_URL`) was confirmed by
  design/code-reading, not by running the actual Unity benchmark suite.
- Fix: the bridge could leak a stray fenced ```` ```json {"tool_calls":[]} ```` ````
  block into a plain-prose `content` string — observed live when a tool result was
  fed back and the model (correctly) decided no further call was needed but still
  echoed an empty tool-call block out of habit. `extract_tool_calls` now strips any
  recognized tool-call JSON fence from the displayed text regardless of whether it
  produced a real (non-empty) call, and the prompt instructions were tightened to
  discourage emitting it in the first place.
- Added a `messages` array required/non-empty validation (`400` instead of silently
  running an agent with an empty prompt).
- `/v1/chat/completions` requests now correctly return `400` for both an empty and a
  missing `messages` field, and `404` for any path that doesn't end in
  `/chat/completions` — verified live.
- Documented a real, pre-existing caveat surfaced by manual testing: `codex`'s
  non-interactive `exec` mode mixes its own startup banner/session-id/error-log lines
  into the same output stream as the answer (same raw text `agent.sh last`/the GUI's
  chat view already show for codex tasks) — this bridge does not attempt
  engine-specific cleanup, so `claude`/`opencode`/`gemini` are recommended when a
  clean `content` string matters to the caller.
  **(Superseded above: the codex provider now uses `codex exec --json` and returns a clean
  answer for all three surfaces.)**
- Root-caused an occasional garbled/mojibake line in `codex`'s raw output (e.g.
  `ᯥ譮: ,  䨪஬ ...`): it's a Windows OS notification ("process N terminated") printed
  in the console's cp866 codepage, mis-decoded as UTF-8 by the `utf-8`-assuming
  subprocess capture shared with `agent.sh`/`gui.py`. Documented, not fixed (project-
  wide capture behavior, out of scope for this bridge alone).
  **(Superseded above for the openai-server/`agent.sh last` codex path: the `--json` parser
  reads with `errors="ignore"` and keeps only the structured final message, so the mojibake
  line no longer reaches the answer.)**
- Fix: `model` in responses/`/health`/`/v1/models` showed the bare CLI alias with no
  version number (`"claude/sonnet-low"`, `"claude/opus"`), not which real model that
  alias resolves to. Added a `model_labels` alias→display-name map to
  `providers/{claude,codex,gemini}/provider.json` (`"sonnet"` → `"Sonnet 5"`, `"opus"`
  → `"Opus 4.8"`, `"haiku"` → `"Haiku 4.5"`, `"spark"` → `"GPT-5.3 Codex Spark"`, etc.);
  `model_label()` now shows `"claude/Sonnet 5 (low)"` / `"claude/Opus 4.8"`. Verified
  live end-to-end for both aliases.
- Confirmed (live, outside this bridge entirely) that `opencode` currently fails with
  `UnknownError: Unexpected server error` on every model tried, including an
  authenticated one (`zai/glm-4.5-flash`) — reproduces identically via the raw
  `opencode run` CLI with zero `agent.sh`/bridge involvement, so it's an
  environment/opencode-side issue, not a bug in this project.
- **Session-continuation model for `openai-server`, replacing the earlier stateless
  design**: one bridge process now keeps one ongoing chat session, not a fresh agent
  every call. The bridge remembers the `messages` array from the previous call, and
  when a new call's `messages` is a deterministic extension of it (exact prefix check,
  not a guess), only the new tail is sent to the *same* underlying CLI session via
  `agent.sh reply` (resume) instead of resending the whole growing history through a
  brand-new `agent.sh run`. Any mismatch (edited/rolled-back history, a genuinely
  different conversation, the first call ever, or a previous session that ended in
  `error`/`stalled`) falls back safely to a fresh `agent.sh run` with the full history.
  This both avoids resending an ever-growing prompt and lets the underlying provider's
  own prompt caching apply, since the CLI sees one real growing conversation instead of
  a brand-new mega-prompt every time.
- Added `"supports_resume"` to every `provider.json` (`claude`/`codex`: `true`;
  `opencode`/`gemini`: `false`) — engines without resume support always take the
  fresh-run path, every call.
- New `POST .../reset` endpoint: clears the remembered session (drops the remembered
  `messages`/task, wipes the scratch working dir unless `--dir` was pinned to a real
  project) so the next call starts completely fresh. `GET /health` and `GET /` now also
  report `session_active` (bool) and `session_turns` (message count in the remembered
  array).
- New `--session-ttl` flag (original default `1800` = 30 minutes; now `600` = 10 minutes):
  an idle session is treated
  exactly like a dead one once it's gone unused longer than this, so an abandoned
  conversation can't be resumed forever or grow unbounded. `GET /health` now also
  reports `session_idle_seconds`/`session_ttl_seconds`. Verified live with
  `--session-ttl 8`: an extension call sent 12s after the last one correctly fell back
  to a fresh `agent.sh run` with the full history instead of resuming (task count
  incremented, log showed a `[run]` block, not `[reply]`) — same correct answer either
  way, just without the token-saving continuation.
- The session's working directory now persists for the session's whole lifetime
  (previously a disposable per-call scratch dir) — wiped and recreated only when a
  brand-new session starts (divergence, reset, or first-ever call), never touched when
  `--dir` pins a real project path.
- Verified live: Claude — a 2-turn history followed by a 3rd-turn recall question
  produced the correct answer, and the task log showed exactly one `[run]` block
  followed by one `[reply]` block containing only the new tail; the task-file count
  stayed at 1 across 4 sequential calls (8 messages of session state). A genuinely
  different conversation sent next correctly triggered a new session (task count
  1→2, `session_turns` reset to 1). `POST .../reset` correctly cleared the session
  (`session_active` back to `false`), and the next call after reset started yet
  another new session (task count → 3). Streaming (`stream: true`) works on a
  continuation call too, not just fresh sessions.
- Verified live: Codex — the same continuation mechanism reused the same underlying
  session id across 2 calls, task count stayed at 1, and correctly recalled a fact
  from 2 turns earlier.
- Verified live: concurrency safety — two genuinely concurrent, unrelated one-shot
  requests both got their own correct answers with zero cross-contamination; the
  `SESSION_LOCK` serializes overlapping requests, and since the second request's
  messages don't extend the first's, it correctly falls back to its own fresh session.
- Verified live: Gemini (no resume support) — every call, including an "extension"
  one, correctly created a brand-new task, with zero errors, confirming graceful
  degradation for engines without `supports_resume`.
- Documented a new, pre-existing `codex`/`agent.sh` quirk surfaced by this work:
  `provider_codex_resume_cmd` does not forward the `--effort`/model flags on resume
  (unlike `claude`, which needs and gets them re-sent) — a resumed `codex` session may
  silently run at a different reasoning effort than the one it started with.
  **(Superseded above: `provider_codex_resume_cmd` now forwards `-m`/`-c
  model_reasoning_effort=`, `PROVIDER_CODEX_RESUME_NEEDS_MODEL=1`.)**

## [0.1.0] - 2026-07-01

Initial public version.

### Added

- `agent.sh`: non-interactive CLI-subagent wrapper (Codex, Claude Code, opencode,
  Gemini CLI) — `run`/`reply`/`log`/`last`/`status`/`list`/`doctor`/`gui`. One
  thread-per-task log+meta model, durable markdown checkpoints, liveness/state
  detection ("did the agent ask a question?"), `-p` `PROGRESS.md` protocol for
  long-running tasks.
- `gui.py` + `gui.html`: zero-dependency local web GUI — project/subagent tree,
  chat-style thread view with markdown, provider/model picker with an adaptive
  rate-limit panel, folder browser, resizable panels, toast notifications with
  history, optional "open in a real terminal" checkbox.
- `neoxider` launcher command (bash + PowerShell): no-arg opens the GUI, any other
  argument passes through to `agent.sh`.
- Claude Code plugin packaging (`.claude-plugin/plugin.json` + `marketplace.json`) —
  installable via `/plugin marketplace add` + `/plugin install`, no file relocation
  needed (root-level `SKILL.md` auto-detects as a single-skill plugin).
- MIT license.

### Fixed

- `<name>.meta`'s `model=` field now records the *resolved* model + effort (e.g.
  `claude-sonnet-5-high`, `gpt-5.3-codex-spark-medium`) instead of the raw CLI alias
  or the literal string `"default"`.
- Pinned Claude's default model to the explicit id `claude-sonnet-5` (the `sonnet`
  CLI alias was resolving to a stale `claude-sonnet-4-6` on this account/CLI version)
  with `effort high` by default.
