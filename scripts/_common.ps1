# Shared helpers for Proxy Pool Manager Windows service scripts.
# Compatible with both Windows PowerShell 5.1 and PowerShell 7+.

function Get-PpmRoot {
  return (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
}

function Normalize-PpmPath {
  param([string]$Value)
  if ([string]::IsNullOrEmpty($Value)) { return "" }
  return ($Value -replace '/', '\')
}

function Read-PpmAppConfig {
  param([string]$Root)
  $configPath = Join-Path $Root "config\app.json"
  if (-not (Test-Path -LiteralPath $configPath)) {
    return $null
  }
  try {
    $raw = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    return ($raw | ConvertFrom-Json)
  } catch {
    Write-Warning "Failed to parse ${configPath}: $($_.Exception.Message)"
    return $null
  }
}

function Get-PpmConfigProp {
  param(
    $Config,
    [string]$Name
  )
  if ($null -eq $Config) { return $null }
  $prop = $Config.PSObject.Properties[$Name]
  if ($null -eq $prop) { return $null }
  return $prop.Value
}

function Resolve-PpmEffectiveSettings {
  param(
    [string]$Root,
    [string]$HostName = "",
    [bool]$HasHostName = $false,
    [int]$Port = 0,
    [bool]$HasPort = $false,
    [string]$ProxyListenHost = "",
    [bool]$HasProxyListenHost = $false
  )
  $config = Read-PpmAppConfig -Root $Root

  $cfgHost = [string](Get-PpmConfigProp -Config $config -Name "host")
  $cfgPortRaw = Get-PpmConfigProp -Config $config -Name "port"
  $cfgProxyListen = [string](Get-PpmConfigProp -Config $config -Name "proxy_listen_host")

  $effectiveHost = if ($HasHostName -and -not [string]::IsNullOrWhiteSpace($HostName)) {
    $HostName.Trim()
  } elseif (-not [string]::IsNullOrWhiteSpace($env:PPM_HOST)) {
    $env:PPM_HOST.Trim()
  } elseif (-not [string]::IsNullOrWhiteSpace($cfgHost)) {
    $cfgHost.Trim()
  } else {
    "127.0.0.1"
  }

  $effectivePort = 0
  if ($HasPort -and $Port -gt 0) {
    $effectivePort = $Port
  } elseif (-not [string]::IsNullOrWhiteSpace($env:PPM_PORT)) {
    [void][int]::TryParse($env:PPM_PORT.Trim(), [ref]$effectivePort)
  } elseif ($null -ne $cfgPortRaw -and "$cfgPortRaw" -ne "") {
    [void][int]::TryParse("$cfgPortRaw", [ref]$effectivePort)
  }
  if ($effectivePort -le 0) {
    $effectivePort = 9000
  }
  if ($effectivePort -lt 1 -or $effectivePort -gt 65535) {
    throw "Invalid port: $effectivePort (expected 1-65535)"
  }

  $effectiveProxyListenHost = if ($HasProxyListenHost -and -not [string]::IsNullOrWhiteSpace($ProxyListenHost)) {
    $ProxyListenHost.Trim()
  } elseif (-not [string]::IsNullOrWhiteSpace($env:PPM_PROXY_LISTEN_HOST)) {
    $env:PPM_PROXY_LISTEN_HOST.Trim()
  } elseif (-not [string]::IsNullOrWhiteSpace($cfgProxyListen)) {
    $cfgProxyListen.Trim()
  } else {
    "127.0.0.1"
  }

  return @{
    Host = $effectiveHost
    Port = $effectivePort
    ProxyListenHost = $effectiveProxyListenHost
    ProbeHost = (Get-PpmProbeHost -BindHost $effectiveHost)
  }
}

function Get-PpmProbeHost {
  param([string]$BindHost)
  $trimmed = if ($BindHost) { $BindHost.Trim() } else { "" }
  if ($trimmed -in @("", "0.0.0.0", "*")) {
    return "127.0.0.1"
  }
  if ($trimmed -eq "::") {
    return "[::1]"
  }
  if ($trimmed.Contains(":") -and -not $trimmed.StartsWith("[")) {
    return "[$trimmed]"
  }
  return $trimmed
}

function Get-PpmPidFilePath {
  param([string]$Root)
  return (Join-Path $Root "tmp\server.pid")
}

function Read-PpmPidFile {
  param([string]$Root)
  $pidFile = Get-PpmPidFilePath -Root $Root
  if (-not (Test-Path -LiteralPath $pidFile)) {
    return $null
  }
  try {
    $raw = (Get-Content -LiteralPath $pidFile -Raw -Encoding Ascii).Trim()
    $parsed = 0
    if ([int]::TryParse($raw, [ref]$parsed) -and $parsed -gt 0) {
      return $parsed
    }
  } catch {}
  return $null
}

function Write-PpmPidFile {
  param(
    [string]$Root,
    [int]$ProcessId
  )
  $pidFile = Get-PpmPidFilePath -Root $Root
  $parentDir = Split-Path -Parent $pidFile
  if (-not (Test-Path -LiteralPath $parentDir)) {
    New-Item -ItemType Directory -Force -Path $parentDir | Out-Null
  }
  $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
  [System.IO.File]::WriteAllText($pidFile, "$ProcessId`n", $utf8NoBom)
}

function Remove-PpmPidFile {
  param([string]$Root)
  $pidFile = Get-PpmPidFilePath -Root $Root
  if (Test-Path -LiteralPath $pidFile) {
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
  }
}

function Get-PpmProcessInfo {
  param([int]$ProcessId)
  try {
    return Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue | Select-Object -First 1
  } catch {
    return $null
  }
}

function Get-PpmStandaloneExePath {
  param([string]$Root)
  return (Join-Path $Root "ProxyPoolManager.exe")
}

function Find-PpmProjectBinary {
  param(
    [string]$Root,
    [string]$FileName
  )
  foreach ($rel in @("bin\$FileName", "proxycheck-api\$FileName")) {
    $candidate = Join-Path $Root $rel
    if (Test-Path -LiteralPath $candidate) {
      return $candidate
    }
  }
  return $null
}

function Test-PpmPythonProcess {
  param($ProcInfo)
  if ($null -eq $ProcInfo) { return $false }
  $name = [string]$ProcInfo.Name
  return ($name -imatch '^python(\d+(\.\d+)*)?\.exe$' -or $name -ieq 'ProxyPoolManager.exe')
}

function Test-PpmProjectWebProcess {
  param(
    $ProcInfo,
    [string]$Root
  )
  if (-not (Test-PpmPythonProcess -ProcInfo $ProcInfo)) {
    return $false
  }
  $rootNorm = (Normalize-PpmPath $Root).TrimEnd('\')
  $exeNorm = Normalize-PpmPath ([string]$ProcInfo.ExecutablePath)
  $cmd = Normalize-PpmPath ([string]$ProcInfo.CommandLine)
  if ([string]$ProcInfo.Name -ieq 'ProxyPoolManager.exe') {
    $expectedExe = "$rootNorm\ProxyPoolManager.exe"
    if ($exeNorm -and $exeNorm.Equals($expectedExe, [System.StringComparison]::OrdinalIgnoreCase)) {
      return $true
    }
    if ($cmd.IndexOf($expectedExe, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
      return $true
    }
    return $false
  }
  $mainPyNorm = "$rootNorm\main.py"
  if ($cmd.IndexOf($mainPyNorm, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
    return $true
  }
  if ($cmd -imatch '(^|[\s"\\/])main\.py([\s"]|$)' -or $cmd -imatch '\bmain:app\b') {
    return $true
  }
  return $false
}

function Get-PpmListeningPids {
  param([int]$Port)
  $pids = @()
  try {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($conn in $conns) {
      $procId = [int]$conn.OwningProcess
      if ($procId -gt 0 -and $pids -notcontains $procId) {
        $pids += $procId
      }
    }
  } catch {}
  return $pids
}

function Get-PpmProjectWebPids {
  param(
    [string]$Root,
    [int]$Port
  )
  $rootNorm = (Normalize-PpmPath $Root).TrimEnd('\')
  $mainPyNorm = "$rootNorm\main.py"
  $found = @()

  $filePid = Read-PpmPidFile -Root $Root
  if ($filePid) {
    $info = Get-PpmProcessInfo -ProcessId $filePid
    if (Test-PpmProjectWebProcess -ProcInfo $info -Root $Root) {
      $found += [int]$filePid
    }
  }

  try {
    $pyProcs = Get-CimInstance Win32_Process -Filter "name like 'python%.exe' or name = 'ProxyPoolManager.exe'" -ErrorAction SilentlyContinue
    foreach ($proc in $pyProcs) {
      if (Test-PpmProjectWebProcess -ProcInfo $proc -Root $Root) {
        $procId = [int]$proc.ProcessId
        if ($procId -gt 0 -and $found -notcontains $procId) {
          $found += $procId
        }
      }
    }
  } catch {}

  foreach ($listenerPid in (Get-PpmListeningPids -Port $Port)) {
    if ($found -contains $listenerPid) { continue }
    $info = Get-PpmProcessInfo -ProcessId $listenerPid
    if (Test-PpmProjectWebProcess -ProcInfo $info -Root $Root) {
      $found += $listenerPid
    }
  }

  # Include direct Python children/parents (e.g. .venv launcher stub <-> real python.exe)
  # without pulling in sing-box.exe or pool-router.exe.
  $expanded = @($found)
  foreach ($procId in $found) {
    try {
      $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $procId" -ErrorAction SilentlyContinue
      foreach ($child in $children) {
        if (Test-PpmPythonProcess -ProcInfo $child) {
          $cid = [int]$child.ProcessId
          if ($cid -gt 0 -and $expanded -notcontains $cid) {
            $expanded += $cid
          }
        }
      }
      $selfInfo = Get-PpmProcessInfo -ProcessId $procId
      if ($selfInfo -and $selfInfo.ParentProcessId) {
        $parentInfo = Get-PpmProcessInfo -ProcessId ([int]$selfInfo.ParentProcessId)
        if (Test-PpmProjectWebProcess -ProcInfo $parentInfo -Root $Root) {
          $parentId = [int]$parentInfo.ProcessId
          if ($parentId -gt 0 -and $expanded -notcontains $parentId) {
            $expanded += $parentId
          }
        }
      }
    } catch {}
  }

  return $expanded
}

function Get-PpmManagedProcesses {
  param(
    [string]$ImageName,
    [string]$ConfigSubstring
  )
  $targetNorm = Normalize-PpmPath $ConfigSubstring
  $matches = @()
  try {
    $escapedName = $ImageName.Replace("'", "''")
    $procs = Get-CimInstance Win32_Process -Filter "name = '$escapedName'" -ErrorAction SilentlyContinue
    foreach ($proc in $procs) {
      $cmd = Normalize-PpmPath ([string]$proc.CommandLine)
      if ($cmd.IndexOf($targetNorm, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
        $matches += $proc
      }
    }
  } catch {}
  return $matches
}

function Stop-PpmPidList {
  param(
    [int[]]$ProcessIds,
    [int]$WaitSeconds = 5
  )
  $stopped = @()
  foreach ($procId in $ProcessIds) {
    if ($procId -le 0) { continue }
    $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if (-not $proc) { continue }
    try {
      Stop-Process -Id $procId -Force -ErrorAction Stop
      $stopped += $procId
    } catch {
      # Process may have already exited as part of a parent/child exit.
      if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
        throw
      }
    }
  }
  if ($stopped.Count -gt 0) {
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
      $alive = $false
      foreach ($procId in $stopped) {
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
          $alive = $true
          break
        }
      }
      if (-not $alive) { break }
      Start-Sleep -Milliseconds 150
    }
  }
  return $stopped
}

function Test-PpmPythonCanImportRuntime {
  param([string]$PythonPath)
  $prevPref = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try {
    & $PythonPath -c "import fastapi, uvicorn" 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  } finally {
    $ErrorActionPreference = $prevPref
  }
}

function Test-PpmPythonRunnable {
  param([string]$PythonPath)
  $prevPref = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try {
    & $PythonPath -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  } finally {
    $ErrorActionPreference = $prevPref
  }
}

function Resolve-PpmPython {
  param([string]$Root)
  $candidates = @()
  $venvPython = Join-Path $Root ".venv\Scripts\python.exe"
  if (Test-Path -LiteralPath $venvPython) {
    $candidates += $venvPython
  }

  foreach ($cmdName in @("python", "python3")) {
    try {
      $found = Get-Command $cmdName -All -CommandType Application -ErrorAction SilentlyContinue
      foreach ($item in $found) {
        $src = [string]$item.Source
        if (-not $src) { continue }
        if ($src -imatch '\\WindowsApps\\python(\d+(\.\d+)*)?\.exe$') { continue }
        if ($candidates -notcontains $src) {
          $candidates += $src
        }
      }
    } catch {}
  }

  $pyLauncher = Get-Command "py" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($pyLauncher) {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
      $resolvedPy = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
      if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolvedPy)) {
        $resolvedPy = $resolvedPy.Trim()
        if ((Test-Path -LiteralPath $resolvedPy) -and ($candidates -notcontains $resolvedPy)) {
          $candidates += $resolvedPy
        }
      }
    } catch {} finally {
      $ErrorActionPreference = $prevPref
    }
  }

  $localBinPy = Join-Path $env:LocalAppData "Python\bin\python.exe"
  if ((Test-Path -LiteralPath $localBinPy) -and ($candidates -notcontains $localBinPy)) {
    $candidates += $localBinPy
  }

  $firstRunnable = $null
  foreach ($candidate in $candidates) {
    if (-not (Test-Path -LiteralPath $candidate)) { continue }
    if (-not (Test-PpmPythonRunnable -PythonPath $candidate)) { continue }
    if ($null -eq $firstRunnable) {
      $firstRunnable = $candidate
    }
    if (Test-PpmPythonCanImportRuntime -PythonPath $candidate) {
      return $candidate
    }
  }

  if ($firstRunnable) {
    throw "Python found at '$firstRunnable', but required dependencies (fastapi, uvicorn) are missing. Run .\scripts\install-windows.ps1 or pip install -r requirements.txt."
  }
  throw "No working Python installation found (skipped WindowsApps store stub). Install Python 3.12+ or run .\scripts\install-windows.ps1."
}

function Invoke-PpmHttpGet {
  param(
    [string]$Url,
    [int]$TimeoutSec = 5
  )
  $timeoutMs = [Math]::Max(500, $TimeoutSec * 1000)
  $req = [System.Net.HttpWebRequest]::Create($Url)
  $req.Method = "GET"
  $req.Timeout = $timeoutMs
  $req.ReadWriteTimeout = $timeoutMs
  $req.Proxy = $null
  try {
    $resp = $req.GetResponse()
    try {
      $reader = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
      $body = $reader.ReadToEnd()
      $reader.Dispose()
      return @{
        Reachable = $true
        StatusCode = [int]$resp.StatusCode
        Content = [string]$body
        Error = $null
      }
    } finally {
      $resp.Close()
    }
  } catch [System.Net.WebException] {
    $statusCode = $null
    if ($_.Exception.Response) {
      try {
        $statusCode = [int]$_.Exception.Response.StatusCode
      } catch {}
      try { $_.Exception.Response.Close() } catch {}
    }
    if ($null -ne $statusCode) {
      return @{
        Reachable = $true
        StatusCode = $statusCode
        Content = ""
        Error = $_.Exception.Message
      }
    }
    return @{
      Reachable = $false
      StatusCode = $null
      Content = ""
      Error = $_.Exception.Message
    }
  } catch {
    return @{
      Reachable = $false
      StatusCode = $null
      Content = ""
      Error = $_.Exception.Message
    }
  }
}

function Test-PpmHasProp {
  param(
    $Obj,
    [string]$Name
  )
  if ($null -eq $Obj) { return $false }
  return ($null -ne $Obj.PSObject.Properties[$Name])
}

function Test-PpmTcpOpen {
  param(
    [string]$ProbeHost,
    [int]$Port,
    [int]$TimeoutMs = 200
  )
  $target = $ProbeHost.Trim('[', ']')
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $iar = $client.BeginConnect($target, $Port, $null, $null)
    if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
      return $false
    }
    $client.EndConnect($iar)
    return $true
  } catch {
    return $false
  } finally {
    $client.Close()
  }
}

function Probe-PpmWebService {
  param(
    [string]$ProbeHost,
    [int]$Port,
    [int]$TimeoutSec = 5
  )
  $baseUrl = "http://$ProbeHost`:$Port"
  $statusResp = Invoke-PpmHttpGet -Url "$baseUrl/api/status" -TimeoutSec $TimeoutSec
  if ($statusResp.Reachable -and $statusResp.StatusCode -eq 200) {
    try {
      $parsed = $statusResp.Content | ConvertFrom-Json
      if (Test-PpmHasProp -Obj $parsed -Name "expected_ports") {
        return @{
          Ready = $true
          AuthProtected = $false
          StatusCode = 200
          Body = $statusResp.Content
        }
      }
    } catch {}
    return @{
      Ready = $false
      AuthProtected = $false
      StatusCode = 200
      Body = $statusResp.Content
      IsForeign = $true
    }
  }
  if ($statusResp.Reachable -and $statusResp.StatusCode -eq 401) {
    $authResp = Invoke-PpmHttpGet -Url "$baseUrl/api/auth/status" -TimeoutSec $TimeoutSec
    if ($authResp.Reachable -and $authResp.StatusCode -eq 200) {
      try {
        $authJson = $authResp.Content | ConvertFrom-Json
        if (Test-PpmHasProp -Obj $authJson -Name "enabled") {
          return @{
            Ready = $true
            AuthProtected = $true
            StatusCode = 401
            Body = $authResp.Content
          }
        }
      } catch {}
    }
  }
  return @{
    Ready = $false
    AuthProtected = $false
    StatusCode = $statusResp.StatusCode
    Body = $statusResp.Content
    Error = $statusResp.Error
  }
}

function Get-PpmLogTail {
  param(
    [string]$Path,
    [int]$Lines = 30
  )
  if (-not (Test-Path -LiteralPath $Path)) { return "" }
  try {
    $tail = Get-Content -LiteralPath $Path -Tail $Lines -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($tail) {
      return ($tail -join [Environment]::NewLine).Trim()
    }
  } catch {}
  return ""
}

function Test-PpmLaunchedByExplorerDoubleClick {
  if ($env:PPM_BAT_INVOKER -ne "1") { return $false }
  if ($env:PPM_NO_PAUSE -eq "1") { return $false }
  try {
    $selfInfo = Get-PpmProcessInfo -ProcessId $PID
    if (-not $selfInfo -or -not $selfInfo.ParentProcessId) { return $false }
    $cmdInfo = Get-PpmProcessInfo -ProcessId ([int]$selfInfo.ParentProcessId)
    if (-not $cmdInfo) { return $false }
    if ($cmdInfo.Name -ine "cmd.exe") { return $false }
    if ([string]$cmdInfo.CommandLine -notmatch '(?i)(^|\s)/c(\s|$)') { return $false }
    if (-not $cmdInfo.ParentProcessId) { return $false }
    $grandInfo = Get-PpmProcessInfo -ProcessId ([int]$cmdInfo.ParentProcessId)
    if (-not $grandInfo) { return $false }
    return ($grandInfo.Name -ieq "explorer.exe")
  } catch {
    return $false
  }
}

function Wait-PpmIfExplorerDoubleClick {
  if (Test-PpmLaunchedByExplorerDoubleClick) {
    Write-Output ""
    Write-Host "按任意键关闭窗口..." -NoNewline
    try {
      [void][System.Console]::ReadKey($true)
    } catch {
      Read-Host | Out-Null
    }
    Write-Output ""
  }
}
