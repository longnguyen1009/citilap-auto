# Vận hành CitiLap trên Mini PC và rà soát chat ngày 28/12/2026

## Mở hằng ngày

1. Bật Docker Desktop. Mở **CitiLap Server** trên Desktop một lần. Shortcut gọi `infra/minipc/launch_desktop.ps1 -Role Server`, kiểm tra cổng 8080 và khởi động PostgreSQL, Redis, Bridge API cùng worker nếu cần. Truy cập [Web](http://127.0.0.1:8080/inbox) và [trạng thái](http://127.0.0.1:8080/health). Trang trạng thái chỉ xác nhận API phản hồi.
2. Mở **CitiLap Desk Host** trên Mini PC hoặc chọn **Mở Desk Host** trong Hộp chat Web với đúng hồ sơ. Shortcut kiểm tra hồ sơ Long Citilap tại 17890. Nếu báo bận, kiểm tra [Kết nối](http://127.0.0.1:8080/connections) và cửa sổ đang mở. Giữ nguyên hồ sơ cũ, tránh chạy hai Host. Trạng thái CONNECTED trong DB có thể cũ.
3. Quản trị viên vào [Đội ngũ Sale](http://127.0.0.1:8080/settings#desk-team), cấp tài khoản SALE, chỉ định các kênh được phép, tạo token riêng theo máy. Thu hồi phiên cũ khi đổi máy. Xem thêm [quy trình quản lý phiên](83-desk-host-sale.md).
4. Cùng máy, mở **CitiLap Desk Sale**, nhập `http://127.0.0.1:8080` và token nhân viên trong cài đặt Bridge, bấm **Lưu**. Dữ liệu ứng dụng Sale ở `%LOCALAPPDATA%\CitiLap\DeskSale`. Sale không đăng nhập Zalo.
5. Máy khác, giải nén gói Sale và mở `Mo-Desk-Sale.cmd`. Dùng URL HTTPS nội bộ trỏ đến Bridge trên Mini PC. Địa chỉ 127.0.0.1 trên máy Sale chỉ tới chính máy Sale. Cấu hình mẫu ở `infra/minipc/Caddyfile`. Không sao chép thư mục data, .env, khóa hoặc phiên Host. Chưa xác nhận đường HTTPS từ máy thứ hai.

## Nạp bản mới

Shortcut Server giữ tiến trình đang chạy. Khi đổi bản, hẹn lúc không có người gửi, kiểm tra hàng đợi và chờ hết LEASED hoặc SENDING, đóng Desk Sale và thoát Host bình thường. Không đăng xuất Zalo. Nếu có UNCERTAIN, đối soát với tin gốc trước khi xử lý, tránh gửi lại. Kiểm tra danh sách PID bằng lệnh dưới trong PowerShell rồi mới thực hiện lệnh dừng ở bước tiếp theo.

```powershell
Set-Location "$HOME\Desktop\citilap-auto"
.\infra\minipc\stop_minipc_stack.ps1 -WhatIf
```

Lệnh sau dừng cưỡng bức các tiến trình Bridge của môi trường Python dự án và khởi động lại Server. Kiểm tra Docker Desktop trước. Sau đó mở Host, kiểm tra tin gần nhất rồi mở Sale và tải lại Web.

```powershell
.\infra\minipc\stop_minipc_stack.ps1
.\infra\minipc\launch_desktop.ps1 -Role Server
.\infra\minipc\launch_desktop.ps1 -Role Host
```

## Build lại từ thư mục dự án

Desk là repo riêng. Với bản clone mới, chạy `git submodule update --init -- desk` để lấy đúng phiên bản. Bridge chạy trực tiếp từ source Python trong môi trường `bridge/.venv`. Máy đã có đầy đủ dependency có thể chạy các lệnh sau và dừng nếu một lệnh báo lỗi.

```powershell
python run_desk_tests.py --full
Push-Location desk
cargo build --release --locked --offline --bin ctdozlite --bin citilap-desk
Pop-Location
.\infra\minipc\pack_sale_desk_portable.ps1 -OutputDir "$PWD\data\citilap-desk-release"
.\infra\minipc\install_desktop.ps1
```

## Kết quả rà soát kiến trúc

Giữ Bridge và PostgreSQL làm nguồn dữ liệu chung. Host giữ phiên Zalo. Máy Sale chỉ kết nối Bridge. Giữ hai đường gửi theo cấu hình từng tài khoản. Khi relay tắt, worker gọi connector cục bộ. Khi relay bật, Host nhận lệnh từ Bridge và gửi biên nhận về.

| Công đoạn | Điểm kiểm soát và thay đổi |
| --- | --- |
| Nhận tin | `routes_desk.py::desk_zalo_push_events_endpoint` kiểm tra quyền Host, UIN và kết nối duy nhất. Hàng đợi Rust giữ tin chưa được ACK. Đối chiếu theo ID nguồn, không gộp hai tin chỉ vì giống nội dung. |
| Lịch sử và realtime | Desk đọc danh sách, lịch sử, delta và SSE qua Bridge. Cursor DB dùng để tiếp tục sau mất kết nối. Số thứ tự trong bộ nhớ có thể thay đổi khi khởi động lại. `desk_reads.py` lưu mốc từng nhân viên và `desk_collab.py` lọc sự kiện theo quyền. |
| Gửi tin | Web và Desk đều ghi thông tin người gửi, phiên, phiên bản bàn giao, phân công và ID tệp ngay trong giao dịch tạo lệnh tại `core/sync.py`. `engine.py::authorize_dispatch` kiểm tra lại trước khi gửi. Web từ chối cú pháp đính kèm tự chèn. |
| AI bàn giao | `core/kpi.py` khóa và đọc lại hội thoại sau khi AI dự phòng xử lý. Nếu Sale đã tiếp quản thì bỏ kết quả cũ. Trạng thái WAITING_HUMAN và phiên bản mới được ghi trước khi bộ chia khách đọc lại hội thoại. |
| Vận chuyển | `worker.py::run_account_tick` chặn API-only và tài khoản dùng Host relay. Relay so khớp tài khoản, kết nối và đúng hội thoại. Mỗi lượt xét tối đa 32 lệnh, bỏ qua đích không khớp. Thiếu tệp trước khi chuyển sang Host thì trả FAILED, không gửi album thiếu ảnh. |
| Kết quả | QUEUED chỉ xác nhận lưu lệnh. Thành công qua relay cần mã tin gốc. Nếu mất kết quả sau khi bắt đầu gửi, giữ UNCERTAIN để đối soát. |

## Việc còn cần kiểm chứng

- Ưu tiên xử lý thông tin xác thực đã từng nằm trong lịch sử Git. Giới hạn quyền repo và kiểm kê bản sao. Lập kế hoạch thay khóa có sao lưu và chuyển đổi dữ liệu mã hóa, thu hồi phiên có nguy cơ lộ. Xóa khóa trên đĩa có thể làm mất khả năng giải mã. Dọn lịch sử cần phối hợp với người đang dùng các bản clone.
- Trong giờ bảo trì, dùng tài khoản thử nội bộ để đối chiếu Web, Host và hai máy Sale. So ID, thứ tự, nhóm, ảnh, trích dẫn, trạng thái đọc riêng, chuyển người phụ trách và kết nối lại. Đo độ trễ và khả năng phục hồi khi mất mạng trên PostgreSQL thực tế. Kiểm thử offline chưa xác nhận các bước này.
- Theo dõi lệnh PENDING sai đích. Nếu có 32 lệnh sai đứng đầu, relay sẽ không tìm thấy lệnh hợp lệ phía sau. Cần cảnh báo vận hành và cô lập lệnh sai khi có bằng chứng rõ ràng. Không tự sửa đích gửi.
