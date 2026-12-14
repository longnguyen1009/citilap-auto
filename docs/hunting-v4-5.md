# Săn khách V4.0–V5.0 · Từ phản hồi Group đến cơ hội CRM

[Tiến độ dự án](55-citilap-auto-roadmap.md) · [Theo dõi bình luận V3.9](hunting-v3-9.md) · [Quyền gửi Inbox V5.0](56-inbox-upgrade.md)

**Điểm vào** — Mở **Săn khách → Ca làm việc → Khách đã phản hồi**, hoặc **Chăm sóc** trên dòng bài. Bảng mới cần bài `COMMENTED` có mã bình luận và phản hồi của đúng tác giả, đúng sale. Bài chỉ được quét, bài chưa xác minh kết quả gửi và bài chưa có phản hồi vẫn dùng màn hình trước.

## V5.0 · Đối soát theo Sale

- Trên bảng ca, chọn số bài cần đối soát để mở đúng danh sách của Sale. Một bài có hai lượt gửi vẫn tính là một bài và hiển thị hai nút riêng.
- Bảng ca giữ mục đang mở theo ID Sale khi cập nhật, kể cả khi thứ tự Sale thay đổi. Phím Tab tiếp tục từ khách đang chọn nếu khách đó còn trong danh sách.

## V4.9 · Hạn mức và kết quả theo từng lượt

- Chọn Sale trên màn Săn khách để xem mức sử dụng trong 60 phút gần nhất và từ 00:00 UTC (07:00 Việt Nam). Tính cả lượt đang gửi, chưa rõ kết quả và thành công. Không tính lượt chờ, bị hủy hoặc lỗi. Đây là hạn mức, không phải số bình luận đã xác nhận công khai.
- Trần cấu hình là 150 bình luận/giờ và 500 bình luận/ngày cho mỗi Sale. Cài đặt mặc định áp dụng khi thêm Sale. Thay đổi mức từng người trong **Tài khoản**. Khoảng nghỉ, giờ làm việc, kiểm tra trùng và khóa dừng vẫn áp dụng.
- Mỗi lượt đối soát có kết quả riêng ngay dưới nút. Đổi bộ lọc hoặc cập nhật bảng trong cùng trang vẫn giữ kết quả. Tải lại trang sẽ xóa thông báo tạm.

## V4.8 · Đọc bình luận chưa hiển thị

- Khi đối soát, Chrome kiểm tra đúng đường dẫn nhóm và bài. Nếu có nhiều hộp thoại lồng nhau, chọn hộp trong cùng có liên kết bình luận đúng bài. Chỉ mở tối đa ba lần **Xem thêm bình luận** khi xác định được nguồn. Không mở liên kết trong nội dung khách, biểu mẫu hay ô trả lời.
- Chỉ hiển thị **đã xóa** nếu Facebook ghi rõ. Mất quyền truy cập, yêu cầu đăng nhập, đang tải, chờ duyệt và nhiều bình luận khớp đều giữ nguyên trạng thái. Không suy ra gửi thất bại từ việc thiếu bình luận.
- Hai lượt trên cùng bài có hai nút kiểm tra riêng. Tác vụ cũ thiếu ID Sale phải kiểm tra thủ công ngay cả khi tìm thấy nội dung.

## V4.7 · Đối soát và chọn khách trong ca

- Trong **Cần đối soát**, bấm **Đối soát Facebook**. Chrome do Studio quản lý phải đăng nhập đúng Sale và đang trong ca. Hệ thống mở tab riêng, chỉ đọc bình luận đang hiển thị rồi đóng tab. Hai lần đọc phải khớp duy nhất một mã bình luận cấp đầu, đúng nhóm, bài, ID Sale và toàn văn. Khi đủ bằng chứng, cập nhật bài, tác vụ và biên nhận, ghi nhật ký. Không gửi lại hoặc tạo lịch chăm sóc.
- Bình luận ẩn, chờ duyệt, nhiều kết quả hoặc lượt cũ thiếu ID người gửi vẫn cần kiểm tra thủ công. Không tìm thấy bình luận chưa đủ để kết luận gửi thất bại.
- **Khách ưu tiên** hiển thị tối đa 5 khách có tín hiệu tìm mua trực tiếp, ưu tiên cần gấp, ngân sách, gợi ý máy rồi điểm và thời gian. Bấm tên để xem chi tiết. Bài ở nhóm khác có cùng ID tác giả dạng số và cùng nội dung sau khi chuẩn hóa chữ hoa, chữ thường và khoảng trắng trong 72 giờ được gom khi xem. Giữ nguyên lịch sử, quyền phụ trách và trạng thái từng bài.

## V4.6 · Việc cần xử lý trong ca

- [Quá hạn chăm sóc](/leads?status=OVERDUE) tính theo bài, chỉ lấy phản hồi đang mở hoặc đã hẹn tới hạn của Sale phụ trách. Nút Chăm sóc hiện giờ hẹn sớm nhất theo UTC+7. Bảng ca dẫn tới danh sách theo từng Sale.
- [Cần đối soát](/leads?status=UNCERTAIN) gom bài hoặc tác vụ bình luận chưa xác minh, kể cả khi có lượt lỗi mới hơn. Đối chiếu tài khoản, giờ bắt đầu và nội dung của tác vụ với bài gốc. Thiếu bằng chứng không xác nhận bình luận đã gửi hay chưa. Không tự gửi lại, bỏ qua hoặc chuyển Sale. Việc kiểm tra thủ công không tự đổi trạng thái.
- Đăng nhập đã lưu không chứng minh Chrome đang kết nối. Khi quét nền tắt, mở Săn khách vẫn xem được các bài đã lưu. Không tự mở Chrome hoặc bật quét chỉ vì xem danh sách.

## Sáu phần đã triển khai

| Mốc | Sale làm gì | Dữ liệu và giới hạn |
| --- | --- | --- |
| V4.0 | Mở **Hội thoại** để đọc lại các lượt trao đổi | Hiện bài gốc, bình luận đầu, tối đa 20 phản hồi Group, 12 lượt sale tự ghi và 12 tin Inbox từ khi phát hiện bài sau khi liên kết. Sắp theo thời gian, hiển thị UTC+7. |
| V4.1 | Kiểm tra mục đích, thông số và ngân sách mới | Dùng lời khách, ưu tiên cập nhật có dấu hiệu ngân sách rõ. Không lấy giá sale từng nói làm ngân sách. Không nhập lịch sử từ cuộc trò chuyện chỉ trùng tên. |
| V4.2 | Xem máy đề xuất và câu gợi ý | Chỉ xét kho còn hàng, lọc theo yêu cầu, kiểm tra giá và SKU qua guardrail. Với lượt tư vấn này, giá không vượt ngân sách đã nhận diện. Khi dữ liệu cũ hoặc yêu cầu mâu thuẫn, hỏi lại trước khi báo giá. |
| V4.3 | Chọn **Tiếp quản Inbox** | Chỉ nối hội thoại cá nhân đã đồng bộ, cùng tài khoản, mã luồng số khớp ID tác giả và có tin đến từ khách. Ghi tóm tắt nội bộ, chuyển sang người thật, mở đúng hội thoại kể cả khi nằm ngoài 60 mục đầu. |
| V4.4 | Tạo cơ hội, ghi nhận câu đã trả lời và lưu giai đoạn | Dùng thẻ CRM hiện có và nhật ký thay đổi. Lưu câu đã trả lời chỉ ghi nội bộ và hoàn tất lượt Group mới nhất. Bước báo giá trong hộp Chăm sóc kiểm tra lại SKU và giá ngay khi lưu. |
| V4.5 | Xem số cơ hội theo sale, theo dõi các thẻ đứng lâu | Bảng ca đếm cơ hội Group đang mở, số đã nối Inbox trong nhóm đang mở, số quá 24 giờ ở cùng giai đoạn và tổng số đã chốt. Đóng WON hoặc LOST kết thúc nhắc việc và hủy lượt đọc Group còn chờ của bài. |

## Ví dụ nghiệm thu tại shop

1. Khách đăng tìm laptop văn phòng 10 triệu rồi trả lời “Ngân sách tối đa 12tr, còn hàng không?”. Kiểm tra ngân sách mới là 12 triệu. Chỉ sử dụng giá hiện có trong kho.
2. Nếu khách chưa nhắn riêng, chọn **Tạo cơ hội CRM**. Không tự tạo hội thoại giả. Khi khách nhắn, kiểm tra danh tính và sale trước khi bấm **Tiếp quản Inbox**. Không dựa vào tên hoặc số điện thoại. Nếu Facebook cấp mã luồng khác ID tác giả, hệ thống không tự ghép.
3. Sau khi liên kết, khách đổi ngân sách xuống 8 triệu trong Inbox. Mở lại bài và xác minh máy trên 8 triệu không còn được đề xuất. Nếu sale báo giá tại Facebook, ghi lại câu đã gửi, rồi chuyển sang **Đã báo giá / Spec-Card** khi đúng SKU và giá. Nếu kho thay đổi, mở lại cửa sổ trước khi lưu.
4. Khi có hẹn, chọn **Hẹn qua shop / Cọc**. Chỉ chọn **Đã chốt** khi có kết quả thật. Hệ thống không suy ra đã thu tiền từ một lời hẹn. Thẻ chưa lưu báo giá có thể vẫn có giá trị 0. Không dùng giá trị thẻ thay số liệu kế toán.
5. Xem **Săn khách → Phễu CRM** tại `/leads?tab=pipeline`. Bấm **Xem khách Group** để quay lại. Khi đóng thẻ đã liên kết, CRM cập nhật kết quả hội thoại. WON còn dùng lịch hậu mãi hiện có của CRM, tách biệt với các lượt đọc Group.

## Phạm vi và xử lý ngoại lệ

- Gợi ý là bản nháp. Tạo cơ hội, lưu câu đã trả lời và tiếp quản không tự đăng bình luận hoặc gửi Messenger. Sale vẫn gửi từ kênh tương ứng. Không cam kết nhận diện mọi cách viết ngân sách, phiên bản máy hoặc yêu cầu từ chối.
- Tiếp quản dùng khóa hội thoại và hủy tác vụ AI `PENDING` hoặc `LEASED`. Không thể thu hồi tác vụ đã bắt đầu gửi. Với `UNCERTAIN`, đối chiếu trên kênh gốc trước khi hành động.
- Nếu hai thẻ CRM cũ đã tách riêng cho bài và Inbox, hoặc khác người phụ trách, kiểm tra trong phễu. Không tự gộp hay xóa lịch sử. Hệ thống tránh tạo thêm thẻ cho cặp đã liên kết khi đồng bộ lại.
- Khi có phản hồi mới hoặc sale khác đổi giai đoạn, máy chủ có thể trả 409. Mở lại bài và kiểm tra trước khi lưu. API nội bộ `POST /api/leads/journey/{post_id}` yêu cầu quyền quản trị và CSRF.
- Dùng lại bảng của V3.9 và CRM. Không có migration riêng cho V4.5. Nếu nâng từ bản cũ, sao lưu rồi chạy `uv run alembic upgrade head` trong `bridge`. Kiểm tra `0016_hunt_replies` và khởi động lại ứng dụng.

**Mã và kiểm thử** · [Luồng tư vấn](../bridge/app/hunting/journey.py) · [Phễu CRM](../bridge/app/autosale/pipeline.py) · [Giao diện](../bridge/app/web/templates/hunt_journey.html) · [Kiểm thử V4.5](../bridge/tests/test_hunting_journey.py).
