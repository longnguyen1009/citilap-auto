# Đồng bộ CitiLap Desk và Inbox

## Mốc đối chiếu ngày 26/12/2026

Phạm vi quan sát là nhóm CitiGroup trên Long Citilap cổng 17890. Pancake mở bằng tài khoản khác nên chỉ dùng để kiểm tra ngữ cảnh tin nhóm và giao diện. Không dùng số chưa đọc của Pancake làm chuẩn cho Long.

Trong mẫu 100 tin gần nhất tại thời điểm kiểm tra, Bridge khớp 16/16 mã ngày 26, 46/46 ngày 25 và 12/38 ngày 24. Cần đối soát 26 mã còn lại với các mã thay thế trước khi nhập bù. Không suy ra nguyên nhân lỗi đẩy tin từ số liệu này.

## Nghiệm thu P0

1. Dùng dữ liệu giả lập hai tài khoản có cùng mã tin và hai nhóm có cùng mã phía máy khách. Câu trả lời phải tìm đúng tin trong tài khoản và nhóm đang mở. Nếu có nhiều kết quả không phân biệt được, không chọn theo thời gian gần nhất.
2. Đối chiếu tin lúc 09:20 với tin gốc 09:15 và tin lúc 09:21 với tin gốc 09:20. Kiểm tra khi tin gốc nằm ngoài trang đang tải. So sánh tên, trích đoạn và đích khi bấm trên cả hai giao diện.
3. Mở nhóm trước khi có tin. Hai thành viên gửi xen kẽ phải hiện đúng tên ngay từ sự kiện đầu tiên. Thiếu định danh thì tách bong bóng. Nhận lại cùng tin qua lịch sử chỉ bổ sung dữ liệu còn thiếu.
4. Mô phỏng mất kết nối, khởi động lại, chuyển tài khoản và mất phản hồi sau khi Bridge đã lưu. Số bản ghi và số chưa đọc chỉ tăng một lần. Tách hàng đợi nhập tin khỏi tác vụ gửi ra Zalo. Không thử gửi lại tác vụ UNCERTAIN.
5. Kiểm tra lịch sử cũ ở chế độ chỉ đọc trước khi nhập bù. Nhập lịch sử không kích hoạt AI, thay đổi tin cuối mới hơn hoặc tăng số chưa đọc. Chạy lại phải không tạo thêm bản ghi.
6. Kiểm tra quyền xem số điện thoại và tệp đính kèm với nội dung gốc, trích dẫn, sự kiện và kết quả tìm kiếm. Nhật ký chỉ cần mã lỗi, thời gian, số lượng và mã tương quan không chứa nội dung khách.

## Nghiệm thu P1 và P2

| Tình huống | Kết quả cần kiểm tra |
| --- | --- |
| Album, tệp, video, thoại, sticker, cuộc gọi | Hiển thị đúng loại, giữ chú thích, không lộ Markdown hoặc URL riêng tư trong danh sách |
| Ghim, sửa, thu hồi, cảm xúc | Phản ánh dữ liệu nguồn, cập nhật cả trích dẫn, không tự tạo trạng thái |
| Cuộn đọc lịch sử | Không nhảy xuống cuối khi có tin mới, có nút về tin mới và giữ vị trí khi tải thêm |
| Đọc trên hai giao diện | Chỉ xác nhận tới tin thực sự thấy khi cửa sổ có tiêu điểm, không xóa tin mới đến trong lúc xác nhận |
| Danh sách | Lọc theo tài khoản, nhãn, chưa đọc và người phụ trách. Phân biệt số tin, số hội thoại và số dòng đã tải |
| Giao diện | Kiểm tra màn hình hẹp, trung bình và rộng. Khung soạn luôn truy cập được, ghi chú nội bộ tách biệt với gửi khách |
| Admin | Dùng đúng quyền và dữ liệu nguồn. Tách xem tồn, giữ máy, tạo đơn và ghi cọc. Xác nhận thao tác ghi, chống tạo trùng và kiểm tra lại tồn kho |

Ghi riêng kết quả kiểm thử offline, phiên bản đang chạy, kiểm tra giao diện và nghiệm thu kênh thật. Không đưa thông tin nhận dạng khách vào tài liệu hoặc bộ mẫu.

## Kết quả đối soát sau khi nhập bù ngày 26/12/2026

- Dùng lại đúng cửa sổ 100 tin ban đầu theo thời gian và mã tin, thay vì lấy 100 tin mới nhất sau khi có tin mới. Kiểm tra đúng tài khoản, cổng, mã nhóm và kết nối trước khi ghi.
- Trên bản sao trong bộ nhớ, hai lần nhập thêm lần lượt 26 và 0 tin. Trên PostgreSQL, chạy thử trong giao dịch hoàn tác rồi ghi 26 tin văn bản đến của ngày 24/12. Tên nhóm, tin cuối, số chưa đọc, dấu chưa đọc thủ công và mốc đọc không thay đổi trong giao dịch.
- Đọc lại sau khi ghi cho kết quả 100/100 mã khớp, không còn tin thiếu trong mẫu và không trùng mã máy chủ trong nhóm. Hai API lịch sử trả HTTP 200 và hai trích đoạn có người gửi, độ dài lần lượt 198 và 25 ký tự. Kết quả chỉ áp dụng cho mẫu đã đối chiếu.
- Mở rộng tới 229 tin mà Desk trả về. Thêm 31 bản ghi văn bản, gồm 16 tin cũ hơn cửa sổ trước và 15 tin sau mốc tin cuối cũ. Cả 31 đều đã nằm trước mốc đọc của tài khoản. Chỉ lưu lịch sử, không gửi lại 7 tin đi. Đọc lại khớp 229/229 mã và không trùng mã ngoài. Hai API trả 200 tin gần nhất có cùng ID, người gửi, nội dung và trích dẫn. Trong 40 tham chiếu gốc của 229 tin, 39 có đích trong dữ liệu Zalo cục bộ, một chỉ còn bản xem trước.
- Có thêm bản ghi riêng trong Bridge. Không xóa các bản ghi đó dựa trên việc chúng vắng mặt trong dữ liệu Zalo cục bộ. Số mã khớp không chứng minh hai kho lịch sử có cùng tổng số bản ghi.
- Phát hiện các giao dịch chờ khóa trên kết nối Zalo khi cập nhật hồ sơ. Mã mới lưu và xác nhận nhận tin trước khi cập nhật hồ sơ cục bộ, bỏ qua tạo hồ sơ khi nhập lịch sử. Cần đo lại thời gian chờ khi tiến trình mới nhận tin thật.
- Kiểm thử Chromium ngoại tuyến dùng ba kích thước 390×844, 820×844 và 1366×768. Liên kết Admin chỉ hiển thị cho người có quyền khi cấu hình `CITILAP_ADMIN_BASE_URL` bằng địa chỉ HTTPS hợp lệ. Đây là đường dẫn vào màn hình nghiệp vụ, không tự ghi giao dịch.
