# 77 — Desk Host, Desk Sale và kế hoạch đối chiếu Pancake

## Triển khai Windows

- Trên Mini PC đã cấu hình Docker, Bridge, môi trường Python và Zalo, build trong desk bằng `cargo build --release --offline --locked --bin ctdozlite`. Hai target dùng chung src/main.rs. Chạy script đóng gói với -FromHostBuild để lấy cùng bản build cho Sale. Giữ tên citilap-desk.exe trong gói để mặc định Client.
- Từ gốc repo chạy `powershell -NoProfile -ExecutionPolicy Bypass -File infra/minipc/pack_sale_desk_portable.ps1 -FromHostBuild -OutputDir .\data\citilap-desk-release` rồi `powershell -NoProfile -ExecutionPolicy Bypass -File infra/minipc/install_desktop.ps1`. Chỉ chép gói Sale sang máy trạm, không chép hồ sơ, .env hay mã quản trị.
- CitiLap Server kiểm tra /health và hai PID trước khi gọi script khởi động. Khi có lỗi kiểm tra data/logs và Docker Desktop. CitiLap Desk Host mở hồ sơ Long Citilap 17890 đã đăng ký. Nick khác mở qua /connections?tab=zalo. Không mở lại bằng hồ sơ trống nếu có cảnh báo.
- CitiLap Desk Sale trên Desktop dùng --client và thư mục riêng %LOCALAPPDATA%\CitiLap\DeskSale. Lần đầu nhập URL và token ctk_ riêng, bấm Lưu & Kết nối. Dùng http://127.0.0.1:8080 tại Mini PC hoặc HTTPS đã cấu hình trên máy Sale. Nếu có bản cũ đang mở, lưu nháp rồi thoát bình thường trước khi đổi bản. Không đăng xuất Zalo.
- Quay lui bằng cách ngừng dùng shortcut mới và khôi phục bản exe đã kiểm tra trước đó sau khi đóng cửa sổ. Giữ nguyên DB, Media, thư mục phiên và STOP_ALL.

## Mốc đối chiếu ngày 27/12/2026

Dựa trên hai ảnh chủ shop cung cấp. Ảnh Desk chia đôi màn hình, ảnh Pancake toàn màn hình và đang mở hội thoại khác. Chưa kết luận tính năng thiếu chỉ vì không thấy ở kích thước đó. So sánh lại cùng kích thước logic, dữ liệu giả lập, quyền và mốc đồng bộ. Không suy ra nguyên nhân chênh số đếm từ hai vai trò khác nhau.

| Ưu tiên | Quan sát và phần tái sử dụng | Việc làm và tiêu chí nghiệm thu |
|---|---|---|
| P0 · Phân vai | Ảnh Desk có hai cửa sổ trùng tên và Sale hiện đăng nhập Zalo | Tên theo vai trò trên cửa sổ, thanh công cụ và khi đổi số chưa đọc. Sale chỉ giữ trạng thái Bridge, ca trực và kênh hội thoại. Kiểm tra cả chưa đăng nhập, đã kết nối và mất Host. Không phát lệnh native từ Sale. |
| P1 · Bố cục | Pancake có danh sách, chat và thông tin bên phải. Desk có Khách hàng · Kho · Ảnh và bộ lọc | Tận dụng panel CRM hiện có. Từ 1280 px thử ba cột 300 / co giãn / 320, cho thu gọn và nhớ lựa chọn. 880 px dùng ngăn trượt. 480 px chuyển danh sách ↔ chat, giữ nháp và vị trí cuộn. Gộp bộ lọc ít dùng, giữ tìm kiếm, chưa đọc và người phụ trách. Kiểm tra 480/880/1280/1600, DPI 100/125/150%, sáng/tối, không cắt ô nhập hay nút gửi. |
| P1 · Danh sách và đồng bộ | Cả hai ảnh Desk hiện 60 hội thoại nhưng số Cần bạn và Sale khác nhau | So đồng quyền trước, tách tổng theo người, số trang đã tải và chưa đọc. Kiểm tra hơn 120 hội thoại, so toàn bộ ID, thứ tự, người gửi, badge và avatar nhóm. Ngắt SSE, nối lại và tải bù không trùng, không mất nháp, không đánh dấu đã đọc nhầm. |
| P2 · Hội thoại | Pancake có tin ghim, trích dẫn, nhắc tên, cảm xúc, ảnh và dải thẻ màu. Desk có tag, trả lời, ảnh và ghi chú | Kiểm kê khả năng từng kênh trước khi thêm thao tác. Hiển thị ghim thu gọn, bấm trích dẫn tới tin gốc qua phân trang, gom album, giữ người gửi nhóm, cuộc gọi và file. Thẻ nhanh dùng quyền hiện hành. Thử tin bị thu hồi, ảnh lỗi, mất mạng và UNCERTAIN, tuyệt đối không tự gửi lại. |
| P2 · Khách hàng và đơn | Pancake đặt ghi chú, lịch sử đơn và tạo đơn cùng một panel. Desk có CRM, kho và thao tác chốt | Đầu tiên hiển thị lịch sử chỉ đọc theo đúng khách và kênh, che SĐT theo quyền. Tách ghi chú nội bộ khỏi trả lời. Sau đó mới làm đơn nháp theo mã máy từ CatalogAdapter, kiểm tra tồn, giá, cọc và khóa chống tạo trùng. Không tự gộp khách theo tên. |
| P3 · Phối hợp Sale | Desk có trạng thái ca, tiếp quản, AI nháp và phân công | Đo hai Sale cùng nhận khách, chuyển ca, thu hồi token, quá SLA. Chỉ một người nhận thành công, AI không vượt HUMAN_ACTIVE, STOP_ALL chặn gửi. Đo thời gian từ mở khách tới tìm máy và tạo nháp. |

## Cách chấm từng đợt

Dùng cùng bộ dữ liệu thử và cùng vai trò trên hai giao diện. Mỗi tác vụ chạy 5 lần, ghi số lần bấm, thời gian trung vị, lỗi và ảnh đã che thông tin. Phân loại đạt, một phần, thiếu hoặc chưa kiểm chứng. So cả vận hành một máy và hai máy qua HTTPS. Mốc đề xuất cho P1 là tìm khách trong tối đa 2 thao tác, xem hồ sơ trong 1 thao tác, không mất nháp khi thu panel. Không gửi tin thật hoặc tạo đơn thật khi đo. Lưu riêng kết quả kiểm thử mã nguồn, giao diện mô phỏng, Windows và LAN.

## Trang chuẩn để đối chiếu

Mở [Pancake Multi Pages](https://pancake.vn/multi_pages) trong Chrome đã đăng nhập của shop và [bảng so sánh](77-desk-compare.html) bên cạnh. Phiên truy cập công khai chuyển về đăng nhập. Bố cục dưới đây dựa trên ảnh Multi Pages của shop, chưa xác nhận lại bằng phiên Chrome. Hai tài liệu chính thức bổ sung tiêu chí cho [bộ lọc](https://docs.pancake.biz/pancake/st-f2/st-p1?lang=vi) và [quản lý thẻ](https://docs.pancake.biz/pancake/st-f7/st-p2/st-s2?lang=vi).

- Trên ảnh rộng 3067 px, thanh dọc và danh sách kết thúc gần x=787, khung chat kết thúc gần x=2265. Tỷ lệ tham khảo khoảng 26% / 48% / 26%. Đo theo vùng nội dung ở cùng DPI, không dùng số pixel vật lý làm kích thước cố định.
- Cột trái thử thu bộ lọc vào một menu, ghim bộ lọc đang dùng cạnh tìm kiếm. Giữ các nhãn phân biệt tài khoản cùng kênh. Kiểm tra quay lại danh sách sau khi bỏ lọc có giữ vị trí.
- Đặt thẻ thường dùng ngay trên ô soạn theo thứ tự cấu hình. Phân biệt thẻ khách với thẻ hội thoại. Thẻ ngừng sử dụng vẫn cần lọc được lịch sử. Không áp thay đổi thẻ sang kênh khác nếu chưa xác nhận phạm vi.
- Khi so sánh dùng hội thoại thử đã đọc, không chọn khách chưa đọc, không gắn thẻ thật, ghi chú, gửi tin hoặc lưu đơn. Đánh giá riêng các trạng thái chưa chọn khách, nhóm có ghim và khách có nhiều đơn.
