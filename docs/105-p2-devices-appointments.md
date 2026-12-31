# P2 · Thiết bị, nhắc hẹn và phiếu hẹn

Đợt 1 theo [kế hoạch 96](96-zalo-native-citilap-chat-architecture.md) và [ma trận 88](88-unified-inbox-parity.md). Bridge `7473835`, Desk `80fff43` cùng thay đổi cục bộ. Không thay đổi cấu hình AI, tài khoản thật hoặc quyền trên kênh.

## D01 · Kiểm tra thiết bị

Trong Web Inbox, mở **Tổng quan → Thử mic, camera và loa trên máy này**. Mic và camera cần HTTPS hoặc localhost và quyền trình duyệt. Địa chỉ HTTP qua LAN có thể không dùng được. Mic hiển thị mức tín hiệu. Camera hiện hình xem trước. Loa phát một tiếng bíp ngắn. Mỗi lần chỉ thử một thiết bị. Có thể bấm Dừng, đóng bảng, chuyển tab hoặc rời trang. Bộ hẹn giờ yêu cầu dừng sau 10 giây. Nếu quyền đến muộn sau khi hủy, ứng dụng giải phóng luồng vừa cấp. Không tạo tệp ghi âm, ảnh hay cuộc gọi.

Khi thu gọn Hồ sơ trên desktop, quay lại chat trên điện thoại hoặc đổi kích thước cửa sổ khiến bảng bị ẩn, Web dừng các track, đóng ngữ cảnh âm thanh và xóa hình xem trước. Mở lại bảng không tự bật thiết bị. Nếu trình duyệt cấp quyền cho lần thử cũ sau khi mở lại, Web vẫn dừng luồng đó.

Desk chỉ cho mở Zalo gốc, nhúng chat, đồng bộ điện thoại và gọi trực tiếp khi Host đang kết nối, đã tải thông tin phiên và Bridge xác nhận `is_master_token`. Quyền quản trị hoặc quyền xem và gửi riêng lẻ không đủ. Khi Desk phát hiện mất quyền, giao diện trở về Omnichannel, bỏ lệnh giao diện đang chờ và yêu cầu kết thúc cuộc gọi đang mở. Luồng relay nền vẫn xử lý các tác vụ đã được Bridge giao theo cơ chế riêng.

Gọi từ hội thoại vẫn kiểm tra lại tài khoản, kết nối, trạng thái dừng, người nhận và quyền. Kết nối quản lý phải có mức `safe` hoặc `full`. Cuộc gọi trực tiếp của phiên chủ trên Host dùng thiết bị Host. Desk Sale không chuyển cuộc gọi sang Host.

### Kiểm thử quyền riêng tư D01 · 31/12/2026

- Web đạt 1/1 ca Chromium với `tests/test_phase15_in_context_sales_tools.py -k browser` (9 ca ngoài bộ lọc). Kiểm tra thu gọn Hồ sơ, quay lại chat, đổi chiều rộng xuống 390 px và cấp quyền muộn bằng luồng giả. Node và Ruff đạt.
- Desk đạt 79/79 ca headless gồm `desk_p2_devices` (5), `desk_p3_1_host_client_separation` (5), `desk_safety` (20), `desk_ui_transport_regressions` (31) và `desk_zalo_chat_ui` (18). Kiểm tra nút mở Zalo gốc, lệnh đồng bộ chờ, thu hồi phiên và nút gọi lại. Kiểm thử chỉ quan sát giao diện và hàng đợi giả.

**Chưa nghiệm thu hai đầu.** Khi có hai thiết bị và tài khoản thử, chọn đúng mic và loa trên từng máy, kiểm tra âm thanh hai chiều, bật rồi tắt camera, từ chối quyền, ngắt mạng và kết thúc từ mỗi đầu. Xác nhận không còn âm thanh, đèn camera hay phiên gọi sau khi dừng. Ghi riêng kết quả từng đầu. Không gọi khách để thử.

## D02 · Xem trước bản dịch, 31/12/2026

Trước đợt này, chọn ngôn ngữ trên Zalo gốc có thể gửi ngay nội dung tới MyMemory trong tham số `q` của URL. Lỗi HTTP có thể kèm URL. Kết quả được ghép vào tin theo ID hội thoại và ID tin, chưa kiểm tra đầy đủ tài khoản và nội dung hiện tại.

| Bề mặt | Phạm vi hiện tại | Bằng chứng và giới hạn |
|---|---|---|
| Desk Host, Zalo gốc toàn màn hình | Chọn **Dịch tin nhắn** để xem nguyên văn, cặp ngôn ngữ và thông báo chia sẻ. Chỉ nút **Đồng ý gửi tin này tới MyMemory để dịch** mới cấp quyền cho một yêu cầu. **Hủy** không tạo yêu cầu. | Đã thử egui không giao diện với hàm dịch giả. Chưa gọi MyMemory, chưa kiểm chứng độ chính xác, hạn mức hoặc khả năng phục vụ từng cặp ngôn ngữ. |
| Bridge | Hợp đồng hội thoại trả `capabilities.translate=false` và `translate_block_reason=NO_APPROVED_PROVIDER`. | Chưa có dịch vụ dịch được duyệt cho hội thoại quản lý. Không mở API dịch, không dùng AI hoặc MyMemory thay thế. |
| Web Inbox | Nút **Dịch** cạnh Sao chép bị vô hiệu hóa và giải thích lý do khi trỏ chuột. | Chromium kiểm tra trạng thái nút và việc bấm không tạo yêu cầu. |
| Desk quản lý, Sale và chat nhúng | Không cấp quyền dịch qua Host. Menu Desk quản lý vô hiệu hóa dịch khi có thao tác sao chép văn bản. | Kiểm thử điều kiện quyền Native. Chưa nghiệm thu giao diện trên máy Sale thật. |

**Giới hạn nguồn.** Chỉ phiên master Host đang hoạt động, đúng tài khoản Zalo, tin đến dạng văn bản trong chat một người, tối đa 450 byte UTF-8. Không dịch nhóm, chat ẩn, chat tự xóa, ghi chú nội bộ, tin thu hồi, trích dẫn hoặc tệp. Mã ngôn ngữ được chấp nhận gồm `vi/en/zh/ja/ko/fr/es/de/ru`. Tự nhận diện chỉ đoán ngôn ngữ nguồn tại máy. Mã ngoài danh sách hoặc cặp trùng nhau không tạo yêu cầu.

**Quyền riêng tư.** MyMemory là bên thứ ba. Khi đồng ý, dịch vụ nhận văn bản và cặp ngôn ngữ trong URL HTTPS và có thể lưu URL cùng địa chỉ IP. Bộ lọc chặn một số dấu hiệu như liên kết, địa chỉ email, chuỗi có từ sáu chữ số và tham số xác thực. Người dùng vẫn cần kiểm tra nội dung nhạy cảm trước khi đồng ý. Ứng dụng dùng máy khách HTTP riêng, không chuyển tiếp cookie Zalo, không theo chuyển hướng và không hiển thị lỗi HTTP thô. Đóng hộp thoại sau khi gửi không thu hồi được dữ liệu đã tới dịch vụ.

Bản dịch chỉ hiện trong hộp thoại. Tin gốc không đổi, không ghi bản dịch vào lịch sử hoặc bộ nhớ đệm hội thoại và không tạo lệnh gửi khách. Đổi nguồn, đổi tài khoản, mất quyền hoặc đóng hộp thoại khiến kết quả cũ không còn được hiển thị. Mỗi yêu cầu có kênh nhận riêng.

### Kiểm thử ngoại tuyến

Từ `desk`, 7/7 ca đạt với dữ liệu giả, gồm đồng ý một lần, hủy, đổi nguồn, thu hồi quyền, từ chối nội dung không hỗ trợ, phản hồi lỗi và kết quả đến sai thứ tự. Khóa ứng dụng đóng hộp thoại ngay. Khi Desk nhận `STOP_ALL`, các yêu cầu dịch đang chờ mất hiệu lực kể cả khi cờ sau đó được gỡ. Phần phân tích phản hồi dùng JSON giả. Đường HTTP được rà soát qua mã nguồn, chưa thử qua mạng.

```powershell
cargo test -j 3 --offline --locked --lib translation
```

Từ `bridge`, ca Chromium và hợp đồng Bridge đạt 1/1, 5 ca ngoài bộ lọc. Ruff và Node đạt.

```powershell
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider --tb=short -rs tests/test_p11_read_copy_browser.py -k readonly_revalidates
.venv/Scripts/ruff.exe check --no-cache app/autosale/inbox_projection.py tests/test_p11_read_copy_browser.py
node --check app/web/static/app.js
```

Chưa nghiệm thu kết bạn, quản trị nhóm, gọi thoại hoặc video hai đầu trên thiết bị thật. Không triển khai trong đợt này.

## D02 · Hai thao tác nội bộ

| Thao tác | Cách dùng và giới hạn |
|---|---|
| Nhắc hẹn | Mở lịch của hội thoại trong **Chốt đơn**. Web và Desk hiểu giờ nhập không kèm múi giờ là giờ Việt Nam. Desk cũng nhận RFC 3339 có độ lệch giờ. Hiện đếm ngược từ 30 phút trước hẹn, báo đến giờ trong phút đầu rồi báo quá hẹn tối đa 24 giờ. Chỉ cập nhật khi đang xem dữ liệu đã tải. Không có thông báo nền khi đóng ứng dụng. |
| In phiếu | Trên Web, mở lịch đang chờ của chính hội thoại đã chọn. **In phiếu hẹn** cần quyền xuất dữ liệu. Web đọc lại lịch, đối chiếu nguồn, phiên bản, trạng thái và quyền. Phiếu chỉ gồm tiêu đề, mục đích, giờ và địa điểm đã áp dụng quyền xem số điện thoại. Không in lịch sử chat hoặc ghi chú. Chưa tích hợp in trực tiếp trên Desk. |

Lịch mới ưu tiên trước lịch đã hoàn tất khi lấy tối đa 30 bản ghi. Lịch sai tài khoản nguồn bị loại trước khi giới hạn. Hoàn tất và hủy dùng phiên bản đã tải, không gửi tin cho khách. Mốc UTC đã lưu từ trước được giữ nguyên. Nếu Web cũ từng lưu giờ Việt Nam như UTC, cần đối chiếu lịch gốc trước khi sửa từng trường hợp.

## Kiểm thử đồng thời cập nhật lịch hẹn · 31/12/2026

Trước khi sửa, hai phiên SQLAlchemy độc lập cùng đọc phiên bản 1 trên một tệp SQLite tạm. Cả hai yêu cầu hủy và hoàn tất đều trả thành công với phiên bản 2. Sau khi đưa ID lịch, hội thoại, tài khoản và phiên bản vào điều kiện cập nhật nguyên tử, chỉ một yêu cầu thành công. Yêu cầu còn lại nhận 409 `APPOINTMENT_VERSION_CONFLICT` với phiên bản hiện tại là 2. Trạng thái, địa điểm và ghi chú đều thuộc yêu cầu thắng. Chỉ có một bản ghi audit và một sự kiện đồng bộ.

Từ Bridge, chạy `.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider -rs --tb=short tests/test_p2_appointments.py tests/test_p2_appointments_postgres.py`. Hai ca SQLite đạt. Ca PostgreSQL bị bỏ qua vì chưa cấu hình cơ sở dữ liệu thử cô lập trong phiên này. Chạy riêng `test_sqlite_concurrent_appointment_update_has_one_winner` thêm 10 lần, cả 10 lần đạt. Gemini Neon Medium chạy lại độc lập 2/2 ca SQLite. Ruff đạt. Pytest có một cảnh báo Starlette về TestClient.

## Kiểm thử đợt 1 trước bản sửa đồng thời

Ngày 31/12/2026, Astra và Gemini Neon Medium xác minh độc lập phần ngoại tuyến. Cả ba lưu ý vòng đầu đã được xử lý. Các lần chạy lại cùng ca chỉ tính một lần.

| Phạm vi | Kết quả |
|---|---|
| Bridge, SQLite và Chromium | 25/25. Chạy lại riêng ca Chrome sau thay đổi cuối cũng đạt. Thử từ chối quyền, cấp quyền muộn, đổi tab, tự dừng 10 giây, thay nút khi đang kiểm tra quyền in và thu hồi quyền in. |
| PostgreSQL 16.16 cô lập | 1/1. Kiểm tra ưu tiên lịch, giới hạn 30 bản ghi, lọc sai tài khoản, che số, trạng thái tài khoản và xung đột phiên bản. Container tạm đã dừng. |
| Desk | 61/61 trong bốn bộ bên dưới, gồm kiểm tra từ chối gọi khi thiếu quyền hoặc kết nối chỉ đọc. |
| Kiểm tra mã | Ruff trên các tệp Python liên quan và kiểm tra cú pháp JavaScript đều đạt. |

Từ Bridge, dùng token giả và Chrome với thiết bị giả cùng âm thanh tắt. Ca in thay hộp thoại máy in bằng hàm kiểm tra nội dung.

```powershell
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider -rs tests/test_p2_appointments.py tests/test_phase15_in_context_sales_tools.py tests/test_p12_sales.py tests/test_phase17a_web_sale_rbac.py
node --check app/web/static/app.js
```

Chạy riêng `test_p2_appointments_postgres.py` theo [quy trình 95](95-p04-postgres.md). Từ Desk với CMake trong PATH chạy

```powershell
cargo test -j 3 --offline --locked --test desk_p2_devices --test phase15_in_context_sales_tools --test desk_safety --test desk_ui_transport_regressions
```

Chưa kiểm chứng phần cứng, máy in thật, gọi hai đầu, dịch, kết bạn, quản trị nhóm hay tự động hóa AI mở rộng. Đợt này chưa triển khai lên máy vận hành.

Xem thêm [tài liệu 106](106-p2-ai-autonomy-visibility.md) cho lát P2 hiển thị trạng thái tự chủ AI và số đề xuất chờ duyệt theo tài khoản (chỉ đọc).
