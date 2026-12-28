# 86 — Kiến trúc CitiLap Server, Desk và Inbox

**Đã chốt hướng sản phẩm ngày 28/12/2026.** Một ứng dụng Desktop, một hộp thư, một hệ thống quyền. Bộ kết nối Zalo chạy nền độc lập trên Mini PC. Tài liệu này thay thế phương án mở chat gốc trong tài liệu 84. Các đường dẫn mã và giới hạn hiện tại là kết quả rà soát workspace, gồm thay đổi chưa commit. Trạng thái triển khai được theo dõi riêng.

[Kế hoạch thực hiện và chuyển đổi](87-unified-inbox-rollout.md) · [Ma trận chức năng và nghiệm thu](88-unified-inbox-parity.md) · [Vận hành bản hiện tại](85-mini-pc-run-and-chat-review.md)

## 1. Quyết định sản phẩm

**Desk Host và Desk Sale là hai cách cài đặt cũ.** Đích đến chỉ có một gói CitiLap Desk cho cả máy chủ và máy nhân viên. “Host” trong phần nghiệm thu là máy Mini PC mở cùng ứng dụng. “Sale” là máy làm việc khác. Cả hai đều đăng nhập bằng người dùng cá nhân. Người có quyền quản trị dùng được chức năng được cấp trên máy Sale. Nhân viên đăng nhập ở Mini PC cũng chỉ có quyền của chính mình.

Một nhân viên có cùng quyền, chọn cùng tài khoản và cùng hội thoại phải thấy cùng dữ liệu, cùng vị trí thao tác, cùng kết quả trên cả ba nơi. Không có nút Zalo gốc, khung nhúng, chuyển chế độ hay đường gửi riêng cho chủ shop. Khác biệt được phép do quyền, kênh, thiết bị và trạng thái kết nối phải có lý do hiển thị rõ. Không lấy Host làm quyền nghiệp vụ.

- **Zalo native là mẫu của phần chat.** Dùng ảnh đối chiếu của chủ shop và mã nguồn hiện có làm chuẩn về tên nhóm, thành viên, ảnh đại diện, tin ghim, bố cục, kích thước ảnh, menu, phím tắt, trả lời, tìm trong hội thoại, ô soạn và hành vi cuộn.
- **Pancake là mẫu của quy trình bán hàng.** Hộp thư đa tài khoản, nhãn, bộ lọc, phân công, phối hợp, hồ sơ khách, tạo đơn ngay trong chat và báo cáo. Tham khảo [Pancake Advanced Solution](https://partners.pancake.vn/Meta). Các tiêu chí chi tiết dưới đây là yêu cầu đề xuất cho CitiLap.
- Bố cục rộng gồm thanh tài khoản và danh sách bên trái, chat ở giữa, CRM có thể thu gọn bên phải. Trên cửa sổ hẹp dùng ngăn trượt. Tin nhắn và ô nhập giữ vị trí khi mở CRM. Nhóm ưu tiên thông tin nhóm, thành viên, ảnh, tệp và liên kết. Không gán SĐT xuất hiện trong nội dung làm SĐT của cả nhóm.
- Chức năng vận hành như QR, kết nối lại, đổi phiên, chẩn đoán nằm ở quản trị kết nối có phân quyền. Mini PC tiếp tục chạy bộ kết nối khi người dùng đóng cửa sổ Desk. Không sao chép cookie hoặc phiên Zalo tới Sale hoặc trình duyệt.

## 2. Hiện trạng và nguyên nhân

| Phạm vi | Bằng chứng mã nguồn hiện tại | Hệ quả |
| --- | --- | --- |
| Khung chat | `desk/src/gui.rs:11103–11254`, `gui/workspace.rs:494–517`, `gui/citilap_desk.rs:6282–6304,9501–9513` | Host vừa có chat Desk vừa gọi được khung native. Ô nhập, lịch sử, lựa chọn, thao tác và đường gửi tách nhau. Gỡ riêng nút sẽ mất chức năng. |
| Danh sách và nhóm | `desk/src/citilap_bridge.rs:10109–10177`, `gui.rs:11608–11670`, `gui/citilap_desk.rs:9440–9450,15438–15505` | Host có thể lấy tên, số thành viên và thứ tự ảnh từ bộ nhớ phiên. Sale/Web không có dữ liệu cục bộ này. Danh sách lọc phía server có thể thiếu hội thoại khi tìm theo tên thật nhưng DB còn tên tạm. |
| Đồng bộ nhóm | `citilap_bridge.rs:2448–2460,9017–9020`, `bridge/app/api/routes_desk.py:404,1216,1582,3266,3338`, `connectors/zalo_mcp.py:2652–2696` | Có đường đẩy tên và avatar. Chưa thấy số thành viên trong gói đẩy này. Sửa tên tạm khi có lần đồng bộ mới không tự sửa nhóm cũ im lặng. Chưa tách tên Zalo và biệt danh CRM rõ ràng. |
| Album | `desk/src/photo_album_layout.rs:121–210`, `gui/messages/photo_album.rs:27–47`, `gui/citilap_desk.rs:10044–10132`, `bridge/app/web/static/app.js:451–572` | Native xử lý chuỗi nhiều tin và sắp theo vị trí. Desk còn kiểm tra riêng và dùng dữ liệu Host. Web có sắp attachment và tạo lưới nhưng không chứng minh cùng cách gom nhiều bản ghi xuyên trang. |
| Tìm SĐT | `gui/citilap_desk.rs:7853–7958`, `gui/worker.rs:8271`, `desk/src/chat.rs:12518` | Host gọi trực tiếp hàm tra người dùng. Tìm bản ghi CRM theo SĐT khác với hỏi Zalo một số chưa từng liên hệ. Chưa thấy API chung cho thao tác sau. |
| Tìm nội dung | `gui/citilap_desk.rs:8743–8801`, `gui/workspace.rs:8241–8264` | Tìm trên phần lịch sử đã tải có thể bỏ sót tin cũ. Cần truy vấn lịch sử trung tâm và nhảy đến đúng tin. |
| Lịch sử và realtime | `routes_ops.py:3544,3957,5557,5679,5708`, `routes_desk.py:1457–1483,3530–3574`, `app.js:5449,9192,10263` | Hai API đã dùng chung `fetch_message_history`. Danh sách, tuần tự hóa, SSE, chế độ đọc và cách ghép cập nhật vẫn có nhánh riêng. |
| Thao tác và gửi | `routes_ops.py:2767`, `routes_desk.py:1645,4402,4546`, `gui/worker.rs:6569,6664,6708,6789` | Gửi Desk/Web có hàng đợi và kiểm soát Bridge. Native có lệnh chuyển tiếp, cảm xúc, xóa, thu hồi riêng. Đọc được cảm xúc không có nghĩa đã gửi được. |
| Bán hàng | `routes_desk.py:2038–2375,4089–4350,4759–5120`, `app.js:7209–7980` | Có nền tảng CRM, phân công, kho và đơn. Giữ dịch vụ hiện tại, kiểm tra tính tương đương thay vì làm lại. |

Đường dẫn ngắn Rust tính từ `desk/src`, Python từ `bridge/app/api` hoặc `bridge/app`. Các dòng là mốc tra cứu ở bản đang làm. Chưa đo dữ liệu thật, độ trễ hay xác nhận nhà cung cấp hỗ trợ tất cả thao tác.

## 3. Kiến trúc đích

```mermaid
flowchart TB
    D["CitiLap Desk · cùng bản cài trên mọi máy"] --> UI["Giao diện Inbox dùng chung"]
    W["Trình duyệt /inbox"] --> UI
    UI -->|HTTPS và SSE| API
    subgraph PC["Mini PC · CitiLap Server"]
        API["Bridge API · đăng nhập, phân quyền và nghiệp vụ"]
        DB[("PostgreSQL · hội thoại, lệnh, mốc đọc, sự kiện")]
        Media[("Kho ảnh và tệp")]
        Jobs["Worker · điều phối và kiểm tra trước khi gửi"]
        Z["Dịch vụ kết nối Zalo · Rust"]
        Other["Các bộ kết nối khác"]
        API <--> DB
        API <--> Media
        DB <--> Jobs
        Jobs -->|Lệnh đã cấp quyền| Z
        Jobs --> Other
        Z -->|Sự kiện, trạng thái và biên nhận| API
        Other --> API
    end
    Z <--> Zalo["Zalo cá nhân"]
    Other <--> Channels["Kênh khác theo hỗ trợ"]
    API <--> Admin["CitiLap Admin · kho và đơn"]
    Jobs <--> AI["AI Director và CatalogAdapter"]
```

Sơ đồ mô tả trách nhiệm logic. Với relay, connector chủ động lấy lệnh qua Bridge. Worker và relay phải loại trừ nhau theo cấu hình tài khoản. Không mở PostgreSQL, kho tệp hoặc cổng điều khiển connector cho máy Sale.

| Thành phần | Sở hữu | Giới hạn |
| --- | --- | --- |
| CitiLap Desk | Vỏ Windows, thông báo, liên kết, clipboard, thiết bị | Không giữ phiên Zalo, không được tự cấp quyền, không tự tạo lệnh gửi khi mở lại |
| Inbox UI | Danh sách, tìm kiếm, luồng tin, menu, ô nhập, CRM, trạng thái hiển thị | Cùng gói giao diện, phiên bản và quy tắc trên Web và Desktop |
| Bridge API | Phiên người dùng, kiểm tra quyền, truy vấn, tạo lệnh, trả kết quả và SSE | Không nhận đích Zalo tùy ý từ trình duyệt, không đưa token hệ thống vào UI |
| Worker | Điều phối, SLA, bàn giao, kiểm tra trước khi gửi, đối soát | Mỗi lần gửi qua đúng một đường được chọn |
| Zalo connector | Phiên theo tài khoản, đồng bộ và thực thi thao tác kênh | Chỉ giao tiếp bằng danh tính dịch vụ, không có UI chat riêng |
| PostgreSQL và kho tệp | Bản hội thoại dùng chung, lịch sử lệnh, tệp và quyền tải | Không dùng cache Desktop làm lịch sử chính, không trả URL tệp vô thời hạn |
| CitiLap Admin và CatalogAdapter | Admin xác nhận đơn và trạng thái nghiệp vụ. CatalogAdapter cung cấp giá, cấu hình và tình trạng bán | Bridge giữ liên kết và bản nháp. AI không tự quyết giá, tồn hoặc giữ máy |

**Quyết định về giao diện.** Dùng chung một giao diện Web được Bridge phục vụ tại /inbox. Trên Windows, ưu tiên WebView2 trong vỏ Desk, chốt cách đóng gói sau thử nghiệm. Nâng cấp dần các thành phần Web hiện có. Rust tiếp tục đảm nhiệm giao thức và tích hợp Windows. Không duy trì hai bộ giao diện phát triển song song sau giai đoạn chuyển đổi.

**Thử nghiệm bắt buộc trước khi chuyển.** So cùng một nhóm trên trình duyệt và hai cửa sổ Desk ở 100%, 125%, 150% DPI. Thử bộ gõ tiếng Việt, phím Enter khi đang ghép dấu, dán ảnh, kéo thả, tải file, thông báo, khôi phục sau mất mạng, danh sách dài, cài đặt và cập nhật trên Mini PC. WebView chỉ mở máy chủ cấu hình tin cậy. Không cấp API hệ điều hành tùy ý cho JS hoặc nhúng token quản trị trong URL, localStorage hay nhật ký. Dùng phiên theo nhân viên, cookie an toàn, bảo vệ CSRF và tách dữ liệu theo người dùng. Nếu thử nghiệm chưa đạt, tiếp tục dùng Desk hiện tại với cùng API trong thời gian sửa, không chuyển toàn bộ người dùng.

**Bridge là nơi quyết định.** Tách dịch vụ truy vấn lịch sử hiện nhập từ routes_ops vào core. Hai nhóm route cũ giữ vai trò tương thích trong thời gian chuyển. Dùng lại schema, logic phân quyền, hàng đợi, dấu đọc và luồng sự kiện bền vững. Mọi lệnh có cùng kiểm tra tại server, kể cả Host. Mỗi phiên tài khoản chỉ có một bộ thực thi được cấp quyền ở từng thời điểm. Duy trì lựa chọn relay hoặc connector hiện có, không cho một lệnh chạy cả hai.

**Tách Host khỏi cửa sổ chat.** Chuyển nhận sự kiện, đẩy lịch sử, kết nối lại, lease và trả biên nhận khỏi vòng vẽ GUI sang dịch vụ nền. Chứng minh tắt UI vẫn nhận và gửi được trên tài khoản thử trước khi bỏ chế độ native. Tránh mở hai phiên đồng thời khi chuyển. Dùng tài khoản dịch vụ tối thiểu, tách khỏi phiên nhân viên.

## 4. Hợp đồng dữ liệu và thao tác đề xuất

- Hội thoại dùng ID nội bộ gắn với kênh, tài khoản, kết nối, loại người/nhóm và ID gốc. Đối chiếu đúng UIN và phiên kết nối. Không suy loại nhóm từ chuỗi số, không nối theo tên hoặc SĐT. Thiếu loại đích giữ quy tắc PERSON hiện có và chặn thao tác nhóm khi chưa xác minh.
- Lưu tên gốc, tên CRM, avatar hoặc danh sách avatar ghép, số thành viên do nguồn xác nhận, phiên bản và thời điểm đồng bộ. Không dùng số người đã từng nhắn hoặc độ dài danh sách thành viên tải một phần làm tổng. Khi thiếu, hiển thị trạng thái chưa đồng bộ. Cập nhật bằng sự kiện đổi tên, đổi thành viên và đồng bộ bù theo trang kể cả nhóm không có tin mới.
- Tin nhắn giữ ID nội bộ, ID gốc, client ID, người gửi, thời gian, thứ tự, trích dẫn, trạng thái, thu hồi, cảm xúc và từng tệp. Album có ID, chỉ số, tổng và danh sách ID tin con. Dùng thứ tự nguồn, kiểm tra trùng, ghép qua biên trang và cập nhật muộn. Khi thiếu dữ liệu ưu tiên lấy bù, không đoán từ tên người gửi. Từng ô ảnh có đúng ID để mở, trả lời, tải hay thả cảm xúc. Kho ảnh Mini PC cấp quyền khi tải, không phụ thuộc đường dẫn máy Host.
- Cùng truy vấn cho snapshot, trang trước/sau và cập nhật theo cursor. SSE báo thay đổi theo quyền, mất kết nối thì tiếp tục từ cursor bền vững hoặc nạp lại có giới hạn. Chặn sự kiện cũ làm sống lại tin đã thu hồi. Dấu đã đọc riêng từng Sale chỉ tiến lên tới tin thực sự hiển thị. Tìm kiếm và xem trước không đánh dấu đã đọc.
- Bridge trả danh sách thao tác theo kênh, tài khoản, vai trò và từng tin kèm lý do bị chặn. Kiểm tra lại khi thao tác. Phân biệt xóa khỏi màn hình cá nhân, xóa ở phía tài khoản Zalo dùng chung và thu hồi với mọi người. Không dùng chung một nút mơ hồ. Ghi chú nội bộ không bao giờ đi ra ngoài.
- Lệnh thay đổi dữ liệu có mã chống trùng, ID đích, người thao tác và phiên bản cần kiểm tra. Kiểm tra STOP_ALL, trạng thái ACTIVE, stop_flag, quyền, phân công, phiên bản bàn giao, AccountLock và fencing trước khi thực thi. AI không ghi đè HUMAN_ACTIVE. Mất biên nhận sau khi gửi thì giữ UNCERTAIN, không gửi lại tự động. Phân biệt đã xếp hàng, nhà cung cấp xác nhận và đã đọc.

### 4.1. Phân quyền và danh tính

Giữ các vai trò hiện có trong `bridge/app/core/desk_collab.py`. Chức danh Quản lý dùng vai trò ADMIN với tập quyền phù hợp. Chưa thêm vai trò MANAGER riêng. OWNER và ADMIN đang có mặc định rộng. Phải rà lại quyền thực tế trước khi cấp tài khoản quản lý. Nhân viên mới dùng phạm vi tài khoản EXPLICIT. Không tự nâng các tài khoản cũ sang quyền rộng hơn.

| Nghiệp vụ | Điều kiện do Bridge kiểm tra |
| --- | --- |
| Xem danh sách, tìm, xem lịch sử, nhận SSE | Quyền view, tài khoản được phép, điều kiện phân công và nhóm ẩn |
| SĐT, avatar và tệp | view_phone cho số, read_attachments cho media. Áp dụng cả kết quả tìm kiếm, ảnh nhỏ và trích dẫn |
| Tra người dùng Zalo | Thêm lookup_zalo_phone mặc định tắt cho nhân viên chưa được cấp. Yêu cầu thêm view_phone và quyền trên nick nguồn |
| Gửi, trả lời, chuyển tiếp | send ở đích, quyền đọc ở nguồn, kiểm tra khả năng kênh, người phụ trách, phiên bản hội thoại và trạng thái gửi |
| Giao khách, AI, xuất dữ liệu | assign, ai, export là các quyền độc lập. Export vẫn phải lọc dữ liệu |
| QR và cấu hình kết nối | Tách quyền quản lý kết nối khỏi quyền tra người dùng và quyền nhắn tin. Ghi nhận người thao tác |
| Xóa phía tài khoản và thu hồi | Hai quyền mới độc lập, mặc định từ chối, có xác nhận phạm vi và kiểm tra tác giả/thời hạn theo kênh |

Mỗi lần đổi phiên, thu hồi quyền hoặc đổi máy chủ phải hủy tác vụ UI cũ, đóng luồng sự kiện cũ, xóa cache không còn được phép và chỉ khôi phục nháp đúng người, đúng máy chủ, đúng hội thoại. Không đưa ghi chú nội bộ vào trích dẫn gửi khách.

### 4.2. Giao diện lập trình dự kiến

Các đường dẫn dưới đây là hợp đồng đề xuất dưới `/api/inbox/v2`. Đối chiếu OpenAPI hiện có trước khi thêm. Hai ứng dụng dùng cùng route. Các route v1 và /api/chat cũ gọi lại cùng dịch vụ trong thời gian chuyển. Không cho client gọi trực tiếp API nội bộ của connector.

| API | Mục đích | Dữ liệu cần kiểm tra |
| --- | --- | --- |
| GET /bootstrap | Trả phiên, quyền, danh sách tài khoản và khả năng từng kênh | ID người dùng, phiên bản chính sách, trạng thái kết nối, phiên bản giao diện tối thiểu |
| GET /conversations | Danh sách, số đếm và bộ lọc | Cùng phạm vi quyền cho danh sách, số đếm, phân trang và tìm |
| GET /conversations/{id}/messages | Trang lịch sử, thay đổi hoặc đoạn quanh tin | before, after hoặc around loại trừ nhau. ID ổn định, cursor, has_more, cập nhật giao nhận |
| GET /conversations/{id}/search | Tìm trong lịch sử trung tâm | Đoạn trích đã lọc, ID đích và cursor. Không ghi chuỗi tìm nhạy cảm vào log |
| POST /conversations/{id}/read | Ghi mốc đã xem | ID tin cuối thực thấy và phiên bản, máy chủ suy người dùng từ phiên |
| POST /conversations/{id}/messages | Tạo yêu cầu gửi | request_id, văn bản, ID tệp, ID trích dẫn, phiên bản ngữ cảnh và bàn giao |
| POST /messages/{id}/actions | Cảm xúc, ghim, chuyển tiếp, thu hồi | Loại lệnh cho phép, tin nguồn, đích nếu cần, request_id, xác nhận và quyền |
| POST /zalo/phone-lookups và POST /zalo/open-conversation | Tra cứu rồi mở hội thoại | Nick nguồn và mã kết quả ngắn hạn thuộc đúng phiên |
| GET /operations/{id} | Đọc trạng thái lệnh khi mất kết nối | Chỉ người có quyền, không dùng polling để tự gửi lại |
| GET /events | Nhận SSE và tiếp tục sau gián đoạn | Cursor bền vững, phạm vi quyền, loại sự kiện và phiên bản thực thể |
| GET /groups/{id}/members và GET /media/{id} | Danh sách thành viên, ảnh và tệp | Quyền theo hội thoại, phân trang, giới hạn truy cập khi đổi quyền |

Ví dụ lệnh gửi giả lập. Máy chủ suy nick, loại đích và kết nối từ hội thoại được cấp quyền.

```json
{
  "request_id": "demo-request-01",
  "text": "Mình đã nhận được ảnh.",
  "reply_to_id": "msg_demo_12",
  "media_ids": [],
  "expected_context_version": 7,
  "expected_handoff_version": 3
}
```

Lần đầu trả trạng thái QUEUED cùng operation_id. Gửi cùng request_id và nội dung trả lại cùng kết quả trong đúng phạm vi người dùng và tài khoản. Cùng mã nhưng khác nội dung phải báo xung đột. Khi đổi người phụ trách, trả lỗi xung đột, giữ nháp và làm mới quyền. Phân biệt lỗi chưa xác thực, không đủ quyền, phiên bản cũ, kênh chưa hỗ trợ, giới hạn tần suất và connector ngoại tuyến.

### 4.3. Nhận tin, gửi tin và gián đoạn

1. Connector nhận dữ liệu, chuẩn hóa định danh theo tài khoản và ghi hàng đợi cục bộ trước khi chuyển Bridge. Khi Bridge chưa xác nhận, giữ sự kiện để gửi lại an toàn.
2. Bridge xác minh nguồn, chống trùng theo ID gốc trong đúng hội thoại, cập nhật tin và ghi sự kiện trong cùng giao dịch. Xác nhận sau commit. Bản phát lại được phép bổ sung metadata còn thiếu, không tăng chưa đọc, gọi AI hoặc tạo tin mới lần hai.
3. UI ghép snapshot và SSE theo ID, bỏ phiên bản cũ. Khi cursor hết hiệu lực, tải lại vùng được cấp quyền và giữ vị trí đọc, nháp. Không dựa vào đồng hồ máy Sale để xếp thứ tự.
4. Lệnh gửi đi qua kiểm tra và cấp lease. Nếu chưa gọi kênh và lỗi đã xác định, ghi lý do thất bại. Sau khi bắt đầu gửi mà kết quả không rõ, chuyển UNCERTAIN, chờ đối chiếu. Chỉ hiển thị đã gửi khi có bằng chứng kênh hoặc biên nhận hợp lệ theo loại thao tác.
5. Mất Mini PC thì UI báo ngoại tuyến và giữ nháp theo phạm vi. Không tự gửi khi nối lại. Khi connector mất phiên, chỉ nick bị ảnh hưởng bị chặn. Sau khi khôi phục DB, khóa gửi đến khi đối chiếu xong lệnh đang chạy.

## 5. Hai luồng mẫu phải chạy xuyên suốt ba giao diện

### Tìm tài khoản Zalo theo SĐT

1. Từ thanh tìm kiếm chọn **Tìm trên Zalo**, phân biệt với **Tìm trong CRM**. Nếu có nhiều tài khoản được phép, bắt buộc chọn tài khoản nguồn. Không tự dò lần lượt qua mọi nick.
2. Giao diện gửi POST tới API đề xuất `/api/inbox/v2/zalo/phone-lookups` với account_id, số và request_id. Bridge chuẩn hóa số, kiểm tra quyền tra cứu riêng, quyền xem SĐT, phạm vi tài khoản và trạng thái kết nối. Hạn mức theo nhân viên và tài khoản, không cho dò hàng loạt, không lưu số đầy đủ trong log.
3. Bridge chuyển yêu cầu đến đúng connector. Tách hàm hiện có `find_user_by_phone` khỏi giao diện native. Trả kết quả qua phiên của chính người yêu cầu với mã tra cứu ngắn hạn, không phát hồ sơ cho toàn bộ người xem SSE. Phân biệt không tìm thấy, bị giới hạn, chưa kết nối và không đủ quyền.
4. Người dùng bấm **Mở hội thoại**. Bridge xác thực lại mã tra cứu, người dùng, tài khoản và UID, dùng luồng ensure-thread đã kiểm tra để tạo hoặc lấy đúng một hội thoại PERSON. Không tự kết bạn, gửi tin hoặc hợp nhất khách. Hai Sale mở đồng thời không tạo trùng. Đổi tài khoản hoặc thu hồi quyền trong lúc đợi phải hủy kết quả.
5. Nghiệm thu trên Host, Sale và Web với cùng quyền bằng số giả lập. Thử thêm người bị giới hạn, tài khoản ngắt mạng, kết quả trễ và hai tài khoản cùng thấy một người.

### Tìm trong hội thoại

- Ctrl+F và biểu tượng kính lúp gọi cùng truy vấn theo conversation_id. Tìm nội dung, chú thích, tên tệp và người gửi, hỗ trợ tiếng Việt không dấu. Lọc quyền trước khi trả tổng số, đoạn trích và ảnh. Không lẫn ghi chú nội bộ hoặc tin đã thu hồi.
- Tìm trên lịch sử đã đồng bộ ở Mini PC, kể cả tin chưa có trên máy đang dùng. Phân trang ổn định, lấy đoạn lịch sử quanh message_id khi chọn kết quả. Tô sáng đúng tin hoặc ô ảnh, có nút về vị trí cũ. Giữ bản nháp và vị trí đọc. Hủy truy vấn khi đổi hội thoại.
- Nếu Mini PC còn thiếu lịch sử, nêu rõ phạm vi và cung cấp tải bù khi nguồn cho phép. Không tuyên bố tìm toàn bộ lịch sử Zalo khi chưa đủ dữ liệu. Đo truy vấn PostgreSQL trước khi lựa chọn chỉ mục, giữ test SQLite.

## 6. Phạm vi tính năng và thứ tự thực hiện

| Đợt | Việc chính | Điều kiện chuyển bước |
| --- | --- | --- |
| P0.1 — Chốt chuẩn | Kiểm kê từng nút và phím tắt native, Desk và Web. Dựng mẫu nhóm 4/5/9 ảnh, nhóm đông, khách cá nhân, nhiều nick, hội thoại khác kênh. Lập bảng quyền và thử WebView2. | Có ảnh chuẩn đã ẩn dữ liệu, ma trận từng chức năng và kết quả thử giao diện chung. Không thêm nút chuyển qua native. |
| P0.2 — Tách kết nối | Đưa phiên, nhận tin, đồng bộ nền, lease và biên nhận ra khỏi vòng vẽ. Hợp nhất dịch vụ đọc, thao tác và capability. | Đóng cửa sổ Host vẫn nhận tin ở Sale/Web. Không có hai bộ gửi. Thử ngắt kết nối trước/sau gửi. |
| P0.3 — Chứng minh một luồng | Triển khai tìm SĐT → mở hội thoại → xem lịch sử → trả lời → biên nhận trên cả ba, qua cùng API và giao diện. | Một hội thoại chuẩn, không tự gửi khi mở, một lệnh cho mỗi lần xác nhận gửi. Kiểm tra giới hạn quyền. |
| P0.4 — Dữ liệu và chat cơ bản | Đồng bộ bù tên, avatar, số thành viên, album và thứ tự. Danh sách, header, ngày giờ, cuộn, tìm tin lịch sử, đọc/chưa đọc, nháp, trích dẫn, ảnh và file. | Nhóm mẫu đúng tên và tổng. 4 ảnh thành 2×2, 5 ảnh theo bố cục gốc, 9 ảnh thành 3×3. Thử đảo thứ tự, cắt trang, mở từng ảnh, tìm tin cũ và tải lại. |
| P1.1 — Tương tác Zalo | Thanh rê chuột, menu chuột phải, cảm xúc và bỏ cảm xúc, trả lời, chuyển tiếp, sao chép, tải, ghim, lưu, xóa và thu hồi. Mention, sticker, video, thoại, kho ảnh/file/link, thành viên, thông báo và chỉ báo đang nhập. | Mọi thao tác thật có kiểm tra quyền, biên nhận hoặc ghi rõ phạm vi cục bộ. Các máy thấy thay đổi tương ứng. Không dùng nút giả hoặc bật tab khác. |
| P1.2 — Vận hành kiểu Pancake | Hàng đợi đa kênh, nhiều nick, thẻ, bộ lọc lưu, chưa đọc, chưa nhận, của tôi, quá SLA, phân công hàng loạt, cảnh báo hai Sale cùng trả lời, bàn giao AI, mẫu nhanh, ghi chú, lịch hẹn, CRM 360, tìm kho, báo giá, tạo đơn, giữ serial, giao hàng và KPI. | Cùng người dùng có cùng tập hội thoại, số đếm và thao tác. Không gửi ghi chú ra ngoài, không tạo hai đơn, không trộn khách khác kênh. Giá và tồn lấy từ CatalogAdapter. |
| P2 — Phần cần kiểm chứng riêng | Dịch, nhắc hẹn, in, kết bạn, quản trị nhóm, gọi thoại/video và chia sẻ thiết bị. Kiểm tra hỗ trợ của connector, quyền kênh, mic/camera và truyền âm thanh từ đúng máy Sale/Web. | Không coi việc bật cuộc gọi ở Mini PC là Sale gọi được. Lập ca thử hai đầu và nêu rõ phần bị giới hạn. Không đánh dấu hoàn tất khi thiếu chức năng đã cam kết. |
| Chuyển chính thức | Bật theo nhóm người dùng thử, gỡ giao diện native khỏi bản vận hành và bỏ các lệnh UI gọi trực tiếp worker. Thu gọn route cũ sau khi hết client phụ thuộc. | Cùng phiên bản giao diện và API trên ba nơi. Không còn đường tắt chat. Có thể quay lại phiên bản hộp thư tổng hợp trước đó mà không phát lại lệnh. |

Chi tiết từng gói công việc nằm trong [kế hoạch 87](87-unified-inbox-rollout.md). P0 là mức tối thiểu để thử nội bộ. Gỡ khung nhúng và nút chuyển ở bản thử ngay khi P0.3 chạy được. Giữ mã native làm đối chiếu ngoại tuyến trong quá trình chuyển. Không bỏ bộ kết nối đang giữ phiên. Không chờ đến cuối dự án mới kiểm tra Sale và Web.

## 7. Cách nghiệm thu và triển khai

- Mỗi tính năng theo dõi riêng cho Host, Sale, Web với các mức **chưa có**, **đã có UI**, **đã nối API**, **đạt offline**, **đạt trên tài khoản thử**, **bị giới hạn**. Không chấm phần trăm từ số nút.
- Cùng dữ liệu và quyền, chụp ở 1280×800, 1600×900 và độ phân giải thực của Mini PC. So vị trí, độ rộng, cắt chữ, ảnh, menu, phím tắt và thao tác chuột. So toàn bộ ID qua các trang, người gửi, nội dung, thứ tự, trích dẫn, ảnh, phản ứng và trạng thái. Tách chênh lệch hợp lệ theo người dùng khỏi lỗi đồng bộ.
- Bộ kiểm thử gồm Host chủ shop, Host đăng nhập Sale, hai Sale khác quyền và /inbox. Kiểm tra nhóm ẩn, thiếu quyền ảnh/SĐT, đổi nick, thu hồi quyền giữa phiên, reconnect, sự kiện lặp/đảo thứ tự, cắt album giữa trang, file thiếu, STOP_ALL, bàn giao AI và UNCERTAIN. Không xác nhận bằng khách thật.
- Đề xuất ngưỡng thử trên LAN sau khi đo đường cơ sở với ít nhất 100.000 tin, ba giao diện hoạt động đồng thời. P95 mở lịch sử đã đồng bộ dưới 1 giây, tìm trong hội thoại dưới 1 giây, sự kiện từ lúc Bridge ghi DB đến UI dưới 2 giây. Không gửi trùng, không lộ dữ liệu ngoài phạm vi. Báo riêng thời gian của nhà cung cấp.
- Trước khi chuyển dữ liệu, chạy đối chiếu chỉ đọc theo tài khoản, sao lưu, bổ sung schema tương thích, chạy bù từng trang có checkpoint. Không kích hoạt AI, không tăng chưa đọc hoặc gửi tin khi nhập lịch sử. Chỉ so sánh song song đường đọc. Chuyển đường ghi một lần theo tài khoản, dừng nếu sai đích, trùng hoặc thiếu biên nhận. Giữ nguyên lệnh chưa rõ kết quả để đối soát.
- Tài liệu cần cập nhật sau mỗi đợt gồm ma trận quyền, schema và phiên bản API, ảnh trước/sau, lệnh kiểm thử, kết quả theo từng giao diện, lỗi còn lại, hướng dẫn nâng cấp và quay lui. Không coi việc build thành công là bằng chứng ba nơi giống nhau.
