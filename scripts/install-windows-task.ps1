param(
  [string]$TaskName = "ProxyPoolManager",
  [switch]$AtStartup
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "_common.ps1")

$Root = Get-PpmRoot
$startScript = Join-Path $Root "scripts\start-service.ps1"
if (-not (Test-Path -LiteralPath $startScript)) {
  throw "start-service.ps1 not found at $startScript"
}

$psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
if (-not (Test-Path -LiteralPath $psExe)) {
  $psExe = (Get-Command powershell -ErrorAction Stop).Source
}

$action = New-ScheduledTaskAction `
  -Execute $psExe `
  -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$startScript`"" `
  -WorkingDirectory $Root

$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -StartWhenAvailable `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -MultipleInstances IgnoreNew

if ($AtStartup) {
  $trigger = New-ScheduledTaskTrigger -AtStartup
  $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
  Write-Output "Registered Windows boot startup task '$TaskName' (SYSTEM). Requires Administrator."
} else {
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
  Write-Output "Registered Windows logon startup task '$TaskName' for user $env:USERNAME (no Administrator required)."
}

Write-Output "Remove anytime with: .\scripts\uninstall-windows-task.ps1 -TaskName $TaskName"
