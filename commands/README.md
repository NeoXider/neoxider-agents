# `/ultra`, `/teams` and `/cycle` command files

Same prompt bodies for every client that has a command surface. Install per client:

| Client | Reads commands from | Files here |
|---|---|---|
| Claude Code (this repo as a plugin) | plugin root `commands/*.md` | `commands/ultra.md`, `commands/teams.md`, `commands/cycle.md` |
| OpenCode | global config dir `command/*.md` | copy the matching files from `commands/opencode/command/` |
| Codex | plain prompt text | type `/ultra <objective>`, `/teams <objective>` or `/cycle [objective]` to activate the mode in the skill |

Per `docs/SwarmMemoryRoutingPlan-20261117.md` §4: rule is "same body everywhere
a surface exists; keyword fallback where it does not". The GUI composer does not
expand these commands — use the client surfaces above.
