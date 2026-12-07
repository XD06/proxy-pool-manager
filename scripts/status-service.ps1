param(
  [int]$Port = 0
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "_common.ps1")

$Root = Get-PpmRoot
Set-Location $Root
$rootNorm = (Normalize-PpmPath $Root).TrimEnd('\')

$exitCode = 0

try {
  $settings = Resolve-PpmEffectiveSettings `
    -Root $Root `
    -Port $Port `
    -HasPort ($PSBoundParameters.ContainsKey("Port"))
  $EffectiveHost = $settings.Host
  $EffectivePort = [int]$settings.Port
  $ProbeHost = $settings.ProbeHost

  Write-Output "Web service:"
  $pidFromFile = Read-PpmPidFile -Root $Root
  $webPids = Get-PpmProjectWebPids -Root $Root -Port $EffectivePort
  $listeningPids = Get-PpmListeningPids -Port $EffectivePort

  if ($pidFromFile) {
    $pidAlive = Get-Process -Id $pidFromFile -ErrorAction SilentlyContinue
    if ($pidAlive) {
      Write-Output "  pid file: $pidFromFile (running)"
    } else {
      Write-Output "  pid file: $pidFromFile (stale)"
    }
  }

  if ($listeningPids.Count -gt 0) {
    Write-Output "  listening on $EffectiveHost`:$EffectivePort, pid $($listeningPids -join ', ')"
    $probe = Probe-PpmWebService -ProbeHost $ProbeHost -Port $EffectivePort -TimeoutSec 5
    if ($probe.Ready) {
      if ($probe.AuthProtected) {
        Write-Output "  API reachable (authentication enabled; /api/status requires login)"
      }
      Write-Output $probe.Body
    } elseif ($probe.IsForeign) {
      Write-Output "  port $EffectivePort answered with a non-Proxy-Pool-Manager response"
    } else {
      Write-Output "  API status failed: $($probe.Error)"
    }
  } elseif ($webPids.Count -gt 0) {
    Write-Output "  process running (pid $($webPids -join ', ')), not listening on port $EffectivePort"
  } else {
    Write-Output "  not running"
  }

  Write-Output ""
  Write-Output "Project sing-box:"
  $mainSingBox = Get-PpmManagedProcesses -ImageName "sing-box.exe" -ConfigSubstring "$rootNorm\config\sing-box.json"
  $testSingBox = Get-PpmManagedProcesses -ImageName "sing-box.exe" -ConfigSubstring "$rootNorm\config\sing-box-test.json"
  if ($mainSingBox.Count -gt 0) {
    $mainSingBox | Select-Object ProcessId, ParentProcessId, ExecutablePath, CommandLine | Format-List
  } else {
    Write-Output "  not running"
  }
  if ($testSingBox.Count -gt 0) {
    Write-Output "Project sing-box (temp test):"
    $testSingBox | Select-Object ProcessId, ParentProcessId, CommandLine | Format-List
  }

  Write-Output ""
  Write-Output "Project pool-router:"
  $routers = Get-PpmManagedProcesses -ImageName "pool-router.exe" -ConfigSubstring "$rootNorm\config\pool-router.json"
  if ($routers.Count -gt 0) {
    $routers | Select-Object ProcessId, ParentProcessId, ExecutablePath, CommandLine | Format-List
  } else {
    Write-Output "  not running"
  }
} catch {
  $exitCode = 1
  Write-Error $_.Exception.Message -ErrorAction Continue
} finally {
  Wait-PpmIfExplorerDoubleClick
}

exit $exitCode
