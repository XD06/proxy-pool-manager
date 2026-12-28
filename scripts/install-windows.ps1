param(
  [string]$Version = "1.14.8",
  [string]$SingBoxZip = "",
  [ValidateSet("normal", "low", "ultra_low")]
  [string]$Profile = "normal",
  [switch]$SkipPythonDeps,
  [switch]$SkipSingBox,
  [switch]$AutoStart
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "_common.ps1")

$Root = Get-PpmRoot
Set-Location $Root
$exitCode = 0

function Get-WindowsSingBoxArch {
  try {
    $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
    if ($arch -eq "arm64") { return "arm64" }
    if ($arch -eq "x64") { return "amd64" }
  } catch {}
  $envArch = ([string]$env:PROCESSOR_ARCHITECTURE).ToLowerInvariant()
  if ($envArch -eq "arm64") { return "arm64" }
  return "amd64"
}

function Find-BasePythonForVenv {
  $candidates = @()
  foreach ($cmdName in @("python", "python3")) {
    try {
      foreach ($item in (Get-Command $cmdName -All -CommandType Application -ErrorAction SilentlyContinue)) {
        $src = [string]$item.Source
        if (-not $src -or $src -imatch '\\WindowsApps\\python(\d+(\.\d+)*)?\.exe$') { continue }
        if ($candidates -notcontains $src) { $candidates += $src }
      }
    } catch {}
  }
  $pyLauncher = Get-Command "py" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($pyLauncher) {
    $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try {
      $resolved = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
      if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolved)) {
        $resolved = $resolved.Trim()
        if ((Test-Path -LiteralPath $resolved) -and ($candidates -notcontains $resolved)) { $candidates += $resolved }
      }
    } catch {} finally { $ErrorActionPreference = $prev }
  }
  $localBin = Join-Path $env:LocalAppData "Python\bin\python.exe"
  if ((Test-Path -LiteralPath $localBin) -and ($candidates -notcontains $localBin)) { $candidates += $localBin }
  foreach ($cand in $candidates) {
    if (Test-PpmPythonRunnable -PythonPath $cand) { return $cand }
  }
  throw "No working Python 3.10+ found (Microsoft Store stub skipped). Install Python 3.12+ from python.org or use the standalone Windows release zip."
}

try {
  New-Item -ItemType Directory -Force -Path "bin", "config", "tmp" | Out-Null

  $projectConfig = Join-Path $Root "config\sing-box.json"
  $runningEngine = Get-PpmManagedProcesses -ImageName "sing-box.exe" -ConfigSubstring $projectConfig
  if ($runningEngine.Count -gt 0 -and -not $SkipSingBox) {
    $pids = ($runningEngine | ForEach-Object { $_.ProcessId }) -join ", "
    throw "Project sing-box is still running (pid: $pids). Stop it first: .\scripts\stop-service.ps1"
  }

  $standaloneExe = Get-PpmStandaloneExePath -Root $Root
  if (Test-Path -LiteralPath $standaloneExe) {
    Write-Output "Standalone binary detected ($standaloneExe); skipping Python virtual environment."
  } elseif (-not $SkipPythonDeps) {
    if (-not (Test-Path -LiteralPath ".venv\Scripts\python.exe")) {
      $basePy = Find-BasePythonForVenv
      Write-Output "Creating .venv using $basePy ..."
      & $basePy -m venv .venv
    }
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
  }

  $targetBinary = Join-Path $Root "bin\sing-box.exe"
  if ($SkipSingBox -and (Test-Path -LiteralPath $targetBinary)) {
    Write-Output "sing-box.exe already exists, skipping update (-SkipSingBox)."
  } elseif (-not $SingBoxZip -and (Test-Path -LiteralPath $targetBinary) -and -not $PSBoundParameters.ContainsKey("Version")) {
    Write-Output "sing-box.exe already exists at bin\sing-box.exe (pass -Version or -SingBoxZip to replace)."
  } else {
    $arch = Get-WindowsSingBoxArch
    $zipPath = $SingBoxZip
    if (-not $zipPath) {
      $downloadZip = Join-Path $Root "tmp\sing-box-$Version-windows-$arch.zip"
      if (-not (Test-Path -LiteralPath $downloadZip)) {
        $url = "https://github.com/SagerNet/sing-box/releases/download/v$Version/sing-box-$Version-windows-$arch.zip"
        Write-Output "Downloading $url ..."
        Invoke-WebRequest -Uri $url -OutFile $downloadZip
      }
      $zipPath = $downloadZip
    }

    if (-not (Test-Path -LiteralPath $zipPath)) {
      throw "sing-box zip not found: $zipPath"
    }

    $extractDir = Join-Path $Root "tmp\sing-box-$Version-windows-$arch"
    if (Test-Path -LiteralPath $extractDir) {
      Remove-Item -LiteralPath $extractDir -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $extractDir | Out-Null
    Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force

    $binary = Get-ChildItem -Path $extractDir -Recurse -Filter "sing-box.exe" | Select-Object -First 1
    if (-not $binary) {
      throw "sing-box.exe not found in $zipPath"
    }

    if (Test-Path -LiteralPath $targetBinary) {
      $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
      Copy-Item -LiteralPath $targetBinary -Destination (Join-Path $Root "bin\sing-box-backup-$stamp.exe") -Force
    }
    Copy-Item -LiteralPath $binary.FullName -Destination $targetBinary -Force
  }

  $appConfigPath = Join-Path $Root "config\app.json"
  if (-not (Test-Path -LiteralPath $appConfigPath)) {
    $templateName = if ($Profile -eq "ultra_low") { "app.lowspec.example.json" } else { "app.example.json" }
    $templatePath = Join-Path $Root "config\$templateName"
    if (Test-Path -LiteralPath $templatePath) {
      Copy-Item -LiteralPath $templatePath -Destination $appConfigPath -Force
    } else {
      @"
{
  "host": "127.0.0.1",
  "port": 9000,
  "proxy_listen_host": "127.0.0.1",
  "proxy_public_host": "",
  "clash_api_addr": "127.0.0.1:9090",
  "pool_router_control_addr": "127.0.0.1:9091",
  "domain_resolve_strategy": "ipv4_only",
  "performance_profile": "$Profile"
}
"@ | Set-Content -Path $appConfigPath -Encoding UTF8
    }
    Write-Output "Created default config\app.json (profile=$Profile)."
  }

  $hasGo = [bool](Get-Command go -ErrorAction SilentlyContinue)
  $goSrcDir = Join-Path $Root "proxycheck-api"

  foreach ($tool in @(
    @{ Name = "pool-router.exe"; Pkg = "./cmd/pool-router"; Desc = "node pools and per-port traffic monitoring" },
    @{ Name = "proxycheck.exe";  Pkg = "./cmd/proxycheck";  Desc = "local AI connectivity check" }
  )) {
    $existingBin = Find-PpmProjectBinary -Root $Root -FileName $tool.Name
    if ($existingBin) {
      Write-Output "$($tool.Name) already exists at $existingBin, skipping build."
    } elseif ($hasGo -and (Test-Path -LiteralPath (Join-Path $goSrcDir "go.mod"))) {
      $outBin = Join-Path $Root "bin\$($tool.Name)"
      Write-Output "Building $($tool.Name) into bin\..."
      Push-Location $goSrcDir
      try {
        $prevCgo = $env:CGO_ENABLED
        $env:CGO_ENABLED = "0"
        go build -trimpath -ldflags="-s -w" -o $outBin $tool.Pkg
        if ($LASTEXITCODE -ne 0) { throw "go build failed for $($tool.Name)" }
      } finally {
        if ($null -eq $prevCgo) { Remove-Item Env:CGO_ENABLED -ErrorAction SilentlyContinue } else { $env:CGO_ENABLED = $prevCgo }
        Pop-Location
      }
    } else {
      Write-Warning "Go is not installed and prebuilt $($tool.Name) was not found; $($tool.Desc) will be unavailable."
    }
  }

  if ($AutoStart) {
    & (Join-Path $PSScriptRoot "install-windows-task.ps1")
  }

  Write-Output ""
  Write-Output "Installed Proxy Pool Manager dependencies."
  if (Test-Path -LiteralPath $targetBinary) {
    & $targetBinary version | Select-Object -First 1
  }
  Write-Output "Start with: .\scripts\start-service.bat  (or .\scripts\start-service.ps1 -Open)"
} catch {
  $exitCode = 1
  Write-Error $_.Exception.Message -ErrorAction Continue
} finally {
  Wait-PpmIfExplorerDoubleClick
}

exit $exitCode
