<#
.SYNOPSIS
  Headless stop for local Chronicum (API/Web ports from .env, defaults 18710/13710).
  Also clears legacy listeners on 8010/3000 from older tray defaults.
#>
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
$logsDir = Join-Path $Root "logs"
$pidFile = Join-Path $logsDir "local.pids"

$envScript = Join-Path $PSScriptRoot "load-env.ps1"
if (Test-Path $envScript) {
    . $envScript | Out-Null
}

$apiPort = if ($env:CHRONICUM_API_PORT) { [int]$env:CHRONICUM_API_PORT } else { 18710 }
$webPort = if ($env:CHRONICUM_WEB_PORT) { [int]$env:CHRONICUM_WEB_PORT } else { 13710 }
# Include legacy ports so a port migration actually frees the old stack
$ports = @($apiPort, $webPort, 8010, 3000) | Select-Object -Unique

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

$toKill = New-Object System.Collections.Generic.HashSet[int]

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

foreach ($lpid in (Get-ListeningPids $ports)) {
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
    try { Stop-Process -Id $killPid -Force -ErrorAction SilentlyContinue } catch {}
}

$deadline = (Get-Date).AddSeconds(6)
while ((Get-Date) -lt $deadline) {
    if ((Get-ListeningPids $ports).Count -eq 0) { break }
    Start-Sleep -Milliseconds 150
}

if (Test-Path $pidFile) {
    try { Remove-Item $pidFile -Force -ErrorAction SilentlyContinue } catch {}
}

Write-Output "Chronicum local stopped (ports $apiPort/$webPort)"
