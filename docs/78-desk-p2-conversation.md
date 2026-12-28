# P2 · Hội thoại trên Desk Host và Desk Sale

Phạm vi theo [kế hoạch Multi Pages](77-desk-host-sale-pancake.md). Kiểm kê từ mã nguồn trước khi sửa giao diện. Kết quả dưới đây mô tả quyền Bridge công bố khi có tuyến gửi hợp lệ, tài khoản hoạt động, đúng phiên, đúng quyền và không bị chặn gửi. Chưa thử nhà cung cấp thật.

## Khả năng gửi theo kênh

| Tuyến | Văn bản | Ảnh | Tệp | Trả lời kèm trích dẫn | Điều kiện riêng |
|---|---|---|---|---|---|
| Zalo cá nhân qua ctdozlite, kể cả nhóm | Có | v2 | v2 | Không | Xác nhận đọc phía nhà cung cấp cần v2. Host có gọi Zalo cá nhân qua phiên cục bộ nếu qua kiểm tra đích gọi. Sale và nhóm không gọi. |
| Zalo cá nhân qua zalo_personal | Có | Có | Không | Có điều kiện | Trích dẫn cần quyền từng tin và chế độ khác heuristic_fallback. |
| Zalo OA | Có | Có | Không | Không | Cần kết nối OA. |
| Fanpage qua Meta, hộp thư | Có | Có | Không | Không | Tuyến meta_msg hoặc meta. |
| Bình luận Meta | Có | Không | Không | Không | Có quyền trả lời riêng khi tuyến cho phép. |
| Pancake | Có | Chỉ khi định tuyến qua Meta cùng tài khoản | Không | Không | Xác minh kết nối theo tuyến thực tế. |
| Facebook cá nhân | Có điều kiện | Không | Không | Không | Cần phiên quản lý đang hoạt động và đích nhắn được xác thực. |
| TikTok, Website, GROUP Facebook độc lập, tuyến cw không có đích hỗ trợ | Không | Không | Không | Không | Chưa có tuyến gửi tương ứng trong hợp đồng Desk đang kiểm tra. |

Nguồn kiểm tra gồm `bridge/app/autosale/inbox_projection.py` (build_thread_contract), `bridge/app/api/routes_desk.py` (quyền, tệp, trích dẫn và nhãn), `desk/src/citilap_bridge.rs` và `desk/src/gui/citilap_desk.rs`. Quyền thực tế lấy từ từng hội thoại. Bridge không công bố gửi cảm xúc hoặc gọi trực tiếp qua API. Thông tin cuộc gọi, cảm xúc và nhắc tên chỉ hiện khi bản tin có dữ liệu phù hợp.

## Hành vi và giới hạn

- Thanh ghim hiển thị số tin có cờ is_pinned trong lịch sử đã tải. Bấm nội dung để đến tin mới nhất theo thứ tự tin nhắn hoặc mở danh sách để chọn. Không suy ra ghim tin từ ghim hội thoại, không tạo hay bỏ ghim trên nhà cung cấp. Dữ liệu Zalo cục bộ chưa bảo đảm có cờ ghim từng tin.
- Trích dẫn dùng điều hướng sẵn có, tự tìm tối đa năm trang cũ khi có mã tham chiếu, có nút quay lại. Bản chỉ xem không tải lịch sử. Tin đã thu hồi ẩn nội dung, trích dẫn cũ và nhãn ghim.
- Giữ bộ gom ảnh, phân biệt người gửi nhóm, thẻ cuộc gọi và trình xem tệp hiện có. Quyền đọc tệp độc lập với quyền gửi. Thử lại ảnh lỗi chỉ tải ảnh. Không tự gửi lại tin UNCERTAIN.
- Nhãn màu thuộc hội thoại Bridge đang chọn. Dải nhãn, menu và CRM dùng quyền send của API, đúng phạm vi tài khoản, có kết nối và đã tải cấu hình. Không gắn nhãn vào hội thoại native chưa đồng bộ. Thứ tự theo preset_tags. Không thay đổi nhãn khách hàng ở kênh khác.

## Kiểm chứng ngoại tuyến

Các ca p2_ trong `desk/tests/desk_zalo_chat_ui.rs` dùng egui và kênh lệnh giả để kiểm tra ghim, thu hồi, tải hai trang trích dẫn, nhãn và tải lại ảnh trong trạng thái UNCERTAIN. `bridge/tests/test_phase11_permissions_and_cache_safety.py` kiểm tra thêm và gỡ nhãn đúng quyền, từ chối tài khoản chỉ xem và tài khoản ngoài phạm vi.

Ca `grouped_photo_burst_and_album_grids_open_image_viewer_and_expand_collapse` ghim ảnh thứ hai trong ba ảnh. Trước khi sửa, thanh ghim đếm đúng một tin nhưng album thiếu dấu ghim. Album giờ kiểm tra từng tin còn hiệu lực và hiển thị một dấu ghim chung. Ca này cũng kiểm tra mở đúng ảnh thứ hai trong trình xem.

Chưa kiểm chứng giao diện Windows trực tiếp, DPI thực, SSE qua mạng, nhà cung cấp Zalo/Meta/Pancake hay phát lại tệp hàng đợi cũ trên đĩa. Các ca mô phỏng không chứng minh những phần này. Không chạy dịch vụ hoặc thay thế bản đang dùng.
