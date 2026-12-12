# CI-08C — trạng thái chăm sóc theo bằng chứng gửi thực tế

Chỉ bắt đầu khi docs/38 chọn sau CI-08B. Đây là backlog, chưa giao song song.

## Repro Codex

`tests/test_ci08c_care_delivery_status.py`: **5 failed, 1 passed in 4.72s**. Schedule snapshot QUEUED vẫn trả QUEUED dù Task/Dispatch đã SENDING, UNCERTAIN, FAILED hoặc SUCCEEDED/sent. Không phân biệt thành công có receipt và thiếu receipt.

## Scope tối thiểu

- `list_post_purchase_care_schedules`: derive status đọc từ Task key care:<id> và OutboundDispatch đúng task/account/conversation. Không sửa scheduling history, không update DB khi đọc, không thay engine/worker.
- PENDING/LEASED + queued => QUEUED; SENDING/sending => SENDING; UNCERTAIN/uncertain => UNCERTAIN; FAILED/failed => FAILED; CANCELLED_STALE/cancelled => CANCELLED; SUCCEEDED + sent + receipt ID hợp lệ không rỗng => SENT. Thiếu/mâu thuẫn bằng chứng thành công => UNCONFIRMED; không tự suy sent từ snapshot hoặc thêm ID giả.
- Bằng chứng SENDING/UNCERTAIN/thành công phải còn thấy dù schedule snapshot CANCELLED (hủy không thu hồi lần gửi đã bắt đầu). Không gán CANCELLED để che in-flight/uncertainty. Task/Dispatch sai account/conversation/source không được dùng xác nhận SENT.
- Với lịch SCHEDULED/DRAFT_CREATED/CANCELLED không có task, giữ đúng trạng thái. Lịch SENT hoặc QUEUED cũ không còn bằng chứng đủ thì UNCONFIRMED, chỉ thay projection UI/API, không sửa DB/history.
- Query Task/Dispatch theo cả batch rows (tối đa limit hiện có), đọc tươi DB kể cả Session đã cache ORM cũ, không N+1 mỗi schedule. Dùng SQLAlchemy/dict thường, không registry/class/service/framework mới. Một hàm list hiện có đủ, chỉ helper ngắn nếu thật sự giúp đọc.
- Template ai_hub retention: nhãn Việt rõ cho đang gửi/chưa rõ/thất bại/chưa đủ bằng chứng. Cho hủy lịch QUEUED/DRAFT_CREATED/SCHEDULED qua form CSRF sẵn có; không đưa nút gửi lại cho SENDING/UNCERTAIN/UNCONFIRMED. Giữ trigger draft chỉ SCHEDULED và nút mở Inbox. Không lộ lỗi transport/token/customer text.

## Kiểm chứng

- Giữ 6 reviewer cases (bao gồm đọc không mutate schedule). Bổ sung cancelled snapshot nhưng taskSENDING/UNCERTAIN; task/dispatch mismatch không xác nhận; legacy SENT không receipt => UNCONFIRMED; default không task giữ draft/scheduled; template labels + nút cancel queued + không replay controls. Fixture gọn cùng một file.
- Test mới trước; xanh rồi CI08A/CI08B/phase3 retention và API Inbox liên quan, Ruff/Mypy files đổi. Không full suite trong lượt Antigravity.
- Source retention_and_qa.py + ai_hub.html, một test file + docs. Không schema/migration/dependency.

Ghi RECEIVED/READY_FOR_REVIEW CI-08C docs/39 rồi dừng chờ review. Không secrets/.env/runtime DB/live sends/worker/account flags thật/restart/deploy/commit/push/subagent. Không tự nhận task khác.
