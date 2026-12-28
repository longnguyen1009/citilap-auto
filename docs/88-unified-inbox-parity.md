# 88 — Ma trận chức năng và nghiệm thu hộp thư hợp nhất

Ngày 28/12/2026 · Bản kiểm kê ban đầu của [kế hoạch 87](87-unified-inbox-rollout.md). Đối chiếu [kiến trúc 86](86-unified-inbox-zalo-pancake.md). Mỗi hàng là một yêu cầu dùng chung. H là Desk trên Mini PC, S là Desk trên máy Sale, W là /inbox. Ba cột ghi nhận **hiện trạng mã nguồn**, chưa xác nhận bằng tài khoản thật.

- **Có mã** nghĩa là đã thấy đường xử lý liên quan, chưa chứng minh đáp ứng toàn bộ điều kiện.
- **Một phần** nghĩa là đã biết thiếu một phần của yêu cầu.
- **Gốc** nghĩa là phụ thuộc cửa sổ, phiên hoặc worker riêng của Host. Đây là khoảng trống phải xử lý.
- **Chưa rõ** nghĩa là cần kiểm tra sâu hơn. **Chưa có** áp dụng khi thiếu đường xử lý chung đã xác định.
- **Chặn** là điều kiện bắt buộc để chuyển chính thức. P2 cần bằng chứng khả thi riêng, không tự tính là đạt.

## 1. Bảng đối chiếu

| Mã | Đợt | Nghiệp vụ | H | S | W | Điều kiện đạt với cùng quyền |
| --- | --- | --- | --- | --- | --- | --- |
| A01 | P0.1 | Một UI, một ô soạn | Một phần | Một phần | Một phần | Cùng gói giao diện, không chuyển tab native, giữ CRM |
| A02 | P0.1 | Bàn phím, DPI, clipboard | Có mã | Có mã | Chưa rõ | Không cắt menu, không gửi khi ghép dấu, dán đúng một ảnh |
| A03 | P0.2 | Nhân viên và phạm vi nick | Có mã | Có mã | Có mã | Đăng nhập Sale ở Mini PC không được nâng quyền |
| A04 | P0.2 | Tắt UI vẫn đồng bộ | Gốc | Một phần | Một phần | Đóng tất cả Desk, Web vẫn nhận, connector thử vẫn xử lý |
| A05 | P0.2 | Khôi phục sau gián đoạn | Có mã | Có mã | Có mã | Không lặp tin hoặc lệnh, giữ đúng mốc đọc từng người |
| A06 | P0.2 | QR và trạng thái kết nối | Gốc | Chưa rõ | Một phần | Quản trị tách khỏi chat, không chuyển session sang Sale |
| A07 | P0.3 | Tìm số đã lưu trong CRM | Có mã | Có mã | Có mã | Chỉ tìm trong phạm vi được phép, che SĐT đúng quyền |
| A08 | P0.3 | Tra tài khoản Zalo chưa liên hệ | Gốc | Chưa có | Chưa có | Chọn nick rõ ràng, tra đúng một nick, không nhắn hoặc kết bạn |
| A09 | P0.3 | Mở chat từ kết quả tra | Gốc | Chưa có | Chưa có | Hai người cùng mở nhận cùng ID, hết hạn phải tra lại |
| A10 | P0.3 | Gửi và biên nhận | Một phần | Có mã | Có mã | Một request_id chỉ gửi một lần, mất biên nhận phải đối soát |
| A11 | P0.4 | Tên, thành viên, avatar nhóm | Gốc | Một phần | Một phần | Khớp tên và tổng chính thức, không ghi đè biệt danh CRM |
| A12 | P0.4 | Album, tải cả bộ, xem ảnh | Một phần | Một phần | Một phần | Đúng từng ô và thứ tự kể cả qua biên trang |
| A13 | P0.4 | Tìm tin và nhảy đến kết quả | Một phần | Một phần | Chưa rõ | Tìm được tin ngoài trang đầu, có dấu hoặc không dấu |
| A14 | P0.4 | Mốc đọc và tin mới | Có mã | Có mã | Có mã | Không đánh dấu khi chỉ tìm kiếm, không đẩy người đang xem lịch sử xuống cuối |
| A15 | P0.4 | Trích dẫn và bản nháp | Một phần | Một phần | Một phần | Nhảy đúng ID, không lẫn nháp khi đổi nick hoặc đổi người dùng |
| A16 | P0.4 | Tải ảnh và file | Có mã | Có mã | Có mã | Thu hồi quyền chặn cả bản xem trước, tệp, trích dẫn và tải tiếp |
| Z01 | P1.1 | Menu rê chuột, chuột phải | Gốc | Một phần | Chưa rõ | Menu thao tác đúng tin, không che ô kế bên, Esc đóng |
| Z02 | P1.1 | Thả, đổi và bỏ cảm xúc | Gốc | Một phần | Chưa rõ | Đồng bộ sự kiện đúng người, không đếm hai lần khi nhận lại |
| Z03 | P1.1 | Chuyển tiếp | Gốc | Chưa rõ | Chưa rõ | Xác nhận đích, kiểm tra quyền đọc nguồn và gửi đích |
| Z04 | P1.1 | Sao chép tin, ảnh, lưu file | Có mã | Có mã | Chưa rõ | Không lộ URL chứa xác thực, tệp tải đúng nội dung |
| Z05 | P1.1 | Ghim, bỏ ghim, lưu cá nhân | Gốc | Một phần | Chưa rõ | Phân biệt ghim trên kênh và lưu riêng của nhân viên |
| Z06 | P1.1 | Ẩn riêng, xóa phía tài khoản, thu hồi | Gốc | Chưa rõ | Chưa rõ | Ba phạm vi rõ ràng, xác nhận, sự kiện cũ không khôi phục tin thu hồi |
| Z07 | P1.1 | Mention, emoji, sticker | Một phần | Một phần | Chưa rõ | Hai thành viên cùng tên vẫn gắn đúng UID |
| Z08 | P1.1 | Voice, video, file, liên kết | Một phần | Một phần | Một phần | Hiển thị đúng loại, phân biệt gửi và chỉ xem, báo lỗi thật |
| Z09 | P1.1 | Kho media, thành viên và tìm trong nhóm | Một phần | Một phần | Chưa rõ | Không suy tổng từ trang thành viên đầu tiên, mở đúng tin nguồn |
| B01 | P1.2 | Đa kênh, lọc, đếm, lưu bộ lọc | Có mã | Có mã | Có mã | Tập ID và tổng số khớp trên mọi trang sau cập nhật |
| B02 | P1.2 | Nhận khách, chia việc và SLA | Có mã | Có mã | Có mã | Hai Sale cùng nhận thì chỉ một người thắng, người kia có thông báo |
| B03 | P1.2 | Nhãn, ghi chú, trạng thái đang nhập | Có mã | Có mã | Có mã | Ghi chú không tạo lệnh ra ngoài, nhập đồng thời có cảnh báo |
| B04 | P1.2 | Mẫu trả lời, AI và bàn giao | Có mã | Có mã | Có mã | Nhân viên tiếp quản thì hủy phản hồi AI cũ |
| B05 | P1.2 | Khách 360, liên kết hồ sơ | Có mã | Có mã | Có mã | Không tự gộp người chỉ vì chung số, tên hoặc nội dung |
| B06 | P1.2 | Kho, báo giá, trả góp và so sánh | Có mã | Có mã | Có mã | Giá và tồn có nguồn, hết hàng không tự nhận cọc |
| B07 | P1.2 | Đơn, serial, vận chuyển và lịch hẹn | Có mã | Có mã | Có mã | Xác nhận lại không nhân đôi đơn, không giữ trùng serial |
| B08 | P1.2 | KPI và xuất dữ liệu | Chưa rõ | Chưa rõ | Chưa rõ | Cùng mốc thời gian, quyền và định nghĩa thì cùng kết quả |
| D01 | P2 | Gọi thoại và video | Gốc | Chưa rõ | Chưa rõ | Hai đầu thử đúng thiết bị người dùng, quyền mic/camera được tôn trọng |
| D02 | P2 | Dịch, in, nhắc hẹn, kết bạn, quản trị nhóm | Gốc | Chưa rõ | Chưa rõ | Tách từng thao tác thành ca thử độc lập, nêu giới hạn theo kênh |

## 2. Bộ dữ liệu giả cần dựng ở P0.1

| Mẫu | Đầu vào | Đáp án phải cố định trước khi chạy |
| --- | --- | --- |
| F01 | Nick A và B có cùng chuỗi ID người nhận. Có nhóm và cá nhân tên giống nhau | Chọn A không bao giờ trả lịch sử hay ảnh của B. Không dùng tên làm khóa |
| F02 | Nhóm thử có tổng 25, trang thành viên có 5, tên tạm rồi đổi tên, CRM có biệt danh | Tổng 25, tên nguồn đổi, biệt danh giữ nguyên. Nếu không biết tổng thì hiện chưa đồng bộ |
| F03 | Album bốn ảnh tới theo vị trí 3, 1, 0, 2 rồi phát lại 1 | Hàng trên 0 và 1, hàng dưới 2 và 3. Bấm ảnh thứ ba nhắm tới ID 2 |
| F04 | Năm và chín ảnh qua hai trang, một ảnh tới muộn, xen hai người trùng tên | 2+3 và 3×3 khi đủ dữ liệu. Không ghép ảnh khác UID, không trùng ô |
| F05 | 150 tin, từ khóa “điện thoại” ở đầu, giữa, cuối. Tin giữa đã thu hồi | Tìm “dien thoai” cho đúng hai kết quả. Trở về giữ nháp và vị trí |
| F06 | Sale A có quyền ảnh, Sale B không có ảnh và SĐT. Thu hồi quyền A khi đang mở | Không còn dữ liệu cấm ở lịch sử, gợi ý, SSE, file và cache sau đổi quyền |
| F07 | Cùng request_id được gửi hai lần. Connector đã gửi nhưng mất phản hồi | Một lần gọi kênh, UNCERTAIN cho đến khi có biên nhận. Không tự thử lại |
| F08 | Hai Sale cùng nhận khách, AI đang tạo nháp. Một người gõ ghi chú | Một phân công hợp lệ. Không phát ghi chú hoặc phản hồi AI lỗi thời |
| F09 | Tắt cửa sổ, tắt API giữa lúc đồng bộ, khởi động lại connector thử | Không có phiên thứ hai, không phát lại lệnh đã gửi, nhận đủ sự kiện sau nối lại |
| F10 | Hai đơn cạnh tranh cùng serial, thay đổi giá khi đang soạn | Không giữ trùng máy. Báo thay đổi giá và cần xác nhận trước khi tạo đơn |

## 3. Hồ sơ bằng chứng

Mỗi lần kiểm tra ghi một dòng theo mẫu dưới đây cho từng môi trường. Các mức gồm chưa thử, đạt offline, đạt trên tài khoản thử, lỗi và bị giới hạn. Không dùng chung kết quả giữa hai máy. Bằng chứng đã che thông tin cá nhân và số tài khoản.

| Mã tính năng | Mẫu | Phiên bản UI/API/connector | Môi trường, quyền và DPI | Mong đợi | Quan sát | Kết luận | Liên kết bằng chứng |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A12 | F03 | Chưa phát hành | Máy Sale, quyền ảnh, 125% | 2×2, ô thứ ba là ID 2 | Chưa thử | Chưa thử | Chờ P0.4 |

**Chặn chuyển chính thức** nếu có lộ dữ liệu, sai đích, gửi trùng, mất tin, tạo trùng đơn, đường chat ngoài Bridge hoặc chưa chứng minh connector chạy khi đóng Desk. Mỗi mục còn hạn chế cần ghi rõ đối tượng bị ảnh hưởng và quyết định xử lý trước khi chốt phạm vi phát hành.

## 4. Điểm tra cứu để mở rộng kiểm kê

- Native Rust ở `desk/src/gui/messages.rs` với `bubble_context_menu`, `render_hover_reaction_bar`, `album_run_lengths`. Kiểm tra cả menu riêng của ô ảnh trong `gui/messages/photo_album.rs`.
- Lệnh native trong `desk/src/gui/worker.rs` gồm PinMessage, Forward, React, DeleteForMe, RecallMessage, TranslateMessage, AddFriend, LookupPhone, FetchGroupMembers. Tách kiểm tra tác vụ chỉ đọc và tác vụ làm thay đổi kênh.
- Desk ở `desk/src/gui/citilap_desk.rs`, Web ở `bridge/app/web/static/app.js`. Kiểm kê cả nút bị ẩn theo vai trò, cửa sổ hẹp, phím tắt và đường gọi API tương ứng.
- Dịch vụ ở `bridge/app/api/routes_desk.py`, `routes_ops.py`, `bridge/app/core/desk_collab.py`, `desk_sync.py`, `desk_reads.py` và `engine.py`. So quyền, dữ liệu trả về và thay đổi DB của từng luồng.

## 5. Tiến độ P0.1 trên cloud

Xem [hồ sơ 89](89-p01-cloud-preview.md) để biết baseline và bộ dữ liệu giả F01–F10. Test fixture/server và Bridge offline đạt 51/51, chưa xác nhận A01/A02 trên WebView2/Windows thật. Không thay đổi trạng thái H/S/W hoặc cổng Chặn từ kết quả này.
