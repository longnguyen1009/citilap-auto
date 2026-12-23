<#
.SYNOPSIS
    Idempotently register Windows Scheduled Task for daily 03:00 AM CitiLap 3-2-1 backup.
#>
param(
    [string]$TaskName = "CitiLap-Nightly-Backup-321",
    [string]$At = "03:00"
)

$ErrorActionPreference = "Stop"
$BackupScript = (Resolve-Path (Join-Path $PSScriptRoot "backup_321_nightly.ps1")).Path
$ArgLine = "-NoProfile -ExecutionPolicy Bypass -File `"$BackupScript`""

$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $ArgLine
$Trigger = New-ScheduledTaskTrigger -Daily -At $At
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

try {
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
        -Description "CitiLap Mini PC nightly 3-2-1 backup (PostgreSQL + NVMe Media Vault + SHA-256 manifest)" -Force | Out-Null
    Write-Host "Registered Scheduled Task '$TaskName' daily at $At -> $BackupScript" -ForegroundColor Green
} catch {
    Write-Warning "Could not register Scheduled Task (may require Run as Administrator): $_"
    Write-Host "Run this command in an elevated PowerShell window:" -ForegroundColor Yellow
    Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    exit 2
}
