---
description: Activate neoxider ultra/swarm mode for the given objective
argument-hint: "<objective>"
---

Load the `neoxider-agents` skill and follow its Ultra / swarm mode section
(`docs/modes/ultra.md` in the neoxider-agents repo) for this objective:

$ARGUMENTS

Plan first: `swarm score`, then `swarm plan "<objective>"`; show routes and the
measured token estimate before launching. The scripted runner
(`ultra run|plan|status SCRIPT.py`) is not implemented — manual ultra = plan +
tracked `run`/`fan`, max 4 rounds, default ≤10 launches at concurrency ≤3.
