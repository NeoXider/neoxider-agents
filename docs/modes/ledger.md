> Moved verbatim-ish from SKILL.md (U7 split); SKILL.md keeps a short pointer. Edit here.

## Ledger mode (single hard task, GVS5H-style)

1. **Init.** `mkdir -p .neoxider_agents/ledger/<task>` and seed it (stubs in `ledger/` at the skill root —
   copy them, don't hand-write the schema):
   - `task.md` — problem statement, READ ONLY afterwards, never rewritten.
   - `plan.md` — your overarching plan (approach, edge cases, verification idea).
   - `tasks.json` — `[{"id":"t1","title":"...","status":"todo"}]`; you curate it, workers
     never reorder it.
   - `notes.md` — append-only log. Every entry prefixed with role: `manager:` / `worker(t3):`.
   - `solution.py` — current best attempt (empty stub first).
2. **Brainstorm (1 worker).** Fresh worker, prompt = `task.md` + `plan.md` only: "list
   algorithmic traps and edge cases, append them to `notes.md`, do NOT write code." Keeps the
   first solution from anchoring on a flawed approach.
3. **Loop (up to 10 rounds).** Each round YOU pick exactly one `todo` task, then spawn ONE
   fresh worker with ONLY: the task text + current `solution.py` + the relevant `notes.md`
   excerpt (never the whole history). Worker prompt ends with: "update `solution.py` and
   append one `worker(<id>):` note, touch nothing else." Fresh context per worker is the
   point — it prevents reasoning bloat and truncation, the main failure mode of long
   single-shot answers.
4. **Verify (you, every round that produced code).** Run the PUBLIC sample tests yourself,
   never ask the worker to self-grade. On failure append to `notes.md`:
   `test: input=... expected=... got=...` and queue the fix as the next `todo`. Hidden tests
   are never shown to workers — same rule as any coding benchmark.
5. **Stop.** Solved (public tests green + you reviewed the diff) → mark `done`, write
   `verdict.md`. No progress in 2 consecutive rounds → stop, keep the best attempt, say so.
   Never exceed 10 rounds. Never let a worker rewrite `plan.md` or anyone else's task status.

In DeepSeek Harness the same protocol can use native subagents/workflows or explicitly chosen
CLI tasks under the routing default and overrides above. The ledger directory is the
coordination channel either way — no extra DSH plugin required.
