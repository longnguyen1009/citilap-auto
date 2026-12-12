# CI-04F — định tuyến Meta/Pancake theo hội thoại, không theo tên account

Chỉ bắt đầu khi docs/38 chọn sau CI04E. Không làm song song source task.

## Repro độc lập Codex

`tests/test_ci04f_connector_routing.py`: **3 failed in 5.37s**. Account FANPAGE id custom_fanpage (không prefix acc_meta_/acc_pancake_), Task HUMAN/MESSENGER_SEND, conversation thread lần lượt meta_msg:, meta_cmt:, pancake:. Worker trả DEFERRED_NO_BROWSER_PAGE thay vì gọi connector dispatcher, dù đã đủ dữ liệu API. Transport được intercept, không gửi thật. Đây là tests mới sau full531 PASS, chưa sửa; không claim current repo full xanh.

## Scope tối thiểu

- `worker.py::run_account_tick`: nhận diện canonical API thread từ target thật trong Task payload/Conversation để vào connector dispatcher; không đòi prefix account.id cho Meta/Pancake. Giữ hỗ trợ legacy acc_meta_/acc_pancake_ và ChannelType.ZALO hiện có. Không suy Zalo chỉ từ string prefix khi account channel sai.
- Trong `_execute_connector_outbound_task`, giữ routing Meta hiện đã biết meta_msg:/meta_cmt:, Pancake chỉ khi canonical pancake: hoặc legacy account Pancake hợp lệ. Không để thread/connector lạ rơi mặc định vào Pancake gửi nhầm. Lỗi trước attempt là fail closed rõ, không fake success/receipt, không gọi transport fallback.
- `routes_ops.py` các điều kiện immediate/background tick sau human reply và AI handoff: cùng nhận diện thread chuẩn kể cả account custom id. `_resolve_conversation_inbox_type` đã hỗ trợ canonical prefixes, KHÔNG viết lại resolver này hay tạo registry mới. Chỉ chỉnh điều kiện đang lệch.
- Có thể dùng một helper điều kiện ngắn dùng thật tại nhiều chỗ nếu giảm lặp; không config/registry/service/class/abstraction cho tương lai. Dùng code/metadata hiện có.
- Giữ AccountLock/fencing/task leasing/STOP_ALL/ACTIVE/stop/HUMAN_ACTIVE/AI truth/UNCERTAIN và connector permission validation. Không bỏ guards để test routing PASS, không mở browser hoặc gửi live.

## Kiểm chứng

- Giữ 3 reviewer cases. Bổ sung đường API canonical custom account queue + tick đúng, legacy routes vẫn chạy, Zalo giữ behavior, PERSONAL browser thread vẫn defer khi thiếu page; unknown direct connector target không gọi Pancake.
- Test mới trước; xanh rồi test_connectors_meta_zalo.py, test_pancake_chat_connector.py, CI02A/CI02C uncertainty, test_inbox_r1_status.py và test_inbox_ux_fixes_v24.py. Ruff/Mypy files đổi + JS existing checks nếu thật sự có JS đổi (dự kiến không).
- Source dự kiến worker.py + routes_ops.py, một test file gọn; dùng fixture có sẵn, không copy cả connector scaffold. Không full suite lúc Antigravity sửa; root quyết định kiểm rộng sau review.

Ghi RECEIVED/READY_FOR_REVIEW CI04F docs/39 rồi dừng. Không secrets/.env/runtime DB/live sends/worker/account flags thật/restart/deploy/commit/push/dependency/migration/subagent. Giữ dirty work, tests và reviewer fixes trước đó.
