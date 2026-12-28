# P3.5 — Phối hợp nhiều Sale

ChatGPT tiếp tục từ bản P2.1 đã được duyệt tại `ctx_b925ec73506b`. HEAD gốc `96e303d`, Desk `4884522`. Danh sách thay đổi đầu lượt ở `%TEMP%/p35-start.txt`. Gemini Neon Medium duyệt offline tại `ctx_88486526859e` sau khi chạy lại các lệnh bên dưới với cùng kết quả. Hai lưu ý thấp gồm phiên bản nháp Desk có thể thay đổi theo cập nhật nền sau 409 và hiện diện chưa đồng bộ giữa nhiều tiến trình.

## Hợp đồng và phạm vi

- Bridge dùng `guard_reply_versions` trong `app/core/desk_collab.py` và hai route `routes_desk.py`, `routes_ops.py`. Trước khi tạo lệnh trả lời, kiểm tra phiên bản nội dung, bàn giao và người phụ trách. SQLite dùng UPDATE có điều kiện để giữ khóa ghi, PostgreSQL dùng khóa dòng. Tin riêng kiểm tra lại phiên bản sau khi lấy AccountLock. Giữ cơ chế phát lại cùng ID của Desk.
- Web `app/web/static/app.js` và Desk `src/citilap_bridge.rs` gắn `expected_context_version` và `expected_handoff_version` với nháp trả lời thông thường. Web bổ sung hai trường form tùy chọn. Client cũ bỏ qua phiên bản không thể phát hiện thay đổi từ lúc người dùng bắt đầu soạn. `expected_unread_version` thuộc lệnh xác nhận đọc cá nhân, không dùng để phân xử quyền gửi. Giữ nhật ký nhận việc hiện có.
- Desk `src/gui/citilap_desk.rs`, Web và Bridge thử chu kỳ báo đang xem 15 giây, hết hạn hiện diện và phiên online sau 45 giây, đang gõ 5 giây. Tách theo tab hoặc phiên, gộp hiển thị theo nhân viên. `app/autosale/closing_suite.py` giữ định dạng danh sách tab Web. Tín hiệu không mang nội dung nháp. Trạng thái tạm lưu trong tiến trình, chưa xác minh nhiều tiến trình.
- Không thêm migration hay cờ bật. Cần dùng đồng bộ bản mới của Bridge và giao diện để kiểm tra đầy đủ phiên bản. Khi quay lui, giữ DB, lịch sử, nhật ký và hàng đợi, dừng gửi đồng thời cho tới khi đối soát xong. Không tự thử lại UNCERTAIN.

## Kiểm thử trên Windows, dữ liệu cô lập

- T08 và T09 trong `tests/test_phase17a_web_sale_rbac.py` dùng đồng hồ giả lập, HTTP TestClient, hai phiên SQLAlchemy đồng thời trên SQLite tạm. Kiểm tra hai ID khác nhau, phát lại cùng ID, người đang gõ mất quyền phụ trách, log người nhận và mốc đọc độc lập. Quan sát một lệnh duy nhất trong DB. Chưa xác nhận vận chuyển thực tế.
- Lần đầu 2 ca SLA lỗi vì thời gian giả lập vượt 45 giây mà không có heartbeat. Các fixture Phase 3, 5, 14 nay tiến thời gian hoạt động cùng đồng hồ SLA và kiểm tra riêng hết hạn. Giữ nguyên mốc 180 giây và số hội thoại phải xoay. Lần đầu Desk phát thêm lệnh hiện diện khi vẽ, làm hỏng ca cảnh báo hủy UNCERTAIN. Đã trì hoãn nhịp định kỳ đầu tiên sau khi mở và chạy lại.
- Bridge 44 đạt, 0 lỗi, 0 bỏ qua, 1 cảnh báo Starlette. Web parity 17/17, state races 11/11, Ruff và cú pháp JS đạt. Desk debug 91/91, invariants 13/13, rules 8/8. Các lệnh này thoát 0. Mypy thoát 1 với 4 lỗi có trước ở ctdozlite.py 1560/1570, customer_profiles.py 354, routes_connections.py 1015.
- Source chưa commit. Chỉ build kiểm thử Desk debug. Không thay đổi bản đang chạy. UI kiểm tra Chromium cô lập và mô phỏng Desk, chưa nghiệm thu thao tác thật. Chưa thử PostgreSQL, LAN, nhiều máy, mất ACK trên kênh thật hay gửi tin khách hàng.

~~~powershell
# bridge
uv run --offline pytest -q --tb=short tests/test_phase17a_web_sale_rbac.py tests/test_phase2_rbac_and_presence.py tests/test_phase3_routing_sla_nightshift.py tests/test_phase5_multisale_concurrency.py tests/test_phase8_web_inbox_assign_and_relay.py tests/test_desk_api.py tests/test_closing_suite_v22.py tests/test_inbox_qa_unread.py tests/test_p2_1_sale_layout_and_crm.py tests/test_p3_3_replay.py tests/test_desk_durable_sync.py tests/test_inbox_headless_layout.py tests/test_phase14_connector_ai_and_single_owner.py::test_sticky_30d_expertise_load_revoked_skip_and_180s_rotation_competing_guard tests/check_inbox_mobile.py
uv run --offline ruff check app/core/desk_collab.py app/api/routes_ops.py app/api/routes_desk.py app/autosale/closing_suite.py tests/test_phase17a_web_sale_rbac.py tests/check_inbox_mobile.py tests/test_phase3_routing_sla_nightshift.py tests/test_phase5_multisale_concurrency.py tests/test_phase14_connector_ai_and_single_owner.py
node --check app/web/static/app.js
node tests/test_inbox_web_zalo_parity.mjs
node tests/check_inbox_state_races.mjs
uv run --offline mypy app

# desk
$env:CMAKE_POLICY_VERSION_MINIMUM='3.5'
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
cargo test --locked --offline --test desk_safety --test desk_p2_1_layout_and_crm --test desk_ui_transport_regressions --test phase11_permissions_and_cache_safety --test citilap_multisale_sync_cache --test desk_p1_p2_sync --test zalo_push_queue_regressions
~~~
