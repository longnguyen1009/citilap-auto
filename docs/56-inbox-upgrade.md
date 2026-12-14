# Hộp chat · Từ bản cải tiến đầu tiên đến bản thử V5.5

[Tiến độ hai phân hệ](55-citilap-auto-roadmap.md) · [Bàn giao từ Săn khách](hunting-v4-5.md) · [Kiểm chứng và tồn đọng](57-upgrade-verification.md)

**Phạm vi** · Nhật ký đến V5.0 gồm tám commit của phiên Hộp chat trên `codex/inbox-upgrade`. V5.1 và V5.2 chạy trên mã cục bộ.

## V5.3–V5.5 · Thử trên mã cục bộ

- **Sửa nháp** · Khi chọn cho AI học, Sale có thể chọn lý do sửa. Chỉ lưu nhãn đã chọn cùng ví dụ đã xác nhận. Không đưa chỉ dẫn riêng vào mẫu. Tác vụ xếp hàng giữ ID tin khách và ID phản hồi, chờ biên nhận. Không học từ trạng thái chưa rõ.
- **Tra tài liệu** · AI tra kỹ năng theo mã, đọc tiếp bằng `next_offset`. Ví dụ đã duyệt có mã, nguồn, thời điểm, phạm vi Sale và lý do sửa nếu có. Có thể tra lại mã `kb_` hoặc `chat_`. Thu hồi quyền duyệt có hiệu lực ở lần đọc sau. `source_errors` báo lỗi riêng từng nguồn.
- **Ảnh Messenger** · Tin mới có chữ kèm ảnh qua webhook hoặc đồng bộ bù được xét theo quyền hiện có. Tin chỉ có tệp không kích hoạt trả lời. Mặc định AI nhận chữ và trạng thái chưa đọc được, không nhận URL ký số. Chỉ khi đã có quyền gửi hình cho 9Router mới đặt `AI_APPROVED_INBOUND_IMAGES` thành JSON ánh xạ ID Message nội bộ sang SHA-256 của nội dung tệp cache. Chỉ đọc một ảnh mới nhất khớp chính xác, tối đa 8 MB và 16 triệu điểm ảnh, chuyển JPEG cạnh tối đa 1024. Không áp dụng cho Cloud AI, nhiều ảnh, phiên thử giới hạn hoặc ảnh chỉ có URL. Ảnh có thể chứa dữ liệu cá nhân ngay cả khi đã bỏ siêu dữ liệu.
- **Ảnh máy** · `AI_VERIFIED_PRODUCT_IMAGES` ánh xạ SHA-256 của MediaAsset đã kiểm tra sang SKU. Ảnh cần khớp cả hai mới được ghi nhận là ảnh sản phẩm. Không xác nhận Serial. Ảnh kho khác chỉ minh họa. Quyền đính kèm được xét riêng.
- **Đo hiệu năng** · Từ `bridge`, `uv run python -m app.cli kpi-report` có `chat_performance.direct` và `tools`. P50/P95 tính theo thứ hạng gần nhất. Xem cỡ mẫu `n` riêng từng chỉ số. `queue_ms` là thời gian chờ suất gọi model. `model_ms` gồm cả dự phòng trong vòng. `last_message_to_flush_ms` tính từ tin cuối trong lô. Thời gian đến quyết định và biên nhận chỉ tính tác vụ có đủ dấu thời gian. Biên nhận kênh không xác nhận khách đã đọc.
- **Chạy nháp chủ động** · `uv run python -m app.cli sales-shadow stock ID_HOI_THOAI`, `sales-shadow followup ID_LICH` hoặc `sales-shadow group ID_BAI` với cùng tiền tố. Chỉ dùng nguồn được phép. Lệnh có gọi nhà cung cấp AI đã cấu hình, có thể phát sinh phí và ghi audit. Chỉ in kết quả, không tạo tác vụ gửi, không đổi lịch hoặc lưu vào ô chat. Cần yêu cầu báo hàng còn hiệu lực, lịch đến hạn hoặc bài đã ghi SHADOW trên tài khoản SHADOW tương ứng.

## V5.2 · Quyết định và kinh nghiệm của AI

Với 9Router hoặc Cloud AI, model tự đọc lời khách, lịch sử, hồ sơ và chỉ dẫn Sale. AI tự chọn lúc tra kho, tra bài học, hỏi thêm hoặc dừng. Ứng dụng không dùng từ khóa để chọn câu trả lời.

| AI chọn | Kết quả trong Hộp chat |
| --- | --- |
| Trả lời | Gửi nguyên câu AI soạn nếu đủ quyền và đối chiếu được dữ kiện. Chế độ duyệt vẫn giữ nháp. |
| Chờ | Kết thúc lượt, không gửi và không đặt lịch. AI có thể cập nhật trí nhớ cho lần sau. |
| Giữ nháp | Sale xem, sửa hoặc bỏ. AI chưa ghi nhận là đã nói với khách. |
| Bàn giao | Chuyển sang chờ Sale. AI không tự giành lại cuộc chat. |
| Dừng liên hệ | Gắn nhãn dừng, hủy chăm sóc đang chờ và ngăn AI gửi tiếp. |

**AI nhờ Sale** là ghi chú về một việc như chụp ảnh. AI vẫn có thể tư vấn câu tiếp theo. Khi Sale đã làm xong, có thể cập nhật **Chỉ dẫn cho AI** trong cuộc chat để AI biết kết quả.

**Khi dữ kiện không khớp**, AI nhận lỗi cùng nguồn mới và có thể tự sửa một lần hoặc đổi quyết định. Trước khi gửi tin có dẫn máy, ứng dụng đọc lại nguồn kho. Nếu kho đổi, không đọc được hoặc chưa xác minh được, lượt đó dừng. Lỗi kỹ thuật không tự chuyển hội thoại cho Sale.

### AI học như thế nào?

- **Riêng từng khách** · AI cập nhật điều khách xác nhận, điều khách sửa và cách trao đổi phù hợp. Dự kiến trả lời chỉ thành lịch sử đã nói sau khi có bằng chứng gửi. Các thao tác sửa, đặt lại giữ nguyên như V5.1.
- **Dùng lại cho khách khác** · AI có thể tự đề xuất bài học ngay trong lượt tư vấn. Sau biên nhận gửi thành công hoặc khi AI chọn chờ, xem **AI Hub → Bộ nhớ Sale → Bài học AI đề xuất từ Hộp chat**. Duyệt kinh nghiệm có thể áp dụng chung, bỏ qua nội dung riêng hoặc thiếu căn cứ. AI cùng hồ sơ Sale tự chọn lúc tra bài đã duyệt. Chọn **Thu hồi** để gỡ khỏi các lần tra cứu sau.
- **Câu Sale sửa** · Nếu chọn cho học, ứng dụng ghép câu trả lời với tin khách tại thời điểm nhấn gửi. Từ V5.3, biên nhận đến sau cũng được xử lý. Tin còn xếp hàng, lỗi hoặc chưa rõ kết quả không tạo mẫu. Chỉ dẫn riêng không thay cho câu khách.

Trí nhớ lưu trong cơ sở dữ liệu. Không huấn luyện lại trọng số model. Mẫu tư vấn không có thẩm quyền xác nhận giá, cấu hình hay tình trạng máy. Xem [kết quả và giới hạn](57-upgrade-verification.md).

## V5.1 · Chỉ dẫn Sale và trí nhớ

Trong **Hộp chat**, chọn đúng khách. Với 9Router và Cloud AI có ba cách ghi chú.

| Muốn làm gì | Thao tác | Hiệu lực |
| --- | --- | --- |
| Hướng dẫn cho một câu | Nhập yêu cầu ở ô soạn rồi chọn AI soạn nháp | Chỉ lần gợi ý này |
| Hướng dẫn cho cả cuộc chat | Mở **AI tư vấn**, mở **Bộ nhớ tư vấn**, nhập tối đa 240 ký tự và chọn **Lưu chỉ dẫn cho AI** | Đến khi sửa, gỡ hoặc đặt lại. Ví dụ “Sale nhận chụp ảnh máy, chưa gửi. Khách muốn trao đổi ngắn gọn.” |
| Để lại lời nhắn cho đồng nghiệp | Dùng **Ghi chú nội bộ Sale** | Không đưa vào yêu cầu tư vấn của AI |

**Sửa hoặc gỡ chỉ dẫn** giữ lịch sử. Sửa hồ sơ hay thay chỉ dẫn làm mất hiệu lực bản soạn cũ, hủy nháp và lượt AI đang chờ. Muốn xem ngay, chọn soạn nháp. Thao tác sửa không tự gửi lại lời khách.

**Quên nhu cầu** gỡ chỉ dẫn, hủy lịch chăm sóc bán hàng đang chờ và đặt mốc mới cho AI. Sale vẫn xem được tin cũ. Trước khi có tin mới, AI chờ. Yêu cầu ngừng liên hệ vẫn có hiệu lực. Các mốc cũ trước V5.1 được giữ để tránh khôi phục dữ liệu đã đặt lại.

AI đọc phần bàn giao Group đã liên kết đúng tài khoản, báo giá lịch sử có thời điểm và trạng thái tiếp quản. Dữ liệu này chỉ cung cấp bối cảnh. Nháp và tin chưa rõ kết quả không phải bằng chứng đã gửi. Xem [các tình huống đã kiểm tra](57-upgrade-verification.md).

## Chat qua 9Router và Cloud AI

Mỗi lượt, model nhận tin mới, lịch sử gần nhất và hồ sơ riêng của khách. Phần hướng dẫn chung của cùng một Sale giữ nguyên giữa các hội thoại để nhà cung cấp có thể dùng lại bộ nhớ đệm. Model tự nhận diện yêu cầu, tra kho, chọn máy, tìm ảnh, đọc tri thức đã học hoặc lịch sử cũ, viết câu trả lời và cập nhật trí nhớ. Kho CSV tối đa 6 cấu hình được gửi kèm. Kho lớn và Google Sheets chỉ được tra khi model yêu cầu. Bộ lọc tìm máy lấy tham số từ model.

Model chọn trả lời, giữ nháp hoặc chuyển Sale. Khi model trả `opt_out`, hệ thống lưu thẻ **Dừng liên hệ**, xóa nháp và hủy lịch nhắn tiếp. Ứng dụng kiểm tra quyền, mã SKU model đã thấy, ảnh đính kèm và giá trước khi gửi. Giá bán lấy từ `CatalogAdapter`, dự toán trả góp từ `copilot`. Hàng sắp về không kèm giá. Kiểm tra SKU không đảm bảo từng thông số trong câu chữ đều đúng.

## Chia tải và theo dõi chi phí

Trong **Cài đặt** (`/settings`), mặc định mỗi tiến trình cho phép 16 yêu cầu AI đồng thời, lấy tối đa 8 tin gần nhất và chờ 3 giây để gom tin liên tiếp trong chế độ tự trả lời. Tin mới đã tách riêng được bỏ khỏi phần lịch sử đi kèm. AI có thể tra thêm lịch sử của đúng cuộc trò chuyện sau lần đặt lại bộ nhớ gần nhất.

- **Danh sách model 9Router cho Inbox** nhận bí danh cách nhau bằng dấu phẩy. Để trống để dùng model chính và dự phòng. Chế độ phân hội thoại chọn ổn định theo tài khoản Sale và ID hội thoại. 9Router có thể tự chọn tài khoản khác bên trong một bí danh. Cloud AI chia giữa các nhà cung cấp đã bật. Model chuyên gia là tùy chọn, mỗi lần hỏi dùng thêm token.
- **Hệ thống** (`/system`) hiển thị token vào, ra và tỷ lệ token đầu vào đã dùng lại trong số lượt có dữ liệu cache. Thiếu số liệu cache không đồng nghĩa với tỷ lệ 0%. Gọi công cụ có thể cần thêm lượt model. Hãy đo số token, độ trễ và lỗi 429 trước khi tăng số luồng. Thêm tài khoản cùng hạn mức không làm tăng hạn mức chung.
- **Khi quá tải**, 9Router được gọi tối đa 3 bí danh khả dụng mỗi vòng. Thời gian chờ mặc định là 90 giây mỗi yêu cầu. Với 429 hoặc 503, ứng dụng tạm bỏ qua bí danh theo `Retry-After`. Khi hết lựa chọn, hàng đợi có thể thử soạn lại đúng một lần nếu cần chờ tối đa 60 giây và ngữ cảnh còn hiệu lực. Không thử lại tin đang gửi, kết quả `UNCERTAIN` hay tác vụ của phiên thử riêng.
- **Khi mất webhook**, tiến trình đồng bộ Meta đọc các trang tiếp theo đến mốc lần đọc trước, tối đa 16 trang, mỗi trang 8 hội thoại. Tin đã nhập được nhận diện theo ID. Đồng bộ lịch sử vẫn lưu tin cũ nhưng không tự trả lời tin quá một giờ hoặc lô thiếu thời gian hợp lệ. Hội thoại mới trên Fanpage Meta kết nối bắt đầu ở chế độ nháp.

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
