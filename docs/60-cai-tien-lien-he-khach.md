# CitiLap Auto · Kế hoạch ngày 17/12/2026

Tiếp nối tài liệu 59. Làm theo thứ tự, kiểm tra từng bước trên dữ liệu giả.

1. Kho và Săn khách. Lọc khách từ chối liên hệ khỏi kết quả khớp kho, lấy đúng ngân sách gần nhất, kiểm tra số truy vấn khi tăng số hội thoại.
2. AI Director và API. Kiểm tra lại quyền liên hệ lúc tạo nháp từ trang cũ, dùng tên từ nguồn đã xác minh.
3. Worker và Inbox. Chặn tác vụ AI cũ khi khách từ chối, sai tài khoản hoặc lịch chăm sóc đã mất hiệu lực. Đồng bộ trạng thái gửi khi hủy.
4. Web vận hành. Giúp Sale hiểu trường hợp bị chặn và tránh chọn nhầm hội thoại khi đặt lịch.
5. Kiểm chứng tích hợp. Chạy bộ offline, kiểm tra kiểu, lint, JavaScript web và extension, rà cấu hình hạ tầng và ghi giới hạn kiểm chứng. Giữ nguyên dữ liệu thật, khóa gửi và các tác vụ chưa rõ kết quả.

## Kết quả theo luồng

- Khớp kho theo hội thoại đọc lịch sử theo lô, loại tin khác tài khoản và tin trước mốc đặt lại. Giữ tối đa năm tin khách để so khớp. Lấy ngân sách từ tin mới nhất có số tiền. Số truy vấn SELECT bằng nhau ở mẫu 1 và 8 hội thoại. Thời gian xử lý còn phụ thuộc số tin sau mốc đặt lại.
- AI Director đọc lại hồ sơ khi tạo nháp. Nhãn dừng liên hệ có ưu tiên kể cả khi tin gần nhất cho phép liên hệ lại. Với hội thoại không có nhãn, dùng cùng quy tắc nhận diện yêu cầu dừng và đồng ý như bộ nhớ tư vấn. Phạm vi theo hội thoại. Chưa nối danh tính giữa bài đăng nhóm và các kênh khác.
- Lịch hỏi thăm loại hội thoại đã có lịch, kể cả lịch đã hủy. API kiểm tra giới hạn 1–168 giờ cho mốc đầu, 2–336 giờ cho mốc sau và thứ tự hai mốc. Khi cả hai cùng dồn vào giờ mở cửa, mốc sau được tính lại theo khoảng cách đã chọn. Chăm sóc sau bán kiểm tra yêu cầu dừng trước lúc tạo nháp hoặc xếp hàng.
- Trước khi gửi, worker đọc lại lịch, tài khoản, hội thoại, luồng ngoài và yêu cầu dừng. Nếu chặn ở bước kiểm tra hội thoại, hủy tác vụ đang giữ và bản ghi gửi còn chờ trong cùng giao dịch. Hai phiên PostgreSQL tạm xác nhận tin khách từ chối đến sau khi worker nhận việc vẫn chặn được lần gửi. Không thu hồi tin đã bắt đầu gửi.
- AI Hub ưu tiên hiển thị tác vụ cần kiểm tra. “Đã gửi” cần tác vụ thành công, bản ghi gửi khớp và mã xác nhận bên ngoài. Thiếu bằng chứng thì đối chiếu kênh gốc. Mở Inbox từ lịch theo đúng cặp tài khoản và hội thoại. Liên kết cũ từ Tổng quan cũng mở đúng khách. Nút hủy không xuất hiện cho tin đang gửi hoặc chưa rõ kết quả.

## Windows và phục hồi

- Script khởi động giữ nguyên tiến trình đang dùng cổng. Desktop giữ socket cho Uvicorn và chỉ nhận mã đăng nhập một lần từ 127.0.0.1. Thử Uvicorn cục bộ với giao diện WebView giả lập và bốn yêu cầu đồng thời, một yêu cầu thành công. Chưa mở Edge WebView2 thật.
- PowerShell 5.1 đọc và truyền SQL bằng UTF-8. Kiểm tra đầu và cuối bản sao trước khi dừng worker. Bản sao do pg_dumpall --clean tạo có thể xóa cơ sở dữ liệu và vai trò. Chỉ phục hồi bản tin cậy trên cụm đích sạch, tách biệt. Dùng tài khoản quản trị khởi tạo riêng không nằm trong danh sách vai trò bị xóa. Đảm bảo Bridge và worker ngoài Docker đã dừng, URL đích trỏ đúng DB bridge của cụm đó và giữ cụm cách ly đến khi xác minh xong. Script từ chối nếu bản sao chứa lệnh xóa vai trò đang dùng để phục hồi.
- Diễn tập giữa hai container PostgreSQL 16 dùng một lần, không có worker thật. Dữ liệu tiếng Việt giữ nguyên. Tác vụ LEASED chuyển sang QUARANTINED_RESTORE. STOP_ALL bằng TRUE và số tác vụ PENDING, LEASED, SENDING bằng 0. Chưa diễn tập với bản sao vận hành, Chatwoot hoặc Dify thật.
- Docker Compose kiểm tra cú pháp thành công. Biến CLOUDFLARE_TUNNEL_TOKEN chưa đặt trong môi trường kiểm tra. Chưa khởi chạy tunnel.

## Kiểm chứng

- Chrome chạy với dữ liệu giả. Đã kiểm tra AI Hub ở 360 và 1.366 px, lựa chọn khách bắt buộc, đường dẫn đối soát và trạng thái gửi. Bốn script kiểm tra Inbox di động, khôi phục nháp, cập nhật danh sách và STOP_ALL đều qua.
- Ruff, Mypy trên 97 tệp, kiểm tra cú pháp JavaScript web và extension, sáu script kiểm tra hành vi JavaScript đều qua. Không gửi thật, không đổi cấu hình vận hành, không triển khai.
- Lượt toàn bộ bật CITILAP_RUN_POSTGRES_TESTS trên DB citilap_test_plan60 trong PostgreSQL 16 tạm, gồm cả kiểm thử migration. Kết quả 1.024 ca và 27 kiểm thử con đạt trong 543,95 giây, không bỏ qua. Một cảnh báo Starlette về httpx trong TestClient. Chạy riêng bốn ca Tổng quan và AI Hub, cùng kiểm tra Chrome sau sửa liên kết Inbox, đều đạt.
