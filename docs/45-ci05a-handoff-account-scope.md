# CI-05A — quyền AI theo hội thoại, giữ trần quyền account

Chỉ bắt đầu khi docs/38 chọn task này sau nghiệm thu CI-02C-C1. Không tự nhận từ backlog.

## Repro Codex

`tests/test_ci05a_handoff_account_scope.py`: 2 failed in 5.30s. Gọi endpoint thật với DB TEMP, không có customer message, bỏ qua CSRF riêng trong unit repro: chuyển 1 conversation từ HUMAN_ACTIVE sang AI_AUTO làm account HUMAN_ONLY hoặc AI_DRAFT đổi thành AI_AUTO. Đây là thay đổi quyền toàn account từ thao tác cấp hội thoại; có thể mở tự động cho hội thoại khác. Không có mạng hoặc DB vận hành.

## Scope tối thiểu

- `routes_ops.py` endpoint set-handoff: bỏ tự promote `Account.messenger_mode`; chỉ đổi hội thoại được chọn. Giữ account-level settings làm nơi bật quyền AI toàn account. Không xóa khả năng AI_AUTO khi account đã được bật rõ ràng.
- Dùng query có `populate_existing=True` và row lock hiện có SQLAlchemy để lấy Conversation mới trước khi tăng handoff_version; không dùng bản ORM stale để ghi đè version. Xác thực handoff_state thuộc các giá trị route hỗ trợ, trả 400 trước mutation nếu sai.
- `inbox_pro.py::trigger_ai_for_inbound_conversation` cũng tự promote account AI_DRAFT thành AI_AUTO (khoảng 1409); account HUMAN_ONLY vẫn tạo Task AI. Bỏ promote tại helper này, fail closed nhánh AI_AUTO nếu account không AI_AUTO; đọc Account/Conversation tươi. Giữ trigger AI_DRAFT hiện có. Khi account và conversation đều AI_AUTO, READY, đủ điều kiện: vẫn tạo Task AI qua luồng guard có sẵn. Không thêm bypass hoặc gửi trực tiếp.
- Giữ CSRF/auth, STOP_ALL, HUMAN_ACTIVE takeover/cancel pending tasks và các kiểm guard downstream.

## Tests và nghiệm thu

- Giữ 4 reviewer regressions (route + inbound helper: 4 failed in 7.56s). Thêm ca account đã AI_AUTO giữ queue hoạt động, invalid state không mutate/version bump và stale identity-map không làm version lùi. Tái dùng fixture; một file test gọn.
- `test_inbox_ux_fixes_v24.py::test_ai_auto_and_ai_draft_trigger_on_handoff_switch` đang chủ ý kỳ vọng account promote. Cập nhật đúng contract mới: bước AI_DRAFT vẫn chạy; trước bước positive AI_AUTO, fixture bật account AI_AUTO rõ ràng (không nhờ route tự bật). Không bỏ assertion về task/draft. Thêm negative covered trong reviewer test, không weaken guard.
- HTTP auth/CSRF regression sẵn có phải xanh; unit repro bỏ qua CSRF không thay chứng cứ kiểm HTTP.
- Chạy test mới trước, xanh rồi test_inbox_ux_fixes_v24.py + test_r1_director_and_followups_trust_boundary.py + test_r2_approval_audit_and_concurrency.py + các test takeover/handoff liên quan, Ruff/Mypy files đổi, Node state-races. Không full suite lúc Antigravity sửa.
- Chỉ source route + helper inbox_pro + 2 test files cần thiết + docs; diff ngắn, không framework/service/config/abstraction mới. Không frontend nếu contract JSON không đổi.

Ghi RECEIVED CI-05A, READY_FOR_REVIEW CI-05A trong docs/39 rồi dừng chờ Codex review. Không secrets/.env/DB vận hành/live sends/worker/account flags thật/restart/deploy/commit/push/dependency/migration/subagent. Mọi thao tác account trong tests chỉ DB TEMP.
