# Roadmap Inbox hợp nhất CitiLap Desk

## Mục tiêu

Đưa Zalo cá nhân, Fanpage Messenger, Messenger cá nhân, Pancake, TikTok, Website và Chatwoot vào một Desk duy nhất. Danh sách hội thoại xếp chung theo hoạt động mới nhất. Mỗi hội thoại vẫn giữ kênh, tài khoản, mã luồng và quyền gửi gốc.

ctdozlite cung cấp lớp giao diện desktop, thao tác và thành phần hiển thị. CitiLap Bridge giữ nguồn sự thật cho hội thoại, tin nhắn, quyền gửi, catalog, AI, khóa tài khoản và đối soát biên nhận.

## Nguyên tắc chốt

1. Trộn danh sách theo thời gian và bộ lọc chung. Không tự gộp hai luồng chỉ vì trùng tên, số điện thoại hoặc nội dung.
2. `Conversation` là đơn vị định tuyến gửi. `CustomerProfile` và liên kết danh tính là lớp tham chiếu riêng, có bằng chứng và trạng thái xác nhận.
3. Mọi tin vào đi qua một chuẩn sự kiện. Chuẩn phải giữ `provider`, `connection_id`, `account_id`, `external_thread_id`, `external_msg_id`, người gửi, loại luồng, loại nội dung, thời gian và metadata gốc.
4. Bridge là nguồn sự thật. SQLite cục bộ của ctdozlite giữ cache Zalo và trạng thái native, không quyết định dữ liệu Desk.
5. Gửi tin dùng chung `Task`/`OutboundDispatch`, idempotency, `AccountLock`, `STOP_ALL`, `ACTIVE`, `HUMAN_ACTIVE` và `UNCERTAIN`. Kết quả mơ hồ giữ nguyên để đối soát.
6. AI chỉ đọc lịch sử hợp lệ và không vượt quyền bàn giao. Lịch sử nhập cũ không kích hoạt trả lời tự động.

## Hiện trạng đã xác nhận

### Bridge

- `Conversation`, `Message`, `ConversationContext`, `MessageContent`, `ExternalConnection` và `ConversationInboxState` đã có nền tảng chung trong `bridge/app/core/models.py`.
- `/api/desk/v1` đã có bootstrap, danh sách luồng, lịch sử, gửi, handoff, tag, note, outcome, media, catalog, Spec-Card, Zalo push và SSE trong `bridge/app/api/routes_desk.py`.
- Inbox V6 đã có cursor `before`/`after`, overlap, `latest_cursor`, `has_more`, delivery updates, unread version và SSE trong `bridge/app/api/routes_ops.py`.
- Desk đang tự có định tuyến và DTO riêng. Đây là nguồn lệch với Inbox V6.

### ctdozlite Desk

- `desk/src/gui/citilap_desk.rs` đã có layout ba cột, bộ lọc kênh, tìm kiếm, AI draft, CRM, catalog, media, note, outcome và composer.
- `desk/src/citilap_bridge.rs` đã có HTTP client, SSE watcher, realtime bump và push sự kiện Zalo.
- `desk/src/gui/theme.rs`, `workspace.rs`, `messages.rs`, `attachments.rs`, `modals.rs` có nhiều thành phần dùng lại được cho stream, scroll, markdown, avatar, media, clipboard, popup và keyboard.
- Desk vẫn tách `ZaloNative` và `Omnichannel`. Message DTO còn thiếu timestamp, attachment, quote, delivery và capability. STOP_ALL mới hiện banner. Draft bị xóa trước khi xác nhận gửi. SSE chưa resume bằng sequence.

### Bằng chứng audit

- Astra rà backend và nêu sáu rủi ro ở `connectors/oa_tiktok.py:850-872`, `transport/chatwoot.py:910-920`, `api/routes_desk.py:153-167`, `api/routes_ops.py:2318-2328`, `routes_desk.py:421-422`, `routes_desk.py:494-510`, `routes_desk.py:552-572` và `routes_desk.py:301-429`.
- Gemini Neon rà UI và nêu các điểm phụ thuộc Zalo tại `desk/src/gui/citilap_desk.rs:14-18`, `185-232`, `948-1155`, `1454-1505`, `1616-1676`, `desk/src/citilap_bridge.rs:367-588`.
- Bộ kiểm tra offline liên quan đã chạy `86 passed, 1 skipped, 1 warning` gồm Desk, ctdozlite, history cursor, polling, realtime, Zalo uncertainty, Pancake certainty và migrations. Đây là bằng chứng mã hiện tại, chưa phải chấp nhận kênh thật.
- `desk/scripts/check_invariants.py` hiện còn fail R6 với 1.270 comment so với giới hạn 1.238 và R7 với 35 timer so với giới hạn 33. Đây là baseline hiện tại cần xử lý trong P2, chưa gán cho thay đổi của roadmap.

## Kiến trúc đích

### Một luồng dữ liệu

```text
Provider adapter
  -> Normalized inbound event
  -> receipt and dedup ledger
  -> Conversation + Message + semantic metadata
  -> Inbox projection and event sequence
  -> Desk API
  -> ctdozlite UI
```

Outbound đi theo chiều ngược lại qua `Task` và connector tương ứng. UI không gọi connector trực tiếp.

### Hợp đồng hội thoại

Mỗi row hội thoại cần có `conversation_id`, `customer_display`, `channel`, `account`, `peer_kind`, `thread_type`, `last_message`, `last_sender_origin`, `last_message_at`, `unread_count`, `handoff_state`, `lead_outcome`, `tags`, `capabilities`, `delivery_health` và `source_refs`.

Mỗi message cần có `id`, `external_msg_id`, `created_at_ms`, `sender`, `sender_origin`, `content_kind`, `content_text`, `attachments`, `reply_to`, `delivery_status`, `delivery_error`, `is_historical`, `source_provider` và `raw_ref` đã được lọc bí mật.

### Nhận diện khách

Tạo lớp `CustomerIdentityLink` ở giai đoạn sau để liên kết các conversation khi có bằng chứng. Link có `method`, `confidence`, `evidence`, `verified_by`, `verified_at` và trạng thái `PROPOSED`, `VERIFIED`, `REJECTED`. Luồng gửi vẫn dùng conversation gốc.

## Pha triển khai

### P0 — Chuẩn hóa hợp đồng và khóa an toàn

**Mục tiêu** là dùng một nguồn query, message history, delivery state và event sequence cho Inbox web và Desk.

- Tách hàm query/list/history/delivery dùng chung khỏi `routes_ops.py` để `routes_desk.py` gọi cùng hợp đồng.
- Thay offset list của Desk bằng cursor ổn định. Giữ tương thích response hiện có trong một khoảng chuyển tiếp.
- Bổ sung `capabilities`, `account`, `peer_kind`, `thread_type`, `source_refs` và `delivery` vào DTO Desk.
- Sửa mark-read và handoff để kiểm `unread_version` và `handoff_version` như Inbox V6.
- Chuẩn hóa routing bằng capability và `external_thread_id`. Không chọn connector theo prefix account đơn lẻ. TikTok chưa có đường gửi thì trả capability `send_text=false` và không tạo task.
- Chặn mọi nút gửi, duyệt draft, nhắn riêng và Spec-Card khi `STOP_ALL`, kết nối mất, account không `ACTIVE` hoặc conversation `HUMAN_ACTIVE` không cho AI.
- Giữ draft theo `conversation_id`, restore khi HTTP lỗi, timeout hoặc `UNCERTAIN`.

**Nghiệm thu P0**

- Test tab cũ đánh dấu đọc trả conflict và không làm mất unread mới.
- Test account Meta tùy chỉnh, TikTok thiếu connector và hai account cùng provider.
- Test STOP_ALL/HUMAN_ACTIVE không phát lệnh gửi.
- Test gửi lỗi không mất draft và `UNCERTAIN` không retry.

### P1 — Nhập tin và dedup đa nguồn

**Mục tiêu** là mọi provider đổ vào cùng event contract mà không tạo luồng hoặc tin trùng.

- Lập registry adapter gồm Zalo ctdozlite, Meta, Pancake, TikTok, Website và Chatwoot.
- Dùng receipt ledger theo connection, thread, external message và source event. Giữ raw provider reference để đối soát.
- Sửa TikTok chọn đúng `ExternalConnection`. Chatwoot history phải ánh xạ đúng account và conversation.
- Xử lý Meta/Pancake đến lệch thứ tự bằng external thread evidence. Không gộp bằng tên hoặc text.
- Đường Zalo push và poll dùng cùng dedup key. Tin lịch sử đặt `is_historical` và không mở AI task.
- Giữ sender identity, group type, media kind, caption và quote metadata.

**Nghiệm thu P1**

- 501 conversation vẫn giữ row cuối đúng sau filter.
- 301 message cùng timestamp phân trang không lặp hoặc mất.
- Meta/Pancake đảo thứ tự event vẫn một conversation.
- Zalo push và poll cùng một tin chỉ tạo một Message.
- Chatwoot, TikTok và account mapping có fixture riêng.

### P2 — Desk UI hợp nhất

**Mục tiêu** là ctdozlite hiển thị mọi kênh bằng một workspace, không coi Zalo là model trung tâm.

- Giữ theme, layout ba cột, stream scroll, markdown, avatar, media viewer, clipboard và keyboard từ ctdozlite.
- Tách `DeskMessage` khỏi `ChatMessage` Zalo. Render text, image, video, file, sticker, location, link, quote, date divider và delivery state.
- Sidebar hiển thị channel, account/Page, peer kind, sender origin, unread, SLA, tag và trạng thái kết nối.
- Bổ sung filter account, channel, peer, handoff, outcome, unread và tìm kiếm không dấu.
- Composer có quick reply, emoji, Ctrl+V, drag-drop, attachment preview, quote reply và draft theo conversation.
- Khi cửa sổ hẹp, thu gọn panel phải thành drawer. Giữ stream và composer dùng được ở 480px.
- Realtime bump cập nhật list, message, popup, âm thanh theo cài đặt và badge tổng unread đa kênh.
- Giữ QR, đổi nick và gọi Zalo trong drawer/modal phụ. Không rời khỏi workspace để xem trạng thái kênh.

**Nghiệm thu P2**

- Fixture năm kênh xen kẽ hiển thị đúng thứ tự và nhãn nguồn.
- Media, quote, date divider và delivery state render không panic.
- 480, 880, 1280 và 1600px giữ composer trong vùng trung tâm.
- Lỗi gửi giữ draft. STOP_ALL khóa đúng control.
- SSE chunk, reconnect, sequence resume và duplicate event không tạo row lặp.

### P3 — Gửi đa kênh và trợ lý Sale

**Mục tiêu** là một composer nhưng capability rõ theo kênh.

- Capability quyết định text, media, quote, private reply, reaction, read receipt và call.
- Tất cả gửi đi qua một dispatcher. UI nhận `queued`, `sending`, `sent`, `failed`, `blocked`, `uncertain` cùng external receipt.
- Media path dùng MediaAsset/Spec-Card và connector capability. Không tự chuyển ảnh thành text giả khi kênh không hỗ trợ.
- AI draft dùng cùng message context, catalog truth và handoff lock. Không gửi AI khi `HUMAN_ACTIVE`.
- Private reply từ comment chỉ xuất hiện khi source ref còn khớp message customer cuối.

**Nghiệm thu P3**

- Mỗi capability có fixture success, rejection, timeout và uncertain.
- Gửi một lần có idempotency ổn định qua reconnect.
- Catalog mismatch chặn gửi và giữ draft.
- AI draft bị hủy khi Sale takeover.

### P4 — Quan sát và mở rộng

**Mục tiêu** là vận hành nhiều kênh có số liệu và rollback rõ.

- Metrics theo provider, connection, queue age, sync lag, dedup rate, uncertain count, SSE reconnect, P50/P95 và delivery receipt.
- Health panel hiển thị last success, cursor, lag, lỗi gần nhất và quyền hiện tại.
- Chạy shadow/read-only từng provider, sau đó canary một connection và người nhận thử được phép.
- Có migration/backfill riêng cho identity link và receipt ledger. Không sửa migration baseline `0001`/`0002`.
- Giữ `/inbox?view=classic` và đường phục hồi ctdozlite trong suốt rollout.

## Phân công Orca

- GPT-6.3-Astra điều phối plan, thứ tự task, safety gate, review diff và nghiệm thu.
- Worker Astra xử lý P0/P1 backend, contract, dedup, routing, outbound và tests Python.
- Worker Gemini Neon xử lý P2 UI, DTO Rust, responsive, media, SSE client và tests egui.
- Mỗi task có brief giới hạn file, acceptance checks và không sửa chung file với worker khác.
- Coordinator kiểm tra diff và test sau từng worker. Không coi worker report hoặc test offline là bằng chứng kênh thật.

## Thứ tự thực hiện tiếp theo

1. Giao P0 backend cho Worker Astra và P2 UI contract cho Worker Neon ở chế độ read-only design review.
2. Chốt JSON contract Desk v2 trên fixture, chưa nối live provider.
3. Sửa P0 theo lát nhỏ, chạy focused tests và review dirty diff.
4. Nối P2 sau khi contract ổn định. Chạy invariant/build/test offline của Bridge và ctdozlite.
5. Thực hiện P1 dedup và identity evidence trước mọi thử nghiệm gửi thật.
6. Chỉ canary live sau khi owner kiểm tra account, người nhận và trạng thái `STOP_ALL`.

## Ranh giới bằng chứng

Plan, source audit và offline tests không chứng minh restart service, DB production migration, browser acceptance hoặc delivery thật. Các bước đó cần báo cáo riêng theo connection và receipt thực.
