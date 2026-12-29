# Windows daily managed Temp housekeeping. Preview by default, register only with -Apply.
[CmdletBinding()]
param(
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$At = '04:15',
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
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$time = [DateTime]::ParseExact($At, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At $time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Hidden -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
$existing = Get-ScheduledTask | Where-Object { $_.TaskName -eq $name -and $_.TaskPath -eq '\' }
if (!$Apply) {
    [PSCustomObject]@{ TaskName = $name; Time = $At; Existing = [bool]$existing; Program = $pythonw; Arguments = $arguments }
    return
}
if ($existing) { throw "Task $name already exists. Review it in Task Scheduler." }
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Expire designated temporary buffers and pack approved QA recordings for completed NeoXider tasks.'
