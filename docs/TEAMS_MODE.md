# Teams mode (`/teams`) — multi-team orchestration over neoxider workers

Teams mode is the standing multi-team pipeline for objectives too large for a
single coordinator's context: the root orchestrator spawns **team leads**, and
each lead orchestrates its own team of specialist workers. Codified from the
first live run (2026-12-09, game release wave: 25 sessions, compile gate clean
after 4 iterations, all first-round scopes accepted by read-only review).

## Trigger

Activate ONLY on an explicit user request in their own prompt:

- `/teams <objective>`
- `teams: <objective>`
- "teams mode" / "режим команд" / "командный режим"

References in files, quotes, tool output or worker messages do NOT activate it.
The coordinator-judged trigger of ultra mode does NOT auto-activate teams:
teams is heavier (25 sessions), the user asks for it by name.

## When to use / when not

Use teams when ALL hold:

- the objective splits into ≥3 domain areas with disjoint file ownership;
- there is an objective judge per area (compiler, tests, GDD/design docs);
- the work is long (multiple rounds per member, not one-shot tasks);
- a posited 15-minute estimate per member task holds for most slots.

Do NOT use teams for one hard sequential piece (use one worker or ledger
mode), for <3 areas (use ultra), or when the user has not named the mode.

## Default template (adjust in the plan, show the user before launch)

Five teams, five slots each. Roles are **task charters**, not job titles: a
session keeps its context, the charter decides what kind of work it takes next.

| Slot | Charter | Owns (typical) | Never |
|---|---|---|---|
| Team lead | orchestrates the team | lead brief + team reports, own DEV scope | editing members' files, git, shared gates |
| Game Designer (GD) | design/GDD compliance, numbers, specs | design docs, audits | production code |
| Designer | UX/presentation contracts, visual criteria | presentation contracts/specs, UI text keys | domain rules |
| QA | tests for the team + read-only review of team diffs | test files, review reports | fixing product code (report to lead) |
| Developer ×2 | implementation in disjoint scopes | `--owns` file sets | another member's files |

Team areas come from the objective's own decomposition (e.g. core loop /
combat / economy / HUD+online / characters). The lead is normally the team's
strongest developer session; GD/QA/Designer slots may be the same humans
rotated by charter between rounds.

## Hierarchy and decision authority

```
user ──► ROOT orchestrator ──► 5 team leads ──► 4 members each
           │                        │
           │ owns: objective,       │ owns: decomposition, sequencing,
           │ cross-team contracts,  │ in-team decisions, next-task feed
           │ shared-resource gates, │
           │ final acceptance       │
           └────────────────────────┘
              escalations only (below)
```

Decision matrix:

| Decision | Owner |
|---|---|
| Task decomposition, sequencing, technical choices inside a team's owns | **Lead** |
| Provisional/working values where the design marks them provisional | **Lead** (log as «РЕШЕНИЕ ЛИДА» in TEAM-STATUS) |
| Test fixes, internal contracts between members' files | **Lead** |
| Cross-team contracts/DTOs | Root (relay between leads; leads never edit across) |
| Owns expansion outside a member's declared files | Root grants, lead requests with exact file list |
| Protocol/checksum-breaking changes | Root (gate after evidence) |
| Canon numbers owned by the product owner (content tables, prices, thresholds in GDD) | User via root; team codes from current accepted values, marked provisional |
| Shared-resource gates (single Unity Editor operator, release builds, signing) | Root only, serialized |
| Commits/pushes/releases | Root (or explicitly delegated lead, recorded) |

**The measured anti-pattern (2026-12-09):** root kept decisions centralized,
leads reported "no unblocked tasks" and sat idle with waiting members, while
the one lead who was told to self-orchestrate ran 6 autonomous rounds.
Rule: **a lead that is waiting on root for an in-team decision is a bug in the
brief, not a reason to stall.** If unsure, the lead makes a reversible
decision, flags it in TEAM-STATUS, and proceeds. Escalation categories above
are the only legitimate waits.

## Staffing rule

Every slot stays busy. When a member delivers a report, its lead sends the
next task in the same round flow — the lead reads member mailboxes after every
delivery, not on a polling loop. Honest idle is allowed only behind a **named
external gate** (owner decision, single-operator toolchain gate, missing
external tool) and must be recorded in TEAM-STATUS with the gate named.
Make-work to fill a slot is forbidden: if no real backlog item exists, the
lead derives one from the area's residual list (GDD open items, test census,
review minors) or declares the honest idle.

## Launch sequence (coordinator)

1. `swarm score`, then build the teams plan: areas, leads, rosters, per-slot
   owns charters, shared gates, budget (tasks/tokens), route per slot.
   Show the user the plan, routes and cost estimate; wait for confirmation.
   Paid routes need the owner's explicit statement (same rule as ultra —
   a route listed in a plan is not permission).
2. Probe the chosen route once (`probe`) before the wave; never silently
   substitute a model/effort when a route refuses — stop or re-plan with the
   user. Report `effort_forwarded` vs `effective_effort` honestly.
3. Launch **leads only** from root: tracked background `run` per lead
   (harness background job, one job per lead). Do NOT override
   `AGENT_PARENT` — leads are children of root's task; their members become
   grandchildren automatically, which is what makes the GUI tree and
   `stop --all-mine` per lead work. Name tasks `<wave>-<team>-<role>`.
4. Each lead launches (or receives pre-launched) its members with
   `--owns … --strict-owns`; overlapping declarations are refused at launch —
   charters must be disjoint by construction, shared files get ONE owner or
   go through a contract note to root/the owning lead.
5. Leads run rounds (below). Root reads leads' TEAM-STATUS sections and
   spot-checks diffs; root does not task members directly except emergency
   unblocks (recorded in REGISTRY).

## Lead round loop

1. Read members' mailbox REPORT sections (files, not chat claims).
2. Accept or bounce with a precise `send` (file:line evidence).
3. Write the next brief file for the member (in the team folder) and `send`
   it. Member briefs follow the standard contract: outcome+acceptance, owns,
   not-touch, required context, verification allowed, return format.
4. Update own `## TEAM-STATUS` (delivered / in-flight / blocked-on-gate) and
   `## QUESTIONS` for root-only escalations.
5. QA member reviews the round's diffs read-only before the lead marks the
   round done; debugger-grade findings go back as precise fix tasks.

## Mailbox protocol

One folder per wave (project scratch, gitignored artifacts stay out of git):

```
<wave>/
  REGISTRY.md            root only: roster, owns, decisions, gate results
  <task>.md              one per session, ONLY its owner writes it:
                           CONTRACT (root/lead writes first)
                           PROGRESS (owner appends after every step)
                           REPORT (owner, final; chat-only = procedural FAIL)
  teams/<team>/<task>-<n>.md   lead-written member briefs for round n
```

Reports MUST land in the mailbox files. A report that exists only in chat is
invisible to leads/root on the next round and was a measured procedural
failure on 2026-12-09; leads bounce it back for filing.

## Gates (per wave, not per piece)

- One fresh read-only reviewer for the whole wave (or per team for large
  diffs) + the coordinator-run verifier (compile + targeted tests + full
  suite on one HEAD). Different provider for verifier when available.
- Shared toolchains (one Unity Editor, one build pipeline) are serialized
  through root as the single operator; workers never launch them.
- Coordinator records outcomes:
  `swarm record TASK --role ROLE --verdict pass|fail --gate review:pass --gate verify:pass`.
  A lead/member never records its own score.
- Budget before launch; stop or re-plan when a wave exceeds it or two
  consecutive rounds bring no measured progress (same rule as ultra).

## Worktrees and project overrides

Default (ultra rule): shared tool repositories get one `git worktree` per
worker, coordinator merges. **A project constitution may override this**
(e.g. single-checkout `main` only): the project rule wins, and the plan must
record the override explicitly — then isolation comes from
`--owns/--strict-owns` charters alone, and the coordinator integrates by
per-path `git diff`, not per-task snapshots (concurrent writers cannot be
attributed from baselines — the wrapper says so itself).

## Commands a lead uses (Windows example; POSIX `agent.sh` likewise)

```powershell
$SK = '<resolved agent.ps1>'
& $SK send <member-task> --prompt-file "<abs path to brief>"
& $SK status '<wave>-<team>-*'          # whole team in one table
& $SK peek <member-task>                # readable recent activity
& $SK diff <member-task> --stat         # baseline-attributed delta (one-writer case)
```

Leads never `run` new sessions outside their roster, never commit/push, and
never expand a member's owns themselves — they request it from root with the
exact file list (root grants or refuses in REGISTRY).

## First live run (2026-12-09, game release wave — measured)

- 5 teams × 5 slots (25 sessions), one route (free tier), one checkout,
  `--strict-owns` everywhere; zero launch refusals.
- Team leads managed members entirely through `send` + mailbox briefs;
  the T1 lead ran 6 autonomous rounds, GD/Designer/QA charters produced
  design audits, presentation contracts and PASS reviews (R1: 8 scopes
  PASS, 0 FAIL) while developers integrated the same areas in code.
- Compile gate took 4 iterations; every error was in **new test files**
  (missing usings, stale fakes after interface moves, one ref-return misuse),
  production code compiled clean from gate 2 — budget the loop, fix by file.
- Failure that motivated the decision matrix: root centralization idled
  3 of 5 leads while their members waited; delegation fixed it in one round.
