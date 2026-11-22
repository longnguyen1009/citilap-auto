# 15 - Đánh giá tổng thể, Góp ý & Kế hoạch triển khai chi tiết

- **Phiên bản:** v1.0
- **Trạng thái:** Draft — Đề xuất của Antigravity sau khi bộ thiết kế đã được Codex chấp nhận làm baseline PoC (vòng 5). **Các góp ý ở mục 3–4 là đề xuất, chưa thay đổi baseline**; mục nào đổi phạm vi/stack đều ghi “Cần chủ shop quyết định”.
- **Ngày:** 2026-11-21
- **Phạm vi đọc:** `00`–`14`, `ANTIGRAVITY_BRIEF.md`.

---

## 1. Tóm tắt điều hành

| Hạng mục | Đánh giá | Ghi chú ngắn |
|---|---|---|
| Độ chặt thiết kế (chống gửi trùng, handoff, restore, guardrail) | **Tốt** | Đã qua 5 vòng review, không còn P0/P1 mở. |
| Bám sát ưu tiên kinh doanh (Group trước) | **Tốt** | Phase 1 = Group `AI_AUTO` + inbox `HUMAN_ONLY`. |
| Rủi ro lớn nhất còn lại | **Nằm ngoài tài liệu** | Tài khoản Facebook bị hạn chế/khóa khi tự động comment Group, và độ ổn định của kết nối Messenger cá nhân (E2EE). Thiết kế không loại bỏ được hai rủi ro này, chỉ giới hạn thiệt hại. |
| Tương xứng giữa công sức và giá trị Phase 1 | **Hơi lệch** | Nhiều cơ chế phục vụ Phase 2 (handoff AI, Dify RAG) nhưng Phase 1 chưa dùng tới. Nên làm theo thứ tự giá trị, không làm hết hạ tầng trước. |
| Khoảng trống chức năng | **Có 6 điểm** | Thiếu hạn mức/ngày theo tài khoản, chống trùng theo *tác giả*, báo lead về điện thoại, phản hồi khi comment bị xóa, kho mẫu nội dung, quy trình ảnh. Xem mục 3. |

**Kết luận:** Bộ thiết kế đủ để bắt đầu. Tôi đề xuất **giữ stack đã chốt**, nhưng **sắp xếp lại thứ tự làm** để có giá trị dùng được sau khoảng 3–4 tuần (Radar tìm khách), và **thêm 6 điểm chức năng nhỏ** trước khi bật tự động comment.

---

## 2. Đánh giá theo từng tài liệu

| File | Điểm mạnh | Điểm cần chỉnh |
|---|---|---|
| `00-overview` | Ghi rõ quyết định đã chốt và giả định. | Metadata còn v0.4; mục tiêu 5 (“người và AI phối hợp”) cần ghi rõ Phase 1 là `HUMAN_ONLY`. Ngân sách 2 triệu nên chuyển sang “mục tiêu tham khảo” vì chủ shop đã nói chi phí token không chặn. |
| `01-feasibility` | Có sổ bằng chứng (EV-01…05), PoC có tiêu chí đạt/không đạt. | Chưa ghi E2EE mặc định của Messenger cá nhân (Meta bật dần từ cuối 2023) là rủi ro số 1 cho PoC-6. |
| `02-workflows` | Hard filter, decision table, ví dụ 5 giọng không bịa dữ liệu. | Có hai mục cùng đánh số `1.2`. Thiếu luồng “comment bị admin xóa / bài bị từ chối” quay lại tắt Group. Thiếu chống trùng khi **cùng một người đăng một nhu cầu ở nhiều Group**. |
| `03-srs` | Có cột Phase, truy vết tới PoC/test. | Thiếu yêu cầu **hạn mức hành động/ngày/tài khoản** và **báo lead cho người**. |
| `04-architecture` | Route matrix rõ, BOM đầy đủ, ingress đúng cách. | Tên `conversation_dispatch_lock` (file 04) khác cơ chế khóa hàng `conversations` (file 05) — nên dùng một tên. Fairness Phase 1 chia 40/30/20/10 theo thời gian, nhưng chưa có trần số lượng. |
| `05-data-and-contracts` | Transaction `authorize_dispatch`/`commit_takeover`, lease, fencing, quarantine. | Bảng `accounts` mất `daily_limits` từng có ở vòng 1. Chưa có bảng `authors`/`leads` để nhận diện cùng một người qua nhiều Group. |
| `06-ai-and-chat-learning` | Template ID + Bridge render → AI không thể bịa giá. | Hệ quả: **cần một kho mẫu câu đủ lớn và đủ cụ thể theo nhu cầu**, nếu không comment sẽ lặp lại, kém liên quan và dễ bị người trong Group báo cáo spam. Chưa có kế hoạch soạn kho mẫu. |
| `07-operations` | Workload tái lập được, runbook restore có quarantine. | Chưa có giám sát chủ động (cảnh báo qua điện thoại khi checkpoint/worker chết). |
| `08-validation` | Cổng theo Phase, T-01…T-05, KPI có `Inconclusive`. | Chưa có giai đoạn **chạy bóng (shadow)** để hiệu chỉnh chấm điểm trước khi tự gửi. |
| `09` + `10`–`14` | Lịch sử review đầy đủ, truy vết tốt. | File 09 đã ~40KB; nên tách “quyết định hiện hành” thành một bảng ngắn ở đầu file cho người mới đọc. |

---

## 3. Góp ý chức năng

### 3.1. Sáu khoảng trống nên bổ sung trước khi bật tự động comment

| # | Đề xuất | Lý do | Mức |
|---|---|---|---|
| F1 | **Hạn mức theo tài khoản** (comment/giờ, comment/ngày, bài đăng/ngày, khoảng cách tối thiểu giữa 2 hành động), cấu hình được, mặc định thấp rồi tăng dần theo dữ liệu pilot. | Không có ngưỡng “an toàn” công khai; giới hạn khối lượng là cách hợp lý duy nhất để giảm thiệt hại. Ví dụ khởi điểm để chủ shop chỉnh: 5–10 comment/ngày/TK, 1–2 bài Group/ngày/TK. | **Bắt buộc** |
| F2 | **Chống trùng theo tác giả**: cùng `author_id` đăng nhu cầu ở nhiều Group → chỉ một tài khoản trả lời một lần trong N ngày. | Khách đăng một nội dung ở 5 Group rất phổ biến; 5 comment giống nhau từ CitiLap gây phản cảm. | **Bắt buộc** |
| F3 | **Radar lead báo về điện thoại** (Telegram bot là rẻ và dễ nhất): bài có điểm cao, khách reply comment, khách nhắn inbox. | Giá trị dùng ngay, kể cả khi chưa bật tự gửi. Chủ shop đang tự trả lời inbox nên cần biết ngay. | **Nên có** |
| F4 | **Vòng phản hồi Group**: comment/bài bị xóa, bị từ chối, bị chặn tính năng → tự giảm hạn mức hoặc tắt Group đó, báo người. | Tránh tiếp tục comment vào Group đang phản ứng tiêu cực. | **Bắt buộc** |
| F5 | **Kho mẫu câu (template library)** theo persona × loại nhu cầu (sinh viên, văn phòng, đồ họa, gaming, hỏi giá, hỏi so sánh…), có giao diện duyệt/thêm mẫu, lấy cảm hứng từ lịch sử chat Pancake. | Template ID là chốt chặn chống bịa, nên chất lượng comment phụ thuộc hoàn toàn vào kho mẫu. Cần khoảng 20–40 mẫu/persona trước pilot. | **Bắt buộc** |
| F6 | **Quy trình ảnh**: ảnh trên Sheets nên là link tải trực tiếp (Drive cần chuyển sang link direct hoặc thư mục ảnh cục bộ), Bridge tải, kiểm MIME/kích thước, cache theo SKU. | Đăng bài Group/Page có ảnh là yêu cầu chính; link Drive dạng xem trước thường không tải được. | **Nên có** |

### 3.2. Đề xuất thứ tự giá trị trong Phase 1 (không đổi phạm vi đã chốt)

Phase 1 vẫn là “Group `AI_AUTO` + inbox `HUMAN_ONLY`”. Tôi đề xuất chia nhỏ để có kết quả sớm:

```mermaid
flowchart LR
    A["1a. Radar: quét + chấm điểm + báo Telegram\n(chỉ đọc)"] --> B["1b. Chạy bóng: AI chọn mẫu,\nngười xem kết quả, chưa gửi"]
    B --> C["1c. AI_AUTO comment + đăng bài\ncó hạn mức F1"]
    A --> D["1d. Inbox Fanpage vào Chatwoot"]
    D --> E["1e. Inbox cá nhân:\nbáo tin → xem → trả lời"]
```

- **1b. Chạy bóng 1–2 tuần** không thay quyết định `AI_AUTO` của chủ shop; nó chỉ là bước hiệu chỉnh `lead_score` và kho mẫu trước khi gửi thật. *Cần chủ shop đồng ý (D-08).*
- **1e. Inbox cá nhân theo 3 nấc**: (N0) phát hiện có tin mới và báo kèm link mở thread; (N1) sao chép nội dung vào Chatwoot chỉ để xem; (N2) trả lời từ Chatwoot gửi ngược ra Messenger. Mỗi nấc dùng được ngay nếu nấc sau gặp khó với E2EE. Nếu chỉ đạt N0/N1 thì **ghi rõ là chưa đạt mục tiêu hộp chat hai chiều** và trình chủ shop, đúng quy tắc file 08.

### 3.3. Góp ý nghiệp vụ khác
- **Comment nên mời inbox, không chủ động nhắn tin trước cho người lạ.** Tin nhắn chủ động tới người chưa nhắn có rủi ro hạn chế tài khoản cao hơn comment và dễ bị coi là làm phiền. Đề xuất giữ quy tắc: chỉ nhắn khi khách yêu cầu (“ib mình”).
- **Một bài — một tài khoản — một comment** (đã có), thêm: **không cho nhiều tài khoản CitiLap cùng xuất hiện trong một bài kể cả để trả lời reply** (tránh bị hiểu là tung hứng, đúng tinh thần brief).
- **Đo nguồn khách ngay từ Phase 1**: gắn nhãn Chatwoot `src:group:<group_id>` khi khách inbox sau khi được comment, để KPI file 08 có dữ liệu thật.

---

## 4. Góp ý công nghệ

| # | Đề xuất | Lý do | Quyết định |
|---|---|---|---|
| T1 | **Phase 1 gọi 9Router trực tiếp từ Bridge** (Pydantic + JSON schema), **đưa Dify vào ở Phase 2** khi cần RAG/hội thoại. | Phase 1 chỉ cần phân loại bài + chọn template ID: một lời gọi stateless. Dify thêm ~5 container và 3–4GB RAM, thêm một điểm lỗi và một nơi lưu log cần quản retention. Hợp đồng request/output ở file 06 giữ nguyên, chỉ đổi nơi chạy; Phase 2 chuyển sang Dify mà không đổi Bridge. | **Cần chủ shop quyết định (D-09)** vì Dify đã được chốt. Nếu giữ Dify từ đầu, kế hoạch vẫn chạy được, chỉ tốn thêm ~3–4 ngày dựng và vận hành. |
| T2 | **Đọc dữ liệu Group bằng cách ưu tiên dữ liệu mà trang đã tải** (nghe response của trang trong Playwright) thay vì chỉ dựa vào DOM. Không tự gọi API nội bộ của Facebook. | DOM Facebook bị làm rối và đổi thường xuyên; dữ liệu trang đã nhận ổn định hơn để lấy `post_id`, `author_id`, thời gian. Giảm công sửa selector. | Antigravity đề xuất, kiểm ở PoC-1. |
| T3 | **Sổ selector có phiên bản + kiểm tra sức khỏe định kỳ** (canary: mở 1 trang Group test mỗi giờ, kiểm các selector chính; lỗi → dừng worker liên quan, báo người). | Facebook đổi giao diện là sự cố thường xuyên nhất; phát hiện sớm tốt hơn để worker bấm sai. | Đề xuất. |
| T4 | **Chạy Chrome thật có giao diện, profile riêng cho từng tài khoản** (`launch_persistent_context`, `channel="chrome"`), không dùng plugin giả lập vân tay. | Ổn định cho E2EE/PIN và đúng nguyên tắc không né phát hiện. Đặt máy không sleep, tự đăng nhập Windows, có UPS. | Đề xuất. |
| T5 | **Hàng đợi bằng PostgreSQL (`SKIP LOCKED`)**, không thêm Celery/RabbitMQ. Scheduler bằng APScheduler trong `bridge-api` hoặc một tiến trình `bridge-scheduler`. | Đúng thiết kế file 05, ít thành phần. | Giữ. |
| T6 | **Bridge chạy trên host Windows** (Python 3.12, `uv`), dịch vụ hóa bằng NSSM hoặc Task Scheduler; Chatwoot/Postgres/Redis trong Docker Desktop (WSL2). | Playwright headed trong container Windows phức tạp; host chạy trình duyệt thật dễ hơn. Lưu ý Bridge trên host nối Postgres qua `localhost:5432` đã publish chỉ trên `127.0.0.1`. | Đề xuất (làm rõ dòng “host hoặc container” ở file 04). |
| T7 | **Model theo tác vụ qua 9Router**: model rẻ/nhanh cho phân loại bài (khối lượng lớn), model tốt hơn cho chọn mẫu/viết bài đăng. **Lọc thô bằng từ khóa** trước khi gọi AI. | Giảm chi phí và độ trễ; phân loại chiếm phần lớn lượt gọi. | Đề xuất, đo ở PoC-7. |
| T8 | **Quan sát vận hành**: log JSON có `task_id`/`account_id`; trang Admin hiển thị sức khỏe tài khoản, hàng đợi, `UNCERTAIN`, chi phí ngày; cảnh báo Telegram. | Một người vận hành cần biết sự cố mà không phải mở máy. | Đề xuất. |
| T9 | **Backup**: `pg_dump` hằng đêm + `rclone` lên Google Drive mã hóa; diễn tập restore + quarantine mỗi tháng. | Thực thi RPO 24h ở file 07. | Giữ, cụ thể hóa. |
| T10 | **Kiểm thử**: `pytest` + Fake Transport + Postgres thật (testcontainers hoặc DB test riêng) cho T-01…T-05; không mock khóa/transaction. | Các P0 đã đóng nằm ở tính đúng của transaction; mock DB sẽ che lỗi. | Giữ, cụ thể hóa. |

### Stack đề xuất cụ thể
- **Bridge:** Python 3.12, FastAPI, SQLAlchemy 2 + Alembic, psycopg 3, Pydantic v2, Playwright (Python), APScheduler, httpx, `gspread`/Google Sheets API (service account chỉ đọc), Jinja2 + HTMX cho Admin UI.
- **Hạ tầng:** Docker Desktop (WSL2) cho PostgreSQL 16 (+pgvector khi có Dify), Redis 7, Chatwoot (tag khóa cứng); `cloudflared`; 9Router trên host.
- **Phase 2:** Dify (tag khóa cứng) cho KB/RAG và chat.

---

## 5. Kế hoạch triển khai chi tiết

**Giả định:** 1 lập trình viên chính (có AI hỗ trợ) + chủ shop dành 2–4 giờ/tuần duyệt mẫu câu và kết quả; nếu giữ Dify từ Phase 1 cộng thêm ~1 tuần. Mỗi mốc có thử Facebook thật **chỉ chạy sau khi chủ shop duyệt kế hoạch PoC tương ứng**.

### 5.1. Lộ trình tổng

| Giai đoạn | Tuần | Kết quả dùng được | Cổng thoát |
|---|---|---|---|
| **S0 — Chuẩn bị** | 1 | Repo, môi trường, đầu vào từ chủ shop | Checklist S0 đủ |
| **S1 — Lõi Bridge** | 2–3 | Task engine, khóa, Stop, Catalog, Admin UI khung | T-03, catalog test đạt (dữ liệu giả) |
| **S2 — Lớp AI + Kho mẫu** | 3–4 | Phân loại bài, chọn mẫu, render, guardrail | T-05 (8/8), PoC-7 |
| **S3 — Radar Group (1a)** | 4–5 | Quét Group, chấm điểm, báo Telegram | PoC-1 (72h) |
| **S4 — Chạy bóng + Tự động Group (1b→1c)** | 6–7 | Comment/đăng bài `AI_AUTO` có hạn mức | PoC-2, PoC-3 |
| **S5 — Inbox (1d→1e)** | 7–9 | Chatwoot: Fanpage + inbox cá nhân N0→N2; đăng Page | PoC-4a, 4b, PoC-6, T-01, T-02, PoC-8a |
| **S6 — Gia cố + Pilot** | 10–14 | Pilot 30 ngày 1–2 TK | Cổng Pilot file 08 |
| **S7 — Mở rộng 3→5 TK** | 15–17 | 5 tài khoản Group + inbox | PoC-8b, KPI pilot |
| **S8 — Phase 2: AI Messenger** | 18–24 | AI nháp → AI 24/24 | PoC-5, T-04/PoC-8c, eval Messenger, chủ shop duyệt |

> [!NOTE]
> Pipeline dữ liệu chat (PoC-5) có thể chạy **song song từ S2** vì nó cung cấp nguyên liệu cho kho mẫu câu Phase 1, không cần chờ Phase 2.

### 5.2. Chi tiết từng giai đoạn

#### S0 — Chuẩn bị (tuần 1)
**Chủ shop cung cấp**
- [ ] 1 tài khoản Facebook test + 2–3 Group test (hoặc Group thật được phép thử), 1 Fanpage test.
- [ ] Google Sheet theo đúng cột file 05 §1.1 (≥ 20 máy thật), cấp quyền đọc cho service account.
- [ ] File export/text lịch sử chat Pancake (≥ 100 hội thoại).
- [ ] 9Router: danh sách model khả dụng, key nội bộ.
- [ ] Domain cho `cloudflared` (nếu làm Fanpage webhook).
- [ ] Quyết định D-08…D-12 (mục 6).

**Kỹ thuật**
- [ ] Repo `citilap-auto` theo cấu trúc 5.3; `.gitignore` chặn `profiles/`, `data/raw/`, `.env`.
- [ ] `docker-compose.yml` khóa tag: Postgres, Redis, Chatwoot; script `make up/down/backup`.
- [ ] CI cục bộ: `ruff`, `mypy`, `pytest`.
- [ ] Kiểm bind 9Router + Firewall theo file 04 §3.2 (chỉ khi Dify/container cần gọi).

#### S1 — Lõi Bridge (tuần 2–3)
- [ ] Alembic migration cho các bảng file 05 §1.2 + bổ sung `daily_limits`, `authors`/`leads` (F1, F2).
- [ ] Task engine: nhận task `SKIP LOCKED`, `account_locks`, heartbeat, `authorize_dispatch` (SQL file 05 §2.3), chuyển trạng thái file 05 §1.3, `EXPIRED`.
- [ ] `STOP_ALL`/`stop_flag`, CLI `post-restore-quarantine`.
- [ ] `CatalogAdapter`: đọc Sheets, kiểm lỗi từng dòng, cache 5 phút, stale 30 phút, `snapshot_version`.
- [ ] Fake Transport + bộ test **T-03** (crash trước/giữa/sau gửi, hết lease, 2 worker, restore).
- [ ] Admin UI khung: danh sách tài khoản, nút Stop/Resume, hàng đợi, `UNCERTAIN`.
- **Xong khi:** T-03 đạt trên Postgres thật; đọc Sheet thật đúng 100% dòng hợp lệ.

#### S2 — Lớp AI + Kho mẫu (tuần 3–4)
- [ ] Client 9Router (OpenAI-compatible), timeout 25s, 1 lần fallback model, log token.
- [ ] Lọc thô từ khóa → AI phân loại (`intent`, `lead_score`, `customer_budget_vnd`).
- [ ] Kho mẫu: bảng `templates (id, persona_id, task_type, need_tag, text, approved_by, version)`; Admin UI duyệt mẫu; soạn 20–40 mẫu/persona cho 2 persona đầu (lấy ý từ chat Pancake).
- [ ] Renderer + Guardrail file 06 §2; Pre-send Catalog Check.
- [ ] Bộ test **T-05** (8 ca) + 30 bài mẫu có nhãn tay để đo precision.
- **Xong khi:** T-05 8/8; precision phân loại ≥ 80% trên 30 bài; PoC-7 đo được chi phí/độ trễ.

#### S3 — Radar Group, chỉ đọc (tuần 4–5)
- [ ] `playwright-supervisor`: mỗi tài khoản 1 profile, fencing khi cấp lại lock.
- [ ] Phát hiện checkpoint/CAPTCHA/2FA → `NEEDS_HUMAN_AUTH`, dừng, báo Telegram.
- [ ] Group scanner theo lát ≤ 15s, cursor tăng dần, lấy `post_id`/`author_id` ổn định (T2), `UNCERTAIN_ID` khi thiếu.
- [ ] Hard filter → chấm điểm → ghi `discovered_posts` → **báo Telegram bài điểm cao** (F3).
- [ ] Canary selector (T3).
- **Xong khi:** **PoC-1** 72h: ≥ 95% chu kỳ thành công, 0 checkpoint, lát ≤ 15s. Chủ shop đã dùng Radar để tự comment tay.

#### S4 — Chạy bóng rồi tự động Group (tuần 6–7)
- [ ] Chạy bóng 1–2 tuần: hệ thống chọn mẫu + render, lưu “sẽ gửi”, chủ shop chấm nhanh trên Admin UI → chỉnh ngưỡng và kho mẫu.
- [ ] Gửi comment: `idempotency_key`, `authorize_dispatch`, xác minh DOM, `UNCERTAIN` khi không rõ.
- [ ] Hạn mức F1, chống trùng tác giả F2, phản hồi Group F4.
- [ ] `publish_plans` đăng bài Group có ảnh (F6), theo dõi `PENDING_APPROVAL`.
- **Xong khi:** **PoC-3** 10/10 comment đúng 1 lần, đúng giá; **PoC-2** 3/3 bài không trùng.

#### S5 — Hộp chat chung (tuần 7–9)
- [ ] Chatwoot chạy ổn định, `cloudflared` chỉ mở route webhook Meta; **PoC-4a**.
- [ ] Đăng Page qua Meta Pages API; **PoC-4b**.
- [ ] Webhook Router file 05 §3.1, ingest nguyên tử, dedup.
- [ ] Inbox cá nhân N0 (báo tin) → N1 (sao chép vào API Channel) → N2 (gửi từ Chatwoot, trạng thái `queued/sent/failed/uncertain`), backfill `BACKFILLING`/`SYNC_GAP`.
- [ ] Test **T-01**, **T-02**; **PoC-6** 48h; **PoC-8a** tích hợp thật.
- **Xong khi:** các PoC trên đạt; nếu PoC-6 chỉ đạt N0/N1 → báo cáo chủ shop quyết định, không tự coi là đạt.

#### S6 — Gia cố + Pilot 30 ngày (tuần 10–14)
- [ ] Backup hằng đêm + diễn tập restore/quarantine 1 lần.
- [ ] Trang KPI: lead, reply, inbox theo nguồn, phút người/cơ hội, chi phí/ngày, checkpoint.
- [ ] Runbook in ra giấy cho người vận hành.
- [ ] Pilot 1–2 TK; họp 15 phút mỗi tuần xem 50 comment mẫu, chỉnh hạn mức/mẫu.
- **Xong khi:** cổng Pilot file 08 §1 đạt.

#### S7 — Mở rộng 3→5 tài khoản (tuần 15–17)
- [ ] **PoC-8b** đo RAM/CPU/đĩa với 5 profile.
- [ ] Thêm persona 3–5 + kho mẫu; phân công Group theo tài khoản.
- [ ] Mở từng tài khoản một, mỗi lần cách ≥ 1 tuần; hạn mức khởi điểm thấp.

#### S8 — Phase 2: AI Messenger 24/24 (tuần 18–24)
- [ ] Pipeline chat → khử PII → duyệt → KB (Dify nếu chọn T1 thì dựng tại đây).
- [ ] Eval 30–50 hội thoại Messenger; **T-04/PoC-8c**.
- [ ] Bật `AI_DRAFT` (private note) 2 tuần → chủ shop duyệt → `AI_AUTO` từng tài khoản, ngoài giờ trước.

### 5.3. Cấu trúc repo đề xuất

```text
citilap-auto/
├── docs/                      # bộ tài liệu hiện có
├── infra/
│   ├── docker-compose.yml     # postgres, redis, chatwoot (+dify ở Phase 2)
│   ├── cloudflared/config.yml
│   └── backup/                # pg_dump + rclone
├── bridge/
│   ├── app/
│   │   ├── api/               # FastAPI: webhook Chatwoot, Admin UI (HTMX)
│   │   ├── core/              # tasks, locks, authorize_dispatch, flags
│   │   ├── catalog/           # CatalogAdapter (Sheets → API kho sau này)
│   │   ├── ai/                # 9Router client, classify, template select
│   │   ├── content/           # templates, renderer, guardrail
│   │   ├── transport/
│   │   │   ├── facebook_group/
│   │   │   ├── messenger_personal/
│   │   │   ├── meta_pages/
│   │   │   ├── chatwoot/
│   │   │   └── fake/          # Fake Transport cho test
│   │   ├── supervisor/        # Playwright profiles, fencing, checkpoint
│   │   └── notify/            # Telegram
│   ├── migrations/            # Alembic
│   └── tests/                 # T-01..T-05, fixture khử PII
├── data/                      # (gitignore) raw export, profiles, media cache
└── .env.example
```

### 5.4. Ước lượng công sức (người-ngày, 1 dev)

| Giai đoạn | Ngày công | Ghi chú |
|---|---:|---|
| S0 | 3 | Phụ thuộc tốc độ chủ shop cung cấp đầu vào |
| S1 | 8 | Phần khó nhất về tính đúng |
| S2 | 6 | + thời gian chủ shop duyệt mẫu |
| S3 | 6 | Rủi ro selector |
| S4 | 6 | + 1–2 tuần chạy bóng (lịch, không phải công) |
| S5 | 10 | Inbox cá nhân là phần rủi ro kỹ thuật cao nhất |
| S6 | 5 | + 30 ngày pilot (lịch) |
| S7 | 4 | |
| S8 | 12 | + Dify nếu chưa dựng |
| **Tổng** | **~60** | Khoảng 4–6 tháng lịch, tùy kết quả PoC |

### 5.5. Rủi ro chính và cách ứng phó

| Rủi ro | Khả năng | Ảnh hưởng | Ứng phó |
|---|---|---|---|
| Tài khoản bị hạn chế/khóa khi tự comment | Trung bình–Cao | Cao | Hạn mức F1 thấp, comment liên quan thật (kho mẫu theo nhu cầu), một tài khoản/bài, dừng ngay khi có cảnh báo, mở rộng từng tài khoản. Chấp nhận rủi ro là quyết định của chủ shop. |
| Messenger cá nhân không đồng bộ ổn định (E2EE, giao diện đổi) | Cao | Cao | Ba nấc N0→N2; báo cáo trung thực nấc đạt được. |
| Facebook đổi giao diện | Cao | Trung bình | T2 + T3, sổ selector, dừng khi canary lỗi. |
| Kho mẫu nghèo → comment kém hiệu quả | Trung bình | Trung bình | F5, chạy bóng, chủ shop duyệt hằng tuần. |
| PC shop quá tải/tắt máy | Trung bình | Trung bình | PoC-8b, UPS, không sleep, cảnh báo Telegram khi mất heartbeat. |
| Hiệu quả không đạt giả thuyết 3–4 sale | Chưa biết | Cao | KPI file 08, đo baseline sale từ S0. |

---

## 6. Quyết định cần chủ shop (mới)

| ID | Câu hỏi | Đề xuất của Antigravity |
|---|---|---|
| **D-08** | Có chạy bóng 1–2 tuần trước khi bật tự động comment không? | **Có.** Không đổi quyền `AI_AUTO`, chỉ hiệu chỉnh trước. |
| **D-09** | Phase 1 gọi 9Router trực tiếp từ Bridge, dựng Dify ở Phase 2? | **Có** (T1). Nếu muốn giữ Dify từ đầu, kế hoạch +1 tuần. |
| **D-10** | Hạn mức khởi điểm mỗi tài khoản? | 5–10 comment/ngày, 1–2 bài Group/ngày, tăng sau mỗi tuần pilot nếu không có cảnh báo. |
| **D-11** | Kênh báo lead/sự cố về điện thoại? | Telegram bot (miễn phí, dễ làm). |
| **D-12** | Ai soạn/duyệt kho mẫu câu và bao nhiêu giờ/tuần? | Chủ shop duyệt; Antigravity soạn nháp từ lịch sử chat. |

Các điểm Needs-owner cũ vẫn còn: kế hoạch/tài khoản/Group cho PoC thật; retention và ngưỡng cảnh báo chi phí (file 00 §5, file 14 §3).

---

## 7. Việc tiếp theo ngay sau khi chủ shop trả lời

1. Ghi D-08…D-12 vào file 09; nếu chọn T1 thì ghi delta cho Codex review riêng phần đổi (không mở lại các vòng đã đóng).
2. Lập **kế hoạch PoC chi tiết** (đầu vào, tag, bằng chứng, tiêu chí dừng) cho PoC-1, PoC-7 và T-03/T-05 để chủ shop duyệt.
3. Bắt đầu S0/S1 (phần không đụng Facebook thật) khi chủ shop cho phép viết mã.
