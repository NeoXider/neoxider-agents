# OpenAI-compatible bridge

The bridge exposes the CLI harnesses through an OpenAI-compatible HTTP endpoint.

**Need an OpenAI-compatible LLM backend pinned to a specific model?** If a task calls
for something that speaks the OpenAI `/v1/chat/completions` wire format (e.g. another
tool's test harness that only knows how to point at `COREAI_TEST_BASE_URL`-style env
vars, or any OpenAI-client library), use `agent.sh openai-server` instead of setting up
a real provider API key:

```bash
bash "$SK" openai-server -e claude -m sonnet -f low -p 8801
# then point any OpenAI-compatible client's base_url at http://127.0.0.1:8801/v1
```

**Several models and parallel conversations in one process.** Repeat `-m ENGINE/MODEL[@EFFORT]`
(or `--models a,b`); the request's `model` field picks the route by id (`codex/6-luna`), label
(`codex/GPT-6 Luna`) or unique alias (`6-luna`), and the response reports the real label in `model`
and the id in `neoxider_route`. With several routes an unknown `model` is a 404 `model_not_found`
(`--no-strict-models` serves it with the first route instead); a single `-e X -m Y` route keeps the
old behaviour of serving every request. `--allow-any` (loopback only) accepts any `ENGINE/MODEL` on
demand. Independent conversations run concurrently (`--max-concurrency`, default 8; per-engine
`--engine-limit claude=1`; queue `--max-queue` 64 / `--queue-timeout` 300 s, then 503 with
`Retry-After`), and one conversation's turns never overlap.
A request's `reasoning_effort` (`none`…`max`, or `reasoning.effort`, or a `codex/6-luna@high` id)
selects the effort per conversation (default `-f`/`@EFFORT`); levels the engine does not advertise
are clamped to the nearest one (codex: `medium`/`high`), engines without effort (`kimi`, `gemini`)
ignore it, and a different effort never resumes another effort's session. The response's `model`
label, `neoxider_route` and `neoxider.reasoning_effort` (+ requested/source/clamped/supported)
prove what ran.

```bash
bash "$SK" openai-server start --detach -m codex/6-luna -m codex/6-sol -m claude/sonnet -p 0 --check --name bench
bash "$SK" openai-server list                    # status, sessions, active turns, queue, uptime, models
bash "$SK" openai-server stop bench              # identity-checked graceful stop, then the whole tree
```

`start --detach` writes its output to `~/.claude/agent-cli-logs/bridges/bridge-<port>.log` and a
registry entry (pid + creation stamp, port, models, log); `-p 0` binds a free port and prints it;
`--check` sends one tiny completion per route and prints `ok` or the mapped error (also in
`/health`); `check -m …` does the same without a server. All subcommands work through `agent.sh`,
`agent.ps1`, `agent.cmd` and `agent.py`.

For GPT-6 Sol or Luna through a ChatGPT-backed Codex CLI, use `-e codex -m 6-sol` or
`-m 6-luna` (or both as `-m codex/6-sol -m codex/6-luna`) with Codex CLI 0.156.1 or newer. The desktop app may bundle an older CLI on
`PATH`; point the bridge process at a newer standalone CLI if those models return 400.
**Image attachments (Codex and OpenCode only).** The bridge is not blind to images: on `-e codex`
and on the safe `-e opencode` CLI path it accepts OpenAI `image_url` parts carrying a base64
**data URL** and hands the real file to the CLI turn — `-i <path>` for `codex exec`, `-f <path>` for
`opencode run` — so the model actually sees the picture. Rules, all enforced before the CLI starts:

- **Formats:** `data:image/png`, `data:image/jpeg`, `data:image/webp` only. `image/jpg` is *not*
  accepted — spell it `jpeg`.
- **Limits:** at most **8 images per CLI turn** and **4 MiB of decoded image data per image**.
  Exceeding either is an HTTP **413**; an unsupported format, a remote `http(s)://` URL, broken
  base64, empty data, or bytes that don't match the declared format is an HTTP **400** naming the
  exact `messages[i].content[j].image_url` field at fault.
- **Remote URLs are unsupported** on purpose — the CLI runs locally and a data URL needs no
  outbound fetch of an untrusted link. Pass the bytes inline.
- **Cleaned up after normal completion or handled timeout.** Images are written to a per-turn temp dir and deleted in a
  `finally`; abrupt process termination may leave a temp file. The prompt text
  gets an `[image attached to Codex CLI]` / `[image attached to OpenCode CLI]` marker in place of
  the image, so the textual transcript stays honest about what was passed.
- **Chat-only gate:** attachments are wired through the same `AGENT_CHAT_ONLY=1` path that strips
  tools, and they cover **both** the fresh-run and the resumed-session turn (on resume only the new
  message tail is validated). Opencode's opt-in `AGENT_OPENCODE_NATIVE_UNSAFE=1` HTTP path is
  excluded — it does not receive attachments. `claude`, `kimi`, and `gemini` bridges stay
  text-only and substitute the plain `[image omitted -- this bridge is text-only]` note.

So: send `{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0…"}}` on a
Codex- or OpenCode-backed bridge and it is a real multimodal turn; expect a 400/413 (not a silent
drop) when a limit is hit.


**Reaching the bridge from a phone/APK or another computer (LAN).** The bridge is loopback-only
by default. Pass `--lan` together with an API key; non-loopback startup without a key is refused:

```bash
bash "$SK" openai-server -e claude -m sonnet -p 8801 --lan --api-key "$(openssl rand -hex 16)"
# prints e.g. "LAN: reachable ... at http://192.168.1.115:8801/v1"
# -> set that as the base_url in the APK / on the other PC, with the key as the OpenAI api_key
```

**Off this machine, always set a key.** `--api-key SECRET` (or `AGENT_OPENAI_KEY=SECRET`) makes
every caller present `Authorization: Bearer SECRET` — the standard OpenAI header, so any
OpenAI-compatible client already sends it as `api_key`. `X-Api-Key: SECRET` works too. `/health`
and `/` stay open so liveness probes and the GUI's bridge list keep working; `/v1/models`,
`/v1/chat/completions` and `/reset` all 401 without the key. With no key the bridge is available
only on loopback. Codex and Gemini remain loopback-only even with a key because read capability
cannot currently be removed from those CLI sessions.

It only exposes the bridge on the local network, not the internet. Because the bridge drives
a CLI agent with your credentials/tools, only run it on a trusted network, and open the port
in the firewall (the startup banner prints the exact `New-NetFirewallRule` command for
Windows). To restrict back to this machine only, pass `--localhost` (or set
`AGENT_OPENAI_HOST=127.0.0.1`); `--lan` forces all-interfaces explicitly.

**Truly public (over the internet)?** Technically yes — the port-forward + the printed WAN
address are all it takes — but do not do it bare. There is no TLS here, so a Bearer key crosses
the network in clear text, and the thing behind the port spends your subscription. Put it behind
a VPN/overlay network (Tailscale, WireGuard, ZeroTier) or a TLS reverse proxy (Caddy/nginx +
Let's Encrypt) that terminates HTTPS and forwards to `127.0.0.1:<port>`, and keep `--api-key` on
as a second lock.

**What the remote caller actually gets — read this before planning a setup.** The agent always
runs on the machine hosting the bridge, so any file it touches is a file on THAT machine. A
second PC calling the API is a *client*: its own files are never read or written. On top of
that, bridge sessions are deliberately chat-only (see the lockdown bullet below) — they answer
in text, they do not edit code. So:

| What you want | What to do |
|---|---|
| An LLM endpoint for an app/benchmark/phone, backed by your CLI subscription | `openai-server` + `--api-key`. This is exactly what it is for. |
| Edit files that live on the SERVER, driven from another PC | Not the API — use `agent.sh gui <port> --lan --token <secret>` and launch tasks from the browser on the other PC. |
| Edit files that live on the OTHER PC | Install the skill there and run agents locally on it. No API can do this; the agent has no access to the caller's disk. |

This starts a standalone HTTP server that translates `/v1/chat/completions` calls into
`agent.sh run`/`agent.sh reply` invocations of the chosen CLI subagent and translates
the answer back into an OpenAI-shaped response. Before relying on it, know what you're
actually getting — it is a wire-compatible shim, not a real low-latency LLM API:

- **A pool of ongoing chat sessions, one per conversation — not a fresh agent every call.**
  Each conversation keeps its own `messages`, its own CLI task (task name, log/meta, provider
  session id) and its own scratch dir (`session-<port>-<id>`). When a new call's `messages` is a
  known conversation's exact array plus new messages appended at the end (a deterministic prefix
  check, not a guess), it resumes *that* CLI session via `agent.sh reply` with only the new
  tail. Anything else (edited history, an unrelated conversation, the first call, a dead or
  errored session) gets its own new session with a fresh full-history `agent.sh run` — it never
  overwrites or evicts another conversation (interleaved A1, B1, A2, B2, A3 resume A and B
  separately; tested offline and verified live on `codex/6-luna`).
  Continuation is the per-provider capability `supports_resume` (default true in `provider.json`).
  opencode resumes with `-s`; engines without a resumable session take the fresh-run path.
- **Parallel conversations, sequential turns.** Unrelated conversations run concurrently up to
  `--max-concurrency` (1 restores the old one-at-a-time bridge); two requests of the same
  conversation are serialized by its own lock. Sessions are evicted after `--session-ttl`
  idle seconds (default 600), by `--max-sessions` (default 16, LRU of idle sessions), or under
  memory pressure. `--min-free-memory-mb` (default 2048 MiB; 0 disables) checks before CLI turns
  and every 30 s, evicting idle sessions in LRU order until headroom recovers. Busy sessions and
  the current conversation are protected. Windows uses the smaller of available physical memory
  and commit; Linux uses `MemAvailable`; macOS uses optional psutil, otherwise skips. Unknown
  memory skips eviction; low memory without idle sessions logs once per minute and requests
  continue. `/health` adds `memory_free_mb` (null if unknown) and `min_free_memory_mb`.
  Every eviction is logged. `POST .../reset` drops all sessions (body `{"model": …}`: one route's);
  `GET /health` lists sessions (id, route, turns, idle seconds — no content), per-model readiness,
  queue depth and the old `session_active`/`session_turns`; `GET /v1/sessions` adds task names
  and provider session ids.
- **Slow to first token** — each call starts a full CLI subprocess (several seconds
  before the first delta). Don't use it anywhere real-time first-token latency matters.
- **`stream: true` is REAL token streaming on the `claude` engine** — the CLI runs in
  stream-json mode, the bridge tails the growing task log and forwards deltas as SSE
  chunks while the model generates; canonical fenced tool calls become
  `delta.tool_calls` chunks as each call's JSON closes. A short holdback keeps limit
  banners convertible to HTTP 429, and an end-of-turn full parse reconciles any
  non-canonical call spellings (they arrive late but correct). `--no-live-stream`
  reverts to the legacy replay; non-live engines (codex/kimi/opencode/gemini) always use
  the legacy replay of the finished answer as word-sized SSE chunks.
- **`tools`/function-calling is emulated via prompting**, not native — best-effort. The
  bridge accepts every spelling seen live: a JSON `{"tool_calls":[...]}` block; one
  fenced OpenAI-shaped call object PER CALL (Sonnet 5's habit; known tool names only);
  literal call lines as `name(arg=value, ...)` pairs (codex's habit), `name({"arg":
  "value"})` with one positional JSON object (gpt-5.5's habit), or `name("scalar")`
  mapped onto a one-parameter function's sole schema property; and whole-message bare
  argument-object lines whose keys fit exactly one tool (spark's habit). The prompt
  warns that describing an action in prose is ignored/failed. Echo protection: a
  call-syntax line exactly repeating an already-executed call (same name + canonical
  args) is summary prose, not re-executed; fenced `{"tool_calls":[...]}` stays exempt.
  Re-sent on every `tools` call, even a continuation turn.
- **Provider failures are OpenAI-style errors with a real status.** `{"error": {"message",
  "type", "code", "param": null, "retryable"}}` with the provider's own text: 401 auth, 403
  refusal (e.g. OpenCode's `FreeTierError` outside OpenCode — reported, never worked around), 402
  billing, 429 limit (+`Retry-After` when known), 404 unknown model, 400 rejected request,
  502/503 crash/unavailable, 504 timeout or stall. Only transient failures (empty answer, crash,
  network) are re-run (`--retries`, default 1); refusals and timeouts return at once. Each failure
  logs one `provider incident … status=…` line; a bridge bug is a `500 bridge_failure` with an
  incident id, never a bare connection reset.
- **Stream watchdog and cancellation.** `--stall-timeout` (default 180 s, 0 = off) stops a turn
  whose provider printed nothing for that long (504 `provider_stalled`); a disconnected client
  cancels its CLI run; `--max-request-mb` (default 64) bounds request bodies; shutdown stops every
  child tree.
- **The wrapped CLI is locked to chat-only execution — real CLI flags, not just a
  prompt ask.** Every subprocess gets `AGENT_CHAT_ONLY=1`, which makes codex run with
  `--sandbox read-only --ignore-user-config` (no writes, and skips
  `~/.codex/config.toml` so real configured MCP servers like a live `unityMCP` aren't
  reachable; host reads remain, so Codex bridges are loopback-only), Claude runs with
  `--strict-mcp-config --tools ""`, Kimi uses an explicit
  `tools: []` agent profile, and **opencode runs under an agent profile whose tool map is
  `{"*": false}`** (`providers/opencode/chat-only.json`, applied through `OPENCODE_CONFIG` +
  `--agent neoxider-chat-only`; the unsafe native `serve` path is loopback-only).
  On OpenCode 2.x every bridge CLI turn uses `run --standalone` so its helpers stay in
  the launcher's process tree. If the CLI does not advertise this flag, the bridge
  refuses the launch unless the pinned binary reports a 1.x version. Each turn uses a
  private config directory that is removed on exit, error or cancellation. The optional
  native server keeps its own directory until shutdown. This isolates MCP discovery
  even when an agent profile already denies tool calls. The authentication data store
  stays available. Global and project configuration, including custom provider
  definitions, plugins and inline config overrides, is not inherited by these OpenCode
  bridge processes. Normal coding runs keep their configuration. Restart the bridge
  after upgrading when its active requests finish. Existing shared services are left alone.
  Codex also
  ignores `AGENT_CODEX_SANDBOX`, and Claude keeps
  `--permission-mode acceptEdits` while ignoring `AGENT_CLAUDE_PERMISSION`. Where the provider
  itself refuses a tool-less session (the OpenCode free tier answers `FreeTierError` 403),
  `AGENT_OPENCODE_FREETIER_COMPAT=1` switches bridge/probe traffic to the bundled reduced-tool
  profile (`providers/opencode/chat-freetier.json`, `--agent neoxider-freetier`: reads, todo/goal
  state and web reads stay; shell, writes, edits, prompts, subagents and every MCP server stay
  off) — the only other profile reachable; an arbitrary config path still cannot be injected.
  This is a security
  boundary: the HTTP endpoint turns arbitrary callers into CLI invocations, so environment overrides
  must never grant it write, shell, or permission-bypass access. These restrictions apply only to
  bridge subprocesses — a normal `agent.sh run` keeps full access. Verified live: `-c
  mcp_servers={}` alone did NOT stop a real MCP call from succeeding; the flags above
  do. opencode was verified the same way and used to FAIL it (2026-08-13, opencode 1.18.16): a
  plain LAN request answered with `apply_patch, bash, edit, glob, grep, question, read, skill,
  todowrite, webfetch, websearch, write` plus 40 live `unityMCP` tools and really created a file
  on disk; with the profile the same question answers `NONE`. **`-e gemini` is the one engine
  with no full lockdown** — Gemini CLI can drop writes/exec (`--approval-mode plan`, which
  chat-only now uses instead of `--yolo`) but has no flag that removes the READ tools, so a
  gemini-backed bridge can still be asked to read local files. Don't put that one on a network.
- **`usage` token counts are estimates** (~4 chars/token, `"neoxider_estimated": true`)
  — useful for cost panels, not billing-grade.
- **`content` is a clean answer for every bundled engine.** `codex` would otherwise mix
  its startup banner/session-id/error-log/"tokens used" chrome (and a cp866-mojibake line
  on Windows) into the answer, so its provider runs `codex exec --json` and extracts only
  the final agent message (`_provider_codex_emit`) — this also cleaned up `agent.sh last`
  and the GUI chat view for codex. Kimi's stream-json provider performs the same clean extraction;
  `claude`/`opencode`/`gemini` were already clean.
- **A very long conversation is handed over as a file, not as an argument.** The bridge
  stages any prompt over ~16000 characters in a temp file and passes `--prompt-file`,
  because a command line is capped near 32000 characters and the spawn fails outright
  above it. `claude`, `opencode`, and `codex` read staged prompts from stdin for both
  new runs and replies; `gemini` refuses with a message naming the size.
- Each route keeps a fixed engine/model/effort for the process lifetime. To compare models,
  configure several routes in one process (`-m a -m b`) or run one process per port as before.
