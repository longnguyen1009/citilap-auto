# Mở Desk Host và quản lý token Sale

## Dùng hằng ngày

1. Quản trị viên vào Hộp chat Web, chọn đúng hồ sơ Zalo nếu có danh sách, bấm **Mở Desk Host**. Cửa sổ xuất hiện trên máy chạy Bridge có phiên đồ họa. Trình duyệt trên máy Sale không mở ứng dụng trên máy Sale bằng nút này.
2. Nếu cổng hoặc hồ sơ đang được sử dụng, Bridge thử đưa đúng cửa sổ lên trước. Không mở thêm bản cạnh tranh với dịch vụ nền. Khi khởi chạy mới, Bridge chọn tệp mới sửa nhất giữa `desk/target/release/citilap-desk.exe` và `desk/target/release/ctdozlite.exe` và truyền `--mode host`. Bản kiểm thử tách riêng trong `data/Desk-Release-*` không được tự chọn. Nếu thiếu cả hai tệp cục bộ, nhánh dự phòng ctdozlite gốc không có chế độ Desk Host. Không tự chuyển bản hoặc thay tệp đang chạy.
3. Mở [quản lý Sale](/settings#desk-team) bằng quyền quản trị Web. Khi cấp tài khoản hoặc token mới, trang cuộn đến token. Ở lần sau, chọn đúng nhân viên và máy, bấm **Xem token** rồi **Sao chép**. Nếu trình duyệt không cấp quyền sao chép, dùng Ctrl+C khi ô đã được chọn. Nút **Ẩn** xóa token trên giao diện. Chuyển tab hoặc chờ 30 giây cũng ẩn token. Nội dung đã sao chép vẫn nằm trong bộ nhớ tạm của máy.

## Phạm vi và bảo mật

Chỉ token mới của vai trò SALE có bản mã. Tài khoản ADMIN và OWNER giữ cách cấp ban đầu. Token cũ chỉ có SHA-256 nên không xem lại được. Cấp token mới tạo phiên riêng, không thu hồi phiên cũ. Nếu mất thiết bị, quản trị viên cần thu hồi đúng phiên.

Bridge vẫn xác thực bằng mã băm. Bảng phụ `desk_sale_tokens` lưu bản mã Fernet theo phiên qua kho bí mật hiện có. Phải bảo vệ khóa `CONNECTORS_STATE_DIR/.secret_key` riêng với bản sao DB. Mất khóa sẽ không đọc được bản mã. Dùng HTTPS khi quản trị qua mạng. Nút xem gọi POST có CSRF, kiểm tra quyền quản trị Web, trạng thái người dùng, phiên và mã băm. Nhật ký xem thành công chỉ ghi mã phiên. Thu hồi một phiên hoặc toàn bộ sẽ xóa các bản mã tương ứng. Khi chuyển SALE sang ADMIN hoặc OWNER, Bridge xóa các bản mã của tài khoản đó. Chuyển về SALE không khôi phục bản mã. Việc đổi vai trò không tự thu hồi phiên.

## Kiểm thử ngoại tuyến

Chạy từ thư mục dự án trên máy đã có Python, uv, môi trường bridge, Node.js và Chrome cho Playwright. Bộ đầy đủ cần thêm Rust và thư viện Cargo đã lưu cục bộ.

- `python run_desk_tests.py` kiểm tra nhanh JS, Ruff, luồng Host và token Sale.
- `python run_desk_tests.py --full` chạy thêm bộ hồi quy docs/82, bất biến và quyền. Các bước chạy tuần tự, dừng khi lỗi và trả mã khác 0.

Không dùng token hoặc phiên Zalo thực khi kiểm thử. Lệnh mở ứng dụng được giả lập. Bộ kiểm thử không biên dịch Release hoặc triển khai. Để có giao diện và API mới cần cập nhật Bridge trong đợt triển khai riêng.
