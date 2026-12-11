# myAISky 24/7 server - Windows Task Scheduler registration
#
#   install:    powershell -ExecutionPolicy Bypass -File scripts\install_service.ps1
#   uninstall:  powershell -ExecutionPolicy Bypass -File scripts\install_service.ps1 -Uninstall
#
# Runs run_prod.bat (no --reload, auto-restart loop) at logon of the current user,
# in a hidden window, with no time limit, and restarts the task every minute if it fails.
# No administrator rights needed (task runs as the current user).

param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'
$TaskName = 'myAISky Server'
$Root = Split-Path -Parent $PSScriptRoot
$Bat = Join-Path $Root 'run_prod.bat'

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Removed task '$TaskName'. (A server that is still running keeps running until you stop it.)"
    return
}

if (-not (Test-Path $Bat)) { throw "run_prod.bat not found: $Bat" }

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"& '$Bat'`"" `
    -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'myAISky FastAPI server (run_prod.bat) - 24/7, restart on failure' -Force | Out-Null

Write-Output "Registered task '$TaskName' (starts at logon, restarts on failure)."
Write-Output "Start now:  Start-ScheduledTask -TaskName '$TaskName'"
Write-Output "Log file:   $(Join-Path $Root 'logs\server.log')"
