<#
.SYNOPSIS
    Gracefully stop CitiLap Bridge API/Worker processes belonging strictly to this repository.
    Never touches unrelated Python services (e.g. javis-os) or running CitiLap Desk windows.
#>
param(
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$BridgeDir = Join-Path $RepoRoot "bridge"
$PidFile = Join-Path $RepoRoot "data\logs\minipc_pids.json"
$Stopped = New-Object System.Collections.Generic.HashSet[int]

function Stop-PidSafe {
    param([int]$ProcId, [string]$Reason)
    if ($ProcId -le 0 -or $ProcId -eq $PID -or $Stopped.Contains($ProcId)) {
        return
    }
    $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
    if ($null -eq $p) {
        return
    }
    if (-not $Quiet) {
        Write-Host "  Stopping PID $ProcId ($($p.ProcessName)) [$Reason]" -ForegroundColor DarkYellow
    }
    Stop-Process -Id $ProcId -Force -ErrorAction SilentlyContinue
    [void]$Stopped.Add($ProcId)
}

if (Test-Path $PidFile) {
    try {
        $meta = Get-Content -LiteralPath $PidFile -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($prop in @("api_pid", "worker_pid", "api_wrapper_pid", "worker_wrapper_pid")) {
            if ($meta.PSObject.Properties[$prop] -and $meta.$prop) {
                Stop-PidSafe -ProcId ([int]$meta.$prop) -Reason "pidfile:$prop"
            }
        }
    } catch {
        if (-not $Quiet) {
            Write-Warning "Could not parse $PidFile : $_"
        }
    }
}

$RepoNorm = $RepoRoot.ToLowerInvariant()
$Candidates = Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -in @("python.exe", "pythonw.exe", "uv.exe")) -and
    $_.CommandLine -and
    ($_.CommandLine -match "app\.cli\s+(serve|worker)\b")
}
foreach ($proc in $Candidates) {
    $cmdLow = $proc.CommandLine.ToLowerInvariant()
    $belongsToRepo = $cmdLow.Contains($RepoNorm) -or $cmdLow.Contains("citilap-auto")
    if (-not $belongsToRepo -and $proc.ParentProcessId) {
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($proc.ParentProcessId)" -ErrorAction SilentlyContinue
        if ($parent -and $parent.CommandLine) {
            $pLow = $parent.CommandLine.ToLowerInvariant()
            if ($pLow.Contains($RepoNorm) -or $pLow.Contains("citilap-auto")) {
                $belongsToRepo = $true
            }
        }
    }
    if (-not $belongsToRepo -and $proc.ExecutablePath) {
        $exeLow = $proc.ExecutablePath.ToLowerInvariant()
        if ($exeLow.Contains($RepoNorm) -or $exeLow.Contains("citilap-auto")) {
            $belongsToRepo = $true
        }
    }
    if ($belongsToRepo) {
        Stop-PidSafe -ProcId ([int]$proc.ProcessId) -Reason "cmdline"
    }
}

# Also catch a direct child python spawned from uv/venv shim listening on 8080 inside app.cli serve
$Port8080 = Get-NetTCPConnection -State Listen -LocalPort 8080 -ErrorAction SilentlyContinue
foreach ($conn in $Port8080) {
    $owner = [int]$conn.OwningProcess
    $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId=$owner" -ErrorAction SilentlyContinue
    if ($procInfo -and $procInfo.CommandLine -match "app\.cli\s+serve\b") {
        Stop-PidSafe -ProcId $owner -Reason "port8080-listener"
    }
}

if (Test-Path $PidFile) {
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
}

if (-not $Quiet) {
    Write-Host "Stopped $($Stopped.Count) CitiLap Bridge process(es)." -ForegroundColor Green
}
