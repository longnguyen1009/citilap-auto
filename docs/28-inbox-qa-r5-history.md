# INBOX-QA-R5 — hội thoại dài mất tin mới

Codex nghiệm thu độc lập R1–R4: targeted pytest, Node race checks, Ruff app/tests, Mypy và JS syntax đều PASS. Full suite đang kết thúc; chưa restart Bridge.

Repro mới: `uv run pytest -q tests/test_inbox_qa_history.py` FAIL. Với 125 tin, `/api/chat/{id}/messages` trả 000..099 thay vì 025..124. Source query `.order_by(Message.created_at.asc()).limit(100)` lấy tin cũ nhất, làm tin mới biến mất ở cả stream và modal.

Yêu cầu R5, phạm vi lịch sử Inbox:

1. Default trả 100 tin mới nhất, render theo thứ tự tăng dần. Thứ tự ổn định khi timestamp trùng bằng khóa `(created_at, id)`.
2. Cho phép xem tin cũ bằng cursor giới hạn theo conversation (không OFFSET, không trả dữ liệu conversation khác). Trả `has_more` và cursor rõ ràng; cursor sai trả lỗi validation, không 500. API vẫn tương thích client cũ.
3. UI tối thiểu cho xem tin cũ ở main stream và modal, giữ vị trí cuộn khi prepend; không nhân đôi tin. Polling không làm biến mất phần lịch sử đã tải. Mọi async response phải khớp conversation hiện tại, đổi khách hoặc đóng modal khi tải không được ghi đè. Dùng DOM/text node, giữ xử lý attachment/status hiện có. Không tải toàn bộ DB một lần.
4. Giữ repro gốc, thêm regression offline cho trang cũ, timestamp trùng, cursor sai/khác conversation, không thiếu/trùng qua nhiều trang; Node check nhỏ cho đổi khách khi load cũ/polling nếu có logic mới.
5. Chạy checks liên quan, lint/type/syntax; ghi READY_FOR_REVIEW INBOX-QA-R5 vào docs/23-inbox-live-qa.md rồi dừng sửa để Codex nghiệm thu.

Giữ AGENTS.md và toàn bộ sửa R1–R4/user. Không live sends, DB vận hành, .env/secrets, worker restart, dependency, migration, commit/push, subagent. Không refactor ngoài Inbox.
