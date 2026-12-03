# Install: neoxider completion powershell --install
$neoxiderCommands = @('run','ask','fan','send','reply','stop','restart','revive','peek','watch','top','dashboard','diff','log','last','result','transcript','sessions','pending','wait','status','list','clean','prune','doctor','models','probe','provider-info','test-api','gui','openai-server','completion','config','brief','help')
$neoxiderFlags = @('-e','-m','-f','-C','-t','-P','-p','-v','-n','-l','--help','--debug','--engine','--model','--effort','--dir','--task','--parent','--prompt-file','--timeout','--poll','--progress','--no-progress','--no-terse','--verbose','--terminal','--log','--owns','--strict-owns','--notify','--now','--flush','--fresh','--all-mine','--all','--purge','--dry-run','--strict','--raw','--deep','--refresh','--provider','--standard','--json','--once','--interval','--stat','--names','--base-url','--goal','--out','--outcome','--not-touch','--return','--context-file','--install','--profile','--lan','--localhost','--token','--api-key','--active','--here','--state','--since','--detail','--stale','--cooldown','--max-attempts','--within','--limit','--force','--watch','--message','--role','--md','--session','--max-chars','--project','--regex')
$neoxiderModels = @{
    codex = @('6-sol','6-luna','sol','luna','terra','spark','gpt-6.1-sol')
    claude = @('opus5','sonnet','opus','haiku','sonnet55','opus55')
    kimi = @('k3','k3-256k','coding','highspeed')
    opencode = @('free','spark','muse','muse-spark','ox','ox-alpha','alpha','pickle','big-pickle','hy3','mimo','nemotron','ultra','lightning','nemotron-fast')
    gemini = @('gemini-2.5-pro','gemini-2.5-flash')
    devin = @('adaptive','swe-2-1','swe-2-flash-high','claude-opus-5-5-high','gpt-6-2-astra-high','glm-5-3-high','kimi-k3-high')
    glm = @('glm-5.3','glm-5.3-flash','glm-5.2')
}
Register-ArgumentCompleter -Native -CommandName neoxider,neoxider.cmd,neoxider.ps1,agent.ps1,agent.cmd -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)
    $elements = @($commandAst.CommandElements | Where-Object { $_.Extent.StartOffset -lt $cursorPosition })
    $words = @($elements | ForEach-Object { $_.Extent.Text.Trim("'",'"') })
    $previous = if ($words.Count -gt 0 -and $elements[-1].Extent.EndOffset -lt $cursorPosition) { $words[-1] } elseif ($words.Count -gt 1) { $words[-2] } else { '' }
    $choices = @()
    if ($previous -in @('-e','--engine') -or ($words.Count -gt 1 -and $words[1] -eq 'provider-info')) {
        $choices = @('codex','claude','kimi','opencode','gemini','devin','junie','glm')
    } elseif ($previous -in @('-m','--model')) {
        $engine = ''
        for ($i = 1; $i -lt $words.Count - 1; $i++) { if ($words[$i] -in @('-e','--engine')) { $engine = $words[$i + 1] } }
        if ($neoxiderModels.ContainsKey($engine)) { $choices = $neoxiderModels[$engine] } else { $choices = @($neoxiderModels.Values | ForEach-Object { $_ } | Sort-Object -Unique) }
    } elseif ($previous -in @('-f','--effort') -and ($words.Count -lt 2 -or $words[1] -notin @('peek','watch','log'))) {
        $choices = @('minimal','low','medium','high','xhigh','max')
    } elseif ($wordToComplete.StartsWith('-')) {
        $choices = $neoxiderFlags
    } elseif ($words.Count -le 1 -or ($words.Count -eq 2 -and $elements[-1].Extent.EndOffset -ge $cursorPosition)) {
        $choices = $neoxiderCommands
    } elseif ($words[1] -eq 'completion') {
        $choices = @('powershell','bash','zsh')
    } elseif ($words[1] -eq 'config') {
        $choices = if ($previous -in @('get','set')) { @('engine','model','effort') } else { @('get','set','list') }
    } else {
        $stateDirectory = $env:AGENT_CLI_LOGS
        if (-not $stateDirectory) { $stateDirectory = Join-Path $HOME '.claude\agent-cli-logs' }
        $choices = @(Get-ChildItem -LiteralPath $stateDirectory -Filter '*.meta' -File -ErrorAction SilentlyContinue | ForEach-Object { $_.BaseName })
    }
    $choices | Where-Object { $_ -like "$wordToComplete*" } | ForEach-Object {
        [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
    }
}
