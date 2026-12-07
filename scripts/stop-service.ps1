param(
  [int]$Port = 0,
  [switch]$KeepEngine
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
  $EffectivePort = [int]$settings.Port

  # Stop Web service FIRST so its 5s monitor/router loops cannot respawn sing-box or pool-router.
  $webPids = Get-PpmProjectWebPids -Root $Root -Port $EffectivePort
  $foreignListeners = @()
  foreach ($listenerPid in (Get-PpmListeningPids -Port $EffectivePort)) {
    if ($webPids -notcontains $listenerPid) {
      $info = Get-PpmProcessInfo -ProcessId $listenerPid
      if ($info) {
        $foreignListeners += "$($info.Name) (pid $listenerPid)"
      } else {
        $foreignListeners += "pid $listenerPid"
      }
    }
  }

  if ($webPids.Count -gt 0) {
    $stoppedWeb = Stop-PpmPidList -ProcessIds $webPids -WaitSeconds 5
    if ($stoppedWeb.Count -gt 0) {
      Write-Output "Stopped Web service on port $EffectivePort (pid $($stoppedWeb -join ', '))."
    }
  } elseif ($foreignListeners.Count -gt 0) {
    Write-Warning "Port $EffectivePort is held by a non-project process: $($foreignListeners -join ', '); not terminating it."
  } else {
    Write-Output "Web service on port $EffectivePort is not running."
  }

  Remove-PpmPidFile -Root $Root

  if ($KeepEngine) {
    # Keep both main sing-box.json and pool-router.json alive so router-mode public ports keep working.
    # Still clean up any temporary speed-test sing-box processes if left behind.
    $testEngines = Get-PpmManagedProcesses -ImageName "sing-box.exe" -ConfigSubstring "$rootNorm\config\sing-box-test.json"
    if ($testEngines.Count -gt 0) {
      $testPids = @($testEngines | ForEach-Object { [int]$_.ProcessId })
      $stoppedTests = Stop-PpmPidList -ProcessIds $testPids -WaitSeconds 3
      if ($stoppedTests.Count -gt 0) {
        Write-Output "Stopped temporary test sing-box (pid $($stoppedTests -join ', '))."
      }
    }
    Write-Output "Kept running proxy engine processes (-KeepEngine)."
  } else {
    $routerProcs = Get-PpmManagedProcesses -ImageName "pool-router.exe" -ConfigSubstring "$rootNorm\config\pool-router.json"
    if ($routerProcs.Count -gt 0) {
      $routerPids = @($routerProcs | ForEach-Object { [int]$_.ProcessId })
      $stoppedRouters = Stop-PpmPidList -ProcessIds $routerPids -WaitSeconds 3
      if ($stoppedRouters.Count -gt 0) {
        Write-Output "Stopped project pool-router (pid $($stoppedRouters -join ', '))."
      }
    }

    $singBoxProcs = Get-PpmManagedProcesses -ImageName "sing-box.exe" -ConfigSubstring "$rootNorm\config\"
    if ($singBoxProcs.Count -gt 0) {
      $singBoxPids = @($singBoxProcs | ForEach-Object { [int]$_.ProcessId })
      $stoppedSingBox = Stop-PpmPidList -ProcessIds $singBoxPids -WaitSeconds 3
      if ($stoppedSingBox.Count -gt 0) {
        Write-Output "Stopped project sing-box (pid $($stoppedSingBox -join ', '))."
      }
    }
  }

  if ($webPids.Count -gt 0) {
    $deadline = (Get-Date).AddSeconds(5)
    while ((Get-Date) -lt $deadline) {
      $remaining = Get-PpmListeningPids -Port $EffectivePort
      if ($remaining.Count -eq 0) { break }
      $stillOurs = $false
      foreach ($rpid in $remaining) {
        if ($webPids -contains $rpid) {
          $stillOurs = $true
          break
        }
      }
      if (-not $stillOurs) { break }
      Start-Sleep -Milliseconds 150
    }
  }
} catch {
  $exitCode = 1
  Write-Error $_.Exception.Message -ErrorAction Continue
} finally {
  Wait-PpmIfExplorerDoubleClick
}

exit $exitCode
