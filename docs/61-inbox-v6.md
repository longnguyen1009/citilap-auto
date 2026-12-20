# Inbox V6.0 · Đồng bộ và đối soát tin nhắn

## Vận hành

Mở **Inbox**, bung trạng thái ngay dưới **Kênh bán hàng**. Mỗi kết nối hiển thị kết quả lần quét, thời gian chạy và số giây từ lần thành công gần nhất. Số liệu thuộc tiến trình chạy bộ quét, mất khi khởi động lại. Nếu tách web và worker, web có thể chưa có số liệu.

| Trạng thái | Cách xử lý |
| --- | --- |
| Đã quét | Bộ quét đã hoàn thành lần đọc gần nhất. Muốn xác nhận giao tin, kiểm tra biên nhận trên kênh gốc. |
| Chưa ghi nhận, đang kết nối | Kiểm tra kết nối đã bật và bộ quét đang chạy. |
| Quét chậm, lỗi quét, tạm ngừng | Kiểm tra phiên đăng nhập, quyền truy cập và kết nối của kênh. |
| Chưa đủ tin | Chờ lượt quét kế tiếp. Nếu vẫn thiếu, đối chiếu lịch sử trên kênh gốc và chạy đồng bộ lịch sử. |

Nút đồng bộ nhanh đọc Meta, Pancake và Zalo cá nhân. Nếu một kênh lỗi, các kênh còn lại vẫn có thể nhập tin. Chatwoot có luồng đồng bộ riêng.

Dấu chưa đọc dùng chung trong Inbox. Tab ẩn không tự đánh dấu đã đọc. Tab cũ gửi yêu cầu đọc trễ phải khớp phiên bản đã hiển thị. Mở lại hội thoại để đọc bản mới nhất. Trạng thái này không thay đổi dấu đã đọc trên ứng dụng gốc.

Khi gửi bị chặn, bản nháp vẫn còn. Với trạng thái `UNCERTAIN`, kiểm tra đúng tài khoản, hội thoại và tin trên kênh gốc. Chỉ xác nhận đã gửi khi có mã tin nhắn chính xác. Hệ thống kiểm tra bản ghi gửi và mã trùng. Người đối soát chịu trách nhiệm xác minh mã với nhà cung cấp. Nếu chưa rõ, giữ nguyên trạng thái và không gửi lại.

## Giới hạn đồng bộ

- Bộ quét nền chạy tối đa 6 kết nối song song, mỗi kết nối có một lượt đang chạy trong bộ quét đó. Trình duyệt gom sự kiện SSE khi đang tải, vẫn kiểm tra định kỳ.
- Meta đọc tiếp cả các trang tin trong hội thoại. Cửa sổ quét bù tối đa 7 ngày, giới hạn 16 trang danh sách trong mỗi lượt nền. Khi chạm trần, lượt kế tiếp tăng từ 8 lên 50 hội thoại mỗi trang.
- Pancake quét nhanh 8 hội thoại, 12 tin mỗi hội thoại. Khi lỗi hoặc phát hiện lô mới đầy có mốc thời gian, lượt sau mở rộng tối đa 100 hội thoại, 100 tin mỗi hội thoại. Lịch sử vượt giới hạn cần đối chiếu riêng.
- Zalo chỉ xác nhận con trỏ sau khi ghi DB thành công và phiên vẫn khớp. Zalo cá nhân và Pancake không tự trả lời tin nhập quá một giờ, thiếu thời gian hợp lệ, vượt giờ máy chủ hơn 60 giây hoặc có tin mới hơn trong DB.
- Meta và Pancake dùng chung khóa theo Page và mã tin Messenger gốc cho tin khách mới. Thiếu mã chung vẫn có thể trùng. Không gộp lịch sử cũ hay suy đoán từ nội dung giống nhau.

## Đưa vào sử dụng

1. Sao lưu DB và kiểm tra phiên bản Alembic hiện tại. Diễn tập trên bản sao trước khi nâng DB đang sử dụng.
2. Dừng web và worker trong cửa sổ bảo trì. Từ thư mục `bridge`, chạy `uv run alembic upgrade head`. Kiểm tra `uv run alembic current` trả về `0019_inbox_thread_indexes`.
3. Khởi động lại dịch vụ, tải lại các tab Inbox. Kiểm tra trạng thái từng kết nối, mở hai tab và thử đánh dấu chưa đọc với hội thoại thử nghiệm.
4. Chỉ thử gửi khi đã có kênh và người nhận thử nghiệm được phép. Đối chiếu mã tin, độ trễ, số tin trước và sau khi mất kết nối. Giữ nguyên các khóa an toàn.

Hạ migration 0017 sẽ xóa bảng biên nhận chống trùng. Cần bản sao lưu trước khi hạ. Kiểm thử ngoại tuyến không đo được độ trễ hay tỷ lệ giao tin của tài khoản thật.
