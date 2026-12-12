# CI-04E — gửi mở rộng giữ nháp khi chưa có xác nhận

Chỉ bắt đầu khi docs/38 chọn sau full validation 2 kết thúc và root chốt hashes. Hiện đây là backlog; không được sửa source/tests lúc freeze.

## Repro root

VM script TEMP extended-reply-repro.mjs, real submitExtendedHumanReply + mocked fetch:

- ok=true + delivery_status=unknown_status: composer/ảnh bị xóa, toast queued giả.
- recorded_only hoặc ignored: cùng toast queued dù không có queue xác nhận.
- blocked: root script riêng cũng cho text="", media=[]; nhánh private_reply bị chặn trả về trước khi lưu Message/Task nên mất nội dung thật. Cần giữ nháp trong trường hợp này.
- Không gọi HTTP thật. Hành vi gửi thường đã có allowedStatuses, JSON guard và toast từng status, cần dùng đúng pattern hiện có.

## Scope ngắn

- Chỉ submitExtendedHumanReply trong app.js: chỉ xử lý thành công với HTTP ok + JSON object ok===true + delivery_status string thuộc tập status hiện hỗ trợ. Missing/unknown/non-string/malformed JSON hoặc HTTP error phải giữ composer/media/saved draft/AI draft banner, báo chưa xác nhận hoặc lỗi rõ, không tự retry.
- sent/queued/uncertain giữ contract giống submit thường. failed và blocked trong handler mở rộng phải giữ composer/media/saved draft/AI banner; blocked/private_reply có thể chưa lưu gì vào DB, đã root repro + kiểm source. Không đổi handler submit thường trong task này. recorded_only/ignored có toast trung thực, không báo queued/sent.
- Giữ targetConvId capture, chống double send, không để response A ghi đè B, không xóa edits/ảnh mới thêm trong lúc chờ. overrideText/AI send không được xóa composer tùy tiện. Không đổi backend/API/direct HTTP gửi trong task này.
- Tái dùng kiểm validation/nhãn hiện có, không xây controller/registry/abstraction mới. Diff dự kiến một đoạn guard + toast branches, mở rộng một file Node test có sẵn.

## Regression cần giữ lại

- Mở rộng check_inbox_send_races.mjs bằng fixture có tùy chọn nạp real extended handler; giữ 5 checks handler thường hiện có. Không copy cả harness sang file mới hoặc thêm thư viện. Cases unknown/missing/non-string status, invalid JSON/HTTP errors, recorded_only/ignored, blocked/failed/uncertain thật, double-click, A->B, edits/ảnh mới khi pending và AI override.
- Test mới RED trước sửa, GREEN sau; rồi Node send/state/R7 checks + JS syntax, polling/draft recovery. Không full pytest lặp lại cho thay đổi chỉ JS này nếu không có source backend đổi hoặc test mới chỉ ra regression khác.

Ghi RECEIVED/READY_FOR_REVIEW CI-04E trong docs/39, dừng chờ root review. Không secrets/.env/runtime DB/live sends/worker/account flags thật/restart/deploy/commit/push/dependency/migration/subagent. Giữ mọi dirty work và source snapshot đã nghiệm thu.
