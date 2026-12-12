# CI-04A — Audit & Đề xuất 5 việc hoàn thiện tiếp theo (Audit-only)

Ngày: 2026-12-10 (UTC+7). Thực hiện bởi Antigravity ở chế độ **audit-only** (không sửa bất kỳ file source/test/config nào trong lúc Codex chạy full validation SQLite + PostgreSQL). Mọi phát hiện bên dưới đều dựa trên đọc trực tiếp source/tests hiện tại; chưa có kiểm chứng live/mạng thật.

---

## Phần A — Các khu vực đã rà và xác nhận hiện đã đủ nền tảng (không gán là thiếu)

- **Zalo outbound ambiguity & worker `UNCERTAIN`**: `bridge/app/connectors/zalo_mcp.py` và nhánh Zalo trong `bridge/app/core/worker.py` đã fail-closed `uncertain=True`, giữ echo ledger khi mơ hồ, bỏ fallback ảnh/text và không chế fake `sent` ID (đã nghiệm thu scoped ở `CI-02A`).
- **AI Director raw outbound tools**: `bridge/app/autosale/ai_director.py` đã chặn sớm fail-closed cho `meta_page_reply_or_post`, `zalo_send_message_safe`, `pancake_reply_safe` và `draft_proactive_outreach` kiểm tươi DB + gắn giá theo `CatalogItem` (đã nghiệm thu scoped ở `CI-02B-C1`).
- **Follow-up 24h/72h (`followups.py`)**: `process_due_followups` (`bridge/app/autosale/followups.py:330-505`) đã kiểm catalog stale trước lock, khóa hàng `Conversation` (`with_for_update` + `populate_existing=True`), bắt buộc `STOP_ALL=FALSE` + `ACTIVE` + `AI_AUTO` + `READY`, gắn `catalog_snapshot_json` và đánh `QUEUED` (không đánh `SENT` giả).
- **Sales Outcome & Attribution lock order (`kpi.py`)**: `tag_conversation_sales_outcome` (`bridge/app/core/kpi.py:268-315`) đã dùng thứ tự khóa chuẩn `Conversation` (`FOR NO KEY UPDATE` + `populate_existing=True`) trước `AttributionCode`.
- **Inbox draft recovery & filtered polling (`app.js`)**: `sessionStorage` có giới hạn, sanitize URL, prune khi gửi xác nhận và giữ nháp khi lỗi/unconfirmed (đã nghiệm thu scoped ở `CI-01-C1`).

---

## Phần B — Tối đa 5 việc ưu tiên kế tiếp (có bằng chứng source & đề xuất repro)

> Ưu tiên lỗi an toàn outbound / chống mất dữ liệu / chống leo thang quyền trước cải tiến UX/tính năng mới theo `docs/42-ci04a-next-feature-audit.md`.

### 1. [P0 — Outbound Safety] Pancake outbound ambiguity, fake `sent_id` và worker `FAILED` thay vì `UNCERTAIN` (đề xuất mã `CI-02C`)
- **Người dùng gặp gì**: Khi Pancake Public API v2 timeout, rớt kết nối, trả HTTP 200 HTML/non-JSON hoặc thiếu `id` thật sau khi tin đã đi, hệ thống có thể tự chế `sent_<uuid>` (hoặc chuỗi `"None"` do lỗi ưu tiên toán tử!) và báo gửi thành công giả, hoặc đánh `TaskStatus.FAILED` thay vì `TaskStatus.UNCERTAIN` — dẫn tới retry gửi trùng tin cho khách.
- **Entrypoint / File / Hàm**:
  - `bridge/app/connectors/pancake_chat.py:223-247` (`_pancake_request`), `:960-1106` (`pancake_reply_conversation`)
  - `bridge/app/core/worker.py:1081-1141` (`AccountWorkerOrchestrator._execute_connector_outbound_task` nhánh Pancake)
- **Bằng chứng source**:
  - `pancake_chat.py:239-244`: HTTP 200 trả non-JSON vẫn đặt `ok = True` (`200 <= status < 300 and data.get("success") is not False and not data.get("error")`); exception mạng/timeout trả `(False, 0, {"message": ...})` không gắn `_transport_uncertain`.
  - `pancake_chat.py:1070-1075`: biểu thức `data.get("id") or (data.get("data") or {}).get("id") if isinstance(data.get("data"), dict) else data.get("id") or f"sent_{uuid.uuid4().hex[:10]}"` biến `data={"data": {}}` thành `sent_id="None"` và biến `data={}` thành fake `sent_<uuid>`, ghi `Message` rồi trả `ok=True`; không loại kiểu `bool`/`list`/`dict` cho `id`.
  - `pancake_chat.py:993-996, 1039-1043`: đọc `Account`/`Conversation` qua `db.get`/query thường không `populate_existing=True`.
  - `worker.py:1087-1141`: gọi `pancake_reply_conversation` không bọc `try/except`; mọi `not res_pk.get("ok")` đều đánh `TaskStatus.FAILED` (không có nhánh `TaskStatus.UNCERTAIN`); thiếu `message_id` tự chế `f"pk_out_{task.id}"` báo `TaskStatus.SUCCEEDED`.
- **Phần đã có cần tái dùng**: Pattern kiểm scalar ID + cờ `uncertain` + `_complete_zalo` / `_complete_meta` trong `zalo_mcp.py` và `worker.py`.
- **Phạm vi diff nhỏ**: Siết `_pancake_request` (HTTP 200 non-JSON là lỗi mơ hồ, timeout/network exception gắn `_transport_uncertain=True`); trong `pancake_reply_conversation` trích ID scalar hợp lệ, fail-closed `ok=False, uncertain=True` khi timeout/mơ hồ/thiếu ID (không chế `sent_<uuid>` hay `"None"`), đọc tươi `Account`/`Conversation` (`populate_existing=True`); trong `worker.py` bọc `try/except` và truyền `uncertain`/exception/thiếu `message_id` sang `TaskStatus.UNCERTAIN`.
- **Repro offline đề xuất**: Mock `httpx.Client.request` raise `httpx.ReadTimeout`, trả HTTP 200 `"<html>"`, trả `{"data": {}}`, trả `{"id": True}` qua `pancake_reply_conversation` và `AccountWorkerOrchestrator.run_account_tick` trên SQLite TEMP.
- **Tiêu chí nghiệm thu**: Không chế `sent_<uuid>`/`"None"`; timeout/non-JSON/missing-ID/invalid-ID trả `ok=False, uncertain=True` và worker đánh `TaskStatus.UNCERTAIN` không retry ở tick sau; gửi thành công có `id` thật vẫn PASS `test_pancake_chat_connector.py` và `test_realtime_omnichannel_and_preapproved_post.py`.
- **Giới hạn chưa live**: Chỉ kiểm offline bằng mock HTTP + SQLite tạm; chưa gọi Pancake Public API v2 thật.

---

### 2. [P0 — Outbound Safety ngoài Director] Các HTTP route gửi trực tiếp bỏ qua `AccountLock`/fencing/idempotency và che trạng thái `uncertain` (đề xuất mã `CI-02D`)
- **Người dùng gặp gì**: Một số route vận hành ngoài Director gọi thẳng connector gửi ra Meta/Zalo/Pancake ngay trong request HTTP mà không qua `AccountLock`/fencing, `Task`/`OutboundDispatch`, hay idempotency. Khi worker đang giữ lock cùng account hoặc Sale bấm đúp/mạng chập chờn: có thể gửi trùng song song, không có `AuditLog`, và đặc biệt `reachout_lead_via_zalo(send_now=True)` khi nhận `uncertain=True` lại rơi xuống tạo `[NHÁP]` như thể chưa gửi (dễ khiến Sale gửi lại lần hai); còn nhánh `private_reply` tự chế `priv_note_<uuid>` báo `delivery_status="sent"` dù Meta không trả `message_id`.
- **Entrypoint / File / Hàm**:
  - `bridge/app/api/routes_ops.py:2064-2155` (`POST /api/chat/{conversation_id}/human-reply` với `reply_mode="private_reply"` → `fb_page_private_reply_comment`)
  - `bridge/app/api/routes_ops.py:5095-5120` + `bridge/app/autosale/closing_suite.py:978-1140` (`POST /api/leads/{post_id}/zalo-reachout` với `send_now=True` → `zalo_send_message`)
  - `bridge/app/api/routes_connections.py:440-455` (`POST /api/connections/meta/{conn_id}/post` → `fb_page_post`), `:585-609` (`POST /api/connections/zalo/{conn_id}/send` → `zalo_send_message`), `:786-812` (`POST /api/connections/pancake/{conn_id}/reply` → `pancake_reply_conversation`)
- **Bằng chứng source**:
  - `closing_suite.py:1095-1130`: gọi `zalo_send_message` trực tiếp không acquire `AccountLock` hay tạo `Task`; khi `send_res` trả `{"ok": False, "uncertain": True}`, dòng 1116 rơi vào `if not sent_live:` tạo draft và trả `sent_live=False`, không truyền `uncertain=True`.
  - `routes_ops.py:2086-2154`: gọi `fb_page_private_reply_comment` trực tiếp không `AccountLock`/`Task`/idempotency; dòng 2116 chế `priv_note_<uuid>` và trả `delivery_status="sent"` ngay cả khi thiếu `message_id`.
  - `routes_connections.py:450, 597, 799`: cả 3 route gọi thẳng connector không acquire `AccountLock`, không tạo `Task`/`AuditLog`, không phân biệt `uncertain=True` khi redirect flash.
- **Phần đã có cần tái dùng**: `acquire_account_lock` / `release_account_lock` (`app/core/engine.py`), `AuditLog`, và luồng queue `Task` hiện có (`handle_chatwoot_message_webhook` ở `routes_ops.py:2165`).
- **Phạm vi diff nhỏ**: Có thể thực hiện gọn trong 1 lượt nhỏ (hoặc tách 2 lượt: (a) `reachout_lead_via_zalo` + `private_reply`, (b) 3 route `/api/connections/*`): yêu cầu acquire `AccountLock` (trả `blocked`/409 nếu account đang bị worker khác giữ lock, hoặc xếp vào `Task` hiện có), ghi `AuditLog`, truyền trung thực `uncertain=True` (không rơi xuống draft khi `uncertain=True`), và không báo `sent` khi thiếu `message_id`/`post_id` thật. Giữ nguyên hành vi `send_now=False` (chỉ tạo nháp).
- **Repro offline đề xuất**: Giữ `AccountLock` hợp lệ cho `acc_id`, sau đó gọi các route trên qua `TestClient` (mock transport) → hiện tại transport vẫn chạy song song; và mock `zalo_send_message` trả `{"ok": False, "uncertain": True}` trong `reachout_lead_via_zalo(..., send_now=True)` → hiện tại không báo `uncertain=True` mà ghi draft.
- **Tiêu chí nghiệm thu**: Không gửi song song khi `AccountLock` đang bị giữ; `uncertain=True` hoặc thiếu ID thật không báo `sent` và không rơi thầm sang draft; có `AuditLog`; giữ nguyên auth/CSRF và các test hiện có.
- **Giới hạn chưa live**: Offline `TestClient` + mock transport + SQLite tạm; chưa kiểm live Graph/Zalo/Pancake.

---

### 3. [P0 — Safety / Sale Takeover & Privilege Escalation] Đổi 1 hội thoại sang `AI_AUTO` tự ý nâng `Account.messenger_mode` của toàn tài khoản (đề xuất mã `CI-05A`)
- **Người dùng gặp gì**: Khi Sale bấm chuyển **một** hội thoại sang `AI_AUTO` trong Inbox (`POST /api/chat/{conversation_id}/set-handoff`), backend âm thầm đổi `Account.messenger_mode = "AI_AUTO"` cho **toàn bộ tài khoản** Fanpage/Zalo/Sale đó, mở khóa AI tự trả lời trên mọi hội thoại khác thuộc cùng tài khoản dù chủ shop đang đặt tài khoản ở `HUMAN_ONLY` hay `AI_DRAFT`. Ngoài ra route đọc `Conversation`/`Account` bằng `db.get` (không khóa hàng), có nguy cơ race ghi đè `HUMAN_ACTIVE`.
- **Entrypoint / File / Hàm**:
  - `bridge/app/api/routes_ops.py:1703-1775` (`set_conversation_handoff_state_endpoint`)
- **Bằng chứng source**:
  - `routes_ops.py:1727-1731`:
    ```python
    if handoff_state == HandoffState.AI_AUTO.value:
        acc_ho = db.get(Account, conv.account_id)
        if acc_ho is not None and acc_ho.messenger_mode != MessengerMode.AI_AUTO.value:
            acc_ho.messenger_mode = MessengerMode.AI_AUTO.value
    ```
  - Trái nguyên tắc fail-closed / không tự leo thang quyền tài khoản (như `state.py:26`).
- **Phần đã có cần tái dùng**: `commit_takeover` (`app/core/engine.py`), quản lý `Account.messenger_mode` riêng tại `/accounts`, `AuditLog`.
- **Phạm vi diff nhỏ**: Bỏ đoạn tự gán `acc_ho.messenger_mode = AI_AUTO`; đọc tươi `Account` & `Conversation` (`with_for_update` + `populate_existing=True`); nếu yêu cầu `AI_AUTO` trong khi `Account` đang `stop_flag`/không `ACTIVE`/`messenger_mode != AI_AUTO`, từ chối rõ (không tự leo thang) và hướng Sale bật ở trang Tài khoản; ghi `AuditLog`.
- **Repro offline đề xuất**: Tạo 1 account `messenger_mode=HUMAN_ONLY` có 2 hội thoại A & B; gọi `POST /api/chat/A/set-handoff` với `handoff_state=AI_AUTO` qua `TestClient` → hiện tại `Account.messenger_mode` bị đổi thành `AI_AUTO`.
- **Tiêu chí nghiệm thu**: `set-handoff` không bao giờ tự nâng `Account.messenger_mode`; từ chối rõ khi tài khoản chưa bật `AI_AUTO` hoặc đang dừng; giữ nguyên chức năng chuyển `HUMAN_ACTIVE`/`AI_DRAFT`/`WAITING_HUMAN` và các test Inbox hiện có.
- **Giới hạn chưa live**: Kiểm offline `TestClient` + SQLite/PostgreSQL test; chưa kiểm thao tác nhiều Sale thật đồng thời.

---

### 4. [P0/P1 — Follow-up & Retention Safety] Chăm sóc sau bán `retention_and_qa.py` bỏ qua `AI_AUTO`/`READY`, đọc ORM stale và đánh `SENT` giả ngay lúc mới queue (đề xuất mã `CI-08A`)
- **Người dùng gặp gì**: `trigger_or_process_due_care_schedules` (được gọi qua AI Director tool `run_post_purchase_retention` và API `/api/autosale/*`) khi `autonomous_send=True` vẫn xếp hàng `Task(MESSENGER_SEND)` cho tài khoản đang ở `HUMAN_ONLY`/`AI_DRAFT` hoặc hội thoại `AI_DRAFT`/`WAITING_HUMAN`/`SYNC_GAP`, đồng thời đánh ngay `PostPurchaseCareSchedule.status = "SENT"` dù `Task` mới chỉ ở `PENDING` (chưa hề gửi, có thể bị chặn hoặc lỗi). Ngoài ra không khóa hàng và thiếu `external_thread_id` trong `payload_json`.
- **Entrypoint / File / Hàm**:
  - `bridge/app/autosale/retention_and_qa.py:201-325` (`trigger_or_process_due_care_schedules`)
  - Caller: `bridge/app/autosale/ai_director.py:902-920`, `bridge/app/api/routes_autosale.py`
- **Bằng chứng source**:
  - `retention_and_qa.py:241, 246`: dùng `db.get(Conversation, ...)` và `db.get(Account, ...)` không `with_for_update`/`populate_existing=True`.
  - `retention_and_qa.py:255-262`: `can_auto_queue` chỉ kiểm `conv.handoff_state != HUMAN_ACTIVE`, thiếu `acc.messenger_mode == AI_AUTO`, `conv.handoff_state == AI_AUTO`, `conv.sync_state == READY`.
  - `retention_and_qa.py:283, 299`: `payload_json` thiếu `external_thread_id`; dòng 299 đặt `row.status = "SENT"` ngay khi mới tạo `Task(PENDING)` (trong khi `followups.py:497` đánh `"QUEUED"`).
- **Phần đã có cần tái dùng**: Pattern khóa hàng + điều kiện `can_auto_queue` + trạng thái `"QUEUED"` của `bridge/app/autosale/followups.py:362-500`.
- **Phạm vi diff nhỏ**: Áp dụng đúng chuẩn `followups.py` cho `trigger_or_process_due_care_schedules`: khóa `Conversation` (`with_for_update` + `populate_existing=True`), đọc tươi `Account`, đòi `acc.messenger_mode == AI_AUTO` + `conv.handoff_state == AI_AUTO` + `conv.sync_state == READY` mới auto-queue (ngược lại tạo `DRAFT_CREATED`), bổ sung `external_thread_id` vào `payload_json`, đổi trạng thái sau queue thành `"QUEUED"`, và chặn duplicate `idempotency_key` an toàn.
- **Repro offline đề xuất**: Seed 1 `PostPurchaseCareSchedule` đến hạn trên account `HUMAN_ONLY` + hội thoại `AI_DRAFT`, gọi `trigger_or_process_due_care_schedules(db, autonomous_send=True)` → hiện tại vẫn tạo `Task(PENDING)` và đổi `row.status = "SENT"`.
- **Tiêu chí nghiệm thu**: Không auto-queue ngoài `AI_AUTO`+`READY`; không đánh `"SENT"` khi mới queue (`"QUEUED"`); chạy lặp không tạo duplicate task hay crash `IntegrityError`; kiểm regression `test_phase3_retention_and_qa_v23.py` và `test_r1_director_and_followups_trust_boundary.py`.
- **Giới hạn chưa live**: Kiểm offline SQLite/PG test; chưa kiểm gửi lịch chăm sóc thật.

---

### 5. [P1 — Inbox & Connector Routing Consistency] Lệch định tuyến Meta/Pancake theo prefix `account.id` và nhánh gửi mở rộng `app.js` chưa giữ nháp chuẩn trên JSON hỏng (đề xuất mã `CI-04B`)
- **Người dùng gặp gì**:
  1. Nếu một Fanpage Meta hoặc Pancake có `account.id` không mang prefix cứng `acc_meta_` / `acc_pancake_`, worker (`worker.py:349-353`) bỏ qua `_execute_connector_outbound_task` và đẩy nhầm sang `PersonalMessengerAdapter` (Playwright), đồng thời `routes_ops.py:2192` không kích tick connector ngay — dù bên trong `_execute_connector_outbound_task` (`worker.py:793`) đã hỗ trợ nhận diện qua `ext_thread.startswith(("meta_msg:", "meta_cmt:"))`.
  2. Trên Inbox UI, hàm `submitExtendedHumanReply` (`app.js:3297-3383`, dùng khi bật "Dạy A.I." hoặc `private_reply`) chưa kiểm tập `allowedStatuses` và chưa phân tách lỗi `jsonParseFailed` khi HTTP 200 như `pkReplyForm` (`app.js:3554-3615`) — nếu máy chủ trả HTTP 200 JSON lỗi/thiếu `delivery_status`, UI không hiện cảnh báo "chưa xác nhận trạng thái gửi — kiểm tra trước khi gửi lại", làm tăng nguy cơ Sale gửi trùng.
- **Entrypoint / File / Hàm**:
  - `bridge/app/core/worker.py:349-354` (`run_account_tick`) & `bridge/app/api/routes_ops.py:2192` (`send_human_reply_from_chat_ui_endpoint`)
  - `bridge/app/web/static/app.js:3297-3383` (`submitExtendedHumanReply`)
- **Bằng chứng source**:
  - `worker.py:349-353` chỉ kiểm `acc.channel_type == ZALO or acc.id.startswith("acc_pancake_") or acc.id.startswith("acc_meta_")`, lệch với `worker.py:793` (`or ext_thread.startswith(("meta_msg:", "meta_cmt:"))`).
  - `app.js:3331-3376` thiếu `allowedStatuses` và thông điệp cảnh báo `jsonParseFailed` như `app.js:3554-3615`.
- **Phần đã có cần tái dùng**: Nhánh nhận diện `external_thread_id` (`meta_msg:`, `meta_cmt:`, `pancake:`) ở `worker.py:793`, logic `allowedStatuses`/`jsonParseFailed` ở `app.js:3554-3615`, và các harness `check_inbox_send_races.mjs`, `test_inbox_r1_status.py`.
- **Phạm vi diff nhỏ**: Thống nhất điều kiện định tuyến connector theo `channel_type == ZALO` hoặc prefix `external_thread_id` (`meta_msg:`, `meta_cmt:`, `pancake:`) kèm fallback `acc.id` ở `worker.py:349` và `routes_ops.py:2192`; đồng bộ kiểm tra `allowedStatuses` + `jsonParseFailed` trong `submitExtendedHumanReply` (`app.js:3331-3376`) và thêm test vào `check_inbox_send_races.mjs` + `test_inbox_r1_status.py`.
- **Repro offline đề xuất**: Tạo account `id="fp_custom_1"` (`FANPAGE`) + conversation `external_thread_id="meta_msg:p1:u1"` + `Task(MESSENGER_SEND)` và chạy `run_account_tick` → bị đẩy sang `PersonalMessengerAdapter`; và gọi `submitExtendedHumanReply` với HTTP 200 JSON hỏng / `delivery_status` lạ → kiểm toast cảnh báo & giữ nháp.
- **Tiêu chí nghiệm thu**: Mọi thread `meta_msg:`/`meta_cmt:`/`pancake:` định tuyến nhất quán qua `_execute_connector_outbound_task`; `submitExtendedHumanReply` khớp contract `pkReplyForm`; `node --check`, `check_inbox_send_races.mjs`, `test_inbox_r1_status.py` PASS.
- **Giới hạn chưa live**: Kiểm offline bằng Node VM / SQLite tạm; chưa kiểm trên Meta/Pancake live. (Ghi chú phụ: `record_sale_presence` tại `routes_ops.py:5014` hiện lưu in-memory trong process nên chỉ chính xác ở mô hình single-process — ghi nhận rõ cho vận hành/CI-05 sau.)

---

## Phần C — Gợi ý thứ tự giao tiếp cho Codex

- Đề xuất ưu tiên giao **#1 (`CI-02C` — Pancake outbound ambiguity & worker `UNCERTAIN`)** kế tiếp vì đồng bộ trực tiếp với `CI-02A` (Zalo) để khép kín lỗi gửi trùng/fake-sent trên cả 3 connector chính (Meta/Zalo/Pancake), diff nhỏ, tự chứa, dễ tái hiện 100% offline.
- Kế đó là **#2 (`CI-02D` — HTTP outbound routes ngoài Director thiếu `AccountLock`/fencing & ẩn `uncertain`)** và **#3 (`CI-05A` — `set-handoff` tự leo thang `Account.messenger_mode`)**.
