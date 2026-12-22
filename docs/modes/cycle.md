# Improvement cycle

Use `/cycle <objective>` when the user asks to audit, fix and recheck an outcome until it
passes. A bare `/cycle` continues the active objective from the conversation or its latest
handoff. Ask for scope only when neither identifies an objective. Preserve the user's
permissions, provider choices and stop conditions. Run locally or inside an existing team.
Use the project's authorization rules for a new sprint, schedule, or deployment.

1. **Baseline.** Identify the revision, target environment, user-facing acceptance cases
   and any existing work or QA evidence. Reproduce the original failure. A previous test
   counts only for the revision, behavior and environment it actually covered.
2. **Audit.** Explore the requested workflow and nearby regressions. Record only distinct
   actionable findings, with severity, steps, expected and observed behavior and evidence.
   Consolidate duplicate symptoms with the same proven cause. Use the short list of open
   findings and the latest diff to scope the next round.
3. **Fix.** Prioritize confirmed blockers. Keep one writer per task and reuse the existing
   ownership, worker routing and recovery rules. Add a focused regression when the existing
   suite misses the fault. Keep unrelated improvements in the backlog.
4. **Independent recheck.** Rerun each original scenario and the related regression checks
   on the resulting revision. When delegation is authorized, give a separate reviewer the
   acceptance cases and current revision so they can verify the result themselves. Otherwise
   run a fresh verification pass as coordinator. Record commands, environment, results and
   remaining gaps. For UI, exercise the real flow where available and distinguish source
   tests, emulation and device results. Review worker diffs and verify integration yourself.
5. **Continue or finish.** Newly confirmed in-scope defects go back through fix and recheck.
   Close the cycle when the acceptance cases pass and the final audit has no open in-scope
   findings. If a required check is blocked or repeated attempts bring no new evidence,
   record the blocker, last tested revision and next reproducible step. Respect an explicit
   pause and leave active workers to settle if the user requests it.

Keep any handoff in the existing team mailbox or progress record. Report changes and checks
once, with the final revision and outstanding cases. Close a required scenario only with
direct evidence from its acceptance check.
