# langchat.ps1 -Action on|off  -  start or stop LangChat for the desk display.
#
#   on   runs LangChat's startConsole.bat, unless the console is already running.
#   off  asks LangChat's supervisor for its built-in clean shutdown (the same
#        .restart_request.json {"scope": "shutdown"} the console itself uses), waits
#        for it to exit, then closes the console and whatever it still runs (the model
#        server it started). Anything that will not stop within 90 s is killed.
param(
    [Parameter(Mandatory)][ValidateSet('on', 'off')][string]$Action,
    [string]$LangChatDir
)
# Default set here, not in param(): Windows PowerShell 5.1 (what the listener runs)
# leaves $PSScriptRoot empty inside param() defaults, which killed the script at once.
if (-not $LangChatDir) { $LangChatDir = Join-Path $PSScriptRoot '..\..\..\LangChat' }
$LangChatDir = (Resolve-Path $LangChatDir).Path

function Get-PyProcs([string]$pattern) {
    Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" |
        Where-Object { $_.CommandLine -match $pattern }
}

if ($Action -eq 'on') {
    if (Get-PyProcs 'langchat_console\.py') { Write-Output 'LangChat console already running'; return }
    Start-Process -FilePath (Join-Path $LangChatDir 'startConsole.bat') -WorkingDirectory $LangChatDir -WindowStyle Hidden
    Write-Output 'LangChat console started'
    return
}

# off
$request = Join-Path $LangChatDir '.restart_request.json'
if (Get-PyProcs 'supervisor\.py') {
    # Only write the request while a supervisor is running: a leftover file would be
    # read at the next start and shut LangChat straight back down.
    Set-Content -Path $request -Value '{"scope": "shutdown"}' -Encoding ascii
    $deadline = (Get-Date).AddSeconds(90)
    while ((Get-PyProcs 'supervisor\.py') -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 2 }
    Remove-Item $request -ErrorAction SilentlyContinue
    foreach ($p in Get-PyProcs 'supervisor\.py') { taskkill /F /T /PID $p.ProcessId 2>&1 | Out-Null }
}
foreach ($p in Get-PyProcs 'langchat_console\.py') { taskkill /F /T /PID $p.ProcessId 2>&1 | Out-Null }
Write-Output 'LangChat stopped'
