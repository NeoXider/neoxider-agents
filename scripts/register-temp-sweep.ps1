# Windows daily managed Temp housekeeping. Preview by default, register only with -Apply.
[CmdletBinding()]
param(
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$At = '04:15',
    [ValidateSet(2, 3, 4, 6, 8, 12, 24)]
    [int]$EveryHours = 24,
    [switch]$Reports,
    [switch]$Update,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '..')).FullName
$launcher = (Get-Item -LiteralPath (Join-Path $root 'agent.py')).FullName
$exe = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$python = & $exe -B -c "import sys; print(sys.executable)"
if ($LASTEXITCODE -ne 0 -or -not $python) { throw 'Python unavailable' }
$pythonw = (Get-Item -LiteralPath (Join-Path (Split-Path -Parent $python) 'pythonw.exe')).FullName
$name = 'NeoXider-Temp-Housekeeping'
$arguments = '-B "' + $launcher + '" temp sweep --apply'
if ($Reports) { $arguments += ' --reports' }
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$time = [DateTime]::ParseExact($At, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $root
$trigger = @(for ($n = 0; $n -lt 24; $n += $EveryHours) {
    $slot = $time.AddHours($n)
    New-ScheduledTaskTrigger -Daily -At ([DateTime]::Today.Add($slot.TimeOfDay))
})
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Hidden -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
$existing = Get-ScheduledTask | Where-Object { $_.TaskName -eq $name -and $_.TaskPath -eq '\' }
if (!$Apply) {
    [PSCustomObject]@{ TaskName = $name; Time = $At; EveryHours = $EveryHours; Existing = [bool]$existing; Program = $pythonw; Arguments = $arguments }
    return
}
if ($Update) {
    $expected = '-B "' + $launcher + '" temp sweep --apply'
    if (-not $existing -or $existing.Actions.Count -ne 1 -or $existing.Actions[0].Execute -ne $pythonw -or
        $existing.Actions[0].WorkingDirectory -ne $root -or
        $existing.Actions[0].Arguments -notin @($expected, ($expected + ' --reports')) -or
        $existing.Principal.RunLevel -ne 'Limited' -or
        $existing.Principal.UserId -notin @($owner, [Environment]::UserName, [Security.Principal.WindowsIdentity]::GetCurrent().User.Value)) {
        throw 'Existing managed task does not match this user and checkout.'
    }
    Set-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $trigger
    return
}
if ($existing) { throw "Task $name already exists. Review it in Task Scheduler." }
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Expire designated temporary buffers and pack approved QA recordings for completed NeoXider tasks.'
