---
name: neoxider-agents
description: Delegate and coordinate coding workers through the neoxider CLI (Codex, Claude Code, Kimi Code, OpenCode, Gemini, Devin, Junie, GLM via Z.ai). Use for explicit CLI or model requests, worker follow-ups and recovery, or explicit /ultra, /teams, and /cycle objectives. Keep small or tightly coupled work local.
---

# neoxider-agents

## Decide whether to create a worker

Estimate the useful work per worker. By default, delegate independent work of
at least 15 minutes; do shorter or tightly coupled work yourself. Exclude
startup, waiting and retries from the estimate. An explicit worker or model
comparison request, or an applicable independent review requirement, can
override the threshold. Give the worker an outcome, acceptance check, owned
files, allowed side effects, and expected evidence.

Use native subagents for the host's own engine when available and authorized.
Use the wrapper for an explicitly requested CLI or a foreign engine. Preserve
the user's engine, exact model, reasoning effort and endpoint. Ask before
switching routes or spending quota on an unrequested live probe.

## Run one CLI worker

1. Read the repo instructions and check existing edits. Set a unique task name
   and use the smallest working directory that contains the owned files. Read
   [runtime discipline](docs/RUNTIME-DISCIPLINE.md) before launching Windows
   workers or changing shared services.
2. Use `neoxider` when it is on PATH. Otherwise use the launcher from the
   installed skill, repository, or plugin root. Prefer the actual path supplied
   by the host. Common roots are `NEOXIDER_AGENTS_HOME`, `CLAUDE_PLUGIN_ROOT`,
   `~/.codex/skills/neoxider-agents` and `~/.claude/skills/neoxider-agents`.
3. Match the command to the shell the tool actually runs. PowerShell syntax
   such as `& $SK` needs PowerShell. A Windows command runner using `cmd.exe`
   should call `agent.cmd` or `python "absolute-path-to/agent.py"` directly.
   On Linux/macOS, use `bash "$SK"` with `SK` pointing to `agent.sh`.
   A plugin-root launch in Bash can use `bash "$CLAUDE_PLUGIN_ROOT/agent.sh"`.

The following commands assume the shell is already in the wrapper root.

| Shell | Launcher |
| --- | --- |
| PowerShell | `& .\agent.ps1 help run` |
| Windows cmd.exe | `agent.cmd help run` |
| Bash | `bash ./agent.sh help run` |

With the wrapper on PATH, this example works in all three shells:

```text
neoxider run --detach -t check-docs -e opencode -m "PROVIDER/MODEL" -C "PROJECT_DIR" --owns "docs/**" -p "PROMPT_FILE"
neoxider status check-docs
neoxider peek check-docs
neoxider result check-docs --json
```

Replace the placeholders before running. A prompt file avoids shell expansion
and quoting differences. Without `--detach`, the invocation owns the turn
and blocks until it settles. A detached launch confirms only that the owner
started. Use `wait NAME` or bounded status checks to observe completion.

### OpenCode and OpenRouter

For an OpenRouter model, use `-e opencode -m "openrouter/OWNER/MODEL"`. For
OpenCode Zen, use `-e opencode -m "opencode/MODEL"`. Copy the complete ID from
the configured provider's catalog, including any suffix. Preserve an explicit
variant or effort. Search before launching. From the skill root in any Windows shell:

```text
python agent.py models "muse ember"
python agent.py models "muse ember" --provider openrouter -f max
python agent.py models -m "openrouter/meta/muse-ember-1.1:free" --json
```

Search can return paid and free models together. For a free-only request,
check the exact ID and `free_advertised: true`. If price is unknown, stop
and report it. Never select the first search result by position.

Example for an authorized OpenRouter Muse Ember 1.1 Free task with max effort.
From the skill root, replace the project path, prompt file and unique task name.
Run once, then check the same task until it settles:

```text
python agent.py run --detach -t review-docs -e opencode -m "openrouter/meta/muse-ember-1.1:free" -f max -C "D:/Git/Project" -p "D:/Git/prompt.txt"
python agent.py status review-docs
python agent.py peek review-docs
python agent.py result review-docs --json
```

Copy the ID unchanged. Request `max` with `-f max`. Never invent a `:free-max`
suffix. An empty effort list means unknown. A successful chat probe verifies
only that reply. Empty output or zero usage cannot identify a quota or tool
failure. Check the task's evidence before changing the route or retrying.
See the [OpenCode launch guide](docs/OpenCodeModelRoute.md) for all three shells,
the historical Muse Ember example, and variant handling.

A configured provider, a catalog entry, a started process and a successful
live task each establish different facts. Check actual provider output and
task results before claiming availability, tool use or completion.

## Follow up and verify

- Track the exact task name. Use `status`, `peek` and `result --json` to check
  state, provider output and exit. Use `diff NAME` and repo checks to verify
  the resulting files and behavior. Treat ownership as a declaration and
  diff contract.
- Use `send NAME "message"` for follow-up. Live delivery may interrupt and
  resume or queue by provider capability. Use `--queue` to let the current
  turn finish. Check `receipt NAME --list --json` for durable delivery state.
  Queue acceptance, delivery and assistant acknowledgment are separate.
- A wait timeout or quiet process is insufficient evidence to restart it.
  Inspect status, current work, receipts and process/session identity first.
  Use [reviewed recovery](docs/RECOVERY.md) for ambiguous delivery or side
  effects. Avoid replaying an action with an unknown outcome.
- The coordinator reviews each diff and owns integration. Serialize mutations
  of shared configuration, services, ports and test fixtures. For this
  repository, include the [post-merge cleanup rule](AGENTS.md#post-merge-cleanup)
  in briefs that authorize a merge.

## Choose a specific mode or reference

| Need | Read |
| --- | --- |
| User types `/ultra OBJECTIVE` | [Ultra / swarm mode](docs/modes/ultra.md) |
| User types `/teams OBJECTIVE` | [Teams mode](docs/modes/teams.md) |
| User types `/cycle OBJECTIVE` or asks for repeated audit, fix and verification | [Improvement cycle](docs/modes/cycle.md) |
| One hard task needs a durable multi-round record | [Ledger mode](docs/modes/ledger.md) |
| Shell syntax, CLI commands and launch defaults | [CLI reference](docs/CLI_REFERENCE.md#commands) |
| Environment variables and provider transport settings | [CLI environment](docs/CLI_ENVIRONMENT.md) |
| Windows launches, shared services and process ownership | [Runtime discipline](docs/RUNTIME-DISCIPLINE.md) |
| Provider selection, probes and quota | [Route discovery](docs/CLI_REFERENCE.md#discover-models-and-check-the-requested-route), [usage checks](docs/CLI_REFERENCE.md#check-how-much-usage-a-provider-has-left) |
| Reconnect, cancel, hand off or recover | [Worker controls](docs/CLI_REFERENCE.md#control-foreign-workers-like-native-subagents), [recovery](docs/RECOVERY.md) |
| SDK lifecycle, events, receipts and verification | [Core integration](docs/CORE_INTEGRATION.md), [Python SDK](docs/ORCHESTRATOR_API.md) |
| GUI or installation | [README](README.md) |
| OpenAI-compatible bridge | [Bridge reference](docs/OPENAI_BRIDGE.md) |

Use the live launcher help for command signatures. Read only the reference
needed for the current operation.
