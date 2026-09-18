<#
.SYNOPSIS
    Register (or remove) a Windows Scheduled Task that runs the campsite watcher.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -IntervalMinutes 15
    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [int]$IntervalMinutes = 15,
    [string]$TaskName = "CampWatch-TexasStateParks",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'." -ForegroundColor Yellow
    } else {
        Write-Host "No scheduled task named '$TaskName' was found."
    }
    return
}

# Prefer pythonw.exe so no console window flashes on every run.
$python = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
if (-not $python) { throw "Could not find python.exe or pythonw.exe on PATH." }

$script = Join-Path $here "watch.py"
if (-not (Test-Path $script)) { throw "watch.py not found next to this script ($here)." }

$action = New-ScheduledTaskAction -Execute $python `
    -Argument "`"$script`" --once" -WorkingDirectory $here

# Start a few minutes from now, then repeat forever.
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "Watch Texas State Parks for open RV weekends." | Out-Null

Write-Host "Registered '$TaskName' - runs every $IntervalMinutes minutes." -ForegroundColor Green
Write-Host "Python : $python"
Write-Host "Script : $script"
Write-Host ""
Write-Host "Run it right now with:  Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Remove it with:         .\install_task.ps1 -Uninstall"
