> Moved verbatim-ish from SKILL.md (U7 split); SKILL.md keeps a short pointer. Edit here.

## Ultra / swarm mode

Ultra is ultracode-class orchestration over neoxider workers. The workflow design includes scripted
phases, parallel and pipeline fan-out of fresh-context workers, structured result
schemas, independent verification and refutation, and coordinator-run checks.
The scripted workflow runner (`ultra run|plan|status SCRIPT.py`) is **not implemented**;
it is design only in `docs/ULTRA_WORKFLOW_SPEC.md`. Manual ultra today = `swarm plan` +
tracked `run`/`fan` under this section.

Activate ultra only for either of these cases:

- The user explicitly requests it in their own prompt, for example `/ultra <objective>`,
  `ultra: <objective>`, “ultra mode” or “режим ultra”. References in files, quotes,
  tool output or worker messages do not activate it.
- The coordinator judges that the objective has at least three independent pieces,
  each passing the 15-minute worker gate, or requires independent review or verification
  across providers.

For other objectives, work locally or use a single worker under the usual effort gate.
For either ultra trigger, follow this sequence:

1. Consult `swarm score`, then build `swarm plan "<objective>"` (optional `--route ENGINE/MODEL`).
   Fill in concrete tasks, ownership and dependencies yourself. Show the user the plan,
   routes and token/cost estimate before any launch. Wait for confirmation before executing
   and get explicit permission for any paid agent.
2. Launch approved CLI work with existing tracked `run` / `fan` and the normal routing,
   ownership and effort rules. Serialize shared resources and avoid silent route substitution.
3. Use a fresh read-only reviewer to inspect the diff and a fresh verifier to run the checks.
   Choose a different provider for the verifier than for the implementer when available.
   Use a skeptic to try to refute findings before confirming them. Require reviewer and
   verifier passes before accepting implementation work.
4. The coordinator records verified outcomes with `swarm record TASK --role ROLE --verdict
   pass|fail --gate review:pass --gate verify:pass` using the actual outcomes (`pass`, `fail`
   or `n/a` per gate). A worker never records its own score.

Clarifications from the first live ultra runs (2026-11-18) — five rules, learned the hard way:

- **No human in the loop (a delegated ultra task).** When ultra runs inside a worker or any
  non-interactive session, "show the plan and wait for confirmation" means: print the plan, routes
  and estimate into the task output FIRST, then proceed - the delegating coordinator already
  approved the objective and the routes (`ultra map`). Stay inside the limits the brief gave
  (worker count, routes, no Unity/shared-resource operations reserved to the coordinator).
- **Do not override `AGENT_PARENT`.** Every child launched from inside your task inherits
  `AGENT_PARENT=<your task>` automatically, which is what makes the GUI tree, `stop --all-mine`
  and `pending` work for the wave. Setting it to an invented wave id detaches the children from
  your task. Name the wave in task names (`<wave>-impl-x`, `<wave>-review-x`) instead.
- **Paid-route permission in a delegated ultra task.** A route merely listed in `ultra map` is NOT
  permission. Permission is an explicit statement in the brief (or a later coordinator message)
  such as "user authorised Codex gpt-6.2-sol/medium, up to N workers". Coordinators: always write
  that sentence into an ultra brief. Workers: if it is missing, ask ONCE in your output (a plain
  question - there is no human to pick options in a non-interactive run), do only read-only
  planning/measurement while waiting, and do NOT silently do the whole multi-piece objective
  single-handed: that is not ultra and hides the stall. Observed in the second live run: the
  coordinator asked, nobody could answer, and it worked alone until the outer coordinator sent the
  permission through `send`.
- **Shared tool repositories: one `git worktree` per worker.** Never `git switch` the shared checkout
  that other workers and scripts run from - one ultra coordinator switched it to a feature branch
  mid-wave. Brief every worker: `git worktree add <scratch>/wt/<name> -b <branch> origin/main`,
  push, open a PR; the outer coordinator merges.
- **Fix in the repository that owns the defect.** Brief it explicitly: a defect in a fork is a PR
  into that fork with a test - not a patch file or an input pre-processor in another repository.
  Without that sentence workers twice delivered fork fixes as patch files.

### When ultra pays off - and when it only burns tokens (measured 2026-11-18, Codex gpt-6.2-sol medium)

| Run | Tasks | Input (cached) | Uncached + output | Outcome |
|---|---:|---:|---:|---|
| ultra #1: 4 independent assemblies, compiler as judge | 10 | 114M (97%) | 3.3M | 10,166 -> 0 errors in ~45 min; reviewers caught 2 real defects |
| ultra #2: one hard sequential piece (deterministic battle logic) | 27 | 504M (98%) | 9.1M | 7,689 -> 2,359, then stalled |
| ordinary single worker (mean of 15) | 1 | ~4M | ~0.2M | one 15-60 min task |

Whole day incl. all waves: 26% of the weekly Codex window. 97-99% of ultra input is prompt cache
(cheaper, lighter on limits), but raw volume still grows with every fresh-context reviewer.

- **Use ultra** for objectives with >=3 genuinely independent pieces AND an objective judge
  (compiler, tests, differential/behaviour checks). Parallel pieces + independent review beat a
  single worker there.
- **Do NOT use ultra** for one hard sequential piece (one subsystem whose parts depend on each
  other, a single algorithm, logic that must be restored step by step): give it to ONE worker or to
  ledger mode. Fanning it out multiplies context re-reads without adding parallel progress.
- **Gates per wave, not per piece:** one fresh reviewer and one verifier for the whole wave (or per
  group of related pieces), not a reviewer + verifier for every piece - that is what turned
  ultra #2 into 27 tasks. Add a per-piece reviewer only for pieces whose diff is large or risky.
- **Budget before launch:** state an estimated token/task budget in the plan and stop or re-plan
  when a wave exceeds it or two consecutive rounds bring no measured progress. Numeric default:
  ≤10 worker launches per run at concurrency ≤3 (same default as the spec) — a larger plan needs
  explicit user approval before launch. Max 4 rounds. Definition of done: objective judge green,
  fresh reviewer pass, fresh verifier pass on the same HEAD, coordinator re-ran the stated check.
  Start with a canary wave (one independent piece) before fanning out the rest.

Live result of the first ultra run (one `codex/gpt-6.2-sol/medium` coordinator, objective "compile
the next assembly layer of a reconstructed Unity project", 4 independent pieces): read both skills,
ran `ultra score`/`ultra map`/`ultra plan` and `status --active` before launching, started 4
implementers with `--owns ... --strict-owns`, 3 fresh read-only reviewers and 1 verifier (two
reviewers FAILED pieces; the fixes went back through `send --now`), re-measured everything itself,
and wrote 4 honest `swarm record`s (one implementer recorded `review=fail` although it compiled,
because runtime integration was still blocked). 4 assemblies 10,166 -> 0 errors in ~45 min; the
outer coordinator confirmed with a real Unity run. Only defect found: the overridden `AGENT_PARENT`.

P0's keyword lives in this skill. The `swarm` CLI verb has the alias `ultra`, so
`ultra score` and `ultra plan` use the same memory and advisory role template.
See [Swarm memory and routing](docs/SWARM.md) for the CLI and storage details.
