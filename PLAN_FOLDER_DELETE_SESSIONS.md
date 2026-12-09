# Plan: delete all sessions in a folder (GUI project group) — 2026-12-10

Task: in the neoxider-agents web GUI task tree («Projects · subagents»), a
project folder header must offer deleting **all sessions (tasks) in that
folder** at once, instead of cleaning tasks one by one.

## Findings (source of truth before this plan)

- GUI tree (`static/tree.js`): roots are grouped by `task.dir` into project
  folders with total/running/error counters; the header already has a
  «new task here» (＋) button — the delete button belongs next to it.
- There is no per-task delete endpoint in the GUI. The existing deletion
  primitive is the core `clean` command (`neoxider_agents/views.py::clean`):
  settled tasks lose `.log` (via `logs.prune_task`), `.md`, `.launcher.log`;
  with `--purge` also every `name.*` file including `.meta`, inbox and
  baseline. Live states (`running`, `idle`, `orphaned`, `queued`) and, without
  `--all`, `waiting`/inbox-blocked tasks are never touched. `clean` is
  global (all dirs) and has no `--json` summary outside `--space`.
- GUI handlers follow one pattern (`gui.py::storage_free`): validate input,
  build a CLI argv, run it via `_run_cli_json`, return the parsed payload.
- UX pattern for destructive actions is preview/confirm inside the page
  (storage panel in `static/modals.js`); modals are `.modal` cards in
  `gui.html` opened/closed by helpers in `modals.js`. There is no native
  `confirm()` anywhere in the GUI.
- i18n strings live in `locales/en.json` (fallback) and `locales/ru.json`;
  missing keys fall back to English automatically.

## Design decisions

1. **Core first**: add a `--dir DIR` filter to `clean` (shared with the
   `prune` alias) instead of deleting files from `gui.py` directly — the
   core stays the sole owner of task state, locks and path safety.
2. `--dir` requires an explicit `--purge` (folder wipe = purge semantics:
   remove meta/inbox/baseline too, otherwise the task would reappear).
   Without `--purge` the CLI refuses with a one-line hint.
3. Matching is by resolved, case-normalized `meta.dir`; tasks without a
   `dir` never match. The orphan-leftover sweep is skipped under `--dir`
   (orphans carry no dir and must not be attributed to a folder).
4. Existing safety guards stay unchanged: live tasks are blocked and
   reported, never deleted. The GUI sends `--purge --all` (waiting and
   inbox-bearing settled tasks in the folder are included) — the folder
   wipe is an explicit, confirmed user action.
5. `clean --json` (non-space) emits one summary object:
   `{dir, dry_run, files, deleted[], blocked[], failures[]}` where
   `deleted` = tasks fully processed by this run (dry-run: would delete),
   `blocked` = live tasks left untouched. Return code stays 1 on failures.
6. GUI endpoint `POST /api/project/free` with `{dir, confirm: true}`:
   validates dir (string, non-empty, ≤4096 chars, no NUL) and the explicit
   `confirm: true`, then runs `clean --dir DIR --purge --all --json`
   (timeout override like the storage report). No other mutation surface.
7. Frontend: trash button on the project header (rendered only when the
   folder holds >0 tasks), a generic confirm modal (`m-confirm` +
   `openConfirm()` promise helper in `modals.js`, reused pattern from the
   storage panel), then `jpost` + toast with deleted/blocked counts +
   `refresh()`. A deleted selected task is already handled by the existing
   missing-task path in `refresh()` (`clearDeletedSelection`).

## Steps

- [x] 1. Core: `--dir` operand in `neoxider_agents/cli.py` (parser + usage
      string); filter, deleted/blocked tracking and `--json` summary in
      `views.clean`.
- [x] 2. GUI backend: `project_free()` + route in `gui.py`.
- [x] 3. Frontend: confirm modal markup (`gui.html`), `openConfirm()`
      (`static/modals.js`), trash button + handler (`static/tree.js`),
      styles if needed (`static/style.css`).
- [x] 4. i18n: `tree.delete_folder*`, `tree.folder_deleted*`,
      `confirm.*` keys in `locales/en.json` + `locales/ru.json`.
- [x] 5. Tests: `tests/test_cleanup.py` (dir filter: settled deleted,
      running blocked+kept, other dir untouched, dry-run deletes nothing,
      `--dir` without `--purge` refused); GUI validation tests next to the
      storage tests (`tests/test_ux_storage.py`).
- [x] 6. Docs sync (repo rule): `AGENTS.md` + `GEMINI.md` clean quick-ref,
      `SKILL.md` clean/GUI section, `CHANGELOG.md` Unreleased entry.
- [x] 7. Verify: targeted pytest files, `node --check` on touched JS,
      `node tests/test_tree.js`, full relevant suite, `git diff` review.
- [ ] 8. Commit (imperative message, owner-only authorship, no trailers)
      and push `main`; verify local/remote SHA match.

## Out of scope

- Deleting provider-native sessions (they stay in provider storage, as with
  `clean --purge` today); undo for folder wipe (single-task undo does not
  exist in this GUI either); multi-select checkboxes.
