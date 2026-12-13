# Săn khách V2.0–V2.5

> Tài liệu theo mốc phát triển. Xem [toàn bộ kế hoạch](55-citilap-auto-roadmap.md) và [bản Săn khách V4.5](hunting-v4-5.md) để biết hành vi hiện tại.

## Bật thử cho một sale

1. Sao lưu dữ liệu rồi nâng cấp Bridge. Nếu quản lý cơ sở dữ liệu bằng Alembic, chạy `uv run alembic upgrade head` trong `bridge`. Bản 0013 tạo bảng `hunt_progress` riêng cho từng cặp tài khoản và nhóm. Khi khởi động, `init_db` cũng tạo bảng này nếu còn thiếu.
2. Chọn tài khoản cá nhân đã đăng nhập tại **Tài khoản & Trình duyệt**. Đặt Group ở `SHADOW` để kiểm tra việc đọc bài và Messenger ở `HUMAN_ONLY`. Kiểm tra cả hàng đợi và các tác vụ nền đã bật trước khi chạy Worker chung. Chỉ thử trên nguồn được phép.
3. Tại **Săn khách → Ca làm việc → Chỉnh ca làm việc**, bật lịch, đặt múi giờ, giờ làm việc và giờ nghỉ. Lịch tắt đồng nghĩa với không giới hạn giờ.
4. Mặc định sale tự mở Chrome. Để Worker mở lại một hồ sơ đã xác thực, khai báo `HUNTING_AUTO_OPEN_ACCOUNTS=acc_sale_1` trong cấu hình môi trường rồi khởi động lại Bridge. Dùng ID thực tế, phân tách nhiều ID bằng dấu phẩy. Bỏ trống để tắt. Không điền mật khẩu hoặc cookie.
5. Khi đủ điều kiện hoạt động, chạy một lượt hoặc bật quét nền. Đối chiếu nhóm, số bài mở rộng, số bài chưa đủ nội dung và nhật ký tại `/leads`. Khi mở bảng, trang lấy trạng thái mỗi 5 giây. Tác vụ chờ có thể bao gồm việc chưa tới hạn.

## Cách hoạt động

- Worker xét lịch và khóa tài khoản trước khi chọn tab. Tác vụ đã đến hạn được xử lý trước. Khi rảnh, tài khoản dùng cả hai kênh dành lượt cho nhóm sau lần kiểm tra Messenger để tránh chỉ kiểm tra hộp thư. Nhóm có bài chờ duyệt và nhóm lâu chưa đọc được ưu tiên.
- Worker chỉ yêu cầu tự mở Chrome một lần mỗi ngày UTC+7 cho từng tài khoản trong một tiến trình. Phiên đã mở trong ngày cũng được tính. Nếu đóng cửa sổ hoặc khởi động lỗi, có thể mở thủ công. Khởi động lại Worker bằng tiến trình mới sẽ đặt lại bộ nhớ này. Không tự đăng nhập hoặc xử lý yêu cầu xác minh.
- Trình đọc lấy nội dung trước và sau mỗi lần cuộn, chỉ mở nút Xem thêm hoặc See more trong phần nội dung chính. Bài nhận diện được là còn thu gọn sẽ chờ đọc lại. Số bài theo lượt bao gồm cả dữ liệu tải cùng trang, không phải số khách duy nhất.
- Sau lượt hoàn tất, lưu ID bài cuối có thể nhận diện. Lần kế tiếp đọc lại từ đầu để tìm mốc, sau đó tiếp tục. Lượt lỗi hoặc đọc dở không vượt mốc. Nếu không tìm thấy mốc, đã đi tới 12 bước cuộn hoặc nghỉ hơn 45 phút, hệ thống quay về đầu. Thứ tự Facebook có thể thay đổi, không đảm bảo đọc hết mọi bài.
- Nhật ký giữ tối đa 10 lượt mỗi cặp sale và nhóm, hiển thị 8 lượt mới nhất mỗi sale theo UTC+7. Không sao chép nội dung bài, ảnh, số điện thoại hay cookie vào nhật ký này.

## Dừng và kiểm tra

Dùng STOP_ALL để dừng toàn hệ thống hoặc dừng riêng từng tài khoản. Khi thấy yêu cầu xác minh, sai nhóm hoặc lỗi đọc, kiểm tra trực tiếp Chrome và quyền truy cập. Không gửi lại tác vụ UNCERTAIN khi chưa đối soát. Để tắt tự mở, xóa danh sách tài khoản trong cấu hình và khởi động lại Bridge.

Kiểm thử ngoại tuyến bằng `uv run pytest -q tests/test_hunting_shift.py`. Bản này chưa phân tích ảnh, đọc cây bình luận hoặc tự trả lời bình luận lồng nhau.
