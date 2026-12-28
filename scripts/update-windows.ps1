param(
  [switch]$NoPull,
  [switch]$NoRestart
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "_common.ps1")

$Root = Get-PpmRoot
Set-Location $Root
$exitCode = 0

try {
  if (-not $NoPull) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
      throw "git is not installed; pass -NoPull to skip git pull."
    }
    git pull --ff-only
    if ($LASTEXITCODE -ne 0) { throw "git pull --ff-only failed." }
  }

  & (Join-Path $PSScriptRoot "stop-service.ps1")
  & (Join-Path $PSScriptRoot "install-windows.ps1") -SkipSingBox

  if ($NoRestart) {
    Write-Output "Updated dependencies. Restart skipped (-NoRestart)."
  } else {
    & (Join-Path $PSScriptRoot "start-service.ps1")
  }
} catch {
  $exitCode = 1
  Write-Error $_.Exception.Message -ErrorAction Continue
} finally {
  Wait-PpmIfExplorerDoubleClick
}

exit $exitCode
