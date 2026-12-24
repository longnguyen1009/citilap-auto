# 67 — Multi-Zalo Omnichannel, Pancake-like Desk & kế hoạch Phase 9–17

**Ngày cập nhật:** 2026-12-24
**Trạng thái:** Kế hoạch triển khai tiếp theo, kế thừa [65](65-mini-pc-lan-sync-security-backup.md) và [66](66-mini-pc-multi-sale-ai-architecture-and-plan.md)

## 1. Phạm vi và mục tiêu

CitiLap Mini PC là nguồn dữ liệu duy nhất. Theo kiến trúc đích, các phiên Zalo của shop chạy tập trung, mỗi nick có tiến trình, thư mục dữ liệu, cổng API, hàng đợi gửi và trạng thái riêng. CitiLap Desk và Web `/inbox` là thin client. Nhân viên đăng nhập một lần, thấy các kênh được cấp quyền và gửi bằng đúng nick đã nhận hội thoại.

Mục tiêu vận hành theo mô hình Pancake

- Nhiều nick Zalo online cùng lúc.
- Inbox hợp nhất nhưng giữ nguyên `account_id`, `connection_id`, `external_thread_id`.
- Phân công, tiếp quản, typing yield và AI dùng chung trên mọi máy.
- Một nick lỗi không làm dừng nick khác.
- Không gửi nhầm nguồn, gửi trùng hoặc tự retry tác vụ `UNCERTAIN`.
- Customer 360 liên kết đa kênh chỉ bằng định danh đã xác minh.

## 2. Bằng chứng trạng thái đã có

### 2.1 Phases 1–8

Doc 66 ghi nhận Phases 1–8 đã triển khai. Phạm vi gồm cursor/SSE và cache Desk, media vault, RBAC và presence, routing/SLA/night shift, tách `api_only`/`worker_only`, load/restore drill, UI Desk Rust, learning/KPI, Zalo Outbound Relay và điều phối Sale trên Web `/inbox`.

### 2.2 Hướng A và Hướng B

- **Hướng A:** Mini PC live, backup 3-2-1, restore drill, `STOP_ALL`, `QUARANTINED_RESTORE`, `CURSOR_AHEAD_OF_SERVER`, portable Desk release.
- **Hướng B:** Client Relay Rust, lease/complete fencing, xử lý `FAILED` trước network và `UNCERTAIN` sau network, phân công Sale trên Web `/inbox`.

### 2.3 Ranh giới bằng chứng

Offline tests và smoke checks không chứng minh 10–20 nick Zalo thật chạy 72 giờ. Cần live acceptance riêng cho QR, hết phiên, WebSocket, inbound/outbound media, rate limit, RAM, CPU, reconnect và đúng nguồn gửi.

### 2.4 Vì sao người dùng thấy Desk chỉ đăng nhập được một nick?

Cần tách ba thao tác khi nghiệm thu. Lưu phiên A rồi quét QR cho B chứng minh máy giữ được hai phiên. Để B đang mở và nhận thông báo của A chứng minh A còn nghe nền. Chỉ khi Sale trả lời liên tiếp A, B, A từ inbox chung, đối chiếu được cả ba tin ở đúng phía nhận mà không đổi phiên, mới chứng minh mục tiêu đa nick.

| Điểm đối chiếu trước 9.2 | Đã có và nơi kiểm tra | Khoảng trống và cách đánh giá lại |
|---|---|---|
| Phiên trên Desk | [account_manager.rs](../desk/src/account_manager.rs) lưu bản chụp theo UIN. [modals.rs](../desk/src/gui/modals.rs) có Thêm tài khoản bằng QR hoặc số điện thoại. | Một UIN hiện hành vẫn quyết định giao diện native. Mở lại app và đổi A/B/A, kiểm tra avatar, lịch sử và tệp không lẫn. |
| Nhận nền | [background_accounts.rs](../desk/src/background_accounts.rs) mở socket thụ động cho phiên còn hiệu lực, lưu vào kho riêng. | Có thông báo chưa đủ chứng minh Bridge đã nhập tin. So sánh ID từ máy gửi thử, kho native, Bridge và Desk thứ hai. |
| Gửi từ Desk | [citilap_desk.rs](../desk/src/gui/citilap_desk.rs) dùng `native_zalo.user_uin` ở nhiều thao tác. [routes_desk.py](../bridge/app/api/routes_desk.py) kiểm tra luồng và quyền. | Chỉ lịch sử native chưa có liên kết Bridge thì giữ chỉ đọc. Không lấy nick đang mở thay nick của hội thoại. |
| Máy chủ | Doc 66 §3.1 dự kiến daemon và 10 cổng. [ctdozlite.py](../bridge/app/connectors/ctdozlite.py) có `_home(port)`, `api.key`, kiểm tra UIN và dải 20 cổng. Hàm `start` còn truyền `--gui`. | Phải thử lúc không có phiên Windows tương tác. Đếm cổng, tiến trình, phiên đăng nhập và kết nối nhận tin riêng. |
| Phân biệt Relay | Phase 7 có cấp và hoàn tất lượt gửi. Phase 8 đã có [PollZaloOutboundRelay](../desk/src/citilap_bridge.rs) và [ExecuteBridgeRelayedSend](../desk/src/gui/worker.rs). | Nhận định cũ “thiếu phía Rust” đã hết hiệu lực. Thử máy Sale mất mạng sau khi gửi, tab native đang mở và hai thiết bị trùng số cổng. |
| Đồng bộ và giám sát | [worker.py](../bridge/app/core/worker.py) giới hạn một lượt quét mỗi kết nối trong tiến trình. Mẫu kiểm tra nằm trong RAM. [routes_connections.py](../bridge/app/api/routes_connections.py) trước đây đọc pool MCP cả cho ctdozlite. | Khi chạy tách API và worker, hai tiến trình không chia sẻ RAM. Nhãn “Đang bật” chỉ phản ánh cấu hình. Cần thời điểm kiểm tra, trạng thái quá hạn và lý do dễ xử lý. |
| Phân công và AI | Doc 66 §7 ghi nhận token riêng, presence 15 giây, khóa mềm, tiếp quản, SLA, KPI và học từ nháp. Web đã có `/api/chat/{id}/assign-sale`. | Chứng minh phiên bản phân công nhất quán giữa Web và Desk khi hai Sale cùng bấm, AI đang soạn và khách gửi thêm tin. |

### 2.5 Đọc bằng chứng cũ theo đúng phạm vi

| Mốc trong [doc 66 §7](66-mini-pc-multi-sale-ai-architecture-and-plan.md) | Kết quả ghi nhận tại thời điểm đó | Điều cần giữ khi mở rộng |
|---|---|---|
| 1–2 | Cache, ảnh WebP 360px, đồng bộ lại, tài khoản nhân viên và tín hiệu đang gõ | Mất mạng không mất tin. Không hiện ảnh từ cache người dùng trước khi đổi tài khoản. |
| 3–4 | Phân công theo tải, trực đêm tùy chọn, tách API và worker, đọc sự kiện từ DB | Khi Redis gián đoạn vẫn phải đồng bộ bù. Chỉ chọn Sale đủ quyền trên nick đích. |
| 5–6 | Diễn tập 5 Sale với 20 hội thoại, hoàn thiện UI, cấp và thu hồi token | Đây là số nhân viên và hội thoại. Số phiên Zalo chạy thật cần thống kê độc lập. |
| 7–8 | Cache 40 luồng × 80 tin, KPI, vòng lặp Relay, file tạm, Web điều phối, cập nhật gói Desk | Kiểm tra lại gói đã cài trên từng máy, tệp tạm sau lỗi và biên nhận đầu cuối. |
| Hướng A | Doc 66 ghi nhận bản sao 23/12/2026, lịch 03:00, diễn tập PG16 cô lập và phân tách tiến trình | Khi đổi máy phải xác minh cả khóa giải mã, media, phiên nào cần QR và khả năng chặn phát lại. |
| Hướng B | Doc 66 ghi nhận kiểm thử Rust, Python và mở `/inbox` | Thử phân công từ Web đến đúng Desk và gửi từ máy Relay đã xác thực. Không suy diễn từ HTTP 200. |

## 3. Kiến trúc đích

```text
Zalo 01..N ── ctdozlite instances ──┐
Facebook / Fanpage / Pancake ────────┼── citilap-worker ── PostgreSQL
                                     │                   ├─ Redis
Desk/Web clients ─ HTTPS + SSE ─ citilap-api            └─ Media Vault
```

Mỗi Zalo local dùng một cổng trong `17890..17909`, một `home_dir` cô lập và một `ExternalConnection`. Relay trên máy Sale không giữ cổng local trên Mini PC. `connection_id`, `account_id`, UIN và cổng phải được kiểm tra ở mọi đường bind, enable, poll và send.

### 3.1 Quyết định đặt phiên ở đâu

| Phương án | Lợi ích | Chi phí và thời điểm xem lại |
|---|---|---|
| Một tiến trình ctdozlite cho mỗi nick shop trên Mini PC, ưu tiên ban đầu | Tái sử dụng thư mục theo cổng, có thể dừng hoặc phục hồi một nick. Sale đổi ca không làm mất phiên. | Tăng RAM và số tiến trình. Đo mức nền và đỉnh khi tải ảnh, mở lại máy và kết nối đồng loạt ở mốc 2, 5, 10 nick. |
| Nhiều phiên trong một tiến trình Rust | Có thể chia sẻ tài nguyên | Phải tách trạng thái toàn cục, hàng đợi, kho và định tuyến theo UIN. Chỉ đánh giá lại nếu số đo cho thấy giới hạn tài nguyên. |
| Relay trên máy Sale | Giữ phiên cá nhân tại thiết bị được ủy quyền, kết nối ra ngoài bằng HTTPS | Máy Sale nghỉ thì Relay có thể ngừng. Không tự động chuyển qua nick khác hoặc gọi ngược vào IP máy Sale. |
| Zalo OA | Kênh chính thức cho nghiệp vụ phù hợp | Kiểm tra quyền, chính sách và loại tin hỗ trợ riêng. Không dùng OA để thay danh tính Zalo cá nhân. |

### 3.2 Hành trình một tin và các điểm đối soát

1. Khách nhắn nick A. Xác minh UIN chủ phiên, loại hội thoại và ID nguồn. Nếu cùng tin đến qua push, lịch sử và đồng bộ bù, chỉ hiển thị một lần trong đúng luồng. Không dùng nội dung giống nhau làm khóa chống trùng.
2. Bridge lưu tin và sự kiện. Desk nhận SSE, tải trang thiếu, cập nhật chưa đọc và ghi cursor sau khi áp dụng. Nếu đang lọc nick A, chuyển sang B vẫn phải lấy đủ thay đổi của B. Tách mốc đọc của hộp thư và biên nhận đã xem của nền tảng.
3. Sale tiếp nhận. Web và Desk hiện cùng người phụ trách. Nếu người thứ hai tiếp quản, lượt gửi cũ cần kiểm tra lại phiên bản. AI không được tự gửi trong `HUMAN_ACTIVE`.
4. Bridge tra nguồn từ hội thoại, xác minh quyền và khả năng gửi văn bản, ảnh, file, trích dẫn. Với Relay, chỉ thiết bị đúng UIN nhận lượt. Khi gửi lại cùng `client_request_id` và nội dung, trả tác vụ cũ. Đổi nội dung cùng mã phải nhận 409.
5. Phân biệt đã xếp hàng, đang gửi, có biên nhận, lỗi chắc chắn trước gửi và chưa rõ kết quả. Mất kết nối sau khi phát hoặc ảnh thiếu ID biên nhận phải giữ `UNCERTAIN`. Lưu ID tác vụ, ID kênh và bằng chứng đối soát, không gửi lại để thử.

### 3.3 Trải nghiệm vận hành dự kiến

**Chủ shop** mở Quản lý kênh để xem nick, chế độ Mini PC hay Relay, lần kiểm tra, lần đồng bộ đủ, số chưa đọc, lỗi, người được phép xử lý và chính sách AI. Thêm nick bằng QR có thời hạn, xác nhận UIN rồi phân quyền. Làm mới phiên hết hạn chỉ tác động nick đó. Phân biệt tắt nhận, tạm ngưng gửi và đăng xuất trong giao diện tương lai.

**Sale** đăng nhập Desk một lần. Cột kênh có tổng số chưa đọc và số theo nick. Danh sách hội thoại hiển thị nguồn, thời gian chờ, người nhận và nhãn. Ô soạn nhắc “Gửi bằng Zalo Shop 02” ngay khi chuyển khách. Bên phải là thông tin đã xác minh, ghi chú nội bộ, nhu cầu, lịch hẹn và đơn nháp. Ghi chú không được phát ra kênh khách hàng.

| Ví dụ quyền đề xuất | Shop 01 và 02 | Zalo cá nhân A | Bảo hành |
|---|---|---|---|
| Quản trị | Quản lý phiên và cấp quyền | Chỉ trong phạm vi ủy quyền | Quản lý đội kỹ thuật |
| Sale A | Đọc và trả lời | Đọc và trả lời khi có ủy quyền | Chỉ xem nếu được cấp |
| Sale B | Đọc và trả lời | Không hiển thị | Chỉ xem nếu được cấp |
| Kỹ thuật | Mặc định không truy cập | Không truy cập | Nhận và trả lời |

**Ví dụ liên kênh.** Khách hỏi máy trên Fanpage, xin ảnh qua Zalo A rồi hỏi trả góp qua Zalo B. Khi có liên kết xác minh, hiển thị cảnh báo cùng khách và ưu tiên một Sale theo quyền. Gợi ý AI chỉ dùng ngữ cảnh được phép. Nếu chưa xác minh, giữ hồ sơ riêng. Chống trả lời trùng không được làm mất yêu cầu mới của khách ở kênh khác.

## 4. Quy tắc bất biến

1. Hai kết nối local đang bật không được chiếm cùng `api_port`.
2. Cùng UIN phải idempotent, không tạo thêm `Account` hoặc `ExternalConnection`.
3. `relay_mode=true` không tham gia reservation cổng local.
4. Mọi send giữ `AccountLock`, idempotency digest và `UNCERTAIN` guard.
5. Hội thoại không được đổi `account_id` chỉ vì tên hoặc nội dung giống nhau.
6. Mất quyền nhân viên cắt truy cập ngay ở API, SSE, media và cache cục bộ.
7. Restore luôn khởi động bằng `STOP_ALL`; chỉ mở sau khi đối soát task và connector.

## 5. Lộ trình triển khai

### Phase 9 — Connector Registry và nhiều Zalo local

**9.1** Chặn xung đột `api_port` trong Desk auto-bind, bind thủ công và bật lại. Giữ cùng UIN idempotent. Relay được miễn reservation local.
**9.2** Tạo supervisor từng nick, health heartbeat, backoff reconnect và trạng thái `NEEDS_QR`/`ERROR`/`CONNECTED`.
**9.3** Khôi phục tiến trình sau reboot Mini PC và cảnh báo khi một nick mất kết nối.

### Phase 10 — Inbox đúng nguồn

Gộp threads theo cursor nhưng hiển thị badge nick, kênh, UIN đã xác minh. Bảo đảm send luôn dùng `connection_id` của thread. Kiểm tra retention `desk_sync_events` theo thời gian và tải, không chỉ số dòng.

### Phase 11 — RBAC và cache an toàn

Áp quyền theo Sale, nick, thao tác và media. Cache Desk tách theo principal, xóa khi revoke hoặc resync. Không để token Admin trong client.

### Phase 12 — UX Pancake-like

Inbox bốn cột, filter theo nick/kênh/trạng thái, nhãn, ghi chú nội bộ, saved views, bulk assignment và cảnh báo đồng nghiệp đang gõ.

### Phase 13 — Customer 360

Liên kết Facebook, Fanpage, Zalo và đơn hàng bằng phone/ID đã xác minh hoặc thao tác thủ công. Giữ từng hội thoại và nguồn nguyên bản.

### Phase 14 — AI theo nick và chống trả lời trùng

Chính sách AI theo connector. Khi một khách xuất hiện ở nhiều nick, chọn owner duy nhất, chuyển AI khác sang draft và chia sẻ ngữ cảnh được phép.

### Phase 15 — Nghiệp vụ CitiLap trong inbox

Tìm kho, gửi ảnh máy thật/spec-card, báo giá, trả góp, tạo đơn nháp, tra bảo hành. Giá và tồn kho chỉ từ `CatalogAdapter`.

### Phase 16 — Observability và rollout

Dashboard theo nick, connector, Sale, latency, delivery, `UNCERTAIN`, QR expiry, CPU/RAM. Rollout 2 → 5 → 10 → 20 nick với rollback từng nick.

### Phase 17 — Live acceptance

Chạy 72 giờ với 2 nick, sau đó 5 nick. Chỉ mở rộng khi không mất inbound, không sai nguồn, không duplicate outbound và backup/restore drill đạt.

## 6. Phase 9.1 — Đã triển khai trong workspace, chờ thử trên Mini PC

### Phạm vi mã nguồn

- `bridge/app/api/routes_desk.py`
- `bridge/app/api/routes_connections.py`
- `bridge/app/connectors/ctdozlite.py`
- `bridge/app/web/templates/connections.html`
- `bridge/tests/test_phase9_zalo_port_registry.py`

Trang `/connections?tab=zalo` gợi ý cổng đầu tiên chưa được kết nối cục bộ đang bật dùng. Gợi ý dựa trên DB, chưa dò tiến trình ngoài Bridge hoặc phiên còn trên đĩa. Kiểm tra đúng UIN trước khi liên kết. Nút mở Desk ưu tiên cổng đã liên kết cục bộ và bỏ qua Relay. Cổng Relay thuộc máy Sale và có thể trùng số với Mini PC.

Tự liên kết, liên kết thủ công và bật lại cùng kiểm tra trong giao dịch. PostgreSQL dùng `pg_advisory_xact_lock(17890, 17909)` trước khi đọc đăng ký. SQLite mở giao dịch ghi bằng UPDATE không đổi hàng nào. Không tự sửa dữ liệu trùng cũ. Khóa chỉ bảo vệ đường ghi tham gia quy ước này.

**Bằng chứng ngày 23/12/2026.** 60 ca offline đạt trên sáu tệp dưới đây. Còn cảnh báo Starlette TestClient với httpx. Chưa kiểm chứng hai giao dịch PostgreSQL thật, khởi động nền hay gửi nhận Zalo thật.

```powershell
cd bridge
uv run --offline pytest -q tests/test_phase9_zalo_port_registry.py tests/test_ctdozlite.py tests/test_desk_api.py tests/test_phase7_learning_relay_and_kpi.py tests/test_phase8_web_inbox_assign_and_relay.py tests/test_desk_zalo_sync.py
```

### Acceptance

- Hai local connector bật cùng `api_port` trả `409`.
- Relay connector không chặn cổng local.
- Cùng UIN và cùng connection giữ hành vi idempotent.
- Đăng ký cổng khác trong `17890..17909` thành công.
- Test chạy offline, không khởi động Zalo thật.

## 7. Live rollout checklist

1. Backup DB + Media Vault.
2. Bật `STOP_ALL` trong thời gian bind connector đầu tiên.
3. Đăng nhập 2 nick bằng QR, xác minh UIN/display name.
4. Thử nhận tin khi STOP_ALL bật. Sau khi xác minh UIN, quyền và hàng đợi, chỉ mở gửi cho nick thử nghiệm có người nhận được phép. Đối chiếu biên nhận văn bản, ảnh, file và trích dẫn.
5. Rút mạng một nick, xác minh nick khác tiếp tục hoạt động.
6. Khởi động lại Mini PC, xác minh reconnect và `NEEDS_QR`.
7. Chạy 72 giờ, theo dõi RAM/CPU/P95 và duplicate count.
8. Diễn tập restore, quarantine và resync Desk.
9. Chỉ sau đó mở 5, 10 rồi 20 nick.

## 8. Rủi ro và giới hạn

Zalo cá nhân dùng giao thức không chính thức. Thay đổi giao thức, hết phiên, giới hạn tài khoản hoặc QR bắt buộc có thể xảy ra. Local daemon không thay thế live acceptance. Không coi test SQLite, `401`, hoặc build thành công là bằng chứng vận hành Zalo thật.


## 9. Thứ tự bàn giao và điều kiện nghiệm thu

P0 gồm Phase 9–11, cần đạt trước khi mở quyền cho cả đội. P1 gồm Phase 12–16. Đo tải và theo dõi lỗi ngay từ 9.2. Phase 17 là điều kiện mở rộng từng đợt.

| Hạng mục | Phụ thuộc | Kết quả cần chứng minh |
|---|---|---|
| 9.2–9.3 · Quản lý kênh | 9.1 | Hai giao dịch PG16 tranh cổng mới chỉ có một bên thành công. Tách chế độ nền khỏi `--gui`, mỗi UIN có khóa, thư mục, token và tiến trình riêng. Quản trị viên thêm bằng QR ngắn hạn, đổi tên, tạm dừng, xem lỗi, lần đồng bộ cuối và đăng nhập lại. Mất một nick hoặc tắt Desk vẫn nhận được tin trên nick shop khác. |
| 10 · Đồng bộ | 9.2 | Khách nhắn ba nick tạo ba hội thoại. Đối chiếu ID nguồn và biên nhận trên Desk và Web. Rớt mạng 30 giây, phân trang và phát lại đầy đủ, không nhảy cursor khi giao dịch commit ngược thứ tự. |
| 11 · Quyền | 9.1 và 10 | Hai Sale cùng tiếp quản chỉ một người thắng theo phiên bản. Tách quyền xem, gửi, xem SĐT, tải file, giao khách, AI, quản trị và xuất dữ liệu. Kiểm tra cả tìm kiếm, SSE đang mở, cache theo máy chủ và người dùng. Thu hồi quyền khi online, chặn mở cache chưa xác thực khi offline. |
| 12 · Inbox | 10–11 | Bốn vùng gồm kênh, hội thoại, nội dung và hồ sơ. Lọc theo nick, của tôi, chưa nhận, chưa đọc, chờ Sale, quá SLA, AI, lỗi và cần đối soát. Lưu bộ lọc, nhãn khách nóng, hẹn showroom, cọc, thu cũ, bảo hành. Hiện nick gửi ngay cạnh ô soạn. |
| 13 · Customer 360 | 11–12 | Hồ sơ có nhu cầu, ngân sách, báo giá, người chăm sóc, lịch sử và đơn theo quyền. Có thể gỡ liên kết. Trùng tên hay ảnh không đủ để ghép. |
| 14 · AI | 11 và 13 | Nick bán hàng thử nháp trước khi bật tự động, nick kỹ thuật gợi ý, bảo hành tắt tự gửi. Ưu tiên Sale cũ trong 30 ngày nếu đủ quyền và đang trực, chia theo tải và chuyên môn, xoay sau 180 giây. Khi Sale gõ hoặc tiếp quản, kiểm tra lại phiên bản ngay trước gửi, tôn trọng `HUMAN_ACTIVE`. |
| 15 · Admin | 11 và 13 | Xem tồn, ảnh, so sánh, Spec-Card, bảo hành và lịch hẹn. Trả góp qua hàm nghiệp vụ. Tạo đơn nháp có xác nhận và chống trùng, kiểm tra lại `CON_HANG` trước báo giá. |
| 16–17 · Vận hành | 9–15 theo tính năng bật | Đo P50/P95 từ commit đến hiển thị, hàng đợi, tỷ lệ nháp được duyệt, SLA, WON/LOST, RAM và CPU. Bắt đầu 2 nick/2 Desk, tiếp theo 5/5, 10/10, cuối cùng 20/15–20. Mỗi mốc cần nhật ký 72 giờ và đối soát tin thử. 20 là số cổng cấu hình. |

### Đồng bộ và khôi phục

- Doc 65 và mặc định `DESK_SYNC_EVENT_RETENTION` là 5.000 sự kiện. Doc 66 nêu 50.000. Đo tốc độ thực tế nhân số giây của một ca và cộng dự phòng. Ở 5 sự kiện/giây, 5.000 chỉ đủ 16 phút 40 giây, 8 giờ cần 144.000, vượt trần hiện tại 100.000. Đánh giá dung lượng trước khi tăng giới hạn. Lưu cursor sau khi áp dụng dữ liệu, đọc hết `has_more`, tải lại khi `resync_required`.
- Dùng HTTPS và token từng Sale. Giữ API connector trên loopback, tách khóa theo nick, tránh truyền token quản trị cho tiến trình con. Mã hóa bản sao phiên nếu hỗ trợ khôi phục an toàn, giữ khóa riêng và chuẩn bị quét QR lại.
- Khi đổi giữa Mini PC và Relay, dừng cấp lượt gửi cũ, chờ đối soát, khóa thế hệ cũ rồi xác minh UIN trước khi mở nguồn mới. Không tự chuyển nếu mất máy Sale. Mọi lượt gửi kiểm tra `STOP_ALL`, `stop_flag`, `ACTIVE`, quyền, `AccountLock` và phiên bản hội thoại. Thiếu `threadType` giữ `PERSON`.
- Nếu mất tin, sai nick, gửi trùng hoặc lộ quyền, dừng mở rộng, khóa nick bị ảnh hưởng hoặc bật `STOP_ALL` khi chưa rõ phạm vi. Đưa về bản ổn định, giữ lịch sử và đối soát `UNCERTAIN` bằng biên nhận hoặc xác nhận người có quyền. Khi phục hồi DB và media, chạy `post-restore-quarantine --set-stop-all` trước worker theo doc 65 §3.2, xác minh lại từng UIN, thu hồi phiên cũ và đồng bộ lại Desk.

## 10. Phase 9.2a — Giám sát đọc tin và giãn nhịp thử lại theo nick

### Hiện trạng trước thay đổi

`BackgroundWorkerManager` đã quét từng `ExternalConnection` trong thread pool, nhưng health chủ yếu nằm trong `_channel_health` của tiến trình worker. `api_only` và Web không chia sẻ vùng nhớ này. Trang `/connections` vì vậy có thể hiện một connector đang bật dù lần đọc cuối thất bại, cần QR hoặc đang chạy sai UIN. Relay cũng không nên đi vào vòng poll local.

### Thay đổi

- `bridge/app/core/worker.py` lọc `zalo_ctdozlite` có `meta_json.relay_mode=true` khỏi local poll.
- Khi trạng thái đổi hoặc đến lượt quét cách mẫu trước ít nhất 10 giây, worker ghi mẫu vào `ExternalConnection.health_json.local_poll` gồm `state`, `port`, `checked_at`, `duration_ms`, `retry_seconds`.
- `ERROR` dùng backoff lũy thừa 2, 4, 8, 16, 32, 60 giây. Lần thành công đặt lại backoff.
- Health chỉ được ghi nếu connector còn bật, cùng loại, cùng UIN, cùng account và cùng cổng. Đổi binding giữa lúc poll thì bỏ kết quả cũ.
- `bridge/app/connectors/ctdozlite.py` phân biệt `NEEDS_QR`, `WRONG_UIN`, relay chỉ nhận push, và cổng local không hợp lệ.
- `/connections?tab=zalo` hiển thị nhãn kiểm tra theo từng nick, đánh dấu kết quả cũ, và ẩn nút đồng bộ local với Relay.

### Bằng chứng

- `tests/test_phase9_zalo_port_registry.py` mô phỏng hai nick local, một Relay dùng trùng số cổng, `NEEDS_QR`, phục hồi `OK`, retry backoff, nhãn health cũ và sai UIN.
- `tests/test_realtime_omnichannel_sync.py`, `tests/test_desk_zalo_sync.py`, `tests/test_desk_p4_health.py` giữ hành vi worker và đồng bộ trước đó.
- Kết quả gần nhất: `76 passed`, 1 cảnh báo phụ thuộc Starlette TestClient/httpx. `ruff` và `mypy` đạt.

### Giới hạn

Health JSON là snapshot cuối cùng, không thay thế metrics time-series. Một tiến trình ctdozlite chưa được supervisor tự khởi động lại trong lát cắt này. `checked_at` cũ phải hiện rõ, không được suy diễn thành online. Cần kiểm chứng trên PostgreSQL 16 và Mini PC thật, gồm hai poll đồng thời, process exit, hết QR, reconnect và đọc tin thật.

### Tiêu chí nghiệm thu 9.2a

1. Web hiển thị riêng từng nick, trạng thái và thời điểm kiểm tra.
2. Relay không bị poll local.
3. Nick cần QR không chặn nick khác.
4. Sai UIN ghi cảnh báo WRONG_UIN cho kết nối đã cấu hình, không nhập tin hoặc tiến cursor từ nick khác.
5. Lỗi tạm thời retry có backoff, không tạo burst.
6. Nick phục hồi trở về OK và reset backoff.


### Bảng xử lý tại quầy

Nhãn phản ánh kết quả tại lúc tải trang. Tải lại trang sau khi xử lý. `checked_at` là giờ lấy mẫu, còn `last_synced_at` là mốc đồng bộ đầy đủ. Worker không đổi quyền gửi theo màu nhãn.

| Nhãn | Ý nghĩa | Việc cần làm |
|---|---|---|
| Chưa kiểm tra | Chưa có mẫu hợp lệ cho cổng hiện tại | Kiểm tra worker và cổng đã liên kết. |
| Đọc tin thành công | Lượt đọc hoàn tất, có thể không có tin mới | Đối chiếu tin thử từ phía nhận nếu cần xác nhận truyền tin hai chiều. |
| Đồng bộ chưa đủ | Còn dữ liệu cần đọc | Kiểm tra trang tiếp theo và chênh lệch ID. Không đánh dấu đã theo kịp. |
| Cần đăng nhập lại | API của ứng dụng báo chưa đăng nhập | Mở đúng phiên và quét QR lại khi cần. |
| Sai tài khoản trên cổng | UIN đang đăng nhập khác UIN đã đăng ký | Tạm ngưng gửi, xác minh thiết bị, UIN và cổng. Không đổi chủ hội thoại. |
| Lỗi đọc tin / Ngoại tuyến | Lượt đọc lỗi hoặc không thực hiện được | Kiểm tra tiến trình, API và kết nối. Chỉ thử đọc lại. |
| Kết quả kiểm tra đã cũ | Tuổi mẫu vượt thời gian chờ cộng giá trị lớn hơn giữa 30 giây và ba chu kỳ quét, hoặc đồng hồ lệch về tương lai | Kiểm tra đồng hồ, worker và DB trước khi kết luận nick đã thoát. |
| Relay máy Sale | Nguồn nhận là Desk được ủy quyền | Kiểm tra thiết bị và đăng nhập phía Sale. Không dò cổng cùng số trên Mini PC. |

### Nhật ký đối chiếu và phần việc còn lại

Ngày 23/12/2026, chạy lại sáu tệp ở §6 cùng `tests/test_realtime_omnichannel_sync.py` và `tests/test_desk_p4_health.py`. Tổng 76 ca đã bao gồm các ca Phase 9.1. Kiểm tra HTML qua TestClient. Ruff kiểm tra năm tệp Python liên quan, mypy kiểm tra 106 tệp trong app. Chưa đo giao diện trình duyệt, PostgreSQL hoặc Zalo thật.

**Phạm vi 9.2b tại mốc 9.2a.** Xây dựng tiến trình nền có thể kiểm tra chủ phiên, phân biệt treo và mất đăng nhập. Chỉ khởi động lại khi xác nhận tiến trình do Bridge quản lý đã thoát. Chặn khởi động kép, giới hạn số lần phục hồi và cảnh báo người vận hành. Không tự quét QR, đổi nick hoặc phát lại đơn gửi. Kết quả ở §12.

Mỗi đợt thử ghi thêm một dòng, không thay bằng chứng cũ. Dùng mã thử thay tên, số điện thoại, nội dung khách hoặc khóa phiên.

| Ngày, bản chạy, môi trường | Số nick / Desk, thời lượng | Tin kỳ vọng / nhận đủ / trùng / sai nguồn | P95, RAM đỉnh, lỗi | Bằng chứng, quyết định |
|---|---|---|---|---|
| Chưa chạy trên Mini PC | 2 / 2, mục tiêu 72 giờ | Chưa đo | Chưa đo | Chờ 9.2b và 9.3, chưa tăng tải |

## 11. Phân công từ 9.2b

Astra 6.3 Medium chia việc theo bảng dưới đây. Mỗi đợt có một Gemini Neon Medium triển khai và chạy kiểm thử. Sau khi mã ổn định, một phiên Neon Medium riêng kiểm tra thay đổi và chạy lại kiểm thử độc lập. Nếu còn lỗi, trả đúng phần việc cho người triển khai rồi kiểm tra lại trên bản đã sửa. Ghi riêng bằng chứng offline, PostgreSQL 16 và Mini PC.

| Đợt | Phần việc của Neon triển khai | Ca bắt buộc để Neon độc lập kiểm tra |
|---|---|---|
| 9.2b · Quản lý tiến trình | Từ trang Quản lý kênh, quản trị viên chọn một phiên local đã liên kết. Worker kiểm tra lại kết nối, tài khoản, UIN, cổng, thư mục và ứng dụng trước khi mở. Desk giữ khóa thư mục suốt vòng đời và nhận tin nền vào đúng kho REST đọc. | Hai worker cùng xin mở, cả khi chưa có cổng lắng nghe. Cùng cổng ở Relay, ứng dụng ngoài Bridge, phiên bị treo, QR hết hạn, sai UIN, đổi liên kết và dừng quản lý. Chỉ mở lại tiến trình con đã xác nhận thoát, tối đa 3 lần trong 5 phút. Kiểm tra tài khoản B tiếp tục hoạt động và hàng gửi không đổi. |
| 9.3 · Khôi phục | Ghi lựa chọn tự phục hồi theo đúng liên kết. Khi worker khởi động, kiểm tra máy, phiên khởi động, quyền, khóa, tiến trình cũ và thời gian chờ. Hiện cảnh báo từng nick, hướng dẫn xử lý và thời điểm phục hồi. | Phân biệt worker khởi động lại trong cùng phiên Windows, máy reboot và dữ liệu phục hồi từ backup. Không lấy PID hoặc lỗi HTTP làm bằng chứng tiến trình đã thoát. Thử tranh cổng bằng hai giao dịch PG16 cô lập. Không tự mở gửi hay bỏ cách ly. |
| 10 · Nguồn và đồng bộ | Đối chiếu `desk_sync.py`, Desk API, Web Inbox và hai client. Giữ nhãn nguồn và định tuyến theo hội thoại, lưu cursor sau khi áp dụng đủ trang, đo thời gian còn có thể phát lại từ dữ liệu thực. | Ba nick cùng ID luồng ngoài, ba lần gửi A/B/A với mã riêng từng lượt. Mô phỏng mất mạng 30 giây, commit ngược thứ tự, rollback, lọc A rồi B, hết retention và khôi phục DB. Đối chiếu ID từng tin và biên nhận. |
| 11 · Phân quyền | Đối chiếu quyền xem, gửi, xem thông tin liên hệ, tải tệp, giao khách, AI, quản trị và xuất dữ liệu. Ràng buộc cache theo máy chủ và người đăng nhập. Kiểm tra phiên bản khi tiếp quản. | Hai Sale tranh tiếp quản, chỉ một người thắng. Thu hồi trong lúc đang mở SSE, tìm kiếm hoặc tải media. Chuyển Sale hoặc máy chủ không thấy dữ liệu cũ. Không mở cache khi chưa xác thực. |

### Hợp đồng chạy nền 9.2b

- Bridge truyền `--api-only --api-port <cổng> --data-dir <thư mục riêng>` cho bản Desk hỗ trợ chế độ quản lý. Truyền khóa API riêng và UIN kỳ vọng qua `CTDOZLITE_API_TOKEN` và `CTDOZLITE_MANAGED_UIN`. Không truyền token quản trị hoặc thông tin DB.
- `GET /api/v1/status` trên loopback cần xác thực. Với phiên do Bridge quản lý, đọc `managed_state` gồm `STARTING`, `CONNECTED`, `NEEDS_QR`, `WRONG_UIN`, `ERROR`. Chỉ xác nhận kết nối khi đúng UIN và luồng nhận tin hoạt động. Mẫu cũ hoặc thiếu trạng thái cần kiểm tra lại.
- Tách trạng thái tiến trình, trạng thái đăng nhập và kết quả lần đọc cuối. Không dùng bất kỳ nhãn nào để cấp quyền gửi. Giữ nguyên cách mở GUI thủ công và Relay của Sale.

Sau 11, thực hiện 12–16 theo phụ thuộc ở §9. Đợt thử thật 17 theo §7 cần tài khoản và người nhận thử được phép. Không dùng kết quả mô phỏng thay nhật ký 72 giờ.

## 12. Nhật ký triển khai và kiểm tra độc lập

### 9.2b · Đạt kiểm thử offline ngày 24/12/2026

Tại `/connections?tab=zalo`, quản trị viên bật hoặc tắt quản lý nền cho từng nick local đã liên kết. Biểu mẫu gửi `action=enable|disable` tới `POST /api/connections/zalo/{conn_id}/managed` kèm CSRF. Dùng bản Desk đã build có hỗ trợ §11. Nếu cổng đang dùng, sai UIN hoặc cần QR, xử lý đúng phiên trước khi bật lại. Không mở GUI và tiến trình nền đồng thời trên cùng thư mục.

Bridge lưu lựa chọn trong `meta_json.managed_supervisor`, ghi trạng thái tiến trình vào `health_json.supervisor` bên cạnh `local_poll`. Nếu dò cổng quá hạn hoặc thiếu quyền, giữ trạng thái lỗi và không khởi chạy. Chỉ kết quả từ chối kết nối xác nhận cổng trống. Nhân viên vẫn xử lý được nick khác.

Hai lượt kiểm tra đầu phát hiện lỗi tranh khóa GUI, khóa Windows giữa các phiên, hủy quản lý trong lúc tạo tiến trình, ánh xạ QR, liên kết cũ sau đổi cổng và lỗi dò cổng. Neon độc lập kiểm tra lại cả sáu ca trên bản đã sửa (`ctx_ef08a38a938c`). Bridge chạy tám tệp §10 và `tests/test_phase9_2b_zalo_supervisor.py`, đạt 86 ca, đã gồm 10 ca mới. Ruff và mypy đạt. Desk đạt 6 ca `managed_headless` và 48 ca hồi quy, `cargo check --locked --offline --bins` và hai bộ kiểm tra quy tắc đều đạt. Chưa chạy phiên Zalo thật hay khởi động lại Mini PC.

### 9.3 · Đạt kiểm thử offline và tranh cổng trên PostgreSQL 16

Tại Quản lý kênh, bật tự phục hồi riêng cho từng nick đang được quản lý. Sau reboot, cần dịch vụ Bridge worker hoạt động, đúng máy, đúng phiên đã xác minh trong 24 giờ, khóa API còn hợp lệ và cổng trống. Mỗi nick tự khởi động cách nhau 5 giây. Khi khởi động lại riêng worker trong cùng phiên Windows, không tự nhận quyền quản lý tiến trình cũ. Nếu thiếu bằng chứng, kiểm tra cảnh báo của nick và xác minh lại thủ công.

Tắt tự phục hồi để ngăn lần mở tự động sau reboot. Tắt giám sát nền để gỡ quyền quản lý. `STOP_ALL` chặn mở tự động và gửi. Sau phục hồi DB, chạy cách ly ở §9 trước khi mở worker. Dù không có tác vụ tồn, vẫn cần cấp lại quyền quản lý. Không tự đăng nhập lại hoặc phát lại tin.

Neon độc lập (`ctx_d1a6c5b77dd3`) xác nhận 88 ca offline trên chín tệp, Ruff và mypy đạt. Bốn lỗi đã sửa gồm mở trùng khi chưa có cổng lắng nghe, chấp nhận trạng thái tốt quá cũ sau lỗi, ẩn cảnh báo cách ly và đặt lại số lần thử khi tắt/bật. `tests/test_postgres_concurrency.py::test_pg_zalo_local_port_registry_race` đạt trên PostgreSQL 16.16 tạm, không bỏ qua ca này. Chưa kiểm tra đổi phiên khởi động Windows trên Mini PC thật.

### 10 · Đúng nguồn gửi và đồng bộ sau khi mất kết nối

Desk và Web giữ nguồn của hội thoại. Nếu Web đang đổi hội thoại hoặc tải thông tin nguồn lỗi, nhãn cũ phải biến mất và nút gửi phải chờ xác minh. Không gọi kênh gửi nếu thiếu kết nối, thiếu trạng thái hoặc sai tài khoản. Desk áp dụng trang phát lại SSE đầu tiên trước khi tiếp tục qua `/sync`. Khi kết nối đứt giữa trang, lấy tiếp từ mốc đã áp dụng.

Bản kiểm tra độc lập sau khi sửa năm lỗi (`ctx_9d0c32d512f6`) đạt 256 ca Bridge và 21 ca Desk. Ba ca PostgreSQL 16.16 đạt, gồm tranh cổng, hai giao dịch hoàn tất ngược thứ tự và khoảng trống do rollback. Kiểm thử trình soạn tin dùng Node mô phỏng DOM. Chưa xác nhận truyền tin trên tài khoản thật.

### 11 · Phân quyền và cache theo người dùng

Quản trị viên cấu hình riêng quyền xem, gửi, xem số điện thoại, tệp đính kèm, giao khách, AI, quản trị và xuất dữ liệu. Sale cũ chưa có chính sách riêng vẫn giữ cách hiểu danh sách tài khoản trống như trước. Với chính sách giới hạn tường minh, danh sách trống chặn truy cập. Cần rà lại nhóm Sale cũ trước khi cấp quyền cho cả đội.

Khi hai người cùng tiếp quản, chỉ một phiên bản được chấp nhận. Nếu Sale mất quyền trong lúc chờ gửi, kiểm tra lại trước khi chuyển sang `SENDING`, kể cả khi dùng Relay. Cache Desk tách theo máy chủ, người dùng và quyền. Sau đổi quyền, bỏ kết quả đang tải của phiên cũ.

Neon độc lập (`ctx_e55096f006ea`) xác nhận bảy lỗi đã sửa. Bridge đạt 95 ca, bỏ qua một ca migration PostgreSQL khi chạy SQLite. Desk đạt 24 ca và kiểm tra quy tắc. PostgreSQL 16.16 đạt ba ca đồng thời. Chưa đo thời gian đánh thức SSE giữa các tiến trình khi thiếu Redis.

### 12 · Inbox bốn vùng và ghi chú riêng

Trên Web và Desk, chọn nick hoặc kênh, lọc hàng chờ và lưu bộ lọc. Phân công hàng loạt cần xác nhận. Mỗi hội thoại kiểm tra phiên bản và ghi nhật ký khi giao thành công. Các dòng xung đột giữ lựa chọn để người giao xử lý. Ghi chú nội bộ có nháp và thao tác lưu riêng. Khi chưa rõ kết quả gửi, đối chiếu trên kênh gốc trước khi thao tác tiếp.

Neon độc lập (`ctx_2de1bec1121d`) xác nhận cả năm lỗi đã sửa. Chromium với dữ liệu mô phỏng ở 360, 390, 1024 và 1440 px không tràn ngang hoặc báo lỗi trang. Chuyển chế độ, đổi A/B/A, tải lại và nhấn Enter không đưa ghi chú vào yêu cầu trả lời khách. Kiểm tra nâng cấp từ DB Phase 11 không mất dữ liệu thử. Chưa kiểm tra gõ trực tiếp trong cửa sổ Desk trên máy Sale.

### 13 · Hồ sơ khách hàng liên kênh

Chỉ gộp thông tin trong phạm vi các liên kết `VERIFIED` mà người xem có quyền ở mỗi bước. Tên, ảnh hoặc phần đuôi số điện thoại giống nhau chưa đủ để gộp. Bài đăng theo số điện thoại cần đúng số đã xác minh ở hai đầu liên kết. Gỡ liên kết sẽ loại thông tin liên quan khỏi hồ sơ và tư vấn, kể cả lúc phản hồi cũ về muộn. Giữ nguyên hội thoại gốc và định tuyến gửi.

Neon độc lập (`ctx_fa72b001a0d7`) xác nhận 54 ca Bridge, 10 ca Desk và hai tình huống Chromium với dữ liệu thử. Không lộ số gốc trong các ca bị hạn chế quyền. Chưa xác nhận trực tiếp trên tài khoản Zalo hoặc Facebook.

### 14 · AI theo nick và bàn giao giữa các Sale

Đặt chính sách tại `/brain?tab=sales`. Nick bán hàng thử ở chế độ nháp. Hỗ trợ kỹ thuật chỉ gợi ý, bảo hành không tự gửi. Với khách đã xác minh liên kết, ưu tiên một Sale đủ quyền trong 30 ngày, tiếp theo xét chuyên môn và tải. Xét chuyển khi chờ quá 180 giây. Hai tin có cùng nội dung nhưng khác ID nguồn vẫn là hai sự kiện.

Neon độc lập (`ctx_0d415c688023`) chạy 78 ca offline, biểu mẫu trên Chromium và năm ca PostgreSQL 16.16 tạm trong WSL cho các mốc 9.3, 10, 11 và 14. Cùng Sale gửi hai tin liên tiếp vẫn được phép. Chuyển người phụ trách rồi trả lại không hồi sinh quyền gửi của tác vụ cũ. Không dùng AI hoặc người nhận thật.

### 15 · Nghiệp vụ CitiLap ngay trong inbox

Từ bảng kho ngay trong khung chat trên cả Web Inbox và Rust Desk, Sale tìm máy `CON_HANG` theo `CatalogAdapter`, xem cấu hình, pin, bảo hành, ảnh thật đã kiểm tra HTTPS, gửi Spec-Card có kiểm tra giá/phiên bản tại thời điểm gửi (`409 QUOTE_CHANGED`), so sánh hai máy, tính trả góp qua hàm nghiệp vụ (`copilot.py`, chỉ chèn vào ô soạn thảo), tạo/sửa/xác nhận tường minh/hủy đơn nháp cục bộ (`LOCAL_ONLY_NO_CONNECTOR`, không kết nối đơn ngoài), tra bảo hành đã xác minh và đặt lịch hẹn nội bộ không gửi khách. Khi giá hoặc tồn kho đổi, người dùng phải xác nhận lại giá mới từ kho trước khi gửi hoặc chốt nháp.

Lượt kiểm tra độc lập đầu tiên (`ctx_b6581fbcf9b8`) phát hiện hai lỗi chặn: Rust Desk không giải phóng khóa `sales_mutation_in_flight` (`draft_create:*`/`appt_create:*`) sau lần tạo đầu tiên và Web Inbox không xóa ngay DOM ngữ cảnh bán hàng của hội thoại cũ khi chuyển hội thoại mà `/sales-context` chậm hoặc lỗi. Sau khi sửa và bổ sung ca hồi quy, Neon độc lập (`ctx_e1174ad082de`) xác nhận PASS với 0 lỗi chặn: Bridge đạt 53 ca offline (bỏ qua 1 ca migration PG trên SQLite), Ruff, mypy (108 tệp) và `node --check` đều đạt; PostgreSQL 16.16 tạm đạt 1/1 ca đồng thời xác nhận đơn nháp + idempotency; Rust Desk đạt 14 ca `cargo test`, `cargo check --bins` và 13/13 quy tắc `check_invariants.py`. Chưa kiểm chứng trên kênh Zalo/Facebook thật, Google Sheet sống hoặc cửa sổ Desk tương tác.

### 16 · Giám sát vận hành và rollout từng mốc (`2 → 5 → 10 → 20` nick)

Tại `/system`, bổ sung bảng điều khiển giám sát vận hành và rollout dựa trên `observability_rollout.py` (dùng bảng `DeskSyncBase` mới, giữ nguyên baseline migrations `0001`/`0002`): hiển thị CPU/RAM máy chủ và tiến trình, độ trễ P50/P95 từ commit đến hiển thị, tỷ lệ biên nhận gửi, độ sâu hàng đợi, số tác vụ `UNCERTAIN`, trạng thái/cảnh báo hết hạn QR theo từng nick/connector, và hiệu suất theo từng Sale (hội thoại đang chăm, quá SLA, WON/LOST, tỷ lệ duyệt nháp AI). Endpoint `/api/desk/v1/observability/summary` giới hạn nghiêm theo `allowed_account_ids` của Sale, ẩn thông tin máy chủ và dữ liệu tài khoản ngoài phạm vi.

Lộ trình mở rộng `STAGE_2 → STAGE_5 → STAGE_10 → STAGE_20` đóng mặc định (fail-closed): chỉ cho tiến từng bậc khi `STOP_ALL` tắt, không có tác vụ `UNCERTAIN`/`QUARANTINED_RESTORE`, không có nick đang bật ở trạng thái `NEEDS_QR`/`WRONG_UIN`/`ERROR`, số nick không vượt trần mốc hiện tại và đã có nhật ký soak `>= 72` giờ được xác nhận thủ công (`verified=true`, `duplicate_msgs=0`, `wrong_source_msgs=0`, `received_msgs >= expected_msgs`) ghi sau thời điểm chuyển mốc. Rollback từng nick cô lập riêng kết nối đích, tắt `managed_supervisor` và `reboot_auto_recovery`, dừng tiến trình con đang sở hữu, giữ nguyên lịch sử và tác vụ `UNCERTAIN`, không ảnh hưởng nick khác; mở lại nick kiểm tra lại `STOP_ALL`, `UNCERTAIN`, trần mốc và khóa chống trùng cổng Zalo cục bộ (`409 ZALO_PORT_CONFLICT`).

Lượt kiểm tra độc lập đầu tiên (`ctx_07c9d289dbb8`) phát hiện ba lỗi chặn: `restore_connection` chưa khóa registry/kiểm tra trùng cổng `api_port` Zalo cục bộ, biểu mẫu soak trên `/system` mặc định `verified=True` khi bỏ tích, và cổng soak 72 giờ có thể bị lách bằng nhật ký mốc tương lai, nhật ký cũ trước rollback hoặc số thực `inf`/`nan`. Sau khi sửa và bổ sung ca hồi quy, Neon độc lập (`ctx_f4274d6c9026`) xác nhận PASS với 0 lỗi chặn: đạt 57 ca offline (bỏ qua 1 ca migration PG trên SQLite), gồm kiểm tra giao diện Chromium `1440/1024/390 px` và rollback từng nick, Ruff, mypy (109 tệp) và `node --check` đều đạt. Chưa kiểm chứng soak 72 giờ thật, PostgreSQL 16 đồng thời cho bảng rollout hoặc tải CPU/RAM trên Mini PC — các hạng mục này thuộc **Phase 17 (Live acceptance)** theo §7.
