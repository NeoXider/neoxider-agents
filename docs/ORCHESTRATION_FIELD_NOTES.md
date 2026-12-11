# Orchestration field notes

Dated observations from prior waves. Confirm current routes and CLI behavior before reusing them.

## Field notes: a 9-worker Codex wave (2026-11-18, dated observation)

One coordinator ran 9 workers on `-e codex -m gpt-6.2-sol -f medium` (raw id passed through; codex-cli
0.169.0, ChatGPT login) on a reverse-engineering pipeline. All 9 settled `done`, none limited; what made
the wave productive and what went wrong:

- **One owned artifact per worker.** Each rule worker got ONE new module + ONE new test + its own work dir
  under a shared runs folder, and was forbidden to touch the shared engine; the coordinator wired the
  modules in afterwards. Five workers on one repo, zero conflicts. `--owns` recorded the files.
- **A measured baseline in the brief.** Every worker got the same frozen input (a copied tree + its compile
  log + the exact re-measure command) and had to report `before -> after` per error code with
  "syntax-family 0". Results were directly comparable and the coordinator could re-run them.
- **Verify by artifacts, not answers.** The coordinator re-ran every worker's tests, spot-checked 1-2 claims
  per report against the files (a log line, a code sample), and measured the integrated result itself
  (the combined run beat the sum of the individual claims). One worker's "worse than stock" verdict was
  right and turned into two fix tasks that were later merged.
- **Workers can open PRs, the coordinator merges.** Fork fixes came back as pushed branches + PRs with test
  numbers; the coordinator reviewed the diff and merged. Do not let workers merge.
- **Check-every-N-minutes without polling:** a tracked background `Start-Sleep 1680` job is a heartbeat
  that re-invokes the coordinator even when no worker finishes; re-arm it after each check.
- **Mistake to avoid - live checkout of THIS skill.** The installed skill directory may be the git checkout
  every running wrapper imports. Develop wrapper changes in a `git worktree`; before merging into the live
  checkout run `status --active` WITHOUT any parent filter (other sessions' fleets show up there) and wait
  for its answer before the merge - never send both in one batch. A merged module does not disturb
  already-running processes (they hold the old code in memory), but new invocations pick it up mid-wave.
- **Codex on Windows** wraps every command as `"C:\WINDOWS\...\powershell.exe" -Command '...'`; since
  `activity.py` 86e06a3 `status`/`peek` show the inner command, and forward-slash paths are no longer
  masked as opaque tokens.
- Python child output redirected to a file is block-buffered: a long `python script.py > out.txt` shows an
  empty file for minutes. Use `python -u` (or `PYTHONUNBUFFERED=1`) when a coordinator will read it mid-run.

## Field notes: plain orchestrated wave, 4 Codex workers (2026-11-19, dated observation)
Coordinator (this session) + 4 owned gpt-6.1-sol medium workers, no ultra: 6 tool PRs reviewed and merged
in ~3.5 h (one root-cause class per worker, each with paired before/after measurements).
- **Plain wave beats ultra when the coordinator reviews and merges** and the pieces are independent root
  causes in different code paths; ultra would add reviewer/verifier cost for the same gate.
- **Watchdog vs transient network**: before PR #10/#11 a bounded `Reconnecting... N/M (request timed out)`
  or a localized DNS `(os error 11001)` stopped a live worker with exit 126. A numbered Codex reconnect
  announces an attempt through `N = M`, regardless of the cause. A terminal error or a nonzero process exit
  ends the attempt. If an older install stops a worker this way: `restart NAME "<cause>. Continue
  from NOTES.md; do not redo finished steps; budget: <time>"` resumes the same session.
- **`send --queue` to a running Codex worker is picked up at its next turn boundary** (minutes, not
  hours). Use it for "PR X merged - do not push more to that branch", "base moved - merge it before your
  PR", and the go-signal after a shared rebuild.
- **Give every restart and follow-up an explicit remaining time budget**; workers then close with an
  honest partial result (gate pass/fail stated) instead of running to the watchdog.
- **Ask workers to write NOTES.md incrementally**: it made two restarts lossless.
- **Low disk hangs workers silently**: with C: at 9 MB free five Codex workers hung on their first command and
  the silence watchdog fired only after AGENT_SILENCE_SEC. `run`/`restart` now refuse to launch when the
  log store, provider home (e.g. ~/.codex), work dir or TEMP volume has < AGENT_MIN_FREE_MB (default 512;
  0 disables), and a silence stop names low disk in its reason.
- **Cleanup is the coordinator's job**: workers' attempts to delete their own superseded scratch were
  refused by the auto-approval policy. Check free disk before a wave; before deleting anything, grep the
  active workers' notes/scripts for that path.

## Field notes: free OpenCode wave after a Codex limit (2026-11-25, dated observation)
- **Codex usage limit** arrives as `state=limited` with the reset time in the reason ("try again at 5:17 PM"); all
  five workers of a wave died on start. Plan the long integration task for the paid route and keep free routes for
  shorter, restartable pieces.
- **OpenCode variant goes inside `-m`**: `-m 'opencode/hy4-flash-free#high'`, never `-f high`.
- **OpenCode announces retries** as `{"type":"retry","attempt":N,"nextRetryAt":...,"error":{...ECONNRESET...}}`;
  before PR #15 the watchdog treated that as terminal and killed all five workers within minutes. Now an announced
  retry (attempt <= 8, with nextRetryAt) is not a failure; terminal `error` events still are.
- **The OpenCode free-usage limit is account-wide**: once one free model reported "Free usage limit reached", other
  free models (deepseek-v4.1-flash-free) were refused too. Five free workers lasted ~3 h. Push each worker's branch
  as soon as it commits, so a limit stop never strands work.
- **Never `git stash` inside a worktree of a repo other sessions also use**: the stash list is shared by all
  worktrees; `git stash` on a clean tree saves nothing and the following `git stash pop` applies ANOTHER session's
  entry. Use a separate detached worktree to compare against a base instead.
- **CI that never starts** ("recent account payments have failed or your spending limit...") is a billing state,
  not a test result; verify locally and say so.

## Field notes: native bridge and mid-turn redirects (2026-11-25, dated observation)
- **The free-limit 429 carries its own reset**: `retryAfterMs: 46283000` (12.9 h), not a short rolling window. Since
  PR #17 a hint above `AGENT_FREE_LIMIT_MAX_WAIT` ends the task `limited` at once with the reset time; `probe` never
  retries. Read the reset before planning the next wave.
- **Bridging a paid-route limit with native subagents** (only on the user's word): same briefs, a clock time box (no new
  long step after T-10 min) and a `HANDOFF` section in the task's notes; four native workers each delivered a PR in about
  an hour and the Codex continuations resumed from the handoff without rework.
- **A queued `send` waits for the turn to end** - a Codex worker in a multi-hour turn will not see it. To change scope
  mid-turn, `stop` then `restart NAME "correction"`: the session and its findings survive, and the correction becomes the
  next turn. Do it right after the step that must not be interrupted (an export holding a shared lock) has finished.
- **A silent `running` can be a question**: a worker waiting on a coordinator condition (a lock, a cleanup) keeps the
  process alive with no output; its question is only in `last NAME`. Check `last` for any worker quiet > 15 min.
