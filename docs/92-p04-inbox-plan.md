# P0.4 — Kế hoạch hoàn thiện Inbox ngày 29/12/2026

Mốc đối chiếu là Bridge e6ebb58 và Desk 2bc6653 cùng thay đổi cục bộ ở cả hai repo. Theo tài liệu 86–88, 91. Web đã có bản thử album và tìm bằng cách tải tối đa 10 trang mỗi lượt. Chưa xác nhận các thay đổi cục bộ đã qua kiểm thử.

| Thứ tự | Công việc | Điều kiện nghiệm thu |
|---|---|---|
| A | Tìm lịch sử phía Bridge trong một hội thoại, phân trang và mở quanh ID | Tìm vượt 10 trang, thời gian trùng vẫn đủ ID, không lộ qua kết quả hoặc số lượng khi thiếu quyền. Không ghi trạng thái đọc. |
| B | Nối Web với A, giữ đường cuộn lịch sử bình thường | Chromium giả lập hai nick, phản hồi muộn, đổi từ khóa, thu hồi quyền, tin sửa hoặc thu hồi. Nhảy đúng tin và quay về đúng neo, giữ nháp, không gửi. |
| C | Đối chiếu dữ liệu nhóm và album từ Desk qua Bridge tới Web, Host, Sale | Tách biệt danh CRM, tổng chưa biết để trống. Thử 4/5/9 ảnh, đảo thứ tự, cắt trang, thiếu và trùng ảnh, hai người cùng tên, trích dẫn ô giữa và quyền tải. |
| D | Kiểm kê chỉ đọc rồi thử đồng bộ bù trên dữ liệu giả | Thống kê theo kết nối, giới hạn từng trang, dừng và tiếp tục từ checkpoint. Chạy lại không đổi số tin, chưa đọc, AI, hàng đợi hoặc tên CRM. |
| E | Đối chiếu ma trận 88 và xét mở thử nội bộ | Hai Sale và Host kiểm tra đọc riêng, nháp, ảnh/file, mất kết nối, đối soát biên nhận. Ghi riêng kết quả SQLite, PostgreSQL, Chromium, Windows và Mini PC/LAN. |

Astra điều phối từng gói. Một Gemini Neon Medium sửa mã. Một phiên Gemini Neon Medium khác chỉ đọc diff, chạy lại test và báo lỗi theo file/dòng. Trả lỗi về người triển khai rồi kiểm lại độc lập trước khi sang gói kế. Ghi lệnh, số pass/fail/skip và phần chưa thử. Không dùng profile Long, gửi khách, triển khai hay chạy nhập bù thật trong đợt offline.
