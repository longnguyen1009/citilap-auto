# P2.1 — Bố cục Sale & CRM (Web + Desk) theo cách làm việc Pancake

Tài liệu đối chiếu và bằng chứng kiểm thử offline cho gói **P2.1** trong [docs/70-mini-pc-desk-sale-gemini-plan.md](70-mini-pc-desk-sale-gemini-plan.md) (phân biệt với P2.1 của các roadmap cũ).

## 1. Phạm vi triển khai offline

### Bridge (ACL, tìm kiếm & bộ lọc đã lưu)
- `bridge/app/core/desk_collab.py`:
  - `list_saved_views(..., principal=...)` tự bỏ các bộ lọc đã lưu trỏ vào `account_id` không còn trong phạm vi quyền của người dùng và loại bỏ chuỗi `q` dạng số điện thoại nếu mất quyền `view_phone`.
  - `create_saved_view(..., principal=...)` từ chối (HTTP `403` qua `PermissionError`) khi tạo bộ lọc trỏ vào tài khoản ngoài quyền hoặc chứa số điện thoại khi không có `view_phone`.
- `bridge/app/api/routes_desk.py`, `bridge/app/api/routes_ops.py`, `bridge/app/api/routes_ui.py`:
  - Truyền `principal` vào toàn bộ luồng đọc/tạo/xóa bộ lọc đã lưu (`/bootstrap`, `/api/desk/v1/saved-views`, `/api/inbox/saved-views`, `/inbox`).
- `bridge/app/autosale/inbox_pro.py`:
  - Mở rộng tìm kiếm hội thoại theo tên người gửi (`MessageContent.sender_name`, hỗ trợ tiếng Việt không dấu và snippet trích đoạn) và mã phiếu/SKU nháp (`SalesOrderDraft.id`, `SalesOrderDraft.sku`), chạy hoàn toàn bên trong truy vấn đã khóa phạm vi `allowed_account_ids` và giữ nguyên khóa `view_phone`.

### Web Inbox (`bridge/app/web/`)
- `templates/inbox.html`, `static/app.js`, `static/app.css`:
  - Tách bạch rõ `Tài khoản gửi` và `Phụ trách` ở header hội thoại (`#pk-active-sub`), cập nhật đồng bộ khi chọn hội thoại, tải chi tiết hoặc gán Sale.
  - Phân biệt rõ 2 chế độ **Trả lời khách** và **Ghi chú nội bộ**:
    - Giữ nguyên badge xác minh `✓ Gửi bằng: ...` chỉ khi nhận `source_refs` từ máy chủ ở chế độ Trả lời khách (không khẳng định xác minh trước khi tải xong).
    - Khi chuyển sang **Ghi chú nội bộ**, badge chuyển sang `🔒 Ghi chú nội bộ · Không gửi tới khách` (màu cảnh báo hổ phách), tách form/nút lưu riêng, giữ nguyên nháp Trả lời khách và vị trí cuộn, và chỉ gọi `/api/chat/{id}/notes` (0 request `/human-reply`, 0 `Task` gửi tin).
  - Lưu & áp dụng bộ lọc đã lưu có kèm `tag`; tự động bỏ `account_id` không còn trong danh sách tài khoản được cấp quyền kèm thông báo tiếng Việt.
  - Cải thiện tiếp cận cho thiết bị cảm ứng và bàn phím trên thao tác nhanh dòng hội thoại (`.pk-row-more > summary` có `:focus-visible` và hiển thị sẵn vùng chạm ≥ 32px / 44px trên `@media (hover: none), (pointer: coarse)`).
  - Liên kết sang CitiLap Admin (`CITILAP_ADMIN_BASE_URL`): giữ nguyên cơ chế hiện có (chỉ Owner/Admin có quyền, chỉ HTTPS hợp lệ, chỉ đường dẫn `/customers`, `/inventory`, `/orders`, `/reservations`, không nhúng token/ID/dữ liệu khách, ẩn khi chưa cấu hình).

### Desk Rust (`desk/src/gui/citilap_desk.rs`)
- Header hội thoại hiển thị rõ `Tài khoản gửi: <tên tài khoản>`, badge `Phụ trách: <tên Sale hoặc Chưa gán>` và chế độ AI/Sale.
- Chế độ **Ghi chú nội bộ**:
  - Lưu nháp ghi chú tức thời vào `note_drafts` độc lập với `safety.draft`, chặn gửi sớm bằng Enter khi đang gõ bộ gõ tiếng Việt (IME), chỉ phát `DeskCmd::AddNote` (0 `DeskCmd::SendMessage`).
  - Thay badge `Gửi bằng: ...` bên dưới ô nhập bằng cảnh báo `🔒 Chế độ ghi chú nội bộ · Chỉ Sale thấy · Không gửi ra kênh ngoài`.
- Thêm `sanitize_active_filters_against_accounts` và `apply_saved_view_filters`: tự bỏ `account_filter` khi tài khoản bị thu hồi quyền lúc tải bootstrap hoặc áp dụng bộ lọc đã lưu.
- Không gắn liên kết hoặc màn hình CitiLap Admin trong Desk.

## 2. Khắc phục các điểm điều kiện từ review độc lập offline

1. **Xóa bộ lọc tài khoản cũ khi đã tải thành công danh sách quyền rỗng (không xóa sớm khi chưa tải hoặc lỗi tải, không nới quyền):**
   - **Web (`bridge/app/web/templates/inbox.html`, `bridge/app/api/routes_ops.py`, `bridge/app/web/static/app.js`):**
     - SSR `/inbox` gắn `data-accounts-loaded="1"`; `/api/inbox/live` trả trường `authorized_account_ids` (kể cả khi rỗng `[]` cho Sale bị thu hồi hết tài khoản, vẫn giữ nguyên khóa quyền ACL trên máy chủ).
     - Client chỉ xóa `account_id` cũ khi trạng thái tài khoản được quyền đã xác nhận tải xong (`liveAuthorizedAccountIds !== null` từ `/api/inbox/live` thành công hoặc `data-accounts-loaded="1"` trên SSR); khi chưa tải hoặc `/api/inbox/live` lỗi (`!res.ok`), tuyệt đối không xóa sớm bộ lọc đang giữ.
   - **Desk (`desk/src/gui/citilap_desk.rs`):**
     - Thêm cờ `authorized_accounts_loaded` chỉ bật `true` khi `DeskEvent::BootstrapLoaded` thành công (`boot.ok == true`), reset `false` ở `clear_session_caches`, không bật khi `boot.ok == false`.
     - `sanitize_active_filters_against_accounts()` xóa `account_filter` cũ ngay cả khi `self.accounts` rỗng sau khi bootstrap thành công, nhưng giữ nguyên khi chưa tải hoặc bootstrap lỗi.
2. **Nhãn `Phụ trách` khi mở hội thoại ngoài danh sách (chỉ hiển thị người đã được dữ liệu có quyền xác nhận):**
   - `bridge/app/api/routes_ops.py`: `GET /api/chat/{conversation_id}/messages` (đã qua `get_authorized_conversation_for_principal`) trả kèm `conversation.assignment` đã xác thực quyền.
   - `bridge/app/web/static/app.js`: khi chọn hội thoại không có dòng trong danh sách hiện tại (`matchedRow === null`), lập tức xóa tên người phụ trách cũ của hội thoại trước (`Đang xác minh tài khoản gửi và phụ trách...` / `Chưa xác minh phụ trách`); khi `/messages` lỗi/403 hoặc không có trường `assignment`, tuyệt đối không hiển thị tên người chưa xác nhận; chỉ hiển thị tên người phụ trách sau khi phản hồi có quyền xác nhận `conversation.assignment`.
3. **Đo hình học thực tế Desk trên fixture ở `480`, `880`, `1280`, `1600` px (và sửa lỗi tràn đáy thật ở `480×760`):**
   - Thêm đo `egui::Rect` thực tế (`composer_frame`, `input`, `action_btn`, `badge`) qua `DeskNativeZaloTestHarness::last_composer_layout_for_test()` kết hợp đối chiếu `out.shapes` (`Text` + `clip_rect`).
   - Quá trình đo phát hiện lỗi thật ở `480×760`: `composer_reserve` cũ (`122px`) thiếu chiều cao sau khi thêm hàng chuyển chế độ và badge nguồn khiến composer tràn đáy xuống `807px`. Đã nâng `base_composer_reserve` lên `178px` (cộng phần phụ nếu có soft-lock/quote/media/hint) và tự điều chỉnh theo chiều cao đo thực tế (`measured_composer_h`), xác nhận lại tất cả ô nhập, nút `Gửi` / `Lưu ghi chú`, badge và tin nhắn cuối đều nằm gọn trong khung nhìn và không chồng lấn ở cả 4 bề rộng (`480`, `880`, `1280`, `1600` px) cho cả 2 chế độ.

## 3. Kết quả kiểm thử offline (dữ liệu tổng hợp cô lập)

| Hạng mục | Lệnh chạy | Kết quả |
| --- | --- | --- |
| Bridge P2.1 + Web Headless Chromium (`390×844`, `820×844`, `1366×768`, `1440×900`) + Admin links + ACL/RBAC | `uv run --offline pytest -q tests/test_p2_1_sale_layout_and_crm.py tests/test_inbox_headless_layout.py tests/test_inbox_admin_links_and_filters.py tests/test_phase12_sale_inbox_ux.py tests/test_phase11_permissions_and_cache_safety.py tests/test_phase17a_web_sale_rbac.py` | **34 passed** |
| Web JS cú pháp + parity P0/P1/P1.1/P2.1 (gồm 2 bài test review điều kiện) + state races | `node --check app/web/static/app.js`, `node tests/test_inbox_web_zalo_parity.mjs`, `node tests/check_inbox_state_races.mjs` | **16/16 parity + 11/11 race checks passed** |
| Bridge lint (Ruff) trên các tệp P2.1 | `uv run --offline ruff check ...` | **0 lỗi** |
| Bridge typecheck (Mypy) trên các tệp P2.1 | `uv run --offline mypy app/core/desk_collab.py app/autosale/inbox_pro.py app/api/routes_desk.py app/api/routes_ops.py app/api/routes_ui.py` | **0 lỗi mới** (4 lỗi sẵn có từ trước ở tệp không đụng: `ctdozlite.py:1560,1570`, `customer_profiles.py:354`, `routes_connections.py:1015`) |
| Desk invariants | `python -B scripts/check_invariants.py` | **13/13 PASS (0 violations)** |
| Desk Rust P2.1 (đo hình học `480`/`880`/`1280`/`1600` px + filter rỗng/lỗi + ghi chú nội bộ) + transport/ACL regressions | `cargo test --locked --offline --test desk_p2_1_layout_and_crm --test desk_ui_transport_regressions --test phase11_permissions_and_cache_safety` | **40 passed** (`3` P2.1 + `31` transport + `6` Phase 11 ACL) |

## 4. Kiểm tra lại sau khi P1.1 được duyệt

ChatGPT tiếp tục trên HEAD gốc `96e303d` và Desk `4884522`, ghi trạng thái hai cây vào `%TEMP%/p21-resume-start.txt`. Giữ phần P2.1 đã có. Gemini Neon Medium duyệt offline tại `ctx_b925ec73506b` sau khi kiểm tra ảnh giả lập và chạy lại 8 lệnh đạt. Lưu ý thấp còn mở là DeskSavedViewFilters chưa giữ tag.

- Bổ sung kích thước 1440×900 còn thiếu trong vòng lặp Chromium, tùy chọn chụp bằng `CITILAP_TEST_LAYOUT_DIR` và kiểm tra giới hạn nút trong cột trái. Trước khi sửa, ca mới thất bại tại 820 px dù trang không tràn ngang. Đã cho `.pk-sidebar-header-row` xuống dòng khi thiếu chỗ trong `app.css`. Sau sửa, chạy lại 6 tệp Bridge như mục 3 đạt 34/34, 1 cảnh báo Starlette, thoát 0.
- Ảnh dữ liệu giả trên máy kiểm thử nằm ở `%TEMP%/p21-offline-ui` và `%TEMP%/p21-offline-after`, mỗi thư mục có 8 ảnh `reply-{width}.png` và `note-{width}.png`. Mốc trước/sau chỉ so sánh lần sửa hàng nút này. Đã kiểm tra trực quan cột trái 820 px. Ở cả 4 kích thước, bài thử giữ nháp khi đổi chế độ và kiểm tra ghi chú chỉ gọi API nội bộ giả lập.
- Các lệnh Desk debug, Web và Ruff ở mục 3 đều thoát 0 với số đạt như bảng. `python -B tests/check_invariants_rules.py` đạt 8/8. Mypy ở bảng là kết quả trước đó, chưa chạy lại riêng cho lần đổi CSS. Không thay API hay migration trong lần này. Có thể bỏ riêng quy tắc xuống dòng nếu cần quay lui. Chưa cập nhật bản đang chạy.

## 5. Hạng mục còn chờ nghiệm thu thật (live)

- Kiểm tra thực tế các đường dẫn `/customers`, `/inventory`, `/orders`, `/reservations` trên môi trường `CITILAP_ADMIN_BASE_URL` thật (không cấu hình/tạo dữ liệu Admin thật trong bước offline này).
- Chụp ảnh trước/sau trực quan trên Web (`390×844`, `820×844`, `1366×768`) và Desk (`480`, `880`, `1280`, `1600` px) sau khi làm mờ thông tin khách hàng thật trong đợt nghiệm thu live.
- Kiểm tra nghiệm thu vận hành thực tế cùng Sale trên Mini PC (độ rõ ràng cột/tab, cảm giác chuyển đổi Trả lời khách ↔ Ghi chú nội bộ).
