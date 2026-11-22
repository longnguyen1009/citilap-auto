# 05 - Hợp đồng Dữ liệu, Đồng bộ, Handoff, Lease & Restore

- **Phiên bản:** v0.6 (Vòng 5 — Bổ sung Chatwoot mapping, `outbound_dispatches`, `publish_plans`, `EXPIRED` & state transition theo R4-02; khóa AI bằng `sync_state=BACKFILLING` theo R4-03)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Hợp đồng `CatalogAdapter` (Google Sheets) & DB Bridge tối thiểu (R3-02, R3-03)

### 1.1. Hợp đồng cột Google Sheets (Chỉ Bridge đọc)
- **Enum `status` duy nhất:** `CON_HANG` | `HET_HANG` | `DAT_COC` | `SAP_VE`.
- **Cache & Độ mới:** Cache TTL 5 phút; stale nếu `now - fetched_at > 30 phút` hoặc lỗi HTTP → cấm khẳng định giá/tồn kho.

| Cột | Kiểu | Bắt buộc | Quy tắc kiểm lỗi |
|---|---|---|---|
| `sku` | String (UNIQUE) | Có | Rỗng hoặc trùng SKU → loại dòng, ghi cảnh báo |
| `model_name` | String | Có | Rỗng → loại dòng |
| `specs_summary` | String | Có | Không được tự bịa thông số không có trong cột này |
| `price_vnd` | Integer (>0) | Có | Sai định dạng / ≤ 0 → loại dòng |
| `status` | Enum | Có | **Chỉ `status == CON_HANG`** mới được phép chào bán (`DAT_COC`, `SAP_VE`, `HET_HANG` đều bị chặn) |
| `image_urls` | String (CSV URL) | Không | Chỉ chấp nhận HTTPS hợp lệ, tối đa 4 ảnh, ≤ 10MB/ảnh |
| `warranty_note` | String | Không | Ngoại lệ bảo hành riêng của máy; trống → dùng `policy_version` chung |
| `source_updated_at` | Timestamp (`+07:00`) | Có | Phân biệt với `fetched_at` (thời điểm đồng bộ thành công) |

- **Pre-send Catalog Check (áp dụng cho mọi chế độ: `AI_AUTO`, `AI_DRAFT`, Comment, Đăng bài):** Đối chiếu đúng các `referenced_skus` với snapshot mới nhất; nếu **`status != CON_HANG`** hoặc bất kỳ trường thương mại nào đã dùng (`price_vnd`, `warranty_note`, `specs_summary`, `policy_version`) thay đổi → **chặn gửi**, ghi `BLOCKED_CATALOG_CHANGED`.

### 1.2. Thực thể DB Bridge tối thiểu (`bridge` schema trên PostgreSQL — R4-02)
- `accounts`: `id (PK)`, `channel_type`, `chatwoot_inbox_id (UNIQUE)`, `group_mode`, `messenger_mode`, `stop_flag (BOOL)`, `status`.
- `account_locks`: `account_id (PK)`, `lock_owner`, `lock_generation (BIGINT)`, `lock_until`.
- `system_flags`: `key (PK)` (vd: `STOP_ALL`), `value`, `updated_at`.
- `groups`: `id (PK)`, `fb_group_id (UNIQUE)`, `allow_comment`, `allow_post`, `assigned_account_id`, `last_seen_post_cursor`.
- `discovered_posts`: `id (PK)`, `fb_post_id (UNIQUE nullable)`, `group_id`, `status` (`NEW`/`SKIPPED`/`UNCERTAIN_ID`/`COMMENTED`/`UNCERTAIN`), `assigned_account_id`.
- `publish_plans` *(vòng đời bài Group/Page)*: `id (PK)`, `account_id`, `target_type` (`GROUP`/`PAGE`), `target_id`, `referenced_skus_json`, `status` (`PLANNED`/`SUBMITTED`/`PENDING_APPROVAL`/`APPROVED`/`REJECTED`/`UNKNOWN`), `external_post_id (nullable)`.
- `tasks`: `id (PK)`, `account_id`, `conversation_id (nullable)`, `origin` (`AI`/`HUMAN`), `type`, `priority`, `idempotency_key (UNIQUE)`, `status` (`PENDING`/`LEASED`/`SENDING`/`SUCCEEDED`/`FAILED`/`UNCERTAIN`/`CANCELLED_STALE`/`EXPIRED`/`QUARANTINED_RESTORE`), `expected_handoff_v`, `expected_context_v`, `expected_policy_v`, `lease_owner`, `lease_generation`, `lease_until`, `deadline_at`.
- `outbound_dispatches` *(đối soát echo/nguồn gửi)*: `dispatch_id (PK)`, `task_id`, `channel_type`, `account_id`, `source_id` (`br:{dispatch_id}`), `external_msg_id (nullable)`, `UNIQUE(channel_type, account_id, external_msg_id)`.
- `conversations`: `id (PK)`, `channel_type`, `account_id`, `external_thread_id`, `chatwoot_conversation_id (UNIQUE)`, `handoff_state`, `handoff_version (BIGINT)`, `context_version (BIGINT)`, `last_seen_cursor`, `backfill_anchor_cursor`, `sync_state` (`READY`/`BACKFILLING`/`SYNC_GAP`), `takeover_acked_at`, `UNIQUE(channel_type, account_id, external_thread_id)`.
- `messages`: `id (PK)`, `conversation_id`, `channel_type`, `account_id`, `external_msg_id`, `chatwoot_message_id (UNIQUE nullable)`, `sender_origin`, `source_id`, `UNIQUE(channel_type, account_id, external_msg_id)`.
- `audit_logs`: `id (PK)`, `actor`, `action`, `workflow_run_id`, `task_id`, `result`, `created_at`.
- **Khóa Idempotency:** `post:{account_id}:{plan_id}`, `comment:{fb_post_id}`, `reply:{fb_post_id}:{parent_comment_id}:{trigger_id}`, `msg:{conversation_id}:{context_version}`.

### 1.3. Bảng chuyển trạng thái `tasks` tối thiểu (R4-02)
- `PENDING → LEASED` (nhận task nguyên tử) hoặc `EXPIRED` (quá `deadline_at`) hoặc `CANCELLED_STALE` (takeover/đổi ngữ cảnh) hoặc `QUARANTINED_RESTORE` (sau restore).
- `LEASED → SENDING` (qua `authorize_dispatch`) hoặc `PENDING` (hết `lease_until` trước khi vào `SENDING`, tăng `lease_generation + 1`) hoặc `CANCELLED_STALE` / `QUARANTINED_RESTORE`.
- `SENDING → SUCCEEDED` / `FAILED` (có xác nhận lỗi trước khi nền tảng nhận) / `UNCERTAIN` (timeout hoặc crash trước khi lưu kết quả).
- `UNCERTAIN` và `QUARANTINED_RESTORE`: **không bao giờ tự retry**, chỉ chuyển trạng thái sau khi người vận hành đối soát.

---

## 2. Cơ chế Handoff, Takeover ACK & Timeline Race (Giải quyết R2-01 — P0)

### 2.1. Tách biệt `account_action_mode` và `handoff_state` (R2-04)
- **Cấp tài khoản (`account_action_mode`):**
  - `group_mode`: `AI_AUTO` (Phase 1) | `AI_DRAFT` | `OFF`.
  - `messenger_mode`: `HUMAN_ONLY` (Phase 1 — mặc định theo chỉ đạo chủ shop) | `AI_AUTO` (Phase 2) | `AI_DRAFT`.
- **Cấp hội thoại (`handoff_state` — dùng khi `messenger_mode != HUMAN_ONLY`):** `AI_AUTO` | `AI_DRAFT` | `WAITING_HUMAN` | `HUMAN_ACTIVE` | `READY_FOR_AI`.
- **Phân biệt mốc tiếp quản:**
  - `takeover_requested_at`: thời điểm nhân viên bấm tiếp quản trên Chatwoot/Bridge UI.
  - `takeover_acked_at`: thời điểm Bridge commit thành công `handoff_state = HUMAN_ACTIVE` và `handoff_version += 1` trong PostgreSQL.
  - **Tiêu chí test chuẩn (không hứa điều bất khả thi):** Mọi task AI **chưa vào trạng thái `SENDING`** tại thời điểm `takeover_acked_at` phải bị hủy 100%.

### 2.2. Timeline xử lý 5 kịch bản Race Condition (Điều kiện đóng R2-01)

| Kịch bản | Diễn biến theo thời gian | Hành vi bắt buộc của hệ thống |
|---|---|---|
| **1. Người bấm tiếp quản TRƯỚC Gate** | `t0` Dify đang chạy → `t1` Người bấm tiếp quản (`takeover_acked_at = t1`, `handoff_v: 1→2`) → `t2` Worker vào Gate | Gate thấy `handoff_v (2) != expected (1)` → **HỦY (`CANCELLED_STALE`)**. 0 tin AI gửi ra. |
| **2. Người bấm tiếp quản SAU Gate / Webhook trễ** | `t0` Worker qua Gate → `SENDING` → `t1` Người bấm tiếp quản trên Chatwoot (webhook tới Bridge lúc `t2`) | Tin AI đang `SENDING` có thể đã tới Facebook (không cam kết thu hồi). Tại `t2`, Bridge commit `HUMAN_ACTIVE`, hủy mọi job AI kế tiếp. |
| **3. Người gửi trực tiếp trên Fanpage Native** | Nhân viên nhắn trực tiếp trên Chatwoot UI → Chatwoot gửi thẳng ra Meta → bắn webhook về Bridge | Bridge nhận webhook `outgoing` của Fanpage → lập tức cập nhật `HUMAN_ACTIVE`, `handoff_v += 1`. Không bao giờ chặn tin của người. |
| **4. Người gửi tin trên Messenger cá nhân (`origin=HUMAN`)** | Nhân viên nhắn trên Chatwoot API Channel → webhook về Bridge | Bridge tạo task `origin=HUMAN`, đồng thời đổi hội thoại sang `HUMAN_ACTIVE`. Worker thực thi task `origin=HUMAN` **bỏ qua AI handoff gate** (chỉ kiểm `stop_flag` & `Action Lock`). |
| **5. Task AI đã vào `SENDING`** | Worker đã bấm gửi trên DOM/API | Không ngắt ngang; hoàn tất xác minh kết quả để tránh tạo trạng thái `UNCERTAIN` giả. |

### 2.3. Transaction tuần tự `authorize_dispatch` vs `commit_takeover` (Giải quyết R3-01 — P0)

*(Áp dụng cho AI Messenger ở Phase 2; với Group ở Phase 1, `authorize_dispatch` bỏ qua phần `conversations` nhưng vẫn kiểm `account_locks`, `tasks` lease, `stop_flag` và `STOP_ALL`.)*

**Nguyên tắc:** Hai transaction tranh **cùng 1 khóa hàng (`SELECT ... FOR UPDATE`) trên `bridge.conversations`**. Transaction luôn ngắn và **commit trước khi thực hiện bất kỳ lời gọi mạng/DOM nào**.

```sql
-- TRANSACTION A: commit_takeover (khi nhân viên tiếp quản hoặc gửi tin)
BEGIN;
  SELECT handoff_state, handoff_version FROM bridge.conversations
  WHERE id = :conv_id FOR UPDATE;

  UPDATE bridge.conversations
  SET handoff_state = 'HUMAN_ACTIVE',
      handoff_version = handoff_version + 1,
      takeover_acked_at = NOW()
  WHERE id = :conv_id;

  -- Hủy toàn bộ task AI chưa vào SENDING
  UPDATE bridge.tasks
  SET status = 'CANCELLED_STALE'
  WHERE conversation_id = :conv_id
    AND origin = 'AI'
    AND status IN ('PENDING', 'LEASED');
COMMIT;
-- CHỈ trả takeover_acked_at cho UI/caller SAU KHI COMMIT thành công.
```

```sql
-- TRANSACTION B: authorize_dispatch (cho task AI Messenger trước khi gửi)
BEGIN;
  -- 1. Tranh cùng khóa hàng hội thoại với commit_takeover
  SELECT handoff_state, handoff_version, context_version, sync_state
  FROM bridge.conversations WHERE id = :conv_id FOR UPDATE;

  -- 2. Kiểm tra điều kiện AI (nếu sai bất kỳ điều kiện nào -> hủy task, ROLLBACK/COMMIT CANCELLED_STALE)
  --    account.messenger_mode = 'AI_AUTO'
  --    AND handoff_state = 'AI_AUTO'
  --    AND handoff_version = :exp_ho_v AND context_version = :exp_ctx_v
  --    AND policy_version = :exp_policy_v AND sync_state = 'READY'

  -- 3. Chuyển LEASED -> SENDING ngay trong cùng transaction (kèm kiểm lease, account_locks, Stop)
  UPDATE bridge.tasks t
  SET status = 'SENDING', sending_started_at = NOW()
  WHERE t.id = :task_id AND t.status = 'LEASED'
    AND t.lease_owner = :worker_id AND t.lease_generation = :task_gen AND t.lease_until > NOW()
    AND EXISTS (SELECT 1 FROM bridge.account_locks l WHERE l.account_id = t.account_id
                AND l.lock_owner = :worker_id AND l.lock_generation = :lock_gen AND l.lock_until > NOW())
    AND NOT EXISTS (SELECT 1 FROM bridge.accounts a WHERE a.id = t.account_id AND a.stop_flag = TRUE)
    AND NOT EXISTS (SELECT 1 FROM bridge.system_flags f WHERE f.key = 'STOP_ALL' AND f.value = 'TRUE');
COMMIT;
-- Chỉ khi UPDATE trả 1 dòng và COMMIT thành công, worker mới gọi mạng/DOM để gửi.
```

- **Kết quả tranh khóa đảm bảo 100%:**
  - Nếu **Transaction A (`commit_takeover`) thắng khóa:** `handoff_version` tăng và task `LEASED` bị đổi sang `CANCELLED_STALE` → khi **Transaction B** vào khóa sẽ thấy 0 dòng hợp lệ và **không gửi**.
  - Nếu **Transaction B (`authorize_dispatch`) thắng khóa:** duy nhất task đó chuyển `SENDING` (được ghi nhận in-flight trước `takeover_acked_at`) → ngay sau đó **Transaction A** vào khóa, cập nhật `HUMAN_ACTIVE`, hủy mọi task AI còn lại và trả ACK.
- **Task `origin = HUMAN`:** Bỏ qua bước kiểm tra điều kiện AI ở bước 2, nhưng **vẫn bắt buộc** kiểm `stop_flag`, `STOP_ALL`, `idempotency_key` và `account_locks`.

---

## 3. Hợp đồng Đồng bộ 2 chiều, Chống vòng lặp & Backfill (Giải quyết R2-02 — P0)

### 3.1. Webhook Router theo loại Inbox (Sửa lỗi bỏ qua `incoming` toàn cục)
Khi Chatwoot bắn webhook `message_created` về Bridge, Bridge định tuyến theo đúng bảng sau:

| `inbox_type` | `message_type` | `private` | `source_id` | Hành động của Bridge |
|---|---|---|---|---|
| `FANPAGE_NATIVE` | `incoming` | `false` | bất kỳ | **Inbound khách mới:** Lưu DB (atomic tx) → cập nhật `context_version` → (Phase 2) tạo task AI. |
| `FANPAGE_NATIVE` | `outgoing` | `false` | bắt đầu `br:` | **Echo của AI:** Bỏ qua (không kích hoạt lại). |
| `FANPAGE_NATIVE` | `outgoing` | `false` | không có `br:` | **Người trả lời trên Chatwoot:** Đổi `HUMAN_ACTIVE`, `handoff_v += 1`. |
| `PERSONAL_API_CHANNEL` | `incoming` | `false` | bất kỳ | **Phản chiếu tin Bridge vừa đẩy vào Chatwoot:** Bỏ qua, không gửi ngược ra Facebook. |
| `PERSONAL_API_CHANNEL` | `outgoing` | `false` | bắt đầu `br:` | **Echo của AI:** Bỏ qua. |
| `PERSONAL_API_CHANNEL` | `outgoing` | `false` | không có `br:` | **Người trả lời trên Chatwoot:** Đổi `HUMAN_ACTIVE` + tạo task `origin=HUMAN` gửi ra Messenger.com. |
| Bất kỳ | bất kỳ | `true` | bất kỳ | **Private Note nội bộ:** Luôn bỏ qua, không gửi ra ngoài. |

### 3.2. Nhận diện nguồn gửi trên Messenger cá nhân & Xử lý `UNKNOWN_OUTGOING`
- **Không dùng hash text ±30s làm bằng chứng khẳng định nguồn.**
- Bridge ưu tiên khớp bằng `external_msg_id` (lấy được ngay sau khi Playwright gửi thành công) hoặc `dispatch_id`.
- Nếu Observer thấy 1 tin nhắn đi trên Messenger.com mà **không khớp `external_msg_id` nào trong `outbound_dispatches`**:
  - Gắn nhãn `sender_origin = UNKNOWN_OUTGOING` (nghi ngờ người nhắn từ điện thoại hoặc echo trễ).
  - **Fail-safe:** Chuyển hội thoại sang `HUMAN_ACTIVE` (tạm dừng AI auto nếu đang ở Phase 2), đồng bộ tin đó vào Chatwoot để nhân viên thấy, không đoán bừa.

### 3.3. Transaction bền vững & Backfill phân trang (Không mất tin khi > 20 tin offline)
- **Atomic Ingest Transaction:** Trong **1 transaction PostgreSQL duy nhất**:
  1. `INSERT INTO messages (...) ON CONFLICT (channel_type, account_id, external_msg_id) DO NOTHING RETURNING id`.
  2. Nếu không insert được (trùng) → commit & trả 200 OK ngay.
  3. Nếu insert thành công → cập nhật `conversations.context_version += 1`, cập nhật `last_seen_cursor` và (nếu cần) insert task vào bảng `tasks`.
- **Backfill khi Reconnect & Khóa AI ngay từ đầu (R4-03):**
  1. Ngay khi reconnect, Bridge đặt `sync_state = 'BACKFILLING'` và chốt `backfill_anchor_cursor = last_seen_cursor`.
  2. Trong suốt thời gian `sync_state == 'BACKFILLING'`: tin nhắn live mới đến vẫn được ingest/dedup và hiển thị trên Chatwoot để **người thấy và trả lời**, nhưng **KHÔNG được đẩy `backfill_anchor_cursor` vượt qua khoảng chưa backfill** và **0 task AI được tạo hoặc authorize** (`sync_state != 'READY'`).
  3. Worker phân trang lùi từng batch 20 tin (tối đa 10 batch = 200 tin/thread). Chỉ khi gặp `backfill_anchor_cursor` và commit đủ history, `sync_state` mới chuyển về `'READY'`. Nếu hết 200 tin vẫn chưa gặp anchor → chuyển `sync_state = 'SYNC_GAP'` (tiếp tục khóa AI, cảnh báo người).

### 3.4. Bảng 8 Event mẫu & Kết quả mong đợi (Điều kiện đóng R2-02)

| # | Kịch bản | Kết quả mong đợi |
|---|---|---|
| 1 | Tin khách mới trên `FANPAGE_NATIVE` (`incoming`) | Lưu DB 1 lần, tăng `context_version`, (Phase 2) tạo 1 task AI |
| 2 | Tin `incoming` trên `PERSONAL_API_CHANNEL` | Router bỏ qua, không gửi ngược ra Facebook |
| 3 | Private Note (`private=true`) nhân viên ghi chú | Router bỏ qua, không gửi ra Facebook |
| 4 | Webhook giao lặp 2 lần cùng `external_msg_id` | `ON CONFLICT DO NOTHING` → 0 tin trùng, 0 task trùng |
| 5 | Echo trễ (> 30s) từ Messenger cá nhân | Không khớp ID → gắn `UNKNOWN_OUTGOING`, chuyển `HUMAN_ACTIVE`, không vòng lặp |
| 6 | Người và AI nhắn cùng câu *"Dạ được"* | Phân biệt qua `external_msg_id` & `source_id=br:...`, không nhầm bằng hash text |
| 7 | Crash ngay sau khi lưu `messages` | Vì lưu message + tăng version + tạo task nằm trong **1 transaction**, crash sẽ rollback sạch; webhook retry sẽ chạy lại trọn vẹn |
| 8 | Offline có 35 tin mới trong 1 thread | Backfill chạy 2 batch (20 + 15) tới đúng `last_seen_cursor`, **không mất 15 tin** |

---

## 4. Account Action Lock, Task Lease, Fencing & Post-Restore Quarantine (Giải quyết R2-03 — P0)

### 4.1. Tách riêng `account_locks` và `tasks` lease
- `SKIP LOCKED` trên bảng `tasks` không ngăn được 2 worker lấy 2 task khác nhau của cùng 1 tài khoản.
- **Giải pháp:** Bắt buộc dùng thêm bảng `account_locks (account_id PK, lock_owner, lock_generation, lock_until)`. Worker phải giữ đồng thời **Task Lease** và **Account Action Lock** trước khi thao tác trình duyệt.

### 4.2. Điều kiện `WHERE` đầy đủ trước khi chuyển `LEASED → SENDING`
```sql
UPDATE bridge.tasks t
SET status = 'SENDING', sending_started_at = NOW()
WHERE t.id = :task_id
  AND t.status = 'LEASED'
  AND t.lease_owner = :worker_id
  AND t.lease_generation = :task_gen
  AND t.lease_until > NOW()
  AND EXISTS (
    SELECT 1 FROM bridge.account_locks l
    WHERE l.account_id = t.account_id
      AND l.lock_owner = :worker_id
      AND l.lock_generation = :lock_gen
      AND l.lock_until > NOW()
  )
  AND NOT EXISTS (
    SELECT 1 FROM bridge.accounts a
    WHERE a.id = t.account_id AND a.stop_flag = TRUE
  )
  AND NOT EXISTS (
    SELECT 1 FROM bridge.system_flags f
    WHERE f.key = 'STOP_ALL' AND f.value = 'TRUE'
  );
```
- **Fencing ngoài DB (vô hiệu worker cũ bị treo):** Trước khi supervisor cấp lại `account_lock` đã hết hạn cho worker mới, supervisor bắt buộc **kill tiến trình Playwright cũ** (hoặc đóng `BrowserContext` của `lock_generation` cũ) để đảm bảo worker cũ không thể bấm nút gửi sau khi mất lock.

### 4.3. Quy tắc Post-Restore Quarantine (Khắc phục lỗ hổng Backup 00:00 → Crash 12:00)
Khi khôi phục PostgreSQL từ bản backup cũ (ví dụ backup lúc 00:00 nhưng sự cố xảy ra lúc 12:00), các task đã gửi thành công lúc 09:00 sẽ quay lại trạng thái `PENDING` trong bản backup.
- **Quy tắc bắt buộc khi khởi động sau Restore:**
  1. Bật `STOP_ALL = TRUE` trước khi chạy Bridge.
  2. Chạy lệnh `bridge-cli post-restore-quarantine`: tự động chuyển **TOÀN BỘ** outbound tasks đang ở trạng thái `PENDING`, `LEASED`, `SENDING` có `created_at <= restore_timestamp` sang trạng thái **`QUARANTINED_RESTORE`**.
  3. Hệ thống **tuyệt đối không tự chạy lại** các task bị quarantine. Admin đối soát trực tiếp trên Facebook hoặc hủy toàn bộ kế hoạch cũ và lên lịch mới có chủ đích trước khi tắt `STOP_ALL`.
