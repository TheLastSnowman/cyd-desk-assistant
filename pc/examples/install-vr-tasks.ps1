# install-vr-tasks.ps1  -  one-time setup so the desk VR buttons run without a UAC prompt.
#
# The vr-vram scripts need admin rights. This registers one scheduled task per script,
# set to "run with highest privileges" for your account. Creating them needs admin
# once (this script asks for it); after that, `schtasks /run /tn DeskAssistant-...`
# starts them elevated with no prompt, which is what desk_config.json's VR buttons do.
#
#   powershell -ExecutionPolicy Bypass -File install-vr-tasks.ps1             install / update
#   powershell -ExecutionPolicy Bypass -File install-vr-tasks.ps1 -Uninstall  remove them
param(
    [switch]$Uninstall,
    [string]$VrVramDir
)
# Default set here, not in param(): Windows PowerShell 5.1 leaves $PSScriptRoot empty there.
if (-not $VrVramDir) { $VrVramDir = Join-Path $PSScriptRoot '..\..\..\vr-vram' }

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    if ($Uninstall) { $argList += '-Uninstall' }
    Start-Process -FilePath (Get-Process -Id $PID).Path -Verb RunAs -ArgumentList $argList
    return
}

$scripts = 'vr-on-meta', 'vr-on-vd', 'vr-off'

if ($Uninstall) {
    foreach ($s in $scripts) {
        Unregister-ScheduledTask -TaskName "DeskAssistant-$s" -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Removed DeskAssistant-$s"
    }
    Start-Sleep -Seconds 2
    return
}

$VrVramDir = (Resolve-Path $VrVramDir).Path
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew

foreach ($s in $scripts) {
    $file = Join-Path $VrVramDir "$s.ps1"
    if (-not (Test-Path $file)) { Write-Warning "missing $file - skipped"; continue }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$file`"" `
        -WorkingDirectory $VrVramDir
    Register-ScheduledTask -TaskName "DeskAssistant-$s" -Action $action -Principal $principal `
        -Settings $settings -Description "Desk assistant VR button: runs $s.ps1 elevated" -Force | Out-Null
    Write-Host "Registered DeskAssistant-$s" -ForegroundColor Green
}
Start-Sleep -Seconds 2
