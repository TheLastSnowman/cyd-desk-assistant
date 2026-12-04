# Registers the scheduled task "DeskAssistant-listener", which starts the listener
# at login and then every 5 minutes starts it again if it has stopped (for example,
# killed along with the app that launched it). No admin rights needed.
#
#   powershell -ExecutionPolicy Bypass -File pc\install-listener-task.ps1
#   powershell -ExecutionPolicy Bypass -File pc\install-listener-task.ps1 -Uninstall
#
# The listener is the task's own process, so the task shows "Running" while it is
# up and the 5-minute check does nothing. If something else already holds the port
# (say the Startup shortcut started it), the extra copy exits at once.
# Restart after editing desk_config.json:
#   Stop-ScheduledTask DeskAssistant-listener; Start-ScheduledTask DeskAssistant-listener
param(
    [string]$Pythonw,   # defaults to the pythonw.exe beside the `python` on PATH
    [switch]$Uninstall
)
$ErrorActionPreference = "Stop"
$name = "DeskAssistant-listener"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed $name."
    return
}

if (-not $Pythonw) {
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($py) { $Pythonw = Join-Path (Split-Path $py) "pythonw.exe" }
}
if (-not $Pythonw -or -not (Test-Path $Pythonw)) {
    throw "pythonw.exe not found; pass -Pythonw C:\path\to\pythonw.exe"
}
$script = Join-Path $PSScriptRoot "desk_listener.py"

$action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$script`"" -WorkingDirectory $PSScriptRoot
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $name -Action $action -Trigger $logon, $every `
    -Settings $settings -Principal $principal `
    -Description "Desk assistant PC listener; restarts it within 5 minutes if it stops." | Out-Null
Write-Host "Registered $name ($Pythonw)."
