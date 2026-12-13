# Săn khách V2.6–V2.9

> Tài liệu theo mốc phát triển. Xem [toàn bộ kế hoạch](55-citilap-auto-roadmap.md) và [bản Săn khách V4.5](hunting-v4-5.md) để biết hành vi hiện tại.

## Bật thử

Dùng một tài khoản được phép truy cập group, đặt Group ở `SHADOW`, Messenger ở `HUMAN_ONLY` và kiểm tra hàng đợi có sẵn trước khi bật Worker. Xem [hướng dẫn ca làm việc](hunting-v2-5.md). Nếu dùng Alembic, chạy `uv run alembic upgrade head` trong thư mục `bridge`. Bản 0014 tạo bảng `hunt_contexts` theo nhóm và ID bài viết.

Mở **Săn khách → Ảnh và bình luận** trên dòng bài viết. Bảng ca làm việc hiển thị số ảnh có thông số hoặc giá, tổng số ảnh nhận diện, số bình luận và số bài cần kiểm tra. Các số liệu này tính cả kết quả được lưu từ lượt trước.

| Cấu hình | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `HUNTING_PHOTO_LIMIT` | 6 | Số ảnh tối đa mỗi lượt quét nhóm, cho phép từ 1 đến 12 |
| `HUNTING_OCR_ENABLED` | true | Nhận dạng chữ cục bộ trên Windows |
| `HUNTING_VISION_MODEL` | trống | Tên model đa phương thức do chủ shop cấu hình trong 9Router |

Khởi động lại Bridge sau khi thay đổi cấu hình. Không cần thêm khóa API cho OCR. Trên Windows 64 bit, OCR dùng bộ nhận dạng Windows, ưu tiên en-US để đọc mã máy, và trình biên dịch .NET Framework 4 trong thư mục hệ thống. Nếu thiếu thành phần này, kết quả chưa đọc được sẽ hiện trong bảng. Không cài thêm dịch vụ chạy nền.

Khi dùng `direct_9router` và đặt tên model Vision, ảnh JPEG của sản phẩm được gửi cho 9Router theo cấu hình hiện có. Ảnh có thể chứa dữ liệu cá nhân. Chỉ bật khi được phép và đã kiểm tra cách nhà cung cấp xử lý dữ liệu. Để trống tên model để giữ xử lý ảnh cục bộ. Luồng AI văn bản hiện có vẫn có thể nhận thông số trích xuất và lời chủ bài đã lọc một số thông tin cá nhân. Bridge không lưu tệp ảnh vào nhật ký.

## Hành vi và giới hạn

- V2.6 nhận diện liên kết ảnh thuộc bài, bỏ qua avatar và ảnh nằm trong bình luận. Nếu ảnh ghép có dấu cộng, hệ thống thử mở trình xem và chuyển ảnh trong hộp thoại. Khi không mở được, hệ thống thử đọc các ảnh thu nhỏ nhìn thấy. Tối đa 12 vị trí mỗi bài. Lần gặp lại ưu tiên phần chưa đọc nếu các ID ảnh còn khớp.
- V2.7 tách model, CPU, GPU, RAM, dung lượng, màn hình và giá tham khảo. Cảnh báo khi OCR và Vision mâu thuẫn hoặc OCR lẫn số 0 với chữ O trong giá. Không suy ra tình trạng máy, thông tin bảo hành hoặc tồn kho từ ảnh.
- V2.8 đọc tối đa 40 bình luận có thể nhận diện, kèm quan hệ trả lời qua ID hoặc cấu trúc lồng nhau. Chỉ đánh dấu chủ bài khi ID khớp. Người khác hỏi hoặc báo đã mua không đại diện cho chủ bài. Nếu Facebook không hiển thị hết nhánh, cần mở bài gốc kiểm tra.
- V2.9 giữ nguyên nội dung gốc. Lời bổ sung từ chủ bài và thông số tham khảo hỗ trợ phân loại, soạn nháp. Giá trong ảnh và bình luận của người khác không được đưa vào phần thông tin bổ sung cho AI. Chỉ dữ liệu kho được dùng để báo giá CitiLap.
- Bài chỉ có ảnh cần người duyệt. Bài có cập nhật của chủ bài, có ảnh hoặc thiếu ngữ cảnh được giữ để kiểm tra trước khi AI gửi. Khi phát hiện dấu hiệu đã mua hoặc từ chối, bản ghi được đánh dấu và lần kiểm tra gửi kế tiếp chặn tác vụ AI đã xếp hàng. Không thu hồi bình luận đã gửi. Nếu thay đổi chưa được quét, hệ thống chưa biết thông tin mới.
- Một lượt đọc có giới hạn thời gian và phụ thuộc vào giao diện Facebook. Phần này chưa bao gồm tự trả lời đúng nhánh hoặc nhắn riêng cho người bình luận.

## Kiểm thử

Trong `bridge`, chạy `uv run pytest -q tests/test_hunting_context.py tests/test_hunting_shift.py`. Các kiểm thử dùng dữ liệu giả, không cần tài khoản Facebook hoặc dịch vụ Vision thật.
