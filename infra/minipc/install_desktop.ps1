param(
    [string]$Destination = [Environment]::GetFolderPath("DesktopDirectory"),
    [string]$SaleDir = ""
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
if (!$SaleDir) { $SaleDir = "$root\data\citilap-desk-release" }
$sale = (Resolve-Path -LiteralPath (Join-Path $SaleDir "citilap-desk.exe")).Path
$hostExe = (Resolve-Path "$root\desk\target\release\ctdozlite.exe").Path
$launcher = (Resolve-Path "$PSScriptRoot\launch_desktop.ps1").Path
$shell = New-Object -ComObject WScript.Shell
foreach ($role in "Server","Host","Sale") {
    $name = if ($role -eq "Server") { "CitiLap Server" } else { "CitiLap Desk $role" }
    $path = Join-Path $Destination "$name.lnk"
    $link = $shell.CreateShortcut($path)
    if ((Test-Path -LiteralPath $path) -and $link.Description -ne "CitiLap Auto - $role") {
        throw "Existing shortcut: $path"
    }
    $link.Description = "CitiLap Auto - $role"
    if ($role -eq "Sale") {
        $link.TargetPath = $sale
        $link.Arguments = "--client --data-dir `"$env:LOCALAPPDATA\CitiLap\DeskSale`""
        $link.WorkingDirectory = Split-Path $sale
        $link.IconLocation = "$sale,0"
    } else {
        $link.TargetPath = "$PSHOME\powershell.exe"
        $link.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$launcher`" -Role $role"
        $link.WorkingDirectory = $root
        $link.IconLocation = if ($role -eq "Host") { "$hostExe,0" } else { "$env:SystemRoot\System32\shell32.dll,15" }
    }
    $link.Save()
    $saved = $shell.CreateShortcut($path)
    if ($saved.TargetPath -ne $link.TargetPath -or $saved.Arguments -ne $link.Arguments) { throw "Invalid link $path" }
    Write-Output "$name OK $($saved.Arguments)"
}
