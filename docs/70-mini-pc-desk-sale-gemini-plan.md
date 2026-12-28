# 70 — Kế hoạch triển khai Mini PC trung tâm và Desk Sale

**Bàn giao cho Gemini · 26/12/2026 · Trạng thái kế hoạch, chưa nghiệm thu triển khai đa máy**

## 1. Quyết định sản phẩm

Chủ shop vận hành CitiLap Auto và Desk Host trên Mini PC. Mỗi Sale mở Desk Client trên máy cá nhân, nhập địa chỉ máy chủ một lần và đăng nhập bằng tài khoản nhân viên. Sale thấy các hộp thư được cấp quyền và trả lời bằng đúng tài khoản Zalo đã nhận tin. Trước mắt máy Sale không đăng nhập Zalo, không quét QR và không giữ thông tin đăng nhập Zalo của công ty. Pancake là tham chiếu về cách làm việc chung và bố cục.

**Đồng bộ hai chiều** có hai luồng. Máy Sale gửi yêu cầu thao tác cho Bridge. Bridge kiểm tra quyền, lưu kết quả và phát thay đổi cho mọi máy liên quan. Chỉ Host giao tiếp với Zalo. Máy Sale không ghi trực tiếp PostgreSQL, không chia sẻ tệp SQLite, không gửi ngang máy khác và không tự chuyển sang gửi bằng Zalo cá nhân khi mất kết nối.

Phạm vi thử thật đầu tiên là Long Citilap trên cổng 17890 và nhóm CitiGroup. Giữ nguyên phiên Long. Cổng 17891 dành cho Quyết theo ánh xạ trước đây, phải xác minh lại định danh trước khi sử dụng. Chưa mở thử thật với Quyết hoặc khách khác. Dùng tài khoản giả lập để kiểm tra cách ly ngay từ đầu.

### Đọc trước khi sửa

- Đọc `AGENTS.md` tại gốc và `desk/AGENTS.md` khi sửa Rust. Repo Desk có Git riêng. Kiểm tra cả hai cây làm việc, giữ nguyên thay đổi có sẵn, không tự commit, push hay nâng cấp hàng loạt.
- Đọc [63 — Unified Chat](63-unified-chat-roadmap.md), [64 — Canary](64-omnichat-live-canary-checklist.md), [65 — LAN và sao lưu](65-mini-pc-lan-sync-security-backup.md), [66 — Mini PC và đa Sale](66-mini-pc-multi-sale-ai-architecture-and-plan.md), [67 — Phase 9–17](67-multi-zalo-omnichannel-pancake-architecture-and-plan.md), [68 — Nghiệm thu](68-citilap-auto-phase17-roadmap.md) và [69 — Bằng chứng CitiGroup](69-zalo-inbox-desk-parity.md).
- P0.1 đến P3.7 dưới đây là mã gói cho đợt này. Giữ nguyên đánh số của các tài liệu trước. P3 ở đây gộp gửi đa kênh, trợ lý Sale và máy trạm tập trung. Khi lập báo cáo ghi cả mã gói và tên chức năng.
- Việc đầu tiên là đối chiếu bản đang chạy, bản đã build và source. Không viết lại tính năng đã có. Với phần đã hoàn thiện, giao bằng chứng kiểm thử thay cho thay đổi code.

## 2. Mốc bàn giao và phần còn thiếu

Mốc Git khi viết kế hoạch là Bridge `09c8d4d`, Desk `5a25b6b`. Cả hai có thay đổi chưa commit. Chỉ checkout hai mã này sẽ thiếu công việc đang có. Trước khi giao máy khác phải chuyển cả phần diff và các tệp nguồn/test mới được phép, loại trừ DB, dữ liệu cá nhân, token, thư mục tài khoản và file phiên.

| Phạm vi | Ước tính trong trao đổi | Đã có | Chưa thể kết luận hoàn thành |
| --- | --- | --- | --- |
| P0 | 90% | Bổ sung mã tin phía client, sửa tên người gửi, đối soát lịch sử, hàng đợi nhập bền vững, tách cập nhật hồ sơ khỏi khóa nhập tin | Nạp đúng phiên bản, kiểm tra lại chờ khóa, hai tên người gửi cũ, một trích dẫn thiếu đích |
| P1 | 75% | Trích dẫn, nhóm media, trạng thái sửa/thu hồi/ghim/cảm xúc khi nguồn có dữ liệu, giữ vị trí cuộn, đánh dấu đọc | Xác minh sự kiện thật từng loại, quyền media và đồng bộ nhiều máy |
| P2 | 70% | Bố cục web gọn, tag, thanh ghim, ghi chú, CRM 360 và liên kết Admin tùy chọn | Đối chiếu Desk thật, thao tác Sale theo quyền và nghiệp vụ Admin xuyên hệ thống |
| P3 | 55% | Phiên theo người dùng, phân quyền, stream SSE, phát lại, cache Desk, presence, phân công và trạng thái gửi | Chế độ Client không cần Zalo, kiểm thử mất mạng, thu hồi quyền, vận hành nhiều máy và tải dài hạn |

Tỷ lệ chỉ mô tả tiến độ ước lượng của lần trao đổi. Sau mốc này dùng các ca nghiệm thu ở mục 7 để đánh giá.

### Bằng chứng và giới hạn

- Đã nhập bù 26 rồi 31 tin lịch sử. Mẫu Zalo native 229/229 mã có trong Bridge. Bridge có 253 tin, 24 bản ghi còn lại cũ hơn cửa sổ Zalo trả về. Không xóa 24 bản ghi và không nhập bù lại 57 tin theo số lượng cố định.
- Hai API phân trang khớp 253/253 mã, thứ tự, nội dung và trường trích dẫn. Tên người gửi khớp 251/253. Hai tin đi cũ hiện “CitiLap” trên Desk và “Zalo Long Citilap” trên web. Trong 40 phản hồi, 39 tìm thấy tin gốc. Một phản hồi còn đoạn xem trước trong dữ liệu native. Hai tin của Vương Phan lúc 09:20 và 09:21 đã trỏ đúng tin của Thắng lúc 09:15 và 09:20 trên API.
- Có giao dịch khác chờ khóa PostgreSQL tới 94 giây khi đồng bộ. Đây là một nguyên nhân có thể làm Desk báo không đẩy được tin lên Bridge. Chưa ghép được mọi cảnh báo cũ với một yêu cầu HTTP cụ thể.
- Đã có các lượt kiểm thử riêng đạt 75 ca Bridge, 84 ca Rust, 13 quy tắc Rust, 21 ca JS, 4 ca bố cục/liên kết, 8 ca CRM và quyền. Có ca trùng nhau giữa các bộ. Đây không phải kết quả toàn repo hay kết quả của source sau cùng.
- Bản `desk/target/release/citilap-desk.exe` đã build. Tại lần kiểm tra trước, tiến trình đang dùng `ctdozlite.exe` cũ. Bridge chạy với `reload=False`. Lần khởi động lại bằng lệnh dừng tiến trình bị chặn. Không tự tắt tiến trình của shop, không giả định bản mới đã được nạp.
- Hai phiên Gemini cuối dừng vì HTTP 429. Có thay đổi dở dang liên quan `reply_to_preview` và `preview_only`. Soát cả phần đọc, ghi, nhập trùng, quyền và test trước khi triển khai. Chưa xác nhận đã sửa hai tên cũ. Không đổi model âm thầm nếu hết hạn mức.

## 3. Kiến trúc đích

```mermaid
flowchart TB
  Z[Zalo Long và các nick được duyệt]
  subgraph PC[Mini PC]
    H[Desk Host và phiên Zalo tách theo nick]
    B[Bridge API và xác thực]
    D[(PostgreSQL)]
    E[Nhật ký sự kiện và SSE]
    W[Worker gửi theo tài khoản]
    M[Kho media và worker ảnh]
    A[Worker AI và hồ sơ]
    R[Đối soát lịch sử]
  end
  Z <--> H
  H -->|Tin đến và biên nhận| B
  B <--> D
  D --> E
  D --> W
  W --> H
  H --> R
  R --> B
  B <--> M
  A <--> B
  S[Desk Sale và web Inbox] -->|Lệnh có xác thực| B
  E -->|Thay đổi theo quyền| S
  B -->|Lịch sử và tệp được phép| S
```

| Đối tượng | Nguồn quyết định | Máy Sale được giữ |
| --- | --- | --- |
| Phiên Zalo, ánh xạ nick, định danh thật | Host xác minh UIN với Bridge và hồ sơ cổng | Tên hiển thị và quyền của tài khoản được cấp |
| Nội dung tin, lịch sử, trạng thái gửi và biên nhận | PostgreSQL sau đối soát với nhà cung cấp | Bản cache có phạm vi và trạng thái chờ riêng |
| Phân công, quyền, trạng thái đã xử lý và mốc đọc | Bridge theo giao dịch và phiên bản | Trạng thái gần nhất được phép xem |
| Ảnh, video, tệp | Kho riêng trên Mini PC và metadata trong DB | Thumbnail và tệp đã mở theo quyền, có hạn mức |
| Nháp chưa gửi | Máy Sale, tách theo nhân viên và hội thoại | Lưu an toàn nếu có tính năng lưu nháp, không tự gửi |
| Giá, cấu hình, tình trạng còn hàng | CatalogAdapter và nguồn nghiệp vụ đã duyệt | Kết quả có nguồn và thời điểm cập nhật |

PostgreSQL giữ dữ liệu bền vững và nhật ký phát lại. Tận dụng SSE hiện có. Redis có thể phân phối tín hiệu giữa tiến trình, cache hoặc giữ presence có thời hạn. Redis mất kết nối không được làm mất lịch sử hoặc tạo hai lần gửi. Ưu tiên tách trách nhiệm trong mã, chỉ tách tiến trình khi có kiểm thử chống chạy hai worker cho cùng tác vụ.

### Hai chế độ trong một codebase

| Thao tác | Desk Host | Desk Client |
| --- | --- | --- |
| Đăng nhập QR, khôi phục phiên, đọc native DB và mở API Zalo cục bộ | Có theo từng hồ sơ | Tắt ngay từ khởi động |
| Nhập sự kiện, đồng bộ bù và nhận biên nhận Zalo | Có | Không |
| Duyệt hội thoại, soạn, gửi, đọc, ghi chú, gắn tag | Qua Bridge | Qua Bridge theo quyền |
| Truy cập kho máy và AI | Qua Bridge | Qua Bridge theo quyền |
| Quản lý nick và nhân viên | Chỉ chủ shop hoặc quyền quản trị tương ứng | Không cấp mặc định |
| Mất kết nối Bridge | Lưu tin đến trong hàng đợi đúng nick | Báo offline, giữ nháp, giới hạn cache, dừng gửi |

Đề xuất cấu hình rõ `host` và `client`. Đây là tên đề xuất, phải kiểm tra cấu hình hiện có trước khi thêm. Bản cài máy Sale mặc định Client. Giữ tương thích hồ sơ Host hiện hữu. Không tự coi máy có URL localhost, token quản trị hoặc một phiên Zalo cũ là Host. Quyền Host phải được Bridge kiểm tra phía server.

## 4. Hợp đồng đồng bộ bắt buộc

### 4.1. Đường đi của một tin đến

1. Host xác minh phiên đúng UIN, nhận sự kiện và lưu hàng đợi theo máy chủ, tài khoản, hội thoại và mã tin. Lưu tham chiếu đến native DB khi có thể. Bảo vệ dữ liệu còn lại bằng cơ chế lưu bí mật của hệ điều hành.
2. Host đẩy lô có giới hạn đến `POST /api/desk/v1/zalo/events`. Bridge kiểm tra danh tính Host, quyền nhập, tài khoản đang bật, đúng kết nối và loại hội thoại. Thiếu `threadType` mặc định PERSON, không suy đoán nhóm từ nội dung.
3. Chuẩn hóa dữ liệu trước khi lấy khóa. Trong một giao dịch ngắn, kiểm tra lại ánh xạ, chống trùng, lưu tin hoặc bổ sung metadata, cập nhật trạng thái đọc phù hợp, ghi sự kiện bền vững. Khóa theo phạm vi cần thiết, không gọi Zalo, AI, tải ảnh hay chờ HTTP trong giao dịch.
4. Commit thành công rồi mới xác nhận cho Host và phát sự kiện. Kiểm tra thời điểm HTTP thực sự trả về. Gọi callback nội bộ hoặc nhả khóa sớm chưa chứng minh Desk nhận ACK sớm. Nếu cập nhật hồ sơ còn chặn phản hồi, chuyển sang worker sau commit.
5. Host chỉ xóa các mục đã được xác nhận lưu hoặc trùng hợp lệ. Kiểm tra hợp đồng HTTP hiện có trước khi coi toàn bộ lô 2xx là thành công. Nếu một phần bị từ chối, phản hồi phải đủ để giữ lại phần chưa xác nhận. Thử lại có giới hạn, giãn thời gian và thêm độ lệch ngẫu nhiên cho lỗi tạm thời. 401/403 dừng đẩy, giữ hàng đợi, ghi mã lỗi trước khi hủy phiên. Tách mục sai định dạng khỏi lô. Không bỏ tin âm thầm khi đầy.
6. Desk và web cập nhật đúng bong bóng cùng dòng hội thoại. Ảnh tải sau có sự kiện bổ sung. Nếu một client bỏ lỡ sự kiện, đọc lại từ nhật ký. Làm mới danh sách đầy đủ chỉ khi cần phục hồi.

### 4.2. Danh tính và dữ liệu tin nhắn

- `Message.id` là khóa giao diện. Kiểm tra ràng buộc duy nhất hiện có theo kênh, tài khoản, `external_msg_id`. Không đổi khóa DB hoặc gộp hai hội thoại khi chưa chứng minh và có migration. Với mã trùng nhưng chủ sở hữu khác, cách ly và ghi lý do.
- Giữ `cli_msg_id` và các bí danh đã xác minh trong phạm vi nguồn, tài khoản, hội thoại. Tra trích dẫn lần lượt theo ID Bridge, mã máy chủ, bí danh duy nhất. Tìm được cả khi cha nằm ngoài trang hiện tại. Nhiều kết quả thì để chưa xác định, không lấy tin gần nhất.
- Tin nhóm cần tên thành viên, mã người gửi, nguồn gửi, thời gian nhà cung cấp và định danh của người thao tác nếu là Sale. Phân biệt người gửi trên Zalo và nhân viên thao tác nội bộ. Không lấy tên nhóm làm thành viên. Chỉ gộp bong bóng, album khi đủ định danh cùng người.
- `reply_to` đã giải được cần ID, mã ngoài, tên, nội dung rút gọn, loại và trạng thái thu hồi. Hỗ trợ client cũ nhận mã đơn. Thiếu đích nhưng nguồn có trích đoạn thì chỉ hiện đoạn an toàn, không dựng ID hoặc cho nhảy sai. Tin đã sửa ưu tiên bản mới, tin thu hồi phải xóa mọi bản xem trước liên quan.
- Sự kiện realtime và REST dùng chung quy tắc hiển thị, lọc quyền và múi giờ. Phân biệt trường vắng mặt với `false`, `null` hoặc danh sách rỗng khi bỏ ghim, xóa cảm xúc hay thu hồi. Gói cũ đến trễ không được khôi phục nội dung đã thu hồi.
- Tin lịch sử không kích hoạt AI, gửi ra ngoài, tăng chưa đọc hoặc đẩy tin cũ lên đầu. Không dùng thời điểm nhập thay cho thời điểm gốc bị thiếu. Không xóa lịch sử Bridge chỉ vì Host không còn giữ tin đó.

### 4.3. Gửi từ Sale qua trung tâm

1. Sale bấm gửi một lần. Client tạo `client_request_id` ổn định, hiển thị bong bóng chờ và giữ nội dung nháp. Gắn ID hội thoại, tham chiếu trả lời, ID media và phiên bản liên quan. Không cho client tự chọn một nick khác để gửi thay.
2. Bridge suy ra Sale từ phiên, xác thực quyền với tài khoản và hành động. Kiểm tra người phụ trách, phiên bản ngữ cảnh, tin cuối, trạng thái tiếp quản, khả năng gửi của kênh, STOP_ALL, stop_flag và ACTIVE.
3. Ghi yêu cầu duy nhất kèm dấu nhận diện nội dung. Cùng khóa và cùng nội dung trả kết quả cũ. Cùng khóa nhưng nội dung khác phải báo xung đột. Khi thay đổi người phụ trách hoặc tin cuối, báo ai đã xử lý, giữ nháp và yêu cầu xem lại.
4. Worker trung tâm lấy AccountLock với fencing generation, kiểm tra lại điều kiện ngay trước gửi. Chỉ một transport thực hiện gửi. Liên kết biên nhận và tin tự phản chiếu vào cùng bản ghi. Hiển thị `queued → sending → sent`, hoặc `failed / blocked / uncertain` theo kết quả thật.
5. Client mất phản hồi gọi tra cứu yêu cầu cũ. Khi đã SENDING mà timeout hoặc crash, chuyển UNCERTAIN, đối soát bằng biên nhận và lịch sử. Không gửi lại tự động. Phân biệt hoàn toàn với thử lại chuyển tin đến từ Host sang Bridge.
6. Mọi Sale có quyền thấy cùng trạng thái và người thao tác nội bộ. Không đưa tên nhân viên lên tin nhắn gửi khách nếu nội dung không yêu cầu.

### 4.4. Khởi động, mất mạng và phát lại

- Đọc cache khi đúng máy chủ, người dùng, phiên và phạm vi quyền còn hợp lệ. Nếu không xác minh được quyền, ưu tiên khóa dữ liệu nhạy cảm. Không phục hồi nháp sang máy chủ hoặc nhân viên khác.
- Lấy snapshot có mốc đồng bộ nhất quán qua bootstrap, danh sách và lịch sử. Đăng ký SSE từ mốc đã xác nhận. Mô phỏng tin đến giữa snapshot và mở stream. Không để mốc mới của trang sau làm mất sự kiện trang trước.
- Dùng `/api/desk/v1/stream?after_cursor=...`, `Last-Event-ID` và `/api/desk/v1/sync?after_cursor=...`. Phân biệt cursor sự kiện với cursor phân trang lịch sử. Ghi cursor sau khi áp dụng và lưu cache thành công. Áp dụng lại phải cho cùng kết quả.
- Tôn trọng `next_cursor`, `has_more`, `resync_required`, sự kiện thu hồi quyền và hành vi lọc theo tài khoản. Không suy ra mất sự kiện chỉ vì hai số cursor không liên tiếp. Khi mốc hết hạn, bỏ dữ liệu không còn quyền, lấy snapshot mới có giới hạn rồi nối lại stream.
- Một kết nối SSE cho mỗi phiên đang dùng khi phù hợp. Không tạo nhiều vòng poll cùng lúc khi mở lại cửa sổ. Có cơ chế dự phòng khi SSE mất, trở về chế độ bình thường khi stream ổn. Không giữ transaction DB suốt thời gian stream mở.
- Đo thời gian giữ sự kiện thực tế. Mục tiêu khởi điểm 8 giờ theo tài liệu 68. Chỉ tăng sau khi đo dung lượng, tốc độ prune và tải PostgreSQL.

### 4.5. Bốn trạng thái tách biệt

| Trạng thái | Khi nào cập nhật | Không được suy diễn |
| --- | --- | --- |
| Đã đọc trên Zalo | Biên nhận hoặc xác nhận của connector đúng tài khoản | Không đồng nghĩa mọi Sale đã đọc |
| Sale đã đọc | Theo nhân viên và hội thoại, ứng dụng có focus, tin thực sự hiển thị ở cuối | Không đánh dấu do tải nền, mở trang lịch sử hoặc cửa sổ bị che |
| Nhóm đã xử lý | Có hành động nhận việc, trả lời hoặc hoàn tất theo quy tắc nghiệp vụ | Không coi mở khung chat là xử lý xong |
| Cần phản hồi | Tin khách chưa có phản hồi phù hợp hoặc được giao lại | Không tự mất khi một Sale bấm đọc |

Đề xuất mặc định giữ mốc đọc cá nhân độc lập, có bộ đếm hội thoại chung riêng. Nếu DB mới chỉ có trạng thái chung, thêm bảng theo người dùng bằng migration tương thích và kiểm thử chuyển đổi. Không lấy mốc chung làm bằng chứng mọi nhân viên đã đọc. Chỉ phát read receipt lên Zalo theo chính sách được duyệt. Giữ dấu chưa đọc thủ công qua poll và reconnect đến hành động đọc hợp lệ tiếp theo. ACK cũ không xóa tin mới đến sau mốc.

## 5. Các gói triển khai cho Gemini

**Thứ tự đề xuất** là P0.1 → P3.1 → P3.2 → P3.3 → P3.4 → P1.1 → P2.1 → P3.5 → P3.6 → P3.7. Ưu tiên hai máy dùng chung một nick trước khi mở rộng tính năng. Mỗi gói có một người triển khai và một phiên khác kiểm tra độc lập. Không giao hai phiên cùng sửa `citilap_bridge.rs`, `citilap_desk.rs` hoặc `routes_desk.py` đồng thời.

Các đường dẫn dưới đây là phạm vi khởi điểm, gồm test tương ứng trong `bridge/tests` và `desk/tests`. Nếu cần thêm tệp, nêu rõ quan hệ kỹ thuật và giữ thay đổi nhỏ nhất. Không sửa migration 0001, 0002 hay thay đổi crypto của Zalo.

### P0.1 — Hoàn tất bản sửa hiện tại và xác minh thời gian ACK

**Tệp** — `bridge/app/connectors/{ctdozlite,zalo_mcp}.py`, `bridge/app/core/{message_parity,desk_sync,desk_collab}.py`, `bridge/app/api/{routes_desk,routes_ops}.py`, `bridge/app/brain/customer_profiles.py`, `desk/src/{citilap_bridge,zalo_push_queue}.rs`, `desk/src/gui/citilap_desk.rs`.

- [ ] Kiểm kê diff, tệp mới, tiến trình chiếm cổng, đường dẫn binary và thời điểm build. Xác định việc nào Gemini đã ghi trước khi hết hạn mức. Không chạy lại nhập bù cũ.
- [ ] Viết test tái hiện hai tên tin đi cũ. Gom quy tắc chọn tên dùng chung cho lịch sử, realtime, câu trích và danh sách. Ưu tiên metadata xác thực, danh tính Sale nếu có, sau đó nhãn tài khoản cho tin đi. Giữ nhãn AI riêng.
- [ ] Hoàn thiện preview khi thiếu đích. Kiểm tra cả tin mới và replay bổ sung cho tin đã lưu, quyền xem số điện thoại/tệp, thu hồi và trích dẫn chỉ xem. Không lưu chuỗi raw JSON, URL riêng tư hoặc tên người gửi giả.
- [ ] Kiểm tra đường `/zalo/events` từ HTTP đến commit. Đo thời gian đợi khóa, giữ khóa, commit, phản hồi và cập nhật giao diện. Giả lập 9Router chậm 30 giây, media chậm và hai batch đồng thời. Áp dụng PostgreSQL riêng cho test tranh chấp.
- [ ] Kiểm tra 401 đến trước khi hủy cấu hình, chuyển nick khi còn ACK, hỏng một mục trong lô, tắt rồi mở Host và khôi phục hàng đợi. Thông báo phân biệt chờ đồng bộ, cần đăng nhập, dữ liệu sai và lỗi đã phục hồi.
- [ ] Sau khi qua các kiểm tra, lập kế hoạch cập nhật có bản quay lui. Chỉ đổi phiên thật trong cửa sổ vận hành được phép, sau kiểm tra nháp, hàng đợi và tác vụ đang gửi.

**Đạt khi** cùng bộ dữ liệu cho cùng tên, nội dung, trích dẫn và thứ tự ở hai API sau phân trang. Không mất tin khi lỗi mạng, không gọi AI trong giao dịch nhập, không tự gửi và không tăng chưa đọc khi replay. Có số đo trước/sau trên bản đang chạy hoặc ghi rõ chưa kiểm chứng live.

### P3.1 — Tách Host và Client

**Tệp** — `desk/src/main.rs`, `desk/src/gui.rs`, `desk/src/gui/citilap_desk.rs`, `desk/src/citilap_bridge.rs`, `bridge/app/connectors/ctdozlite_supervisor.py`, `bridge/app/api/routes_connections.py` và phần cấu hình khởi động liên quan.

- [ ] Lập bảng mọi nơi phụ thuộc `native_zalo.logged_in`. Điều kiện đăng nhập native chỉ áp dụng chức năng Host. Không gỡ kiểm tra quyền Bridge khi bỏ phụ thuộc native.
- [ ] Client khởi động thẳng màn hình kết nối máy chủ và đăng nhập Sale. Ẩn QR, Zalo gốc, đổi nick native, đồng bộ điện thoại, cổng localhost, mở Desk Host và thao tác quản trị không có quyền.
- [ ] Client không khởi tạo listener, supervisor, nhập sự kiện, truy cập session Zalo hoặc tự fallback sang gửi native. Máy Client vẫn tìm kiếm, tải lịch sử, ảnh và gửi qua Bridge khi không có Zalo cài đặt.
- [ ] Host vẫn giữ hồ sơ từng nick, phát hiện sai UIN và khóa gửi khi lệch. Tránh mở hai instance trên cùng hồ sơ. Hiện riêng trạng thái kết nối Bridge, tình trạng từng nick và tình trạng hàng đợi.

**Đạt khi** máy sạch không có Zalo đăng nhập Sale thành công, xem được tài khoản được phép, không mở cổng Zalo và không tạo tệp phiên Zalo. Tắt Host thì Client vẫn xem lịch sử được cấp quyền và thấy kênh tạm ngừng gửi.

### P3.2 — Xác thực nhân viên và phân quyền theo nguồn

**Tệp** — `bridge/app/core/desk_collab.py`, `bridge/app/api/{auth,routes_desk,routes_ui,routes_ops,routes_connections}.py`, `desk/src/citilap_bridge.rs` và màn hình cấu hình.

- [ ] Tận dụng DeskPrincipal, phiên riêng và quyền hiện có. Ma trận Chủ shop, Quản trị, Sale theo tài khoản và quyền xem, gửi, tải tệp, số điện thoại, xuất dữ liệu, phân công và AI. Không cấp ADMIN_API_TOKEN cho máy Sale.
- [ ] Kiểm tra cùng quyền ở danh sách, chi tiết, tìm kiếm, trích dẫn, SSE, sync, cache, media, ảnh nhỏ, ghi chú, CRM, lịch chăm sóc sau bán và API hàng loạt. Cấm Sale giả mạo Host qua `/zalo/events`, `/zalo/ensure-thread`, quản trị phiên hoặc tài khoản.
- [ ] Địa chỉ và token chỉ đổi khi Save. Lưu token bằng kho bí mật hệ điều hành. Dùng HTTPS cho truy cập từ máy khác, không mở cổng DB, Redis hoặc API native ra LAN. Giữ fail-closed auth, CSRF và kiểm tra redirect.
- [ ] Khi thu hồi quyền, dừng stream cũ, từ chối thao tác mới, xóa cache và media mất quyền. Với máy offline, định nghĩa thời hạn xác thực cache và kiểm thử khóa khi hết hạn.

**Đạt khi** Sale A chỉ có Long, Sale B chỉ có Quyết trong fixture. Đổi ID thủ công, tải trực tiếp URL ảnh, replay hoặc chuyển tài khoản đều không lộ dữ liệu chéo. Thử thêm hai Sale có chung quyền Long cho các gói sau.

### P3.3 — Đồng bộ hai chiều và khôi phục kết nối

**Tệp** — `bridge/app/core/{desk_sync,engine,worker}.py`, `bridge/app/api/{routes_desk,routes_ops}.py`, `desk/src/citilap_bridge.rs`, `bridge/app/web/static/app.js`.

- [ ] Vẽ luồng thực tế từ commit đến SSE, từ SSE tới cập nhật danh sách, chi tiết và bộ đếm. Đối chiếu web với Desk cho từng sự kiện tạo, sửa, thu hồi, media sẵn sàng, thay đổi đọc, phân công và kết quả gửi. Ưu tiên dùng chung hàm dựng dữ liệu và lọc quyền phía server.
- [ ] Đảm bảo sự kiện bền vững và dữ liệu nghiệp vụ cùng commit. Kiểm thử hai transaction commit ngược thứ tự cấp ID. Nếu cursor chỉ tăng theo ID cấp trước commit thì cần cơ chế tuần tự hóa công bố sau commit hoặc đọc bù đã chứng minh không bỏ sót.
- [ ] Cập nhật từng hội thoại theo phiên bản. Gộp thông báo làm mới trong một đợt ngắn, giữ từng tin riêng. Chặn phản hồi cũ khi chuyển nhanh A → B → A. Hủy đăng ký cũ khi đổi phiên. Giữ vị trí cuộn nếu đang đọc lịch sử.
- [ ] Thực hiện mục 4.3–4.5. Khi mạng chập chờn, tăng dần khoảng chờ có độ lệch ngẫu nhiên và giới hạn trên. Khi offline cho soạn nháp, mặc định không tự gửi nháp khi có mạng trở lại.
- [ ] Thử rớt mạng sau khi server nhận lệnh, trước khi client nhận ACK và sau khi provider đã nhận. Kiểm tra số lần gọi transport bằng bộ giả lập. Hiển thị trạng thái chờ xác minh trên mọi máy có quyền.

**Đạt khi** hai Client cùng quyền và web nhận cùng tập tin nhắn sau tải bù, kể cả thay đổi đến trễ. Một lệnh chỉ tạo tối đa một lần gửi ra kênh trong các ca lỗi. Không tăng số stream sau 20 vòng reconnect.

### P3.4 — Cache cục bộ và kho media trên Mini PC

**Cổng offline ngày 27/12/2026 đã đạt.** P3.3 được duyệt ở `ctx_4c52f82e6c30`. ChatGPT triển khai P3.4, Gemini Neon Medium rà soát chỉ đọc và chạy lại độc lập, kết luận **APPROVED** ở `ctx_08b55312dc44` (`task_dd6474405f54`). Không có lỗi chặn chuyển sang P1.1. Các ô mở bên dưới giữ lại phần nghiệm thu còn thiếu.

- [x] **T10 trong môi trường cô lập** — tách cache theo máy chủ, nhân viên, quyền nguồn và phiên. Hai Sale có quyền cùng xem ảnh và thumbnail. URL cũ bị chặn khi mất quyền. Đồng hồ giả lập kiểm tra khóa sau 900 giây hoặc ngay khi thời gian quay ngược. Cache v2 dùng vault Windows DPAPI, giới hạn 7 ngày, 12 MiB/mục và 256 tệp media hoặc 128 MiB mỗi phạm vi. Tệp lỗi hoặc không mã hóa bị loại khi đọc. Chưa quét thư mục cũ ngoài phạm vi đang dùng.
- [x] **T11 phần ảnh** — đã thử URL 410, giữ caption, lọc URL chứa thông tin phiên, thiếu dung lượng, tệp hỏng và mô phỏng ghi gián đoạn. Kiểm tra quyền theo đúng tham chiếu media, kể cả khi tên tệp chứa ID của nguồn khác.
- [x] **Kiểm thử sau sửa quyền** — cả hai lượt đều đạt Bridge 217/217 (12 tệp, 1 cảnh báo Starlette), Desk 90/90 (8 bộ), Web 11/11, invariants 13/13 và rules 8/8. Các lệnh trên, Ruff và kiểm tra cú pháp JS đều thoát 0. Mypy thoát 1 với 4 lỗi đã có ở `ctdozlite.py`, `customer_profiles.py` và `routes_connections.py`. Kết quả này thuộc bản P3.4 trước thay đổi P1.1 và P2.1.
- [x] **Đo đọc cache** — giữ cache tệp. P95 mở lại danh sách 60 hội thoại, trang 80 tin và thumbnail 32 KiB trước mã hóa lần lượt là 3,24 / 2,22 / 0,53 ms, sau mã hóa là 28,49 / 19,00 / 12,20 ms. Mỗi nhóm 100 mẫu trên Windows Core Ultra 5 225H, bản debug, mở lại đối tượng đọc, chưa xóa cache hệ điều hành. Biên bản cục bộ `%TEMP%/citilap-p34-evidence-1227.md` lưu lệnh, HEAD, diff ban đầu và P50/P95/P99/max.
- [ ] **Hai lưu ý mức thấp** — sau đổi quyền trong phiên, cache ảnh trên đĩa có thể tạm ngừng tới bootstrap kế tiếp. Giữ HTTP 403 khi tải lên nội dung trùng tệp chỉ thuộc nguồn khác để tránh dùng lại ngoài quyền.
- [ ] **Còn thiếu** — đo khóa thực tế T10, T11 đủ loại tệp và album lệch thứ tự trên các giao diện, dừng tiến trình thật giữa lúc ghi, kiểm tra trực quan và thời gian đến khi bấm được, Mini PC khởi động lạnh, PostgreSQL đồng thời, TLS LAN và kênh thật. Host chưa hỗ trợ cấp lại URL Zalo hết hạn. Chưa triển khai hoặc thay binary đang chạy.

**Tệp** — `desk/src/citilap_bridge.rs` với `DeskCacheScope` và `DeskLocalCacheStore`, `desk/src/gui/citilap_desk.rs`, `bridge/app/core/desk_media.py`, `bridge/app/autosale/inbox_media.py`, route tải media hiện hữu.

- [x] Đo cache sẵn có trước khi chọn SQLite hay thay đổi định dạng. Tách namespace theo máy chủ, nhân viên, phạm vi quyền và nguồn. Bảo vệ dữ liệu lưu trên đĩa bằng khóa do hệ điều hành quản lý. Có phiên bản schema và phương án hủy cache lỗi để tải lại.
- [ ] Mở nhanh danh sách gần nhất và trang tin gần nhất. Tải thêm khi cuộn, ưu tiên ảnh nhỏ trong vùng nhìn thấy. Giới hạn dung lượng, tuổi cache và số lượt tải song song. Không xóa nháp và yêu cầu chưa rõ kết quả khi dọn ảnh.
- [ ] Mini PC tải media từ nguồn hợp lệ, kiểm tra redirect, IP, kích thước và loại tệp, tạo thumbnail ngoài luồng nhập. Lưu ID ổn định và trạng thái tải. Chỉ dùng lại tệp cùng nội dung trong phạm vi quyền hợp lệ. Kiểm tra quyền mỗi lần cấp đường dẫn hoặc mở tệp.
- [ ] Nếu URL Zalo hết hạn, thử làm mới qua Host khi hỗ trợ. Tệp không thể phục hồi hiển thị lý do và giữ mô tả gốc. Không phát URL chứa thông tin phiên cho Client. Kiểm tra hết dung lượng, khởi động lại giữa lúc ghi và tệp hỏng.

**Đạt khi** mở lại hội thoại không tải lại toàn bộ ảnh. Hai Sale xem được cùng media hợp lệ từ trung tâm. Máy bị thu hồi quyền không thể dùng đường dẫn cũ hay mở lại cache sau khi nhận thu hồi hoặc hết hạn xác thực offline.

### P1.1 — Độ chính xác và trải nghiệm chat Zalo

**P1.1 đạt cổng offline ngày 27/12/2026.** Xem [fixture, bản sửa và giới hạn](72-p1-1-zalo-chat-fidelity.md). Giữ nguyên các thay đổi P2.1 đã có.

- [x] Rà soát lần đầu `ctx_030a8786937f` yêu cầu sửa dù Bridge 26/26, Desk 36/36 và Web 16/16 đã đạt. Đã sửa 1 lỗi cao về URL riêng tư, 2 lỗi trung bình về mention và thứ tự album, cùng 3 lưu ý thấp về thu hồi, che số và cuộn.
- [x] Kiểm thử lại offline sau sửa đạt Bridge 48/48 và Chromium cô lập 1/1 (mỗi lượt 1 cảnh báo Starlette), Desk debug 90/90, Web 16/16 và 11/11 ca cập nhật đồng thời, invariants 13/13, rules 8/8. Các bộ trên, Ruff, cú pháp JS và kiểm tra diff đều thoát 0. Mypy thoát 1 với 4 lỗi đã biết ở 3 tệp ngoài bản sửa.
- [x] Gemini Neon Medium duyệt lại diff cuối tại `ctx_8265893ed512` (`task_cc7a46853ea7`), **APPROVED** cho P1.1. Các bộ kiểm thử và kiểm tra tĩnh đã chạy lại đều thoát 0. Mypy nằm ngoài lượt duyệt lại.
- [ ] Chưa có ảnh đối chiếu Host, Client và Web, chưa nghiệm thu IME, clipboard, cuộn khi tải ảnh và sự kiện Zalo thật. Chưa thay bản đang chạy.

**Tệp** — module `message_semantics.py`, `message_parity.py`, connector Zalo, hai route chat, `bridge/app/web/static/{app.js,app.css}`, `desk/src/gui/citilap_desk.rs` và lớp dữ liệu Desk.

- [ ] Dựng fixture đã ẩn thông tin từ lỗi CitiGroup. So sánh tên, avatar, hướng tin, mention và người được trích dẫn độc lập. Chỉ gộp bong bóng khi cùng định danh tác giả đã xác thực. Khi chưa biết, hiển thị “Chưa xác định người gửi” và cập nhật lại khi nhận được hồ sơ.
- [ ] Trích dẫn hiển thị tác giả và đoạn nội dung hoặc thumbnail. Nhấn để đi đến tin gốc kể cả khác trang, làm nổi bật và cho quay lại vị trí cũ. Tôn trọng quyền, tin đã thu hồi và tin không còn trong lịch sử.
- [ ] Kiểm tra ảnh lẻ, album đúng thứ tự, video, âm thanh, file, sticker, liên kết và cuộc gọi. Giữ caption, tên tệp, dung lượng khi có. Không hiện Markdown hoặc JSON thô trong dòng xem trước.
- [ ] Đối chiếu sửa, thu hồi, reaction, ghim/bỏ ghim, tìm kiếm và trạng thái gửi. Chỉ bật hành động được connector hỗ trợ và Sale có quyền. Khi sự kiện cập nhật đến trước tin gốc, hợp nhất theo ID, không làm sống lại tin thu hồi.
- [ ] Khi đang ở cuối, theo tin mới. Khi cuộn lên, giữ mốc tin đầu đang thấy kể cả khi ảnh tải xong, hiện nút về cuối với số tin mới. Kiểm thử dán ảnh, Enter, Shift+Enter và bộ gõ tiếng Việt.

**Đạt khi** bộ fixture cho cùng dữ liệu ngữ nghĩa trên Host, Client và web. Mỗi loại có mẫu đầu vào, kết quả mong đợi, ảnh kiểm tra đã che dữ liệu và ghi rõ phần thiếu do nguồn.

### P2.1 — Bố cục Sale và CRM theo cách làm việc của Pancake

**P2.1 đạt cổng offline.** [Biên bản kiểm thử](73-p2-1-sale-layout-and-crm.md) ghi riêng các thay đổi đã có và lần kiểm tra sau khi P1.1 được duyệt.

- [x] Kiểm thử cô lập quyền tìm kiếm, bộ lọc sau thu hồi quyền, nháp riêng và ghi chú nội bộ. Ghi chú tạo 0 yêu cầu trả lời khách và 0 lệnh gửi Desk trong fixture.
- [x] Kiểm tra Web 390×844, 820×844, 1366×768 và 1440×900. Đã tái hiện và sửa nút cài đặt bị cắt tại 820 px. Desk đã đo hình học ở 480, 880, 1280 và 1600 px. Bridge 34/34, Desk 40/40, Web 16/16 và 11/11, invariants 13/13 và rules 8/8, Ruff và cú pháp JS đạt.
- [x] Gemini Neon Medium duyệt P2.1 tại `ctx_b925ec73506b`, APPROVED sau 8 lệnh kiểm thử độc lập thoát 0. Không có lỗi chặn P3.5.
- [ ] Lưu ý thấp về bộ lọc đã lưu trên Desk chưa giữ tag như Web. Còn thiếu ảnh Desk trước/sau, nghiệm thu thao tác thật trên Mini PC, đường dẫn Admin thực tế và đối chiếu giao diện với Sale.

**Tệp** — `bridge/app/web/templates/inbox.html`, `bridge/app/web/static/{app.js,app.css}`, `bridge/app/api/{routes_ops,routes_ui,routes_desk}.py`, `desk/src/gui/citilap_desk.rs`.

- [ ] Cột trái ưu tiên tìm kiếm, kênh, cá nhân/nhóm, chưa đọc, cần trả lời, phụ trách và tag. Hiển thị avatar, tên, giờ, nội dung cuối, nguồn và bộ đếm. Thu gọn cảnh báo kỹ thuật. Lưu bộ lọc theo từng người dùng, không giữ bộ lọc mất quyền.
- [ ] Cột giữa luôn thấy tài khoản gửi, người phụ trách và chế độ AI. Tách rõ trả lời khách với ghi chú nội bộ bằng màu, nhãn, nút và nháp riêng. Hỗ trợ mẫu nhanh, tệp, trả lời trích dẫn và phím tắt. Mọi thao tác hover có đường truy cập bằng bàn phím hoặc chạm.
- [ ] Cột phải mở theo nhu cầu, gồm hồ sơ, ghi chú, lịch sử liên hệ, đơn hàng, giữ máy và lịch nhắc theo quyền. Tìm theo tên người gửi, số điện thoại hoặc đơn hàng phải áp dụng cùng quyền với kết quả và gợi ý.
- [ ] Kiểm tra liên kết Admin qua `CITILAP_ADMIN_BASE_URL` HTTPS tin cậy, ẩn nếu chưa cấu hình. Xác minh đường dẫn khách hàng, kho, đơn hàng và giữ máy trước khi bật. Không gắn token, ID nội bộ hoặc dữ liệu khách vào URL. Tạo đơn và giữ máy thật cần hợp đồng API, phân quyền và chống trùng riêng.
- [ ] Kiểm tra web ở 390×844, 820×844, 1366×768 và Desk rộng 480, 880, 1280, 1600 px. Thu gọn thành một hoặc hai khung trên màn hình nhỏ. Không che ô gõ, nút gửi hoặc tin cuối.

**Đạt khi** Sale tìm hội thoại, tra hồ sơ, ghi chú rồi trả lời đúng nguồn mà không mất nháp hoặc vị trí cuộn. Ghi chú tạo 0 lần gọi transport. Có ảnh trước/sau từng nhóm kích thước.

### P3.5 — Phối hợp nhiều Sale

**P3.5 đạt cổng offline.** Xem [biên bản P3.5](74-p35-multi-sale.md).

- [x] T09 giả lập với hai kết nối SQLite độc lập. Hai Sale gửi cùng phiên bản với ID khác nhau chỉ tạo một lệnh. Hai yêu cầu nhận cùng phiên bản chỉ có một người thắng. Mỗi cuộc đua trả 200 và 409.
- [x] T08 kiểm tra mốc đã đọc riêng, ACK cũ sau khi đánh dấu chưa đọc, nhiều tab và thời hạn đang gõ. Web giữ nháp khi nhận 409, tải lại mà không tự gửi. Desk giữ phiên bản ban đầu của nháp.
- [x] Gemini Neon Medium duyệt tại `ctx_88486526859e`, 0 lỗi chặn chuyển P3.6.
- [ ] Desk chưa cố định lại phiên bản nháp nếu sau 409 có thêm cập nhật nền. Trạng thái hiện diện chỉ lưu trong một tiến trình. Còn thiếu PostgreSQL đồng thời và thử nhiều máy thật.

**Tệp** — `bridge/app/core/desk_collab.py`, `bridge/app/api/{routes_desk,routes_ops}.py`, mô hình dữ liệu và migration khi cần, hai giao diện chat.

- [ ] Phân biệt đang online, đang xem, đang gõ và đang phụ trách. Đề xuất thử heartbeat 15 giây, hết hạn online 45 giây, đang gõ 5 giây. Chỉ chia sẻ tín hiệu trong nhóm có quyền. Không phát nội dung đang gõ hoặc lưu heartbeat thành lịch sử tin.
- [ ] Khi B đã trả lời trước, A thấy thông báo và giữ nháp để xem lại. Hai Sale cùng bấm gửi với ID yêu cầu khác nhau cần kiểm tra nguyên tử phiên bản ngữ cảnh và quyền xử lý ngay khi nhận lệnh. Tín hiệu đang gõ chỉ hỗ trợ giao diện.
- [ ] Kiểm tra hợp đồng `expected_context_version`, `expected_handoff_version`, `expected_unread_version` ở cả hai API. Bổ sung phần thiếu theo cách tương thích. Khi xung đột, tải lại thay đổi, không tự gán phiên bản mới rồi gửi.
- [ ] Kiểm thử chuyển người phụ trách khi đang gõ, nhiều tab cùng Sale, đọc trên một máy và đánh dấu chưa đọc trên máy khác. Lưu nhật ký người thực hiện, thời điểm và thay đổi quyền xử lý.

**Đạt khi** hai Sale tranh nhận một hội thoại chỉ có một người thắng. Hai lệnh trả lời cùng phiên bản cũ không cùng được gửi. Sale khác vẫn thấy tin chưa đọc cá nhân đúng quy tắc ở mục 4.5.

### P3.6 — Phân công, SLA, AI và mở rộng kênh

**P3.6 đạt cổng offline.** Xem [ma trận, lệnh thử và giới hạn P3.6](75-p36-routing-sla.md).

- [x] Kiểm thử cô lập của người triển khai đạt 46/46 ca điều phối và chặn gửi, 298 ca theo nhóm connector, 96/96 ca Desk, 17/17 parity và 11/11 state races. Ruff, cú pháp JS và invariants đạt. Mypy còn 4 lỗi cũ.
- [x] Gemini Neon Medium duyệt tại `ctx_8a1b5bde6931` sau khi chạy lại 344 ca Bridge, 96 ca Desk và các bộ kiểm tra giao diện, không có lỗi chặn P3.7.
- [ ] Xác nhận các ô còn thiếu trong ma trận kênh, giao diện thật, tranh chấp PostgreSQL và LAN/TLS.

**Tệp** — `bridge/app/core/{desk_collab,worker,engine}.py`, `bridge/app/autosale/{inbox_pro,sales_tools,identity_links,closing_suite}.py`, module lập lịch, route và connector liên quan. Chia từng kênh thành lượt kiểm tra riêng.

- [ ] Ưu tiên người đã chăm khách nếu còn quyền và đang trực. Nếu không, chọn luân phiên trong nhóm đủ quyền, đang online, còn năng lực tiếp nhận. Khi hết người, đưa vào hàng chờ có cảnh báo. Ghi lý do gán và cho quản lý đổi thủ công.
- [ ] Định nghĩa SLA từ tin khách chưa được trả lời đầu tiên, không đặt lại vì tin tiếp theo, ghi chú hoặc thao tác đọc. Cấu hình theo ca UTC+7, có trạng thái ngoài giờ và chuyển cấp. Mặc định giữ chờ khi chưa có chính sách ban đêm.
- [ ] AI gợi ý theo quyền. Khi người thật tiếp quản, hủy hoặc chặn mọi lệnh tự trả lời còn chờ. Kiểm tra lại ngay trước gửi. Giá, tồn, thông số chỉ từ CatalogAdapter, tính toán qua hàm nghiệp vụ và guardrail. Không tự bật AI gửi thật.
- [ ] Lập ma trận theo từng connector cho đọc, gửi, gửi ảnh, trích dẫn, phản hồi riêng bình luận, biên nhận và lịch sử. Kiểm tra từ enqueue đến chọn transport và biên nhận. Chưa đủ bằng chứng thì khóa nút tương ứng. Không tự gộp khách trùng tên giữa các kênh.

**Đạt khi** có test hết ca, mất quyền, hết người, tiếp quản lúc AI đang tạo câu trả lời và bật STOP_ALL khi lệnh đang chờ. Không có gửi sai tài khoản, sai người nhận hoặc tự gửi khi HUMAN_ACTIVE.

### P3.7 — Vận hành Mini PC và nghiệm thu nhiều máy

**P3.7 đạt cổng ngoại tuyến ngày 27/12/2026. Chưa nghiệm thu triển khai thật.** Xem [biên bản và số đo độc lập ở mục 4.6](76-p37-mini-pc-operations.md).

- [x] Chạy lại trên diff hiện tại đạt 10/10, gồm 7 ca vận hành và 3 mức tải. Đã đối chiếu nội dung 201 tin mỗi mức, số subscriber nội bộ, giám sát hai connector giả và mở lại bản sao SQLite sau cách ly. Xem mục 4.4 tài liệu 76. Dòng 9/9 dưới đây ghi lần chạy trước.
- [x] Bản sửa hai lưu ý P3.7 đạt 64/64 ca offline. Chế độ `serve all` có lịch media và SLA độc lập. Quản trị xem thêm kích thước thư mục và dung lượng phân vùng. Xem mục 4.7 tài liệu 76.
- [x] Gemini Neon Medium duyệt lại cả hai bản sửa tại `ctx_65cc5e37bffb` sau khi chạy độc lập 64/64 ca ngoại tuyến. Không còn lỗi chặn trong phạm vi này.

- [x] Kiểm thử ngoại tuyến trên SQLite cô lập đạt 9/9 (`test_p37_operations.py` + `test_p37_load.py` cho 2/5/10 phiên mô phỏng, 201 tin/mức tải, 0 mất/trùng, 0 rò SSE) và 38/38 ca hồi quy liên quan (`phase4`, `phase16`, `phase9_3`, `t03_t04`, `phase17a`, `screen_completeness`). Ruff và `node --check` thoát 0; Mypy thoát 1 với 4 lỗi có sẵn ngoài P3.7.
- [x] Gemini Neon Medium duyệt ngoại tuyến tại `ctx_1223ac9f89e8`. Kiểm thử độc lập đạt 10/10 ca vận hành và tải, 38/38 ca hồi quy, không có lỗi chặn. Hai lưu ý mức thấp về lịch nền chế độ `all` và dung lượng media được ghi ở mục 4.6.
- [ ] Thiếu diễn tập phục hồi cô lập trên PostgreSQL/Mini PC thật và quay lui binary. Chưa nghiệm thu LAN/HTTPS/tường lửa, nhiều nick thật, soak 72 giờ, tranh chấp PostgreSQL, khóa giữa các tiến trình, tự chạy sau reboot và cập nhật bản chạy thật.

**Tệp** — `bridge/app/config.py`, `bridge/app/core/{desk_health,worker}.py`, supervisor, `start_citilap.ps1`, cấu hình triển khai và runbook dưới `docs/`.

- [ ] Phân rõ sáu trách nhiệm gồm API, connector từng nick, worker tin nhắn, media, AI và đối soát. Kiểm tra `bridge_process_role` với `all/api_only/worker_only` trước khi tách tiến trình. Chỉ tách khi có cơ chế chống chạy trùng, giám sát và khôi phục sau crash.
- [ ] Hiện thời điểm nhận cuối, ACK cuối, số tin chờ và tuổi tin lâu nhất, độ trễ theo bước, số UNCERTAIN, SSE đang mở, số reconnect, số lần tải bù, dung lượng DB và media, sức khỏe từng nick. Cảnh báo theo thời gian kéo dài, tự gỡ khi phục hồi.
- [ ] Chuẩn bị địa chỉ LAN ổn định, HTTPS, tường lửa, không cho máy ngủ khi đang trực, tự chạy sau reboot, sao lưu mã hóa DB và media cùng mốc, diễn tập khôi phục sang môi trường cách ly chặn outbound.
- [ ] Chạy lần lượt hai máy Sale, năm máy rồi mười máy hoặc phiên mô phỏng có ghi rõ. Theo dõi liên tục 72 giờ ở mức tải cuối. Thử tắt một connector, dừng API, mất mạng, hết dung lượng giả lập và khôi phục.

**Đạt khi** có báo cáo từng đợt, dữ liệu trước/sau khớp, không tăng backlog vô hạn, không nhân đôi worker hoặc tự phát lại tin gửi chưa rõ kết quả. Thử khôi phục và quay lui thành công trước khi mở rộng.

## 6. API và thước đo

### Tận dụng hợp đồng hiện có

Các hậu tố Desk dưới đây thuộc `/api/desk/v1`. Khi bắt đầu mỗi gói, đọc schema, HTTP method, quyền và test hiện hành. Tên route chỉ là điểm tra cứu. Không tạo bộ API phiên bản mới khi có thể mở rộng tương thích.

| Chức năng | Điểm tra cứu | Cần kiểm chứng hoặc bổ sung |
| --- | --- | --- |
| Mở ứng dụng | `/bootstrap`, `/threads`, `/threads/{conversation_id}/messages?mark_read=false` | Mốc snapshot, phân trang, quyền, không tự đọc |
| Nhập từ Host | `/zalo/events`, `/zalo/ensure-thread` | Xác thực Host, đúng nguồn, kết quả từng mục sau commit |
| Đồng bộ | `/stream`, `/sync` | Phát lại có giới hạn, lọc quyền, mốc hết hạn |
| Hành động trên hội thoại | Dưới `/threads/{conversation_id}` tra `send`, `read`, `unread`, `handoff`, `claim`, `presence`, `resolve-uncertain` | So sánh phiên bản, tra cứu lệnh cũ theo ID, kiểm tra quyền xử lý kết quả chưa rõ |
| CRM và quản lý | Tra `tags`, `notes`, `customer-360`, `sales-context`, `/threads/bulk-assign`, `/admin/sessions/{session_id}/revoke` | Phân quyền theo hành động và nguồn, cập nhật các phiên còn mở |
| Web | `/inbox`, `/api/inbox/live`, `/api/chat/{id}/messages`, `/api/chat/{id}/crm-extras` | So cùng dữ liệu tại cùng mốc, không giả định web dùng SSE của Desk |

### Mục tiêu hiệu năng đề xuất cho LAN

| Phép đo | P95 mong muốn |
| --- | ---: |
| Bắt đầu đọc cache hợp lệ đến danh sách hiển thị và bấm được | < 200 ms |
| Chọn hội thoại đã cache đến hiển thị trang tin gần nhất | < 100 ms |
| Bấm gửi đến bong bóng chờ xuất hiện | < 50 ms |
| Host bắt đầu POST lô tin thông thường đến nhận ACK đã commit | < 300 ms |
| Bridge commit đến máy Sale khác hiển thị thay đổi | < 500 ms |
| Host nhận sự kiện Zalo đến Client hiển thị tin văn bản | < 1 giây |
| Yêu cầu thumbnail đã cache đến lúc hiển thị | < 100 ms |
| Mạng phục hồi đến cập nhật đủ sau gián đoạn ngắn, cursor còn hạn và tối đa 100 thay đổi | < 3 giây |

Đây là mục tiêu thử nghiệm, chưa phải số đo thực tế. Đo riêng thời gian Zalo chuyển tin đến Host, thời gian xác nhận gửi từ nhà cung cấp và thời gian tải tệp gốc. Ghi rõ cấu hình Mini PC, phiên bản ứng dụng, loại mạng, kích thước lô, tải đồng thời và tỷ lệ lỗi. Dùng ít nhất 100 mẫu mỗi luồng giả lập ở từng mức tải, tách cache nóng/lạnh, báo P50/P95/P99 và giá trị lớn nhất. Với dữ liệu thật ít mẫu, báo số mẫu và khoảng đo. Dùng đồng hồ đơn điệu trong từng tiến trình, đồng bộ giờ giữa máy và ghi sai số khi đo xuyên máy. Liên kết log bằng ID kỹ thuật, không ghi nội dung, số điện thoại, cookie, token hoặc URL media riêng tư.

Đo tốc độ phát sinh sự kiện trước khi chọn dung lượng. Ví dụ 5 sự kiện/giây tạo 432.000 dòng/ngày, cửa sổ 8 giờ tương ứng 144.000 dòng chưa gồm chỉ mục. Chỉ dọn nhật ký phát lại theo chính sách, giữ riêng lịch sử chat, khóa chống trùng và lệnh chưa đối soát.

## 7. Ma trận nghiệm thu và triển khai

Dùng fixture cách ly gồm Host, web, Sale A và B cùng quyền Long, Sale C chỉ có Quyết. Cho hai nguồn trùng ID giả lập để bắt lỗi lọc theo tài khoản. Lưu kết quả từng ca dưới dạng đạt, lỗi, bị chặn hoặc chưa chạy kèm môi trường và mã phiên bản. Mỗi lỗi sửa xong cần một test hồi quy.

| ID | Thao tác | Kết quả bắt buộc |
| --- | --- | --- |
| T01 | So tất cả trang của CitiGroup tại mốc cố định | Không thiếu, không trùng, đúng thứ tự, giải thích được phần lịch sử ngoài cửa sổ |
| T02 | Hai tác giả xen kẽ, một người gửi liên tiếp, mention, quote khác trang, tin gốc thiếu hoặc thu hồi | Đúng tác giả mỗi tin, không lấy tên nhóm thay người gửi, không hiện nội dung bị thu hồi |
| T03 | Cắt kết nối trước/sau commit, ACK mất, replay lô chồng lấn, một mục hỏng | Mỗi tin hợp lệ một bản ghi, không tăng unread hai lần, mục lỗi truy vết được |
| T04 | PostgreSQL tranh khóa, AI chậm 30 giây, media lỗi, restart Host | Tin văn bản vẫn nhập được, hàng đợi phục hồi và có số đo độ trễ |
| T05 | Hai tin giống hệt nhau nhưng khác ID, sau đó có echo và lịch sử | Giữ hai tin hợp lệ, gộp đúng bản phản chiếu từng tin |
| T06 | Mất mạng 10 phút, đổi hội thoại, có tin sửa và thu hồi, nối lại | Tải bù đủ, không ghi đè trạng thái mới, không tự gửi nháp |
| T07 | Cursor hết hạn, sự kiện đến giữa snapshot và stream, crash trước lưu cache | Lấy lại snapshot đúng quyền, không còn lỗ hổng lịch sử hoặc vòng lặp tải lại |
| T08 | Tải nền, cuộn lên, đọc ở A, B đánh chưa đọc, ACK cũ về muộn | Mốc đọc độc lập, tin mới giữ trạng thái đúng, không tự xác nhận đọc trên Zalo |
| T09 | A và B cùng nhận việc rồi cùng trả lời, A mất ACK, worker crash khi gửi | Một lệnh thắng, máy còn lại giữ nháp, UNCERTAIN không tự gửi lại |
| T10 | C truy cập Long qua ID, tìm kiếm, media, SSE, quote, cache. Thu hồi quyền A khi online và offline | Không rò dữ liệu, phiên bị thu hồi không gửi được, ghi thời gian khóa cache offline |
| T11 | Kiểm tra mọi loại media, URL hết hạn, album đến lệch thứ tự, thiếu dung lượng | Không mất caption, không sai thứ tự, lỗi tệp không chặn luồng chat |
| T12 | Máy Sale sạch, Host tắt, UIN sai, hai nick trùng ID, chuyển nguồn lúc có nháp | Không QR trên Client, không gửi sai nick, không trộn nháp, kênh còn tốt vẫn hoạt động |
| T13 | Kiểm tra kích thước ở P2.1, bộ gõ, phím tắt, ghi chú, CRM, Admin chưa cấu hình | Không che nút gửi, không lẫn ghi chú với tin khách, không lộ thông tin vượt quyền |
| T14 | Hết ca, AI đang chờ, người thật tiếp quản, khóa tài khoản hoặc STOP_ALL | Lệnh bị chặn đúng lúc, có lý do và nhật ký |
| T15 | 2 → 5 → 10 Client, gián đoạn và khôi phục, chạy dài hạn | Báo số liệu mục 6, không mất hoặc trùng tin, không tăng số kết nối sau phục hồi |
| T16 | Khôi phục bản sao trong môi trường cách ly, quay về bản tương thích | Mở được lịch sử và media, nhận diện đúng lệnh dở dang, không tự gửi ra ngoài |

### Trình tự đưa vào dùng

1. **Offline** — chạy test theo gói và review độc lập. Dùng DB thử riêng. Chưa can thiệp phiên Zalo, tiến trình hoặc DB đang dùng.
2. **Máy thử** — dựng Mini PC và hai Client với tài khoản giả. Tách bài thử SQLite khỏi tranh chấp PostgreSQL. Thử phục hồi và kiểm tra phiên bản cũ đọc được dữ liệu mới.
3. **Quan sát Long** — trong phạm vi được phép, mở `http://localhost:8080/inbox` trên Mini PC và Desk Long. Quan sát tin đến tự nhiên, không đánh dấu đọc để test. So sánh với Client đã cấp quyền qua HTTPS. Không dùng localhost của máy Sale để trỏ đến Mini PC.
4. **Thử gửi có kiểm soát** — chỉ khi chủ shop cho phép cụ thể tài khoản, người nhận và nội dung. Dùng một tin có dấu nhận biết, so biên nhận với echo và ba giao diện. Nếu không có phép, ghi chưa kiểm tra gửi thật. Không sử dụng nhóm thật để thử lỗi mạng.
5. **Mở rộng** — sau khi Long ổn định mới xác minh riêng phiên Quyết và mở dần số máy như P3.7. Dừng tăng tải khi còn lỗi sai nguồn, mất/trùng tin, sai quyền, gửi ngoài ý muốn hoặc hàng đợi không giảm.
6. **Quay lui** — trước cập nhật ghi phiên bản API, binary, schema, cấu hình, cursor và số lệnh dở dang. Sao lưu và kiểm tra khả năng phục hồi. Nếu có sự cố, khóa gửi bị ảnh hưởng, giữ hàng đợi và nhật ký, quay về binary tương thích, đối soát phần phát sinh. Không ghi đè DB mới bằng bản cũ khi chưa xử lý chênh lệch. Không tự hạ migration phá dữ liệu hoặc mở lại STOP_ALL.

## 8. Hướng dẫn giao Gemini

Theo AGENTS.md, ChatGPT Astra 6.3 Medium điều phối khi dùng Orca. Mỗi lần giao một gói cho Gemini Neon Medium, sau đó dùng phiên Gemini Neon Medium khác rà soát độc lập ở chế độ chỉ đọc và chạy lại test. Khi giao trực tiếp cho Gemini, phiên nhận chỉ thực hiện brief được giao, không tự ủy quyền tiếp. Kiểm tra công việc còn chạy và báo cáo trước khi giao lại. Nếu gặp 429, hết hạn mức hoặc sai tên model, ghi phần đã làm và phần chưa chạy, kiểm tra `agy models`, không âm thầm đổi model.

### Mẫu giao việc đầu tiên có thể sao chép

> Đọc AGENTS.md, desk/AGENTS.md và docs/70-mini-pc-desk-sale-gemini-plan.md. Chỉ triển khai P0.1. Kiểm kê hai repo và phần sửa dở, bảo toàn diff có sẵn. Đọc docs/69-zalo-inbox-desk-parity.md. Tái hiện T01–T05 bằng fixture ẩn danh và mô phỏng phần mất ACK của T09. Đo thời gian chờ khóa riêng với thời gian giao dịch. Sửa phần còn thiếu trong phạm vi P0.1, thêm test hồi quy, chạy kiểm tra offline tương ứng. Không nhập bù vào DB thật, không restart, không gửi Zalo, không đổi tài khoản, không bật AI, không commit hoặc triển khai. Báo tệp và dòng thay đổi, lệnh cùng kết quả, số liệu trước/sau, phần còn bị chặn, rủi ro và cách quay lui. Dừng ở bàn giao P0.1 cho người kiểm tra độc lập.

### Mẫu kiểm tra độc lập

> Đọc cùng brief và diff cả hai repo, kể cả tệp chưa được Git theo dõi. Không sửa nguồn. Tự đối chiếu luồng dữ liệu, tìm phản ví dụ cho từng tiêu chí, chạy lại test offline có liên quan và kiểm tra phần thay đổi sau lần test cuối. Báo lỗi theo mức độ, tệp và dòng, cách tái hiện và tác động. Phân biệt test giả lập, PostgreSQL riêng, UI và thử thật. Kết luận đủ hoặc chưa đủ điều kiện chuyển gói. Nếu có lỗi, trả về phiên triển khai rồi kiểm tra lại trên diff mới.

### Lệnh tham khảo trong PowerShell

Chạy từ gốc repo. Chọn bộ phù hợp gói đang xử lý. Dùng môi trường đã cài phụ thuộc, chặn kết nối ra ngoài khi chạy test. Không dùng DB đang vận hành. Các lệnh dưới đây là hướng dẫn, không phải biên bản đã chạy.

```powershell
git status --short
git -C desk status --short
git rev-parse --short HEAD
git -C desk rev-parse --short HEAD
Push-Location bridge
uv run --offline pytest -q tests/test_zalo_sync_lock_profile_p0.py tests/test_zalo_desk_parity_p0_p1.py tests/test_desk_sync_integrity.py tests/test_desk_zalo_sync.py tests/test_ctdozlite.py tests/test_stage3_projection_and_identity.py
uv run --offline pytest -q tests/test_desk_durable_sync.py tests/test_phase11_permissions_and_cache_safety.py tests/test_phase17a_web_sale_rbac.py tests/test_desk_p3_media_private.py tests/test_crm_retention_acl.py
uv run --offline pytest -q tests/test_inbox_headless_layout.py tests/test_inbox_admin_links_and_filters.py
node --check app/web/static/app.js
node tests/test_inbox_web_zalo_parity.mjs
node tests/check_inbox_state_races.mjs
uv run --offline ruff check app tests
uv run --offline mypy app
uv run --offline pytest -q
Pop-Location
Push-Location desk
python -B scripts/check_invariants.py
cargo test --locked --offline --test desk_safety --test desk_chat_fidelity_regressions --test zalo_push_queue_regressions --test desk_ui_transport_regressions
cargo test --locked --offline --test desk_p1_p2_sync --test citilap_multisale_sync_cache --test phase11_permissions_and_cache_safety
Pop-Location
```

Build release riêng sau khi qua review bằng `cargo build --release --locked --offline --bin citilap-desk` trong `desk/` ở môi trường build. Kiểm tra đúng binary thực tế trước khi báo đã cập nhật. Khi được phép vận hành, kiểm tra cổng 8080 và tiến trình cũ trước khi dùng `.\start_citilap.ps1`. Không chạy chồng dịch vụ.

### Biên bản bắt buộc trước khi chuyển gói

- Mã gói, người triển khai, người rà soát, HEAD hai repo và danh sách diff ban đầu.
- Tệp thay đổi, lý do, hợp đồng API hoặc migration, tương thích phiên bản cũ, cách bật/tắt và quay lui.
- Từng mã T đã thử, môi trường, lệnh, mã thoát, số đạt/lỗi/bỏ qua, số đo và bằng chứng đã che thông tin riêng tư. Nêu riêng lỗi có trước.
- Trạng thái source, bản build, bản đang chạy, kiểm tra giao diện và nghiệm thu kênh thật trên từng dòng riêng. Nêu rõ phần chưa biết.
- Kết luận review, lỗi đã sửa và kiểm thử lại, điều kiện còn thiếu và gói tiếp theo. Không dùng phần trăm ước lượng thay kết quả nghiệm thu.
