# 87 — Kế hoạch triển khai hộp thư hợp nhất

**28/12/2026 · Đang thực hiện P0.1.** Đã rà soát mã, lập ma trận ban đầu và chạy kiểm thử nền. Chưa thay đổi luồng vận hành. Xem [kiến trúc 86](86-unified-inbox-zalo-pancake.md), [ma trận 88](88-unified-inbox-parity.md) và [cách chạy hệ thống cũ](85-mini-pc-run-and-chat-review.md).

## 1. Kết quả cần bàn giao

Một gói Desk cho Windows và một địa chỉ /inbox. Chọn cùng tài khoản và cùng hội thoại cho cùng kết quả theo quyền. Server có thể khởi động và hoạt động khi không có cửa sổ Desk. Mỗi tài khoản Zalo chỉ có một dịch vụ giữ phiên. Người vận hành có thể kiểm tra tình trạng và khôi phục từ bản sao lưu mà không phát lại tin đã gửi.

**Mốc mở thử nội bộ** là cuối P0.4. **Mốc thay thế bản cũ** phụ thuộc vào các ca bắt buộc ở tài liệu 88. Không dùng thời gian đã bỏ ra làm tiêu chuẩn phát hành.

## 2. Trình tự và nguồn lực

Ước lượng sơ bộ cho một người triển khai tuần tự, theo ngày công tập trung, đã gồm viết kiểm thử từng đợt. Không gồm thời gian chờ tài khoản thử, mua thiết bị, xác nhận nghiệp vụ hoặc xử lý giới hạn bên cung cấp. Ước lượng lại sau thử nghiệm WebView2 và tách worker. Đây chưa phải lịch cam kết.

| Mốc | Ngày công | Phụ thuộc | Bàn giao |
| --- | ---: | --- | --- |
| P0.1 | 3–5 | Bắt đầu ngay | Kiểm kê, bộ mẫu, bản thử UI Web/Desk và kết luận WebView2 |
| P0.2 | 6–10 | Kiểm kê trạng thái phiên | Dịch vụ connector chạy độc lập, đường đọc và quyền chung |
| P0.3 | 4–7 | P0.1 và P0.2 | Một luồng tìm SĐT đến biên nhận, chạy từ ba điểm truy cập |
| P0.4 | 6–10 | P0.3 | Nhóm, ảnh, lịch sử, tìm kiếm, nháp và đồng bộ đủ để thử nội bộ |
| P1.1 | 7–12 | P0.4 | Thao tác tin nhắn, nhóm và media theo chuẩn Zalo |
| P1.2 | 5–9 | P0.4 và hợp đồng quyền | Phân công, AI, CRM và đơn hàng theo luồng Pancake |
| P2 | Ước lượng sau thử nghiệm | Khả năng kênh, quyền và thiết bị | Gọi hai đầu, chức năng phụ thuộc thiết bị và kênh |
| Chuyển chính thức | 3–5 | Các ca bắt buộc đạt | Bản cài, phục hồi, giám sát và tắt đường chat cũ |

Đến thử nội bộ dự kiến **19–32 ngày công**. Tổng các phần đã ước lượng là **34–58 ngày công**, chưa gồm P2. Đợt sau chỉ nhận việc khi có bằng chứng hoàn thành điều kiện đầu vào. Không phát triển app mobile riêng trong các mốc này.

## 3. Việc thực hiện ngay

| Thứ tự | Công việc | Trạng thái và bước kiểm tra |
| --- | --- | --- |
| 01 | Ghi nhận mã hiện có, cấu hình vai trò, hai API và nhánh native | Đã rà soát. Xem mục 2 của tài liệu 86 và mục 7 dưới đây |
| 02 | Lập ma trận và chạy bộ hồi quy giới hạn | Đã có mốc đầu ở tài liệu 88. Chưa so đầy đủ từng menu trên ứng dụng chạy thật |
| 03 | Tạo dữ liệu hoàn toàn giả lập từ các tình huống kiểm thử Desk và Web | Đã có fixture F01–F10, ảnh SVG giả và đáp án ID trong [bản thử cloud 89](89-p01-cloud-preview.md). F07–F10 chưa nghiệm thu nghiệp vụ |
| 04 | Dựng trang thử của hộp thư dùng chung với bộ mẫu, mở trong trình duyệt và vỏ Desktop thử riêng | Đã có một module UI và vỏ WebView2 thử riêng, server loopback; chưa chạy WebView2 Windows |
| 05 | Kiểm tra UI, DPI, IME, clipboard, giới hạn điều hướng và tải tệp | Có test Chromium/CI; cần chạy lại do cloud thiếu browser, cần Windows thật và ảnh so sánh |
| 06 | Chốt phiên bản hợp đồng, phạm vi quyền và sơ đồ tiến trình | Có phiên bản fixture thử; chưa chốt hợp đồng API/quyền trước khi đủ cổng P0.1 |

### P0.1 — Chuẩn giao diện và thử vỏ Desk

- Phụ trách UI và kiểm thử. Lấy mẫu từ `desk/tests/desk_zalo_chat_ui.rs`, `desk/tests/visual/group.rs`, `bridge/tests/test_zalo_desk_parity_p0_p1.py`. Ghi expected ID độc lập với hàm đang kiểm tra. Dùng tên và ảnh giả.
- Tách thử danh sách, tiêu đề, album, thanh thao tác và CRM thành module Inbox dưới `bridge/app/web`. Dùng cùng HTML/CSS/JS và dữ liệu giả cho cả hai bề mặt. Không nhân đôi nghiệp vụ trong vỏ Desk. Có thể chạy thử phía sau cờ tắt mặc định.
- So cửa sổ 1280×800, 1600×900 và màn Mini PC ở 100%, 125%, 150%. Thử gõ “điện thoại”, Enter khi IME chưa hoàn tất, kéo thả, dán ảnh, tải cả album, mất kết nối và mở lại. URL ngoài đi ra trình duyệt, không được truy cập giao diện hệ điều hành của ứng dụng.
- **Đạt** khi khung chat có cùng thứ tự, vị trí menu, vận hành bàn phím và kết quả ở hai môi trường, không cắt nút hay gửi sớm. Nếu WebView2 chưa đạt thì tiếp tục thử vỏ khác với cùng UI Web. Giữ bản vận hành hiện có.

### P0.2 — Tách dịch vụ và hợp nhất nghiệp vụ

1. **Rust.** Kiểm kê khởi tạo và khóa tại `desk/src/main.rs`, trạng thái nền trong `gui/citilap_desk.rs` và `gui/worker.rs`. Tách vòng nhận tin, hàng đợi bền vững, gửi sự kiện, lease và trả biên nhận khỏi `egui::Context`. Chuyển đầu vào từ thao tác GUI thành lệnh có kiểu. Giữ nguyên xử lý giao thức, thông tin đăng nhập và cơ chế khóa. Thử với phiên giả trước.
2. **Bridge.** Tách `fetch_message_history` khỏi `bridge/app/api/routes_ops.py` thành dịch vụ core để routes_desk, routes_ops và v2 cùng dùng. Chuẩn hóa principal Web/Desk thành danh tính nhân viên có phạm vi quyền. Dùng lại `desk_collab.py`, `desk_reads.py`, `desk_sync.py` và `engine.py`. Không gán quyền chủ shop cho Web để giải quyết thiếu quyền.
3. **Điều phối.** Mỗi tài khoản có một chế độ gửi. Từ chối lease hoặc biên nhận sai tài khoản, phiên, đích hoặc thế hệ khóa. Kiểm tra cả khi thu hồi quyền giữa lúc nhận lệnh và thực thi. Tạo cảnh báo khi hàng đợi bị nghẽn hoặc có lệnh sai đích liên tiếp. Không sửa đích tự động.
4. **Vận hành.** Mở rộng `infra/minipc/start_minipc_stack.ps1` và script dừng, kiểm tra hiện đang tách API và worker. Bổ sung tiến trình connector với giám sát độc lập, khóa đơn phiên và khởi động lại có giới hạn. Kiểm tra tài khoản chạy nền truy cập được đúng hồ sơ mà không sao chép session. Cửa sổ QR chỉ là thao tác quản trị cần thiết.
5. **Đạt** khi tắt Desk, connector thử vẫn nhận tin và trả biên nhận cho Web, mở lại Desk không khởi tạo phiên thứ hai. Tắt Bridge giữa ACK, dừng worker ở SENDING, khởi động lại connector và thử lease cũ. Không mất sự kiện đã nhận, không gửi trùng.

### P0.3 — Luồng xuyên suốt đầu tiên

- Tạo contract test trước cho `phone-lookups`, `open-conversation`, lịch sử, gửi và trạng thái lệnh theo mục 5 tài liệu 86. Khởi đầu bằng connector giả trả UID cố định trên từng tài khoản. Chuyển `WorkerCmd::LookupPhone` sang đầu vào dịch vụ dùng lại `find_user_by_phone`.
- Một thanh tìm kiếm có hai lựa chọn riêng là **Tìm trong CRM** và **Tìm trên Zalo**. Người dùng chọn nick trước khi tra. Màn kết quả cho phép mở hội thoại, không gửi tự động. Kiểm tra tính duy nhất trong giao dịch khi hai người mở đồng thời.
- Trên bản thử, bỏ nút Zalo gốc, Chat Zalo gốc, chuyển tab, lối tắt từ menu và đường gửi trực tiếp từ UI. Tách phần quyền quản lý kết nối khỏi toolbar. Không cho Sale gọi endpoint nội bộ của connector.
- **Đạt** khi 3 điểm truy cập dùng cùng route, cùng tài khoản thử và cùng ID hội thoại. Một lần bấm gửi có đúng một lệnh, một lần thực thi và biên nhận khớp. Thử thu hồi quyền trong lúc chờ, hai nick cùng SĐT, double click, mất phản hồi và đăng nhập lại.

### P0.4 — Nhóm, ảnh và tìm kiếm

- Dùng migration mới tương thích mã cũ nếu thiếu trường dữ liệu. Không sửa migration nền. Tách tên nguồn khỏi biệt danh CRM. Số thành viên không rõ phải cho phép rỗng. Lưu phiên bản nguồn, ID ảnh, album, vị trí và tổng. Không ghi đè tên khách đặt riêng.
- Kiểm kê chỉ đọc theo kết nối trước khi nhập bù. Đếm tên tạm, nhóm thiếu tổng, album thiếu vị trí, tệp không còn và ID trùng. Nhập bù theo trang có checkpoint, giới hạn tải và dừng được. Chạy lại cùng trang phải không thay đổi số tin, số chưa đọc, lịch sử AI và lệnh gửi.
- Tìm toàn bộ lịch sử được phép trên Server. Trả kết quả quanh ID, nối trang không mất neo cuộn. Kiểm tra sửa, thu hồi và thay đổi quyền ở kết quả tìm. Tên file và ảnh xem trước áp dụng quyền như khi tải.
- **Đạt** khi danh sách, tiêu đề, CRM và kết quả tìm thống nhất, kể cả sau khi tắt Desktop. Kiểm tra album 4/5/9 ảnh, trang cắt giữa album, thứ tự đảo, thiếu ảnh, trùng sự kiện, trích dẫn vào ô giữa và hai người cùng tên.

### P1 và P2 — Hoàn thiện theo ma trận

- **P1.1** triển khai theo thứ tự đọc và sao chép → trả lời và chuyển tiếp → cảm xúc → ghim và lưu → thu hồi và xóa. Mỗi thao tác có quyền, kiểm tra đích, trạng thái chờ, phản hồi và sự kiện cập nhật. Chuyển tiếp chỉ đến hội thoại được phép và phải xác nhận nick nhận. Không dùng thao tác xóa thật để thử trên khách.
- **P1.2** tái sử dụng bộ lọc, phân công, nhãn, CRM và đơn hàng. Kiểm tra bằng hai nhân viên nhận cùng khách, đổi người lúc AI đang soạn, mất kết nối khi xác nhận đơn, bán cùng serial và trả lời cùng lúc. Đối chiếu quyền, số đếm và ID nghiệp vụ với CitiLap Admin.
- **P2** thử riêng từng kênh, quản trị nhóm, gọi thoại/video và thao tác cần thiết bị. Cuộc gọi phải dùng mic, loa và camera trên đúng máy nhân viên. Nếu không hỗ trợ, ghi rõ giới hạn và điều kiện thay đổi phạm vi. Không nghiệm thu bằng việc khởi động cuộc gọi trên máy chủ.

## 4. Chuyển đổi và quay lui

| Lúc thực hiện | Việc phải làm | Dừng hoặc quay lui |
| --- | --- | --- |
| Trước thay đổi | Chụp phiên bản, sao lưu DB, kho media và cấu hình theo quy trình bảo mật. Thử khôi phục ở môi trường cách ly, giữ chặn gửi. Ghi mốc cursor, phiên và lệnh đang chạy | Không chuyển nếu chưa khôi phục thử hoặc không xác định được chủ phiên |
| Thử song song | Đọc cùng snapshot qua API cũ và mới, so ID bằng dữ liệu đã che. Không nhân đôi lệnh ghi | Sai quyền, sai đích, trùng tin hoặc chênh số chưa đọc chưa giải thích được thì dừng |
| Chuyển một tài khoản thử | Tạm ngừng cấp lệnh, đợi lệnh đang gửi kết thúc hoặc chuyển đối soát, dừng chủ phiên cũ, cấp thế hệ khóa mới, khởi động connector mới | Nếu không khỏe, dừng chủ mới trước khi trả quyền cho chủ cũ. Không phát lại SENDING hoặc UNCERTAIN |
| Thử nội bộ | Mở bản mới cho Owner rồi hai Sale thử. Theo dõi một ca làm việc và một lần khởi động lại có kiểm soát | Tắt cờ giao diện mới hoặc quay lại bản tổng hợp ổn định. Không bật lại hai bộ gửi |
| Mở rộng | Theo từng tài khoản và nhóm người dùng. Ghi phiên bản UI/API/connector. Cập nhật shortcut, bộ cài và hướng dẫn | Giữ route tương thích cho client cũ đến khi hết sử dụng. Chỉ dọn mã cũ sau mốc phục hồi đã xác nhận |

Sự cố lộ dữ liệu sai quyền, gửi nhầm nick, gửi trùng, mất tin hoặc tạo hai đơn đều chặn phát hành. Không dùng khôi phục toàn bộ DB làm cách quay lui UI thường lệ vì có thể mất tin mới. Dùng migration bổ sung và bản tương thích ngược.

## 5. Vận hành Mini PC

- Chủ hệ thống chịu trách nhiệm nguồn điện, UPS, dung lượng trống, giám sát kết nối và phục hồi. Tách kiểm tra API, worker, từng phiên connector, PostgreSQL và kho ảnh.
- Theo dõi tuổi heartbeat, độ trễ đồng bộ, backlog và tuổi lệnh cũ nhất, UNCERTAIN, tỉ lệ tải ảnh lỗi, thời điểm backup và kết quả thử phục hồi. Cảnh báo vận hành chỉ có mã sự cố, không chứa tin, số điện thoại, QR hoặc token.
- Đối chiếu `infra/minipc/backup_321_nightly.ps1` và `register_nightly_backup_task.ps1` trước khi bổ sung. Kiểm tra có bản sao ngoài máy, đủ DB và media, diễn tập phục hồi. Sự tồn tại của script không chứng minh đã có bản sao dùng được.
- Mục tiêu đề xuất để đo trong thử nghiệm là phục hồi dịch vụ trong 2 giờ, mất tối đa 24 giờ dữ liệu từ backup nếu hỏng toàn bộ máy. Nếu cần ngưỡng chặt hơn, bổ sung lưu nhật ký PostgreSQL và sao chép tệp tăng dần trước khi nhận cam kết. Đo riêng khả năng lấy bù từ kênh.

## 6. Kiểm soát phạm vi

Mỗi gói có một thay đổi có thể quay lui, một bộ kiểm thử, số liệu trước/sau và điều kiện chấp nhận. Không đổi cơ chế mã hóa, tự đăng xuất Long Citilap, nhập dữ liệu thật vào fixture hay gửi khách để kiểm thử. Thử tích hợp thật chỉ bằng tài khoản thử nội bộ được phép. Giữ riêng dữ liệu cá nhân, thay đổi chưa commit và thư mục con ngoài phạm vi.

## 7. Mốc kiểm thử trước chuyển đổi

Ngày 28/12/2026. Repo chính `86fb1df`, repo desk `2fbeaf4`, cả hai có thay đổi cục bộ. Kết quả đo trên workspace, không đại diện cho checkout sạch của hai commit này.

```powershell
Push-Location bridge
.\.venv\Scripts\python.exe -B -m pytest -q tests/test_desk_history.py tests/test_desk_durable_sync.py tests/test_desk_zalo_sync.py tests/test_zalo_desk_parity_p0_p1.py tests/test_ci02_zalo_send_uncertainty.py
Pop-Location
Push-Location desk
cargo test --locked --offline --no-fail-fast --test desk_p3_1_host_client_separation --test desk_zalo_chat_ui --test desk_p1_list_replay --test desk_p1_p2_sync --test desk_safety --test desk_layout
Pop-Location
```

| Phạm vi | Kết quả |
| --- | --- |
| Bridge, 5 tệp | 50 đạt. Một cảnh báo Starlette TestClient liên quan httpx |
| Desk, 6 bộ | 64 đạt. Lần lượt theo tên bộ là layout 7, list replay 4, sync 12, tách Host/Client 5, safety 20, chat UI 16 |
| Chưa đo | WebView2, UI thật trên hai máy và trình duyệt, tiến trình nền độc lập, dữ liệu thật, PostgreSQL nhiều người dùng, cuộc gọi và thử phục hồi |

Đây là bộ hồi quy giới hạn. Khi chuyển giao diện, giữ các kiểm thử bảo vệ quyền và chống gửi trùng. Thay các kiểm thử đòi hỏi phải tồn tại hai chế độ UI bằng kiểm thử hành vi tương đương trước khi gỡ mã.
