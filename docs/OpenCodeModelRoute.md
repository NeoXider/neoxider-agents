# Launch an OpenCode worker

## Select the provider and model

Use `-e opencode` for the CLI harness. The first segment of `-m` selects
the provider configured inside OpenCode.

| Route | Model argument |
| --- | --- |
| OpenRouter | `-m "openrouter/OWNER/MODEL"` |
| OpenCode Zen | `-m "opencode/MODEL"` |
| Custom provider | `-m "CONFIGURED_PROVIDER_ID/MODEL"` |

Use the exact ID exposed by the configured provider, including any slashes
inside the model name and a suffix such as `:free` if advertised. To list
OpenRouter entries without a model turn:

```text
neoxider models -e opencode --provider openrouter --json
```

If the wrapper is outside PATH, run the same arguments through the
shell-specific launcher below. A catalog entry and stored credentials
establish discovery and configuration. Availability, remaining quota and
tool behavior require separate evidence. A live probe can consume quota and
should be authorized for the current task.

`openrouter/meta/muse-ember-1.1:free` appeared in the local OpenRouter
catalog on 2026-12-12. Verify that exact ID in the active configuration
before using it. OpenCode Zen and OpenRouter have separate catalogs.

## Launch from your actual shell

These examples assume your current directory is the wrapper root. Substitute
the exact catalog ID for `openrouter/OWNER/MODEL` and replace the project
and prompt paths. The working directory for the worker comes from `-C`.

PowerShell:

```powershell
& .\agent.ps1 run --detach -t review-docs -e opencode -m "openrouter/OWNER/MODEL" -C "D:/Git/Project" -p "D:/Git/prompt.txt"
```

Windows cmd.exe, including Node's default Windows `execSync` shell:

```bat
agent.cmd run --detach -t review-docs -e opencode -m "openrouter/OWNER/MODEL" -C "D:/Git/Project" -p "D:/Git/prompt.txt"
```

A direct `python "absolute-path-to/agent.py" run ...` call can also be used from
`cmd.exe`. Use `powershell.exe` or `pwsh.exe` explicitly when a runner needs
to execute PowerShell syntax.

Bash:

```bash
bash ./agent.sh run --detach -t review-docs -e opencode -m "openrouter/OWNER/MODEL" -C "/path/to/project" -p "/path/to/prompt.txt"
```

Check the outcome with `status review-docs`, `peek review-docs` and
`result review-docs --json` through the same launcher. A detached launch
returns before the task settles.

## Reasoning variants

Use an advertised variant for the selected model, for example
`-m "openrouter/OWNER/MODEL#high"` when that model advertises `high`. An
explicit variant in the model ID takes precedence over separate effort.
With a separate `-f high`, the wrapper forwards a flag when the installed
client advertises it, or folds it into the model ID on the per-task client
path. The shared transport sends the variant to the service. When the
catalog lacks variant metadata, treat the model's supported variants as
unknown. Keep a user-selected effort and report a rejected route from the
task's evidence.

See [route discovery](CLI_REFERENCE.md#discover-models-and-check-the-requested-route)
and [OpenCode provider documentation](https://opencode.ai/docs/providers/).

