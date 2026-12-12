# INBOX-QA-R4 — giờ tin nhắn UTC+7 nhất quán

ĐÃ GIAO sau Codex nghiệm thu R3: 21 pytest AI/guardrail/fail-closed PASS; Ruff app/tests PASS, Mypy 65 files PASS, JS syntax và Node races PASS. Chỉ sửa R4 bên dưới.

Đã thấy cùng hội thoại test trên Facebook hiển thị 07:xx, Bridge hiển thị 00:xx. Source xác nhận: routes_ui.py/routes_ops.py dùng created_at.strftime trực tiếp và app.js lấy slice của chuỗi ISO, không đổi UTC sang giờ Việt Nam.

Repro độc lập `uv run pytest -q tests/test_inbox_qa_timezone.py`: FAIL, API `/api/inbox/live` trả `23:30 28/11` cho datetime UTC thay vì `06:30 29/11`. Test SQLite offline, giữ kỳ vọng và sửa source.

Phạm vi nhỏ: chỉ hiển thị timestamp Inbox (SSR danh sách, API live, stream chính/modal, notes và giờ draft nếu có). Giữ DB/audit/task timestamp UTC, không sửa dữ liệu cũ, không đổi giờ hệ thống hay lịch account.

1. Dùng stdlib datetime phía Python và Intl.DateTimeFormat phía JS, giờ hiển thị cố định Asia/Bangkok/UTC+7 theo môi trường người dùng. Tận dụng helper chung nếu đã có; tránh dependency/thư viện ngày giờ mới.
2. Datetime naive từ SQLite được hiểu là UTC theo contract models; datetime có offset phải đổi đúng một lần. Giữ sort theo thời điểm thật, không sort theo chuỗi đã format. Chuỗi rỗng/sai không được hiện Invalid Date hay làm crash UI.
3. Regression nhỏ cho UTC, naive UTC, +07 sẵn, qua nửa đêm/qua tháng và input lỗi. Kiểm output SSR/API và helper JS thực tế; giữ các checks race hiện có.
4. Chạy tests liên quan và lint/type/JS syntax file đổi, ghi READY_FOR_REVIEW INBOX-QA-R4 docs/23 rồi dừng. Không refactor ngoài inbox, không feature khác.

Giữ AGENTS.md và sửa trước. Không .env/secrets/DB vận hành/live sends/worker/migration/commit/push/dependency/subagent.
