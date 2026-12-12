# CI-04D — Audit & Chọn 1 Task Kế Tiếp Sau Chuỗi Retention (Audit-only)

Ngày: 2026-12-10 (UTC+7). Thực hiện bởi Antigravity ở chế độ **audit-only** trên snapshot source đóng băng trong lúc Codex chạy Full Validation 2 (SQLite + PostgreSQL). Tuyệt đối không sửa source/tests/migrations/config/lockfile; không gọi mạng thật hay chạm DB vận hành.

---

## Phần A — Các hạng mục đã nghiệm thu & không lặp lại

- `CI-01-C1` (cách ly test runtime dirs & fixture polling), `CI-02A` (Zalo outbound ambiguity/UNCERTAIN), `CI-02B-C1` (AI Director raw outbound fail-closed), `CI-02C-C1` (Pancake outbound certainty/UNCERTAIN + static error), `CI-05A` (bỏ tự promote `Account.messenger_mode` trong `set-handoff`/inbound), `CI-08A/A-C1/B/C` (chăm sóc sau bán: eligibility + native lock, hủy task chưa gửi, projection read-only theo bằng chứng & receipt + nút hủy CSRF).
- Luồng `pkReplyForm` submit chuẩn trong `bridge/app/web/static/app.js:3527-3625` đã có `allowedStatuses`, `jsonParseFailed`, giữ nháp khi JSON hỏng/thiếu `delivery_status` và được bao phủ bởi `bridge/tests/check_inbox_send_races.mjs`.

---

## Phần B — 3 Findings có bằng chứng source (sắp theo mức độ sẵn sàng & tác động thực tế)

### 1. [Ưu tiên #1 — Đề xuất chọn làm task kế tiếp `CI-04E`] `submitExtendedHumanReply` trong `app.js` làm mất composer/media/nháp khi `unknown`/`blocked` và báo queued giả

- **Luồng sử dụng bị ảnh hưởng**: Mỗi khi Sale gửi trả lời trong Inbox có bật **"Dạy A.I."** (`learn_reply=true`, từ `pkAiDraftSendBtn` tại `app.js:3398-3407`) hoặc gửi **Nhắn riêng 1-1 từ bình luận Fanpage (`reply_mode="private_reply"`)** qua nút Gửi (`app.js:3417-3421`) hoặc phím `Enter` (`app.js:3519-3521`).
- **File:Line & Hành vi hiện có**:
  - `bridge/app/web/static/app.js:3331-3337`: Không có biến `jsonParseFailed` và không kiểm `typeof data.delivery_status === "string"` hay whitelist `allowedStatuses` như `pkReplyForm` (`app.js:3554-3572`). Chỉ kiểm `Boolean(res && res.ok && data && typeof data === "object" && data.ok === true && data.delivery_status)`.
  - `bridge/app/web/static/app.js:3341-3356` & `:3370-3372`:
    - Với `delivery_status` lạ (ví dụ `"unknown_xyz"` hoặc `"recorded_only"`/`"ignored"`): `st !== "failed"` là `true` → **xóa sạch `pkReplyInput.value`, xóa toàn bộ `inboxAttachedMedia`, xóa nháp đã lưu `convDrafts`, ẩn `pkAiDraftBanner`**, rồi rơi vào `else` và hiện toast giả **`"Đã đưa tin nhắn vào hàng đợi gửi."`**.
    - Với `delivery_status === "blocked"` (ví dụ `STOP_ALL_ACTIVE`, tài khoản tạm dừng hoặc `readonly` — nhánh `private_reply` trả `blocked` mà **không lưu gì vào DB**): `st !== "failed"` vẫn là `true` → **xóa mất toàn bộ nội dung Sale vừa gõ, ảnh đính kèm, nháp và banner AI draft**.
  - `bridge/app/web/static/app.js:3373-3376`: Khi HTTP `200` (`res.ok === true`) nhưng JSON hỏng (`SyntaxError`) hoặc thiếu `delivery_status`, hàm không có nhánh `else if (res && res.ok)` nên chỉ hiện `"Gửi tin nhắn chưa thành công."` thay vì cảnh báo chưa xác nhận trạng thái gửi (khác `pkReplyForm` tại `app.js:3610-3611`), dễ khiến Sale bấm gửi lại gây trùng tin.
- **Tái hiện offline (đã xác minh bằng script Node tạm trong `$env:TEMP` đọc trực tiếp `app.js`, đã xóa sau khi chạy)**:
  - `delivery_status: "unknown_xyz"` → `input: ""`, `media: []`, `hasDraft: false`, `bannerHidden: true`, `toast: "Đã đưa tin nhắn vào hàng đợi gửi."`
  - `delivery_status: "recorded_only"` → `input: ""`, `media: []`, `hasDraft: false`, `toast: "Đã đưa tin nhắn vào hàng đợi gửi."`
  - `delivery_status: "blocked"` (`STOP_ALL_ACTIVE`) → `input: ""`, `media: []`, `hasDraft: false`, `bannerHidden: true`
  - HTTP 200 JSON hỏng (`SyntaxError`) & HTTP 200 `{ok: true}` thiếu `delivery_status` → `toast: "Gửi tin nhắn chưa thành công."` (thiếu cảnh báo "chưa xác nhận được trạng thái gửi — giữ nguyên bản nháp, vui lòng kiểm tra trước khi gửi lại").
- **Phạm vi sửa tối thiểu (file dự kiến)**:
  - `bridge/app/web/static/app.js` (chỉ trong `submitExtendedHumanReply`, ~45 dòng): đồng bộ `jsonParseFailed` + whitelist `allowedStatuses = new Set(["sent", "queued", "blocked", "failed", "uncertain", "recorded_only", "ignored"])` như `pkReplyForm`; chỉ xóa composer/media/nháp & ẩn AI draft banner khi `deliveryStatus` hợp lệ và **không** phải `"failed"` hoặc `"blocked"`; tách toast trung thực cho `"recorded_only"`, `"ignored"`, `"queued"`, `"sent"`, `"blocked"`, `"failed"`, `"uncertain"`; bổ sung nhánh `else if (res && res.ok)` cảnh báo chưa xác nhận trạng thái & giữ nguyên bản nháp.
  - `bridge/tests/check_inbox_send_races.mjs`: tái sử dụng nguyên harness Node VM hiện có, nạp thêm slice `submitExtendedHumanReply` để kiểm các ca: `unknown` status, HTTP 200 bad JSON, HTTP 200 missing status, `blocked`, `failed`, `uncertain`, `sent`, `queued`, `recorded_only`, `ignored`, và double-submit guard.
- **Tiêu chí nghiệm thu**:
  - Unknown `delivery_status`, HTTP 200 JSON hỏng, HTTP 200 thiếu `delivery_status`, `failed`, và `blocked` đều **giữ nguyên** composer text, `inboxAttachedMedia`, `convDrafts`, và `pkAiDraftBanner` (không báo queued giả).
  - `sent`, `queued`, `recorded_only`, `ignored`, `uncertain` hiện toast trung thực; `uncertain` cảnh báo rõ không tự gửi lại; `pkReplyForm` cũ vẫn giữ nguyên 5/5 checks hiện có.
  - `node --check app/web/static/app.js`, `node tests/check_inbox_send_races.mjs`, `node tests/check_inbox_state_races.mjs`, và các browser/polling checks đều PASS.
- **Giới hạn chưa test**: Kiểm offline qua Node VM mock `fetch`/`FormData`; chưa kiểm trình duyệt thực tế với Meta Graph API live.

---

### 2. [Ưu tiên #2] Lệch định tuyến connector Meta/Pancake theo prefix cứng `account.id`

- **Luồng sử dụng bị ảnh hưởng**: Khi Fanpage Meta hoặc Pancake được gắn với một `Account` có `id` không theo prefix cứng `acc_meta_` / `acc_pancake_` (ví dụ account tạo/migrate tay hoặc seed tùy chỉnh `fp_citilap_1`, nhưng `Conversation.external_thread_id` vẫn chuẩn `meta_msg:<page>:<psid>`, `meta_cmt:<page>:<cid>`, hoặc `pancake:<page>:<conv>`).
- **File:Line & Hành vi hiện có**:
  - `bridge/app/core/worker.py:349-353` (`run_account_tick`): chỉ rẽ vào `_execute_connector_outbound_task` khi `acc.channel_type == ChannelType.ZALO.value or acc.id.startswith("acc_pancake_") or acc.id.startswith("acc_meta_")`. Nếu `acc.id` không có 2 prefix này, task `MESSENGER_SEND` bị bỏ qua nhánh connector và rơi xuống dòng `375` (`DEFERRED_NO_BROWSER_PAGE`) hoặc bị đẩy nhầm sang Playwright `PersonalMessengerAdapter` — **mâu thuẫn trực tiếp** với chính bên trong `_execute_connector_outbound_task` tại `worker.py:875` vốn đã kiểm `ext_thread.startswith(("meta_msg:", "meta_cmt:"))`.
  - `bridge/app/core/worker.py:671` & `:1081-1086`: nhánh Zalo chỉ kiểm `acc.channel_type == ZALO` (không kiểm `ext_thread.startswith("zalo:")`), còn nhánh Pancake là nhánh `else` mặc định không kiểm `acc.id.startswith("acc_pancake_") or ext_thread.startswith("pancake:")` nên thread lạ có thể rơi nhầm vào `pancake_reply_conversation`.
  - `bridge/app/api/routes_ops.py:2200` (`send_human_reply_from_chat_ui_endpoint`): cùng điều kiện prefix cứng `str(conv.account_id or "").startswith(("acc_pancake_", "acc_meta_"))`, làm mất cơ chế gọi `run_account_tick` ngay khi Sale trả lời trên thread `meta_msg:`/`meta_cmt:`/`pancake:` thuộc account không mang prefix.
- **Tái hiện offline đề xuất**: Tạo `Account(id="fp_custom_1", channel_type="FANPAGE")` + `Conversation(external_thread_id="meta_msg:p1:u1")` + `Task(MESSENGER_SEND, PENDING)` (không có browser page) và gọi `orchestrator.run_account_tick(db, account_id="fp_custom_1")` → hiện tại trả `DEFERRED_NO_BROWSER_PAGE` thay vì gọi `_execute_connector_outbound_task` (`EXECUTED_CONNECTOR_REPLY`). Tương tự với `pancake:p1:c1` và `routes_ops.py:2200`.
- **Phạm vi sửa tối thiểu (file dự kiến)**:
  - `bridge/app/core/worker.py`: thêm 1 helper điều kiện ngắn (không tạo registry/class kiến trúc mới) nhận diện connector qua `acc.channel_type == ZALO`, prefix `external_thread_id` (`zalo:`, `meta_msg:`, `meta_cmt:`, `pancake:`), hoặc fallback `acc.id.startswith(("acc_meta_", "acc_pancake_"))`; áp dụng ở `run_account_tick` (đọc `external_thread_id` từ `task.payload_json` hoặc `Conversation`) và siết nhánh Pancake cuối `_execute_connector_outbound_task` fail-closed nếu không khớp Pancake.
  - `bridge/app/api/routes_ops.py:2200`: dùng cùng điều kiện với `conv.external_thread_id`.
  - Một file test gọn mới (`bridge/tests/test_connector_routing.py`).
- **Tiêu chí nghiệm thu**: Thread `meta_msg:`/`meta_cmt:`/`pancake:`/`zalo:` trên account không mang prefix cứng vẫn đi đúng connector ở cả `run_account_tick` và `send_human_reply_from_chat_ui_endpoint`; thread Facebook cá nhân (`PERSONAL`, không có prefix connector) vẫn giữ nguyên đường Playwright; regression `test_realtime_omnichannel_and_preapproved_post.py`, `test_inbox_r1_status.py`, `test_standalone_omnichannel_sync_and_r2.py` PASS.
- **Giới hạn chưa test**: Offline SQLite + mock connector transport; chưa chạy live Meta/Pancake/Playwright.

---

### 3. [Ưu tiên #3] Guard `AccountLock` & chống ẩn `uncertain`/fake receipt cho 2 luồng gửi trực tiếp khách hàng (`private_reply` & `reachout_lead_via_zalo`)

- **Luồng sử dụng bị ảnh hưởng**: Sale bấm gửi **Nhắn riêng 1-1 từ bình luận Fanpage** (`POST /api/chat/{id}/human-reply` với `reply_mode="private_reply"`) và Sale bấm **Nhắn Zalo khách để lại SĐT trên Group** (`POST /api/leads/{post_id}/zalo-reachout` với `send_now=True`). Cần **giữ nguyên chức năng gửi thủ công đang hoạt động** (không chặn chết nút gửi), chỉ bổ sung guard khóa tài khoản & trung thực trạng thái.
- **File:Line & Hành vi hiện có**:
  - `bridge/app/api/routes_ops.py:2072-2163` (`private_reply`):
    - Gọi `fb_page_private_reply_comment` trực tiếp không gọi `acquire_account_lock` / `release_account_lock` (`app/core/engine.py`) và không kiểm `Account.status == ACTIVE` / `Account.stop_flag` (có thể gửi song song khi worker đang giữ lock cùng Fanpage, hoặc gửi khi tài khoản đã `PAUSED`/`stop_flag=True`).
    - Dòng `2124`: nếu `priv_res` trả `ok=True` nhưng thiếu `message_id` thật (rỗng), tự chế `priv_note_<uuid>` và trả `delivery_status="sent"`. Không ghi `AuditLog`.
  - `bridge/app/autosale/closing_suite.py:1087-1159` (`reachout_lead_via_zalo`, `send_now=True`):
    - Gọi `zalo_send_message` trực tiếp không qua `AccountLock` và không kiểm `Account.status == ACTIVE` / `Account.stop_flag`.
    - Dòng `1096-1116`: khi `zalo_send_message` trả `{"ok": False, "uncertain": True}` (sau `CI-02A`), `sent_live` vẫn là `False` nên rơi xuống `if not sent_live:` tạo nháp `[GỢI Ý CHÀO ZALO]`, ghi `AuditLog(result="DRAFT_READY")` và trả `{"ok": True, "sent_live": False}` — che mất `uncertain=True`, dễ làm Sale bấm gửi trùng. Dòng `1105` tự chế `zl_out_<uuid>` thay vì dùng `send_res["message_id"]` thật.
  - *(Ghi chú tách scope: 3 endpoint test/admin trong `routes_connections.py:440, 585, 786` có thể tách riêng lượt sau để giữ diff nhỏ gọn trong đúng 2 luồng Sale chính này.)*
- **Tái hiện offline đề xuất**:
  1. Giữ `AccountLock` hợp lệ cho `acc_id` (hoặc đặt `Account.stop_flag = True`), gọi `POST /api/chat/{id}/human-reply` (`reply_mode="private_reply"`) và `reachout_lead_via_zalo(..., send_now=True)` với transport mock → hiện tại cả hai vẫn gọi transport trực tiếp.
  2. Mock `fb_page_private_reply_comment` trả `{"ok": True, "message_id": ""}` → hiện tại trả `delivery_status="sent"` với `priv_note_<uuid>`.
  3. Mock `zalo_send_message` trả `{"ok": False, "uncertain": True, "error": "TIMEOUT"}` trong `reachout_lead_via_zalo(..., send_now=True)` → hiện tại ghi draft và không trả `uncertain=True`.
- **Phạm vi sửa tối thiểu (file dự kiến)**:
  - `bridge/app/api/routes_ops.py:2072-2163`: đọc tươi `Account` (`ACTIVE` & `not stop_flag`), acquire/release `AccountLock` bằng `acquire_account_lock`/`release_account_lock` sẵn có (trả `delivery_status="blocked"` nếu bận/dừng), từ chối thiếu `message_id` sang `delivery_status="uncertain"` (không chế `priv_note_<uuid>` báo `sent`), ghi `AuditLog`.
  - `bridge/app/autosale/closing_suite.py:1087-1159`: đọc tươi `Account` + acquire/release `AccountLock` quanh `zalo_send_message`; nếu `send_res.get("uncertain")` hoặc `ok=True` thiếu `message_id` thật thì trả `uncertain=True, sent_live=False`, ghi `AuditLog(result="UNCERTAIN")` và **không** rơi xuống tạo draft che lỗi; khi thành công dùng `message_id` thật.
  - Một file test gọn mới cho 2 luồng này.
- **Tiêu chí nghiệm thu**: Nút gửi manual `private_reply` và `reachout_lead_via_zalo(send_now=True)` vẫn gửi bình thường khi `Account` `ACTIVE` và lock rảnh; bị chặn sạch khi `AccountLock` đang bị giữ hoặc `stop_flag`/`PAUSED`; `uncertain`/thiếu receipt không báo `sent` và không rơi xuống draft; có `AuditLog`; giữ nguyên `send_now=False` và các test hiện có.
- **Giới hạn chưa test**: Offline `TestClient` + SQLite tạm + mock transport; chưa kiểm live Meta Graph/Zalo và chưa bao gồm 3 route `/api/connections/*`.

---

## Phần C — Chọn 1 Task Kế Tiếp Ưu Tiên Nhất

**Đề xuất chọn: Finding #1 (`CI-04E` — Chuẩn hóa `submitExtendedHumanReply` trong `bridge/app/web/static/app.js` + mở rộng `bridge/tests/check_inbox_send_races.mjs`).**

**Lý do chọn #1 trước #2 và #3**:
1. **Tác động trực tiếp hàng ngày cho Sale trên Inbox** (cả luồng "Dạy A.I." và "Nhắn riêng 1-1 từ bình luận") và lỗi **đã tái hiện chắc chắn 100%** trên source hiện tại (mất text + media + draft khi `blocked`/`unknown`, báo queued giả khi `unknown`/`recorded_only`, thiếu cảnh báo unconfirmed khi HTTP 200 JSON lỗi).
2. **Diff nhỏ nhất, an toàn nhất**: chỉ sửa 1 hàm JS (~45 dòng) + mở rộng harness Node VM có sẵn, 0 rủi ro schema/DB/worker/concurrency, chạy kiểm chứng offline trong < 1 giây.
3. Sau khi hoàn tất `CI-04E`, có thể chuyển tiếp tuần tự sang **Finding #2 (connector routing)** rồi **Finding #3 (`private_reply` & `reachout_lead_via_zalo` `AccountLock`/uncertain guard)**.
