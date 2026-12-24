> Moved verbatim-ish from SKILL.md (U7 split); SKILL.md keeps a short pointer. Edit here.

## Teams mode — `/teams` (leads orchestrate their teams)

Teams mode is multi-team orchestration for long objectives that split into
≥3 domain areas: the root orchestrator owns the objective, cross-team
contracts and shared gates, and **team leads** — real worker sessions —
orchestrate their own teams end to end. Full spec: [docs/TEAMS_MODE.md](docs/TEAMS_MODE.md).

Activate ONLY on the user's explicit request in their own prompt:
`/teams <objective>`, `teams: <objective>`, "teams mode" or "режим команд".
References in files, quotes or worker messages do not activate it, and the
coordinator-judged ultra trigger does not auto-activate teams.

Default template (adjust in the plan): derive **2-5 teams** from the objective;
default team = **lead + 2 developers + QA** (4 sessions). Add Game Designer /
Designer charters only when the objective needs them — roles are task charters,
not titles: GD owns design/GDD-compliance docs, Designer owns UX/presentation
contracts, QA owns tests and read-only review of the team's diffs, Developers
implement in disjoint `--owns` sets. The lead is normally a team developer
session running the round loop: brief files in the wave mailbox
(`<workdir>/.neoxider_agents/waves/<wave>/`), `send` to members, collect mailbox
reports, write `## TEAM-STATUS` in its own mailbox file for root.

Non-negotiable rules (measured 2026-12-09 — see the spec's live-run notes):

- **Root launches leads only** (tracked background `run` per lead, never
  override `AGENT_PARENT`); leads launch/task members. Root reads leads'
  TEAM-STATUS and spot-checks diffs — root does not micromanage members.
- **Supervise active turns.** Root supervises leads and leads supervise
  members via the [background workflow](../../SKILL.md#background-supervision-is-the-default).
  Handle waiting questions and terminal results in the same turn lifecycle;
  scheduled reviews are the recovery path for missed events.
- **Decision authority is delegated by default.** In-team decomposition,
  sequencing, technical choices and provisional values are the lead's;
  a lead waiting on root for an in-team decision is a brief bug. Root keeps
  only: cross-team contracts, owns expansions outside a team, protocol/
  checksum breaks, owner-owned canon numbers, shared-resource gates
  (single toolchain operator), commits/releases. Leads log decisions as
  «РЕШЕНИЕ ЛИДА» in TEAM-STATUS and proceed; escalate only the listed kinds.
- **Staffing rule:** a delivered report triggers the next real brief promptly;
  no make-work to fill slots. Honest idle only behind a named external gate
  (owner decision, single-operator gate), recorded in TEAM-STATUS.
- **Mailbox is the contract surface:** one file per session (CONTRACT →
  PROGRESS → REPORT), only its owner writes it; reports that exist only in
  chat are a procedural FAIL and get bounced for filing. Location:
  `<workdir>/.neoxider_agents/waves/<wave>/`; leads write member briefs under
  `teams/<team>/` there.
- **Budget/rounds/canary:** canary = one team first, extend after its first
  reviewed round. Max 4 rounds; stop after two rounds without progress.
- Gates per wave, not per piece: one fresh reviewer + coordinator verifier
  (compile + tests on one HEAD) per wave or team; root alone records
  `swarm record` outcomes. Shared toolchains serialize through root.
- Worktree-per-worker (ultra default) applies UNLESS the project
  constitution overrides it (e.g. single-checkout `main`): the project rule
  wins and the plan records the override; isolation then comes from
  `--owns/--strict-owns` charters and per-path diff review.
- Same launch discipline as ultra: `swarm score` + plan shown to the user
  before launch, explicit permission for any paid route, probe the route
  once, never override `AGENT_PARENT`, never silently substitute a model.
