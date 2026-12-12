# CI-02B — Director không bypass HUMAN_ACTIVE và dispatch safety

Chỉ bắt đầu sau Codex nghiệm thu CI-02A và docs/38 chỉ định CI-02B. Đọc AGENTS.md, docs/37; ghi RECEIVED/READY_FOR_REVIEW CI-02B vào docs/39 rồi dừng.

## Repro đã có

`uv run pytest -q tests/test_ci02b_director_handoff.py`: 1 FAIL. Director thật gọi meta_page_reply_or_post/reply_messenger ở FULL_AUTO vẫn gọi Meta graph mock khi conversation HUMAN_ACTIVE. Account ACTIVE, STOP_ALL FALSE trong DB test. Không gửi thật.

## Công việc

1. Rà đường tool Director trực tiếp gửi Meta/Zalo/Pancake: target phải resolve đúng account/connection/thread thật, account ACTIVE/không stop, hội thoại không HUMAN_ACTIVE. Không tin stale ORM object; kiểm đường execute_tool và approve_and_execute_decision/cycle. Không cho FULL_AUTO hoặc owner approve bỏ qua human takeover.
2. Tái dùng pipeline Task/dispatch hiện có cho AI messaging nếu đủ giữ truth guardrail, audit/idempotency và fencing. Không tạo transport/lock/state-machine mới, không gọi đường HUMAN để lách human takeover, không tạo thread giả từ target tùy ý. Nếu chưa có đường gửi an toàn cho raw message tool, trả kết quả bị chặn rõ lý do và hướng sang workflow đã có thay vì gọi raw send. Không mở đường nhận LLM giá/spec tự do thành tin đã duyệt. Báo đúng queued/blocked, không gọi queued là sent.
3. Phạm vi đầu: Meta reply_messenger và Zalo send_message_safe. Rà Pancake cũng không làm yếu guard có sẵn. Tool post/comment trực tiếp nếu chưa có fencing/guardrail phải báo finding/chặn path không đủ bằng chứng, không tăng khả năng outbound. Giữ worker gửi tay và connector API hiện có trong phạm vi được test; không tự viết lại toàn hệ thống.
4. Giữ reviewer repro. Thêm vài ca: HUMAN_ACTIVE, account stopped/inactive/missing, thread/connection mismatch hoặc chưa có local thread, STOP_ALL; đường cho phép nếu có phải queue AI qua dispatcher (transport mock xác nhận không có raw bypass) và audit đúng. Approval/cycle không báo delivered giả. Mock toàn upstream, không browser thật/khách thật.
5. Chạy test mới trước; chỉ khi xanh mới chạy regression director/followups/connectors liên quan. Ruff/Mypy file đổi. Không full suite trong lượt; Codex chạy tổng sau khi source ổn. Không giảm assertion cũ, không skip để xanh.

Giữ dirty work và mọi invariant AGENTS.md. Không secrets/.env/DB vận hành, worker/STOP/account flags/live sends/restart/deploy/commit/push/dependency/migration/subagent. Tests process-local TEMP SQLite và heuristic_fallback, upstream fake. Báo giới hạn chưa live/PostgreSQL.

## Review giữa task — giữ diff nhỏ

Nếu chọn fail-closed và mọi raw tool đều bị chặn vô điều kiện, không cần thêm hàng trăm dòng resolver/validate connection/account/thread chỉ để cuối cùng luôn trả blocked. Chặn sớm bằng một nhánh set tool-name + error/delivery_status/recommended_workflow có sẵn; không đọc/decrypt credentials hoặc thêm lớp/helper cho đường gửi chưa tồn tại. Bỏ raw dispatch branches, giữ worker guarded hiện có. Tests tập trung không có send/task mới, result blocked, approval/cycle không báo sent; không tạo hàng loạt kỳ vọng lỗi nội bộ chỉ để hợp thức hóa scaffold. Giữ nguyên assertion reviewer ban đầu. Nếu thực sự tái dùng Task pipeline cho đường allowed thì phải giữ validation tương ứng, không đơn giản hóa mất bảo vệ.
