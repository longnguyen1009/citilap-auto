# 04 - Kiến trúc hệ thống, Route & Triển khai (Chatwoot + Dify + Bridge)

- **Phiên bản:** v0.4 (Vòng 3 — Giải quyết P0 R2-01, P1 R2-04/07/08; cập nhật phân kỳ Phase 1/Phase 2 theo chỉ đạo chủ shop)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Phân kỳ phạm vi triển khai đã chốt với chủ shop (2026-11-21)

- **Giai đoạn 1 (MVP — Làm trước):**
  - **Facebook Group & Đăng bài:** AI suy nghĩ và tự động quét, comment tư vấn, rao vặt, đăng bài (`AI_AUTO` với đầy đủ lớp bảo vệ cứng).
  - **Hộp chat chung Messenger (Fanpage + 5 TK cá nhân):** Gom toàn bộ inbox vào **Chatwoot** (trải nghiệm tương tự Pancake), **chủ shop/nhân viên trực tiếp trả lời** (`HUMAN_ONLY` — chưa bật AI tự trả lời Messenger).
- **Giai đoạn 2 (Mở rộng 24/7):**
  - Bật **AI tự động suy nghĩ & trả lời Messenger 24/24** (`AI_AUTO` trên Messenger), kích hoạt đầy đủ cơ chế Handoff & Pre-send Gate đã thiết kế ở [05-data-and-contracts.md](05-data-and-contracts.md).

---

## 2. Ma trận đường đi (Route Matrix) & Quyền gửi (Giải quyết R2-01 — P0)

Khắc phục mâu thuẫn Vòng 2: **không gộp chung đường gửi của Người và AI**, và công khai giới hạn của Fanpage native trên Chatwoot.

| Kênh | Tác nhân gửi | Đường đi thực tế (Transport) | Nơi kiểm soát quyền (Gate) | Ghi chú quan trọng |
|---|---|---|---|---|
| **Fanpage Messenger** | **Người (Sale)** | Chatwoot UI → Meta Messenger API *(native Chatwoot)* | Chatwoot (không đi qua Bridge Gate) | Khi người gửi, Chatwoot bắn webhook `message_created` về Bridge để Bridge cập nhật `HUMAN_ACTIVE`. **Giới hạn công khai:** có khoảng trễ ngắn giữa lúc người bấm gửi trên Chatwoot và lúc webhook tới Bridge. |
| **Fanpage Messenger** | **AI (Phase 2)** | Bridge → Chatwoot Create Message API → Meta | **Bridge** (giữ `conversation_dispatch_lock` + kiểm `handoff_state == AI_AUTO` & `handoff_version`) | Phase 1 tắt hoàn toàn nhánh này. |
| **Messenger cá nhân** | **Người (Sale)** | Chatwoot UI → Webhook → Bridge (`origin=HUMAN`) → Playwright → Messenger.com | **Bridge** (chỉ kiểm `stop_flag` & `Action Lock`; **bỏ qua AI handoff gate**, đồng thời tăng `handoff_version` sang `HUMAN_ACTIVE`) | Task của người không bao giờ bị AI gate chặn. |
| **Messenger cá nhân** | **AI (Phase 2)** | Bridge (`origin=AI`) → Playwright → Messenger.com → Ghi Chatwoot API (`source_id=br:...`) | **Bridge** (kiểm đầy đủ AI gate + `Action Lock` + `Pre-send Catalog Check`) | Phase 1 tắt hoàn toàn nhánh này. |
| **Facebook Group** | **AI / Người** | Bridge → Playwright → Facebook Web | **Bridge** (kiểm `Action Lock`, `stop_flag`, `Pre-send Catalog Check`, `idempotency_key`) | Chạy `AI_AUTO` từ Phase 1 theo chỉ đạo chủ shop. |
| **Đăng bài Fanpage** | **AI / Người** | Bridge → **Meta Pages API** (`/{page-id}/feed`, `/photos`) *(Tách riêng khỏi Chatwoot — R2-07)* | **Bridge** (dùng Page Access Token riêng, không đi qua Chatwoot) | Độc lập với kênh Messenger. |

> [!NOTE]
> **Màn hình vận hành (R2-09):** Chatwoot chỉ đảm nhiệm **Hộp chat chung** (đọc/trả lời inbox, nhãn, phân công). Các chức năng **Stop/Resume tài khoản**, **Takeover ACK**, **Hàng đợi bài Group**, **Cảnh báo `UNCERTAIN`/Checkpoint** nằm trên **Bridge Admin Web UI** (giao diện web nhẹ gắn thẳng FastAPI, truy cập nội bộ LAN).

---

## 3. Topology mạng, HTTPS Ingress & Deployment BOM (Giải quyết R2-07)

### 3.1. Luồng Inbound Meta Webhook về PC Windows tại shop
Meta không thể gọi trực tiếp vào IP LAN nội bộ. Hệ thống sử dụng **Cloudflare Tunnel (`cloudflared`)** cấu hình giới hạn đường dẫn:
- **Public Ingress (HTTPS):** `https://hook.citilap-internal.<domain>` → chỉ forward đúng route webhook của Chatwoot (`/webhooks/facebook` hoặc `/bot`), có xác thực chữ ký `X-Hub-Signature-256` của Meta.
- **Nội bộ LAN / Localhost (KHÔNG mở Internet):** Chatwoot Admin UI, Dify UI/API, Bridge Admin UI, PostgreSQL, Redis, cổng debug Playwright và 9Router.

### 3.2. Kết nối 9Router từ Docker container
- Nếu 9Router trên host Windows chỉ bind `127.0.0.1:20128`, container Docker sẽ **không truy cập được** dù gọi `host.docker.internal:20128`.
- **Yêu cầu cấu hình mạng bắt buộc:** Bind 9Router vào interface Docker bridge (hoặc `0.0.0.0:20128`) kèm **Windows Firewall rule** chỉ cho phép kết nối tới port `20128` từ dải IP nội bộ Docker (`172.16.0.0/12`) và `127.0.0.1`, chặn toàn bộ mạng ngoài.

### 3.3. Deployment Bill of Materials (BOM) — PC Windows tại shop (≥ 16GB–32GB RAM)

*(Tag cụ thể sẽ được khóa phiên bản cố định ngay trước khi chạy PoC-8; không dùng tag `latest`.)*

| Thành phần | Dịch vụ Docker thực sự bật | DB / Namespace tách biệt | Ghi chú vận hành |
|---|---|---|---|
| **PostgreSQL 16 (`pgvector`)** | `postgres` (dùng chung 1 instance, tách user & DB) | DB `chatwoot` (user `cw`), DB `dify` (user `df`), DB `bridge` (user `br`) | Dify dùng `pgvector` thay vì chạy thêm Weaviate để tiết kiệm ~1.5–2GB RAM |
| **Redis 7** | `redis` (dùng chung 1 instance, tách DB index) | `db=0` Chatwoot, `db=1` Dify, `db=2` Bridge | Có mật khẩu `requirepass` |
| **Chatwoot** | `chatwoot-web` (Rails), `chatwoot-worker` (Sidekiq) | DB `chatwoot`, Redis `0` | Lưu volume `chatwoot_storage` (media/attachments) |
| **Dify** | `dify-api`, `dify-worker`, `dify-web`, `dify-plugin-daemon`, `dify-ssrf-proxy` | DB `dify`, Redis `1`, `pgvector` | Không bỏ `plugin-daemon` và `ssrf-proxy` (phụ thuộc bắt buộc của Dify Compose) |
| **Bridge & Workers** | `bridge-api` (FastAPI + Admin UI), `playwright-supervisor` (chạy trên host Windows hoặc container) | DB `bridge`, Redis `2` | Quản lý 1–5 profile trình duyệt tách biệt |
| **Ingress** | `cloudflared` | Không cần DB | Chỉ expose route Meta Webhook cho Chatwoot |

---

## 4. Thuật toán chia thời gian thống nhất (Fairness — Giải quyết R2-08)

Thay thế quy tắc mâu thuẫn ở Vòng 2 bằng **1 thuật toán duy nhất: Weighted Round-Robin theo cửa sổ trượt 10 phút (600 giây)** cho mỗi tài khoản:

- **Lát cắt hành động tối đa:** Mỗi lát quét Group tối đa **15 giây** (`1 slice ≤ 15s`), trả `Action Lock` ngay sau mỗi lát.
- **Ở Phase 1 (Messenger `HUMAN_ONLY`):**
  - Tin nhắn do nhân viên gửi từ Chatwoot (`origin=HUMAN`) có ưu tiên tuyệt đối (`P0`), chen ngay sau lát 15s hiện tại.
  - Toàn bộ thời gian còn lại chia cho Group theo tỷ lệ: **40% Quét bài mới**, **30% Gửi comment**, **20% Đăng bài**, **10% Kiểm tra reply/follow-up**.
- **Ở Phase 2 (Messenger `AI_AUTO` 24/7):**
  - Trong mỗi cửa sổ 600 giây: Messenger chiếm tối đa **80% (480 giây)**, Group được bảo lưu tối thiểu **20% (120 giây = 8 lát 15 giây)** để phục vụ đủ cả Quét, Comment, Đăng bài và Follow-up.
- **Xử lý quá tải (Overload & Expiry):**
  - Giới hạn backlog tối đa 50 bài chờ xử lý / tài khoản.
  - Tác vụ quét quá **30 phút** chưa chạy → tự hủy (`EXPIRED`).
  - Nháp/lệnh comment bài Group quá **4 giờ** từ lúc phát hiện → tự hủy (`EXPIRED`) để tránh comment vào bài đã nguội.
