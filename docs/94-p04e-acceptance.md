# 94 — Hồ sơ nghiệm thu offline P0.4E (Ma trận 88: A11–A16 & F01–F10)

Ngày 29/12/2026 (ICT) · Bản cập nhật sau vòng sửa BLOCK độc lập (H1, H2, M1, M2, L1 và 3 khoảng trống mã nguồn có phạm vi hẹp). Đối chiếu [kế hoạch 92](92-p04-inbox-plan.md), [nhật ký 93](93-p04-progress.md), [kiến trúc 86](86-unified-inbox-zalo-pancake.md), [lộ trình 87](87-unified-inbox-rollout.md) và [ma trận 88](88-unified-inbox-parity.md).

> [!IMPORTANT]
> Toàn bộ kết quả trong tài liệu này là **nghiệm thu offline trên dữ liệu tổng hợp** (SQLite cô lập, Bridge `TestClient`, Chrome headless cô lập chặn mọi lưu lượng ngoài qua `P03_CHROMIUM_PATH`, và bộ kiểm thử Rust `--offline --locked`). **Không** dùng kết quả mô phỏng API để suy luận đạt ngang bằng trên máy thật (native live parity). PostgreSQL 16, WebView2/DPI/IME thật trên Windows, Mini PC/LAN và tài khoản Zalo thật **chưa kiểm chứng**.

---

## 1. Mốc mã nguồn, Mã đối tượng Git & Môi trường thực thi

- **Bridge HEAD:** `e6ebb5830023fc2dcc6a091e248b63426439fe16` (cây làm việc chứa P0.4A–E chưa commit)
- **Desk HEAD:** `2bc6653f93b7c1707cd90ba3919f9134ee3bf9d6` (cây làm việc chứa P0.4C + sửa 4 ảnh ngang 2×2 ở P0.4E chưa commit)
- **Mã đối tượng Git (`git hash-object`) các tệp P0.4E vòng sửa này:**
  - `bridge/app/web/static/app.js`: `d493fe16548602b1d3b90520f44444cc7556bb1c`
  - `bridge/app/web/templates/inbox.html`: `f88d38eacbcfde3f52d574b6f32f01c6ac113501`
  - `bridge/app/api/routes_ops.py`: `ee510e42d5f0f66804458e7f26714640d3203dfa`
  - `bridge/app/api/routes_desk.py`: `e9226066230cf886349bb7013ed720e64e018cfa`
  - `bridge/tests/test_p04e_acceptance.py`: `b02293c8368ec505fb318516f767d4dd891ba9ec`
  - `desk/src/gui/citilap_desk.rs`: `165c1c855546544bc36f1b8b42785e25f6a7d283`
  - `desk/tests/desk_zalo_chat_ui.rs`: `e4ec08e532361586675570541d64e348dd8e9280`
- **Môi trường:** Windows, PowerShell 5.1, `uv run --offline`, SQLite tạm cô lập (`tests/conftest.py` chặn socket ngoài), Google Chrome cài sẵn qua `P03_CHROMIUM_PATH="C:\Program Files\Google\Chrome\Application\chrome.exe"`, `cargo test --offline --locked -- --test-threads=1`, Node.js.

---

## 2. Khắc phục các phát hiện từ vòng Review độc lập trước (BLOCK -> Đã sửa & kiểm lại)

| Mã | Mức | Vấn đề ghi nhận ở vòng review trước | Khắc phục đã thực hiện | Bằng chứng hồi quy mới |
|---|---|---|---|---|
| **H1** | HIGH | Rò rỉ nháp công khai chéo Sale trên cùng tab/trình duyệt do khóa `sessionStorage` không gắn principal (`citilap_inbox_drafts_v1`), chưa xóa khi đổi phiên/401/403; ca thử cũ dùng 2 `browser.new_context()` tách rời nên bỏ sót. | Đổi sang khóa gắn `origin::actor` (`citilap_inbox_drafts_v1:<origin>::<actor>`), fail-closed khi thiếu `data-actor-id`/origin, luôn xóa khóa cũ không phạm vi (`citilap_inbox_drafts_v1`), lưu & đối chiếu `accountId`, xóa DOM + RAM + storage khi đổi phiên/401/403, chặn callback trễ lưu lại nháp đã bị từ chối, giữ nguyên nháp hợp lệ khi lỗi 500 không phải lỗi quyền (`app.js`). | `test_p04e_acceptance.py::test_p04e_h1_web_browser_same_tab_multisale_draft_isolation_reload_and_access_loss` (cùng 1 tab/context: Sale A -> Sale B -> quay lại, reload, xóa khóa cũ, 500 giữ nháp, 403 xóa nháp). |
| **H2** | HIGH | Ca thử F07/F09 cũ sửa trực tiếp `Task.status` và dùng nút mở khóa thủ công `resolve-uncertain` như biên nhận tự động, không kiểm tra `outbound-lease`, `outbound-complete`, khóa gửi yêu cầu mới khi `UNCERTAIN` hay nối lại. | Viết lại ca thử dùng đường dẫn thật: `POST /api/desk/v1/zalo/auto-bind` -> `outbound-lease` -> `outbound-complete` (biên nhận thật từ fake connector, chặn lặp `409`) -> gửi tin 2, mất ACK, chạy `mark_crashed_sending_tasks_uncertain` -> kiểm tra `outbound-complete` muộn bị `409`, kết nối lại (`TestClient` mới) `outbound-lease` trả `leased=None`, gửi lặp cùng `request_id` không tạo task mới, gửi `request_id` **khác** khi đang `UNCERTAIN` bị chặn `409`. Tách rõ `resolve-uncertain` là đối soát thủ công có kiểm toán của Owner/Admin (không phải biên nhận tự động). | `test_p04e_acceptance.py::test_p04e_h2_f07_real_lease_fencing_uncertain_no_re_lease_and_genuine_receipt` + `test_unified_inbox_p02_connector.py`. |
| **M1** | MEDIUM | Ca thử cũ khẳng định hành vi thiếu an toàn/chưa đủ: media Host thiếu `no-store` (hoặc đặt `immutable`), `/inbox` SSR chưa render số thành viên, Desk xếp 4 ảnh ngang thành `2+1+1`. | (1) Đặt `Cache-Control: private, no-store` và `X-Content-Type-Options: nosniff` cho **cả Host và Sale** trên cả 3 route media (`routes_ops.py:6769,6789`, `routes_desk.py:2680,2693`). (2) Render `{{ init_group_count }} thành viên` trong SSR `#pk-group-count` khi biết tổng, giữ `hidden` khi chưa biết (`inbox.html:526`). (3) Bỏ ngoại lệ `feature_four` `vec![2, 1, 1]` ở `citilap_desk.rs` để 4 ảnh ngang nhóm xếp đúng lưới `2×2`. Giữ nguyên tắt `capabilities.quote=False` trên `zalo_ctdozlite` vì kênh chưa hỗ trợ gửi trích dẫn. | `test_p04e_acceptance.py` (khẳng định hành vi đúng cho cả 3 mục) + `test_desk_p3_media_private.py` + `desk_zalo_chat_ui.rs::desk84_group_panel_acl_and_authoritative_four_photo_album`. |
| **M2** | MEDIUM | Dùng chung 1 `TestClient` kèm `cookies=` từng request gây 59 cảnh báo Starlette và thiếu kiểm tra `/messages/around/{id}` sau thu hồi quyền. | Tạo `TestClient` riêng có cookie jar độc lập cho từng principal (Host, Sale A Web/Desk, Sale B Web/Desk), bỏ hoàn toàn 59 cảnh báo cookie, bổ sung khẳng định sau thu hồi quyền trên `/api/chat/{id}/messages/around/{mid}` và cả 3 route tệp/ảnh. | `test_p04e_acceptance.py::test_p04e_multisale_host_acl_same_recipient_unread_search_and_revocation` (chỉ còn 1 cảnh báo `StarletteDeprecationWarning` hệ thống). |
| **L1** | LOW | `docs/94` bản đầu ghi sai rằng `fetch` tải album Web chưa có `cache: "no-store"`. | Đã đối chiếu lại `bridge/app/web/static/app.js:5563-5567`: `saveAlbum()` **đã** truyền `{ cache: "no-store", redirect: "error", referrerPolicy: "no-referrer" }`. Đã đính chính trong tài liệu này. | Kiểm tra trực tiếp mã nguồn `app.js:5563-5567`. |

---

## 3. Lệnh kiểm thử & Số liệu thực tế (Không cộng trùng)

| # | Nền tảng / Phạm vi | Lệnh tái lập chính xác | Đạt | Lỗi | Bỏ qua | Ghi chú |
|---|---|---|---|---|---|---|
| 1 | Bridge — Ruff (9 tệp P0.4A–E & routes) | `cd bridge; uv run --offline ruff check tests/test_p04e_acceptance.py app/core/inbox_backfill.py tests/test_p04d_inbox_backfill.py tests/test_p04c_group_album_parity.py tests/test_p04_history_search.py tests/test_p04_search_browser.py tests/test_unified_inbox_p04_browser.py app/api/routes_ops.py app/api/routes_desk.py` | 0 lỗi | 0 | 0 | Kiểm tra tĩnh |
| 2 | Web — Cú pháp JS | `cd bridge; node --check app/web/static/app.js` | Đạt (exit 0) | 0 | 0 | Kiểm tra cú pháp |
| 3 | Web — Send races | `cd bridge; node tests/check_inbox_send_races.mjs` | 8 | 0 | 0 | Harness JS cô lập |
| 4 | Bridge + Web Chrome — 19 tệp P0.4 A–E, P0.2, P0.3, RBAC, media private, unread, receipts | `cd bridge; $env:P03_CHROMIUM_PATH="C:\Program Files\Google\Chrome\Application\chrome.exe"; uv run --offline pytest -q tests/test_p04e_acceptance.py tests/test_p04d_inbox_backfill.py tests/test_p04c_group_album_parity.py tests/test_p04_search_browser.py tests/test_unified_inbox_p04_browser.py tests/test_p04_history_search.py tests/test_unified_inbox_p02_connector.py tests/test_unified_inbox_p02_history.py tests/test_unified_inbox_p03.py tests/test_desk_history.py tests/test_desk_meta_receipts.py tests/test_desk_fanpage_uncertain_reconcile.py tests/test_desk_p3_media_private.py tests/test_phase11_permissions_and_cache_safety.py tests/test_phase17a_web_sale_rbac.py tests/test_phase17b_and_p1_serial_deposit.py tests/test_inbox_qa_unread.py tests/test_inbox_qa_attachments.py tests/test_ctdozlite.py` | 242 | 0 | 0 | Bridge `TestClient` + SQLite cô lập + Chrome headless chặn mạng (chỉ 1 cảnh báo `httpx2` chung) |
| 5 | Desk (Rust) — 8 target offline/locked | `cd desk; cargo test --offline --locked --test api_mcp_regressions --test photo_album_regressions --test sync_photo_album_regressions --test desk_zalo_chat_ui --test citilap_multisale_sync_cache --test draft_reply_regressions --test mcp_unread_and_file_tools --test phase11_permissions_and_cache_safety -- --test-threads=1` | 73 | 0 | 0 | `api_mcp_regressions` (9), `citilap_multisale_sync_cache` (8), `desk_zalo_chat_ui` (16), `draft_reply_regressions` (10), `mcp_unread_and_file_tools` (7), `phase11_permissions_and_cache_safety` (6), `photo_album_regressions` (11), `sync_photo_album_regressions` (6) |

---

## 4. Phân tách Fixture/Mô phỏng vs Thực tế theo nền tảng

| Nền tảng | Đường xử lý thật đã kiểm (offline) | Phần dùng fixture/mô phỏng | Phần chưa kiểm chứng |
|---|---|---|---|
| **Bridge (API + DB)** | FastAPI `TestClient` (cookie jar riêng từng principal), SQLAlchemy + SQLite cô lập, auth/CSRF, RBAC Host + 2 Sale, `StaffRead`, `SyncCheckpoint`, `inbox_backfill`, `message_history`, `message_parity`, `message_semantics`, `desk_media`, `auto-bind`, `outbound-lease`, `outbound-complete`, `mark_crashed_sending_tasks_uncertain`, `resolve-uncertain`. | Nguồn trang `page_source` tổng hợp (D), fake connector đếm lượt chạy không gọi mạng (F07), tiến trình con Python giả lập connector (F09 trong `test_unified_inbox_p02_connector.py`). | PostgreSQL 16 (collation, `String(512)`, khóa đồng thời), dịch vụ nền chạy dài, tài khoản Zalo thật / profile Long. |
| **Web (`/inbox`, W)** | HTML/JS/CSS thật chạy trên Chrome headless cô lập (`P03_CHROMIUM_PATH`), nối `TestClient`/SQLite thật cho tìm kiếm lịch sử (`test_p04_search_browser.py`) và chuyển Sale A -> B -> quay lại trên **cùng một tab** (`test_p04e_acceptance.py`). | Một số ca album/tải ảnh (`test_unified_inbox_p04_browser.py`, `test_p04c_group_album_parity.py`) dùng phản hồi chặn tuyến (bật `can_quote: true` chỉ để thử UI nhảy trích dẫn); SSE giả `: ok`. | SSE trực tiếp nhiều tab, trình duyệt người dùng thật, bộ gõ tiếng Việt IME thật trên Windows, tải tệp thực trên đĩa. |
| **Desk Host / Sale (H / S)** | Logic Rust thật (`citilap_desk.rs`, `photo_album_layout.rs`, `chat.rs`, `api_mcp.rs`, `background_accounts.rs`), lưới 2×2 cho cả 4 ảnh ngang và dọc, bộ nhớ đệm/nháp/quyền đa Sale. | HTTP/Bridge response giả lập trong harness Rust; không mở cửa sổ OS/WebView2 thật. | Cửa sổ Host/Sale thật trên Windows, WebView2/DPI 125–150%, IME tiếng Việt thật, Mini PC/LAN, tắt Desk giữ connector Rust thật chạy nền. |

---

## 5. Hồ sơ bằng chứng theo mẫu Ma trận 88 (A11–A16 & F01–F10)

### 5.1. Tính năng P0.4 (A11–A16)

| Mã | Mẫu | Phiên bản UI/API/connector | Môi trường, quyền và DPI | Mong đợi | Quan sát | Kết luận | Liên kết bằng chứng |
|---|---|---|---|---|---|---|---|
| **A11** | F02 | Bridge `e6ebb58`+P0.4A–E / Desk `2bc6653`+P0.4C–E | SQLite + Chrome headless cô lập + Rust harness; Host + Sale A/B; chưa thử DPI thật | Khớp tên nguồn, tổng 25, không ghi đè biệt danh CRM, chưa biết tổng để trống (kể cả SSR), avatar tôn trọng ACL | Desk & Web API trả `member_count=25`, `customer_name="Nhóm Nguồn Đã Bù"`, `crm_alias="Biệt danh CRM A-D"`; `/inbox` SSR ẩn `#pk-group-count` khi chưa biết và hiển thị `25 thành viên` ngay khi có tổng; avatar ẩn khi thiếu quyền. | **Đạt offline** | `test_p04c_group_album_parity.py`, `test_p04d_inbox_backfill.py`, `test_p04e_acceptance.py::test_p04e_cross_package_a_to_d_backfill_visible_in_web_and_desk_plus_ssr_member_count`, `desk_zalo_chat_ui.rs` |
| **A12** | F03, F04 | Bridge `e6ebb58`+P0.4C–E / Desk `2bc6653`+P0.4C–E | SQLite + Chrome headless cô lập + Rust harness; quyền ảnh bật/tắt | Album 4 ảnh `3,1,0,2` phát lại `1` -> lưới 2×2 ổn định (cả ảnh ngang & dọc), ô 3 đúng ID; 5 & 9 ảnh qua trang không ghép sai UID; tải ảnh tôn trọng ACL và `no-store` | Thứ tự slot, chống lặp `external_msg_id`, yêu cầu khớp UID, lưới 2×2 cho cả 4 ảnh ngang và dọc trên Desk & Web, tải ảnh `cache: "no-store"` (`app.js:5563`) và ACL tải đều đạt. **Giới hạn kênh có chủ đích:** `zalo_ctdozlite` thật tắt `capabilities.quote=False` (gửi trích dẫn thuộc P1.1). | **Đạt offline (kênh Zalo chưa bật gửi trích dẫn)** | `test_p04c_group_album_parity.py`, `test_unified_inbox_p04_browser.py`, `test_p04e_acceptance.py`, `photo_album_regressions.rs`, `sync_photo_album_regressions.rs`, `desk_zalo_chat_ui.rs::desk84_group_panel_acl_and_authoritative_four_photo_album` |
| **A13** | F05 | Bridge `e6ebb58`+P0.4A–B | SQLite + Chrome headless cô lập (`TestClient`); Host + Sale | Tìm vượt 10 trang, có dấu/không dấu, bỏ qua tin thu hồi & dữ liệu cấm, nhảy `around/{id}` và quay về đúng neo trong 2 px | Tìm `"dien thoai"` qua 150 tin trả đúng 2 tin (bỏ tin thu hồi), nối trang quét trống, khôi phục vị trí neo & nháp; không lộ SĐT ẩn hay tin thu hồi. | **Đạt offline** | `test_p04_history_search.py`, `test_p04_search_browser.py`, `test_p04e_acceptance.py`, `desk_zalo_chat_ui.rs::desk_inline_find_folds_vietnamese_and_skips_recalled_messages` |
| **A14** | F05, F06 | Bridge `e6ebb58`+P0.4A–E / Desk `2bc6653` | SQLite + Chrome headless + Rust harness; 2 Sale độc lập | Mốc đọc tách riêng từng nhân viên (`StaffRead`); tìm kiếm/nhảy quanh ID không đánh dấu đã đọc; không đẩy xuống cuối khi xem lịch sử | Sale A tìm kiếm & nhảy `around/{id}` giữ `is_unread=True` cho cả Sale A và Sale B; sau khi Sale A gọi `POST /read`, Sale A thấy `False` còn Sale B vẫn thấy `True`. | **Đạt offline** | `test_p04e_acceptance.py::test_p04e_multisale_host_acl_same_recipient_unread_search_and_revocation`, `test_p04_search_browser.py`, `test_inbox_qa_unread.py`, `mcp_unread_and_file_tools.rs` |
| **A15** | F01, F05 | Bridge `e6ebb58`+P0.4B–E / Desk `2bc6653` | SQLite + Chrome headless (cùng 1 tab/context) + Rust harness; 2 Sale, 2 nick trùng ID | Nháp tách theo principal, tài khoản và hội thoại; đổi người dùng/401/403 xóa sạch nháp & chặn callback trễ; giữ nháp cùng người khi reload hoặc lỗi 500 | Cùng 1 tab: xóa khóa cũ không phạm vi, Sale A giữ nháp qua chuyển hội thoại/reload/500, chuyển sang Sale B trên cùng hội thoại không rò rỉ DOM hay `sessionStorage`, 403 xóa nháp; Rust xác nhận xóa nháp khi đổi principal. **Giới hạn kênh:** gửi trích dẫn `zalo_ctdozlite` giữ tắt (`capabilities.quote=False`). | **Đạt offline (gửi trích dẫn Zalo tắt có chủ đích)** | `test_p04e_acceptance.py::test_p04e_h1_web_browser_same_tab_multisale_draft_isolation_reload_and_access_loss`, `draft_reply_regressions.rs`, `phase11_permissions_and_cache_safety.rs` |
| **A16** | F06 | Bridge `e6ebb58`+P0.4A–E / Desk `2bc6653` | SQLite + Chrome headless + Rust harness; Host + 2 Sale độc lập | Thu hồi `read_attachments` & `view_phone` lập tức chặn lịch sử, tìm kiếm, `around/{id}`, trích dẫn (thumbnail), và cả 3 route media kèm `Cache-Control: private, no-store` cho **cả Host và Sale** | Cả Host và Sale nhận `private, no-store` + `nosniff` trên `/api/media/inbound`, `/api/media/files`, `/api/desk/v1/media/{id}/bytes`; sau thu hồi quyền Sale A, cả 3 route trả `403`, lịch sử/tìm kiếm/`around`/trích dẫn che SĐT và xóa URL tệp ngay lập tức. | **Đạt offline** | `test_p04e_acceptance.py::test_p04e_multisale_host_acl_same_recipient_unread_search_and_revocation`, `test_desk_p3_media_private.py`, `test_phase11_permissions_and_cache_safety.py`, `test_phase17a_web_sale_rbac.py`, `test_inbox_qa_attachments.py`, `phase11_permissions_and_cache_safety.rs` |

### 5.2. Bộ dữ liệu giả F01–F10 (Phân rõ P0.4 vs Giai đoạn khác & Giả lập vs Thực tế)

| Mẫu | Thuộc đợt | Trạng thái offline | Tóm tắt quan sát & bằng chứng |
|---|---|---|---|
| **F01** | P0.4 | **Đạt offline** | Nick A & Nick B cùng `tid=778899` không rò rỉ lịch sử/ảnh/nháp; Sale B bị `403` trên Nick B (`test_p04e_acceptance.py`, `test_p04_history_search.py`, `test_p04_search_browser.py`, `test_p04d_inbox_backfill.py`, `desk_zalo_chat_ui.rs`). |
| **F02** | P0.4 (A11) | **Đạt offline** | Nhóm đổi tên, tổng 25, chưa biết tổng để `None` & ẩn ở SSR, giữ biệt danh CRM, đồng bộ từ backfill D sang Web API/SSR và Desk API (`test_p04c_group_album_parity.py`, `test_p04d_inbox_backfill.py`, `test_p04e_acceptance.py`). |
| **F03** | P0.4 (A12) | **Đạt offline** | 4 ảnh slot `3,1,0,2` phát lại `1` xếp 2×2 ổn định cho cả ảnh ngang và dọc trên Desk & Web, ô 3 nhắm đúng ID (`test_p04c_group_album_parity.py`, `photo_album_regressions.rs`, `desk_zalo_chat_ui.rs`). |
| **F04** | P0.4 (A12) | **Đạt offline** | 5 và 9 ảnh qua 2 trang, ảnh tới muộn, hai UID cùng tên không ghép sai, không trùng ô (`test_p04c_group_album_parity.py`, `test_unified_inbox_p04_browser.py`, `desk_zalo_chat_ui.rs`). |
| **F05** | P0.4 (A13–A15) | **Đạt offline** | 150 tin `"điện thoại"` (đầu, giữa thu hồi, cuối) tìm `"dien thoai"` ra đúng 2 tin, khôi phục neo trong 2 px và giữ nháp, không đánh dấu đọc (`test_p04_history_search.py`, `test_p04_search_browser.py`). |
| **F06** | P0.4 (A16) | **Đạt offline** | Sale A có quyền ảnh/SĐT, Sale B không có; thu hồi quyền A giữa phiên chặn ngay lịch sử, tìm kiếm, `around`, trích dẫn, và cả 3 route file/cache (`test_p04e_acceptance.py`, `test_phase11_permissions_and_cache_safety.py`, `test_phase17a_web_sale_rbac.py`). |
| **F07** | P0.3 / P0.4E | **Đạt offline (đường lease/fencing thật + fake connector)** | `auto-bind` -> `outbound-lease` -> `outbound-complete` (biên nhận thật, lặp trả `409`); mất ACK -> `mark_crashed_sending_tasks_uncertain` -> `UNCERTAIN`, `outbound-complete` muộn `409`, nối lại `outbound-lease` trả `leased=None`, gửi lặp cùng `request_id` không tạo task mới, gửi `request_id` khác bị chặn `409`, không tự gửi lại; đối soát thủ công `resolve-uncertain` tách riêng cho Owner/Admin (`test_p04e_acceptance.py::test_p04e_h2_f07_real_lease_fencing_uncertain_no_re_lease_and_genuine_receipt`, `test_unified_inbox_p03.py`, `test_desk_meta_receipts.py`, `test_desk_fanpage_uncertain_reconcile.py`). |
| **F08** | P1.2 (ngoài P0.4) | **Đạt hồi quy nền / Chưa nghiệm thu P1.2** | Có hồi quy nền ở `test_phase17a_web_sale_rbac.py` & `check_inbox_send_races.mjs`; nghiệm thu đầy đủ B02–B04 thuộc đợt P1.2. |
| **F09** | P0.2 / P0.4E | **Mới kiểm tra tổng hợp (Python subprocess & recovery offline) — CHƯA kiểm chứng máy thật** | Tiến trình con Python giả lập trong `test_unified_inbox_p02_connector.py` + `mark_crashed_sending_tasks_uncertain` & `TestClient` nối lại trong `test_p04e_acceptance.py` xác nhận không cấp lại lease cho task `UNCERTAIN`. **Chưa kiểm chứng** tắt cửa sổ Desk thật trên Windows/Mini PC với binary connector Rust chạy nền độc lập. |
| **F10** | P1.2 (ngoài P0.4) | **Đạt hồi quy nền / Chưa nghiệm thu P1.2** | `test_phase17b_and_p1_serial_deposit.py` đạt trong bộ 242 ca; nghiệm thu đầy đủ B07 thuộc đợt P1.2. |

### 5.3. Các mục giai đoạn sau (Chưa thuộc phạm vi nghiệm thu P0.4E)
- **P1.1 (`Z01–Z09`):** Chưa nghiệm thu đầy đủ (bao gồm bật gửi trích dẫn trên `zalo_ctdozlite` khi connector hỗ trợ).
- **P1.2 (`B01–B08`):** Chưa nghiệm thu đầy đủ.
- **P2 (`D01–D02`):** Chưa kiểm chứng.

---

## 6. Chặn & Giới hạn còn tồn đọng

1. **Chặn triển khai chính thức (Production Rollout Blockers — NO-GO):**
   - **Chưa kiểm chứng PostgreSQL 16:** Toàn bộ P0.4A–E mới chạy trên SQLite tạm; chưa chạy bộ kiểm thử PostgreSQL (`String(512)` checkpoint, collation `LIKE`, khóa đồng thời).
   - **Chưa kiểm chứng Mini PC / LAN & chạy nền độc lập khi đóng Desk (A04 / F09):** Chưa xác minh đóng toàn bộ cửa sổ Desk trên Windows/Mini PC mà connector Rust thật vẫn chạy ổn định.
   - **Chưa kiểm chứng Windows WebView2 / DPI 125–150% / IME tiếng Việt thật (A01–A02):** Chỉ mới chạy Chrome headless cô lập và egui harness.
   - **Chưa kiểm chứng trên tài khoản Zalo thử nghiệm thật:** Dữ liệu hiện tại hoàn toàn tổng hợp; không chạm profile Long hoặc khách thật.
2. **Giới hạn chức năng có chủ đích trong P0.4:**
   - **Gửi trích dẫn `zalo_ctdozlite` giữ tắt (`capabilities.quote=False`, `can_quote=False`):** Do connector `ctdozlite.py` chưa hỗ trợ gửi trích dẫn thật; fixture trình duyệt P0.4B/C chỉ dùng để kiểm đường nhảy giao diện (UI harness), không phải năng lực gửi thật.

---

## 7. Quyết định tách riêng: Thử nghiệm nội bộ vs Triển khai chính thức

| Cổng quyết định | Trạng thái | Điều kiện cần hoàn tất |
|---|---|---|
| **Mở thử nghiệm nội bộ có kiểm soát (Internal Trial — tài khoản thử, KHÔNG phải khách thật)** | **CHƯA MỞ NGAY (CẦN XÁC NHẬN MÔI TRƯỜNG THỬ)** | Toàn bộ chặn mã nguồn offline (H1, H2, M1, M2, L1) đã được sửa và xanh (`242` pytest/Chrome + `73` Rust + `8` Node + Ruff `0` lỗi). Trước khi mở thử nội bộ trên máy thật, cần: (1) review độc lập xác nhận vòng sửa này, (2) chạy kiểm thử PostgreSQL trên DB thử riêng, (3) xác nhận 1 lượt trên Windows/Mini PC với tài khoản thử (tuyệt đối không chạm profile Long hay khách thật). |
| **Triển khai chính thức (Production Rollout)** | **CHẶN (NO-GO)** | Bị chặn theo cổng [ma trận 88](88-unified-inbox-parity.md) cho đến khi có đầy đủ bằng chứng thực tế trên PostgreSQL 16, Windows WebView2/DPI/IME, Mini PC/LAN (đóng Desk giữ connector chạy) và hoàn tất các đợt P1/P2 liên quan. |
