# Temporary data and QA recordings

Use `neoxider temp inspect` before cleanup. It returns JSON, reads metadata
without pruning agent logs and accepts an optional **exact task name**. For a
checkout without a command on PATH, use `python -B agent.py temp` from its root.
The launcher never accepts a cleanup path from a model.

## Decide what to keep

Only the system temporary directory and, on Windows, the user's LocalAppData
root are considered. Under either root the layout is
`.neoxider_agents/scratch/<task>/`. This is separate from project scratch,
chat retention, task purging and the `clean --space` store report.

| Location inside the task | Eligible operation |
| --- | --- |
| `disposable/` | Remove regenerable buffers ending in .tmp, .cache, .bgr, .rgba or .yuv after seven quiet days. Keep any unique file elsewhere. |
| `pack-ready/` | Losslessly archive eligible numbered QA series after one quiet day. Opt in only after checking that consumers support the packed format. |
| Other timed frame folders | Only pack after explicit release of the completed task. |
| Screenshots, documents, reports, traces, saves, packages and archives | Preserve. They are outside the cleanup allowlist. |
| A task containing `.keep`, `.no-clean`, `.noclean` or `.git` | Preserve the task. Place .keep at its root before a long review. |

Time is counted from the latest task completion or write, whichever is later.
A successful task needs a recorded generation, finish time, state `done` and
exit 0. Active, interrupted, failed, waiting, retained, unknown and unpublished
tasks remain protected. Locks, pending messages, unresolved deliveries, links,
junctions and unsafe entries also block housekeeping. This rule protects old
runs with missing state. Never invent metadata or change a task's status for
cleanup. `bytes` counts paths, `distinct_bytes` counts each local file identity
once per task. Neither measures filesystem allocation or guaranteed free space.

## Handoff and immediate cleanup

1. Keep final evidence, named images, reports and recovery data out of
   `disposable/`. Confirm required uploads against the source hashes. Check
   active consumers and outstanding review. A job exit alone is insufficient.
2. Inspect the finished child's exact name. Review the counts and protection
   reason. A worker can mutate only its own finished task or a finished direct
   child. A coordinator outside a worker can review any eligible local task.
3. When the material is no longer needed in raw form, explicitly release the
   matching snapshot. Release only records permission. It allows packing all
   eligible series in this task and early cleanup of disposable buffers.
4. Preview the intended operation. On approval use its current digest. If
   anything changes, inspect again. Keep the report including skipped series.
   Do not broaden a failed plan or substitute a directory wipe.

```powershell
$view = neoxider temp inspect demo | ConvertFrom-Json
neoxider temp release demo --digest $view.tasks[0].digest --confirm
$plan = neoxider temp cleanup demo | ConvertFrom-Json
# Check blocked, cleanup_eligible_bytes and disposable_files before confirming.
neoxider temp cleanup demo --digest $plan.digest --confirm
```

Use `pack` in place of `cleanup` to compact recordings. Each group consists of
a complete `times.ndjson` and consecutive numbered JPEG or PNG files from one
revision, profile and event. Keep the original log. Write `frames.tar.zst`
and `frames.sha256.json` only if smaller, verify the compressed stream and
each frame against the original SHA-256, then retire only matching originals.
Require Python 3.14 with zstd or the optional `zstandard` module. Without a
codec or space, retain the original. This is a byte-integrity check. Review
animation completion and quality separately before delivery.

To recover frames, preview `neoxider temp restore demo` and repeat with
`--digest HEX --confirm`. Existing files must match. Archives remain available.
If a process stopped partway through retirement, inspect and restore the
verified set first. Keep raw and archived forms separate when sending to
external review tools that expect one layout. Pin restored material for
further investigation.

## MCP

Start `python -B /absolute/path/to/agent.py temp mcp` as a local stdio server.
Use the same OS identity, temporary directory and `AGENT_CLI_LOGS` as the launcher.
No network listener, project path argument, provider calls or paid credentials
are required.

For Codex, run this from the checkout in PowerShell.

```powershell
codex mcp add neoxider-temp -- (Get-Command python.exe).Source -B (Resolve-Path ./agent.py).Path temp mcp
```

- `temp_inspect` takes an optional `task`. It returns largest tasks first. If
  the overview is truncated, request the single task.
- `temp_release` takes `task`, `digest` and `confirm: true` for eligible completed
  tasks after verified handoff.
- `temp_cleanup` and `temp_pack` take `task` for a dry run. Apply the reviewed
  plan by repeating with its `digest` and `confirm: true`. A blocked or stale
  plan must be resolved at the source. There is no force switch.

## Automatic retention

`neoxider temp sweep` previews age-qualified work. Schedule
`neoxider temp sweep --apply` daily as the same user. The CLI has no resident
daemon. A normal inspect, chat, or status poll never starts a sweep. One
mutation per task per pass keeps each decision bound to the reviewed snapshot.
The last applied sweep is recorded at `<agent-state>/.temp-sweep.json`.

On Windows, run `./scripts/register-temp-sweep.ps1` from the checkout to
preview the task. Repeat with `-Apply` to register a hidden daily task at
04:15 local time or pass `-At HH:mm`. It runs as the signed-in user and
catches missed starts. It will never overwrite an existing task.
Disable or remove `NeoXider-Temp-Housekeeping` in Task Scheduler to stop it.

`AGENT_TEMP_TTL_HOURS` defaults to 168. `AGENT_TEMP_PACK_HOURS` defaults to 24.
Set the corresponding variable to 0 in the scheduled process to disable that
operation. Invalid values disable it. Explicitly released tasks can still be
processed by a confirmed operator. Disabling the schedule stops both unattended
actions without affecting the MCP inspection tools.
