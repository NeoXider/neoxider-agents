# `/ultra` and `/teams` command files

Same prompt bodies for every client that has a command surface. Install per client:

| Client | Reads commands from | Files here |
|---|---|---|
| Claude Code (this repo as a plugin) | plugin root `commands/*.md` → `/ultra`, `/teams` | `commands/ultra.md`, `commands/teams.md` |
| opencode | global config dir `command/*.md` (`~/.config/opencode/command/` on POSIX, `%APPDATA%\opencode\command\` style config dir on Windows) → `/ultra`, `/teams` | copy `commands/opencode/command/ultra.md` and `commands/opencode/command/teams.md` there |
| Codex | no stable custom-prompt/command surface per installed version (feature-gated); do not invent a path | type `/ultra <objective>` or `/teams <objective>` as plain prompt text — the skill frontmatter names both triggers and the skill's mode sections (`docs/modes/ultra.md`, `docs/modes/teams.md`) activate on them |

Per `docs/SwarmMemoryRoutingPlan-20261117.md` §4: rule is "same body everywhere
a surface exists; keyword fallback where it does not". The GUI composer does not
expand these commands — use the client surfaces above.
