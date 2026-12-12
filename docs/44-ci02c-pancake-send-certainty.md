# CI-02C — Pancake gửi có bằng chứng, không thành công giả

Chỉ bắt đầu khi docs/38 chỉ định CI-02C, sau full validation source đã chốt. Ghi RECEIVED CI-02C / READY_FOR_REVIEW CI-02C vào docs/39 rồi dừng. Không tự nhận CI-02D.

## Repro độc lập Codex

HTTP MockTransport, SQLite TEMP, gọi thật pancake_reply_conversation với connection/creds test giả lập:

- HTTP200 `{}`: ok=true, message_id=`sent_<random>` (tự chế).
- HTTP200 `{"data":{}}`: ok=true, message_id=`"None"`.
- HTTP200 `{"id":true}`: ok=true, message_id=`"True"`.
- HTTP200 HTML: ok=true, message_id=`sent_<random>`.
- ReadTimeout sau possible delivery: ok=false nhưng không có uncertain=true.

Không có mạng/khách thật. Root chưa thêm test đỏ vào repo lúc ghi vì đang freeze source/tests cho full suite. Thêm runnable regression trước sửa theo các ca này.

## Scope và nghiệm thu

1. `_pancake_request` trong `bridge/app/connectors/pancake_chat.py`: phản hồi non-JSON/malformed không success. Timeout/transport error ở write phải mang uncertainty rõ; giữ tuple contract hiện có, không đổi GET lỗi thành gửi mơ hồ. Không log/echo customer text, token, response body vào lỗi mới. Không retry hoặc transport fallback.
2. `pancake_reply_conversation`: chỉ success khi có scalar message ID thật hợp lệ (string không rỗng/int không bool), tại các envelope hiện hỗ trợ. Không tạo ID từ uuid/None/bool/list/object; respect success=false/error/uncertain ở receipt. Missing/malformed/ambiguous receipt => ok=false, uncertain=true; không ghi Message thành công giả. Rejection chắc chắn chưa gửi vẫn failure rõ. Đọc guard Account/Conversation tươi nếu cần trong scope; giữ STOP_ALL/HUMAN_ACTIVE/account ACTIVE/stop/perms hiện có, không tạo đường gửi mới.
3. Worker Pancake: propagate uncertain, exception sau attempt, malformed result, thiếu/invalid message_id vào TaskStatus.UNCERTAIN; không tự chế pk_out task ID để báo SUCCEEDED. Giữ account lock/fencing/idempotency và reconciliation/echo thực khi success. Tick sau không tự gửi lại uncertain task. Không thay Zalo/Meta đã nghiệm thu ngoài điều chỉnh fixture thực sự cần.
4. Test trước sửa: các 5 ca trên + ID list/dict + error/uncertain với ID, success ID thật, explicit rejection, worker uncertain/missing ID không retry. Tái dùng fixture sẵn có. Không copy cả bộ scaffold test Zalo; paramcases gọn, một setup worker nếu đủ. Giữ test cũ, không xfail/skip/giảm assertion.
5. Chạy test mới trước; xanh rồi regression Pancake/omnichannel/Inbox status và Ruff/Mypy file đổi. Không full suite trong lượt (Codex chạy sau nghiệm thu). Đề xuất 1 file test mới, chỉ 2 production files; native logic và diff ngắn nhất, không exception taxonomy/service/abstraction mới.

Không secrets/.env/DB vận hành/live sends/worker/STOP/account flags/restart/deploy/commit/push/dependency/migration/subagent. Tests dùng process-local SQLite TEMP + heuristic_fallback, HTTP mock; báo riêng live/PostgreSQL chưa kiểm.

## CHANGES_REQUESTED CI-02C-C1 — Codex review

Bản READY CI-02C: 15 cases PASS độc lập trong 21.98s. Codex bổ sung 4 paramcases, kết quả 4 failed, 15 passed in 25.76s:

- HTTP200 `{id: 'maybe-sent', uncertain: true, error: 'delivery unknown'}` và `{success: false, data: {uncertain: true}}` trả uncertain=false. Nhánh `if not ok` chạy trước đọc uncertainty. Ưu tiên uncertainty root/nested hoặc transport trước rejection, kể cả có error/success=false; trả mã lỗi tĩnh cho uncertain, không dump upstream error.
- Worker nhận `{}` hay `{ok: 'yes'}` phân loại FAILED thay vì UNCERTAIN. Kết quả thiếu/malformed bool `ok` không đủ bằng chứng đã bị từ chối; classify UNCERTAIN, chỉ definite `ok is False` không có ambiguity mới FAILED. Giữ exception/missing-ID/no-retry và success thật hiện có.

Sửa tối thiểu trong 2 source files, giữ 19 test cases hiện tại. Chạy test này trước, xanh rồi regression scoped 5 file như receipt, Ruff/Mypy. Không full suite hoặc abstraction mới. Ghi RECEIVED CI-02C-C1 và READY_FOR_REVIEW CI-02C-C1 vào docs/39 rồi dừng.
