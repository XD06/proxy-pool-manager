$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "_common.ps1")

$Root = Get-PpmRoot
Set-Location $Root

$Ok = 0
$Warn = 0
$Fail = 0

function Pass($Message) {
  $script:Ok += 1
  Write-Output "[OK]   $Message"
}

function Warn($Message) {
  $script:Warn += 1
  Write-Output "[WARN] $Message"
}

function Fail($Message) {
  $script:Fail += 1
  Write-Output "[FAIL] $Message"
}

Write-Output "=== Proxy Pool Manager doctor (Windows) ==="
Write-Output "root: $Root"

$standaloneExe = Get-PpmStandaloneExePath -Root $Root
if (Test-Path -LiteralPath $standaloneExe) {
  Pass "standalone runtime: $standaloneExe"
} else {
  try {
    $resolvedPy = Resolve-PpmPython -Root $Root
    Pass "python runtime: $resolvedPy"
  } catch {
    Fail $_.Exception.Message
  }
  if (Test-Path -LiteralPath ".venv\Scripts\python.exe") {
    Pass "venv python: .venv\Scripts\python.exe"
  } else {
    Warn "venv python not found; run .\scripts\install-windows.ps1"
  }
  if (Test-Path -LiteralPath "requirements.txt") {
    Pass "requirements.txt exists"
  } else {
    Fail "requirements.txt missing"
  }
}

if (Test-Path -LiteralPath "config\app.json") {
  Pass "config\app.json exists"
} else {
  Warn "config\app.json missing; run .\scripts\install-windows.ps1"
}

$cfg = Read-PpmAppConfig -Root $Root
$settings = Resolve-PpmEffectiveSettings -Root $Root
$Port = [int]$settings.Port
$HostValue = $settings.Host
$ProbeHost = $settings.ProbeHost
$ProxyListenHost = $settings.ProxyListenHost
$ClashApiAddr = [string](Get-PpmConfigProp -Config $cfg -Name "clash_api_addr")
if (-not $ClashApiAddr) { $ClashApiAddr = "127.0.0.1:9090" }
$ProfileVal = [string](Get-PpmConfigProp -Config $cfg -Name "performance_profile")
if (-not $ProfileVal) { $ProfileVal = "normal" }
Write-Output "config: host=$HostValue port=$Port proxy_listen_host=$ProxyListenHost clash_api_addr=$ClashApiAddr profile=$ProfileVal"

if (Test-Path -LiteralPath "bin\sing-box.exe") {
  Pass "sing-box executable: bin\sing-box.exe"
  try {
    & "bin\sing-box.exe" version | Select-Object -First 1
  } catch {
    Warn "sing-box version failed: $($_.Exception.Message)"
  }
} else {
  Warn "bin\sing-box.exe missing"
}

$routerBin = Find-PpmProjectBinary -Root $Root -FileName "pool-router.exe"
if ($routerBin) {
  Pass "pool-router executable: $routerBin"
} else {
  Warn "pool-router.exe missing (node pools & local port telemetry unavailable)"
}

$proxyCheckBin = Find-PpmProjectBinary -Root $Root -FileName "proxycheck.exe"
if ($proxyCheckBin) {
  Pass "proxycheck executable: $proxyCheckBin"
} else {
  Warn "proxycheck.exe missing (AI connectivity check unavailable)"
}

$pidFromFile = Read-PpmPidFile -Root $Root
if ($pidFromFile) {
  if (Get-Process -Id $pidFromFile -ErrorAction SilentlyContinue) {
    Pass "web pid file running: $pidFromFile"
  } else {
    Warn "tmp\server.pid ($pidFromFile) exists but process is not running"
  }
} else {
  Warn "web service not running by tmp\server.pid"
}

$probe = Probe-PpmWebService -ProbeHost $ProbeHost -Port $Port -TimeoutSec 5
if ($probe.Ready) {
  if ($probe.AuthProtected) {
    Pass "web API reachable (authentication enabled): http://$ProbeHost`:$Port"
  } else {
    Pass "web API reachable: http://$ProbeHost`:$Port/api/status"
    try {
      $Status = $probe.Body | ConvertFrom-Json
      $Expected = @($Status.expected_ports)
      $Listening = @($Status.listening_ports)
      $Missing = $Expected | Where-Object { $Listening -notcontains $_ }
      Write-Output "status: running=$($Status.running) ready=$($Status.ready) listening=$($Listening.Count)/$($Expected.Count)"
      if ($Missing.Count -gt 0) {
        Write-Output "missing ports: $(([array]$Missing | Select-Object -First 20) -join ',')"
      }
    } catch {}
  }
} else {
  Warn "web API not reachable on http://$ProbeHost`:$Port"
}

$rootNorm = (Normalize-PpmPath $Root).TrimEnd('\')
$singBoxProcs = Get-PpmManagedProcesses -ImageName "sing-box.exe" -ConfigSubstring "$rootNorm\config\sing-box.json"
if ($singBoxProcs.Count -gt 0) {
  Pass "project sing-box process running (pid $(($singBoxProcs | ForEach-Object { $_.ProcessId }) -join ', '))"
} else {
  Warn "project sing-box process not running"
}

$routerProcs = Get-PpmManagedProcesses -ImageName "pool-router.exe" -ConfigSubstring "$rootNorm\config\pool-router.json"
if ($routerProcs.Count -gt 0) {
  Pass "project pool-router process running (pid $(($routerProcs | ForEach-Object { $_.ProcessId }) -join ', '))"
}

Write-Output "=== Summary: ok=$Ok warn=$Warn fail=$Fail ==="
Wait-PpmIfExplorerDoubleClick
if ($Fail -gt 0) {
  exit 1
}
