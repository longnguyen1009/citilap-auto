<#
.SYNOPSIS
    Start the split CitiLap Mini PC Server stack (PostgreSQL 16 + Redis 7 + api_only + worker_only).
.EXAMPLE
    .\infra\minipc\start_minipc_stack.ps1 -ApiHost 127.0.0.1 -ApiPort 8080
#>
param(
    [string]$ApiHost = "127.0.0.1",
    [int]$ApiPort = 8080,
    [float]$WorkerIntervalSeconds = 15,
    [int]$HealthTimeoutSeconds = 30
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$BridgeDir = Join-Path $RepoRoot "bridge"
$LogDir = Join-Path $RepoRoot "data\logs"
$PidFile = Join-Path $LogDir "minipc_pids.json"
$StopScript = Join-Path $PSScriptRoot "stop_minipc_stack.ps1"
$VenvPython = Join-Path $BridgeDir ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    throw "Bridge virtualenv python not found at $VenvPython. Run 'uv sync' in bridge/ first."
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

Write-Host "[1/5] Ensuring PostgreSQL 16 + Redis 7 are running via Docker Compose..." -ForegroundColor Cyan
docker compose -f (Join-Path $RepoRoot "infra\docker-compose.yml") up -d postgres redis
if ($LASTEXITCODE -ne 0) {
    throw "docker compose up -d postgres redis failed (exit=$LASTEXITCODE)."
}

Write-Host "[2/5] Running Bridge doctor readiness check..." -ForegroundColor Cyan
Push-Location $BridgeDir
try {
    $env:BRIDGE_PROCESS_ROLE = "api_only"
    & $VenvPython -m app.cli doctor
    if ($LASTEXITCODE -ne 0) {
        throw "Bridge doctor check failed. Fix reported issues before starting services."
    }
} finally {
    Remove-Item Env:BRIDGE_PROCESS_ROLE -ErrorAction SilentlyContinue
    Pop-Location
}

Write-Host "[3/5] Stopping any previous CitiLap Bridge serve/worker instances..." -ForegroundColor Cyan
if (Test-Path $StopScript) {
    & $StopScript
}
for ($w = 0; $w -lt 15; $w++) {
    $still = Get-NetTCPConnection -State Listen -LocalPort $ApiPort -ErrorAction SilentlyContinue
    if (-not $still) { break }
    Start-Sleep -Milliseconds 300
}

$ApiOut = Join-Path $LogDir "citilap-api.out.log"
$ApiErr = Join-Path $LogDir "citilap-api.err.log"
$WorkerOut = Join-Path $LogDir "citilap-worker.out.log"
$WorkerErr = Join-Path $LogDir "citilap-worker.err.log"

$prevRole = $env:BRIDGE_PROCESS_ROLE
try {
    Write-Host "[4/5] Launching detached citilap-api (BRIDGE_PROCESS_ROLE=api_only) on ${ApiHost}:${ApiPort}..." -ForegroundColor Green
    $env:BRIDGE_PROCESS_ROLE = "api_only"
    $apiProc = Start-Process -FilePath $VenvPython `
        -ArgumentList @("-m", "app.cli", "serve", "--host", $ApiHost, "--port", "$ApiPort") `
        -WorkingDirectory $BridgeDir -WindowStyle Hidden `
        -RedirectStandardOutput $ApiOut -RedirectStandardError $ApiErr -PassThru

    Write-Host "[5/5] Launching detached citilap-worker (BRIDGE_PROCESS_ROLE=worker_only)..." -ForegroundColor Green
    $env:BRIDGE_PROCESS_ROLE = "worker_only"
    $workerProc = Start-Process -FilePath $VenvPython `
        -ArgumentList @("-m", "app.cli", "worker", "--interval", "$WorkerIntervalSeconds") `
        -WorkingDirectory $BridgeDir -WindowStyle Hidden `
        -RedirectStandardOutput $WorkerOut -RedirectStandardError $WorkerErr -PassThru
} finally {
    if ($null -eq $prevRole) {
        Remove-Item Env:BRIDGE_PROCESS_ROLE -ErrorAction SilentlyContinue
    } else {
        $env:BRIDGE_PROCESS_ROLE = $prevRole
    }
}

$meta = [ordered]@{
    started_at = (Get-Date).ToString("o")
    api_host = $ApiHost
    api_port = $ApiPort
    api_pid = $apiProc.Id
    worker_pid = $workerProc.Id
    api_out_log = $ApiOut
    api_err_log = $ApiErr
    worker_out_log = $WorkerOut
    worker_err_log = $WorkerErr
}
$meta | ConvertTo-Json | Set-Content -LiteralPath $PidFile -Encoding UTF8

$healthHost = if ($ApiHost -eq "0.0.0.0") { "127.0.0.1" } else { $ApiHost }
$healthUrl = "http://${healthHost}:${ApiPort}/health"
$healthy = $false
for ($i = 0; $i -lt ($HealthTimeoutSeconds * 2); $i++) {
    try {
        $resp = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 2
        if ($resp.StatusCode -eq 200) {
            $healthy = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}

if (-not $healthy) {
    Write-Warning "API did not return 200 at $healthUrl within ${HealthTimeoutSeconds}s. Check $ApiErr"
    if (Test-Path $ApiErr) {
        Get-Content -LiteralPath $ApiErr -Tail 25
    }
    throw "citilap-api failed health check."
}

$workerAlive = $null -ne (Get-Process -Id $workerProc.Id -ErrorAction SilentlyContinue)
if (-not $workerAlive) {
    Write-Warning "citilap-worker exited early. Check $WorkerErr"
    if (Test-Path $WorkerErr) {
        Get-Content -LiteralPath $WorkerErr -Tail 25
    }
    throw "citilap-worker is not running."
}

Write-Host "CitiLap Mini PC split stack READY! API PID=$($apiProc.Id) ($healthUrl), Worker PID=$($workerProc.Id)." -ForegroundColor Green
Write-Host "PID file: $PidFile" -ForegroundColor DarkGray
