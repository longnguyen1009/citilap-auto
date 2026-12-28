<#
.SYNOPSIS
    Stop CitiLap Bridge API/Worker processes belonging strictly to this repository.
    Never touches unrelated Python services (e.g. javis-os) or running CitiLap Desk windows.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$BridgeDir = Join-Path $RepoRoot "bridge"
$PidFile = Join-Path $RepoRoot "data\logs\minipc_pids.json"
# Ignore stale PID records and unrelated listeners on port 8080.
$python = Join-Path $BridgeDir ".venv\Scripts\python.exe"
$processes = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match '\s-m\s+app\.cli\s+(serve|worker)\b' })
$wrappers = @($processes | Where-Object { $_.ExecutablePath -eq $python })
$children = @($processes | Where-Object {
    $_.ParentProcessId -in $wrappers.ProcessId -and $_.ExecutablePath -ne $python
})
$stopped = 0
foreach ($item in ($children + $wrappers)) {
    $proc = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
    if (!$proc -or $proc.Path -ne $item.ExecutablePath -or
        [math]::Abs(($proc.StartTime - $item.CreationDate).TotalSeconds) -gt 1) { continue }
    if ($PSCmdlet.ShouldProcess("Bridge PID $($item.ProcessId)", "Stop")) {
        if (!$proc.HasExited) { Stop-Process -InputObject $proc -Force -ErrorAction Stop }
        $stopped++
    }
}
if ((Test-Path -LiteralPath $PidFile) -and $PSCmdlet.ShouldProcess($PidFile, "Remove PID record")) {
    Remove-Item -LiteralPath $PidFile -Force
}
if (!$Quiet) { Write-Output "Stopped $stopped Bridge processes." }
