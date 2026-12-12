RECEIVED INBOX-QA-20261129
RECEIVED INBOX-QA-R1

READY_FOR_REVIEW INBOX-QA-R1

### Files changed (INBOX-QA-R1)
- `bridge/app/web/static/app.js`:
  - Khóa gửi lặp ở submit handler bằng `sendingConvIds` (per-conversation), chặn submit khi hội thoại chưa tải xong (`isConvReadyForSend`), chụp `targetConvId`, `submittedRawText`, `submittedMediaIds` ngay lúc submit.
  - Quản lý bản nháp text + media theo hội thoại (`convDrafts`, `saveCurrentDraft`, `restoreDraftForConv`, `pruneSentDraftForConv`); không xóa bản nháp/ảnh của hội thoại khác và không ghi đè nội dung/ảnh người dùng sửa hoặc đính kèm thêm trong khi request đang chờ.
  - Kiểm tra chặt JSON phản hồi của `/human-reply` (`res.ok`, JSON object hợp lệ, `data.ok === true`, `delivery_status` thuộc allowlist); JSON lỗi/thiếu trạng thái sẽ giữ nguyên bản nháp, không báo thành công giả, không tự retry. Bỏ toàn bộ fallback `typeof ...` / `__sendingConvIds` dành cho fixture khỏi product code.
  - Hiển thị toast và nhãn trạng thái trên bong bóng tin nhắn trung thực theo `delivery_status` (`queued`, `sent`, `blocked`, `failed`, `uncertain`, `recorded_only`, `ignored`); giữ nguyên nguyên tắc không tự retry `UNCERTAIN`.
  - Chặn stale async response ghi sang hội thoại khác bằng generation + `targetConvId === selectedConvId` cho `loadSelectedConversation`, `pkSuggestBtn` (`/ai-suggest`), `handoffBtns` (`/set-handoff`), `loadCrmExtrasForConv` (`/crm-extras`), `sendPresenceHeartbeat`, `querySlashSuggestions`, tags, notes, outcome, hide-comment, VietQR.
  - Khi đổi hội thoại (`activateConvItem`): xóa ngay stream cũ, ẩn/xóa AI draft banner cũ, reset CRM panel cũ và khóa nút gửi/nhập cho tới khi hội thoại mới tải thành công; nếu tải lỗi (HTTP/mạng), hiển thị trạng thái lỗi + nút thử tải lại và giữ khóa gửi.
- `bridge/app/api/routes_ops.py`:
  - Thêm `_resolve_account_inactive_reason` và `_map_task_status_to_delivery`.
  - `/api/chat/{conversation_id}/human-reply`: không bỏ qua kết quả `run_account_tick` / `sync_single_conversation_to_chatwoot`, trả thêm `delivery_status`, `task_status`, `dispatch_action`, `dispatch_detail`, `chatwoot_synced` dựa trên trạng thái thật của `Task`, `STOP_ALL`, trạng thái `Account`, và dispatcher (giữ nguyên đường gửi và mọi invariant an toàn).
  - `/api/chat/{conversation_id}/messages`: gắn thêm `delivery_status` và `delivery_error` từ `Task` liên kết `local_message_id` (nếu có).
- `bridge/tests/check_inbox_send_races.mjs`:
  - Giữ nguyên kỳ vọng hai ca tái hiện ban đầu của Codex, cấp đủ biến/helper thật cho fixture thay vì fallback trong product, và thêm các check: JSON lỗi/thiếu `delivery_status` giữ nguyên bản nháp; nội dung/ảnh thêm khi đang chờ được bảo toàn; phân biệt toast `queued`/`sent`/`blocked`/`failed`/`uncertain`.
- `bridge/tests/check_inbox_state_races.mjs`:
  - Regression Node chạy thẳng block inbox thật của `app.js`: đổi hội thoại lưu/khôi phục draft; lỗi tải khi đổi khách xóa stream & AI draft khách trước và giữ khóa nút gửi/submit; stale `/ai-suggest`, `/set-handoff`, `/crm-extras` của khách A không ghi đè sang khách B.
- `bridge/tests/test_inbox_r1_status.py`:
  - Regression pytest offline xác minh `/api/chat/{id}/human-reply` và `/api/chat/{id}/messages` trả `delivery_status` trung thực cho `queued`, `blocked` (`STOP_ALL`, `ACCOUNT_STOPPED`), `sent`, `failed`, `uncertain` (không retry mù).

### Verification results
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS (gồm 2 ca gốc của Codex + 3 ca mới).
- `node bridge/tests/check_inbox_state_races.mjs`: 3/3 PASS.
- `pytest -p no:cacheprovider -q tests/test_inbox_r1_status.py tests/test_standalone_omnichannel_sync_and_r2.py`: 6 passed, 1 warning (Starlette httpx deprecation).
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_ux_fixes_v24.py tests/test_realtime_omnichannel_and_preapproved_post.py`: 9 passed, 1 failed (`test_image_upload_compresses_large_png` bị sandbox chặn ghi vào `data/media_library/med_*.jpg`, `PermissionError [Errno 13]`, không liên quan sửa R1).
- `ruff check --no-cache app/api/routes_ops.py tests/test_inbox_r1_status.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r1 app/api/routes_ops.py`: PASS (`Success: no issues found in 1 source file`).

### Limitations & scope notes
- Không chạy full suite (và không claim full suite PASS; `test_inbox_qa_attachments.py` đang FAIL thuộc phạm vi vòng 2).
- Trong sandbox, `test_image_upload_compresses_large_png` không thể ghi ra `data/media_library/` do quyền ghi sandbox; chưa chạy ngoài sandbox.
- Chưa restart server Bridge đang chạy; chưa có live send hay E2E Facebook thật.
- Chỉ mới thực hiện phạm vi R1 (race gửi/đổi hội thoại/stale async/trạng thái giao nhận trung thực); chưa đụng các mục vòng 2 (ảnh không caption, Meta partial send, timezone, AI task lỗi `NO_SELLABLE_CATALOG_ITEMS`).

RECEIVED INBOX-QA-R2

READY_FOR_REVIEW INBOX-QA-R2

### Files changed (INBOX-QA-R2)
- `bridge/app/connectors/meta_graph.py`:
  - Thêm `sanitize_safe_https_attachment_url` (chỉ chấp nhận HTTPS công khai an toàn; chặn `javascript:`, `data:`, `file:`, `http:`, `localhost`, tên miền nội bộ `.local/.internal/.lan`, và IP private/loopback/link-local; không fetch/download trên server) và `_format_meta_message_content`.
  - `ingest_meta_webhook_payload`: nhận tin ảnh có/không caption và các đính kèm chưa hỗ trợ (video/audio/file/sticker) với placeholder/link an toàn rõ ràng; giữ `mid`, unread, idempotent khi lặp `mid`; không tự kích hoạt AI tư vấn cho tin có ảnh/đính kèm (chưa có vision).
  - Echo ảnh từ bên ngoài (`is_echo=True`, không khớp own echo): chuyển `HUMAN_ACTIVE`, tăng `handoff_version`, ghi `takeover_acked_at`, hủy toàn bộ AI task `PENDING`/`LEASED` sang `CANCELLED_STALE`, xóa AI draft và đánh dấu đã đọc. Own echo được khử trùng không tạo lặp.
  - `_graph_get` / `_graph_post` gắn cờ `_transport_uncertain` khi lỗi transport/timeout và `fb_page_send_messenger_reply` / `fb_page_send_messenger_image` / `fb_page_reply_comment` truyền `"uncertain": True`; `fb_page_send_messenger_image` kiểm tra URL bằng `sanitize_safe_https_attachment_url`.
- `bridge/app/autosale/inbox_pro.py`:
  - `find_matching_recent_outbound_message`: bổ sung khớp `remote_msg_id` theo `sent_meta_message_ids` trong `Task.payload_json` gần nhất để khử trùng own echo cho cả tin nhiều phần (text + ảnh) và image-only.
- `bridge/app/core/worker.py`:
  - Bỏ khởi tạo thành công giả `meta_img_{task.id}` ở nhánh Meta outbound.
  - Pre-validate đủ `MediaAsset` và public HTTPS URL an toàn trước khi gọi bất kỳ API gửi nào (thiếu asset hoặc URL -> `TaskStatus.FAILED`, 0 side effect).
  - Đọc kết quả từng lần gửi text/ảnh và yêu cầu `message_id` thật từ Meta; lưu `sent_meta_message_ids` vào `Task.payload_json`.
  - Khi gửi thất bại ở ảnh đầu (chưa có side effect) -> `FAILED`; khi text hoặc ảnh trước đã gửi thành công rồi phần sau lỗi/exception (partial send) hoặc gặp timeout/exception/thiếu `message_id` -> `TaskStatus.UNCERTAIN`, không retry mù toàn task; giữ nguyên `STOP_ALL`, active account, `AccountLock`/fencing và `authorize_dispatch`.
- `bridge/app/web/static/app.js`:
  - `renderMessagesIntoStream`: thêm `isSafeAttachmentUrl` cho phép `/api/media/files/<id>` và HTTPS công khai an toàn (chặn `javascript:`, `data:`, `file:`, `http:`, `localhost`, IP private/loopback/link-local), hiển thị ảnh và link video/audio/file an toàn (`referrerPolicy="no-referrer"`), giữ toàn bộ caption bằng `createTextNode`.
- `bridge/tests/test_inbox_qa_attachments.py`:
  - Giữ nguyên 2 ca tái hiện gốc của Codex và bổ sung regression offline cho: ảnh có caption + chặn URL độc hại + placeholder audio/video + không kích hoạt AI + duplicate `mid`; external image echo takeover (hủy pending AI) + own image echo dedup; outbound image-only `message_id` thật + missing URL 0 side effect; Meta reject (`FAILED`), partial send (`UNCERTAIN`), timeout exception (`UNCERTAIN`).
- `bridge/tests/check_inbox_state_races.mjs`:
  - Bổ sung check UI render ảnh HTTPS an toàn kèm caption và chặn URL không an toàn (`javascript:`, `127.0.0.1`, `data:`).
- `bridge/tests/test_inbox_ux_fixes_v24.py`:
  - `test_image_upload_compresses_large_png`: monkeypatch `inbox_pro.MEDIA_LIBRARY_DIR` sang `tmp_path / "media_library"` để không ghi file mồ côi vào `data/media_library` vận hành.

### Verification results (R2)
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 4/4 PASS.
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_qa_attachments.py tests/test_standalone_omnichannel_sync_and_r2.py tests/test_inbox_ux_fixes_v24.py tests/test_inbox_r1_status.py`: 18 passed, 1 warning (và chạy lại riêng `tests/test_inbox_qa_attachments.py` sau fix typing: 6 passed).
- `ruff check --no-cache app/connectors/meta_graph.py app/core/worker.py app/autosale/inbox_pro.py tests/test_inbox_qa_attachments.py tests/test_inbox_ux_fixes_v24.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r2 app/connectors/meta_graph.py app/core/worker.py app/autosale/inbox_pro.py`: PASS (`Success: no issues found in 3 source files`).

### Limitations & scope notes (R2)
- Chỉ kiểm offline bằng mock/SQLite fixture; chưa chạy live send Facebook, chưa kiểm CDN URL thật hoặc restart Bridge server đang chạy.
- Không đụng phạm vi AI (`NO_SELLABLE_CATALOG_ITEMS`), timezone, hay tin trùng lịch sử trong DB; không chạy full suite giữa lượt.

RECEIVED INBOX-QA-R3

READY_FOR_REVIEW INBOX-QA-R3

### Files changed (INBOX-QA-R3)
- `bridge/app/core/worker.py`:
  - `_execute_connector_outbound_task`: thêm helper `_handoff_ai_failure` khi `AI_AUTO` không chuẩn bị được câu trả lời (no sellable catalog, provider lỗi/exception, `need_handoff=True`, hoặc guardrail reject) và khi `authorize_dispatch` chặn AI task với `BLOCKED_CATALOG*`.
  - Đánh dấu task `CANCELLED_STALE` với lý do rõ ràng, đọc lại `Conversation` (`FOR UPDATE`) sau LLM và chỉ chuyển `WAITING_HUMAN` + `unread` + hủy các AI task `PENDING`/`LEASED` khác nếu hội thoại vẫn đang ở `AI_AUTO` và khớp `expected_handoff_v`/`expected_context_v` (không ghi đè `HUMAN_ACTIVE` hay hội thoại đã có tin nhắn mới khi provider trả chậm). Không tự gửi tin xin lỗi/thương mại chưa kiểm chứng, không retry task đã hủy.
- `bridge/app/autosale/inbox_pro.py`:
  - `trigger_ai_for_inbound_conversation` (nhánh `AI_DRAFT`): bọc exception provider, kiểm tra lại `handoff_state`/`handoff_version`/`context_version` sau LLM để không ghi nháp stale, xóa `ai_draft_text` cũ khi tạo nháp thất bại/guardrail chặn/catalog stale, và trả `error` rõ ràng thay vì để nháp cũ hiển thị như mới thành công.
- `bridge/app/api/routes_ops.py` & `bridge/app/web/static/app.js`:
  - `/api/chat/{conversation_id}/set-handoff`: không nuốt lỗi kích hoạt `AI_DRAFT`, trả thêm trường `ai_error`.
  - `handoffBtns` click handler: khi `data.ai_error` có mặt sẽ xóa banner nháp cũ (`clearAiDraftBanner`) và thông báo rõ lý do AI chưa soạn được.
- `bridge/app/content/guardrail.py`:
  - `render_and_validate_ai_output`: khi `warranty_note` trống thì bỏ mục bảo hành khỏi nội dung gửi khách (cả dòng đầy đủ lẫn compact) thay vì lộ `BH theo policy_v1.0` hoặc bịa `BH chuẩn`; giữ nguyên `warranty_note` thật khi có và giữ nguyên `CatalogSnapshot.policy_version` / `commercial_fingerprint()` nội bộ.
- `bridge/tests/test_inbox_qa_ai_errors.py`:
  - Giữ nguyên ca repro gốc của Codex (`test_empty_catalog_hands_auto_conversation_to_sale`) và bổ sung regression offline cho: provider fail & guardrail fail -> `WAITING_HUMAN` + `unread`; slow LLM fail sau human takeover (`HUMAN_ACTIVE`) hoặc có tin mới (`context_version` tăng) không ghi đè trạng thái; nhánh `AI_AUTO` thành công không bị hỏng + `AI_DRAFT` lỗi xóa nháp cũ; `warranty_note` trống/có không leak `policy_v1.0` hay bịa chính sách trong khi giữ `policy_version` nội bộ.

### Verification results (R3)
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_ai_errors.py tests/test_t05_and_poc_guardrail.py tests/test_imp11_catalog_fail_closed.py`: 13 passed.
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_qa_attachments.py tests/test_inbox_ux_fixes_v24.py tests/test_inbox_r1_status.py`: 16 passed, 1 warning.
- `ruff check --no-cache app/core/worker.py app/autosale/inbox_pro.py app/api/routes_ops.py app/content/guardrail.py tests/test_inbox_qa_ai_errors.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r3 app/core/worker.py app/autosale/inbox_pro.py app/api/routes_ops.py app/content/guardrail.py`: PASS (`Success: no issues found in 4 source files`).
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS; `node bridge/tests/check_inbox_state_races.mjs`: 4/4 PASS.

### Limitations & scope notes (R3)
- Toàn bộ kiểm thử chạy offline (SQLite/mock); chưa chạy live send Facebook hay restart Bridge đang chạy; không sửa DB vận hành của hội thoại test Long Nguyen.
- Giữ chặt phạm vi R3: không đụng timezone, không thêm tính năng CRM, không mở task mới.

RECEIVED INBOX-QA-R4

READY_FOR_REVIEW INBOX-QA-R4

### Files changed (INBOX-QA-R4)
- `bridge/app/autosale/inbox_pro.py`:
  - Thêm helper stdlib `VN_DISPLAY_TZ = timezone(timedelta(hours=7))`, `normalize_utc_datetime`, `format_inbox_vn_timestamp`, `format_utc_iso_timestamp`: datetime naive từ SQLite hiểu là UTC theo contract models; datetime có offset đổi đúng 1 lần; input rỗng/lỗi trả `""`.
  - Dùng `format_inbox_vn_timestamp` cho `notes[].created_at` và `ai_draft_updated_at`.
- `bridge/app/api/routes_ui.py` & `bridge/app/api/routes_ops.py`:
  - SSR `/inbox` và API `/api/inbox/live`: sort hội thoại bằng timestamp UTC thực (`normalize_utc_datetime`), hiển thị `last_message_at` theo giờ Việt Nam (`format_inbox_vn_timestamp`).
  - `/api/chat/{conversation_id}/messages`: trả `messages[].created_at` dạng UTC ISO rõ offset (`+00:00`, không trả chuỗi naive) để JS luôn chuyển đổi đúng múi giờ.
- `bridge/app/web/static/app.js`:
  - Thêm `formatInboxTimestampVn` dùng `Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Bangkok", ... })` (`formatToParts`), coi ISO không offset là UTC, giữ chuyển đổi 1 lần cho chuỗi có offset, trả `""` (không `Invalid Date`/crash) với chuỗi rỗng hoặc lỗi.
  - Áp dụng `formatInboxTimestampVn(m.created_at)` cho cả stream chính (`renderMessagesIntoStream`) lẫn popup modal hội thoại.
- `bridge/tests/test_inbox_qa_timezone.py` & `bridge/tests/check_inbox_state_races.mjs`:
  - Giữ nguyên repro gốc của Codex (`test_live_inbox_converts_utc_across_midnight`), bổ sung regression cho UTC, naive UTC, `+07:00` sẵn, qua nửa đêm/qua tháng/qua năm, input lỗi, sort theo instant thật qua nửa đêm, SSR `/inbox`, `/api/chat/{id}/messages`, `/api/chat/{id}/crm-extras`, và test helper JS thực tế `formatInboxTimestampVn` + render stream.

### Verification results (R4)
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 5/5 PASS.
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_qa_timezone.py tests/test_inbox_ux_fixes_v24.py tests/test_inbox_r1_status.py`: 13 passed, 1 warning.
- `ruff check --no-cache app/autosale/inbox_pro.py app/api/routes_ui.py app/api/routes_ops.py tests/test_inbox_qa_timezone.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r4 app/autosale/inbox_pro.py app/api/routes_ui.py app/api/routes_ops.py`: PASS (`Success: no issues found in 3 source files`).

### Limitations & scope notes (R4)
- Chỉ đổi hiển thị timestamp phạm vi Inbox (UTC+7); không đổi dữ liệu DB UTC, không đổi audit/task/schedule hay giờ hệ thống, không thêm dependency.
- Chưa restart Bridge đang chạy; toàn bộ kiểm thử chạy offline (SQLite/Node).

RECEIVED INBOX-QA-R5

READY_FOR_REVIEW INBOX-QA-R5

### Files changed (INBOX-QA-R5)
- `bridge/app/api/routes_ops.py`:
  - Thêm `_encode_message_cursor` và `_decode_message_cursor` (URL-safe base64 JSON chứa `c` = `conversation_id`, `t` = UTC ISO, `id` = `message_id`). Cursor sai định dạng, rỗng, timestamp sai hoặc thuộc conversation khác đều trả HTTP `400` (không `500`, không lộ dữ liệu hội thoại khác).
  - `GET /api/chat/{conversation_id}/messages`: mặc định `limit=100` (giới hạn `1..200`), hỗ trợ `before` bằng keyset query `created_at < cursor_dt OR (created_at == cursor_dt AND id < cursor_id)` (không `OFFSET`), sắp xếp ổn định theo `(created_at DESC, id DESC)` lấy `limit + 1` dòng rồi đảo ngược về thứ tự tăng dần `(created_at ASC, id ASC)`, trả thêm `has_more` và `next_cursor` (giữ nguyên tương thích client cũ).
- `bridge/app/web/static/app.js`:
  - Chia sẻ các helper `isSafeAttachmentUrl`, `appendSafeMessageContent` (DOM/textNode, giữ nguyên xử lý attachment an toàn), và `mergeMessagesById` (`replace` / `prepend` / `poll`, khử trùng theo `id` và giữ nguyên tin không có `id` cho tương thích ngược).
  - Main Inbox stream (`pkRoot`): thêm nút `"Xem tin nhắn cũ hơn"` (`data-pk-load-older`) + `loadOlderMessages()` với `olderLoadGen` + kiểm khớp `selectedConvId` & `data.conversation.id`, giữ vị trí cuộn khi prepend (`scrollHeight` delta), và merge khi polling (`mode="poll"`) để không làm mất phần lịch sử cũ đã tải. Đổi hội thoại reset sạch lịch sử và hủy phản hồi stale.
  - Popup modal (`convDialog`): thêm `"Xem tin nhắn cũ hơn"` (`data-modal-load-older`) + `loadOlderModalMessages()` với kiểm khớp `convRequestGen`, `modalOlderGen`, `convDialog.open`, `activeConvId`, `AbortController`, và giữ vị trí cuộn khi prepend; đóng modal hoặc đổi khách sẽ reset lịch sử và bỏ qua phản hồi trễ.
- `bridge/tests/test_inbox_qa_history.py` & `bridge/tests/check_inbox_state_races.mjs`:
  - Giữ nguyên repro gốc của Codex (`test_long_thread_returns_latest_100_in_chronological_order`) và bổ sung regression offline cho: đi hết nhiều trang không thiếu/trùng, tie-break ổn định khi trùng `created_at`, cursor sai/rỗng/khác conversation (`400`) & `limit` ngoài biên (`422`), và Node check cho load-older prepend không trùng, tồn tại sau refresh/polling, và đổi khách khi đang tải tin cũ không ghi đè sang khách mới.

### Verification results (R5)
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 6/6 PASS.
- `node bridge/tests/check_r7_inbox_js.mjs`: PASS.
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_qa_history.py tests/test_inbox_qa_timezone.py tests/test_inbox_ux_fixes_v24.py tests/test_inbox_r1_status.py tests/test_r7_inbox_copilot_and_modal.py`: 21 passed, 1 warning.
- `ruff check --no-cache app/api/routes_ops.py tests/test_inbox_qa_history.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r5 app/api/routes_ops.py`: PASS (`Success: no issues found in 1 source file`).

## Codex independent acceptance — R1–R5, 2026-11-29

Antigravity sửa qua CLI conversation `1b3ed945-4f37-4043-ba70-853437e12f67`; Codex tạo repro, giao từng vòng, chạy lại và review độc lập. Không commit/push hoặc thay `.env`, global STOP_ALL, cấu hình account, dữ liệu hội thoại lịch sử hay baseline migrations.

- R1: actual JS submit handler được kiểm tra double Enter, đổi khách khi gửi chậm, giữ draft/media mới, JSON lỗi và trạng thái queued/sent/blocked/failed/uncertain. API không báo đã gửi khi chỉ mới tạo task.
- R2: captionless inbound image, echo ảnh, actual Meta send result, partial send và lưu external message IDs. Mock rejection không còn bị đánh SUCCEEDED; unknown/partial vẫn UNCERTAIN, không retry mù.
- R3: lỗi AI/no-stock/guardrail chuyển WAITING_HUMAN + unread khi version còn khớp; không ghi đè human takeover hoặc context mới; không lộ `policy_v1.0` hay tự bịa bảo hành khi catalog không có.
- R4: UTC/naive UTC/+07, qua ngày/tháng/năm, timestamp API explicit UTC và giờ UI UTC+7. Không sửa timestamp DB hoặc giờ hệ thống.
- R5: repro 125 tin ban đầu FAIL do trả 100 tin cũ nhất; nay trả 100 mới nhất theo thứ tự ổn định và cho tải lịch sử bằng cursor. Codex review thêm hai biên datetime gây OverflowError; yêu cầu Antigravity sửa validation và giữ ca regression; đã READY_FOR_REVIEW follow-up.

Kiểm tra độc lập sau source R5: 32 pytest liên quan inbox/AI/ảnh/sync/timezone/status PASS; Node send races 5 PASS, state races 6 PASS, R7 modal/copilot PASS; Ruff toàn bộ app/tests PASS, Mypy 65 source files PASS, JS syntax PASS. Chrome headless với actual render function giữ scrollTop=200 khi polling thêm tin. Suite toàn bộ trước R5: 377 passed, 9 skipped; không dùng số này làm kết quả cuối sau R5.

### Giới hạn bằng chứng live và mục tiêu Pancake

Chỉ đọc được Facebook Long Nguyen đang chat page test một lần bằng native Chrome DevTools MCP; các lần tiếp theo gặp 403/timeout. Không xác nhận gửi được tin QA mới. Không đổi quyền trình duyệt, không vượt auth, không retry lịch sử hoặc gửi sang khách khác. Repro ảnh, lỗi AI và lịch sử dùng SQLite/mock offline, không phải bằng chứng Meta end-to-end.

Chưa nghiệm thu tương đương Pancake. Cần live xác minh text/ảnh hai chiều, echo/dedup, unread và reconnect, AI/human takeover, hai Sale thao tác đồng thời; cần đánh giá thêm receipt delivered/read, outbound video/audio/file, tìm kiếm/lọc/quyền Sale và quy trình đơn hàng theo nhu cầu vận hành thật. Đây là backlog đánh giá, không phải tuyên bố tất cả đang lỗi hoặc đã có đủ chức năng.

Kết quả suite cuối, restart và smoke runtime sẽ ghi tiếp bên dưới sau khi hoàn tất.

### Limitations & scope notes (R5)
- Kiểm thử chạy hoàn toàn offline (SQLite/Node); chưa restart Bridge đang chạy và chưa kiểm live trên Facebook.
- Giữ chặt phạm vi lịch sử Inbox R5 và bảo toàn toàn bộ sửa R1–R4.

READY_FOR_REVIEW INBOX-QA-R5 (review follow-up)

### Follow-up fix (R5 cursor overflow)
- `bridge/app/api/routes_ops.py`: `_decode_message_cursor` bọc cả `datetime.fromisoformat(...)` và `normalize_utc_datetime(parsed_dt)` trong `except (ValueError, OverflowError)` để trả HTTP `400` (`Invalid cursor timestamp`) thay vì `OverflowError` 500 khi gặp biên `0001-01-01T00:00:00+07:00` hoặc `9999-12-31T23:59:59-07:00`. Không đổi helper chung `normalize_utc_datetime`, giữ nguyên test của Codex trong `bridge/tests/test_inbox_qa_history.py`.

### Verification results (R5 review follow-up)
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_history.py`: 5 passed, 1 warning (gồm `test_cursor_datetime_overflow_is_validation_error`).
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 6/6 PASS.
- `node bridge/tests/check_r7_inbox_js.mjs`: PASS.
- `ruff check --no-cache app/api/routes_ops.py tests/test_inbox_qa_history.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r5 app/api/routes_ops.py`: PASS (`Success: no issues found in 1 source file`).

## Kết quả cuối độc lập — 08:42 UTC+7, 2026-11-29

- `uv run pytest -q`: **382 passed, 9 skipped, 1 warning**, 366.24s. Warning có sẵn là Starlette/httpx deprecation; không thêm dependency để che warning.
- `uv run ruff check app tests`: PASS; `uv run mypy app`: PASS (65 source files); `node --check app/web/static/app.js`: PASS.
- Node actual handler: send races 5 PASS, state races 6 PASS; R7 modal/copilot PASS.
- Chrome headless riêng, viewport 1440x1000 và 390x1000: HTTP 200, 0 pageerror, không horizontal overflow, composer enabled sau load, API test conversation HTTP 200. Tất cả non-GET được chặn/mock và external HTTP bị abort; admin token chỉ gắn request localhost. Không gửi tin Facebook hoặc thay unread/typing qua UI smoke.
- Dịch vụ trước/sau vẫn port 8080, PID **16448**, health `ok`, STOP_ALL=false, catalog_stale=false. API runtime **chưa có has_more/next_cursor**, nên không được coi là backend mới đã deploy.
- Cố restart đúng Bridge sau full suite bị công cụ từ chối **trước khi chạy lệnh**: `rejected: blocked by policy`. Lệnh dự định kiểm tra SENDING/LEASED, xác minh đúng process, stop process và start lại hidden cùng venv/host/port. Không retry qua cách khác hoặc nhờ Antigravity vượt rejection. Vì chưa restart, không có smoke runtime backend mới; các bằng chứng backend mới là offline tests.
- Chưa xác nhận live Facebook text/ảnh hai chiều, chưa nghiệm thu ổn định dài hạn hoặc đủ chức năng tương đương Pancake. Source sửa xong qua năm vòng, bản backend đang chạy chưa nạp. Không tuyên bố hoàn tất mục tiêu sản phẩm.

RECEIVED INBOX-QA-R6

READY_FOR_REVIEW INBOX-QA-R6

### Files changed (INBOX-QA-R6)
- `bridge/app/connectors/meta_graph.py`:
  - Thêm `_parse_meta_created_time_utc` (stdlib `datetime.fromisoformat`, chuyển offset/+0000/+07:00 hoặc naive sang aware UTC; bắt `ValueError`/`OverflowError` và fallback có chủ ý sang `utcnow()` khi thiếu/lỗi mà không làm mất tin hay crash).
  - Thêm `_normalize_graph_message_attachments` chuẩn hóa cấu trúc Graph API (`image_data`/`video_data`/`file_url`/`mime_type`) để tái dùng `_format_meta_message_content` và `sanitize_safe_https_attachment_url` (chỉ giữ HTTPS công khai an toàn, placeholder rõ cho audio/video/file hoặc URL bị chặn; không fetch URL đính kèm).
  - Thêm `_apply_external_meta_takeover` dùng quy tắc takeover hiện có: chuyển `HUMAN_ACTIVE`, tăng `handoff_version`, ghi `takeover_acked_at`, hủy AI task `PENDING`/`LEASED` sang `CANCELLED_STALE` (không đụng `UNCERTAIN`/lịch sử), xóa AI draft và đánh dấu đã đọc.
  - `sync_meta_page_conversations_to_inbox`: yêu cầu thêm `attachments{id,mime_type,name,file_url,image_data,video_data}` từ Graph API; lưu đúng `created_at` UTC đã parse; khử trùng lặp idempotent khi lặp poll (không tăng unread hay `handoff_version` lặp lại); phân biệt own echo (kể cả secondary image echo qua `sent_meta_message_ids`) với external Sale reply; trong cùng batch nếu có attachment mới hơn hoặc external Sale reply (hoặc timestamp không rõ kèm attachment/external Sale) sẽ xóa `latest_customer_text_by_conv` để AI không trả lời nhầm text cũ.
- `bridge/tests/test_inbox_qa_polling.py`:
  - Giữ nguyên 3 repro gốc của Codex và bổ sung regression offline (SQLite + `httpx.MockTransport`) cho: kiểm tra query fields có `attachments{...}`, ảnh có caption + chặn URL độc hại + placeholder audio/video + timestamp `+07:00`/lỗi/overflow, lặp poll idempotent + không đụng `UNCERTAIN`, own secondary image echo không duplicate/takeover, attachment mới hơn trong cùng batch chặn AI trả lời text cũ, và text inbound thuần vẫn kích hoạt `AI_AUTO`.

### Verification results (R6)
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_polling.py`: 6 passed.
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_qa_attachments.py tests/test_standalone_omnichannel_sync_and_r2.py tests/test_realtime_omnichannel_and_preapproved_post.py`: 12 passed, 1 warning (tổng 18 passed trên nhóm mục tiêu R6).
- `ruff check --no-cache app/connectors/meta_graph.py tests/test_inbox_qa_polling.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r6 app/connectors/meta_graph.py`: PASS (`Success: no issues found in 1 source file`).

### Limitations & scope notes (R6)
- Chỉ sửa nhánh polling Meta (`sync_meta_page_conversations_to_inbox`) và test offline; không đổi webhook timestamp (giữ scope nhỏ), không rewrite dữ liệu lịch sử DB, không restart Bridge, không live send Facebook.
- Giữ nguyên toàn bộ sửa R1–R5.

RECEIVED INBOX-QA-R7

READY_FOR_REVIEW INBOX-QA-R7

### Files changed (INBOX-QA-R7)
- `bridge/app/autosale/inbox_pro.py`:
  - `mark_conversation_read`: bổ sung tham số tùy chọn `expected_context_version: int | None` và `last_seen_message_id: str | None` (không sửa schema baseline, tương thích hoàn toàn client cũ). Nếu `Conversation.context_version` đã tăng hoặc có tin nhắn mới hơn `last_seen_message_id` thì giữ nguyên trạng thái unread và trả `marked_read=False, stale=True`.
- `bridge/app/api/routes_ops.py`:
  - `POST /api/chat/{conversation_id}/mark-read`: nhận thêm form field tùy chọn `expected_context_version` và `last_seen_message_id`, chuyển vào `mark_conversation_read`.
  - `GET /api/chat/{conversation_id}/messages`: trả thêm `conversation.context_version` để client gửi watermark chính xác.
- `bridge/app/web/static/app.js`:
  - `activateConvItem`: bỏ việc xóa badge unread và gọi `/mark-read` sớm ngay lúc click; thay bằng lưu `pendingAutoMarkReadConvId` và tăng `markReadGen` để vô hiệu hóa request đánh đọc cũ.
  - `loadSelectedConversation`: chỉ gọi `markConvReadOnServer` (kèm `expected_context_version` & `last_seen_message_id`) SAU KHI tải & render thành công cho đúng `selectedConvId` và khi `autoMarkRead` được bật; lỗi GET/JSON/mạng giữ nguyên badge unread và không gửi `/mark-read`.
  - `markConvReadOnServer`: chỉ xóa UI `is-unread` sau khi POST `/mark-read` trả HTTP OK + JSON hợp lệ + `ok=true` + khớp `markReadGen`/`selectedConvId`/`conversation_id` + `is_unread===false && stale!==true`; nếu POST lỗi hoặc `stale=true` thì giữ nguyên badge unread.
  - `markConvUnreadOnServer`: tăng `markReadGen` và xóa `pendingAutoMarkReadConvId` để thao tác manual unread không bị request tự đánh đọc đang bay ghi đè.
- `bridge/tests/check_inbox_state_races.mjs` & `bridge/tests/test_inbox_qa_unread.py`:
  - Giữ nguyên repro gốc của Codex (`Failed conversation load preserves unread without sending mark-read`) và bổ sung regression Node/pytest cho: chỉ clear sau render + POST ok, POST lỗi giữ unread, `autoMarkRead=false` giữ unread, switch A->B bỏ qua response A, server trả `stale=true` giữ unread, tin mới đến giữa GET và POST giữ unread (theo cả `expected_context_version` và `last_seen_message_id`), client cũ không watermark vẫn hoạt động, và manual unread không bị xóa khi GET.

### Verification results (R7)
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 9/9 PASS (gồm ca repro mới của Codex + 2 ca R7 bổ sung).
- `node bridge/tests/check_r7_inbox_js.mjs`: PASS.
- `PROFILES_BASE_DIR=%TEMP%\citilap_profiles_test pytest -p no:cacheprovider -q tests/test_inbox_qa_unread.py tests/test_inbox_r1_status.py tests/test_inbox_ux_fixes_v24.py tests/test_inbox_qa_history.py`: 17 passed, 1 warning.
- `ruff check --no-cache app/autosale/inbox_pro.py app/api/routes_ops.py tests/test_inbox_qa_unread.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r7 app/autosale/inbox_pro.py app/api/routes_ops.py`: PASS (`Success: no issues found in 2 source files`).

### Limitations & scope notes (R7)
- Toàn bộ xác minh chạy offline (SQLite/Node); không restart Bridge đang chạy, không live send hay tác động DB vận hành.
- Giữ nguyên toàn bộ sửa R1–R6 và các invariant `AGENTS.md`.

READY_FOR_REVIEW INBOX-QA-R7 (review follow-up)

### Independent review checkpoint — R6/R7

- Final full offline suite: **391 passed, 9 skipped, 1 warning in 381.73s**. Warning: existing Starlette testclient/httpx deprecation; no dependency changes.
- Codex independently reproduced polling attachment loss, incorrect imported timestamps, and missing external-Sale takeover before R6; 19 related pytest checks passed after fixes.
- Codex independently reproduced unread clearing on failed history load and stale SQLAlchemy identity-map context before R7; retained regression checks passed after fixes.
- Final-source checks: Ruff (`app tests`), Mypy (65 source files), JS syntax, Node send races (5), state races (9), and modal/Copilot checks all passed independently.
- Headless smoke at 1440x1000 and 390x1000: no JS errors or horizontal overflow; composer enabled and 23 messages rendered. Smoke used new static JS with the existing old backend, so it does not establish deployment acceptance.
- Live test evidence and outstanding runtime defects: `docs/31-inbox-qa-live-evidence.md`. Test text, manual reply, outbound image, note, label toggle, and HUMAN_ACTIVE behavior verified; inbound captionless image still missing on old runtime.
- Bridge restart was rejected by automatic tool review (`blocked by policy`). No alternate restart attempted. Runtime acceptance of source fixes remains pending.

### Follow-up fix (R7 cached identity-map version reload & PG row lock)
- `bridge/app/autosale/inbox_pro.py`: trên nhánh có watermark (`expected_context_version is not None or bool(clean_last_seen)`) của `mark_conversation_read`, đọc lại `Conversation` bằng `select(Conversation).where(...).execution_options(populate_existing=True)` (và `.with_for_update()` trên PostgreSQL để serialize check+write với inbound update), đồng thời đọc lại `ConversationInboxState` với `populate_existing=True`. Nhánh legacy không có watermark giữ nguyên `db.get(...)` để không ghi đè thay đổi chưa flush trong session của caller. Giữ nguyên test của Codex trong `bridge/tests/test_inbox_qa_unread.py`.

### Verification results (R7 review follow-up)
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_unread.py`: 3 passed, 1 warning (gồm `test_mark_read_reloads_cached_conversation_version`).
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 9/9 PASS.
- `node bridge/tests/check_r7_inbox_js.mjs`: PASS.
- `ruff check --no-cache app/autosale/inbox_pro.py tests/test_inbox_qa_unread.py`: PASS (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r7 app/autosale/inbox_pro.py`: PASS (`Success: no issues found in 1 source file`).

RECEIVED INBOX-QA-R8


### INBOX-QA-R8 — Filtered conversation list snapshot reconciliation

#### Baseline reproduction
- `cd bridge; .\.venv\Scripts\python.exe tests\check_inbox_list_polling.py`: FAIL — `AssertionError: Filtered polling retained absent conversation: ['A', 'B']`.

#### Files changed (R8)
- `bridge/app/web/static/app.js`:
  - Added monotonic poll generation tracking (`livePollGen`, `appliedLivePollGen`) in `pollInboxRealtime` so delayed responses from older overlapping polls cannot overwrite a newer applied snapshot, and guarded post-poll `loadSelectedConversation` refresh with `myPollGen === livePollGen`.
  - Validated `/api/inbox/live` responses strictly (`res.ok`, valid JSON object, `data.ok === true`, `Array.isArray(data.conversations)`, and every conversation entry is an object with non-empty `id`); HTTP errors, network failures, invalid JSON, or malformed payloads are ignored and preserve the existing sidebar list and count.
  - Reconciled `#pk-conv-list` against valid snapshots: removes any `[data-pk-conv-item]` row absent from `keepIds`, renders `.pk-empty-list` on empty `[]` snapshots, removes `.pk-empty-list` and updates/inserts/reorders rows + rebinds click handlers on recovery, and keeps `#pk-total-conv-count` synced to `validItems.length` (matching SSR `{{ conversations|length }}`).
  - Preserved `selectedConvId`, composer draft (`#pk-live-reply-input`), and attached media (`#pk-reply-media-ids`) when the active conversation leaves the filtered sidebar without silently switching recipients.
- `bridge/tests/check_inbox_list_polling.py`:
  - Kept original isolated headless Chrome repro (all network aborted) and expanded coverage for: absent-row removal while preserving active conversation/draft/media, empty snapshot -> `.pk-empty-list` + count `0`, recovery from empty -> exact row ordering & count + working click handler, 7 bad/malformed/error/network-failure response modes preserving list & count, and overlapping poll race (`Poll 2` resolves before `Poll 1`).

#### Verification results (R8)
- `cd bridge; .\.venv\Scripts\python.exe tests\check_inbox_list_polling.py`: PASS (`PASS filtered polling removes absent rows, handles empty/recovery, preserves draft, ignores bad/stale polls`).
- `node --check bridge/app/web/static/app.js`: PASS.
- `node bridge/tests/check_inbox_send_races.mjs`: 5/5 PASS.
- `node bridge/tests/check_inbox_state_races.mjs`: 9/9 PASS.
- `node bridge/tests/check_r7_inbox_js.mjs`: PASS.
- `cd bridge; .\.venv\Scripts\ruff.exe check --no-cache tests\check_inbox_list_polling.py`: PASS (`All checks passed!`).

#### Notes / Limitations
- All checks ran offline/isolated with no network, no live sends, no Bridge restart, and no operational DB or `.env` changes; all R1–R7 fixes and `AGENTS.md` invariants preserved.
- In sandbox on Windows, venv binaries (`.\.venv\Scripts\python.exe`, `.\.venv\Scripts\ruff.exe --no-cache`) were invoked directly to avoid write-denied `.venv/.lock` / `.ruff_cache`.

READY_FOR_REVIEW INBOX-QA-R8

### Independent acceptance — R8

Codex reran the real-app.js headless Chrome regression independently: PASS, including filtered removal, empty/recovery, preserved draft/media/recipient, malformed snapshots and overlapping polls. Extra independent null/missing-ID snapshot probe also PASS after final source. Node send5/state9/modal-Copilot checks and regression-file Ruff PASS. R8 accepted for source; operational backend remains old. R9 original tests independently FAIL in all4 SSR/live × unread/read cases; R10 missing attachment test also FAIL before fixes.

RECEIVED INBOX-QA-R9

### INBOX-QA-R9 — Returning customers hidden behind `Conversation.created_at` window

#### Baseline reproduction
- `cd bridge; .\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -q tests\test_inbox_qa_list_window.py`: **4 failed** (all 4 parametrized cases: `unread` True/False × `/api/inbox/live` and `/inbox` SSR).

#### Files changed (R9)
- `bridge/app/autosale/inbox_pro.py`:
  - Added minimal shared SQL helper `query_inbox_conversations_window(db, channel=..., q=..., handoff=..., outcome=..., limit=60)`.
  - Applies all Inbox filters (`channel` including `PANCAKE` vs `FANPAGE` exclusion, `handoff`, `outcome`, `q`) and joins a SQL aggregate subquery (`GROUP BY Message.conversation_id` → `MAX(Message.created_at)`) plus `LEFT OUTER JOIN ConversationInboxState` (guarded by `_has_inbox_state_table`) so SQL orders by `(unread_rank DESC, COALESCE(last_msg_at, Conversation.created_at) DESC NULLS LAST, Conversation.created_at DESC NULLS LAST, Conversation.id DESC)` **before** applying `LIMIT 60` without loading all conversations/messages into Python.
- `bridge/app/api/routes_ui.py` (`/inbox` SSR) & `bridge/app/api/routes_ops.py` (`/api/inbox/live`):
  - Replaced the duplicated `order_by(Conversation.created_at.desc()).limit(100)` selection with `query_inbox_conversations_window(..., limit=60)`.
  - Added deterministic tie-breaks to per-window message lookup (`Message.created_at.desc(), Message.id.desc()`) and UTC-normalized final card/item ordering (`(is_unread, sort_ts, conv_created_ts, conv_id)` descending) so SSR and `/api/inbox/live` stay identical and bounded at 60.
- `bridge/tests/test_inbox_qa_list_window.py`:
  - Retained all 4 original parametrized repro tests untouched and added regression coverage for: bounded 60-item limit, unread-without-messages priority over newer read conversations, read returning customer ordering, SSR/live exact parity, combined filters (`FANPAGE` excluding `PANCAKE`, `WAITING_HUMAN`, `QUALIFIED`, `q`) applied before windowing, and deterministic tie-breaking.

#### Verification results (R9)
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_list_window.py` (original 4 cases immediately after fix): **4 passed, 1 warning**.
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_list_window.py tests/test_inbox_qa_unread.py tests/test_inbox_qa_history.py tests/test_inbox_qa_timezone.py`: **17 passed, 1 warning** (6 in `test_inbox_qa_list_window.py` + 11 existing R4/R5/R7 tests).
- `ruff check --no-cache app/autosale/inbox_pro.py app/api/routes_ui.py app/api/routes_ops.py tests/test_inbox_qa_list_window.py`: **PASS** (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r9 app/autosale/inbox_pro.py app/api/routes_ui.py app/api/routes_ops.py`: **PASS** (`Success: no issues found in 3 source files`).

#### Notes / Limitations
- R10 repro was intentionally left untouched per instructions (R9 only).
- All checks ran 100% offline on SQLite with existing R1–R8 fixes and `AGENTS.md` invariants preserved; no Bridge restart, live sends, operational DB/migration, or `.env` changes.

READY_FOR_REVIEW INBOX-QA-R9

### Independent acceptance — R9

Codex reviewed SQL ordering before LIMIT60, optional inbox-state table handling, deterministic message/conversation tie-breaks, and shared filter behavior. Independent pytest list-window/timezone/unread/UX: **18 passed, 1 warning**. Ruff changed files PASS; Mypy three changed source files PASS. Original four returning-customer regressions retained. Source accepted; no operational restart or live acceptance claimed.

RECEIVED INBOX-QA-R10

### INBOX-QA-R10 — Atomic media attachment validation before human-reply side effects

#### Baseline reproduction
- `cd bridge; .\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -q tests\test_inbox_qa_media_validation.py`: **1 failed** (`assert 200 in (400, 404, 422)` — missing selected media was silently dropped and queued as text-only reply).

#### Files changed (R10)
- `bridge/app/api/routes_ops.py` (`send_human_reply_from_chat_ui_endpoint`):
  - Deduplicates repeated IDs in `media_asset_ids_csv` while preserving selection order (`dict.fromkeys`).
  - Enforces the 4-attachment limit explicitly with HTTP `400` instead of silently truncating via `[:4]`.
  - Validates the entire media selection via `resolve_media_asset_path(db, mid)` **before** calling `handle_chatwoot_message_webhook` or triggering any `Message`, `Task`, handoff, Chatwoot sync, or worker tick side effects.
  - Catches only expected `FileNotFoundError` (missing DB record, unsafe/invalid filename, or file missing on disk), collects all missing IDs, and returns HTTP `422` with a clear error detail naming the unavailable IDs (existing frontend error path preserves composer draft & selected media); unexpected storage/permission errors are no longer silently masked.
- `bridge/tests/test_inbox_qa_media_validation.py`:
  - Retained the original Codex repro test untouched and added temp-directory (`tmp_path`) regression tests covering: mixed valid+missing atomic rejection (preserving `handoff_state`/`handoff_version`/`context_version` and creating no `Message`/`Task`), DB-present but missing-on-disk asset rejection (`422`), `>4` attachments rejection (`400`, no truncation), deduplication preserving order + valid image-only send (`200`), and non-masking of unexpected `PermissionError` storage failures.

#### Verification results (R10)
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_media_validation.py` (original test immediately after fix): **1 passed, 1 warning**.
- `pytest -p no:cacheprovider -q tests/test_inbox_qa_media_validation.py tests/test_inbox_r1_status.py tests/test_inbox_qa_attachments.py`: **16 passed, 1 warning** (6 R10 + 6 R1 + 4 R2).
- `ruff check --no-cache app/api/routes_ops.py tests/test_inbox_qa_media_validation.py`: **PASS** (`All checks passed!`).
- `mypy --cache-dir=%TEMP%\mypy_r10 app/api/routes_ops.py`: **PASS** (`Success: no issues found in 1 source file`).
- `node bridge/tests/check_inbox_send_races.mjs`: **5/5 PASS**.

#### Notes / Limitations
- R11 was not started per instructions (R10 only).
- All tests ran 100% offline using `tmp_path` media fixtures and SQLite; existing R1–R9 fixes and `AGENTS.md` invariants preserved; no Bridge restart, live sends, operational DB/media, or `.env` changes.

READY_FOR_REVIEW INBOX-QA-R10

### Independent acceptance — R10

Codex reviewed complete-selection validation before side effects, preserved attachment ordering/deduplication, explicit max4, and FileNotFoundError-only handling. Independent pytest media-validation/status/attachments/media-SSRF-stream: **74 passed, 1 warning**. Ruff changed files PASS. Missing media no longer creates partial text-only sends; mixed invalid selection keeps handoff versions unchanged. Valid image-only case retained. No operational media/DB changes.

RECEIVED INBOX-QA-R11

### INBOX-QA-R11 — Same-tab per-conversation draft & media recovery via `sessionStorage`

#### Baseline reproduction
- `cd bridge; .\.venv\Scripts\python.exe tests\check_inbox_draft_recovery.py`: **FAIL** — `AssertionError: Refreshing Inbox lost unsent reply`.

#### Files changed (R11)
- `bridge/app/web/static/app.js`:
  - Added minimal native `sessionStorage` persistence (`citilap_inbox_drafts_v1`, versioned `{v: 1, drafts: ...}`) with safe in-memory `convDrafts` fallback whenever `sessionStorage` is unavailable, blocked (`SecurityError`), or quota-denied (`QuotaExceededError`).
  - Persists only bounded per-conversation `text` (max 8000 chars) and minimal validated attachment metadata `{id, title, url}` (max 4 items; strictly allows only `/api/media/files/<safe>` or explicit `http(s)://` URLs; rejects `data:`, `javascript:`, path traversal, and strips extra fields/tokens/bytes), bounded to the 25 most recently updated conversations.
  - Hydrates persisted drafts on init (`loadPersistedDrafts`), safely clearing corrupt JSON or invalid root shapes without breaking the composer, and restores the active conversation's draft on initial load (`if (selectedConvId && convDrafts.has(selectedConvId)) restoreDraftForConv(selectedConvId)`) without auto-sending or switching recipients.
  - Syncs `sessionStorage` on every `saveCurrentDraft` and `pruneSentDraftForConv` call so clearing text/attachments deletes empty drafts, acknowledged sends (including out-of-order background sends) prune persistent drafts immediately, and failed/unconfirmed sends preserve persisted drafts across reload.
- `bridge/tests/check_inbox_draft_recovery.py`:
  - Retained the original isolated real-Chrome reload repro and expanded coverage for: minimal persisted metadata hygiene (no extra secret fields), no auto-send on reload, per-customer isolation across switches & reloads (no cross-customer bleed), failed send (`422`) preserving persisted draft across reload, out-of-order acknowledged send of A while viewing B pruning A persistently without affecting B, clearing draft removing `sessionStorage` key so reload does not resurrect it, corrupt JSON & unsafe `javascript:`/`data:` URL handling, and `SecurityError`-blocked `sessionStorage` falling back cleanly to in-memory switching.

#### Verification results (R11)
- `cd bridge; .\.venv\Scripts\python.exe tests\check_inbox_draft_recovery.py` (original repro immediately after fix): **PASS**.
- `cd bridge; .\.venv\Scripts\python.exe tests\check_inbox_draft_recovery.py` (expanded): **PASS**.
- `cd bridge; .\.venv\Scripts\python.exe tests\check_inbox_list_polling.py` (R8 browser regression): **PASS**.
- `node --check bridge/app/web/static/app.js`: **PASS**.
- `node bridge/tests/check_inbox_send_races.mjs`: **5/5 PASS**.
- `node bridge/tests/check_inbox_state_races.mjs`: **9/9 PASS**.
- `node bridge/tests/check_r7_inbox_js.mjs`: **PASS**.
- `cd bridge; .\.venv\Scripts\ruff.exe check --no-cache tests\check_inbox_draft_recovery.py`: **PASS** (`All checks passed!`).

#### Notes / Limitations
- Scope limited strictly to native same-tab `sessionStorage` recovery with in-memory fallback (no backend table, no new dependency).
- All checks ran offline/isolated with R1–R10 fixes and `AGENTS.md` invariants intact; no Bridge restart, live sends, operational DB, or `.env` modifications.

READY_FOR_REVIEW INBOX-QA-R11
