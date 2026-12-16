<#
.SYNOPSIS
  One command to bring a local Chronicum PC up to date (agent phrase: "aktualiziruy ...").

.PARAMETER What
  chronicum - app code: backup DB, fast-forward to origin/main, install changed deps, restart.
  skills    - Claude skills and rules from the Chronicum cloud (scripts/agent_sync.py).
  mcp       - check that Claude has the Chronicum cloud MCP; external MCP servers live on the
              server hub, so new ones appear without any local change.
  all       - everything above (default).

.PARAMETER DryRun
  Show what would happen, change nothing.

  Safe by design: never resets, never deletes, never touches .env. It stops and explains when
  the local copy has edits or has diverged from origin/main; that needs a person.
  Messages are ASCII on purpose: Windows PowerShell 5.1 misreads UTF-8 scripts without BOM.
#>
param(
    [string[]]$What = @("all"),
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
# "powershell -File ... -What skills,mcp" passes one string: split it here.
$What = @($What | ForEach-Object { $_ -split "[,\s]+" } | Where-Object { $_ } | ForEach-Object { $_.ToLower() })
$bad = @($What | Where-Object { $_ -notin @("all", "chronicum", "skills", "mcp") })
if ($bad) { Write-Host "unknown -What: $($bad -join ', ') (use all, chronicum, skills, mcp)"; exit 1 }
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$venvPython = Join-Path $Root ".venv\Scripts\python.exe"
$CloudMcp = "https://chronicum.neosamptech.uz/mcp"
$doAll = $What -contains "all"
$failed = $false

# Write-Host, not Write-Output: function output is the step's return value.
function Say([string]$Text) { Write-Host $Text }
function Step([string]$Text) { Write-Host ""; Write-Host "== $Text" }

function Invoke-Git {
    $out = & git @args 2>&1
    if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed: $out" }
    return $out
}

function Update-Chronicum {
    Step "Chronicum app"
    Invoke-Git fetch origin --quiet | Out-Null
    $branch = (Invoke-Git rev-parse --abbrev-ref HEAD).Trim()
    if ($branch -ne "main") { throw "local branch is '$branch', expected 'main'. Stopped." }
    $dirty = Invoke-Git status --porcelain --untracked-files=no
    if ($dirty) {
        Say "STOP: local edits in tracked files, update skipped:"
        $dirty | ForEach-Object { Say "  $_" }
        return $false
    }
    $old = (Invoke-Git rev-parse HEAD).Trim()
    $new = (Invoke-Git rev-parse origin/main).Trim()
    if ($old -eq $new) { Say "already up to date: $($old.Substring(0,7))"; return $true }
    & git merge-base --is-ancestor $old $new
    if ($LASTEXITCODE -ne 0) {
        Say "STOP: local main ($($old.Substring(0,7))) is not an ancestor of origin/main ($($new.Substring(0,7)))."
        Say "  History differs (local commits or rewritten history). Needs a person: back up, then decide."
        return $false
    }
    $changed = @(Invoke-Git diff --name-only $old $new)
    $count = (Invoke-Git rev-list --count "$old..$new").Trim()
    Say "update $($old.Substring(0,7)) -> $($new.Substring(0,7)) ($count commits, $($changed.Count) files)"
    Invoke-Git log --format="  %h %s" "$old..$new" | Select-Object -First 15 | ForEach-Object { Say $_ }
    $needPip = $changed -contains "backend/requirements.txt"
    $needMcp = [bool]($changed | Where-Object { $_ -like "mcp/pyproject.toml" -or $_ -like "mcp/setup.*" })
    $needNpm = [bool]($changed | Where-Object { $_ -in @("web/package.json", "web/package-lock.json") })
    $trayChanged = [bool]($changed | Where-Object { $_ -like "scripts/tray/*" })
    if ($DryRun) {
        Say "dry-run: would back up the DB, fast-forward, pip=$needPip mcp=$needMcp npm=$needNpm, restart"
        return $true
    }

    $db = Join-Path $Root "data\chronicum.db"
    if (Test-Path $db) {
        New-Item -ItemType Directory -Force -Path (Join-Path $Root "backups") | Out-Null
        $bak = Join-Path $Root ("backups\chronicum-before-update-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".db")
        & $venvPython -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" $db $bak
        if ($LASTEXITCODE -ne 0) { throw "DB backup failed, update not started" }
        Say "DB backup: $bak"
    }

    Invoke-Git merge --ff-only --quiet origin/main | Out-Null
    Say "code updated to $($new.Substring(0,7))"

    if ($needPip) {
        Say "installing Python deps ..."
        $req = Join-Path $Root "backend\requirements.txt"
        $pyMinor = [int](& $venvPython -c "import sys; print(sys.version_info[1])")
        if ($pyMinor -ge 13) {
            # rapidocr-onnxruntime has no wheels for Python 3.13+
            $tmp = Join-Path $env:TEMP "chronicum-requirements.txt"
            Get-Content $req | Where-Object { $_ -notmatch "^\s*rapidocr" } | Set-Content $tmp -Encoding ASCII
            $req = $tmp
        }
        & $venvPython -m pip install -q -r $req | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    }
    if ($needMcp) {
        Say "reinstalling local MCP package ..."
        & $venvPython -m pip install -q -e (Join-Path $Root "mcp") | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "pip install -e mcp failed" }
    }
    if ($needNpm) {
        Say "installing web deps ..."
        Push-Location (Join-Path $Root "web")
        try { & npm install --no-audit --no-fund --loglevel=error | Out-Host; if ($LASTEXITCODE -ne 0) { throw "npm install failed" } }
        finally { Pop-Location }
    }

    Say "restarting local Chronicum ..."
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "stop-local.ps1") | Out-Null
    $start = Join-Path $PSScriptRoot "start-local.ps1"
    if ($env:SSH_CONNECTION) {
        # Processes started inside an SSH session die when it closes: start detached via WMI.
        $cmd = "powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$start`""
        Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = $Root } | Out-Null
        $deadline = (Get-Date).AddSeconds(90); $ok = $false
        while ((Get-Date) -lt $deadline -and -not $ok) {
            Start-Sleep -Seconds 2
            try {
                $a = Invoke-WebRequest "http://127.0.0.1:18710/health" -UseBasicParsing -TimeoutSec 3
                $w = Invoke-WebRequest "http://127.0.0.1:13710/" -UseBasicParsing -TimeoutSec 8
                $ok = ($a.StatusCode -eq 200 -and $w.StatusCode -eq 200)
            } catch {}
        }
        if (-not $ok) { throw "Chronicum did not come back in 90s, see logs\launcher.log" }
        Say "OK: API http://127.0.0.1:18710/health, Web http://127.0.0.1:13710"
    } else {
        & powershell -NoProfile -ExecutionPolicy Bypass -File $start | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "start-local failed, see logs\" }
    }
    if ($trayChanged) { Say "note: tray source changed (scripts/tray). Rebuild ChronicumTray.exe when convenient." }
    return $true
}

function Update-Skills {
    Step "Claude skills and rules"
    $args2 = @((Join-Path $PSScriptRoot "agent_sync.py"))
    if ($DryRun) { $args2 += "--dry-run" }
    & $venvPython @args2 | Out-Host
    return ($LASTEXITCODE -eq 0)
}

function Test-Mcp {
    Step "MCP"
    Say "external MCP servers (context7, refero, 21st, ...) run on the server hub: new ones appear by themselves."
    $cfg = Join-Path $env:USERPROFILE ".claude.json"
    $hasCloud = (Test-Path $cfg) -and ((Get-Content $cfg -Raw) -match [regex]::Escape($CloudMcp))
    if ($hasCloud) { Say "Claude Code: Chronicum cloud MCP is configured." }
    else {
        Say "Claude Code: Chronicum cloud MCP is NOT configured. Add it once (sign-in via /mcp, no key in files):"
        Say "  claude mcp add --scope user --transport http chronicum-cloud $CloudMcp"
    }
    try {
        Invoke-WebRequest $CloudMcp -UseBasicParsing -TimeoutSec 10 | Out-Null
        Say "cloud MCP reachable"
    } catch {
        $code = $_.Exception.Response.StatusCode.value__
        if ($code -in @(401, 405, 406)) { Say "cloud MCP reachable (HTTP $code, sign-in required: normal)" }
        else { Say "WARN: cloud MCP not reachable: $($_.Exception.Message)"; return $false }
    }
    return $true
}

try {
    if ($doAll -or $What -contains "chronicum") { if (-not (Update-Chronicum)) { $failed = $true } }
    if ($doAll -or $What -contains "skills") { if (-not (Update-Skills)) { $failed = $true } }
    if ($doAll -or $What -contains "mcp") { if (-not (Test-Mcp)) { $failed = $true } }
} catch {
    Say "ERROR: $($_.Exception.Message)"
    exit 1
}
Write-Output ""
if ($failed) { Write-Output "DONE WITH WARNINGS (see STOP/WARN above)"; exit 2 }
Write-Output "DONE"
exit 0
