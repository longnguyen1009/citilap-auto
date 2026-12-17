<#
.SYNOPSIS
  Khởi động nhanh CitiLap Auto Bridge (Web UI + Playwright Browser Manager) trên Windows.
  Tự tạo file .env nếu chưa có và giữ nguyên tiến trình đang dùng cổng.
#>
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8080
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$EnvFile = Join-Path $RepoRoot ".env"
$EnvExample = Join-Path $RepoRoot ".env.example"
$BridgeDir = Join-Path $RepoRoot "bridge"

$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($listener) {
    throw "Cổng $Port đang được dùng (PID $($listener.OwningProcess)). Kiểm tra phiên đang chạy hoặc chọn cổng khác bằng -Port."
}

function New-RandomHexToken([int]$Bytes = 24) {
    $buf = New-Object byte[] $Bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf)
    return ([System.BitConverter]::ToString($buf) -replace "-", "").ToLowerInvariant()
}

if (-not (Test-Path $EnvFile)) {
    Write-Host "[CitiLap Auto] Chưa thấy file .env -> Đang tạo tự động từ .env.example..." -ForegroundColor Yellow
    if (Test-Path $EnvExample) {
        $content = Get-Content -Raw -Encoding UTF8 $EnvExample
    } else {
        $content = "ADMIN_USERNAME=admin`nADMIN_API_TOKEN=`nCHATWOOT_WEBHOOK_SECRET=`n"
    }

    $adminToken = New-RandomHexToken 20
    $webhookSecret = New-RandomHexToken 20

    if ($content -match "(?m)^ADMIN_API_TOKEN=.*$") {
        $content = $content -replace "(?m)^ADMIN_API_TOKEN=.*$", "ADMIN_API_TOKEN=$adminToken"
    } else {
        $content += "`nADMIN_API_TOKEN=$adminToken`n"
    }
    if ($content -match "(?m)^CHATWOOT_WEBHOOK_SECRET=.*$") {
        $content = $content -replace "(?m)^CHATWOOT_WEBHOOK_SECRET=.*$", "CHATWOOT_WEBHOOK_SECRET=$webhookSecret"
    } else {
        $content += "`nCHATWOOT_WEBHOOK_SECRET=$webhookSecret`n"
    }

    [System.IO.File]::WriteAllText($EnvFile, $content, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "[CitiLap Auto] Đã tạo file .env thành công!" -ForegroundColor Green
}

$adminUser = "admin"
$hasToken = $false
foreach ($line in (Get-Content -Encoding UTF8 $EnvFile)) {
    if ($line -match "^ADMIN_USERNAME=(.+)$") { $adminUser = $Matches[1].Trim() }
    if ($line -match "^ADMIN_API_TOKEN=(.+)$" -and $Matches[1].Trim().Length -gt 0) { $hasToken = $true }
}

if (-not $hasToken) {
    Write-Host "[LỖI] Biến ADMIN_API_TOKEN trong .env đang để trống. Hãy đặt giá trị mật khẩu quản trị vào .env rồi chạy lại." -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host "  CitiLap Auto — Bảng Điều Khiển Cục Bộ" -ForegroundColor Cyan
Write-Host "  1. Mở trình duyệt vào : http://127.0.0.1:$Port/login" -ForegroundColor White
Write-Host "  2. Tên đăng nhập      : $adminUser" -ForegroundColor White
Write-Host "  3. Mật khẩu           : Xem dòng ADMIN_API_TOKEN trong file .env" -ForegroundColor White
Write-Host "  4. Hộp chat Chatwoot  : http://127.0.0.1:3000" -ForegroundColor White
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host ""

Push-Location $BridgeDir
try {
    & uv run python -m app.cli serve --host 127.0.0.1 --port $Port
    if ($LASTEXITCODE -ne 0) { throw "Bridge kết thúc với mã lỗi $LASTEXITCODE." }
} finally {
    Pop-Location
}