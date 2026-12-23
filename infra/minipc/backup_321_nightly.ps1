<#
.SYNOPSIS
    Synchronized 3-2-1 nightly backup for CitiLap Mini PC (PostgreSQL dump + NVMe Media Vault + manifest).
    Schedule at 03:00 AM daily via Windows Task Scheduler.
#>
param(
    [string]$BackupRoot = "",
    [string]$MediaLibraryDir = "",
    [string]$SpecCardsDir = "",
    [string]$RemoteRcloneTarget = "",
    [int]$KeepDays = 14
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

if ([string]::IsNullOrWhiteSpace($BackupRoot)) {
    if (Test-Path "E:\") {
        $BackupRoot = "E:\citilap-backups"
    } elseif (Test-Path "D:\") {
        $BackupRoot = "D:\citilap-backups"
    } else {
        $BackupRoot = Join-Path $RepoRoot "data\backups"
    }
}
if ([string]::IsNullOrWhiteSpace($MediaLibraryDir)) {
    $MediaLibraryDir = Join-Path $RepoRoot "data\media_library"
}
if ([string]::IsNullOrWhiteSpace($SpecCardsDir)) {
    $SpecCardsDir = Join-Path $RepoRoot "data\spec_cards"
}

$Stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$TargetDir = Join-Path $BackupRoot $Stamp
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

Write-Host "[1/4] Creating atomic PostgreSQL dump -> $TargetDir" -ForegroundColor Cyan
$ManageOps = Join-Path $RepoRoot "infra\backup\manage_ops.ps1"
if (Test-Path $ManageOps) {
    & $ManageOps -Action backup -BackupDir $TargetDir
    if ($LASTEXITCODE -ne 0) {
        throw "PostgreSQL backup via manage_ops.ps1 failed (exit=$LASTEXITCODE)."
    }
} else {
    Write-Warning "manage_ops.ps1 not found; ensure pg_dumpall runs for your PostgreSQL cluster."
}

Write-Host "[2/4] Mirroring NVMe Media Vault & Spec-Cards..." -ForegroundColor Cyan
foreach ($pair in @(
    @{ Name = "media_library"; Src = $MediaLibraryDir },
    @{ Name = "spec_cards"; Src = $SpecCardsDir }
)) {
    if (Test-Path $pair.Src) {
        $dst = Join-Path $TargetDir $pair.Name
        New-Item -ItemType Directory -Force -Path $dst | Out-Null
        robocopy $pair.Src $dst /MIR /R:2 /W:2 /NP /NFL /NDL | Out-Null
        $rc = $LASTEXITCODE
        $global:LASTEXITCODE = 0
        if ($rc -ge 8) {
            throw "robocopy failed for $($pair.Name) with exit code $rc."
        }
        Write-Host "  Mirrored $($pair.Name) (robocopy exit=$rc)" -ForegroundColor DarkGray
    }
}

Write-Host "[3/4] Writing SHA-256 verification manifest..." -ForegroundColor Cyan
$ManifestPath = Join-Path $TargetDir "manifest_sha256.txt"
Get-ChildItem -Path $TargetDir -File -Recurse | Where-Object { $_.FullName -ne $ManifestPath } | ForEach-Object {
    $h = Get-FileHash -Algorithm SHA256 -Path $_.FullName
    "$($h.Hash)  $($_.FullName.Substring($TargetDir.Length + 1))"
} | Set-Content -Path $ManifestPath -Encoding UTF8

if ($RemoteRcloneTarget.Trim()) {
    Write-Host "[4/4] Uploading encrypted off-site copy via rclone -> $RemoteRcloneTarget ..." -ForegroundColor Cyan
    rclone copy $TargetDir "$RemoteRcloneTarget/$Stamp" --transfers 4 --checkers 8
    if ($LASTEXITCODE -ne 0) {
        throw "rclone off-site upload failed (exit=$LASTEXITCODE)."
    }
} else {
    Write-Host "[4/4] Off-site upload skipped (set -RemoteRcloneTarget for encrypted cloud copy)." -ForegroundColor Yellow
}

Get-ChildItem -Path $BackupRoot -Directory |
    Where-Object { $_.CreationTime -lt (Get-Date).AddDays(-$KeepDays) } |
    ForEach-Object { Remove-Item -Recurse -Force -Path $_.FullName }

Write-Host "Backup completed cleanly: $TargetDir" -ForegroundColor Green
