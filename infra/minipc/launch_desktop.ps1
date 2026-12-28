param([Parameter(Mandatory)][ValidateSet("Server","Host")][string]$Role, [switch]$Check)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$guard = [Threading.Mutex]::new($false, "Local\CitiLapDesktop$Role")
try {
    if (-not $guard.WaitOne(0)) { return }
    try {
        $healthy = $false
        try {
            $healthy = (Invoke-WebRequest http://127.0.0.1:8080/health -UseBasicParsing -TimeoutSec 4 -MaximumRedirection 0).StatusCode -eq 200
        } catch {}
        if ($Role -eq "Server") {
            $metaPath = "$root\data\logs\minipc_pids.json"
            if (Test-Path -LiteralPath $metaPath) {
                $meta = Get-Content -Raw -LiteralPath $metaPath | ConvertFrom-Json
                $running = @(Get-Process -Id $meta.api_pid,$meta.worker_pid -ErrorAction SilentlyContinue)
                if ($healthy -and $running.Count -eq 2) { Write-Output "Server ready"; return }
                if ($running.Count) { throw "Partial stack or stale PID. Check data\logs before restarting." }
                # Never let the stop helper act on stale PIDs after a reboot.
            }
            if ($healthy -or (Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue)) {
                throw "Port 8080 already occupied. Check the existing server."
            }
            if (!$Check) { & "$PSScriptRoot\start_minipc_stack.ps1" }
        } else {
            if (!$healthy) { throw "Start CitiLap Server first." }
            Push-Location "$root\bridge"
            try {
                $flags = @()
                if ($Check) { $flags += "--check" }
                & .\.venv\Scripts\python.exe -B -c "import runpy; runpy.run_path('../infra/minipc/open_desk_host.py',run_name='__main__')" @flags
                if ($LASTEXITCODE) { throw "Check the Long Citilap profile in /connections." }
            } finally { Pop-Location }
        }
    } finally { $guard.ReleaseMutex() }
} catch {
    if ($Check) { throw }
    Add-Type -AssemblyName System.Windows.Forms
    [void][Windows.Forms.MessageBox]::Show($_.Exception.Message, "CitiLap $Role")
    exit 1
} finally { $guard.Dispose() }
