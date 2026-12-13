# 16 - Sổ Vận Hành Khung (Operator Runbook) & Ma trận Trạng thái Kiểm chứng

> **Cập nhật 13/12/2026** · Đọc [kiểm chứng bản hiện hành](57-upgrade-verification.md) cùng [quyền Inbox](56-inbox-upgrade.md) và [chuyển khách Group](hunting-v4-5.md). Các bằng chứng S0–S8 dưới đây được giữ theo thời điểm kiểm tra. Không dùng chúng để xác nhận V4.5/V5.0 đã qua thử thật.

- **Phiên bản:** v1.1 (Cập nhật tính trung thực bằng chứng theo IMP-05)
- **Trạng thái:** **In Progress — Offline Prototype Only (Chưa đạt cổng PoC live / Pilot)**
- **Ngày cập nhật:** 2026-11-21
- **Phạm vi:** Bảng thao tác khẩn cấp khung cho người vận hành + Ma trận phân tách rõ giữa **đã viết mã (Implemented)**, **đã test cục bộ trên SQLite/fixture (Offline Tested)**, và **chưa kiểm chứng vận hành thật (Live Unverified — `Needs-owner` / `Needs-validation`)**.

> [!IMPORTANT]
> **Không coi fixture cục bộ là PoC live đạt.** Các bài test tự động trong `bridge/tests/` hiện chạy trên **SQLite tạm, gọi tuần tự, với Fake Transport và AI heuristic test-only**. Bộ test này **chưa** chứng minh:
> - Tranh chấp đồng thời trên PostgreSQL thật (`SKIP LOCKED`, `FOR UPDATE`, takeover race thực tế — thuộc `IMP-07`).
> - Out-of-process browser fencing hay vòng lặp Playwright thực tế với trình duyệt Chrome (`IMP-06`, `IMP-07`).
> - Các cổng vận hành live: **PoC-1 (72h)**, **PoC-2/3 (Facebook Group thật)**, **PoC-4a/4b (Chatwoot + Meta live)**, **PoC-6 (48h Messenger cá nhân / E2EE)**, **PoC-7 (9Router thật)**, **PoC-8b (tải 5 profile)**, hoặc **Pilot 30 ngày**.

---

## 1. Bảng Điều Khiển Khẩn Cấp (Khung Runbook — cập nhật lại sau PoC live)

*(Lưu ý: Bridge Admin UI yêu cầu cấu hình `ADMIN_API_TOKEN` trong `.env`; không mở Admin UI ra Internet công khai.)*

| Tình huống sự cố | Dấu hiệu nhận biết | Thao tác bắt buộc của Người vận hành | Lệnh CLI / Nút bấm trên Admin UI (`http://127.0.0.1:8080`) |
|---|---|---|---|
| **1. Muốn dừng toàn bộ hệ thống ngay lập tức** | Cần dừng khẩn cấp mọi comment/tin nhắn của cả 5 tài khoản | Bấm nút đỏ **`🛑 BẤM STOP_ALL KHẨN CẤP`** ở góc phải trên cùng của Admin UI (sau khi đăng nhập Admin) | Hoặc chạy lệnh: `uv run python -m app.cli stop-all` |
| **2. Một tài khoản gặp Checkpoint / CAPTCHA / 2FA / Mã PIN E2EE** | Cảnh báo `CHECKPOINT`, trạng thái tài khoản chuyển sang `NEEDS_HUMAN_AUTH (stop=True)` | **Không bấm Resume ngay.** Mở Chrome profile của tài khoản đó, xác minh thủ công xong, đợi 1–2 giờ rồi mới bấm `Resume`. | Nút `Resume` trên dòng tài khoản tương ứng |
| **3. Xuất hiện tác vụ `UNCERTAIN` (Không rõ đã gửi hay chưa)** | Cột `Task UNCERTAIN / QUARANTINE` > 0 (do mất mạng hoặc crash đúng lúc `SENDING`) | Hệ thống **không tự gửi lại**. Mở Facebook/Messenger kiểm tra bằng mắt xem nội dung đã lên chưa → chọn `SUCCEEDED` hoặc `FAILED` rồi bấm **`Đối soát`**. | Bảng #3 trên Admin UI (`Đối soát thủ công`) |
| **4. Khôi phục (Restore) Database từ bản Backup cũ** | Vừa restore dump PostgreSQL từ thời điểm trước | **Bắt buộc** chạy quarantine trước khi tắt `STOP_ALL` để các task cũ không gửi lặp lại. | `uv run python -m app.cli post-restore-quarantine --set-stop-all` |
| **5. Facebook đổi giao diện (Canary Selector Báo Lỗi)** | Cảnh báo `Canary Failed` | Đổi Group sang `OFF`, kiểm tra selector và cập nhật sổ selector trước khi bật lại. | `uv run python -m app.cli canary` |

---

## 2. Ma trận Trạng thái Triển khai & Kiểm chứng (`S0`…`S8`)

| Giai đoạn | Implemented (Mã đã có) | Offline Tested (SQLite / Fixture / Fake Transport) | Live Unverified / Phần còn thiếu (`Needs-owner` / `Needs-validation`) |
|---|---|---|---|
| **S0 — Chuẩn bị** | Cấu trúc repo `bridge/` + `infra/docker-compose.yml` + `infra/init-db.sql` (`\getenv` + `ON_ERROR_STOP`) + `.gitignore` chặn runtime DB/dump (`IMP-09`) + `.env.example` + `data/sample_catalog.csv` | Đã khởi chạy Docker (`citilap-postgres` PostgreSQL 16 + `pgvector`, `citilap-redis` Redis 7.2.5, `citilap-chatwoot-web/worker`); kiểm chứng `init-db.sql` tạo 3 DB (`chatwoot`/`cw`, `dify`/`df`, `bridge`/`br`) | Chưa có tài khoản FB test, Group test, Google Sheet thật, export Pancake thật, 9Router key thật, hoặc domain `cloudflared` (`Needs-owner`). |
| **S1 — Lõi Bridge** | Models, frozen Alembic migrations `0001_baseline_schema` + `0002_ai_usage_nullable` với schema PostgreSQL `bridge` (`IMP-07b`), `engine.py` (lease, account_locks, fencing proof, authorize_dispatch, quarantine, STOP), `CatalogAdapter` (`csv` & `google_sheets` read-only fail-closed), FastAPI Admin UI + Auth/CSRF + Webhook auth (`IMP-01`, `IMP-02`) | **Toàn bộ 186/186 test PASSED (`0 skipped`)**, gồm cả **5 bài kiểm chứng tranh chấp đồng thời & migration trên PostgreSQL 16 thật** (`test_postgres_concurrency.py`, `test_migrations.py`, `alembic upgrade head` trên `bridge` schema), Ruff & mypy passed | Google Sheet thật & `service_account.json` thật còn `Needs-owner`. |
| **S2 — Lớp AI + Kho mẫu** | `StatelessAIOrchestrator`, Hard Eligibility Filter, 22 mẫu câu seed, Template Renderer + 8-case Truth Guardrail, Pancake PII redaction + 70/30 split, `AuditLog.tokens_in/out` nullable cho unknown usage (`IMP-07b`, `IMP-10`) | T-05 (8/8), shared strict schema/domain validation; Dify/9Router fail closed, explicit offline và usage real/unknown (`NULL` khi unknown); synthetic Pancake PII split | **PoC-7 live chưa chạy** (chưa đo độ chính xác/độ trễ/chi phí trên 9Router thật với 30 bài có nhãn); **PoC-5 live chưa chạy** (chưa có ≥100 hội thoại Pancake thật). |
| **S3 — Radar Group (1a)** | Parser GraphQL/DOM (`playwright_facebook.py`), `scan_page_slice` & `scan_and_process_group_page`, `compute_post_age_hours` từ observed timestamp (không dùng default `0.2h`), canary fail-closed `CANARY_UNVERIFIED_NOT_RUN` khi không có DOM (`IMP-06/S3`), checkpoint flag, `TelegramNotifier` | Test parser GraphQL/DOM, local Playwright page fixture loop (`_FakePlaywrightPage`), observed timestamp vs unknown-age hot post skip, canary `UNVERIFIED` vs `CANARY_OK`/`CANARY_SELECTOR_BROKEN` | **Chưa mở trình duyệt Chrome vào Facebook thật**; **PoC-1 72h chưa chạy** (`Needs-owner`). |
| **S4 — Chạy bóng + Tự động Group (1b→1c)** | `FacebookGroupPipeline` (`SHADOW` / `AI_DRAFT` / `AI_AUTO` allowlist), `GroupPlaywrightDriver.execute_group_comment_task` & `execute_group_post_task`, `PublishPlan`, `MediaCacheManager`, sửa nháp comment có Truth Guardrail (`validate_manual_comment_edit`) | Test pipeline + `execute_group_comment_task` & `execute_group_post_task` với local page fixture; media IP/DNS/redirect/stream cap, pinned IP + Host/TLS SNI mocked (`IMP-04`), commercial catalog guard (`IMP-11`), edit-draft guardrail | Tải ảnh HTTPS/Google Drive thật chưa kiểm; **PoC-2 & PoC-3 live trên Facebook Group thật chưa chạy** (`Needs-owner`). |
| **S5 — Hộp chat chung (1d→1e)** | `sync.py` (8-event router, echo `br:...`, `UNKNOWN_OUTGOING`, `BACKFILLING`/`SYNC_GAP`), `ChatwootClient` (`check_connection`, `ensure_contact_and_conversation` auto-provision không fallback `1001`), `normalize_native_chatwoot_webhook` (v3.14/v4.x `message_created`), `PersonalMessengerAdapter` (N0/N1/N2, `execute_outbound_messenger_task`), `MetaPagesPublisher.execute_page_post_task` (`IMP-06`), giao diện `/inbox` Chatwoot Omnichannel Hub | Test SQLite cho T-01/T-02, HMAC timestamp-bound & v3.14 shared-token + native Chatwoot webhook normalizer, auto-provision Conversation qua `httpx.MockTransport` (fail-closed khi thiếu token/lỗi, không fallback `1001`), mock Meta Graph API `/{page_id}/feed` | **Chatwoot v3.14.0 trong `docker-compose.yml` không tự gửi `X-Chatwoot-Signature`** (cần opt-in `v3_14_shared_token` hoặc local signing proxy); **PoC-4a/4b, PoC-6 48h, PoC-8a live chưa chạy**. |
| **S6 — Gia cố + Pilot 30 ngày** | `kpi.py` (`INCONCLUSIVE` khi <50 Qualified Leads / thiếu baseline), script `infra/backup/manage_ops.ps1` kiểm `$LASTEXITCODE`, atomic `.tmp` backup, dừng worker trước restore, `ON_ERROR_STOP=1`, `--database-url` quarantine (`IMP-09`) | Test đơn vị tính KPI `INCONCLUSIVE`, gắn nhãn `WON`/`LOST`, test CLI `post-restore-quarantine --database-url` trên DB đích và kiểm contract `manage_ops.ps1` | Chưa diễn tập restore PostgreSQL thật trong Docker; **Pilot 30 ngày chưa chạy** (`Needs-owner`). |
| **S7 — Mở rộng 3→5 TK** | Seed khung 5 persona (`SHADOW`/`OFF` mặc định) | Không tự nâng quyền `AI_AUTO` khi seed | **PoC-8b (tải 5 profile Chrome thật) chưa chạy** (`Needs-validation`). |
| **S8 — Phase 2: AI Messenger** | `MessengerAIConsultant` (`AI_DRAFT` private note không fallback `1001`, `AI_AUTO` + handoff `WAITING_HUMAN`) | Test unit với `ChatwootClient(dry_run=True)`, thiếu `chatwoot_conversation_id` tự chuyển `WAITING_HUMAN` không ghi nhầm hội thoại `1001` | Dify stack chưa chạy thật; **T-04 trên Postgres thật, PoC-8c, eval 30–50 hội thoại Messenger thật chưa chạy**. |

---

## 3. Phạm vi Kiểm thử Tự động Cục bộ (`bridge/tests/`)

Tất cả các bài test dưới đây là **kiểm thử cục bộ trên SQLite tạm + Fake Transport / fixture**, KHÔNG thay thế cổng nghiệm thu PostgreSQL hoặc PoC live:

- **`T-01` & `T-02` (`test_t01_t02_sync_and_human_send.py`):** Offline SQLite — 8 event mẫu đồng bộ, echo `br:...`, `UNKNOWN_OUTGOING`, `BACKFILLING` / `SYNC_GAP`, vòng đời trạng thái tin nhắn người gửi.
- **`T-03` & `T-04` (`test_t03_t04_locks_quarantine_and_race.py`):** Offline SQLite tuần tự — logic `account_locks`, supervisor close bằng mock closable + worker/generation proof, `SENDING` → `UNCERTAIN`, `post-restore-quarantine`, thứ tự tuần tự `authorize_dispatch` vs `commit_takeover` *(chưa kiểm chứng 2 connection tranh khóa song song trên PostgreSQL)*.
- **`T-05` & `PoC-5`/`PoC-7` (`test_t05_and_poc_guardrail.py`):** Offline fixture — 8/8 ca Decision Table Guardrail & Pre-send Catalog Check, Dify HTTP 200 `failed` fail-closed, Hard Eligibility Filter, F2/F4, synthetic Pancake PII split.
- **`API Auth/CSRF & Gate` (`test_api_and_e2e.py`):** Offline FastAPI `TestClient` trên SQLite tạm — kiểm tra webhook auth (raw-bytes HMAC / missing secret fail-closed / v3.14 shared token) từ chối trước khi ghi DB, Admin Auth + CSRF cho form/JSON mutations, startup seed không tự bật `AI_AUTO`, allowlist `AI_AUTO` và re-check mode/quyền Group/phân công tài khoản tại `authorize_dispatch`.
- **`S3–S8 Offline Units` (`test_s3_s8_transport_kpi_and_phase2.py`):** Offline unit/fixture — parser GraphQL/DOM, media magic-byte, N0/N1/N2 enum contract, KPI `INCONCLUSIVE`, Phase 2 `AI_DRAFT`/`AI_AUTO` trên dry-run client.
- **`Alembic Migrations & Schema Bridge` (`test_migrations.py`, `test_migration_review_contract.py`):** Kiểm chứng frozen baseline `0001_baseline_schema` (không phụ thuộc ORM tương lai), forward/downgrade `0002_ai_usage_nullable` giữ nguyên dữ liệu, và native PostgreSQL DDL compile về schema `bridge`.
- **`IMP-06 & IMP-09 Adapters, Sheets, Canary & Ops` (`test_imp06_imp09_adapters_sheets_canary_and_ops.py`):** Kiểm chứng `CatalogAdapter(source_mode="google_sheets")` read-only + fail-closed không fallback CSV, canary `CANARY_UNVERIFIED_NOT_RUN` khi thiếu DOM, `compute_post_age_hours` từ observed timestamp, vòng lặp page fixture `GroupPlaywrightDriver`, loại bỏ hoàn toàn fallback `1001` ở `PersonalMessengerAdapter` & `MessengerAIConsultant`, `MetaPagesPublisher.execute_page_post_task`, và contract `.gitignore` / `init-db.sql` / `manage_ops.ps1` / CLI `--database-url`.

---

## 4. Inventory Đường Chạy End-to-End (E2E Offline) vs Stub / Live Unverified (`IMP-06`)

| Luồng nghiệp vụ | Entry Point / Caller | Core & Adapter Thực Thi | Trạng thái Kiểm thử Cục bộ (Offline Fixture) | Khoảng trống Thực tế (`Needs-owner` / `Needs-validation`) |
|---|---|---|---|---|
| **1. Đọc Catalog (CSV / Google Sheets v4)** | `CatalogAdapter.get_snapshot` / `prepare_snapshot` | `load_from_csv` (`source_mode="csv"`) hoặc `load_from_google_sheets` (`source_mode="google_sheets"`, read-only `spreadsheets.values.get`, fail-closed không fallback CSV) | Đã test CSV mẫu + mocked Google Sheets v4 HTTP transport & credential validation | Chưa kết nối Google Sheet thật và file `service_account.json` thật của chủ shop (`Needs-owner`). |
| **2. Quét Group & Chấm điểm Lead (S3 Radar)** | `GroupPlaywrightDriver.scan_and_process_group_page` | `scan_page_slice` (`page.on("response")` bắt GraphQL + `query_selector_all` DOM fallback + kiểm checkpoint + budget ≤15s) → `compute_post_age_hours` → `FacebookGroupPipeline.process_scanned_post` | Đã test E2E trên local page fixture (`_FakePlaywrightPage`) với GraphQL + DOM + bài cũ/bài thiếu timestamp | Chưa mở Chrome persistent profile thật trên Facebook Group; chưa chạy `PoC-1` 72h (`Needs-owner`). |
| **3. Gửi Comment Group Tự động (S4 `AI_AUTO`)** | `GroupPlaywrightDriver.execute_group_comment_task` | Kiểm supervisor fence → `authorize_dispatch` (lock 7 tầng, F1 quota, F2 author reservation, pre-send catalog check) → điền `comment_box` & verify DOM → `complete_task_dispatch` (`SUCCEEDED` / `FAILED` / `UNCERTAIN`) | Đã test E2E trên local page fixture + SQLite | Chưa gửi comment trên DOM Facebook thật; chưa chạy `PoC-3` (`Needs-owner`). |
| **4. Đăng bài Fanpage độc lập (S5 `PAGE_POST`)** | `MetaPagesPublisher. create_publish_plan` → `execute_page_post_task` | `authorize_dispatch` → `POST https://graph.facebook.com/{v}/{page_id}/feed` → cập nhật `PublishPlan.status=APPROVED` → `complete_task_dispatch` | Đã test E2E với mocked Meta Graph API (`httpx.MockTransport`) | Chưa có `META_PAGE_ID` / `META_PAGE_ACCESS_TOKEN` thật; chưa chạy `PoC-4b` (`Needs-owner`). |
| **5. Đồng bộ Inbox Cá nhân 3 Nấc (S5 `N0`→`N2`)** | `PersonalMessengerAdapter.handle_observed_dom_message` & `execute_outbound_messenger_task` | N0 cảnh báo Telegram; N1 ingest DB + đẩy vào Chatwoot khi có `chatwoot_conversation_id` hợp lệ (bỏ hoàn toàn fallback `1001`); N2 gửi tin qua DOM `message_input` có kiểm E2EE PIN & `authorize_dispatch` | Đã test E2E trên local page fixture + `ChatwootClient(dry_run=True)` | Chưa có mapper tự tạo conversation mới trên Chatwoot API Channel thật; chưa chạy `PoC-6` 48h với Messenger E2EE thật (`Needs-validation`). |
| **6. Tư vấn AI Messenger Phase 2 (`AI_DRAFT` / `AI_AUTO`)** | `MessengerAIConsultant.handle_customer_turn` | `StatelessAIOrchestrator` + `render_and_validate_ai_output`; `AI_DRAFT` ghi Private Note (thiếu `chatwoot_conversation_id` tự fail-closed về `WAITING_HUMAN`, không fallback `1001`); `AI_AUTO` tạo task có `expected_handoff_v`/`expected_context_v` | Đã test E2E offline trên SQLite + mocked 9Router/Dify | Chưa dựng Dify stack thật; chưa chạy `T-04` trên PostgreSQL thật hoặc `PoC-8c` (`Needs-validation`). |
| **7. Canary Selector Health Check (T3)** | `PlaywrightSupervisor.run_canary_selector_check` / CLI `canary` | Nếu truyền `page` (hoặc active context page) sẽ probe `query_selector`; nếu không có DOM đầu vào trả `CANARY_UNVERIFIED_NOT_RUN` (exit code `1`) | Đã test cả 3 trạng thái: `UNVERIFIED`, `CANARY_OK`, `CANARY_SELECTOR_BROKEN` | Chưa gắn scheduler chạy canary tự động trên Chrome profile đăng nhập Facebook thật (`Needs-validation`). |
| **8. Worker nền & Trình duyệt Đăng nhập Playwright** | `AccountWorkerOrchestrator.run_account_tick`, `PlaywrightSupervisor.open_account_login_browser`, `poll_messenger_inbox_slice`, `execute_group_reply_check_task`, `execute_group_post_task` | Mở Chrome persistent profile lưu phiên xác thực không bí mật (`citilap_session_state.json`), luân phiên `GROUP_SCAN`, `GROUP_COMMENT`, `GROUP_POST`, `GROUP_REPLY_CHECK`, `PAGE_POST`, `MESSENGER_SEND`, và poll Messenger inbox giới hạn `≤ 15s` + ngắt ngay khi thấy Checkpoint/E2EE PIN | Đã test đầy đủ offline với fake Playwright pages & SQLite (bao gồm cả `AI_DRAFT`, E2EE PIN halt, và `STOP_ALL` / toggle `/api/system/worker/toggle`) | Chưa chạy Chrome thật trên Facebook Group / Messenger 48h–72h liên tục (`PoC-1`, `PoC-6`, `PoC-8b`). |
| **9. Hub Đa kênh Chatwoot & Giao diện Chủ shop** | `/`, `/accounts`, `/leads`, `/inbox`, `/publish`, `/system`, `/api/webhooks/chatwoot`, `/api/inbox/channels/add` | Tách module API + Cookie Auth HMAC + Jinja2 UI (báo cáo KPI `INCONCLUSIVE`, lọc & gán kênh `ZALO`/`TIKTOK`/`WEBSITE`, tìm kiếm SKU trực tiếp); chuẩn hóa webhook Chatwoot gốc & tự tạo Contact/Conversation trên Chatwoot API | Đã test XSS/CSRF, Cookie auth, chuẩn hóa webhook (Fanpage, Personal, Website Widget, Zalo, TikTok), auto-provision Conversation qua `httpx.MockTransport` | Chưa nối instance Chatwoot `:3000`, Meta App Fanpage, Zalo OA, TikTok Shop hoặc Google Sheets / 9Router live (`Needs-owner`). |


---

## 9. Checklist Rollout An Toàn AUTO Sale v2.0 & Quy Trình Đối Soát `UNCERTAIN`

### 9.1 Kiểm tra trước khi bật (Preflight)
Chạy từ `bridge/`:
```powershell
# 1. Nâng cấp schema DB bằng Alembic (an toàn cả khi init_db đã tạo bảng phụ trước đó)
uv run alembic upgrade head

# 2. Chạy chẩn đoán nhanh (DB, bảng phụ, STOP_ALL, ADMIN_API_TOKEN, kho, hàng đợi UNCERTAIN)
uv run python -m app.cli doctor

# 3. Xem trạng thái 2 tác vụ automation opt-in (mặc định OFF)
uv run python -m app.cli automation-status
```

### 9.2 Lộ trình bật từng bước (không nhảy cóc sang `FULL_AUTO`)
1. **Giai đoạn 1 (`ADVISORY`, automation OFF):** Chạy tay AI Giám đốc trên `/ai-hub?tab=director`, duyệt/từ chối từng đề xuất; kiểm tra Catalog fresh (`CON_HANG`) và Spec-Card/Copilot trên `/inbox`.
2. **Giai đoạn 2 (`SEMI_AUTO`, chỉ bật `AUTO_FOLLOWUP_SCHEDULER_ENABLED=true` nếu cần nháp tự động):** AI tự phân tích kho, khớp khách cũ tạo nháp (`AI_DRAFT`), tạo lịch follow-up ở trạng thái nháp; không tự gửi tin nhắn ra ngoài.
3. **Giai đoạn 3 (`FULL_AUTO`, tùy chọn sau khi ổn định):** Chỉ bật sau khi đã xác minh live Playwright/Chatwoot/9Router/Telegram và giữ sẵn chốt `STOP_ALL` + `Account.stop_flag`.

### 9.3 Quy trình đối soát khi tác vụ automation ở trạng thái `RUNNING` (treo) hoặc `UNCERTAIN`
Hệ thống **không bao giờ tự chạy lại** tác vụ `RUNNING`/`UNCERTAIN`. Để mở lại lịch chạy mới:
1. Tắt opt-in của tác vụ đó trong cấu hình (`AUTO_FOLLOWUP_SCHEDULER_ENABLED=false` hoặc `AUTO_DIRECTOR_SCHEDULER_ENABLED=false`).
2. Bật `STOP_ALL` (`uv run python -m app.cli stop-all` hoặc trên Web UI).
3. Kiểm tra thực tế tiến trình worker và Nhật ký Quyết định / Hộp chat xem tác vụ cũ đã gửi hay chưa (tránh gửi trùng).
4. Thực hiện đối soát trên `/ai-hub?tab=director` (tích xác nhận) **hoặc** qua CLI:
   ```powershell
   uv run python -m app.cli reconcile-automation --job ai_director_cycle --expected-run-token <run_token> --ack
   ```
   *(Thao tác này lưu `previous_run_token`/`previous_error` vào `AuditLog` và mở lịch chạy mới ở chu kỳ kế tiếp — **KHÔNG** retry mù các tác vụ gửi `UNCERTAIN`.)*
