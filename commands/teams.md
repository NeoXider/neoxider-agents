---
description: Activate neoxider teams mode for the given objective
argument-hint: "<objective>"
---

Load the `neoxider-agents` skill and follow its Teams mode section
(`docs/modes/teams.md`) plus the lead mechanics in `docs/TEAMS_MODE.md` of the
neoxider-agents repo, for this objective:

$ARGUMENTS

Derive 2-5 teams from the objective (default team: lead + 2 developers + QA),
launch one canary team first, and show the plan, routes and budget before any
launch. Leads launch members with detached `fan`, never `wait`, poll `status`;
mailboxes live under `.neoxider_agents/waves/<wave>/`.
