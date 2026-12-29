# CLI environment variables

See the [CLI reference](CLI_REFERENCE.md) for command behavior and launch examples.

**Environment knobs** (all optional, all with safe defaults):

| Variable | Default | What it does |
|---|---|---|
| `AGENT_TEMP_TTL_HOURS` | `168` | Quiet hours before a scheduled sweep can remove designated disposable buffers. Zero disables automatic removal. |
| `AGENT_TEMP_PACK_HOURS` | `24` | Quiet hours before a scheduled sweep packs opted-in QA sequences. Zero disables automatic compression. See [retention](TEMP_STORAGE.md). |
| `AGENT_TIMEOUT_SEC` | `0` (off) | Optional wall-clock deadline for one step (`run`/`reply`/`send` turn). When set, expiry kills the whole process tree, appends `!! TIMEOUT: step exceeded AGENT_TIMEOUT_SEC=<N>s and was killed` and ends the task as `state=error exit=124`. |
| `AGENT_RETRIES` | `2` | Additional provider attempts after a transient failure. Set `0` when an outer caller (such as the API bridge) owns retries. Attempts stop when retrying could repeat autonomous side effects. |
| `AGENT_RETRY_DELAY` | `8` | Seconds between safe transient retries. |
| `AGENT_TRANSPORT_RETRIES` | `5` (`0` when `AGENT_RETRIES=0`) | Automatic retries of a turn the provider ended on a NETWORK fault (`provider.transport`, DNS `ENOTFOUND`, `ECONNRESET`, `ETIMEDOUT`, `fetch failed`...), for every engine, also when the turn carried queued messages (a `restart` or `send`). Each retry continues the same session; backoff 15s/30s/60s/120s. A turn that worked longer than `AGENT_TRANSPORT_RESET_SEC` before the fault starts a fresh budget, so a long task survives many separate blips. Quota, auth, rate-limit and unknown-model errors are never retried this way. When the budget runs out the task ends `state=error` with `gave up after N automatic retries` in the reason, `RETRIES EXHAUSTED` in the log and a desktop notification. |
| `AGENT_TRANSPORT_RESET_SEC` | `300` | A failed turn that ran at least this long made progress: the transport retry counter resets before it is retried. |
| `AGENT_NOTIFY_RETRY_EXHAUSTED` | `1` | `0` = no desktop notification when automatic retries run out (the exit code, the `OUTCOME` line and `pending` still report it). |
| `AGENT_FREE_LIMIT_RETRIES` / `AGENT_FREE_LIMIT_DELAY` | `4` / `300` | The OpenCode free tier's rolling limit (`429 provider.free-limit`, "Free usage limit reached", no reset time) is waited out: the same session is retried after 5, 10, 15 and 20 minutes (`DELAY` x attempt). Only after that the task ends `state=limited` and notifies. Paid quotas with a reset time stay terminal at once. `0` (or `AGENT_RETRIES=0`) switches the wait off. When the error carries the provider's own `retryAfterMs`, it wins: a hint up to `AGENT_FREE_LIMIT_MAX_WAIT` (default `1800` s) is waited exactly (+5 s); a longer one (observed 12.9 h) ends the task `limited` at once with `provider reports reset in N h (~HH:MM local)` in the reason and `limit_resets_at` in its meta - plan the wave around that time instead of relaunching. `probe` switches every lifecycle retry off, so it always ends within `--timeout`. |
| `AGENT_INBOX_MAX_TURNS` | `32` | Maximum automatic follow-up drain turns; reaching it leaves `waiting` with the inbox intact for manual `send --flush NAME`. |
| `AGENT_STALE_SEC` | `300` | Reporting threshold for quiet live tasks in the CLI. The GUI shows `running (no output for Nm)` only when the task has a silence watchdog enabled. |
| `AGENT_SILENCE_SEC` | `0` (off) | Set a positive threshold in seconds, such as `600`, to enable the no-output watchdog. If no new stream activity arrives within that threshold, the watchdog kills the process tree and records `state=silent exit=125`. |
| `AGENT_CODEX_USER_CONFIG` | unset | `1` = let codex load `~/.codex/config.toml` again. Off by default **on purpose** — see ["Codex: every shell command hangs"](CLI_REFERENCE.md#codex-every-shell-command-hangs-environment-issue). |
| `AGENT_CODEX_MCP` | unset | Re-add specific MCP servers to the isolated codex config: `AGENT_CODEX_MCP="unityMCP=http://127.0.0.1:8040/mcp,other=http://…"` → repeated `-c mcp_servers.<name>.url="<url>"`. For a local stdio server, use `name=cmd:command|arg1|arg2`. |
| `AGENT_CODEX_SANDBOX` | `danger-full-access` | Sandbox for normal Codex `run`/`reply` tasks. Set `workspace-write` or `read-only` to opt down. `AGENT_CHAT_ONLY=1` always forces `read-only` and ignores this variable. |
| `AGENT_CLAUDE_PERMISSION` | `--dangerously-skip-permissions` | Permission arguments for normal Claude `run`/`reply` tasks; for example, set `--permission-mode acceptEdits` to opt down. `AGENT_CHAT_ONLY=1` always uses `--permission-mode acceptEdits` and ignores this variable. |
| `AGENT_OPENCODE_TRANSPORT` | `server` | Default `server`: no `opencode run` client per task; the owner drives the OpenCode background service over HTTP (same agent loop, tools, permissions, skills, MCP; about 220 MB less per task, `docs/PERFORMANCE.md`). `client` keeps the per-task client. Chat-only, `AGENT_OPENCODE_STANDALONE=1` and isolated profiles always use the client; an unreachable service or a version outside 2.4.x uses it for that turn with one `[server-transport]` log line. `stop` interrupts the session on the service. Variables named with TOKEN, KEY, SECRET, PASSWORD, CREDENTIAL, COOKIE, PRIVATE, AUTH or PAT are not uploaded (worker shells see the service's values); `AGENT_OPENCODE_SERVER_ENV_PASS=GH_TOKEN,NPM_TOKEN` passes named ones. `AGENT_OPENCODE_SERVER_URL` / `AGENT_OPENCODE_SERVER_PASSWORD` select another `opencode serve` (plain http only on this machine unless `AGENT_OPENCODE_SERVER_INSECURE=1`); `AGENT_OPENCODE_SERVER_CONNECT_SEC` (15). |
| `AGENT_CODEX_TRANSPORT` | unset | `server` = Codex turns as threads of one shared `codex app-server` instead of a `codex exec` per task; manage it with `python -m neoxider_agents.codex_server status\|start\|stop`. Per-thread config replaces `--ignore-user-config`. `AGENT_CODEX_SERVER_URL`/`_TOKEN`, `AGENT_CODEX_SERVER_AUTOSTART=0`. |
| `AGENT_KIMI_TRANSPORT` / `AGENT_DEVIN_TRANSPORT` | unset | `server` = one shared `<engine> acp` per (engine, model) through a local host (`AGENT_ACP_HOST_IDLE_SEC` 300, `AGENT_ACP_HOST_KEEP_SESSIONS=1`); `inprocess` = no per-task Python adapter. A shared server's tools do not see per-task `AGENT_TASK`/`AGENT_PARENT`; stop cancels the session instead of killing a tree. |
| `AGENT_CLAUDE_LEAN` / `AGENT_CLAUDE_LEAN_MCP` | unset | `1` = the worker starts only the MCP servers named in `AGENT_CLAUDE_LEAN_MCP` (comma list, default none), copied from your Claude config for the task directory into a private strict MCP config; an unknown name fails before launch. Settings, permissions, hooks, plugins and skills stay. `AGENT_CLAUDE_MCP_CONFIG` = a ready file; `AGENT_CLAUDE_SETTING_SOURCES` only when set. |
| `AGENT_JUNIE_LEAN` / `AGENT_JUNIE_LEAN_MCP` | unset | `AGENT_JUNIE_LEAN=1` = capped JVM (`AGENT_JUNIE_JVM_OPTS` replaces the preset) and `junie list-models` reused for `AGENT_JUNIE_MODELS_TTL_SEC` (86400) instead of a second JVM per turn; MCP untouched. `AGENT_JUNIE_LEAN_MCP=none` starts no MCP server, `=a,b` only those (from the user and project `mcp.json`); an unknown name fails before launch. |
| `AGENT_STREAM_TEXT` | unset (= on for claude tasks) | Claude only. Unset means the provider streams (`--output-format stream-json`) so the log grows while the model works; `0` forces the old buffered `claude -p`, which prints nothing until the turn ends and therefore looks silent to the watchdog. `1` is the bridge's mode: stream, but no activity markers. |
| `AGENT_STALL_ALERT_SEC` | `300` | Stall **alert** for `wait`: when a watched running task's log has not changed for this long, `wait` stops early, prints `STALLED task=NAME silent=Ns` and exits with rc=5 while the worker keeps running, so the caller's harness notifies the orchestrator. Before alerting, `wait` first stops the hung task once and resumes it with a continue message in a detached `send` (`AGENT_STALL_NUDGE=0` disables this, `AGENT_STALL_NUDGE_TEXT` changes the message); it alerts only if the task is still silent 120 s after that. A task whose own command is still running (a background shell PID its CLI logged, a descendant process, or a process whose command line names the task directory or a `workdir` from its log) is quiet, not hung: it is never stopped and is reported only after `AGENT_STALL_JOB_ALERT_SEC` (default `3600`). The resumed turn runs detached, so it survives the wait that started it. `0` turns the alert off. |
| `AGENT_LEFTOVER_CONTINUE` | `1` | When a watched task ends its turn (done/waiting) while a long job it started is still running (Windows: a Unity, dotnet, node, python or shell process created during its run whose command line names the task's directory), `wait` resumes it once with "stay in your turn and wait for it" instead of settling it, and prints `CONTINUED task=…`. `0` turns it off. |
| `AGENT_STREAM_ACTIVITY` | set to `1` by agent.sh for background claude tasks | Adds one `[agent-activity] tool <Name>` line per tool call to the log, so a long tool-only stretch counts as activity for `AGENT_SILENCE_SEC`. Marker lines are stripped from `agent.sh last`/`status`; `agent.sh log` keeps them. |
| `AGENT_CODEX_DOCTOR_MODEL` / `AGENT_CODEX_DOCTOR_TIMEOUT` | `spark` / `60` | Model and hard deadline for `doctor --deep`'s codex shell check. |
| `AGENT_OPENCODE_RETRIES` | `3` | Automatic retries of a TRANSIENT opencode failure (stream error, connection reset, 502/503/504), each continuing the same session with a continue prompt; backoff 15s/30s/60s. Rate limits and timeouts are never retried. `0` disables. |
| `AGENT_OPENCODE_KEEP_SMALL_MODEL` | unset | `1` = leave the user's `small_model` alone. By default it is pinned to the run's `-m` model, because a dead local `small_model` (LM Studio not running) kills sessions that run on a healthy hosted model. |
| `AGENT_OPENCODE_STANDALONE` | unset | `1` = run `opencode run --standalone` (a private server per task) when the CLI advertises the flag. OpenCode 2.x otherwise attaches to its shared background service, whose MCP servers keep that service's environment, so per-task credentials for an MCP server (a LogicAtlas runner's `LA_TOKEN`) never reach it. |
| `AGENT_OPENCODE_FREETIER_COMPAT` | unset | `1` = chat-only opencode traffic uses the reduced-tool profile (`providers/opencode/chat-freetier.json`, `--agent neoxider-freetier`: no shell, writes, edits, prompts, subagents or MCP execution; file reads, todo/goal state and web reads stay) instead of the zero-tool one. Needed on routes whose provider gate refuses tool-less sessions — the OpenCode free tier answers those with `FreeTierError` 403. Default stays zero-tool; normal `run` tasks are unaffected either way. |
| `AGENT_OPENCODE_TOOL_KEEPALIVE` / `AGENT_OPENCODE_KEEPALIVE_SEC` | `1` / `60` | While a build/tool process exists in the task's process tree, print a heartbeat so a long `dotnet build`/lift is not killed by the no-output watchdog as `state=silent`. Windows only. |
| `AGENT_GUI_KEEP_WORKERS` | `1` | GUI-launched workers survive a panel restart. Launch the GUI with `0` to stop newly launched workers on panel exit. |
| `AGENT_GUI_PORT` | `8765` | GUI port (an explicit `gui <port>` argument still wins). |
| `AGENT_GUI_HOST` | `127.0.0.1` | GUI bind address. Anything but loopback also requires `AGENT_GUI_TOKEN`, or the panel refuses to start. `--lan` / `--localhost` override it. |
| `AGENT_GUI_TOKEN` | unset | Shared secret the GUI demands from every request when configured (`?token=` bootstrap, `X-Agent-Token`, or its HttpOnly cookie). Mandatory for `--lan`. |
| `AGENT_OPENAI_KEY` | unset | Default `--api-key` for `openai-server`: callers must send `Authorization: Bearer <key>`. Unset = open bridge (fine on loopback only). |
| `AGENT_OPENAI_HOST` | `127.0.0.1` | Bridge bind address (`--localhost` / `--lan` override it); every non-loopback bind requires an API key. |

Normal provider runs are intentionally full-auto: Codex uses `--sandbox danger-full-access`, Claude
uses `--dangerously-skip-permissions`, Gemini uses `--yolo`, opencode uses `--auto`, and Kimi uses its
auto policy. Every task has stdin closed, so an approval question cannot be answered and would hang
until the turn is stopped or an enabled watchdog fires. Codex's full-access default is also an explicit repository-owner
decision for Windows, where its sandbox helper rejected every attempted write (including
`patch rejected: writing is blocked by read-only sandbox; rejected by user approval settings`) and
made agents report changes instead of applying them. Use the two opt-down variables above only where
their restricted modes work and suit the task.

**Self-testing your own work.** If you just built or modified a local web service/API
(e.g. a Unity `HttpListener` debug endpoint, a small backend), you can verify it works
yourself before declaring the task done:

```bash
bash "$SK" test-api --base-url http://127.0.0.1:PORT \
  --goal "check /health returns ok, then POST /item and GET it back" --out result.json
```

This spawns another agent that exercises the API with real HTTP calls (its own
curl/shell, no MCP needed) and reports one strict pass/fail JSON object — a quick,
cheap self-check before you tell the user it's done.
