# langchat.ps1 -Action on|off  -  start or stop LangChat for the desk display.
#
#   on   runs LangChat's startConsole.bat, unless the console is already running.
#   off  asks LangChat's supervisor for its built-in clean shutdown (the same
#        .restart_request.json {"scope": "shutdown"} the console itself uses), waits
#        for it to exit, then closes the console and whatever it still runs (the model
#        server it started), and runs the stop_command console.json sets for its model
#        server, which may run detached. Anything that will not stop within 90 s is killed.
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

# A model server that runs detached (Strata, `launch --no-tui`) isn't in the console's
# process tree, so closing the console leaves it holding the GPU. The console stops
# such a server with the stop_command set for it in console.json; run that here too,
# for the server the console uses (model_server).
$stopped = ''
$consoleJson = Join-Path $LangChatDir 'console.json'
if (Test-Path $consoleJson) {
    try {
        $console = Get-Content $consoleJson -Raw | ConvertFrom-Json
        $name = $console.model_server
        $server = if ($name -and $console.model_servers) { $console.model_servers.$name }
        if ($server -and $server.stop_command) {
            $cwd = if ($server.cwd) { $server.cwd } else { $LangChatDir }
            $proc = Start-Process -FilePath $env:ComSpec -ArgumentList "/d /s /c `"$($server.stop_command)`"" `
                                  -WorkingDirectory $cwd -WindowStyle Hidden -PassThru
            if (-not $proc.WaitForExit(60000)) { taskkill /F /T /PID $proc.Id 2>&1 | Out-Null }
            $title = if ($server.title) { $server.title } else { $name }
            $stopped = " and $title"
        }
    } catch {
        Write-Output "Couldn't stop the model server: $($_.Exception.Message)"
    }
}
Write-Output "LangChat$stopped stopped"
