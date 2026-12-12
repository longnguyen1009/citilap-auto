# CI-02A — Zalo không gửi lại sau kết quả mơ hồ

Task chuẩn bị; chỉ bắt đầu khi docs/38 chỉ định CI-02A và Codex nghiệm thu CI-01. Đây là một phần backlog CI-02, không phải toàn bộ outbound safety đã đạt.

Đọc AGENTS.md, docs/37 và docs/39. Ghi RECEIVED CI-02A trước sửa; READY_FOR_REVIEW CI-02A rồi dừng. Không tự nhận task sau, không subagent.

## Lỗi đã tái hiện độc lập

`uv run pytest -q tests/test_ci02_zalo_send_uncertainty.py`: 3 FAIL. `zalo_send_message` realtime TimeoutError, uncertain=true, hoặc ok=true thiếu data đều gọi CLI gửi lần hai. Mock cả hai transport, không gửi thật. Không giảm assertion test này.

`zalo_send_image` còn fallback send-image sang send -i trên mọi lỗi, kể cả timeout sau side effect. Worker Zalo text hiện coi mọi ok=false là FAILED; image-only ambiguous cũng có thể FAILED. Cần regression chứng minh và sửa đúng UNCERTAIN.

## Phạm vi nhỏ nhất

1. `bridge/app/connectors/zalo_mcp.py`: sau realtime send attempt mơ hồ, không fallback CLI. Trả ok=false, uncertain=true với mã lỗi rõ và không lộ nội dung tin/credential. Success phải có bằng chứng hợp lệ, không chấp nhận ok=true thiếu data/message ID thành thành công giả. Giữ đường gửi CLI trực tiếp hợp lệ hiện có, không gọi AI thật.
2. Ảnh: không fallback chỉ vì send-image trả lỗi/timeout/exception/malformed result. Chỉ cân nhắc fallback khi có bằng chứng rõ lệnh chưa được thực thi (ví dụ parser báo unsupported subcommand trước dispatch); nếu không chứng minh được, bỏ fallback. Không xây exception taxonomy/service mới nếu một nhánh fail-closed đủ. CLI timeout sau send phải giữ uncertain thay lỗi chắc chắn chưa gửi.
3. `bridge/app/core/worker.py`: truyền uncertain của text/ảnh vào TaskStatus.UNCERTAIN; giữ partial send (text thành công rồi ảnh fail, ảnh đầu thành công rồi ảnh sau fail) là UNCERTAIN. Không retry, không báo SUCCEEDED khi thiếu bằng chứng gửi. Giữ idempotency/fencing/STOP_ALL/HUMAN_ACTIVE và echo ledger: kết quả mơ hồ không forget bản ghi có thể đã gửi; chắc chắn chưa gửi mới forget.
4. Tests offline: giữ 3 repro; thêm success đúng một lần, ảnh timeout không fallback, CLI timeout, worker text/image-only uncertain và partial send. Dùng fixtures có sẵn và mock transport, không framework mới. Có thể sửa fixture legacy từ success không ID sang response có ID thật giả lập, không nới safety assertion.
5. Checks scoped: pytest test mới + test_connectors_meta_zalo.py + test_zalo_pancake_and_reasoning_brain.py + test_standalone_omnichannel_sync_and_r2.py và test worker liên quan; Ruff file đổi, Mypy source đổi, JS nếu sửa JS. Không cần chạy full suite trong task; Codex chạy trước tổng kết sau các vòng.

Giữ dirty work. Không reset/stash/clean/overwrite/commit/push/restart/deploy; không .env/secrets/DB vận hành, worker/STOP/account flags, live sends, dependency hoặc migrations. Trước pytest dùng DATABASE_URL SQLite TEMP process-local và AI_PROVIDER_MODE heuristic_fallback; test có thể monkeypatch mode khi mọi upstream đều mock. Tool bị chặn thì ghi NOT RUN, không đổi quyền/né chặn.

Ghi kết quả thật, file đổi và giới hạn trong docs/39; dừng source sau READY để Codex review.

## Review giữa task — receipt validation

Codex mở rộng paramcases trong chính reviewer test: msgId bool/list/dict và data.uncertain=true dù có msgId. Độc lập **4 failed, 3 passed, 11 deselected in 10.00s** sau bản sửa đầu. `_extract_zalo_cli_msg_id` đang str() mọi kiểu thành ID nên True thành 'True', list/object cũng thành ID; nested uncertain bị bỏ qua. Giữ assertions mới; helper chỉ chấp nhận kiểu ID thật (string không rỗng hoặc integer hợp lệ không bool), không lấy ID nếu receipt báo error/ok=false/uncertain=true. Áp cùng text live/CLI/image; test cả nested receipt hiện hỗ trợ. Không dựng schema framework mới.
