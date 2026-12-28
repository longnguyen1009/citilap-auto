# CitiLap Auto — Hệ thống Tìm khách Group, Điều phối 5 Sale & Hộp chat chung

## Hộp thư hợp nhất · kế hoạch 28/12/2026

[Kiến trúc đã chốt](docs/86-unified-inbox-zalo-pancake.md) · [Kế hoạch triển khai](docs/87-unified-inbox-rollout.md) · [Ma trận nghiệm thu](docs/88-unified-inbox-parity.md) · [Vận hành phiên bản hiện tại](docs/85-mini-pc-run-and-chat-review.md)

## Bản cập nhật ngày 13/12/2026

**[Kế hoạch và tiến độ CitiLap Auto](docs/55-citilap-auto-roadmap.md)** · Nhánh `codex/inbox-upgrade`

| Phân hệ | Tài liệu hiện hành |
| --- | --- |
| Hộp chat V5.0 | [Tư vấn theo kho, quản lý ngữ cảnh và kiểm soát AI từng tài khoản](docs/56-inbox-upgrade.md) |
| Săn khách V4.5 | [Từ phản hồi Group đến Inbox và phễu CRM](docs/hunting-v4-5.md) |
| Kiểm thử và triển khai | [Kết quả so với V3.9, các lỗi còn mở và kế hoạch thử thật](docs/57-upgrade-verification.md) |

> [!WARNING]
> Mã đã có trên nhánh phát triển. Chưa xác minh triển khai production. 262 kiểm thử trọng tâm đạt, toàn bộ dự án còn 15 ca lỗi và 12 ca bỏ qua trên Linux. Các số liệu S0–S8 phía dưới mô tả các đợt trước. Xem [runbook](docs/16-operator-runbook-and-poc-evidence.md) trước khi vận hành.

---

## 1. Cấu trúc thư mục dự án

```text
citilap-auto/
├── docs/                                  # Thiết kế, vận hành, QA, kế hoạch và hồ sơ hai phiên (00–57, hunting-v*)
├── infra/
│   ├── docker-compose.yml                 # PostgreSQL 16 (pgvector), Redis 7, Chatwoot v3.14.0, Cloudflared, Dify v1.0.0
│   ├── init-db.sql                        # Khởi tạo tách biệt DB/User: chatwoot (cw), dify (df), bridge (br)
│   ├── cloudflared/config.yml             # Ingress chỉ mở route Meta Webhook, chặn Admin UI (403)
│   └── backup/manage_ops.ps1              # Script backup pg_dumpall, restore + post-restore-quarantine
├── data/
│   └── sample_catalog.csv                 # Dữ liệu mẫu 12 SKU laptop (9 CON_HANG, 1 DAT_COC, 1 SAP_VE, 1 HET_HANG)
├── extension/                             # Chrome Extension Manifest V3 (CitiLap Auto × RevidAPI Social v1.5.0)
│   ├── manifest.json                      # MV3: net-hook (MAIN world), fb-parse, content, scan, background SW
│   ├── net-hook.js                        # Học doc_id/fb_dtsg/lsd từ GraphQL thực tế của trang Facebook
│   ├── fb-parse.js                        # Bóc tách bài Group, comment, SĐT VN, profile URL từ cây JSON GraphQL
│   ├── scan.js                            # Quét feed/comment/groups, đẩy bài (bump), gửi DM có verifyRecipient & observeMessenger
│   ├── scanner.js                         # Điều phối quét, hạn mức an toàn ngày (DAILY_CAPS), đẩy lead & bắt reply về Bridge
│   ├── background.js                      # Service worker đồng bộ tài khoản, poll /api/bridge/next & đồng bộ Messenger
│   └── popup.html / popup.css / popup.js  # Giao diện Dark UI của Extension
├── bridge/
│   ├── pyproject.toml                     # Cấu hình uv & dependencies (Python 3.12+)
│   ├── alembic.ini                        # Cấu hình Alembic migration
│   ├── migrations/                        # Migration schema bridge
│   ├── app/
│   │   ├── config.py                      # Cấu hình Pydantic Settings (.env, fail-closed cho auth/webhook secret)
│   │   ├── db.py                          # Quản lý Engine & Session (PostgreSQL schema bridge / SQLite test)
│   │   ├── cli.py                         # CLI vận hành: post-restore-quarantine, stop-all, canary, poc-check, serve
│   │   ├── core/
│   │   │   ├── models.py                  # ORM models: accounts, account_locks, system_flags, groups, authors, tasks, ...
│   │   │   ├── engine.py                  # Task engine, account_locks, authorize_dispatch vs commit_takeover, F1/F2/F4
│   │   │   ├── sync.py                    # Webhook Router 2 chiều, chống lặp echo (br:...), UNKNOWN_OUTGOING, Backfill
│   │   │   ├── kpi.py                     # Tính KPI kinh doanh (INCONCLUSIVE) & khung Phase 2 MessengerAIConsultant
│   │   │   └── poc_runner.py              # Bộ kiểm tra fixture offline (KHÔNG thay thế PoC live)
│   │   ├── catalog/                       # CatalogAdapter (CSV/Sheets) & MediaCacheManager
│   │   ├── content/                       # Kho mẫu seed (F5), Bridge Renderer & 8-case Truth Guardrail
│   │   ├── ai/                            # Hard Eligibility Filter, StatelessAIOrchestrator, Pancake PII pipeline
│   │   ├── autosale/                      # AUTO Sale v2.0: AI Sales Director (Tool-Use), Reverse Matching, Pillow Spec-Card, Follow-up 24h/72h, Market Radar, Copilot, Semantic KB, Active Hours
│   │   ├── supervisor/                    # Khung PlaywrightSupervisor, checkpoint flag, canary selector check
│   │   ├── transport/                     # FakeTransport, FacebookGroupPipeline, parser/adapter khung, ChatwootClient
│   │   ├── notify/                        # TelegramNotifier (đọc động settings)
│   │   └── api/                           # FastAPI Server, Webhook Auth, Admin Auth + CSRF & 8 màn hình Web UI (kèm /ai-hub)
│   └── tests/                             # Bộ kiểm thử tự động cục bộ (SQLite tạm + Fake Transport / fixture)
└── .env.example                           # File cấu hình mẫu
```

---

## 2. Trạng thái tổng quan theo giai đoạn (`S0`…`S8`)

| Giai đoạn | Trạng thái hiện tại | Ghi chú ngắn |
|---|---|---|
| **S0 — Chuẩn bị** | `Docker stack running` | Đã chạy Docker (`citilap-postgres` PostgreSQL 16 + `pgvector`, `citilap-redis` Redis 7.2.5, `citilap-chatwoot-web/worker`), `init-db.sql` (`\getenv`) khởi tạo 3 DB `chatwoot`/`dify`/`bridge` (`IMP-09`); thiếu đầu vào thật từ chủ shop (`Needs-owner`). |
| **S1 — Lõi Bridge** | `Verified on PostgreSQL 16` | Core engine, frozen migrations `0001`/`0002` + schema `bridge` (`IMP-07b`), Admin Auth/CSRF, Webhook Auth, atomic quota/author (`IMP-03`), `CatalogAdapter` (`csv` & `google_sheets` read-only fail-closed — `IMP-06/S1`), và **5 bài test tranh chấp đồng thời trên PostgreSQL 16 thật (`IMP-07`)** đã đạt **186/186 passed (`0 skipped`)**, Ruff và mypy passed. |
| **S2 — AI & Kho mẫu** | `Offline tested (fixture)` | Guardrail 8/8, strict AI output schema, provider fail-closed & unknown usage `NULL` (`IMP-10`, `IMP-07b`), PII split đã test fixture; **PoC-5 & PoC-7 live chưa chạy**. |
| **S3 — Radar Group** | `Offline page-fixture tested` | Vòng lặp `GroupPlaywrightDriver.scan_page_slice`, tính tuổi bài từ observed timestamp, canary fail-closed `CANARY_UNVERIFIED_NOT_RUN` khi không có DOM (`IMP-06/S3`); **PoC-1 72h trên Chrome thật chưa chạy**. |
| **S4 — Group Auto & Media** | `Offline pipeline & page-fixture` | `execute_group_comment_task`, SSRF/DNS-pinning/redirect/stream cap (`IMP-04`), commercial catalog guard (`IMP-11`) đã test offline; **PoC-2 & PoC-3 live chưa chạy**. |
| **S5 — Chatwoot & Messenger** | `Offline adapter tested` | Đã bỏ hoàn toàn fallback `1001`, bổ sung `execute_outbound_messenger_task` & `MetaPagesPublisher.execute_page_post_task` (`IMP-06`); Chatwoot v3.14 không có HMAC native; **PoC-4a/4b & PoC-6 48h chưa chạy**. |
| **S6–S8 — Pilot, 5 TK, Phase 2** | `Unverified live` | `manage_ops.ps1` đã gia cố `$LASTEXITCODE`/`.tmp`/`ON_ERROR_STOP=1`/`--database-url` (`IMP-09`); KPI `INCONCLUSIVE` và `MessengerAIConsultant` (fail-closed khi thiếu `chatwoot_conversation_id`); **chưa chạy Pilot 30 ngày / PoC-8b / PoC-8c**. |

---

## 3. Hướng dẫn chạy kiểm thử cục bộ

### Chạy bộ kiểm thử tự động (dùng DB SQLite tạm, không sửa DB vận hành)
```powershell
cd c:\Users\Admin\Desktop\citilap-auto\bridge
uv run pytest -v
```

### Khởi động Bridge Admin Web UI cục bộ (Khuyên dùng 1 lệnh)
```powershell
cd c:\Users\Admin\Desktop\citilap-auto
.\start_citilap.ps1
```
Script tự tạo file `.env` (kèm `ADMIN_API_TOKEN` và `CHATWOOT_WEBHOOK_SECRET` ngẫu nhiên) nếu chưa có, sau đó khởi động Web App tại `http://127.0.0.1:8080/login`.

Nếu cổng đã có tiến trình sử dụng, script giữ nguyên phiên đang chạy và báo PID. Kiểm tra phiên đó trước khi mở Bridge khác. Có thể chọn cổng trống bằng `-Port 8081`.

Hoặc chạy thủ công:
1. Sao chép `.env.example` sang `.env` và đặt tối thiểu `ADMIN_API_TOKEN` và `CHATWOOT_WEBHOOK_SECRET` (endpoint sẽ **fail closed** với HTTP 503 nếu bỏ trống).
2. Chạy server:
```powershell
cd c:\Users\Admin\Desktop\citilap-auto\bridge
uv run python -m app.cli serve --host 127.0.0.1 --port 8080
```
3. Mở `http://127.0.0.1:8080/login` và đăng nhập bằng `ADMIN_USERNAME` (mặc định `admin`) + `ADMIN_API_TOKEN`. Tài khoản seed mới mặc định ở chế độ `SHADOW` (hoặc `OFF` khi `DEFAULT_SHADOW_MODE=false`), không tự bật `AI_AUTO`.
4. Vào mục **Tài khoản & Trình duyệt** (`/accounts`) để bấm mở Chrome Playwright đăng nhập Facebook trực tiếp cho 5 nick Sale; mở **Hộp chat Chatwoot** (`/inbox` → `http://127.0.0.1:3000`) cho toàn bộ hội thoại đa kênh.

### Các lệnh CLI vận hành
```powershell
# 1. Quarantine bắt buộc sau khi Restore DB từ backup cũ
uv run python -m app.cli post-restore-quarantine --set-stop-all

# 2. Kiểm tra khung selector canary
uv run python -m app.cli canary

# 3. Chạy bộ kiểm tra fixture offline (KHÔNG phải PoC live)
uv run python -m app.cli poc-check

# 4. Xuất báo cáo KPI (tự báo INCONCLUSIVE nếu thiếu mẫu/baseline)
uv run python -m app.cli kpi-report

# 5. Bật / Tắt STOP_ALL
uv run python -m app.cli stop-all
uv run python -m app.cli stop-all --disable
```

Xem chi tiết runbook khung và bảng bằng chứng/khoảng trống tại [docs/16-operator-runbook-and-poc-evidence.md](docs/16-operator-runbook-and-poc-evidence.md).

---

## 4. AUTO Sale v2.0 & Trung tâm AI Tự chủ (`/ai-hub`)

Hệ thống đã tích hợp trọn bộ **8 phân hệ AUTO Sale** cùng **AI Giám đốc Kinh doanh Tự chủ (`AISalesDirector`)** tại màn hình `/ai-hub`:
- **AI Giám đốc Tự chủ (`ADVISORY` / `SEMI_AUTO` / `FULL_AUTO`):** Gọi 9 tool nội bộ (phân tích kho & nhu cầu, khớp ngược khách cũ, tạo nháp hỏi thăm, lên lịch follow-up 24h/72h, xuất Spec-Card PNG, tối ưu Group ROI, gửi báo cáo Telegram) với nhật ký minh bạch & duyệt 1 chạm.
- **Reverse Demand Matching:** Đối chiếu máy `CON_HANG` mới về/giảm giá với khách cũ từng hỏi trong 30 ngày qua.
- **Auto Spec-Card Image Generator (Pillow):** Xuất ảnh PNG 1080×720 chuẩn CitiLap, mỗi nick Sale có màu nhấn & hash ảnh riêng.
- **Smart Follow-up Cadence:** Tự nhắc khách sau 24h/72h và tự hủy ngay khi khách nhắn lại hoặc chốt `WON`/`LOST`.
- **Market Demand, Missed-Inventory Radar & Attribution Codes:** Báo cáo phân khúc giá nóng, cảnh báo thiếu hàng, xếp hạng Group ROI và quản lý mã ưu đãi đo nguồn (`SV-T11`).
- **Sale Copilot (`/compare`, `/installment`, `/tradein`):** So sánh 2 máy thật, tính trả góp 0% bằng Python chuẩn xác 100%, ước tính thu cũ đổi mới.
- **Semantic Vector Memory (Pancake KB):** Ẩn danh PII, lưu tri thức chốt đơn & truy xuất tương đồng cosine.
- **Active Hours Schedule:** Lịch ca làm việc, giờ nghỉ trưa & khung giờ vàng (UTC+7) tích hợp trực tiếp vào Worker.

> Dành cho AI Agent / Kỹ sư phát triển tiếp dự án: xem hướng dẫn kiến trúc & quy tắc bất biến tại [AGENTS.md](AGENTS.md) và đặc tả chi tiết v2.0 tại [docs/19-auto-sale-tech-proposals-and-ideas.md](docs/19-auto-sale-tech-proposals-and-ideas.md).
