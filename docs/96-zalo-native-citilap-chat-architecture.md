# 96 — Từ Zalo Native đến hộp thư CitiLap nhiều nhân viên

**Quyết định ngày 29/12/2026 · Đã thống nhất kiến trúc và kế hoạch.** Phạm vi gồm Mini PC, Desk, Web Inbox, Bridge và kết nối Zalo. Việc chấp thuận kiến trúc chưa cấp phép mở thử kênh thật hoặc triển khai.

| Nội dung | Quyết định |
|---|---|
| Nơi đăng nhập Zalo | Dịch vụ Rust giữ phiên riêng cho từng tài khoản trên Mini PC. Nhân viên đăng nhập CitiLap trên Desk hoặc Web. |
| Nguồn dữ liệu cho nhân viên | Bridge cung cấp hội thoại, trạng thái, quyền và lịch sử từ PostgreSQL cùng kho tệp tập trung. |
| Trải nghiệm | Zalo Native làm mẫu cho thao tác chat. Pancake làm mẫu cho phối hợp bán hàng. Một giao diện Inbox cho mọi máy. |
| Đường gửi | Bridge xác thực và ghi lệnh. Mỗi tài khoản chỉ có một đường thực thi tại một thời điểm. |
| Ưu tiên | Hoàn tất kiểm tra P0.4 và các mốc P0.5–P0.8 trước khi mở rộng vận hành. Giữ các chức năng P1.1 đã tích hợp. |

Đọc cùng [kiến trúc 86](86-unified-inbox-zalo-pancake.md), [chuyển đổi 87](87-unified-inbox-rollout.md), [ma trận 88](88-unified-inbox-parity.md), [nghiệm thu 94](94-p04e-acceptance.md) và [PostgreSQL 95](95-p04-postgres.md). Tài liệu này bổ sung các mốc P0.5–P0.8 và P1.3. Giữ mã ca A, F, Z và B để đối chiếu với các đợt kiểm tra trước.

## 1. Hai mô hình giống và khác nhau ở đâu?

Trong tài liệu này, “Native” là ứng dụng Rust mã nguồn mở [ctdozlite](https://github.com/ctdoteam1110/ctdozlite). Phân tích dựa trên mã trong repo, không suy diễn kiến trúc nội bộ của nhà cung cấp Zalo.

Native giải quyết tốt bài toán một ứng dụng đăng nhập nhiều tài khoản, nhận tin nhanh, đọc lịch sử và xử lý ảnh. CitiLap giữ cách giao tiếp với Zalo và các quy tắc trình bày đó. Bài toán bổ sung là nhiều nhân viên cùng sử dụng một tài khoản, có thể có quyền khác nhau và cùng xem một hội thoại trên nhiều máy.

Ví dụ, hai Sale cùng xem một nhóm. Người thứ nhất mở ảnh và đọc tới tin 120. Người thứ hai chỉ được xem văn bản và đang đọc tin 95. Cả hai phải thấy đúng thứ tự tin trong phạm vi quyền của mình. Máy thứ hai không được nhận URL ảnh hoặc bị kéo xuống tin 120. Nếu hai người cùng nhận xử lý khách, Bridge quyết định ai nhận thành công và báo kết quả cho cả hai.

### Luồng Native

```mermaid
flowchart TB
    GUI["GUI Rust / egui"] -->|WorkerCmd qua mpsc| RT["Tokio · tác vụ nền"]
    RT -->|GuiEvent và yêu cầu vẽ lại| GUI
    RT <--> WS["WebSocket và HTTP dự phòng"]
    RT <--> SY["Đồng bộ lịch sử V2 / V1"]
    WS <--> Z["Zalo"]
    SY <--> Z
    RT <--> J["JSON tóm tắt hội thoại"]
    RT <--> S[("SQLite WAL theo UIN")]
    RT <--> M["Tệp gốc, thumbnail và cache RAM"]
    RT <--> V["Kho phiên theo tài khoản"]
```

GUI gửi lệnh qua kênh nội bộ. Runtime dùng chung có thể chạy nhiều tác vụ. WebSocket nhận sự kiện mới, HTTP hỗ trợ lấy dữ liệu thiếu và đồng bộ lịch sử có đường V2 cùng V1 dự phòng khi phù hợp. TUI, API/MCP, tác vụ tự động và cuộc gọi là các khả năng khác của Native. Chúng không mặc nhiên được cấp cho Sale.

[KIEN_TRUC_HE_THONG.md](../desk/docs/KIEN_TRUC_HE_THONG.md) mô tả bản 0.1.7. Khi cập nhật cần xem mã phiên bản thực tế. Ở 0.2.1, `desk/src/store.rs` đặt `SCHEMA_VERSION = 10` thay cho mốc 8 trong tài liệu cũ. GUI khởi tạo `ResourceLru` với ngân sách 64 MiB trong `src/gui.rs`. Đây là giới hạn cache texture đó, không phải tổng RAM ứng dụng. Không dùng số đo RAM trên máy khác làm cam kết cho Mini PC.

| Mặt so sánh | Native | CitiLap đích |
|---|---|---|
| Phiên | UIN và thế hệ phiên trong ứng dụng | UIN do connector giữ, phiên nhân viên và quyền do Bridge quản lý |
| Xử lý nền | Tokio, WebSocket, HTTP, lịch sử | Giữ Rust cho giao thức, Bridge điều phối lệnh, phân quyền và đồng bộ nhiều máy |
| Cập nhật UI | Sự kiện trong tiến trình | API HTTPS + SSE, đọc lại dữ liệu khi thiếu sự kiện |
| Lịch sử | SQLite riêng mỗi nick, JSON tóm tắt | PostgreSQL tập trung, cache cục bộ có thể dựng lại |
| Ảnh và tệp | Tệp và texture tại máy đăng nhập | Kho chung, kiểm tra quyền từng lần truy cập, cache theo người dùng |
| Chống trùng | ID máy chủ và ID phía client | Thêm tài khoản, hội thoại, kênh, khóa lệnh và phiên thực thi |
| Gửi | Worker trực tiếp theo phiên | Bridge kiểm tra quyền, hàng đợi, khóa tài khoản, biên nhận và đối soát |
| Nghiệp vụ | Thao tác chat theo tài khoản | Đa kênh, phân công, ghi chú, CRM, báo giá, đơn hàng, AI có kiểm soát |

## 2. Mốc mã đã đối chiếu

| Thành phần | Bằng chứng | Giới hạn |
|---|---|---|
| Bridge [#7](https://github.com/longnguyen1009/citilap-auto/pull/7), [#8](https://github.com/longnguyen1009/citilap-auto/pull/8) | Kiểm tra tin trích dẫn khi xếp hàng, chuyển tiếp văn bản có xem trước và xác nhận | Bổ sung kiểm tra sau xếp hàng trong [102](102-p11-chat-actions.md). Chưa suy ra khả năng chuyển tệp hay trích dẫn qua mọi connector. |
| Bridge [#9](https://github.com/longnguyen1009/citilap-auto/pull/9), [#10](https://github.com/longnguyen1009/citilap-auto/pull/10) | Cảm xúc qua relay và menu đúng tin bằng chuột phải hoặc bàn phím trên Web tại `9118009` | Chưa xác nhận hành vi trên thiết bị thật hoặc mọi giao diện Rust. |
| Desk [#2](https://github.com/longnguyen1009/ctdozlite/pull/2) | Host quảng bá `reaction_v1`, gửi đúng ID và trả xác nhận riêng | Yêu cầu Bridge tương thích, không biến cảm xúc thành tin chữ. |
| Nâng cấp Desk | Nền CitiLap `e6c7626`, upstream [v0.2.1](https://github.com/ctdoteam1110/ctdozlite/releases/tag/v0.2.1) tại `bc03f6f`, đầu nhánh upstream `f64b180` | Kiểm tra gitlink của từng bản phát hành. Mã mới không tự cập nhật binary đang vận hành. |

Các điểm tra cứu dưới đây tính theo mốc trên. Ưu tiên tên hàm khi dòng thay đổi.

- `desk/src/gui/worker.rs` có `spawn_session_worker` và `WorkerCmd::ExecuteBridgeRelayedSend`. `desk/src/gui/citilap_desk.rs` vẫn có `tick_background_relay`. Cần chứng minh đường chạy nền độc lập khi tắt hẳn ứng dụng, kể cả khi không còn biểu tượng khay.
- `desk/src/gui/messages/photo_album.rs` và `desk/src/gui/citilap_desk.rs` cùng dùng `photo_album_layout`. Web cần bộ dữ liệu đối chiếu cùng thứ tự, tỷ lệ và cách xử lý ảnh thiếu, không thể suy ra tương đương từ việc Rust dùng chung module.
- `bridge/app/api/routes_desk.py` và `routes_ops.py` dùng `fetch_message_history` và `forward_zalo_text`. Phải đối chiếu riêng cách phân trang, lọc quyền, mốc đọc và cập nhật biên nhận ở từng API.
- `bridge/app/core/zalo_reactions.py`, `connector_contract.py`, `engine.py` và `desk/src/citilap_bridge.rs` nối quyền, lệnh và biên nhận. Trạng thái xếp hàng chỉ xác nhận Bridge đã nhận yêu cầu.
- `bridge/app/connectors/ctdozlite_supervisor.py` có `ZaloProcessSupervisor`. Sự tồn tại của supervisor chưa chứng minh tự khôi phục sau mất điện hoặc hai máy cùng hoạt động.

**Rủi ro chuyển đổi.** Ba nơi còn xử lý một phần giao diện là Native, Desk Rust và Web. Nếu Host lấy tên nhóm từ RAM còn Sale lấy từ DB, cùng nhóm có thể hiện hai tên. Nếu gom ảnh sau khi phân trang, một album có thể vỡ thành hai. Nếu đóng cửa sổ làm ngừng nhận lệnh, hệ thống phụ thuộc vào người đang mở Desk. Các mốc P0 bên dưới kiểm tra từng rủi ro này.

## 3. Kiến trúc đích và ranh giới trách nhiệm

```mermaid
flowchart TB
    A["Desk tại Mini PC"] --> UI
    B["Desk tại máy Sale"] --> UI
    W["Trình duyệt"] --> UI
    UI["Inbox dùng chung"] <-->|HTTPS và SSE| API
    subgraph PC["Mini PC · CitiLap Server"]
        API["Bridge API · phiên, quyền, CRM"]
        DB[("PostgreSQL · lịch sử, lệnh, mốc đọc, sự kiện")]
        FS[("Kho tệp và thumbnail")]
        J["Worker · điều phối và đối soát"]
        R["Connector Zalo Rust · phiên theo UIN"]
        K["Connector các kênh khác"]
        API <--> DB
        API <--> FS
        API <--> J
        J <--> DB
        R <-->|Sự kiện, lệnh và biên nhận| API
        J <-->|Đường gửi theo cấu hình| R
        J <--> K
    end
    R <--> Z["Zalo"]
    K <--> F["Messenger và các kênh được hỗ trợ"]
    API <--> C["CitiLap Admin và CatalogAdapter"]
```

Hai kết nối giữa Rust và Bridge biểu diễn giao tiếp logic. Khi dùng relay, connector chủ động lấy lệnh đã được cấp quyền. Khi dùng worker trực tiếp, relay không được lấy cùng tác vụ. Chọn đường gửi theo tài khoản và khả năng thực tế của connector.

1. **Connector Rust** giữ phiên, nhận sự kiện, giải mã, đồng bộ lịch sử, lấy metadata nhóm, xử lý tệp và gửi thao tác ra kênh. Dùng danh tính dịch vụ. Chỉ công bố chức năng đang hỗ trợ và báo khi mất phiên.
2. **Bridge** kiểm tra người dùng, tài khoản, kênh, hội thoại, quyền xem số điện thoại, quyền tải tệp và quyền gửi. Cùng người dùng trên Mini PC, Sale và Web phải có cùng phạm vi. Vị trí máy không cấp thêm quyền.
3. **PostgreSQL và kho tệp** lưu bản dùng chung. Sale không truy cập trực tiếp DB, thư mục media hoặc cổng điều khiển connector. Không sao chép cookie hay hồ sơ Zalo tới máy Sale.
4. **Inbox** dùng chung danh sách, khung chat, tìm kiếm, menu, ô nhập, trạng thái gửi và CRM. Ưu tiên WebView2 trong vỏ Windows sau khi vượt thử nghiệm thiết bị. Desk xử lý thông báo, clipboard, file và thiết bị qua giao diện giới hạn. Trong giai đoạn chuyển đổi, giữ Desk Rust hiện có trên cùng API.
5. **Nghiệp vụ** dùng phân công, bàn giao, danh mục, đơn hàng và AI hiện có. Giá, cấu hình và tồn kho do CatalogAdapter cung cấp. AI không tự tính trả góp, không giành hội thoại đang ở `HUMAN_ACTIVE`. CitiLap Admin xác nhận đơn và giữ serial.

### 3.1. Nhận tin và kết nối lại

1. Rust xác định tài khoản, loại hội thoại, ID đích, ID tin, người gửi và thời điểm. Khi thiếu `threadType`, giữ mặc định `PERSON`. Không tự suy ra nhóm từ tên hoặc nội dung.
2. Bridge kiểm tra nguồn và lưu tin cùng metadata. Khử trùng theo phạm vi kênh, tài khoản và hội thoại. Dùng ID máy chủ và ID client đúng vai trò. Không dùng nội dung giống nhau hoặc thời gian gần nhau để gộp tin.
3. Sau khi giao dịch thành công và đã trả kết nối DB, phát sự kiện đến phiên còn quyền. Mỗi máy lấy phần thay đổi, giữ vị trí cuộn và bản nháp. Đọc kết quả tìm kiếm hoặc xem trước chuyển tiếp không làm đổi mốc đọc.
4. Khi mất SSE, dùng mốc đồng bộ gần nhất để lấy phần thiếu. Nếu mốc không còn hợp lệ, tải lại phạm vi được phép. Bỏ phản hồi cũ khi đổi người dùng, tài khoản, hội thoại hoặc phiên. Sự kiện cũ không được phục hồi tin đã thu hồi hay tự xóa.
5. Đối chiếu lịch sử theo từng trang và toàn bộ ID. Phân biệt thiếu do quyền, do nguồn chưa đồng bộ và do lỗi phân trang. Khi chưa có tổng thành viên đáng tin cậy, hiển thị “Chưa đồng bộ số thành viên”.

### 3.2. Gửi tin, trích dẫn, chuyển tiếp và cảm xúc

```mermaid
sequenceDiagram
    participant S as Sale
    participant B as Bridge
    participant D as DB
    participant R as Rust
    participant Z as Zalo
    S->>B: Thao tác, ID hội thoại, mã yêu cầu
    B->>B: Kiểm tra phiên, quyền, nguồn, đích và phiên bản
    B->>D: Tạo một tác vụ hoặc trả tác vụ đã có
    B-->>S: Đã xếp hàng
    R->>B: Xin lệnh theo tài khoản và khả năng
    B->>B: Kiểm tra lại quyền, STOP_ALL và khóa tài khoản
    B-->>R: Lệnh có thời hạn và phiên bản khóa
    R->>Z: Thực thi một lần
    alt Có xác nhận hợp lệ
        Z-->>R: Biên nhận theo loại thao tác
        R->>B: Hoàn thành với đúng phiên bản khóa
    else Có thể đã gửi nhưng thiếu xác nhận
        R->>B: UNCERTAIN
    end
    B->>D: Lưu trạng thái
    B-->>S: Cập nhật và đối soát qua API / SSE
```

- Trước khi gửi, kiểm tra `STOP_ALL`, `Account.stop_flag`, trạng thái `ACTIVE`, người được giao và phiên bản ngữ cảnh. Giữ `AccountLock` và thế hệ khóa cho thao tác. Từ chối biên nhận của lease cũ.
- Phân biệt xếp hàng, đang gửi, thành công, bị chặn, thất bại và chưa rõ kết quả. Khi đã vào `SENDING` rồi mất phản hồi, chuyển `UNCERTAIN`. Không gửi lại tự động, kể cả khi khởi động lại máy.
- Trích dẫn cần tin nguồn còn hiệu lực, đúng tài khoản và hội thoại, đúng loại được hỗ trợ. Không lặng lẽ bỏ trích dẫn để gửi tin thường. Bổ sung kiểm tra trước khi thực thi cho ca nguồn bị thu hồi trong lúc chờ.
- Chuyển tiếp văn bản cần quyền đọc nguồn, gửi đích và xác nhận người nhận, nick gửi, nội dung đã lọc theo quyền. Phiếu xác nhận hiện có hạn 120 giây. Khi đích hoặc nội dung thay đổi phải xem lại. Gửi lại cùng mã do mất phản hồi chỉ được trả về kết quả đã ghi.
- Cảm xúc cần đúng cặp ID của tin và xác nhận riêng của connector. Thử thả, đổi, bỏ, nhận sự kiện lặp và từ chối lease cũ. Không tạo tin chữ, không dựng ID biên nhận và không cộng hai lần khi nhận lại sự kiện.
- Với tài khoản chưa hỗ trợ thao tác, giao diện giải thích giới hạn. Không tạo đường gửi đặc biệt cho quản trị hoặc chuyển sang tab khác để bỏ qua kiểm tra.

## 4. Lưu trữ và hiệu năng

| Lớp | Native giữ lại | CitiLap cần bổ sung |
|---|---|---|
| Danh sách | JSON tóm tắt theo UIN, ghi tuần tự | Danh sách có phân trang và lọc theo quyền, mốc đồng bộ, tổng chưa đọc và tên nhóm thật tách biệt bí danh CRM |
| Lịch sử | SQLite WAL làm bộ đệm cho connector và khôi phục | PostgreSQL lưu tin dùng chung, nguồn, người gửi, trích dẫn, cảm xúc, mốc đọc, lệnh, biên nhận và thông tin thu hồi |
| Media | Kích thước ảnh, tỷ lệ, thumbnail, đọc tệp và quản lý dung lượng | Kho Mini PC có định danh tệp và kiểm soát quyền, tái sử dụng dữ liệu đã tải, chính sách dọn cache |
| Bộ nhớ hiển thị | LRU, giới hạn giải mã và số tác vụ song song | Chỉ tải phần nhìn thấy, ưu tiên thumbnail, hủy yêu cầu cũ và tách cache theo máy chủ, người dùng, tài khoản |

**Ví dụ album 10 ảnh.** Connector nhận các bản ghi có ID nguồn, UID người gửi, ID album, vị trí và kích thước nếu có. Mini PC lưu media một lần khi có thể, Bridge ghi metadata và gửi sự kiện. Máy Sale tải thumbnail theo quyền, chỉ lấy ảnh lớn khi mở. Khi album cắt qua hai trang, nối theo ID và vị trí đã xác minh. Không dùng tên hiển thị để gộp ảnh nhóm thiếu UID. Khi quyền bị thu hồi, đóng trình xem và chặn thao tác sao chép hoặc tải tiếp. Không hứa thu hồi được bản người dùng đã lưu ra ngoài ứng dụng.

**Điều cần đo trước khi tối ưu.** Đo thời gian mở hội thoại, tải thêm lịch sử và nhận sự kiện ở p50/p95, số ID thiếu hoặc trùng, lượng dữ liệu tải lại, tuổi tác vụ chờ, tải CPU, RAM, dung lượng cache và thời gian phục hồi. Ghi rõ số nick, số Sale, cấu hình máy, kích thước lịch sử và trạng thái cache. Chốt ngưỡng sau khi đo baseline cùng bộ dữ liệu. Không dùng thời gian build hoặc test giả lập làm cam kết tốc độ vận hành.

## 5. Tái sử dụng mã Native

| Ưu tiên | Mã trong `desk/src/` | Cách sử dụng |
|---|---|---|
| P0 | `chat.rs`, `history_sync.rs`, `store.rs` | Giữ bộ phân tích tin, quy tắc ID, lịch sử, thu hồi và khôi phục trong Rust. |
| P0 | `background_accounts.rs`, `session_vault.rs`, `single_instance.rs` | Tách phiên theo UIN, giữ khóa độc quyền và phục hồi dịch vụ nền. |
| P0 | `citilap_bridge.rs`, `zalo_push_queue.rs`, `api_mcp.rs` | Chuẩn hóa gói đẩy, lệnh và biên nhận. Không mở cổng điều khiển cho Sale. |
| P0 | `photo_album_layout.rs`, `media_resources.rs`, `storage_manager.rs` | Dùng lại logic Rust khả dụng. Chuyển quy tắc bố cục và bộ dữ liệu mẫu sang kiểm thử Web. |
| P1 | `gui/messages.rs`, `gui/attachments.rs`, `gui/workspace.rs` | Lấy hành vi cuộn, menu, quote, dán ảnh, kéo thả và chuyển hội thoại làm chuẩn. |
| P1 | `gui/reactions_dialog.rs`, `gui/stickers.rs`, `gui/poll_card.rs` | Đối chiếu thao tác và trạng thái theo khả năng connector. |
| P2 | `call.rs` và tích hợp thiết bị | Kiểm chứng đường âm thanh, hình ảnh và quyền trên đúng máy nhân viên. |

Mã egui không chạy trực tiếp trong DOM. Ưu tiên một nguồn dữ liệu và quy tắc nghiệp vụ tại Bridge. Với hành vi hiển thị khác nền tảng, dùng cùng dữ liệu mẫu, ảnh đối chiếu cùng kích thước và cùng tiêu chí tương tác.

## 6. Lộ trình triển khai đã thống nhất

Các mốc là trình tự ưu tiên, chưa gắn ngày phát hành. Mỗi mốc phải có mã nguồn, kiểm thử ngoại tuyến, review độc lập và bằng chứng thiết bị nếu tiêu chí yêu cầu. Tách kết quả đã merge khỏi nghiệm thu vận hành.

| Mốc | Việc cần bàn giao | Điều kiện qua mốc |
|---|---|---|
| P0.4 còn lại | Hoàn tất lịch sử, nhóm, album, phân quyền và thử vỏ Desk | Đối chiếu các ca A01–A16 liên quan và F01–F09 theo tài liệu 88. Ghi rõ ca chưa thử, không tự đánh dấu đạt. |
| **P0.5 · Dịch vụ độc lập** | Tách vòng đời connector, supervisor và relay khỏi cửa sổ. Một chủ phiên cho từng UIN. Kiểm tra khởi động, dừng, mất mạng, mất Bridge và phục hồi. | F09. Đóng hẳn Desk vẫn nhận sự kiện. Sau khởi động lại không có phiên thứ hai, mất tin hoặc phát lại lệnh đã gửi. |
| **P0.6 · Dữ liệu Native → Bridge** | Chuẩn hóa ID kênh, nhóm, người gửi, avatar, tổng thành viên, trích dẫn, thu hồi và album. Bổ sung dữ liệu lịch sử theo từng tài khoản, có chế độ chỉ thống kê trước khi ghi. | F01–F05. Nhóm tổng 25, trang tải 5 vẫn hiện 25. Giữ bí danh CRM khi đổi tên nguồn. Chạy lại không sinh trùng, không ghép khác UID. |
| **P0.7 · Kho tệp và cache** | Kho Mini PC, thumbnail, tải tiếp, giới hạn cache, thu hồi quyền, kiểm tra dung lượng, sao lưu và phục hồi. | F06. Hai Sale khác quyền nhìn đúng dữ liệu. Thu hồi trong lúc mở ảnh chặn xem và tải tiếp. Cache mất có thể dựng lại. |
| **P0.8 · Đối chiếu đầu cuối** | So Native, Bridge DB, API, Desk và Web bằng cùng bộ dữ liệu. Kiểm tra nhiều trang, mất kết nối, nhận lại sự kiện và hai Sale thao tác đồng thời. | F01–F09. Không còn sai khác chưa giải thích về ID, thứ tự, người gửi, nội dung, quote, ảnh, mốc đọc và biên nhận. |
| **P1.1 · Chat** | Z01–Z09. Menu, phím tắt, cảm xúc, chuyển tiếp, sao chép, tệp, ghim, lưu cá nhân, ẩn, xóa, thu hồi, mention, sticker, media và nhóm. | Kiểm tra đúng tin được chọn, đúng kênh, đúng quyền. Phân biệt thao tác cục bộ với thay đổi trên kênh. Kiểm tra trích dẫn bị thu hồi sau xếp hàng và thao tác qua Desktop. |
| **P1.2 · Bán hàng** | B01–B08. Đa kênh, bộ lọc, phân công, SLA, ghi chú, mẫu nhanh, bàn giao AI, CRM, kho, báo giá, đặt hàng, giữ serial, vận chuyển, lịch hẹn, KPI. | F08, F10. Một người nhận khách, không gửi ghi chú ra ngoài, không phản hồi AI sau tiếp quản, không giữ trùng serial. |
| **P1.3 · Tải và độ ổn định** | Chạy nhiều nick và nhiều Sale, đo tải PostgreSQL, SSE, RAM, thời gian mở hội thoại và khả năng phục hồi. | So với baseline đã thống nhất. Thử mất kết nối, tải lịch sử và gửi đồng thời. Không kẹt pool, lẫn tài khoản hoặc tạo lệnh trùng. |
| **P2 · Khả năng nâng cao** | Tự động hóa AI theo mức được phép, dịch, nhắc hẹn, quản trị nhóm, thoại, video và tích hợp thiết bị. | Xác minh riêng khả năng kênh, quyền và thiết bị. Cuộc gọi phải thử hai đầu trên máy Sale, có phương án dừng an toàn. |

### Gói đầu tiên của P0.5

1. Lập bảng từng tài khoản thử với chủ phiên, chế độ connector, đường lấy lệnh, đường nhận sự kiện và nơi giữ khóa. Xác nhận không thể đồng thời bật hai đường gửi.
2. Dùng connector giả để kiểm tra khi không mở GUI, khi thoát hoàn toàn GUI và khi nối lại Bridge. Tiêm lỗi trước gửi, sau gửi và trước khi lưu biên nhận. Đếm số lần thực thi thực tế.
3. Bổ sung trạng thái vận hành cho quản trị gồm kết nối, thời điểm nhận sự kiện cuối, độ trễ, lệnh chưa rõ kết quả và lý do ngừng. Không ghi token hoặc nội dung riêng tư vào log.
4. Sau kiểm thử và review độc lập, thử với Mini PC, hai máy Sale và tài khoản thử được phép. Chưa chuyển người dùng thật khi thiếu bằng chứng này.

## 7. Nghiệm thu và vận hành an toàn

### Ma trận kiểm tra

| Môi trường | Bằng chứng cần lưu |
|---|---|
| Offline | SHA Bridge, SHA Desk, gitlink, phiên bản công cụ, kết quả pytest, Node, Rust, quy tắc repo, số đạt, lỗi, bỏ qua và nguyên nhân. Kiểm tra PostgreSQL trên DB thử cô lập. |
| Giao diện | Ảnh đã ẩn dữ liệu tại cùng kích thước trên Web và Desk. DPI 100/125/150%, IME tiếng Việt, Enter khi ghép dấu, clipboard, kéo thả, Esc, Shift+F10, cuộn và đổi nick. |
| Dữ liệu | Xuất ID đã ẩn danh theo trang và theo phạm vi quyền. Kiểm tra album 4/5/9 ảnh, đến sai thứ tự và phát lại, hai người trùng tên, tìm kiếm có dấu và không dấu, trích dẫn và thu hồi. |
| Mini PC và LAN | Ghi thời điểm ngắt mạng, đóng GUI, khởi động lại, số phiên, độ trễ hồi phục, mốc đọc của hai Sale, số lần gọi connector và biên nhận. |
| Kênh thử | Chỉ dùng tài khoản và người nhận thử được phép. Ghi ID lệnh đã che, số lần gửi và trạng thái xác nhận thật. Không sử dụng khách hàng để nghiệm thu. |

Không dùng kiểm tra source thay cho kết quả test, không dùng test API thay cho biên nhận kênh. So sánh theo quyền của cùng người dùng. Khi khác quyền, ghi rõ phần phải ẩn trên cả API, SSE, giao diện và cache.

### Nâng cấp và quay lui

- Ghi SHA hai repo và gitlink, binary, cấu hình đường gửi và phiên bản DB trước đổi. Sao lưu nhất quán PostgreSQL, kho tệp và SQLite theo tài khoản, kể cả dữ liệu WAL chưa gộp. Bảo vệ khóa phiên tách khỏi bản sao dữ liệu. Thử khôi phục trên bản cô lập.
- Dừng nhận lệnh mới khi chuyển chủ phiên, chờ lệnh đang chạy hoặc đưa vào đối soát. Duy trì STOP_ALL theo trạng thái vận hành. Không tái sử dụng phiên thật để thử nghiệm.
- Chuyển theo tài khoản thử. Nếu có lẫn dữ liệu, sai người nhận, hai chủ phiên, mất tin hoặc gửi trùng, ngừng mở rộng và khóa đường gửi liên quan. Lưu bằng chứng, đối soát lệnh chưa rõ kết quả trước khi mở lại.
- Khi quay lui, dùng cặp Bridge và Desk tương thích. Không mở SQLite đã nâng schema bằng binary cũ nếu chưa xác minh tương thích. Phục hồi bản sao phù hợp và đối chiếu phần phát sinh sau sao lưu. Không khôi phục hàng đợi cũ rồi gửi hàng loạt.
- Nếu WebView2 chưa vượt bài thử, tiếp tục dùng Desk hiện hành với Bridge và sửa các ca còn thiếu. Không cấp cho Sale quyền truy cập trực tiếp phiên Zalo để xử lý sự cố.

### Mẫu ghi kết quả cho mỗi mốc

| Mốc / ca | Bridge / Desk | Môi trường và quyền | Kỳ vọng | Quan sát và bằng chứng | Kết luận / việc còn lại |
|---|---|---|---|---|---|
| P0.5 / F09 | fdbb5c2 + thay đổi cục bộ / fbe7929e | Host thật, một tài khoản, chưa có hai Sale | Một chủ phiên, đóng Desk vẫn nhận tin, không gửi lại | [Biên bản 99 và thống kê trước ghi](99-f09-host-native-audit.md) | Đạt một phần. Chưa mở ghi bù hoặc triển khai. |
| P0.7 / F06 | 7b13165 / fbe7929 + thay đổi cục bộ | Hai Sale giả, Chrome, Desk và HTTP loopback | Thu hồi quyền, tải tiếp và dựng lại cache | [Biên bản 100](100-p07-media-cache.md) | Chờ hai máy Sale qua LAN và phục hồi PostgreSQL cô lập. |
| P0.8 / F01–F09 | 7473835 / 80fff43 + thay đổi cục bộ | SQLite, PostgreSQL 16 cô lập, HTTP giả lập, Desk Rust, Chrome | 150 tin qua 5 trang, mất kết nối và phát lại | [Biên bản 101](101-p08-history-parity.md) | Chờ nghiệm thu Host, GUI Desk và hai máy Sale thật. |
| P1.1 / Z01–Z09 | 7473835 / 80fff43 + thay đổi cục bộ | Bridge, Chrome, Desk và PostgreSQL tạm | Kiểm tra trích dẫn sau xếp hàng và thao tác đúng tin | [Biên bản 102](102-p11-chat-actions.md) | Chưa nghiệm thu đủ chức năng kênh và thiết bị thật. |
| P1.2 / B01–B08 | 7473835 / 80fff43 + thay đổi cục bộ | Bridge, Desk và PostgreSQL tạm | F08 tiếp quản khi AI đang soạn, F10 tranh serial và đổi giá | [Biên bản 103](103-p12-sales.md) | Đơn và giữ máy cục bộ. Chưa nghiệm thu CitiLap Admin và hai máy Sale thật. |
| P1.3 / Tải và phục hồi | 7473835 + thay đổi cục bộ | Bridge và PostgreSQL 16 tạm | Một và ba Sale giả lập, đọc lịch sử, nối lại SSE và xác nhận đồng thời | [Biên bản 104](104-p13-load.md) | Chưa chốt ngưỡng vận hành hoặc đo LAN và thiết bị thật. |
| P2 / D01 và D02 đợt 1 | 7473835 / 80fff43 + thay đổi cục bộ | Chrome giả lập thiết bị, Desk, SQLite và PostgreSQL tạm | Kiểm tra thiết bị cục bộ, quyền gọi, nhắc hẹn và in phiếu | [Biên bản 105](105-p2-devices-appointments.md) | Chưa xác minh cuộc gọi hai đầu, máy in và các thao tác kênh còn lại. |

Tài liệu mô tả thiết kế và tiêu chí hoàn thành. Việc merge mã chỉ cập nhật nguồn. Trạng thái mở thử và triển khai vẫn chờ nghiệm thu riêng.
