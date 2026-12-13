# Hộp chat · Từ bản cải tiến đầu tiên đến V5.0

[Tiến độ hai phân hệ](55-citilap-auto-roadmap.md) · [Bàn giao từ Săn khách](hunting-v4-5.md) · [Kiểm chứng và tồn đọng](57-upgrade-verification.md)

**Phạm vi** · Tám commit của phiên Hộp chat trên `codex/inbox-upgrade`. Commit đầu không ghi số phiên bản. Những mốc đi chung một commit được giữ cùng nhau để có thể kiểm tra chính xác. V5.0 là phiên bản tính năng của Inbox, không phải phiên bản toàn bộ CitiLap Auto.

## Chat qua 9Router và Cloud AI

Mỗi lượt, model đọc tin khách, lịch sử gần nhất, ngữ cảnh đã lưu, ghi chú của Sale, tri thức đã học và dữ liệu từ `CatalogAdapter`. Model tự nhận diện yêu cầu, chọn máy, đối chiếu giá và cấu hình, viết câu trả lời và cập nhật trí nhớ. Hàng đang về có trạng thái riêng và không kèm giá bán. Không có danh sách máy lọc theo ngân sách, điểm tối thiểu hay bước viết lại theo từ khóa trong luồng chat này.

Model chọn trả lời, giữ nháp hoặc chuyển Sale. Khi model trả `opt_out`, hệ thống lưu thẻ **Dừng liên hệ**, xóa nháp và hủy lịch nhắn tiếp. Ứng dụng kiểm tra quyền, định dạng, mã SKU và đối chiếu bản ghi kho trước khi gửi. Model chịu trách nhiệm về nội dung câu chữ, kể cả giá và thông số. Kiểm tra mã SKU không đảm bảo từng chi tiết trong lời tư vấn đều đúng.

Thời gian chờ mặc định của 9Router là 90 giây mỗi model cho chat, cấu hình bằng `AI_CHAT_TIMEOUT_SECONDS`. Khi hết thời gian chờ cả hai model, kiểm tra trạng thái trong Inbox trước khi nhắn tiếp. Ứng dụng không thay lời AI bằng mẫu trả lời khi kết nối lỗi.

## Lịch sử triển khai

| Mốc | Việc đã có trong mã | Cách đối chiếu |
| --- | --- | --- |
| [Nền Inbox](https://github.com/longnguyen1009/citilap-auto/commit/cd31a7caf3bb1343d793c16eb4eb77253f515a7c) | Chỉnh bố cục, tìm theo nội dung tin nhắn, hiển thị ngữ cảnh khách, kiểm tra mẫu và phiên bản máy trong báo giá. | [Đối chiếu model](../bridge/app/content/inbox_model.py) · [Trạng thái khi đổi chat](../bridge/tests/check_inbox_state_races.mjs) |
| [V3.1–V3.5](https://github.com/longnguyen1009/citilap-auto/commit/e3b0233cb37cf58620e634d75789bce43be8b314) | Tách điều khách xác nhận, xử lý đính chính, phân loại nhu cầu, chọn chiến lược, xếp máy theo kho và ngân sách, rà lại câu trả lời. Áp dụng vào trợ lý, worker và chăm sóc lại. | [Sales Brain](../bridge/app/brain/sales_brain.py) · [Tình huống khách quay lại, đổi mẫu, trần giá](../bridge/tests/test_sales_brain.py) |
| [V3.6–V3.8](https://github.com/longnguyen1009/citilap-auto/commit/87b89db77d43c573d163061d2d265611688eeadd) | Hướng dẫn sale theo tình huống, xem xét kịch bản trước khi dùng, điều chỉnh lời chăm sóc theo ngữ cảnh và tổng hợp kết quả. | [Sales Coach](../bridge/app/autosale/sales_coach.py) · [Kiểm thử](../bridge/tests/test_sales_coach.py) |
| [V3.9–V4.1](https://github.com/longnguyen1009/citilap-auto/commit/ca11516646415c40b632992447691802aeee6d0e) | Bộ tình huống tiếng Việt, lập phương án từ dữ kiện, xử lý khách sửa yêu cầu, tránh hỏi lặp và tránh tư vấn nhầm đời máy. Kiểm tra cả nội dung AI viết lại. | [Kịch bản](../bridge/tests/test_sales_v41.py) · [Nhà cung cấp AI giả lập](../bridge/tests/test_v41_provider.py) |
| [V4.2–V4.4](https://github.com/longnguyen1009/citilap-auto/commit/2ea5983cac5c31d8a2c873ec5c924d55775e7b86) | Kiểm chứng thông số theo SKU, phân biệt câu hỏi với yêu cầu bắt buộc, quản lý sở thích dài hạn, sửa hoặc đặt lại dữ liệu và hướng dẫn bước tiếp theo. | [Tư vấn laptop](../bridge/app/laptop_advisor.py) · [Bộ nhớ](../bridge/app/autosale/advisor_memory.py) · [Kiểm thử](../bridge/tests/test_sales_v44.py) |
| [V4.5–V4.6](https://github.com/longnguyen1009/citilap-auto/commit/d05b59d548107371cd25e36c57b7d84d34940bb3) | Chấm điểm và rà lại câu trả lời, ưu tiên hội thoại, chia vùng làm việc thành năm thẻ. Bảo toàn nháp sale đã sửa và làm mất hiệu lực điểm cũ khi sửa nội dung. | [Giao diện](../bridge/app/web/templates/inbox.html) · [Kiểm thử thao tác](../bridge/tests/check_inbox_v46.mjs) |
| [V4.7–V4.9](https://github.com/longnguyen1009/citilap-auto/commit/e4c1c7fad77386e03beca5b3d8e7fb5be8458917) | Duyệt ví dụ tư vấn thắng đơn, ghi nhận yêu cầu báo hàng về, đo kết quả theo nhóm hội thoại và cách xử lý AI. | [Ví dụ và chỉ số](../bridge/app/autosale/sales_report.py) · [Báo hàng](../bridge/app/autosale/stock_watch.py) · [Đo lường](../bridge/app/sales_insights.py) |
| [V5.0](https://github.com/longnguyen1009/citilap-auto/commit/3d828b320331409f64b3c6551c93b40dcdf6d920) | Giới hạn AI theo tài khoản, kiểm tra lại khi gửi, chặn tác vụ thuộc cấu hình cũ, chặn chăm sóc tự động trong chế độ thử có điều kiện. | [Điều khiển](../bridge/app/autosale/inbox_control.py) · [Kiểm thử](../bridge/tests/test_inbox_v5.py) |

## Sale sử dụng ở đâu?

Trong **Hộp chat** (`/inbox`), chọn đúng tài khoản và hội thoại. Dùng Alt+1 đến Alt+5 để mở **Tổng quan**, **AI tư vấn**, **Kho máy**, **Chốt đơn**, **Lịch sử**. Nếu khách đổi từ một cấu hình khác sang mẫu mới, xác minh lại đời máy, yêu cầu bắt buộc và trần giá trước khi dùng gợi ý. Ghi chú nội bộ không phải tin gửi khách.

- **Bộ nhớ** lưu các thông tin có căn cứ. Kiểm tra nguồn trước khi nhập từ hồ sơ khác. Khi khách đính chính, sửa hoặc đặt lại thông tin. Việc sửa sở thích không thay đổi quyền liên hệ.
- **Báo hàng về** cần yêu cầu rõ của khách. Luồng này xét tin khách gần nhất trong 30 ngày và kiểm tra lại khi sale thao tác. Sale tạo bản nháp, không ghi đè bản nháp đang có. Không xem hàng sắp về là hàng sẵn có.
- **Hiệu quả Sale** tại `/brain?tab=sales` tổng hợp 30 ngày gần nhất. Tỷ lệ chốt chỉ tính hội thoại đã có kết quả. Ví dụ học từ ca WON cần QA ít nhất 80, lọc nội dung nhạy cảm và người duyệt. Điểm QA chỉ phục vụ duyệt ví dụ học. So sánh các nhóm hội thoại không tự chứng minh AI làm tăng doanh số.

## Quyền gửi V5.0

Vào **Hiệu quả Sale → Kiểm soát AI Sale**. Chọn riêng cho mỗi tài khoản. Đây là lớp giới hạn bổ sung, không tự bật quyền gửi Messenger hoặc bỏ qua người thật đang tiếp quản.

| Chế độ | Phản hồi mới | Chăm sóc lại |
| --- | --- | --- |
| Theo cấu hình hiện tại · `inherit` | Dùng quyền và kiểm tra sẵn có. Đây là mặc định khi chưa cấu hình. | Vẫn chịu kiểm tra kết quả và yêu cầu ngừng liên hệ. |
| Sale duyệt · `review` | Giữ câu AI ở nháp, chặn tự gửi. | Chờ sale duyệt. |
| Tự động có điều kiện · `pilot` | AI chọn trả lời, cơ hội OPEN hoặc QUALIFIED, có SKU còn hàng, không kèm SKU đang về và tin khách mới nhất vẫn khớp. | Chờ sale duyệt. |

Trước khi gửi, worker đối chiếu phiên bản chính sách, quyền tiếp quản, ngữ cảnh, tin cuối của khách, SKU và ảnh chụp dữ liệu kho. Đổi chế độ chặn tác vụ cũ ngay cả khi đổi ngược trở lại. Không thu hồi được tác vụ đã bắt đầu gửi. Nếu khách cần người thật, dùng tiếp quản và đối chiếu trạng thái `HUMAN_ACTIVE`. Không gửi lại kết quả `UNCERTAIN` khi chưa xác minh.

## Liên hệ với Săn khách V4.5

Sale bấm **Tiếp quản Inbox** tại bài Group sau khi có tin khách phù hợp. Hệ thống chỉ liên kết hội thoại có sẵn, ghi tóm tắt nội bộ và mở đúng khách. Trạng thái người thật xử lý được ưu tiên hơn chế độ thử AI. Khi khách đổi ngân sách trong Inbox, mở lại phần Chăm sóc để xem phương án mới. Cần thử thực tế với mã luồng Messenger khác ID Facebook, nhiều sale và dữ liệu kho thay đổi trước khi mở rộng.
