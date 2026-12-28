# Desk84 — Giao diện nhóm Zalo, album chuẩn và bảng thông tin nhóm theo quyền

Hoàn thiện gói Desk84 từ điểm kiểm soát đã xác minh mà không thay đổi phiên Zalo, dữ liệu thật, dịch vụ hay bản `citilap-desk.exe` đang chạy. Các kiểm thử và ảnh chụp đều chạy ngoại tuyến bằng dữ liệu giả.

## 1. Phạm vi hoàn thiện

- **Truyền và xác thực metadata album chuẩn (`album_layout` / `media_group`):**
  - Desk (`desk/src/chat.rs`, `desk/src/citilap_bridge.rs`, `desk/src/zalo_push_queue.rs`) chỉ gửi và nạp `album_layout` hợp lệ qua `build_zalo_push_message`, `collect_recent_zalo_ensure_messages`, `clamp_zalo_push_message`, ánh xạ luồng native và `hydrate_zalo_push_message_from_native_db`. `DeskZaloPushMessage` chấp nhận cả `mediaMetadata` lẫn `media_metadata`.
  - Bridge (`bridge/app/core/message_parity.py`) chuẩn hóa cả `album_layout` và `media_group` với ràng buộc chặt: `id` ASCII khác `"0"`, độ dài `1..=128` ký tự `[A-Za-z0-9_-]`, `index`/`total` đúng kiểu `int` (loại `bool`), `0 <= index < total <= 1000` và `total >= 2`.
  - Trong hội thoại, Desk chỉ ghép các tin ảnh rời thành album khi đủ trọn bộ `0..total`, đúng thứ tự, cùng mã `album_layout.id`, cùng người gửi đã xác minh trong nhóm, cùng ngày VN, không trích dẫn, tối đa một chú thích và không ở trạng thái lỗi gửi/`UNCERTAIN`/`blocked`. Metadata album được giữ qua các lượt cập nhật cảm xúc/ghim và bị xóa sạch khi tin nhắn thu hồi (`vanished: true`).
- **Cải tiến bố cục nhóm Zalo (`desk/src/gui/citilap_desk.rs`):**
  - Ở màn rộng (`>= 1360` điểm logic), hai cột bên được điều chỉnh tỷ lệ hợp lý để ưu tiên không gian hội thoại nhóm.
  - Sửa header nhóm inline (`>= 720` điểm) từ `ui.with_layout(Layout::left_to_right(...))` sang `ui.horizontal(...)`, loại bỏ khoảng trống dọc lớn phía trên khung chat ở `2048@1.0`, `2048@1.25`, `2048@1.5` và `1600@1.0`.
  - Khung soạn tin nhóm inline thu gọn còn `130,0..130,7` điểm (so với `186` điểm ở bản chuẩn trước sửa) nhưng vẫn giữ cảnh báo URL thử nghiệm, nút **Gửi** không bị cắt, `"Nháp chat 77"` và `"Ghi chú 77"`.
  - Bố cục album 4 ảnh `[2, 1, 1]` chỉ kích hoạt cho bộ 4 ảnh ngang (`tw > th`) trong nhóm Zalo và kẹp tỷ lệ chiều cao `(0.35, 0.75)` cho cả hàng 2 ảnh và hàng 1 ảnh; ảnh dọc hoặc vuông tự lùi về lưới `2×2`.
- **Bảng phải `Thông tin nhóm · Đã tải` và phân quyền (`desk/src/gui/citilap_desk.rs`, `bridge/app/core/message_parity.py`, `bridge/app/core/desk_collab.py`):**
  - Chỉ hiển thị khi đúng kênh `ZALO`, đang chọn hội thoại, đã kết nối và tải bootstrap, có quyền `view` và đúng phạm vi tài khoản (`LEGACY_UNRESTRICTED` hoặc `EXPLICIT` khớp `account_id`).
  - Ảnh thu nhỏ và liên kết tệp yêu cầu quyền `read_attachments`. Ảnh thu nhỏ chỉ lấy từ `DeskImage::Ready` sẵn trong bộ nhớ (không tự tải mạng, không gửi tin), làm tròn kích thước để xếp đủ 4 ảnh trên 1 hàng ở cả `100%/125%/150%` DPI, loại bỏ sticker và tin gửi lỗi/`UNCERTAIN`/`blocked`; liên kết tệp loại bỏ tin gửi lỗi và tệp rỗng/bị từ chối quyền. Bấm ảnh hoặc tin ghim chỉ nhảy cuộn (`quote_jump`).
  - Khi thiếu `read_attachments`, cả REST và sync loại bỏ `album_layout`, `file_name`, `thumbnail_url`, `sticker_id`. Khi thiếu `view_phone`, `file_name` được che SĐT và `album_layout.id` chứa SĐT bị gỡ (ví dụ `alb_0912345678`), trong khi ID số Zalo thông thường (ví dụ `1796926849554`) vẫn được giữ nguyên.

## 2. Đối chiếu ảnh `egui` ngoại tuyến trước/sau

Thư mục ảnh chuẩn [baseline](../data/Desk84-visual/baseline/) được giữ nguyên và đối chiếu cùng điều kiện dữ liệu giả với [after](../data/Desk84-visual/after/) trên 14 cấu hình (`Light` và `Dark` × `2048×1279 @ 1.0/1.25/1.5`, `1600×900 @ 1.0`, `1280×840 @ 1.0`, `880×800 @ 1.0`, `480×760 @ 1.0`):

| Kích thước @ DPI | Khung soạn (`after`, điểm logic) | Bố cục header & album 4 ảnh ngang | Cột phải `Thông tin nhóm · Đã tải` |
|---|---:|---|---|
| `2048×1279 @ 1.0` | `130,0` (trước sửa `186`) | Inline 1 dòng sát đỉnh · `[2, 1, 1]` (trước sửa `2×2`) | Đủ 4 ảnh thu nhỏ trên 1 hàng |
| `2048×1279 @ 1.25` | `130,6` | Inline 1 dòng sát đỉnh · `[2, 1, 1]` | Đủ 4 ảnh thu nhỏ trên 1 hàng |
| `2048×1279 @ 1.5` | `130,7` | Inline 1 dòng sát đỉnh · `[2, 1, 1]` | Đủ 4 ảnh thu nhỏ trên 1 hàng |
| `1600×900 @ 1.0` | `130,0` | Inline 1 dòng sát đỉnh · `[2, 1, 1]` (trước sửa `2×2`) | Đủ 4 ảnh thu nhỏ trên 1 hàng |
| `1280×840 @ 1.0` | `172,0` | Xếp chồng · `[2, 1, 1]` | Đủ 4 ảnh thu nhỏ trên 1 hàng |
| `880×800 @ 1.0` | `172,0` | Xếp chồng · `[2, 1, 1]` | Ngăn nổi khi mở |
| `480×760 @ 1.0` | `172,0` | Xếp chồng (chế độ hẹp) · `[2, 1, 1]` | Ngăn nổi khi mở |

Tất cả 14 trạng thái đều đạt kiểm tra tự động trong `desk/tests/visual/group.rs`: vùng nhập, nút **Gửi** và cảnh báo URL thử nghiệm nằm gọn trong màn hình, `"Nháp chat 77"` và `"Ghi chú 77"` không bị mất.

## 3. Kết quả hồi quy `docs/82–83` và rà soát độc lập

Cả lượt chạy cục bộ và lượt chạy lại độc lập chỉ đọc của **Gemini Neon Medium** (`task_d7bd191828ed` / `ctx_c2a86912babe`) cho kết quả trùng khớp hoàn toàn:

- **`python run_desk_tests.py`:** `node --check` đạt, Ruff đạt, Bridge pytest **11/11** (1 cảnh báo Starlette).
- **`python run_desk_tests.py --full`:** `node --check` đạt, Ruff đạt, Desk Rust **170/170** qua 16 bộ kiểm thử (`0` lỗi), `check_invariants.py` **13/13** (`0` vi phạm), `check_invariants_rules.py` **8/8**, Bridge pytest **87/87** (1 cảnh báo Starlette).
- Các kiểm thử mới cho Desk84:
  - `desk/tests/visual/group.rs`: `visual_group::synthetic_group_visual` (14 trạng thái + assertion hình học).
  - `desk/tests/desk_zalo_chat_ui.rs`: `desk84_group_panel_acl_and_authoritative_four_photo_album` (ACL, lọc sticker/tệp lỗi, nhảy cuộn không phát lệnh gửi/tải, album 4 ảnh ngang `[2, 1, 1]` vs dọc `[2, 2]` vs chưa đủ bộ `[1, 1, 1]`).
  - `desk/tests/zalo_push_queue_regressions.rs`: `desk84_push_ensure_and_sqlite_hydrate_propagate_valid_album_layout_only`.
  - `bridge/tests/test_zalo_desk_parity_p0_p1.py`: `test_desk84_authoritative_album_layout_transport_replay_recall_and_acl`.

### Quyết định rà soát và lưu ý không chặn

- Gemini Neon Medium **chấp thuận biên dịch bản Release cách ly** (**0 lỗi chặn**).
- **1 ghi chú mức Thấp (không chặn):** Tại `bridge/app/core/message_parity.py:660`, `extract_p1_message_metadata(item, raw)` truyền `raw` gốc thay vì `parsed_raw` (đã giải mã từ `item["raw_json"]`) xuống `_normalize_media_metadata`, và `bridge/app/connectors/zalo_mcp.py:2148` chưa liệt kê từ khóa `media_group` / `album_layout` trong bộ lọc nhanh chuỗi `raw_json`. Các luồng push/ensure/sync chính vẫn hoạt động bình thường nhờ trường `mediaMetadata` hoặc `_extract_native_message_fields`; chỉ bản tin bù muộn mang duy nhất `raw_json.media_group` mà không có trường media cấp ngoài mới có thể bị bỏ qua. Không sửa mã sau khi duyệt để giữ bản Release cách ly khớp chính xác trạng thái đã được Gemini Neon Medium kiểm tra.

## 4. Bản Release cách ly

Biên dịch từ đúng trạng thái mã nguồn đã được duyệt (bao gồm các thay đổi chưa commit trong hai working tree gốc và `desk/`), không đóng gói dữ liệu hay cấu hình:

- Thư mục đầu ra (chỉ gồm đúng 2 tệp): [data/Desk-Release-84-20261228/](../data/Desk-Release-84-20261228/)
  - [citilap-desk.exe](../data/Desk-Release-84-20261228/citilap-desk.exe) — `79.727.616` byte
  - [citilap-desk.exe.sha256](../data/Desk-Release-84-20261228/citilap-desk.exe.sha256) — `83` byte
- **SHA256 đã xác minh** (trùng khớp giữa tệp biên dịch trong `$TEMP`, bản sao và tệp `.sha256`):
  `3D77021D29B9B6CE61F7C4DA3AAF3041761A02FC75BF79071F4A3B58F785159C`
- Thư mục đích Cargo cách ly: `C:\Users\Admin\AppData\Roaming\orca\acp-temp\antigravity\run-QkJFfi\Desk84-20261228` (VS 2022 Build Tools `VsDevCmd.bat -arch=x64 -host_arch=x64`, `CMAKE_GENERATOR=NMake Makefiles`, `CMAKE_POLICY_VERSION_MINIMUM=3.5`, `cargo build --locked --offline --release --bin citilap-desk`). Thời gian biên dịch `5m 13s`, còn `239` cảnh báo thư viện Rust và `1` cảnh báo manifest sẵn có.
- **Bản đang chạy không bị chạm tới:** `desk/target/release/citilap-desk.exe` (PID `7488`, SHA256 trước và sau giống hệt: `D7F8FE606A147FA5568A9832FB7FAA96CCD8C38DF88DBE1FBF119D630C1CC5BD`). Không khởi chạy tệp mới, không ghi đè hay triển khai.

```powershell
# Kiểm tra toàn vẹn bản Release cách ly từ thư mục gốc
$folder = 'data/Desk-Release-84-20261228'
$exe = Join-Path $folder 'citilap-desk.exe'
$hash = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash
if ((Get-Content -LiteralPath ($exe + '.sha256') -Raw).Trim() -cne ($hash + '  citilap-desk.exe')) { throw 'SHA256 mismatch' }
if ((Get-ChildItem -LiteralPath $folder -Force | Measure-Object).Count -ne 2) { throw 'unexpected files' }
$hash
```

## 5. Giới hạn kiểm chứng ngoại tuyến

- Không dùng tài khoản Zalo, dữ liệu khách hàng, DB thật hay máy chủ Bridge đang chạy; không gửi tin hoặc tạo đơn thật.
- Ảnh chụp được dựng bằng bộ rasterizer `egui` giả lập ngoại tuyến; chưa xác minh DPI gốc Windows, cửa sổ thật, bộ gõ IME hay tải ảnh CDN thật.
- Chưa đo PostgreSQL đồng thời hay đồng bộ hai máy qua LAN/HTTPS (chỉ dùng SQLite ngoại tuyến).
- Tệp `citilap-desk.exe` chỉ chứa Desk; phần cập nhật Python của Bridge (`message_parity.py`, `desk_collab.py`) chưa được triển khai.
- Theo `docs/83`, thư mục `data/Desk-Release-*` không được trình khởi chạy Bridge tự chọn.
