# PowerShell Nightly Backup, Fail-Closed Restore & Firewall Script (07-operations-and-budget.md §4, NFR-04, IMP-09)
param(
    [Parameter(Mandatory=$false)]
    [ValidateSet("backup", "restore", "firewall-9router")]
    [string]$Action = "backup",
    [string]$BackupDir = "C:\Users\Admin\Desktop\citilap-auto\data\backups",
    [string]$RestoreFile = "",
    [string]$PostgresContainer = "citilap-postgres",
    [string]$PostgresUser = "postgres",
    [string]$BridgeDatabaseUrl = "",
    [string]$BridgeDir = "C:\Users\Admin\Desktop\citilap-auto\bridge",
    [string[]]$WorkerContainers = @("citilap-chatwoot-worker", "citilap-chatwoot-web")
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

function Assert-LastExitCode {
    param([string]$StepName)
    if ($LASTEXITCODE -ne 0) {
        throw "[$StepName] Native command failed with exit code $LASTEXITCODE."
    }
}

function Assert-CompleteDump([string]$Path) {
    $headText = (Get-Content -LiteralPath $Path -Encoding UTF8 -TotalCount 25) -join "`n"
    $tailText = (Get-Content -LiteralPath $Path -Encoding UTF8 -Tail 25) -join "`n"
    if ($headText -notmatch "(?m)^-- PostgreSQL database cluster dump\s*$" -or
        $tailText -notmatch "(?m)^-- PostgreSQL database cluster dump complete\s*$") {
        throw "Incomplete PostgreSQL cluster dump: $Path"
    }
}

if ($Action -eq "backup") {
    New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
    $ts = Get-Date -Format "yyyyMMdd_HHmmss_fffffff"
    $outFile = Join-Path $BackupDir "citilap_pg_dump_$ts.sql"
    $tmpFile = "$outFile.tmp"

    Write-Host "[Backup] Dumping databases (chatwoot, dify, bridge) to temporary file $tmpFile..."
    try {
        $previousEncoding = [Console]::OutputEncoding
        try {
            [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
            & docker exec $PostgresContainer pg_dumpall --encoding=UTF8 --clean --if-exists -U $PostgresUser |
                Out-File -LiteralPath $tmpFile -Encoding utf8 -NoClobber
            Assert-LastExitCode -StepName "Backup:pg_dumpall"
        } finally {
            [Console]::OutputEncoding = $previousEncoding
        }
        Assert-CompleteDump $tmpFile
        $dumpSize = (Get-Item -LiteralPath $tmpFile).Length
        Move-Item -LiteralPath $tmpFile -Destination $outFile
        Write-Host "[Backup] Completed and verified atomically: $outFile ($dumpSize bytes)"
    }
    catch {
        if (Test-Path -LiteralPath $tmpFile) {
            Remove-Item -Force -LiteralPath $tmpFile -ErrorAction SilentlyContinue
        }
        throw
    }
}
elseif ($Action -eq "restore") {
    if ([string]::IsNullOrWhiteSpace($RestoreFile) -or -not (Test-Path -LiteralPath $RestoreFile -PathType Leaf)) {
        throw "[Restore] RestoreFile '$RestoreFile' does not exist."
    }
    Assert-CompleteDump $RestoreFile
    # pg_dumpall --clean drops source roles after dropping databases.
    $plainRole = [regex]::Escape($PostgresUser)
    $quotedRole = [regex]::Escape($PostgresUser.Replace('"', '""'))
    $dropRole = '^DROP ROLE (?:IF EXISTS )?(?:' + $plainRole + '|"' + $quotedRole + '");$'
    if (Select-String -LiteralPath $RestoreFile -Encoding UTF8 -Pattern $dropRole -Quiet) {
        throw "[Restore] Dump drops the restore role. Use a clean destination with a separate bootstrap superuser."
    }

    $targetDbUrl = if (-not [string]::IsNullOrWhiteSpace($BridgeDatabaseUrl)) {
        $BridgeDatabaseUrl.Trim()
    } elseif (-not [string]::IsNullOrWhiteSpace($env:DATABASE_URL)) {
        $env:DATABASE_URL.Trim()
    } else {
        ""
    }
    if ([string]::IsNullOrWhiteSpace($targetDbUrl) -or ($targetDbUrl -notmatch "^postgresql(\+psycopg)?://")) {
        throw "[Restore] Fail-closed: BridgeDatabaseUrl / DATABASE_URL must be an explicit PostgreSQL URL (postgresql:// or postgresql+psycopg://) so post-restore-quarantine targets the restored PostgreSQL DB."
    }

    Write-Host "[Restore] Step 1: Stopping worker containers before restoring SQL..."
    foreach ($container in $WorkerContainers) {
        $running = & docker ps -q --filter "name=^/${container}$"
        Assert-LastExitCode -StepName "Restore:docker-ps-$container"
        if (-not [string]::IsNullOrWhiteSpace(($running -join "").Trim())) {
            & docker stop $container | Out-Null
            Assert-LastExitCode -StepName "Restore:docker-stop-$container"
        }
    }

    Write-Host "[Restore] Step 2: Restoring PostgreSQL dump from $RestoreFile with ON_ERROR_STOP=1..."
    # Windows PowerShell 5.1 otherwise converts Vietnamese text to ASCII on native stdin.
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    Get-Content -LiteralPath $RestoreFile -Encoding UTF8 | & docker exec -i $PostgresContainer psql -v ON_ERROR_STOP=1 -U $PostgresUser -d postgres
    Assert-LastExitCode -StepName "Restore:psql-import"

    Write-Host "[Restore] Step 3: Enforcing STOP_ALL=TRUE and Post-Restore Quarantine on target PostgreSQL DB..."
    Push-Location $BridgeDir
    try {
        $prevDbUrl = $env:DATABASE_URL
        $env:DATABASE_URL = $targetDbUrl
        try {
            & uv run python -m app.cli post-restore-quarantine --set-stop-all --database-url $targetDbUrl
            Assert-LastExitCode -StepName "Restore:post-restore-quarantine"
        }
        finally {
            $env:DATABASE_URL = $prevDbUrl
        }
    }
    finally {
        Pop-Location
    }

    Write-Host "[Restore] Step 4: Verifying STOP_ALL=TRUE and 0 active unquarantined tasks in PostgreSQL schema bridge..."
    $stopVal = (& docker exec $PostgresContainer psql -v ON_ERROR_STOP=1 -U $PostgresUser -d bridge -tAc "SELECT value FROM bridge.system_flags WHERE key = 'STOP_ALL';")
    Assert-LastExitCode -StepName "Restore:verify-stop-all"
    if (($stopVal -join "").Trim() -ne "TRUE") {
        throw "[Restore] Verification failed: bridge.system_flags STOP_ALL is not TRUE after quarantine."
    }

    $activeTasks = (& docker exec $PostgresContainer psql -v ON_ERROR_STOP=1 -U $PostgresUser -d bridge -tAc "SELECT COUNT(*) FROM bridge.tasks WHERE status IN ('PENDING', 'LEASED', 'SENDING');")
    Assert-LastExitCode -StepName "Restore:verify-quarantined-tasks"
    if (($activeTasks -join "").Trim() -ne "0") {
        throw "[Restore] Verification failed: found active PENDING/LEASED/SENDING tasks remaining after quarantine."
    }

    Write-Host "[Restore] Completed safely. STOP_ALL=TRUE verified and all pre-restore active tasks are QUARANTINED_RESTORE."
}
elseif ($Action -eq "firewall-9router") {
    Write-Host "[Firewall] Restricting port 20128 (9Router) to localhost and Docker subnet (172.16.0.0/12)..."
    Remove-NetFirewallRule -DisplayName "CitiLap-9Router-Allow-Internal" -ErrorAction SilentlyContinue
    Remove-NetFirewallRule -DisplayName "CitiLap-9Router-Block-External" -ErrorAction SilentlyContinue
    New-NetFirewallRule -DisplayName "CitiLap-9Router-Allow-Internal" -Direction Inbound -LocalPort 20128 -Protocol TCP -RemoteAddress @("127.0.0.1", "172.16.0.0/12") -Action Allow -ErrorAction Stop | Out-Null
    New-NetFirewallRule -DisplayName "CitiLap-9Router-Block-External" -Direction Inbound -LocalPort 20128 -Protocol TCP -Action Block -ErrorAction Stop | Out-Null
    Write-Host "[Firewall] Rules applied."
}
