param(
  [string]$HostName,
  [int]$Port = 0,
  [string]$ProxyListenHost,
  [switch]$Open
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "_common.ps1")

$Root = Get-PpmRoot
Set-Location $Root

$exitCode = 0
$savedEnv = @{
  PPM_HOST = $env:PPM_HOST
  PPM_PORT = $env:PPM_PORT
  PPM_PROXY_LISTEN_HOST = $env:PPM_PROXY_LISTEN_HOST
}

try {
  $settings = Resolve-PpmEffectiveSettings `
    -Root $Root `
    -HostName $HostName `
    -HasHostName ($PSBoundParameters.ContainsKey("HostName")) `
    -Port $Port `
    -HasPort ($PSBoundParameters.ContainsKey("Port")) `
    -ProxyListenHost $ProxyListenHost `
    -HasProxyListenHost ($PSBoundParameters.ContainsKey("ProxyListenHost"))

  $EffectiveHost = $settings.Host
  $EffectivePort = [int]$settings.Port
  $EffectiveProxyListenHost = $settings.ProxyListenHost
  $ProbeHost = $settings.ProbeHost

  $existingWebPids = Get-PpmProjectWebPids -Root $Root -Port $EffectivePort
  $listeningPids = Get-PpmListeningPids -Port $EffectivePort

  if ($listeningPids.Count -gt 0) {
    $probe = Probe-PpmWebService -ProbeHost $ProbeHost -Port $EffectivePort -TimeoutSec 3
    $matchedOwned = $false
    foreach ($listenerPid in $listeningPids) {
      if ($existingWebPids -contains $listenerPid) {
        $matchedOwned = $true
        break
      }
    }
    if ($probe.Ready -or $matchedOwned) {
      if ($listeningPids.Count -gt 0 -and $matchedOwned) {
        Write-PpmPidFile -Root $Root -ProcessId $listeningPids[0]
      }
      Write-Output "Proxy Pool Manager is already listening on http://$ProbeHost`:$EffectivePort (pid $($listeningPids -join ', '))."
      if ($Open) {
        Start-Process "http://$ProbeHost`:$EffectivePort"
      }
      return
    }
    $ownerDescs = foreach ($listenerPid in $listeningPids) {
      $info = Get-PpmProcessInfo -ProcessId $listenerPid
      if ($info) { "$($info.Name) (pid $listenerPid)" } else { "pid $listenerPid" }
    }
    throw "Port $EffectivePort is already in use by another process: $($ownerDescs -join ', '). Stop it or choose a different port."
  }

  if ($existingWebPids.Count -gt 0) {
    $aliveDescs = foreach ($procId in $existingWebPids) {
      $info = Get-PpmProcessInfo -ProcessId $procId
      if ($info) { "pid $procId ($($info.CommandLine))" } else { "pid $procId" }
    }
    throw "Proxy Pool Manager is already running ($($aliveDescs -join '; ')) on another port. Run .\scripts\stop-service.ps1 first before starting on port $EffectivePort."
  }

  Remove-PpmPidFile -Root $Root

  $standaloneExe = Get-PpmStandaloneExePath -Root $Root
  $useStandalone = Test-Path -LiteralPath $standaloneExe
  $PythonExe = $null
  $MainPy = Join-Path $Root "main.py"
  if (-not $useStandalone) {
    $PythonExe = Resolve-PpmPython -Root $Root
    if (-not (Test-Path -LiteralPath $MainPy)) {
      throw "main.py not found at $MainPy"
    }
  }

  $tmpDir = Join-Path $Root "tmp"
  New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
  $outLog = Join-Path $tmpDir "server.out.log"
  $errLog = Join-Path $tmpDir "server.err.log"

  # Only override PPM_* when explicitly supplied via CLI arguments so config/app.json
  # runtime settings (such as proxy_listen_host / proxy_public_host) stay dynamic.
  if ($PSBoundParameters.ContainsKey("HostName") -and -not [string]::IsNullOrWhiteSpace($HostName)) {
    $env:PPM_HOST = $EffectiveHost
  }
  if ($PSBoundParameters.ContainsKey("Port") -and $Port -gt 0) {
    $env:PPM_PORT = [string]$EffectivePort
  }
  if ($PSBoundParameters.ContainsKey("ProxyListenHost") -and -not [string]::IsNullOrWhiteSpace($ProxyListenHost)) {
    $env:PPM_PROXY_LISTEN_HOST = $EffectiveProxyListenHost
  }

  if ($useStandalone) {
    $proc = Start-Process -WindowStyle Hidden `
      -WorkingDirectory $Root `
      -FilePath $standaloneExe `
      -RedirectStandardOutput $outLog `
      -RedirectStandardError $errLog `
      -PassThru
  } else {
    $quotedMain = '"' + $MainPy + '"'
    $proc = Start-Process -WindowStyle Hidden `
      -WorkingDirectory $Root `
      -FilePath $PythonExe `
      -ArgumentList @($quotedMain) `
      -RedirectStandardOutput $outLog `
      -RedirectStandardError $errLog `
      -PassThru
  }

  Write-PpmPidFile -Root $Root -ProcessId $proc.Id

  $deadline = (Get-Date).AddSeconds(15)
  $readyProbe = $null
  while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
      Remove-PpmPidFile -Root $Root
      $errTail = Get-PpmLogTail -Path $errLog -Lines 30
      if (-not $errTail) {
        $errTail = Get-PpmLogTail -Path $outLog -Lines 30
      }
      $detail = if ($errTail) { "`n--- server log ---`n$errTail" } else { "" }
      throw "Proxy Pool Manager exited prematurely (exit code $($proc.ExitCode)).$detail"
    }
    if (Test-PpmTcpOpen -ProbeHost $ProbeHost -Port $EffectivePort -TimeoutMs 200) {
      $probe = Probe-PpmWebService -ProbeHost $ProbeHost -Port $EffectivePort -TimeoutSec 5
      if ($probe.Ready) {
        $readyProbe = $probe
        break
      }
    }
    Start-Sleep -Milliseconds 250
  }

  if (-not $readyProbe) {
    $pidsToClean = @($proc.Id) + (Get-PpmProjectWebPids -Root $Root -Port $EffectivePort)
    [void](Stop-PpmPidList -ProcessIds ($pidsToClean | Select-Object -Unique) -WaitSeconds 3)
    Remove-PpmPidFile -Root $Root
    $errTail = Get-PpmLogTail -Path $errLog -Lines 30
    if (-not $errTail) {
      $errTail = Get-PpmLogTail -Path $outLog -Lines 30
    }
    $detail = if ($errTail) { "`n--- server log ---`n$errTail" } else { "" }
    throw "Proxy Pool Manager did not become ready within 15s on http://$ProbeHost`:$EffectivePort.$detail"
  }

  # Record the actual listening Python PID when a .venv launcher spawned a child.
  $finalListeners = Get-PpmListeningPids -Port $EffectivePort
  foreach ($listenerPid in $finalListeners) {
    $info = Get-PpmProcessInfo -ProcessId $listenerPid
    if (Test-PpmPythonProcess -ProcInfo $info) {
      Write-PpmPidFile -Root $Root -ProcessId $listenerPid
      break
    }
  }

  Write-Output "Started Proxy Pool Manager: http://$EffectiveHost`:$EffectivePort"
  if ($ProbeHost -ne $EffectiveHost) {
    Write-Output "Local access URL: http://$ProbeHost`:$EffectivePort"
  }
  Write-Output "Proxy listen host: $EffectiveProxyListenHost"
  if ($Open) {
    Start-Process "http://$ProbeHost`:$EffectivePort"
  }
  if ($readyProbe.AuthProtected) {
    Write-Output "Authentication enabled (admin_key set); /api/status requires login."
    Write-Output $readyProbe.Body
  } else {
    Write-Output $readyProbe.Body
  }
} catch {
  $exitCode = 1
  Write-Error $_.Exception.Message -ErrorAction Continue
} finally {
  foreach ($key in $savedEnv.Keys) {
    if ($null -eq $savedEnv[$key]) {
      Remove-Item "Env:$key" -ErrorAction SilentlyContinue
    } else {
      Set-Item "Env:$key" -Value $savedEnv[$key]
    }
  }
  Wait-PpmIfExplorerDoubleClick
}

exit $exitCode
