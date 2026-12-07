<#
.SYNOPSIS
  Headless stop for local Chronicum (API :8010 + Web :3000).
#>
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
$logsDir = Join-Path $Root "logs"
$pidFile = Join-Path $logsDir "local.pids"
$apiPort = if ($env:CHRONICUM_API_PORT) { [int]$env:CHRONICUM_API_PORT } else { 8010 }
$webPort = 3000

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
    try { Stop-Process -Id $killPid -Force -ErrorAction SilentlyContinue } catch {}
}

$deadline = (Get-Date).AddSeconds(6)
while ((Get-Date) -lt $deadline) {
    if ((Get-ListeningPids @($apiPort, $webPort)).Count -eq 0) { break }
    Start-Sleep -Milliseconds 150
}

if (Test-Path $pidFile) {
    try { Remove-Item $pidFile -Force -ErrorAction SilentlyContinue } catch {}
}

Write-Output "Chronicum local stopped (ports $apiPort/$webPort)"
