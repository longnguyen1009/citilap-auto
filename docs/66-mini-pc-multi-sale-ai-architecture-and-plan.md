# 66 — Kiến trúc Mini PC Local Server, Đồng bộ Đa Máy Trạm CitiLap Desk & Phối hợp AI Agent – Đội Ngũ Sale ( Kèm Kế Hoạch Triển Khai )

- **Ngày lập:** 2026-12-23
- **Trạng thái:** Approved Architecture & Master Implementation Plan
- **Tài liệu liên quan:** [04-architecture.md](04-architecture.md) · [58-ai-sale-autonomy-plan.md](58-ai-sale-autonomy-plan.md) · [63-unified-chat-roadmap.md](63-unified-chat-roadmap.md) · [65-mini-pc-lan-sync-security-backup.md](65-mini-pc-lan-sync-security-backup.md)

---

## 1. Mục tiêu & Tầm nhìn Vận hành

Xây dựng hệ thống vận hành bán lẻ laptop **CitiLap** theo mô hình **Local-First Client–Server**:
1. **1 Mini PC đặt tại shop làm Server Trung Tâm (Single Source of Truth):** Lưu trữ toàn bộ Database (PostgreSQL 16 + `pgvector`), nội dung tin nhắn đa kênh, kho hình ảnh/tệp đính kèm, Spec-Card PNG, trí nhớ AI, cấu hình kho (`CatalogAdapter`), và duy trì kết nối 24/7 tới Facebook, Fanpage, Zalo, Pancake, TikTok.
2. **Nhiều nhân viên Sale sử dụng ứng dụng native `CitiLap Desk` (Rust/`egui`) trên từng máy tính riêng:** Đồng bộ thời gian thực tốc độ cao (`< 50ms` qua LAN), không giật lag, không xung đột khi nhiều người cùng trực, hỗ trợ làm việc tại shop (LAN) lẫn từ xa (WFH).
3. **AI Agent tự động tư vấn và phối hợp nhịp nhàng với đội Sale:** AI trực phễu đầu 24/7, lọc nhu cầu, báo giá chuẩn kho (`Truth Guardrail`), trực ca đêm, tự động nhường quyền ngay tích tắc khi Sale chạm bàn phím, và đóng vai trò trợ lý nhắc bài (`Copilot / AI_DRAFT`) giúp mỗi Sale xử lý gấp 3–4 lần lượng khách mà không bao giờ "cướp lời" hay báo sai giá.

---

## 2. Đối chiếu Hiện trạng Codebase (Baseline đã có vs Phần cần xây tiếp)

Để kế hoạch triển khai sát thực tế và không làm lại những gì đã hoàn thành, bảng dưới ghi nhận chính xác nền tảng hiện có trong repo:

| Hạng mục | Đã có sẵn trong Codebase | Khoảng trống cần hoàn thiện cho Mô hình Đa Sale + Mini PC |
| :--- | :--- | :--- |
| **Giao thức Đồng bộ & SSE** | `bridge/app/core/desk_sync.py` & `routes_desk.py` đã có bảng `desk_sync_events` (`BIGSERIAL`/monotonic cursor), `/api/desk/v1/sync`, `/api/desk/v1/stream?after_cursor=...` và cờ `resync_required` ([doc 65](65-mini-pc-lan-sync-security-backup.md)). | Phía Rust (`desk/src/citilap_bridge.rs`) cần nâng cấp hoàn chỉnh luồng lưu `last_cursor`, tự động nối lại SSE bằng `after_cursor` và cache SQLite cục bộ để mở app `0ms`. |
| **Lưu trữ Media & Ảnh** | `bridge/app/core/desk_media.py` đã lưu blob theo mã băm `SHA-256` chống trùng, kiểm tra magic-bytes, chống SSRF và trả byte qua `/api/desk/v1/media/{id}/bytes`. | Cần thêm pipeline tự sinh **Thumbnail WebP (`360px`, ~25KB)** cho khung chat, **Disk Cache bất biến** trên máy trạm Desk, và worker nền tự **Mirror ảnh CDN** (`fbcdn`, `zdn`) về ổ cứng Mini PC trước khi link hết hạn. |
| **Định danh & Phân quyền** | Đang dùng chung `ADMIN_API_TOKEN` (`bridge/app/api/auth.py`); tên người gửi `sender_name` do client tự truyền trong `DeskSendRequest`. | Cần bảng **`desk_users` & `desk_sessions` (Per-Sale Token + RBAC `OWNER`/`ADMIN`/`SALE`)**, Server tự gắn danh tính Sale từ token, khóa quyền 1 chạm khi nhân sự nghỉ việc. |
| **Chống đụng độ Đa Sale** | Đã có Optimistic Concurrency ở tầng DB (`expected_handoff_version`, `expected_context_version`, `expected_unread_version`) và `client_request_id` chống gửi đúp. | Thiếu **Live Presence thời gian thực** (*"Sale Minh đang xem / đang gõ..."*), trường **`assigned_sale_id`** phân công khách rõ ràng, và xoay ca tự động khi Sale bận tại quầy. |
| **AI Agent & Handoff** | Đã có `MessengerAIConsultant` ([kpi.py](../bridge/app/core/kpi.py)), V5.2 Truth Guardrail ([doc 58](58-ai-sale-autonomy-plan.md)), khóa cuối `authorize_dispatch` ([engine.py](../bridge/app/core/engine.py)) và hàm `is_conversation_human_yielding` ([inbox_pro.py](../bridge/app/autosale/inbox_pro.py)). | Cần nối tín hiệu **Typing Heartbeat từ nhiều máy CitiLap Desk** thẳng vào `human_yielding` trên Mini PC, hoàn thiện **luồng chia khách Round-Robin / Sticky Sale**, và **Chế độ Trực Đêm tự động** khi toàn bộ Desk offline. |
| **Tiến trình Server** | `app/api/__init__.py` đang chạy chung cả FastAPI HTTP/SSE lẫn `worker_manager` trong cùng một process Python; mặc định `.env` còn dùng SQLite. | Cần **tách cứng 2 tiến trình `citilap-api` và `citilap-worker`** giao tiếp qua **PostgreSQL 16 + Redis 7** để UI của Sale luôn mượt `< 15ms` kể cả khi Playwright quét Group hay Pillow vẽ PNG. |

---

## 3. Kiến trúc Hạ tầng Mini PC & Đồng bộ Đa Máy Trạm CitiLap Desk

### 3.1 Sơ đồ Topology Tổng thể ("Bộ não Tập trung — Desk Thin-Client")

**Nguyên tắc cốt lõi:** Toàn bộ phiên đăng nhập nền tảng của shop (5 Chrome Profile Facebook Playwright, các cổng Zalo Connector của shop, Meta/Pancake Token) **chạy tập trung 24/7 trên Mini PC**. Máy tính của từng nhân viên Sale chỉ chạy `CitiLap Desk` làm giao diện thao tác (Thin-Client). Dù máy Sale tắt nguồn, rớt mạng hay nhân viên đổi ca, luồng thu thập tin nhắn, lưu ảnh và AI trực tự động trên Mini PC không bao giờ bị gián đoạn.

```mermaid
flowchart TB
    subgraph Channels["Các Kênh Khách Hàng Bên Ngoài"]
        FB["Facebook Groups & 5 Messenger Cá Nhân"]
        FP["Fanpage Messenger / Meta Graph / Pancake"]
        ZL["Zalo Shop (ctdozlite Headless Daemon) / Zalo OA / TikTok"]
        GS["Kho Chuẩn (Google Sheets / Local CSV)"]
    end

    subgraph MiniPC["MINI PC CENTRAL SERVER (Cắm LAN Gigabit + UPS 24/7)"]
        Proxy["Caddy Reverse Proxy / Tailscale Serve (HTTPS + HTTP/2, Port 443)"]
        API["Process 1: citilap-api (FastAPI REST + SSE Stream /api/desk/v1/*)"]
        Worker["Process 2: citilap-worker (Playwright 5 Profiles + AI Brain + Spec-Card + Media Mirror)"]
        PG[("PostgreSQL 16 + pgvector\n(Conversations, Tasks, desk_sync_events, RBAC)")]
        RD[("Redis 7\n(SSE Pub/Sub, Live Presence TTL 15s, Debounce)")]
        Vault[("NVMe Media Vault (SHA-256)\nOriginal + WebP 360px Thumbnails")]
    end

    subgraph Clients["Đội Ngũ Nhân Viên & Chủ Shop"]
        Desk1["CitiLap Desk #1 (Sale A - LAN)"]
        Desk2["CitiLap Desk #2 (Sale B - LAN)"]
        Desk3["CitiLap Desk #3 (Sale C - WFH qua Tailscale)"]
        Owner["CitiLap Desk / Web Studio (Chủ Shop - Quản trị & AI Hub)"]
    end

    FB <--> Worker
    FP <--> API
    FP <--> Worker
    ZL <--> Worker
    GS --> Worker

    Proxy <--> API
    API <--> PG
    API <--> RD
    API <--> Vault
    Worker <--> PG
    Worker <--> RD
    Worker <--> Vault

    Desk1 <== "HTTPS / HTTP2 + SSE (LAN < 2ms)" ==> Proxy
    Desk2 <== "HTTPS / HTTP2 + SSE (LAN < 2ms)" ==> Proxy
    Desk3 <== "HTTPS / Tailscale P2P" ==> Proxy
    Owner <== "HTTPS / Admin Control" ==> Proxy
```

> [!IMPORTANT]
> **Xử lý trường hợp ngoại lệ cho Zalo:**
> - **Mặc định khuyến nghị:** Các tài khoản Zalo bán hàng chính của shop chạy daemon `ctdozlite` ngay trên Mini PC (localhost ports `17890..17899`), giúp `citilap-worker` gửi tin và đính kèm file/ảnh trực tiếp từ ổ đĩa Mini PC cực nhanh qua `CTDOZLITE_MCP_FILE_ROOTS`.
> - **Tùy chọn mở rộng (Relay Mode):** Nếu 1 Sale dùng Zalo cá nhân đăng nhập ngay trên máy trạm Desk của họ, Desk đẩy sự kiện inbound về `/api/desk/v1/zalo/events` (đã có) và nhận lệnh gửi outbound qua SSE (`outbound.zalo_relay_task`) kèm tải byte ảnh từ `/api/desk/v1/media/{asset_id}/bytes` — tuyệt đối không bắt Mini PC mở kết nối ngược vào IP máy trạm của Sale.

### 3.2 Kết nối Mạng, TLS & Tối ưu SSE qua LAN / WFH

Trong `desk/src/citilap_bridge.rs` (`validate_bridge_base_url`), CitiLap Desk bắt buộc kết nối phải là `https://...` (chỉ cho phép `http://` với `127.0.0.1`/`localhost`). Vì vậy cấu hình mạng chuẩn cho Mini PC là:

1. **Tailscale + Caddy HTTPS (Khuyến nghị số 1):**
   - Cài Tailscale trên Mini PC và các máy Sale + bật `tailscale serve` hoặc Caddy với chứng chỉ TLS tự động (ví dụ `https://minipc.tailnet.ts.net` hoặc tên miền nội bộ `https://desk-lan.citilap.vn` qua Cloudflare DNS-01 trỏ về IP LAN tĩnh `192.168.1.x`).
   - Khi ngồi cùng mạng LAN tại shop, lưu lượng đi trực tiếp qua Switch Gigabit nội bộ (`< 1ms`), tự động dùng **HTTP/2** (gộp luồng SSE và hàng chục request tải ảnh thumbnail trên **1 kết nối TCP duy nhất**).
   - Khi chủ shop hoặc Sale làm việc tại nhà, vẫn giữ nguyên URL đó mà không cần mở port (Port Forwarding) trên modem nhà mạng.
2. **Quy tắc bắt buộc trên Reverse Proxy cho SSE:**
   - Tắt hoàn toàn proxy buffering cho `/api/desk/v1/stream` và `/api/realtime/stream` (`flush_interval -1` trên Caddy hoặc `X-Accel-Buffering: no`), giữ heartbeat ping mỗi `15–20s` để kết nối không bao giờ bị ngắt ngầm.

### 3.3 Cơ chế Đồng bộ Zero-Conflict & Tốc độ Phản hồi `< 50ms`

1. **Server-Authoritative Cursor Replay (`desk_sync_events`):**
   - Mọi thay đổi (tin nhắn mới, trạng thái đã gửi/lỗi, đã đọc, đổi tag, đổi trạng thái AI/Sale, bản nháp AI mới) đều sinh 1 dòng sự kiện có `cursor` tăng đơn điệu.
   - CitiLap Desk lưu `last_applied_cursor` xuống đĩa. Khi mạng chập chờn hoặc máy ngủ dậy, Desk gọi `/api/desk/v1/stream?after_cursor=<N>` để nhận bù chính xác các sự kiện bị lỡ trong vài mili-giây; chỉ khi `resync_required: true` (quá ngưỡng lưu trữ 50.000 sự kiện hoặc vừa khôi phục backup) mới tải lại danh sách luồng.
2. **Local SQLite Read-Cache trên máy CitiLap Desk:**
   - CitiLap Desk lưu đệm danh sách 200 hội thoại gần nhất và tin nhắn của các luồng vừa mở vào SQLite cục bộ (`desk_omnichannel_cache.db`) kèm `context_version` và `sync_cursor`.
   - Khi Sale bật ứng dụng buổi sáng, giao diện hiện tức thì (`0ms` chờ trắng màn hình), song song luồng nền kéo phần chênh lệch (`delta`) từ Mini PC.
3. **Ephemeral Live Presence (Ai đang xem / Ai đang gõ):**
   - Lưu trên Redis (hoặc RAM cache có lock khi chạy 1 API process) với TTL `15 giây`: `presence:{conversation_id} -> {user_id, display_name, state: "viewing" | "typing", expires_at}`.
   - Phát qua SSE sự kiện nhẹ `presence.updated` (không ghi vào DB `desk_sync_events` để tránh rác ổ cứng) giúp mọi máy CitiLap Desk thấy ngay đồng nghiệp nào đang mở hoặc đang gõ trên từng khách.

### 3.4 Kiến trúc Kho Hình ảnh & Tệp đính kèm (Media Vault)

1. **Lưu trữ chống trùng theo `SHA-256`:** Kế thừa `desk_media.py`, chia thư mục con 2 cấp (`media_library/ab/cd/sha256_<hash>.webp`) để ổ cứng NVMe truy xuất nhanh kể cả khi lên tới hàng trăm nghìn bức ảnh.
2. **Tự động sinh Thumbnail WebP (`360px`):**
   - Ngay khi upload ảnh mới hoặc tải ảnh từ khách, worker tạo sẵn biến thể `thumb_360` (`image/webp`, quality `78`, dung lượng chỉ `18–35 KB`).
   - API `/api/desk/v1/media/{asset_id}/bytes?variant=thumb` trả bản nhẹ này để hiển thị trong dòng chat; chỉ khi Sale click mở phóng to ảnh kiểm tra chi tiết ngoại hình laptop/tem bảo hành mới tải `variant=original`.
3. **Immutable Disk Cache trên máy trạm Desk:**
   - Vì địa chỉ ảnh gắn với `sha256`, CitiLap Desk lưu thẳng bản `thumb` vào thư mục cache cục bộ giới hạn dung lượng (ví dụ `512 MB` LRU trên đĩa) → cuộn lại lịch sử chat cũ mượt 60 FPS không tốn một byte mạng LAN nào.
4. **Background CDN Media Mirror:**
   - URL ảnh gốc từ `fbcdn.net`, `zdn.vn`, `tiktokcdn.com` thường hết hạn chữ ký sau vài ngày. Tiến trình `citilap-worker` tự động tải ngầm các ảnh này về `MEDIA_LIBRARY_DIR` và cập nhật `asset_id` nội bộ vào `MessageContent`, đảm bảo 6–12 tháng sau tra cứu bảo hành/thu cũ vẫn còn nguyên ảnh gốc.

### 3.5 Định danh Nhân viên Sale & Phân quyền (Per-Sale RBAC)

Thay vì dùng chung 1 `ADMIN_API_TOKEN` cho mọi máy nhân viên:
- Bổ sung 2 bảng mới trong `DeskSyncBase` / ORM phụ trợ (không đụng chạm migration gốc `0001`/`0002`):
  - **`desk_users`**: `id` (`usr_...`), `username`, `display_name` (ví dụ *"Sale Minh"*), `role` (`OWNER` | `ADMIN` | `SALE`), `persona_id` mặc định (`sale_1..sale_5`), `allowed_account_ids_json` (rỗng = xem tất cả kênh được phép), `is_active`, `created_at`.
  - **`desk_sessions`**: `token_id`, `user_id`, `token_sha256` (chỉ lưu mã băm SHA-256, không lưu token thô trong DB), `device_label` (ví dụ *"PC-Quay-01"*), `last_seen_at`, `revoked_at`.
- **Lợi ích vận hành & bảo mật:**
  - `ADMIN_API_TOKEN` trong `.env` vẫn được giữ làm khóa Master của Chủ shop (tương thích ngược 100% với toàn bộ test và script hiện tại).
  - Mọi tin nhắn gửi đi, ghi chú nội bộ, đổi trạng thái Handoff, gắn kết quả `WON`/`LOST` từ CitiLap Desk đều được **Server tự động đóng dấu bằng `desk_users.id` và `display_name` thực tế của token** (bỏ qua giá trị `sender_name` giả mạo từ client).
  - Vai trò `SALE` không được phép tắt `STOP_ALL`, không sửa được cấu hình AI Director hay xóa lịch sử hệ thống. Khi một Sale nghỉ việc, Chủ shop bấm **Thu hồi phiên (Revoke)** trên Web UI là máy trạm đó mất quyền truy cập ngay lập tức.

### 3.6 Khuyến nghị Phần cứng Mini PC & Quy chuẩn An toàn Vật lý

- **Cấu hình đề xuất:**
  - **CPU:** AMD Ryzen 7 (7840HS / 8845HS) hoặc Intel Core i7 dòng H (8 nhân / 16 luồng).
  - **RAM:** **32 GB DDR5** (khuyến nghị 64 GB nếu chạy đồng thời 5 Chrome Playwright + Docker Postgres/Redis/Chatwoot).
  - **Lưu trữ:** **2 ổ M.2 NVMe tách biệt** (ví dụ 2 × 1 TB):
    - *Ổ NVMe 1 (`C:` / OS & Compute):* Hệ điều hành, Docker Engine, PostgreSQL Data, Redis, Chrome Profiles.
    - *Ổ NVMe 2 (`D:` / Vault & Local Snapshots):* `MEDIA_LIBRARY_DIR`, `SPEC_CARDS_DIR`, và bản chụp `pg_dump` mỗi 4 giờ.
  - **Nguồn & Mạng:** Cắm **dây mạng LAN Gigabit trực tiếp** vào Router chính + trang bị **bộ lưu điện UPS (650VA–1000VA)** để chống sập nguồn đột ngột gây hỏng database/profile Chrome.
- **Sao lưu 3-2-1 & Khôi phục Fail-Closed:**
  - Lúc `03:00` sáng hàng ngày: tự động chạy `pg_dump -Fc` + đồng bộ mã hóa (`restic` hoặc `rclone crypt`) thư mục `MEDIA_LIBRARY_DIR` lên đám mây (Cloudflare R2 / Google Drive / ổ cứng ngoài).
  - Khi khôi phục sự cố, **bắt buộc** tuân thủ quy trình `uv run python -m app.cli post-restore-quarantine --set-stop-all` đã quy định tại [doc 65 §3.2](65-mini-pc-lan-sync-security-backup.md) để không bao giờ phát lại tin nhắn cũ cho khách.

---

## 4. Kiến trúc Phối hợp giữa AI Agent & Đội Ngũ Nhiều Sale

### 4.1 Mô hình Phân vai 4 Trạng thái (4-State Collaboration Model)

Hệ thống kết hợp sức bền 24/7 của AI với sự khéo léo chốt đơn của người thật:

| Trạng thái (`HandoffState`) | Ai cầm lái? | Hành vi của AI Agent trên Mini PC | Hiển thị & Thao tác của Sale trên CitiLap Desk |
| :--- | :--- | :--- | :--- |
| **`AI_AUTO`** *(Trực phễu đầu & Trực đêm)* | **AI Agent** | Đợi gom nhịp tin khách (`4–6s`), đọc nhu cầu, tra `CatalogAdapter` (`CON_HANG`), tự kiểm giá/cấu hình qua V5.2 Truth Guardrail, gửi câu tư vấn + ảnh **Spec-Card** chuẩn. | Hội thoại nằm ở tab *"AI đang tư vấn"*. Sale có thể xem trực tiếp; hễ Sale click vào gõ phím là AI nhường quyền ngay lập tức. |
| **`WAITING_HUMAN`** *(Điểm nóng bàn giao)* | **Chờ Sale tiếp nhận** | **Dừng tự gửi 100%.** Tạo tóm tắt ngắn (nhu cầu, ngân sách, SKU đang hỏi, lý do cần người) + soạn sẵn 1 câu gợi ý (`AI_DRAFT`), đồng thời kích hoạt bộ chia khách gán cho 1 Sale đang Online. | Nổi lên đầu cột *"Cần bạn xử lý"* kèm chuông báo và nhãn màu đỏ/cam ghi rõ lý do (*"Khách xin video máy thật"*, *"Mặc cả giá"*, *"Thu cũ"*). |
| **`HUMAN_ACTIVE`** *(Sale đang chốt đơn)* | **Sale phụ trách** | **Tuyệt đối cấm tự gửi tin.** Chuyển sang chế độ **Trợ lý ngầm (Silent Copilot)**: mỗi khi khách nhắn câu mới, AI lặng lẽ tra kho và đặt bản nháp gợi ý vào khung vàng phía trên ô gõ của Sale. | Sale toàn quyền chat, gửi ảnh máy thật, tạo QR cọc, hoặc bấm **1 phím tắt duyệt/sửa nhanh bản nháp gợi ý của AI**. |
| **`AI_DRAFT`** *(Chế độ Kèm cặp / An toàn)* | **AI soạn — Sale duyệt 1-click** | AI soạn hoàn chỉnh câu trả lời đã qua Truth Guardrail nhưng giữ ở trạng thái nháp chờ duyệt, không đẩy ra kênh ngoài. | Sale kiểm tra trong 1–2 giây rồi bấm `Enter / Duyệt gửi` — tăng tốc độ phản hồi gấp 3–4 lần mà an toàn 100%. |

### 4.2 Khi nào AI tự động chuyển giao (`AI_AUTO` → `WAITING_HUMAN`)?

AI Agent chủ động bàn giao ngay cho Sale thật (kèm thông báo trên CitiLap Desk + Telegram nếu khẩn) khi gặp một trong các tình huống sau:
1. **Tín hiệu chốt đơn / giao dịch tiền:** Khách đồng ý lấy máy, hỏi số tài khoản chuyển cọc, hẹn giờ ghé showroom xem máy, hoặc yêu cầu ship COD.
2. **Yêu cầu bằng chứng vật lý tại quầy:** Khách xin ảnh chụp thực tế góc cạnh, quay video test màn hình/loa/bàn phím/pin của chiếc máy đang nằm trên kệ.
3. **Đàm phán & Nghiệp vụ đặc thù:** Khách mặc cả giảm giá/xin tặng thêm quà ngoài chính sách chuẩn, muốn **thu cũ đổi mới** (cần định giá máy cũ của khách), hoặc hỏi chi tiết thủ tục hồ sơ trả góp cá nhân.
4. **Khiếu nại / Bảo hành / Hậu mãi:** Khách báo máy lỗi, hỏi tiến độ bảo hành, hoặc có thái độ bức xúc.
5. **Chốt chặn An toàn (`Truth Guardrail`):** Khách hỏi model không có trong kho/đã `HET_HANG` mà chưa chọn được mã tương đương, hoặc dữ liệu kho Google Sheets quá hạn đồng bộ (`stale`).

### 4.3 Sơ đồ Luồng Chuyển giao & Chia khách Đa Sale (Routing & SLA Escalation)

```mermaid
sequenceDiagram
    participant C as Khách hàng (FB/Zalo)
    participant W as Mini PC (AI + Router)
    participant S1 as CitiLap Desk (Sale A)
    participant S2 as CitiLap Desk (Sale B)

    C->>W: Nhắn 3 câu liên tiếp ("Shop ơi", "Tìm ThinkPad", "Tầm 15tr code bền")
    Note over W: Inbound Debounce 4.5s gom đủ 3 tin
    W->>W: AI_AUTO tra CatalogAdapter + Truth Guardrail + Vẽ Spec-Card
    W->>C: Tư vấn 2 mẫu CON_HANG + Gửi Spec-Card PNG
    C->>W: "Con T14s Gen 3 này shop quay video máy thật gửi anh chốt cọc nhé"
    W->>W: Phát hiện tín hiệu chốt đơn & xin video thật -> WAITING_HUMAN
    W->>W: Kiểm tra Sticky Owner / Round-Robin các Sale đang Online -> Chọn Sale A
    W-->>S1: SSE Push: Gán khách cho Sale A + Chuông báo + Tóm tắt & Bản nháp gợi ý
    W-->>S2: SSE Push: Hiển thị huy hiệu "Đã gán: Sale A"
    alt Sale A nhận khách trong < 3 phút
        S1->>W: Bấm gõ chữ (Typing Heartbeat) -> Chuyển sang HUMAN_ACTIVE
        S1->>C: Gửi tin + Video test máy thật -> Chốt đơn [WON]
    else Quá 3 phút Sale A bận tiếp khách tại shop chưa mở
        W->>W: SLA Escalation: Tự động xoay phân công sang Sale B đang rảnh
        W-->>S2: SSE Push: Chuyển quyền ưu tiên + Chuông báo cho Sale B
        S2->>C: Tiếp nhận ngay không để khách chờ nguội!
    end
```

**3 Quy tắc chia khách công bằng & thông minh trên Mini PC:**
1. **Khách cũ gặp đúng người cũ (`Sticky Sale Ownership`):** Dựa trên lịch sử hội thoại và `CustomerIdentityLink` (liên kết SĐT/Zalo/FB đã xác minh), nếu khách từng được Sale Minh tư vấn trong 30 ngày qua và Minh đang trong ca trực Online, hệ thống ưu tiên gán thẳng về máy CitiLap Desk của Minh.
2. **Chia vòng tròn theo tải thực tế (`Weighted Round-Robin`):** Với khách mới chuyển sang `WAITING_HUMAN`, Mini PC chỉ chia cho những Sale đang mở CitiLap Desk (`session online` + không bật trạng thái *"Đang bận tiếp khách tại quầy"*), ưu tiên người đang giữ ít hội thoại `WAITING_HUMAN` chưa trả lời nhất.
3. **Tự xoay ca chống bỏ rơi khách (`3-Minute SLA Reassign`):** Nếu sau `180 giây` (cấu hình được) bạn Sale được gán chưa mở xem hoặc chưa phản hồi, Mini PC tự động xoay sang Sale Online kế tiếp và phát cảnh báo chung để khách nóng không bao giờ bị ngâm lâu.

### 4.4 Bốn Chốt Chặn Kỹ Thuật "Chống Đá Nhau" Tuyệt Đối (Zero-Collision Guarantees)

Để không bao giờ xảy ra cảnh **Sale vừa gửi 1 câu thì 1 giây sau AI cũng bắn ra 1 câu khác**, hệ thống thực thi 4 tầng khóa nối tiếp nhau:

1. **Tầng 1 — Gom nhịp gõ của khách (`Inbound Debounce 4–6s`):**
   - Mọi tin `CUSTOMER` mới đẩy hẹn giờ trên Redis/Worker `4.5 giây`. Nếu khách gõ thêm dòng thứ 2, thứ 3, bộ đếm lùi lại để gom trọn ý khách vào một lượt suy luận duy nhất, vừa tự nhiên vừa tiết kiệm hơn 50% chi phí token.
2. **Tầng 2 — Phanh gấp tức thì khi Sale chạm bàn phím (`Real-time Typing Yield`):**
   - Ngay khi bất kỳ Sale nào trên CitiLap Desk đặt con trỏ gõ ký tự đầu tiên vào ô soạn thảo (hoặc bấm nút *"Tiếp nhận"*), Desk bắn `POST /api/desk/v1/threads/{id}/presence` (`state="typing"`).
   - Mini PC lập tức gia hạn `conversation_yield_until` (`+90 giây`, kế thừa hàm `is_conversation_human_yielding` trong `inbox_pro.py`) và phát cờ hủy (`cancel_in_flight_ai_generation`) cho luồng AI đang gọi LLM dở của hội thoại đó. Nếu LLM vừa trả kết quả về, kết quả đó được chuyển êm sang **bản nháp gợi ý (`AI_DRAFT`)** thay vì gửi đi!
3. **Tầng 3 — Khóa Row-Lock Mili-giây cuối cùng trong PostgreSQL (`authorize_dispatch`):**
   - Trước khi worker thực sự gọi API Facebook/Zalo để phát tin của AI, transaction `authorize_dispatch` trong `bridge/app/core/engine.py` khóa dòng `Conversation FOR UPDATE` và kiểm tra:
     - `conv.handoff_version == task.expected_handoff_v` (chưa có Sale nào vừa nhảy vào tiếp quản).
     - `conv.context_version == task.expected_context_v` (khách chưa nhắn thêm tin mới và Sale chưa gửi tin mới trong lúc AI đang soạn).
     - `not is_conversation_human_yielding(db, conv.id)` và `not is_stop_all_enabled(db)`.
     - Giá và tình trạng `CON_HANG` của SKU dẫn chiếu vẫn khớp 100% với `CatalogAdapter` ngay tại giây gửi.
   - Chỉ cần 1 điều kiện lệch, tác vụ gửi của AI tự động hủy an toàn (`CANCELLED_STALE`), không bao giờ lọt tin thừa ra ngoài.
4. **Tầng 4 — Khóa mềm chống 2 Sale gõ trùng nhau trên CitiLap Desk:**
   - Nếu hội thoại đã có `assigned_sale_id = usr_minh` hoặc có `presence.state == "typing"` từ Minh, máy CitiLap Desk của các Sale khác sẽ hiển thị thanh trạng thái màu hổ phách *"Sale Minh đang gõ trả lời..."* và khóa mềm nút Gửi (muốn gửi đè phải bấm rõ nút *"Tiếp quản từ Minh"*, làm tăng `handoff_version` và báo ngay trên màn hình của Minh).

### 4.5 Chế độ Trực Đêm / Ngoài Giờ Tự Động (`Night-Shift & Off-Hours Autopilot`)

Khi ngoài khung giờ làm việc của shop (ví dụ `22:00 – 08:00` sáng, kết hợp module `schedule.py`) **hoặc** khi Mini PC thấy `online_sale_count == 0` (tất cả máy CitiLap Desk đã tắt):
- AI vẫn đón khách mới, tư vấn nhiệt tình cấu hình, báo giá chuẩn kho và gửi Spec-Card.
- Khi khách chạm tới bước cần người thật (xin video máy thật trên kệ, mặc cả, chốt cọc), thay vì im lặng chờ Sale tới sáng, AI sử dụng **Kịch bản Giữ Khách Ca Đêm**:
  > *"Dạ mẫu [Tên máy] bên em hiện đang sẵn hàng tại kệ showroom ạ. Hiện tại đã hết ca trực tối của bộ phận kỹ thuật tại quầy, anh/chị cho em xin SĐT hoặc Zalo nhé — đúng 08:30 sáng mai bạn kỹ thuật vào ca sẽ quay video test máy thực tế chiếc này gửi anh/chị xem đầu tiên ạ!"*
- Ngay khi khách để lại SĐT, hệ thống tự trích xuất gắn tag `co-sdt`, chuyển trạng thái sang `WAITING_HUMAN` ưu tiên cao (`pinned_morning_queue`), để đúng `08:00` sáng khi Sale đầu tiên mở CitiLap Desk lên sẽ nhận được danh sách khách nóng kèm SĐT gọi chốt ngay.

### 4.6 Vòng lặp AI Học Từ Sale Giỏi Nhất & Ghi nhận KPI Minh Bạch

1. **Học liên tục có kiểm duyệt (`Human-in-the-Loop Exemplar Mining`):**
   - Mỗi khi AI gợi ý nháp (`AI_DRAFT`), hệ thống ghi nhận Sale **duyệt nguyên bản** hay **sửa lại câu chữ**.
   - Với các hội thoại chốt thành công (`lead_outcome = WON`), tiến trình `mine_golden_sales_exemplars` tự động ẩn danh toàn bộ thông tin cá nhân (SĐT, địa chỉ, số tài khoản) và trích xuất những pha xử lý khéo của Sale đưa vào hàng đợi để Chủ shop duyệt nạp vào `Semantic Memory` (`/ai-hub`).
2. **Ghi nhận KPI kép công bằng (`AI Assisted` vs `Human Closed`):**
   - Mỗi hội thoại lưu rõ `first_responder_type` (`AI` | `SALE`), `assigned_sale_id`, `closed_by_user_id`, và tỷ lệ tin nhắn hỗ trợ bởi AI. Chủ shop xem được chính xác: AI đã lọc giúp bao nhiêu khách, thời gian phản hồi trung bình của từng Sale từ lúc nhận `WAITING_HUMAN` là bao nhiêu giây, và mỗi bạn Sale chốt được bao nhiêu đơn `WON`.

---

## 5. Kế hoạch Triển khai Chi tiết (Master Implementation Plan)

Toàn bộ lộ trình được chia làm **5 Phase tuần tự**, tuân thủ tuyệt đối các bất biến kiến trúc trong `AGENTS.md`:
- **Không sửa** các migration gốc đã đóng băng (`0001_baseline_schema.py`, `0002_ai_usage_nullable.py`); mọi bảng mới đặt trong metadata mở rộng (`DeskSyncBase` hoặc bảng ORM mới tự khởi tạo an toàn qua `init_db()`).
- **Bảo toàn 100%** chế độ kiểm thử ngoại tuyến (`uv run pytest -q` không gọi mạng thật; `cargo test --locked` dùng `:memory:` SQLite).
- Giữ toàn bộ mã mở rộng trên Rust nằm gọn trong `desk/src/citilap_bridge.rs` và `desk/src/gui/citilap_desk.rs` (cùng module cache phụ trợ riêng nếu cần) để không xung đột khi rebase `ctdozlite` upstream.

```mermaid
flowchart LR
    P1["Phase 1\nDesk Sync Cursor, SQLite Cache\n& Media WebP Thumbnail"] --> P2["Phase 2\nĐịnh danh Đa Sale (RBAC),\nLive Presence & Typing Yield"]
    P2 --> P3["Phase 3\nChia Khách Thông Minh,\nSLA Xoay Ca & Trực Đêm"]
    P3 --> P4["Phase 4\nTách API / Worker Process,\nPostgres+Redis & Hạ tầng Mini PC"]
    P4 --> P5["Phase 5\nKiểm thử Tải Đồng Thời\n& Rollout Thực Chiến 3 Bước"]
```

---

### Phase 1 — Hoàn thiện Đồng bộ Cursor, Local Cache & Tối ưu Hình ảnh WebP cho CitiLap Desk

- **Mục tiêu:** Nối hoàn chỉnh CitiLap Desk (Rust) vào hợp đồng đồng bộ bền vững `/api/desk/v1/sync` + `/stream?after_cursor=...` vừa có trên Bridge; tăng tốc mở app và cuộn ảnh lên mức tức thì qua mạng LAN.
- **Hạng mục công việc:**
  1. **Bridge (`bridge/app/core/desk_media.py`, `routes_desk.py`, `worker.py`):**
     - Sinh tự động biến thể `thumb_360.webp` khi lưu ảnh vào `MEDIA_LIBRARY_DIR`; hỗ trợ query `?variant=thumb|original` với `Cache-Control: private, max-age=31536000, immutable` cho tài nguyên định danh bằng `sha256`.
     - Thêm tác vụ nền `mirror_expiring_inbound_media` trong worker để tải ngầm các ảnh CDN ngoài (`fbcdn`, `zdn`, `tiktokcdn`) về `MEDIA_LIBRARY_DIR` nội bộ.
  2. **CitiLap Desk (`desk/src/citilap_bridge.rs`, `desk/src/gui/citilap_desk.rs`):**
     - Lưu `last_sync_cursor` và cache danh sách hội thoại + tin nhắn gần nhất vào SQLite cục bộ của Desk; khi reconnect SSE luôn gửi `?after_cursor=<N>` và xử lý gọn cờ `resync_required`.
     - Tải biến thể `variant=thumb` cho khung chat + lưu cache đĩa cục bộ có giới hạn dung lượng (LRU `512 MB`); chỉ tải `variant=original` khi người dùng bấm mở xem ảnh lớn.
- **Tiêu chí nghiệm thu (Acceptance Criteria):**
  - Rớt mạng Wi-Fi/LAN 30 giây rồi có lại: Desk tự nối lại SSE bằng `after_cursor`, nhận đủ 100% tin nhắn bị lỡ mà không tải lại toàn bộ danh sách hội thoại.
  - Khởi động lại Desk hiển thị ngay danh sách hội thoại từ cache cục bộ trong `< 100ms`; cuộn luồng chat có 50 ảnh không phát sinh tải lại mạng cho các ảnh đã cache.
  - Pass toàn bộ `uv run pytest -q` (offline) và `cargo test --locked`.

---

### Phase 2 — Định danh Đa Nhân Viên Sale (Per-Sale RBAC), Live Presence & Typing Yield

- **Mục tiêu:** Mỗi nhân viên Sale có tài khoản/token riêng trên Mini PC; các máy CitiLap Desk thấy rõ ai đang xem/gõ ở hội thoại nào; AI dừng ngay tích tắc khi bất kỳ Sale nào chạm bàn phím.
- **Hạng mục công việc:**
  1. **Bridge (`desk_users`, `desk_sessions` & RBAC Middleware):**
     - Tạo bảng `desk_users` (`OWNER`, `ADMIN`, `SALE`) và `desk_sessions` (lưu `token_sha256`, `device_label`, `last_seen_at`, `revoked_at`). Giữ nguyên `ADMIN_API_TOKEN` làm khóa Master `OWNER` để tương thích ngược toàn bộ test cũ.
     - Thêm API quản trị nhân sự cho Chủ shop (`/api/desk/v1/admin/users`, tạo/khóa token 1 chạm) và tự động gắn `actor_user_id` / `sender_display_name` chuẩn từ token trên mọi thao tác gửi tin, tạo note, gắn tag, chốt `WON`/`LOST`.
  2. **Live Presence & Typing Yield (`/api/desk/v1/threads/{id}/presence`):**
     - Nhận heartbeat `viewing` / `typing` (TTL `15s` trên Redis + fallback in-memory thread-safe), phát sự kiện nhẹ `presence.updated` qua SSE cho tất cả máy Desk.
     - Khi nhận `state="typing"` từ bất kỳ Sale nào: lập tức kích hoạt `set_conversation_yield_window` (`inbox_pro.py`) và hủy/chuyển sang `AI_DRAFT` mọi lượt AI đang sinh dở của hội thoại đó.
  3. **CitiLap Desk UI:**
     - Hiển thị thông tin Sale đang đăng nhập ở góc giao diện; hiển thị huy hiệu trực tiếp *"Sale [Tên] đang xem / đang gõ..."* trên danh sách hội thoại và khung soạn thảo; khóa mềm nút Gửi kèm nút *"Tiếp quản"* khi đồng nghiệp khác đang gõ.
- **Tiêu chí nghiệm thu (Acceptance Criteria):**
  - Test offline chứng minh: token vai trò `SALE` bị từ chối (`403`) khi gọi `STOP_ALL` hoặc API quản trị; thu hồi session chặn truy cập ngay (`401`); client gửi `sender_name` giả vẫn bị ghi đúng tên thật của chủ token.
  - Test đua đồng thời (concurrency race test): AI đang soạn dở ở `context_version=5`, Sale bấm gõ (`presence=typing`) hoặc gửi tin → AI tuyệt đối không phát tin tự động ra kênh ngoài.

---

### Phase 3 — Điều phối Chia Khách (Smart Routing, SLA Xoay Ca, Sticky Sale & Trực Đêm)

- **Mục tiêu:** Tự động hóa việc phân công khách từ AI sang đúng người, không bỏ sót khách nóng khi có Sale bận tiếp khách tại cửa hàng, và vận hành mượt ca đêm 22:00 – 08:00.
- **Hạng mục công việc:**
  1. **Bảng Phân công & Trạng thái Trực của Sale (`conversation_assignments`):**
     - Bổ sung trạng thái nhận khách trên Desk cho từng Sale: `ONLINE` (sẵn sàng nhận khách) / `BUSY_AT_COUNTER` (đang bận tiếp khách trực tiếp tại showroom).
     - Lưu `assigned_sale_id`, `assigned_at`, `assignment_reason` (`sticky_history` | `round_robin` | `manual_takeover` | `sla_reassigned`), `first_human_response_at` cho từng hội thoại.
  2. **Bộ định tuyến `WAITING_HUMAN` & SLA Escalation:**
     - Khi AI chuyển hội thoại sang `WAITING_HUMAN`: ưu tiên Sale cũ từng chăm khách (`Sticky Ownership` trong 30 ngày nếu đang `ONLINE`), nếu không có thì chia `Weighted Round-Robin` cho Sale đang `ONLINE` có ít khách chờ nhất.
     - Worker quét mỗi `30s`: nếu hội thoại `WAITING_HUMAN` quá `180s` chưa được Sale phụ trách mở/phản hồi → tự động xoay sang Sale `ONLINE` khác và đẩy cảnh báo nổi bật.
  3. **Chế độ Trực Đêm & Sáng Đầu Ca (`Off-Hours Autopilot`):**
     - Ngoài khung giờ trực hoặc khi `online_sale_count == 0`, khi gặp tình huống cần người thật, AI phản hồi theo kịch bản giữ khách ca đêm (xin SĐT/Zalo hẹn đầu giờ sáng gửi video máy thật) và đưa vào hàng đợi ưu tiên đầu ca sáng (`morning_priority_queue`).
  4. **Báo cáo KPI Kép (`AI + Per-Sale Attribution`):**
     - Thống kê theo từng Sale trên `/system` & `/ai-hub`: số khách nhận, tốc độ phản hồi trung vị (`P50`/`P95`), tỷ lệ duyệt nháp AI 1-click, số đơn `WON`/`LOST`.
- **Tiêu chí nghiệm thu (Acceptance Criteria):**
  - Test kịch bản đầy đủ: Khách cũ quay lại vào đúng Sale cũ; Sale A bật `BUSY_AT_COUNTER` hoặc quá hạn 3 phút tự động xoay sang Sale B; ca đêm không có Sale online AI tự xin SĐT và ghim lên đầu ca sáng mà không làm treo hội thoại.

---

### Phase 4 — Tách Tiến trình `citilap-api` / `citilap-worker` & Đóng gói Hạ tầng Mini PC

- **Mục tiêu:** Đảm bảo hiệu năng ổn định dài hạn trên Mini PC khi 5+ máy CitiLap Desk hoạt động liên tục cùng 5 trình duyệt Playwright và kho dữ liệu PostgreSQL 16.
- **Hạng mục công việc:**
  1. **Tách chế độ chạy trong `bridge/app/cli.py` & `app/api/__init__.py`:**
     - Bổ sung cờ cấu hình `BRIDGE_PROCESS_ROLE=all|api_only|worker_only` (mặc định giữ `all` để không ảnh hưởng môi trường dev/test hiện tại; trên Mini PC production chạy 1 service `api_only` và 1 service `worker_only`).
     - Đồng bộ tín hiệu đánh thức (`wake_connector_outbound`, `wake_omnichannel_sync`) và `desk_sync_events` giữa `citilap-worker` và `citilap-api` thông qua **Redis 7 Pub/Sub** (với fallback đọc DB poll ngắn nếu Redis bảo trì).
  2. **Đóng gói Bộ cài & Quản lý Vận hành Mini PC (`infra/`):**
     - Chuẩn hóa `Caddyfile` mẫu (tắt buffering SSE, bật HTTP/2, security headers) + hướng dẫn 1 trang kết nối Tailscale Serve cho LAN & WFH.
     - Kịch bản khởi động tự động cùng Windows / Docker trên Mini PC, script `manage_ops.ps1` chạy Scheduled Task lúc `03:00` sáng sao lưu đồng bộ `PostgreSQL + MEDIA_LIBRARY_DIR` sang ổ NVMe thứ 2 + Cloud mã hóa, kèm lệnh kiểm tra sức khỏe tổng thể `uv run python -m app.cli doctor`.
- **Tiêu chí nghiệm thu (Acceptance Criteria):**
  - Khi chạy tách `api_only` và `worker_only` trên PostgreSQL 16 + Redis 7: worker nhận tin mới hoặc gửi tin xong thì máy CitiLap Desk kết nối vào `api_only` nhận được sự kiện SSE trong `< 100ms`; độ trễ API `/threads` giữ ổn định `< 20ms` ngay cả khi worker đang vẽ 5 ảnh Spec-Card liên tiếp.
  - Diễn tập thành công 1 vòng Backup → Restore → `post-restore-quarantine --set-stop-all` → Desk tự nhận `CURSOR_AHEAD_OF_SERVER` và resync sạch sẽ, không phát lại bất kỳ tác vụ cũ nào.

---

### Phase 5 — Kiểm thử Tải Đồng thời & Lộ trình Rollout Thực chiến 3 Bước tại Shop

- **Mục tiêu:** Đưa hệ thống vào vận hành thật tại CitiLap một cách êm ái, đo lường bằng con số thực tế và không gây sốc quy trình cho đội ngũ Sale.
- **Lộ trình 3 bước tại shop:**
  1. **Bước 5.1 — Diễn tập Nội bộ & Đo tải trên Mini PC (3–5 ngày):**
     - Dựng PostgreSQL 16 + Redis 7 + Media Vault trên Mini PC (cắm LAN + UPS).
     - Chạy bộ test giả lập đồng thời 8–10 client Desk SSE + 50 luồng hội thoại song song để xác nhận không nghẽn khóa DB (`deadlock-free`) và kiểm tra P95.
     - Cài `CitiLap Desk` cho Chủ shop + 1–2 Sale nòng cốt dùng song song để quen phím tắt `/`, duyệt `AI_DRAFT` và gửi Spec-Card.
  2. **Bước 5.2 — Vận hành Bán tự động có Kèm cặp (2–3 tuần đầu):**
     - Toàn bộ đội Sale đăng nhập bằng tài khoản riêng trên `CitiLap Desk`.
     - **Trong giờ hành chính (08:00 – 22:00):** Cho phép `AI_AUTO` đón vòng đầu (chào khách + hỏi nhu cầu/ngân sách + gợi ý mẫu `CON_HANG` đầu tiên); từ vòng hỏi sâu thứ 2 trở đi tự chuyển sang **`AI_DRAFT` + gán cho Sale trực** duyệt 1-click.
     - **Ngoài giờ (22:00 – 08:00):** Bật **Chế độ Trực Đêm tự động** để thu SĐT khách muộn cho ca sáng hôm sau.
  3. **Bước 5.3 — Mở rộng Tự chủ Toàn diện (`AI_AUTO` Đa vòng + Học Mẫu Vàng):**
     - Khi tỷ lệ Sale duyệt nguyên bản bản nháp AI đạt **`>= 80%`** và **0 ca sai giá/cấu hình**, mở cho `AI_AUTO` tự tư vấn xuyên suốt các vòng hỏi đáp cấu hình/so sánh máy, chỉ chuyển `WAITING_HUMAN` ở đúng các điểm nóng chốt đơn, quay video máy thật, thu cũ đổi mới hoặc bảo hành.
     - Hàng tuần Chủ shop dành 10 phút trên `/ai-hub` duyệt các mẫu hội thoại chốt `WON` xuất sắc để bộ não AI ngày càng sát phong cách thực chiến nhất của CitiLap.

---

## 6. Bảng Tóm tắt Thứ tự Ưu tiên Triển khai Ngay

| Thứ tự | Gói công việc (Work Package) | Giá trị mang lại ngay cho Chủ shop & Đội Sale | Độ phức tạp |
| :---: | :--- | :--- | :---: |
| **1** | **Phase 1** (Desk Rust Cursor Sync + Cache + WebP Thumbnails + CDN Mirror) | Mở app tức thì, cuộn ảnh siêu mượt qua LAN, không mất ảnh khách gửi sau nhiều tháng, rớt mạng tự đồng bộ bù chính xác. | Trung bình |
| **2** | **Phase 2** (Tài khoản riêng từng Sale + Live Presence + Typing Yield) | Biết chính xác Sale nào làm việc gì, không bao giờ bị 2 Sale hoặc AI – Sale gõ đè cướp lời nhau, khóa quyền nhân sự nghỉ việc 1 chạm. | Trung bình |
| **3** | **Phase 3** (Chia khách Round-Robin/Sticky + Xoay ca 3 phút + Trực đêm) | Không bỏ lọt khách nóng khi Sale bận ở quầy, thu trọn khách hỏi mua laptop ban đêm, đo KPI công bằng cho từng người. | Trung bình – Cao |
| **4** | **Phase 4** (Tách `citilap-api`/`worker` + Caddy/Tailscale + Auto Backup 3-2-1) | Server Mini PC chạy bền bỉ 24/7 hàng năm, làm việc được cả ở shop lẫn WFH, an toàn tuyệt đối cho toàn bộ tài sản dữ liệu. | Trung bình |
| **5** | **Phase 5** (Load Test PostgreSQL + Rollout 3 bước tại shop) | Chuyển đổi đội ngũ êm ái, kiểm chứng bằng chỉ số thật trước khi tăng mức tự chủ tối đa cho AI. | Vận hành |

---

## 7. Trạng thái Triển khai & Bằng chứng Kiểm chứng (Implementation & Verification Status)

Cập nhật sau khi triển khai hoàn tất toàn bộ **Phases 1–5** theo bất biến kiến trúc (không sửa migration gốc `0001`/`0002`, toàn bộ bảng mới đặt trên `DeskSyncBase` tách biệt khỏi `Base.metadata`):

| Phase | Hạng mục đã triển khai | Tệp chính | Kiểm thử ngoại tuyến |
| :---: | :--- | :--- | :--- |
| **Phase 1** | WebP `360px` thumbnail tự động, header `immutable` + `ETag`, worker nền `mirror_inbound_cdn_images` (chống SSRF + emit `message.updated`), sửa 3 khối trùng mã cũ trong `citilap_bridge.rs`, thêm `DeskLocalCacheStore` & `DeskPersistedSyncSnapshot` + hỗ trợ `?variant=thumb\|original`. | [desk_media.py](../bridge/app/core/desk_media.py), [routes_desk.py](../bridge/app/api/routes_desk.py), [citilap_bridge.rs](../desk/src/citilap_bridge.rs) | `test_phase1_media_and_mirror.py`, `test_desk_durable_sync.py`, `citilap_multisale_sync_cache.rs` |
| **Phase 2** | Bảng `desk_users` & `desk_sessions` (SHA-256 token `ctk_...`), RBAC `OWNER`/`ADMIN`/`SALE`, account scoping, server-authoritative `sender_name`, Live Presence (TTL `15s`) & Real-time Typing Yield ngắt/chuyển `AI_AUTO` đang chạy sang `AI_DRAFT`. Phía Desk Rust thêm `DeskCurrentUser`, `DeskPresenceEntry`, `DeskAssignmentInfo`, `format_colleague_typing_banner`, `DeskCmd::PostPresence`, `DeskCmd::SetAvailability`. | [desk_collab.py](../bridge/app/core/desk_collab.py), [kpi.py](../bridge/app/core/kpi.py), [routes_desk.py](../bridge/app/api/routes_desk.py), [citilap_bridge.rs](../desk/src/citilap_bridge.rs) | `test_phase2_rbac_and_presence.py`, `citilap_multisale_sync_cache.rs` |
| **Phase 3** | Bảng `desk_conversation_assignments`, Sticky Ownership (`30` ngày), Weighted Round-Robin (bỏ qua `BUSY_AT_COUNTER`), SLA auto-rotation (`180s`), Chế độ Trực đêm (`night_shift_autopilot_enabled=False` mặc định) kèm trích xuất tag `co-sdt` & xả hàng đợi sáng đầu ca, API `/claim`, `/routing/escalate-now`, `/kpi/team`. | [desk_collab.py](../bridge/app/core/desk_collab.py), [config.py](../bridge/app/config.py), [kpi.py](../bridge/app/core/kpi.py), [routes_desk.py](../bridge/app/api/routes_desk.py) | `test_phase3_routing_sla_nightshift.py` |
| **Phase 4** | Cờ `BRIDGE_PROCESS_ROLE=all\|api_only\|worker_only`, `DeskSyncDbTailer` fan-out từ DB sang SSE cho tiến trình `api_only`, Redis `control_wake` envelopes, cập nhật `cli doctor` kiểm đủ 8 bảng phụ trợ & `cli worker` chạy SLA rotation + CDN mirror. Bộ đóng gói vận hành Mini PC. | [realtime_bus.py](../bridge/app/core/realtime_bus.py), [desk_sync.py](../bridge/app/core/desk_sync.py), [\_\_init\_\_.py](../bridge/app/api/__init__.py), [cli.py](../bridge/app/cli.py), [Caddyfile](../infra/minipc/Caddyfile), [start_minipc_stack.ps1](../infra/minipc/start_minipc_stack.ps1), [backup_321_nightly.ps1](../infra/minipc/backup_321_nightly.ps1) | `test_phase4_split_process_and_doctor.py` |
| **Phase 5** | Diễn tập đồng thời `5` tài khoản Sale × `20` hội thoại (Round-Robin `4` khách/người, typing yield, claim, chốt `WON`, xoay ca `19` luồng quá hạn SLA, Team KPI, `post_restore_quarantine` → `CURSOR_AHEAD_OF_SERVER` trên cả `5` client). | [test_phase5_multisale_concurrency.py](../bridge/tests/test_phase5_multisale_concurrency.py) | `test_phase5_multisale_concurrency.py`, `test_migrations.py`, `test_migration_review_contract.py` |
| **Phase 6** | Hoàn thiện giao diện Desk Rust (khôi phục snapshot khởi động `0ms`, seed cursor SSE, hiển thị `Sale`/`Đang trực`/`Bận tại quầy`, nút `Tiếp nhận` / `Tiếp quản`, banner `"Đồng nghiệp ... đang gõ..."`, debounce typing presence bằng `ui.input(|i| i.time)`, tải thumbnail WebP `360px` trong chat & mở ảnh gốc khi xem lớn), sửa lỗi flush `IntegrityError` tại `resolve_uncertain_task_endpoint`, thêm khu vực quản trị **Đội ngũ Sale, Cấp/Khóa Token 1 lần & KPI Đội Sale** ngay trên Web `/settings` (kèm kho nonce `minted_ref` không lộ `ctk_...` trên URL), và biên dịch bản release `ctdozlite.exe`. | [citilap_desk.rs](../desk/src/gui/citilap_desk.rs), [routes_ops.py](../bridge/app/api/routes_ops.py), [routes_ui.py](../bridge/app/api/routes_ui.py), [settings.html](../bridge/app/web/templates/settings.html), `desk/target/release/ctdozlite.exe` | `test_phase6_web_admin_and_ops_fix.py`, `test_screen_completeness.py`, `citilap_multisale_sync_cache.rs`, `desk_layout.rs` |
| **Phase 7** | Hoàn tất khóa mềm khung soạn tin Tầng 4 (`check_colleague_composer_soft_lock`) & bộ nhớ đệm đĩa tin nhắn theo hội thoại (`40` thread × `80` tin, cô lập theo origin, xóa cùng snapshot khi `resync_required`) trên Desk Rust; bổ sung hook học từ nháp AI bị sửa (`desk_draft_learning_candidates` → tự xếp hàng đợi `DRAFT_EDIT_WON` chờ duyệt trên `/ai-hub?tab=memory` khi chốt `WON`, ẩn PII & giá cũ); mở rộng Team KPI với `P50`/`P95`, `ai_drafts_edited`, `ai_draft_verbatim_rate` hiển thị trực tiếp trên `/system` và `/ai-hub`; hoàn thiện **Remote Zalo Outbound Relay** (`relay_mode`, RBAC theo token Sale, `/api/desk/v1/zalo/outbound-lease` & `/outbound-complete` có `AccountLock` fencing & không retry `UNCERTAIN`); cấu hình `[[bin]] citilap-desk` và `resolve_desk_binary` ưu tiên bản mới nhất theo `mtime_ns`. | [citilap_bridge.rs](../desk/src/citilap_bridge.rs), [citilap_desk.rs](../desk/src/gui/citilap_desk.rs), [desk_collab.py](../bridge/app/core/desk_collab.py), [routes_desk.py](../bridge/app/api/routes_desk.py), [ctdozlite.py](../bridge/app/connectors/ctdozlite.py), [worker.py](../bridge/app/core/worker.py), [system.html](../bridge/app/web/templates/system.html), [ai_hub.html](../bridge/app/web/templates/ai_hub.html) | `test_phase7_learning_relay_and_kpi.py`, `citilap_multisale_sync_cache.rs`, `desk_layout.rs`, full `pytest -q`, `ruff`, `mypy`, `check_invariants.py` |
| **Rollout Hướng A (Mini PC Live)** | Hoàn thiện bộ script vận hành Mini PC khớp ổ đĩa thật `E:\` ([backup_321_nightly.ps1](../infra/minipc/backup_321_nightly.ps1), [start_minipc_stack.ps1](../infra/minipc/start_minipc_stack.ps1), [stop_minipc_stack.ps1](../infra/minipc/stop_minipc_stack.ps1), [register_nightly_backup_task.ps1](../infra/minipc/register_nightly_backup_task.ps1), [pack_sale_desk_portable.ps1](../infra/minipc/pack_sale_desk_portable.ps1)); chạy thật backup 3-2-1 đầu tiên vào `E:\citilap-backups\20261223_105812`; đăng ký Scheduled Task `CitiLap-Nightly-Backup-321` lúc `03:00` hàng ngày; diễn tập khôi phục cô lập PG16 (`citilap_restore_drill` → `post-restore-quarantine --set-stop-all` → `QUARANTINED_RESTORE` → `CURSOR_AHEAD_OF_SERVER` → xóa DB diễn tập, DB live không bị ảnh hưởng); cắt chuyển server live `127.0.0.1:8080` sang tách đôi `api_only` + `worker_only`; đóng gói sẵn `E:\citilap-desk-release\` (`citilap-desk.exe` `74.16 MB` + SHA-256 + `HUONG_DAN_CAI_MAY_SALE.md`). | [backup_321_nightly.ps1](../infra/minipc/backup_321_nightly.ps1), [start_minipc_stack.ps1](../infra/minipc/start_minipc_stack.ps1), [stop_minipc_stack.ps1](../infra/minipc/stop_minipc_stack.ps1), [register_nightly_backup_task.ps1](../infra/minipc/register_nightly_backup_task.ps1), [pack_sale_desk_portable.ps1](../infra/minipc/pack_sale_desk_portable.ps1) | PG16 `doctor` (`ok: true`, `4` active, `163` `CON_HANG`), `DRILL_OK`, `E:\citilap-backups\20261223_105812`, `CitiLap-Nightly-Backup-321` (`03:00`), live `/health`, `/bootstrap`, `/kpi/team`, `/settings`, `/system`, `/ai-hub` |
| **Phase 8 (Hướng B)** | Hoàn tất vòng lặp client **Zalo Outbound Relay** tự động trong Rust (`should_use_zalo_relay_mode`, `AutoBindZalo.relay_mode`, `PollZaloOutboundRelay` + tải/stage tệp đính kèm an toàn + dọn file tạm, `WorkerCmd::ExecuteBridgeRelayedSend` chạy cả khi ở tab `ZaloNative`, phân loại `FAILED` chỉ trước network và `UNCERTAIN` sau mọi lần chạm mạng chống gửi lặp); bổ sung điều phối Đa Sale trực tiếp trên Web `/inbox` (`list_assignable_desk_users`, `load_assignments_and_presence_map`, `POST /api/chat/{id}/assign-sale` có CSRF + hủy task AI + emit `thread.updated`, thẻ **Điều phối Sale (Desk)**, badge `Sale: ...` / `Ca đêm` & cảnh báo đồng nghiệp đang gõ trên `/inbox` + `/api/inbox/live`); build lại `citilap-desk.exe` và cập nhật gói portable `E:\citilap-desk-release\`. | [citilap_bridge.rs](../desk/src/citilap_bridge.rs), [citilap_desk.rs](../desk/src/gui/citilap_desk.rs), [worker.rs](../desk/src/gui/worker.rs), [gui.rs](../desk/src/gui.rs), [desk_collab.py](../bridge/app/core/desk_collab.py), [routes_ui.py](../bridge/app/api/routes_ui.py), [routes_ops.py](../bridge/app/api/routes_ops.py), [inbox.html](../bridge/app/web/templates/inbox.html), [app.js](../bridge/app/web/static/app.js) | `test_phase8_web_inbox_assign_and_relay.py`, `citilap_multisale_sync_cache.rs` (`8/8`), `desk_layout.rs` (`7/7`), `check_invariants.py` (`13/13`), `ruff`, `mypy`, `node --check`, live `/inbox` |
