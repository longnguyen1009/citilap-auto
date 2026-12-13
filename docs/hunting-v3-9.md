# Săn khách V3.6–V3.9 · Chăm sóc sau bình luận

> Tài liệu theo mốc phát triển. Xem [toàn bộ kế hoạch](55-citilap-auto-roadmap.md) và [bản Săn khách V4.5](hunting-v4-5.md) để biết hành vi hiện tại.

| Bản | Thay đổi |
| --- | --- |
| V3.6 | Sau khi xác nhận bình luận có ID số trên bài có ID số, tạo ba lượt đọc sau 15 phút, 2 giờ và 24 giờ. Lịch lưu cùng giao dịch hoàn thành tác vụ. |
| V3.7 | Phân biệt hẹn xem máy, xin ảnh, muốn trao đổi riêng, hỏi còn hàng, hỏi giá và nhu cầu khác. Chỉ lưu phản hồi đúng tác giả và đúng bình luận cha. Gộp thông báo mới theo lượt đọc. |
| V3.8 | Lưu nội dung đã lọc thông tin cá nhân theo ID khách. Mở hộp Chăm sóc để xem tối đa 20 phản hồi và 5 cơ hội trước, ưu tiên bài đang xem. Không ghép khách bằng tên hiển thị. |
| V3.9 | Bảng ca hiển thị tối đa 8 phản hồi cần xử lý mỗi sale theo hạn gần nhất. Có liên kết về Facebook, gợi ý trả lời, nút Đã xử lý và Nhắc sau 2 giờ. |

## Quy trình của sale

1. Mở Săn khách → Ca làm việc → Khách đã phản hồi. Chọn tên khách để xem lịch sử, nội dung, thời điểm và gợi ý. Giờ trên bảng là UTC+7.
2. Khách hẹn xem máy hoặc muốn trao đổi riêng được đặt hạn 5 phút. Các nhu cầu khác có hạn 15 phút. Hạn tính từ lúc Bridge ghi nhận, không phải thời gian Facebook đăng bình luận.
3. Mở đúng bình luận trên Facebook để trả lời. Xác minh giá, cấu hình và tồn kho theo dữ liệu hiện tại trước khi báo khách. Các mẫu gợi ý không cam kết giá hay hàng có sẵn.
4. Chọn Đã xử lý để đóng việc. Nhắc sau 2 giờ dời hạn ngay trên bảng. Không có tin nhắn hoặc bình luận nào được gửi bởi hai thao tác này.
5. Khi phát hiện khách đã mua hoặc hết nhu cầu, đóng việc và hủy lượt đọc còn chờ của bài. Khi khách yêu cầu dừng liên hệ, đóng các việc của ID khách và chặn bình luận Group tiếp theo tại bước lọc và trước khi gửi. Quy tắc này áp dụng cho Săn khách Group.

## Điều kiện và giới hạn

- Lịch chỉ áp dụng cho bình luận mới xác minh thành công sau nâng cấp. Không tự truy quét bài cũ hoặc thử lại kết quả UNCERTAIN.
- Worker chạy trong ca với AccountLock hợp lệ, tài khoản ACTIVE, AI_AUTO hoặc AI_DRAFT, đúng sale phụ trách và nhóm cho phép. STOP_ALL và cờ dừng tài khoản vẫn có hiệu lực. Nếu bỏ lỡ nhiều mốc, bỏ lượt đã có mốc mới hơn đến hạn.
- Playwright chỉ đọc nhánh hiển thị có liên kết đúng bài và đúng mã bình luận. Nếu chưa nhìn thấy nhánh thì ghi nhận lượt đọc thất bại. Facebook có thể ẩn, thu gọn hoặc tải chậm một số phản hồi. Đây không phải thông báo tức thời.
- Extension gửi parentCommentId và nên gửi replyCommentId. Khi không có ID phản hồi, hệ thống dùng nội dung để chống trùng. Phản hồi giống nhau không có mã riêng có thể được gộp. Không dùng tên thay cho định danh khi lưu lịch sử.
- Thông báo Telegram dùng cấu hình hiện có. Chỉ gửi một bản tổng hợp khi phát hiện phản hồi mới còn cần xử lý. Việc hẹn lại hiển thị trên bảng nội bộ.

## Nâng cấp

Sao lưu cơ sở dữ liệu, dừng worker, chạy `uv run alembic upgrade head` trong `bridge` rồi khởi động lại. Migration `0016_hunt_replies` bổ sung bảng phản hồi. Kiểm tra với nhóm thử nghiệm được phép trước khi mở rộng cho nhiều tài khoản. Khi hạ phiên bản, dừng worker và kiểm tra các tác vụ có tiền tố `hunt-check:` còn chờ. Hạ về 0015 sẽ xóa lịch sử phản hồi, trạng thái nhắc việc và dấu hiệu từ chối liên hệ trong bảng này.
