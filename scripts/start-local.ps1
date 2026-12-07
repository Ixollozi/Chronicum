<#
.SYNOPSIS
  Fast, headless local launcher for Chronicum lite.
  Default ports are uncommon (API :18710 + Web :13710) so other agents can keep
  :3000/:8000/:8010. Override via CHRONICUM_API_PORT / CHRONICUM_WEB_PORT in .env.
  Stops existing Chronicum listeners on those ports, restarts them hidden with
  logs under logs/, updates logs\local.pids, and verifies HTTP 200.

.PARAMETER Quick
  Tray-oriented mode: if already healthy, exit 0 immediately; faster health polls;
  skip LAN reachability check.
#>
param(
    [switch]$Quick
)
$ErrorActionPreference = "Stop"
$sw = [System.Diagnostics.Stopwatch]::StartNew()
if ($env:CHRONICUM_TRAY_QUICK -in @("1", "true", "TRUE", "yes", "YES")) {
    $Quick = $true
}

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$venvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    throw "Missing .venv at $venvPython. Run: .\scripts\setup-local.ps1"
}

New-Item -ItemType Directory -Force -Path (Join-Path $Root "data\files"), (Join-Path $Root "logs") | Out-Null

# Load .env and lite defaults into Process environment (never prints secrets)
$envScript = Join-Path $PSScriptRoot "load-env.ps1"
if (Test-Path $envScript) {
    . $envScript | Out-Null
}

# Rare defaults — avoid colliding with typical agent/dev servers on 3000/8000/8010
$apiPort = if ($env:CHRONICUM_API_PORT) { [int]$env:CHRONICUM_API_PORT } else { 18710 }
$webPort = if ($env:CHRONICUM_WEB_PORT) { [int]$env:CHRONICUM_WEB_PORT } else { 13710 }
$env:CHRONICUM_LITE = "true"
$env:PYTHONUNBUFFERED = "1"
$env:CHRONICUM_API_PORT = "$apiPort"
$env:CHRONICUM_WEB_PORT = "$webPort"
if (-not $env:NEXT_PUBLIC_API_URL -or $env:NEXT_PUBLIC_API_URL -match ":(8000|8010)(/|$)") {
    $env:NEXT_PUBLIC_API_URL = "http://127.0.0.1:$apiPort"
}
if (-not $env:CHRONICUM_API_URL -or $env:CHRONICUM_API_URL -match ":(8000|8010)(/|$)") {
    $env:CHRONICUM_API_URL = "http://127.0.0.1:$apiPort"
}

# Bind to 0.0.0.0 when LAN/non-loopback URLs are configured (so LAN/nip.io OAuth callbacks reach :8010/:3000)
# or when explicitly set via CHRONICUM_BIND_HOST; otherwise stay on 127.0.0.1.
$bindHost = if ($env:CHRONICUM_BIND_HOST) { $env:CHRONICUM_BIND_HOST.Trim() } else { "" }
if (-not $bindHost) {
    $hasNonLoopback = $false
    foreach ($u in @($env:NEXT_PUBLIC_API_URL, $env:WEB_ORIGIN, $env:GOOGLE_REDIRECT_URI)) {
        if (-not $u) { continue }
        try {
            $h = ([Uri]$u).Host
            if ($h -and $h -notin @("127.0.0.1", "localhost", "::1")) {
                $hasNonLoopback = $true
                break
            }
        } catch {}
    }
    $bindHost = if ($hasNonLoopback) { "0.0.0.0" } else { "127.0.0.1" }
}

$logsDir = Join-Path $Root "logs"
$pidFile = Join-Path $logsDir "local.pids"
$launcherLog = Join-Path $logsDir "launcher.log"

function Write-LauncherLog([string]$Message) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $launcherLog -Value "[$ts] $Message" -Encoding UTF8
}

function Get-ListeningPids([int[]]$Ports) {
    $result = New-Object System.Collections.Generic.HashSet[int]
    foreach ($p in $Ports) {
        $conns = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) { [void]$result.Add([int]$c.OwningProcess) }
        }
    }
    return @($result)
}

function Stop-ChronicumProcesses {
    $toKill = New-Object System.Collections.Generic.HashSet[int]

    # 1. PIDs from logs\local.pids (only if still alive and look like python/node/cmd/npm)
    if (Test-Path $pidFile) {
        Get-Content $pidFile -ErrorAction SilentlyContinue | ForEach-Object {
            $raw = $_.Trim()
            if ($raw -match '^\d+$') {
                $pidVal = [int]$raw
                $p = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
                if ($p -and $p.ProcessName -in @("python", "pythonw", "node", "cmd", "npm")) {
                    [void]$toKill.Add($pidVal)
                }
            }
        }
    }

    # 2. Any processes listening on API or Web ports (+ parent node/cmd if part of Chronicum)
    foreach ($lpid in (Get-ListeningPids @($apiPort, $webPort))) {
        [void]$toKill.Add($lpid)
        $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $lpid" -ErrorAction SilentlyContinue
        if ($cim -and $cim.ParentProcessId -gt 0) {
            $parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($cim.ParentProcessId)" -ErrorAction SilentlyContinue
            if ($parent -and $parent.CommandLine -and ($parent.CommandLine -like "*Chronicum*")) {
                [void]$toKill.Add([int]$parent.ProcessId)
            }
        }
    }

    foreach ($killPid in $toKill) {
        try {
            Stop-Process -Id $killPid -Force -ErrorAction SilentlyContinue
        } catch {}
    }

    # Wait briefly until both ports are released so logs and sockets are free
    $deadline = (Get-Date).AddSeconds(6)
    while ((Get-Date) -lt $deadline) {
        $busy = Get-ListeningPids @($apiPort, $webPort)
        if ($busy.Count -eq 0) { break }
        Start-Sleep -Milliseconds 150
    }
}

function Test-ChronicumHealthy {
    param([int]$ApiTimeoutSec = 1, [int]$WebTimeoutSec = 1)
    $apiOk = $false
    $webOk = $false
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$apiPort/health" -UseBasicParsing -TimeoutSec $ApiTimeoutSec -ErrorAction Stop
        $apiOk = ([int]$r.StatusCode -eq 200)
    } catch {}
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$webPort/" -UseBasicParsing -TimeoutSec $WebTimeoutSec -ErrorAction Stop
        $webOk = ([int]$r.StatusCode -eq 200)
    } catch {}
    return ($apiOk -and $webOk)
}

# Fast path for tray / repeated launches: do not kill a healthy stack
if ($Quick -and (Test-ChronicumHealthy -ApiTimeoutSec 1 -WebTimeoutSec 1)) {
    $sw.Stop()
    $elapsed = [math]::Round($sw.Elapsed.TotalSeconds, 2)
    $msg = "OK (already running) in ${elapsed}s | API http://127.0.0.1:$apiPort/health | Web http://127.0.0.1:$webPort"
    Write-LauncherLog $msg
    Write-Output $msg
    exit 0
}

Stop-ChronicumProcesses

# Resolve system node.exe directly to avoid spawning cmd.exe / console flash
$nodeExe = "C:\Program Files\nodejs\node.exe"
if (-not (Test-Path $nodeExe)) {
    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    if (-not $nodeCmd) { throw "node.exe not found" }
    $nodeExe = $nodeCmd.Source
}
$nextBin = Join-Path $Root "web\node_modules\next\dist\bin\next"

$apiOut = Join-Path $logsDir "api.out.log"
$apiErr = Join-Path $logsDir "api.err.log"
$webOut = Join-Path $logsDir "web.out.log"
$webErr = Join-Path $logsDir "web.err.log"

$apiProc = Start-Process -FilePath $venvPython `
    -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", $bindHost, "--port", "$apiPort") `
    -WorkingDirectory (Join-Path $Root "backend") `
    -RedirectStandardOutput $apiOut `
    -RedirectStandardError $apiErr `
    -WindowStyle Hidden `
    -PassThru

if (Test-Path $nextBin) {
    $webProc = Start-Process -FilePath $nodeExe `
        -ArgumentList @($nextBin, "dev", "-H", $bindHost, "-p", "$webPort") `
        -WorkingDirectory (Join-Path $Root "web") `
        -RedirectStandardOutput $webOut `
        -RedirectStandardError $webErr `
        -WindowStyle Hidden `
        -PassThru
} else {
    $npmCmd = (Get-Command npm.cmd -ErrorAction Stop).Source
    $webProc = Start-Process -FilePath $npmCmd `
        -ArgumentList @("run", "dev", "--", "-H", $bindHost, "-p", "$webPort") `
        -WorkingDirectory (Join-Path $Root "web") `
        -RedirectStandardOutput $webOut `
        -RedirectStandardError $webErr `
        -WindowStyle Hidden `
        -PassThru
}

# Poll both endpoints until HTTP 200
$apiUrl = "http://127.0.0.1:$apiPort/health"
$webUrl = "http://127.0.0.1:$webPort"
$apiStatus = 0
$webStatus = 0
$probeTimeout = if ($Quick) { 1 } else { 3 }
$webProbeTimeout = if ($Quick) { 2 } else { 8 }
$deadline = (Get-Date).AddSeconds($(if ($Quick) { 45 } else { 60 }))
$pollMs = if ($Quick) { 150 } else { 300 }

while ((Get-Date) -lt $deadline) {
    if ($apiStatus -ne 200) {
        try {
            $r = Invoke-WebRequest -Uri $apiUrl -UseBasicParsing -TimeoutSec $probeTimeout -ErrorAction Stop
            $apiStatus = [int]$r.StatusCode
        } catch {}
    }
    if ($webStatus -ne 200) {
        try {
            $r = Invoke-WebRequest -Uri $webUrl -UseBasicParsing -TimeoutSec $webProbeTimeout -ErrorAction Stop
            $webStatus = [int]$r.StatusCode
        } catch {}
    }
    if ($apiStatus -eq 200 -and $webStatus -eq 200) { break }
    Start-Sleep -Milliseconds $pollMs
}

# Persist parent + actual listener PIDs to logs\local.pids
$allPids = New-Object System.Collections.Generic.List[int]
foreach ($p in @($apiProc.Id, $webProc.Id) + (Get-ListeningPids @($apiPort, $webPort))) {
    if ($p -gt 0 -and -not $allPids.Contains([int]$p)) {
        $allPids.Add([int]$p)
    }
}
$allPids | Set-Content -Path $pidFile -Encoding ASCII

$sw.Stop()
$elapsed = [math]::Round($sw.Elapsed.TotalSeconds, 2)

if ($apiStatus -eq 200 -and $webStatus -eq 200) {
    $lanNote = ""
    if (-not $Quick -and $bindHost -eq "0.0.0.0") {
        $lanApiHost = $null
        foreach ($u in @($env:GOOGLE_REDIRECT_URI, $env:NEXT_PUBLIC_API_URL)) {
            if (-not $u) { continue }
            try {
                $uri = [Uri]$u
                if ($uri.Host -and $uri.Host -notin @("127.0.0.1", "localhost", "::1")) {
                    $lanApiHost = "$($uri.Scheme)://$($uri.Host):$apiPort/health"
                    break
                }
            } catch {}
        }
        if ($lanApiHost) {
            try {
                $lr = Invoke-WebRequest -Uri $lanApiHost -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
                $lanNote = " | LAN $lanApiHost (HTTP $([int]$lr.StatusCode))"
            } catch {
                $lanNote = " | WARN: $lanApiHost unreachable (check LAN IP / nip.io DNS / firewall)"
            }
        }
    }
    $msg = "OK in ${elapsed}s | Bind $bindHost | API $apiUrl (HTTP $apiStatus)$lanNote | Web $webUrl (HTTP $webStatus) | PIDs: $($allPids -join ',')"
    Write-LauncherLog $msg
    Write-Output $msg
    exit 0
} else {
    $msg = "FAILED after ${elapsed}s | API $apiUrl (HTTP $apiStatus) | Web $webUrl (HTTP $webStatus) | Check $logsDir"
    Write-LauncherLog $msg
    Write-Error $msg
    exit 1
}
