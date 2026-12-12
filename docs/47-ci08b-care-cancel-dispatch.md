# CI-08B — hủy lịch chăm sóc phải dừng task chưa gửi

Chỉ bắt đầu khi docs/38 chỉ định sau CI-08A. Không làm song song, không tự nhận.

## Repro Codex

`tests/test_ci08b_care_cancel_dispatch.py`: **2 failed, 2 passed in 7.24s**. Hàm cancel_post_purchase_care chỉ đổi schedule thành CANCELLED, Task PENDING/LEASED và Dispatch queued vẫn còn đủ điều kiện gửi. SENDING/UNCERTAIN hiện giữ nguyên, cần bảo toàn.

## Scope tối thiểu

- Trong cancel_post_purchase_care, hủy Task cùng idempotency_key care:<schedule.id> với điều kiện status PENDING/LEASED tại câu UPDATE, dùng CANCELLED_STALE hiện có. Cập nhật OutboundDispatch queued thành cancelled chỉ cho task đã hủy đúng. Giữ account/conversation identity, không tác động lịch/task khác.
- Đọc tươi/serialize schedule theo cách CI08A đã có để cancel không race với queue force. Các cập nhật schedule/task/dispatch trong cùng transaction. Tái dùng pattern native conditional UPDATE trong followups.py, không gọi private helper sai loại key, không tạo generic service.
- Tuyệt đối không đổi SENDING, UNCERTAIN, SUCCEEDED, FAILED thành trạng thái cho phép replay. Nếu gửi đã bắt đầu, không hứa thu hồi; giữ bằng chứng task/dispatch thật. Không thay retry hay worker/lock/fencing.
- Mặc định draft và hủy schedule chưa có task vẫn làm việc; gọi cancel hai lần idempotent. Không sửa lịch/DB vận hành cũ.

## Kiểm chứng

- Giữ 4 reviewer paramcases. Bổ sung stale Session khi task đã chuyển SENDING trong DB trước cancel; task/lịch khác không ảnh hưởng, cancel lặp, schedule không task. Kiểm queued task đã hủy không được lease lại bằng hàm engine hiện có.
- Test mới trước; xanh rồi CI08A + phase3_retention_and_qa_v23 + followups/R2 concurrency liên quan, Ruff/Mypy file đổi. Không full suite lúc Antigravity sửa.
- Chỉ retention_and_qa.py, một file test mới và docs; UI chỉ thêm nếu cần diễn đạt rõ hủy không thu hồi tin đang gửi, không viết lại toàn bộ panel. Đối soát trạng thái care theo dispatch là CI08C riêng, chưa claim end-to-end.

Ghi RECEIVED/READY_FOR_REVIEW CI-08B trong docs/39 rồi dừng chờ review. Không secrets/.env/runtime DB/live sends/worker/account flags thật/restart/deploy/commit/push/dependency/migration/subagent.
