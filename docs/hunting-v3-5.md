# Săn khách · Giai đoạn 3 (V3.0–V3.5)

> Tài liệu theo mốc phát triển. Xem [toàn bộ kế hoạch](55-citilap-auto-roadmap.md) và [bản Săn khách V4.5](hunting-v4-5.md) để biết hành vi hiện tại.

## Cách vận hành

| Phiên bản | Hành vi |
| --- | --- |
| V3.0 | Đọc bài và cập nhật của chủ bài. Tách nhu cầu mua gấp, tìm mẫu, ngân sách, so sánh, hỏi giá và thu đổi. Loại bài rao bán, hỗ trợ kỹ thuật và bài đã đóng. |
| V3.1 | Xếp tối đa 5 cơ hội còn mở mỗi sale trên bảng ca. Mở mục Tư vấn ở từng bài để xem điểm thành phần và mã máy lúc phân tích. |
| V3.2 | Lọc máy CON_HANG theo mẫu và thông số nhận diện được. Ưu tiên trong ngân sách. Với “tầm”, “khoảng”, “quanh” cho phép cao hơn tối đa 5% khi chưa có cập nhật và không có trần cứng. Không thấy máy phù hợp thì chỉ gợi ý câu hỏi. |
| V3.3 | Ghép mẫu đã duyệt, thông tin từ kho và câu hỏi theo công việc, ưu tiên hoặc thời gian mua. Hỏi giá, đổi máy, so sánh, yêu cầu mơ hồ và ảnh cần đối chiếu đều chuyển sale xem lại. |
| V3.4 | Playwright kiểm tra bài và ô nhập, gửi một lần, tìm đúng nội dung, tác giả sale và liên kết comment_id mới của bài. Khi đã lưu ID, chỉ nhận phản hồi đúng nhánh của chủ bài. |
| V3.5 | Một cơ hội đang giữ khách theo ID tác giả cho AI_AUTO và AI_DRAFT. SHADOW không giữ khách. Chuyển sale khi chưa chạy tác vụ. Không chia một bài V3 cho nhiều nick. |

Điểm tối đa 100 gồm nhu cầu 25, khớp kho 25, có ngân sách và máy phù hợp 15, thời điểm mua 15, chủ bài bổ sung 5, độ mới 5 và đánh giá AI 10. Từ 85 là rất nóng, 70–84 ưu tiên, 50–69 cân nhắc. Điểm thấp hơn chỉ theo dõi. Giới hạn hoạt động, kiểm tra kho trước gửi và quyền của nhóm vẫn áp dụng.

## Triển khai và kiểm tra

1. Sao lưu DB, dừng worker, chạy `uv run alembic upgrade head` trong `bridge`. Phiên bản 0015_hunt_cases thêm bảng lưu phân tích và khóa tác giả. Khởi động lại để nạp mẫu tư vấn.
2. Bắt đầu với SHADOW. Kiểm tra bài có ngân sách cứng, sai model, thiếu thông số, khách đăng hai nhóm và chủ bài đổi yêu cầu. Trạng thái giữ khách tách khỏi lịch sử thực sự liên hệ. Sau thời hạn author_cooldown_days (ít nhất 1 ngày), chỉ giải phóng khi khách xuất hiện lại và không còn tác vụ chờ, đang xử lý hay chưa rõ kết quả.
3. Trước khi bật tự động, kiểm tra phiên đăng nhập có ID Facebook và xác minh bố cục trên nhóm thử nghiệm được phép. Không xác định được đúng bài hoặc ô nhập thì dừng. ID không rõ, nhiều kết quả hoặc chờ duyệt sau gửi đều phải kiểm tra thủ công, không tự gửi lại.
4. Extension cũ cần trả external_id dạng số của bình luận, khác mã bài, và parentCommentId cho phản hồi. Nếu thiếu ID sau khi báo gửi, kết quả là UNCERTAIN. Bridge chỉ kiểm tra dữ liệu extension cung cấp. Xác minh DOM trực tiếp áp dụng cho Playwright.
5. Khi cần dừng, bật STOP_ALL và kiểm tra các tác vụ đang gửi trước khi thay phiên bản. Hạ migration về 0014 sẽ xóa bảng phân tích và quyền giữ khách. Sao lưu trước khi hạ.

Kiểm thử tự động dùng SQLite và trình duyệt giả lập. Cần kiểm tra riêng trên Facebook thực và PostgreSQL nhiều worker trước khi mở rộng.
