<#
.SYNOPSIS
    Stage portable CitiLap Desk release package (citilap-desk.exe + Vietnamese operator guide) for Sale workstations.
#>
param(
    [string]$OutputDir = "", [switch]$FromHostBuild
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ReleaseExe = Join-Path $RepoRoot "desk\target\release\citilap-desk.exe"

if ($FromHostBuild) { $ReleaseExe = Join-Path $RepoRoot "desk\target\release\ctdozlite.exe" }
if (-not (Test-Path $ReleaseExe)) {
    throw "Release binary not found at $ReleaseExe. Run 'cargo build --release --locked --bin citilap-desk' in desk/ first."
}

if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    if (Test-Path "E:\") {
        $OutputDir = "E:\citilap-desk-release"
    } else {
        $OutputDir = Join-Path $RepoRoot "data\citilap-desk-release"
    }
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$DestExe = Join-Path $OutputDir "citilap-desk.exe"
Copy-Item -LiteralPath $ReleaseExe -Destination $DestExe -Force

$Sha = (Get-FileHash -Algorithm SHA256 -Path $DestExe).Hash
$SizeMB = [math]::Round((Get-Item -LiteralPath $DestExe).Length / 1MB, 2)
$BuiltAt = (Get-Item -LiteralPath $ReleaseExe).LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss")

$Guide = @"
# Hướng dẫn cài đặt CitiLap Desk Sale

- **File chạy:** ``citilap-desk.exe`` ($SizeMB MB)
- **Thời điểm build:** $BuiltAt
- **SHA-256:** ``$Sha``

## 3 bước bắt đầu nhanh

1. **Tạo tài khoản Sale trên Mini PC (Chủ shop làm 1 lần):**
   - Mở trình duyệt vào ``http://127.0.0.1:8080/settings`` → mục **6. Đội ngũ Sale CitiLap Desk**.
   - Tạo tài khoản riêng cho từng bạn Sale (ví dụ ``sale_minh``, ``sale_lan``), chọn quyền ``SALE`` và điền ID tài khoản được phép xem trước khi bấm **Cấp Token**.
   - Sao chép mã Token bắt đầu bằng ``ctk_...`` và chuyển riêng cho đúng nhân viên.

2. **Chép thư mục này sang máy Sale & mở app:**
   - Chép toàn bộ thư mục chứa ``citilap-desk.exe`` sang máy tính Sale (hoặc mở trực tiếp trên Mini PC).
   - Mở ``Mo-Desk-Sale.cmd``. Tệp này chọn chế độ Sale và lưu dữ liệu riêng trong ``%LOCALAPPDATA%\CitiLap\DeskSale``.

3. **Kết nối tới server Mini PC:**
   - Trong giao diện **CitiLap Desk**, mở phần **Cài đặt kết nối Bridge**.
   - Nhập địa chỉ server Mini PC:
     - Chạy ngay trên Mini PC: ``http://127.0.0.1:8080``
     - Máy Sale qua LAN / Tailscale: địa chỉ HTTPS của Mini PC (ví dụ ``https://<ten-may-tailscale>``)
   - Dán mã Token ``ctk_...`` riêng của Sale đó → Lưu và bắt đầu làm việc!

## Lưu ý vận hành đội Sale
- Góc trên màn hình hiện tên **Sale** và nút đổi trạng thái **Đang trực** ↔ **Bận tại quầy** (hệ thống tự bỏ qua người đang bận khi chia khách).
- Khi đồng nghiệp đang gõ hoặc đang giữ khách ``HUMAN_ACTIVE``, khung chat sẽ hiện cảnh báo màu vàng & khóa mềm nút Gửi để tránh 2 người nhắn đè nhau; bấm **Tiếp quản** khi cần hỗ trợ thay.
- Khi nhân sự nghỉ việc: vào ``/settings`` bấm **Khóa toàn bộ phiên** là máy đó bị ngắt quyền tức thì.
"@

$GuidePath = Join-Path $OutputDir "HUONG_DAN_CAI_MAY_SALE.md"
Set-Content -LiteralPath (Join-Path $OutputDir "Mo-Desk-Sale.cmd") -Encoding ASCII -Value @(
    '@echo off'
    'start "" "%~dp0citilap-desk.exe" --client --data-dir "%LOCALAPPDATA%\CitiLap\DeskSale"'
)
Set-Content -LiteralPath $GuidePath -Value $Guide -Encoding UTF8
Set-Content -LiteralPath (Join-Path $OutputDir "citilap-desk.exe.sha256") -Value "$Sha  citilap-desk.exe" -Encoding UTF8

Write-Host "Staged portable Sale Desk package -> $OutputDir ($SizeMB MB, SHA256=$Sha)" -ForegroundColor Green
