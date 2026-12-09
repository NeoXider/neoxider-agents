# GUI internals (`neoxider gui`)

Design notes and implementation details for the web control panel. The short operating
summary lives in [SKILL.md](../SKILL.md); this file is for anyone changing `gui.py` /
`gui.html` / `static/*`.

Actions invoke `[sys.executable, agent.py, ...]` directly with hidden startup flags on Windows.
Neither the GUI nor the bridge searches for Git Bash/WSL. OpenCode model discovery and optional
native servers unwrap npm `.cmd` launchers into native executable/Node commands, with a hidden
`cmd.exe` fallback for fixed launcher arguments. Historical
`/c/...` paths are still accepted for state compatibility; the core translates them to native paths.
`terminal=true` is the only explicit visible-console mode for task/bridge launches.

The Windows live audit on 2026-10-07 found zero new visible consoles with the default
OpenCode configuration, and six visible `Cua.AgentCursorOverlay.default` GUI overlays.
Their process chain was `cua-driver.exe -> pythonw.exe -> opencode.exe -> core`: the configured
`computerUseStdio` / `cua-driver` MCP servers start a cursor overlay while loading their schemas.
Hidden subprocess flags hide console processes; configured GUI helpers can create their own
windows. The isolated acceptance profile disables those two MCP servers per process through
`OPENCODE_CONFIG_CONTENT` with `mcp.<name>.enabled=false`, retaining built-in shell tools and
other MCP servers. It does not edit the user's global OpenCode configuration. Default-profile
GUI visibility and isolated-profile results must be reported separately.

The installed Cua driver help strings describe `--no-overlay` for both `serve` and `mcp`,
so its MCP command can use `cua-driver.exe mcp --no-overlay`. The
[daemon reference](https://cua.ai/docs/cua-driver/reference/cli/daemon) documents the switch;
the [MCP reference](https://cua.ai/docs/cua-driver/reference/cli/mcp) omits it. This installed-version
flag was found through a read-only binary audit, rather than a live MCP launch. No environment
override was established. The isolated acceptance profile does not test that flag.

A lightweight local web control panel (python-stdlib, zero dependencies): a
project→subagents tree on the left, a chat with the agent (markdown + bubbles) in the center,
launching a new task and the selected provider's limits on the right, a `doctor` button with all
the limits. Status is conveyed by the activity/topic emoji (✅⏳❌⚠️📖✏️🔧💭🐛🧪…) plus a state
dot with an accessible label (colour alone is not the only signal: the label/tooltip names the
state); done tasks are struck through, other finished states dimmed.

Files: `gui.py` (backend) + `gui.html` (thin shell) + `static/*.js`/`static/style.css` (modular
frontend, one file per concern — tasktree/tree/chat/composer/theme/modals/toasts/splitters/i18n/app) + `locales/*.json`.

Phase 2B retention is independent of the raw transcript. Task cards retain the original prompt
title from `.original.prompt`, queue count, compact digest activity and failure reason after
`.log` pruning. The chat falls back to `.answer` as a plain text result block when the raw log
is absent; retained answers follow the existing pagination/block-size cap and cache invalidation
rules. This fallback does not reconstruct old conversation turns or provider tool arguments.
The default raw log is a 2 MiB tail with a 24-hour TTL; start a task with `--log` for a full
transcript. TTL deletion is lazy on the next CLI/GUI state read, without a background sweep.
Default `fan` discards launcher stdout; only `--log` creates `.launcher.log`.
All these artifacts stay under `AGENT_CLI_LOGS`. The progress checkbox is unchecked
by default and forwards `--progress`, requesting `.neoxider_agents/progress/<task>.md` only when selected.

- **Worker lifetime**: tasks launched through the GUI run independently of the panel by default.
  Closing or restarting the GUI leaves the same running workers and sessions available on reconnect.
  Start the GUI with `AGENT_GUI_KEEP_WORKERS=0` to tie newly launched workers to that panel process.
  Use Stop to stop a task explicitly. If a worker itself died, use the separate session recovery flow.
- **Stable port**: resolved as explicit CLI arg > `$AGENT_GUI_PORT` env var > `8765` default, so the
  URL is bookmarkable across restarts instead of drifting between manual invocations. That priority
  is fixed; only the busy-port behaviour is smart (next bullet).
- **Loopback by default; `--lan` needs `--token`** (`parse_argv()`, a pure function so the rule is
  unit-testable without binding a socket). This panel is strictly more dangerous than the API
  bridge: `POST /api/run` launches a real subagent in full-auto mode in any directory the caller
  names, so binding the network without authentication is remote code execution — `parse_argv`
  raises `SystemExit` with an explanation rather than starting. Auth itself is `gui_authorized()`:
  no token configured → tokenless loopback mode with JSON/same-origin POST guards plus a Host
  allow-list on **every** request (GETs included: the `Host` header must name localhost/a loopback
  IP, else 403 — DNS-rebinding defence); token configured
  → every client, including loopback and reverse-proxy traffic, must pass a constant-time compare
  against `?token=` / `X-Agent-Token` / the `agent_gui_token` cookie. A successful query-token
  bootstrap sets an HttpOnly, `SameSite=Strict` cookie and immediately redirects to a query-free
  URL. `is_our_panel()` authenticates its own probe when a token is configured.
- **Idempotency vs. a squatted port** (`choose_port()`): one GUI for all providers, `LOGDIR` is shared,
  so a repeated `gui` must not crash or duplicate anything. But "the bind failed" and "my panel is
  already running" are NOT the same thing — the old code assumed they were, and when an unrelated
  WebSocket server happened to hold `8765` it printed "already running", opened a browser tab and the
  tab died with `invalid Connection header`. Now the occupant is *identified* first: `is_our_panel()`
  GETs `/api/tasks` and checks the response's shape (shape, not a version header, so an older running
  panel is still recognized). Outcomes:
  `asked` (free → bind it) · `ours` (reuse, just open the browser) · `moved` (foreign occupant → next
  free port + a `!!!!` banner with the real URL) · `none` (nothing free in +50 → an explicit error,
  never a silent no-op). Parallel workers each write to their own `<name>.meta/.log`, so a shared
  overview is safe (and concurrency-safe at the file level too — `meta_set`'s read-modify-write is
  wrapped in per-task file locks in the Python core).
- **Task liveness** — `gui.py`'s `eff_state()` mirrors the core's basic owner-liveness rule.
  Its clock uses retained `activity_epoch` and digest timestamps when the raw log is gone.
  The rule originated as a mirror of
  `agent.sh`'s. It used to have its own rule ("running + log quiet for 5 min = stalled"), which
  contradicted the CLI's ("pid alive = running") on every long task: a codex step buffers its output
  and flushes the log only when it ends, so an honest 10-minute task read as *stalled* in the panel
  while `agent.sh status` called it *running*. The shared machine is: pid dead → `stalled`; pid alive
  + quiet longer than `AGENT_STALE_SEC` → `idle` only when the launcher's recorded
  `AGENT_SILENCE_SEC` is positive. Other live tasks show `running`. `idle` counts as live
  everywhere (`LIVE_STATES`) — `/api/wait` keeps waiting, the SSE log stream stays open, and
  `agent.sh clean` (including `--purge`) skips it exactly like `running` so a live process's
  `.log`/`.meta` cannot be deleted while it is still writing.
  The pid check crosses the git-bash/python boundary through `winpid=` in `.meta` (a git-bash pid is
  meaningless to native python). **Never probe with `os.kill(pid, 0)` on Windows** — there it is not a
  probe, it calls `TerminateProcess` and would kill the very task being asked about; `pid_alive()`
  uses `OpenProcess` + `GetExitCodeProcess` instead.
  **One known divergence:** the CLI's `eff_state` additionally checks for a live ENGINE descendant
  (not just the wrapper pid) before calling a quiet task `idle` — a wrapper stuck on a blocked read
  can stay alive long after the real engine process under it has died (see SKILL.md, "Liveness means
  the ENGINE, not the wrapper"). `gui.py` does not yet do this (no cheap process-tree enumeration on
  Windows in this GUI path), so a task the CLI now correctly calls `stalled` may still show
  as `idle` here until this is ported. Terminal states `limited` (a provider-level failure —
  usage/rate limit, quota, auth, unavailable model) and `silent` (the no-output watchdog fired), pass
  through `eff_state`'s `st != "running"` branch unchanged. Phase 2B gives both dedicated icons,
  header state pills, escaped/redacted `reason=` text and warning toasts on transitions.
  They count as settled and have no Stop button; existing Send message can resume when supported.
- **Watchdog kills are surfaced, not hidden**: a task killed by `AGENT_TIMEOUT_SEC` carries
  `timeout=<secs>` in its `.meta`, which the chat header shows as a `⏱ killed after Ns` pill and the
  toast reports instead of a bare exit code.
- **Task controls**: authenticated `POST /api/task/stop` and `POST /api/task/send` use the same
  token and JSON/same-origin guards as other mutations. The selected task offers **Stop**
  (**Остановить**) and **Send message** (**Отправить сообщение**). A running send queues a
  follow-up through `agent.sh send`; a settled send resumes its saved session. Task cards expose
  queued count and recent activity, and render `stopped` as `⏹ stopped` / `⏹ остановлен`.
  Stop preserves the session, inbox, retained result/activity and any opt-in progress, so the CLI's `restart` can
  continue it. These endpoints delegate lifecycle control to the wrapper rather than killing
  arbitrary PIDs supplied by the browser. Resume-incapable providers report an explicit error.
  Send accepts JSON `{task, message, now?: bool, terminal?: bool}` (`answer` is a compatibility
  alias for `message`) and returns `{ok: true, accepted: true}` after launching the CLI, not
  after provider completion. Check task status / `last_send_error` for delivery or preflight
  failures. The GUI limits messages to 20 000 UTF-8 bytes; use CLI `--prompt-file` for longer
  text. Stop accepts `{task}` and returns `{ok: true}` only after a successful CLI stop.
  Both reject malformed requests with 400 and missing tasks with 404; stop errors return 409
  and launch/timeout errors 500. The send button label follows the task's `capabilities`
  (from `provider_capabilities()`): plain send only counts as steering with `AGENT_STEER=1` opted in
  (claude/glm; steering is off by default), "interrupt" for interrupt
  engines, "delivers after this turn" otherwise; capabilities ship in `/api/tasks` rows,
  `/api/models`, and the dialog payload.
- **Wave-2 endpoints**:

  | Endpoint | Purpose |
  |---|---|
  | `GET /api/dialog?task=N[&after=SEQ][&before=SEQ][&limit=N]` | incremental records from `NAME.dialog.jsonl` (C1); `after` omitted → newest `limit` (default 200), `before=SEQ` pages older. `full=1`/`since`/`offset` keep the legacy step payload |
  | `POST /api/task/handoff` | Transfer… dialog: build + run `handoff --json` (live source needs `stop_source`, else 409) |
  | `GET /api/storage` | `clean --space --json` report as-is (sizes by kind) |
  | `POST /api/storage/free` | `clean --space` with kind/dry-run filters; preview first (dry-run), then confirm |
  | `POST /api/storage/autoclean` | persist `auto_clean_days` (0 = off) via core config |

  Chat rendering is incremental over the dialog journal: records merge by `seq` into keyed
  blocks (no full re-render, no flicker on heartbeat updates), tool/thinking/activity blocks
  start collapsed, and the composer shows an optimistic pending bubble that settles to the
  queued/delivered receipt state. `/api/tasks`: live tasks are always included on the first
  page (merged page sorted by `updated` desc), settled rows paged by `offset`/`older_than`
  cursor with `ETag`/`If-None-Match` → real HTTP 304, so the Fleet strip never waits behind
  thousands of settled rows.
- **Dialog chat view** (`GET /api/dialog?task=<name>[&full=1|&limit=N]`, parsed by `parse_dialog()` /
  `parse_output_blocks()` in `gui.py`, rendered by `static/chat.js`): the chat tab shows the available
  conversation tail, Claude-Code-style — `run`/`reply` steps in order with a separator
  line (kind · timestamp · duration), the full prompt of each step, and the step's output as
  ordered blocks. Tool calls render as one compact line (tool name + first line of the argument +
  duration when known) and expand on click to the full arguments + result; **expand all / collapse
  all** buttons act on the whole dialog, and the expansion state lives in a `Set` keyed
  `task:step:block`, NOT in the DOM, so the 3s auto-refresh restores it exactly (losing expansions
  on every poll was the old view's worst failure mode). Thinking/reasoning blocks are parsed into
  the data but hidden by default (a 💭 toggle in the header shows them, off by default) — nothing
  is stripped from the log itself. Durations use one short format (`fmt_dur()` in gui.py, mirrored
  by `fmtDur()` in util.js: `1.2s` / `45s` / `3m 20s` / `1h 5m`); per step they come from the next
  step's header timestamp (or the log's mtime for the final step), per tool call from codex's own
  `Wall time: N seconds` / `succeeded in Nms:` lines; a still-running last step ticks live (1s,
  using the server clock offset from the payload). Where the log has no timestamps, NOTHING is
  shown rather than a made-up number. Engines log differently, so the output parser is layered and
  always degrades to raw text — never an empty pane, never an exception: (1) the current
  `========== [run] ts | … ==========` step format; (2) legacy codex plaintext (`user`/`codex`/
  `thinking`/`exec` marker lines; a `user` block becomes the step prompt when there is no
  `> PROMPT:` section, banner chrome and `tokens used` are dropped); (3) raw structured JSONL
  (codex `exec --json` `item.completed` events, kimi stream-json roles with `tool_calls`, claude
  stream-json `assistant`/`user` envelopes) — possible verbatim in a log when a provider's cleanup
  layer cats the raw stream; (4) anything else → one raw text block. A JSON-looking line inside
  ordinary prose does NOT trigger the JSONL path (it requires recognised event/role types).
  Payload bounds: the default response is the LAST 30 steps (`_DIALOG_STEP_LIMIT`) with any single
  block capped at 20 000 chars (`_DIALOG_BLOCK_CAP`, flagged `truncated`); the header then offers
  **show the whole dialog (N steps)** which refetches with `full=1` (every step, every byte), so
  the full text is always reachable without opening the `.log` by hand. Parsed steps are cached
  server-side keyed by `(name, mtime, size)`, so the auto-refresh re-parses only when the log
  actually changed; the client likewise rebuilds `#chat` only on a real change (mtime/size/state/
  view-mode key), preserving scroll and expansions. `/api/thread` (raw log) and the SSE
  `/api/stream` are untouched — `bridgetab.js` still consumes them.
- **Chat history, tool calls, thinking, queue (2026-10-14).** `/api/dialog` also takes
  `&limit=N` (1..1000): the client starts at 30 steps and "load earlier" (button, or scrolling to the
  top after the user has scrolled) grows the window by 30 while keeping the reading position
  (`scrollTop += newHeight - oldHeight`). Auto-scroll happens only when the view was already at the
  bottom; otherwise a "↓ new messages" button appears. The payload adds `pending` (inbox `N.msg`
  files not yet delivered, oldest first, max 20, text redacted and capped at 4000 chars, with the
  receipt id/state when the journal has one), `outcome` (`state`/`exit`/`reason` of a finished
  task, rendered as a system note) and `parent`. Every prompt/text/tool string is passed through
  `activity.redact()` once when the parse is cached. Tool blocks carry `status`
  (`ok`/`error`/`running`/"") and `code` (exit code); the parser now also reads opencode
  `run --format json` parts (`text`, `reasoning`, `tool_use` with `state.status/input/output/time`,
  `error`), codex `item.started` (a call in progress, completed in place by `item.completed` with
  `exit_code`) and claude `tool_result` matched by `tool_use_id` with `is_error`. A call still
  "running" in a step that is no longer live is shown without a status. Launcher chrome lines
  (`[agent-activity] …`, `[codex] activity: …`, `session id: …`) are dropped from raw-text output.
  Collapsed tool rows show name · telling argument (for JSON input: `command`, `filePath`, `path`,
  `pattern`, `url`, `query`, …) · ✓/✗ exit code · duration; the body (input / output, each clipped at
  4000 chars with "show all") is built only when opened. Consecutive thinking blocks share one thin
  "thinking hidden · show" marker and their text is not in the DOM until shown (per message via
  `shownThoughts`, globally via 💭, persisted as `agentgui_show_thinking`). Long prompts are clipped
  at 700 chars with "show all".
- **Unified diffs** (`static/diff.js`). The chat renders assistant fences labelled `diff` and
  unified patches in expanded tool output, including output from `git diff` and tools that
  return patch text. Each file shows its path and visible addition/removal counts. Hunk rows
  show old and new line numbers and use theme colours for additions and deletions. Hunks with
  more than 24 rows start collapsed and keep their expansion on refresh and when loading
  earlier steps. The parser works on redacted text and preserves surrounding tool output.
  Existing output limits and show-all controls still apply. Fleet's cached delta is a file
  summary, and the Tasks tab does not run `diff NAME` on selection.
- **Active tasks**. The Tasks tab shows a horizontally scrollable strip above the tree when
  any tasks are running or idle. Each button shows the state, task name, provider/model, age
  since the original launch, and the latest recorded activity. Selecting a button opens the
  chat and reveals the task in the tree, expanding its project and ancestors and clearing
  filters if they hide the task. The strip refreshes with `/api/tasks` every three seconds.
- **Composer** (`static/composer.js`): Enter sends, Shift+Enter (or IME composition) inserts a new
  line. `buildSendRequest()` is the exact `/api/task/send` body: `{task, message, message_id, terminal,
  now, model?, effort?}`; `message_id` is a fresh 32-hex UUID per message (`beginMessageSubmission`
  from fleet.js). `now` (= `send --now`) is only offered for a live task. The model select lists
  the catalog (`/api/models?engine=<task engine>`), effort the model's advertised modes or the
  provider hints; empty = keep. The server validates both against
  `[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,199}` (never option-like) and appends `-m/-f` to `send` or
  `restart` (Resume = `POST /api/task/resume {task, terminal, model?, effort?}`). The outbox keeps the
  last 20 messages per task and polls `/api/task/receipt` for each until acknowledged; a failed or
  unknown outcome is shown as such and never resent.
- **Tree** (`static/tasktree.js` = pure model, `static/tree.js` = view). Built from `parent` at any
  depth: a child nests under its parent even when it runs in another project folder (a small folder
  pill marks that); only roots are grouped by project. A parent that is not a task here (deleted,
  pruned, or an external orchestrator id) leaves the child as a root with an `↑ parent` hint; a
  parent loop (A→B→A, A→A) is cut at its lexically smallest member, marked ↻. Depth and subtree
  counters (total / running / errors / waiting) are computed iteratively — no recursion. `gui.py
  resolve_tree()` applies the same rules and adds `tree_parent`, `depth`, `parent_missing`,
  `parent_cycle` to `/api/tasks` rows for API consumers. The view is a flat ARIA `tree`
  (`treeitem` rows with `aria-level`/`aria-expanded`/`aria-selected`, roving `tabindex`) with
  delegated click/keyboard handlers, so the 3 s refresh (which skips the DOM write when the HTML is
  unchanged and restores focus otherwise) never loses state. Collapsed nodes, collapsed projects and
  the selected task persist in `localStorage` (`agentgui_tree_collapsed`, `agentgui_proj_collapsed`,
  `agentgui_sel`); selecting a task expands its ancestors. Filter: text over name/title/engine/model/
  state/dir/parent plus a state select; matches keep their ancestors and force expansion.
  Projects = tasks ∪ explicitly registered ones via 📂＋ (even with 0 tasks, `projects.json` in `LOGDIR`).
  The active project is on top and expanded; each project has its own scroll (`max-height`), so a large
  project (many tasks) doesn't push the others out of view. A narrow tree (container query, <340 px)
  hides the engine/model pill first.
- **How a child gets its parent.** `runtime.child_lineage()` puts `AGENT_PARENT=<task>` and
  `AGENT_TASK=<task>` into every provider process environment, and `lifecycle.execute()` records
  `-P` > `AGENT_PARENT` > the old parent. `lifecycle.checked_parent()` refuses a parent equal to the
  task or whose chain leads back to it (falls back to the previously recorded parent when that one
  is safe, else the task becomes a root); ancestors are read with a plain meta read (no pruning).
  `gui.spawn()` drops `AGENT_PARENT` when the panel itself runs inside an agent task (`AGENT_TASK`
  set), so tasks started from the panel are the user's, not that agent's.
- **Theme** (`static/theme.js`, loaded in `<head>` to avoid a flash): CSS custom properties with a
  dark base, `prefers-color-scheme: light` and an explicit `data-theme` (header button cycles
  auto → light → dark, `agentgui_theme`). All colours in `style.css` are tokens (`--bg`, `--panel`,
  `--sel`, `--bubble-user`, `--code-bg`, …); focus is a visible `:focus-visible` ring;
  `prefers-reduced-motion` disables animations. Below 1100 px side panels narrow; below 760 px
  the layout stacks.
- **Path normalization**: the GUI and core (native Python) write the same
  path differently (`C:\Git\X` vs `C:/Git/X` vs `/c/Git/X`). `gui.py`'s `to_git_bash_path()` converts
  ANY path to unix-style (`/c/...`) at the moment it's sent to `-C` / saved to `projects.json` — otherwise
  tasks from the GUI would be grouped separately from tasks in the same folder launched from the CLI.
- **"API" tab (OpenAI bridges)**: start/stop `agent.sh openai-server` bridges without the CLI. This
  is the only non-Tasks tab — the old standalone test-api tab was folded away (that feature lives in
  the CLI); `switchTab` now lives in `bridgetab.js`. Pick provider+model (default opencode/big-pickle,
  +effort/port/dir, localhost-vs-LAN, **API key**) → `POST /api/bridge/start` spawns the bridge in
  the background. The key is passed only through the child environment (`AGENT_OPENAI_KEY`), never
  process argv, and is never written into `bridges/bridge-<port>.json` — only `auth: true/false`.
  LAN startup without a key is refused by the bridge. Restarting an authenticated bridge requires
  re-entering its key so a model switch cannot silently downgrade protection.
  Each bridge self-registers a `bridges/bridge-<port>.json` in `LOGDIR` (see `openai_server.py`'s
  `register_bridge`); `GET /api/bridges` lists them and probes each one's `/health` for live status
  (session active/idle + turns). **Pruning is port-based, not health-based**: a registry file is
  removed only when `port_available()` says nothing is listening — a bound-but-slow bridge (busy
  handling a request, whose `/health` is momentarily unresponsive) is shown as **busy**, never
  deleted. (`/health` itself is lock-free so it stays instant even mid-completion.) Each row browses
  its request logs **inline**: `toggleBridgeLogs` lists the port's `openai-<port>-*` tasks and
  `toggleBridgeReq` expands one call's prompt+output in place. `POST /api/bridge/stop` kills the
  recorded pid (`taskkill /F /T` on Windows) and drops the file. The port is bind-checked before
  launch so a busy/reserved port fails fast. opencode's model list is fetched live via
  `GET /api/models?engine=` (`opencode models` through the hidden native Windows launcher); other engines fall back to `provider.json`. Frontend:
  `static/bridgetab.js` (ids are `brg-*` to avoid colliding with the folder-browser's `br-*` ids).
- **Providers are plugins**: each CLI lives under `providers/<name>/`. `provider.json`
  supplies labels, models, efforts and defaults; `provider.py` supplies resolution, command
  building and doctor output. The retained legacy Bash engine uses `provider.sh` for one release.
- **Model + effort are separate inputs** (`-f <effort>` on the CLI, its own dropdown in the GUI) —
  not baked into the model alias string anymore. `-f` overrides whatever a provider's own
  `_resolve` would have derived from an alias suffix, and is the *only* way to set effort for
  providers with no `_resolve` at all (opencode's `--variant`, still empty for gemini which has no
  effort concept). Backward compatible: an alias like `sonnet-high` still works if you don't pass `-f`.
- **Terminal**: an "open in terminal" checkbox (off by default) — when enabled, the GUI spawns `agent.sh`
  in a separate console window (`CREATE_NEW_CONSOLE`) where you can see live output. Without the
  checkbox, Windows launches are explicitly hidden with `CREATE_NO_WINDOW`/`SW_HIDE`, so the default
  terminal application cannot create stray command-line tabs.
- **Windowless long-lived servers**: on Windows, `gui` and `openai-server` prefer a no-console
  interpreter (`pythonw.exe`; override with `$AGENT_PYTHON_W`) when one exists, so the server itself
  never parks in a visible command window; `gui-launcher.bat` double-clicks into a hidden PowerShell
  host instead of keeping a console — set `NEOXIDER_GUI_VISIBLE=1` to keep it (tests and debugging do).
- **Toasts + history**: any completion/error/agent question — a popup notification for 3s, plus
  history via 🔔 (persisted in localStorage). Consecutive identical error toasts within a rolling
  60-second window collapse into one history row with an `×N` count and do not repeatedly pop up;
  success and user-action notifications remain distinct. A universal CSS spinner (`.spinner`) — for doctor,
  the limits panel, and the run/reply buttons while a request is in flight.
- **Doctor/limits are cached** (30s TTL) server-side, so switching providers or an idle poll doesn't
  re-shell-out to `agent.sh` every few seconds; a ⟳ refresh button next to the limits panel and inside
  the doctor modal forces a fresh fetch (`?force=1`). The panel never blanks while refreshing — it
  keeps the last-known-good data until new data arrives.
- **The doctor modal is cache-first** (stale-while-revalidate): on open it paints the cached text
  instantly via a non-blocking `/api/doctor?cached=1` (which never shells out — it returns `empty=1`
  only when nothing is cached yet), then loads fresh data on top and replaces once it arrives. A small
  header spinner shows while that fresh load is in flight over the cache; the body "running doctor…"
  spinner appears only on the genuine empty-cache first open (before prewarm has populated it).
- **Doctor snapshot update (current behaviour):** `agent.sh doctor --json` probes provider hooks
  concurrently and returns ordered structured data. `GET /api/doctor?cached=1` never shells out;
  it returns the last valid snapshot immediately, including `gui-doctor-cache.json` persisted beside
  the logs. A normal doctor request starts a background stale-while-revalidate refresh. The modal
  shows limit progress/reset cards first, then compact engine state/version/login rows; raw terminal
  output stays available behind a toggle. The explicit `deep check` button is the only path that runs
  `doctor --deep`, because it costs a real model call. Failed refreshes keep the last good snapshot.
- **i18n**: English by default, Russian as a second locale (`locales/en.json`/`ru.json`), switchable
  via the header picker (persisted in localStorage). Adding a locale is a drop-in `locales/<code>.json`
  — any key it doesn't cover falls back to English automatically, so a partial translation still works.
- **Splitters**: the left and right panels can be dragged with the mouse, width is saved to localStorage.
- Launch it via `agent.sh gui` (it sets the git-bash path for python); running `python gui.py` directly
  also works — there's a fallback to typical git-bash paths.
