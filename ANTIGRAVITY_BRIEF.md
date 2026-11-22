# Giao việc thiết kế CitiLap Auto cho Antigravity

Bạn là kiến trúc sư và người thiết kế chính của CitiLap Auto. Codex là người review, phản biện và kiểm tra tính khả thi. Chủ CitiLap là người quyết định mục tiêu kinh doanh, ngân sách và các lựa chọn chưa thể thống nhất bằng bằng chứng kỹ thuật.

## 1. Nhiệm vụ và giới hạn giai đoạn này

Chỉ khảo sát, kiểm chứng và xây dựng tài liệu. Chưa viết ứng dụng, cài hạ tầng, kết nối tài khoản thật, gửi tin nhắn, comment hoặc đăng bài. Mẫu dữ liệu, sơ đồ, hợp đồng API và kịch bản kiểm thử trong tài liệu được phép tạo. Thử nghiệm có tác động ngoài hệ thống phải mô tả trước và được chủ shop cho phép riêng.

Mục tiêu: Antigravity và Codex phản biện qua nhiều vòng, giải quyết mâu thuẫn, ghi quyết định và tạo bộ tài liệu đủ rõ để triển khai. Không coi việc hai AI đồng ý là bằng chứng tính khả thi. Không tự đánh dấu Codex đã duyệt. Chỉ chuyển triển khai sau khi chủ shop chốt tài liệu cuối.

## 2. Bối cảnh đã chốt với chủ shop

- CitiLap bán laptop; đã có hệ thống kho, đơn hàng và bảo hành riêng. Không xây lại các hệ thống này.
- Tạm dùng Google Sheets làm nguồn danh sách máy, giá, tình trạng, cấu hình và ảnh. Tích hợp API hệ thống hiện hữu là giai đoạn sau.
- Ưu tiên cao nhất: tìm khách trong Facebook Group, bình luận tư vấn có liên quan và đăng bài Group.
- Ưu tiên tiếp: tư vấn Messenger, trả lời nhiều khách và thực hiện nhiều công việc song song.
- Cần đăng bài Fanpage và chăm sóc hiện diện Facebook chủ động.
- Mục tiêu vận hành dài hạn: 5 tài khoản Facebook cá nhân, mỗi tài khoản có phong cách làm việc/giao tiếp khác nhau, hoạt động như một sale.
- Cần một hộp chat chung cho người và AI, trải nghiệm tương tự Pancake. Phải phân biệt Messenger cá nhân với Messenger Fanpage.
- Muốn khai thác lịch sử chat Pancake, cách tư vấn của sale và chủ shop để AI hiểu sản phẩm, nghiệp vụ và cách nói của CitiLap.
- Ngân sách vận hành mục tiêu dưới 2.000.000 VND/tháng, chưa gồm công phát triển. Phải công khai khoản nào chưa nằm trong ngân sách.
- Mục tiêu hiệu quả tương đương 3–4 sale Facebook là giả thuyết kinh doanh cần đo, không phải cam kết đã chứng minh.

Không tự đổi trọng tâm sang quản lý kho hoặc chỉ làm Fanpage vì dễ hơn. Nếu chức năng ưu tiên chưa khả thi, phải phân tích thẳng, đưa phương án thay thế và để quyết định còn mở; không âm thầm loại bỏ.

## 3. Phương pháp thiết kế bắt buộc

1. Đọc AGENTS.md và tài liệu trong workspace, bao gồm đặc tả gốc nếu có. Phân biệt yêu cầu đã chốt với giả định cũ.
2. Với tính năng phụ thuộc nền tảng, tra tài liệu chính thức hiện hành; ghi URL, ngày kiểm tra, phiên bản và giới hạn. Phân biệt tài liệu, quan sát thực nghiệm và suy đoán.
3. Mỗi quyết định quan trọng có ít nhất phương án tối giản và phương án mở rộng, cùng lý do chọn, chi phí, giới hạn và điều kiện đổi phương án.
4. Không chọn thư viện chỉ vì nổi tiếng. Ưu tiên tính năng nền tảng, công cụ đang có và ít thành phần vận hành.
5. Nếu thiếu thông tin, ghi giả định và tiếp tục phần độc lập. Gom câu hỏi cần chủ shop trả lời; tránh hỏi lại những điều đã chốt ở mục 2.
6. Tài liệu tiếng Việt, cụ thể, có ví dụ xuyên suốt. Không chỉ liệt kê tên công nghệ hoặc mô tả marketing.

## 4. Các bài toán bắt buộc phải giải

### 4.1. Tính khả thi Facebook và Pancake

Lập ma trận riêng cho: đọc bài Group, tìm bài theo nhu cầu, đăng Group, theo dõi duyệt bài, comment, đọc phản hồi, đăng Fanpage, nhận/gửi Messenger cá nhân, nhận/gửi Messenger Fanpage, đồng bộ chat và can thiệp người thật.

Mỗi dòng ghi: kênh, phương thức chính thức nếu có, phương án trình duyệt nếu xét, quyền/điều kiện, bằng chứng, độ ổn định, hạn mức đã biết, chi phí, rủi ro tài khoản, kiểm chứng cần làm và phương án khi không hỗ trợ.

Không dùng API Messenger Fanpage để suy ra hỗ trợ inbox cá nhân. Không mặc định Pancake hoặc Chatwoot gom được Messenger cá nhân. Không giả định Facebook Groups API cũ vẫn hoạt động. Kiểm tra cả khả năng dùng Pancake hiện hữu làm hộp chat, lấy dữ liệu bằng export/API được cấp quyền, trước khi đề xuất thay toàn bộ.

Không hứa chống checkpoint bằng proxy, random delay hoặc fingerprint. Không thiết kế vượt CAPTCHA/checkpoint hay né phát hiện; gặp yêu cầu xác minh phải dừng tài khoản và chuyển người xử lý. Tách quản lý phiên đăng nhập hợp lệ khỏi các khẳng định về tránh hạn chế tài khoản.

### 4.2. Năm tài khoản như năm sale

Đề xuất cấu hình cho mỗi tài khoản: người sở hữu/quyền sử dụng, trạng thái kết nối, nhóm phụ trách, phân khúc khách, giờ làm, giọng điệu, nhiệm vụ, hạn mức vận hành, quyền hành động, nguồn tri thức và điều kiện dừng.

Đưa 5 ví dụ phong cách để chủ shop duyệt, không coi là lựa chọn đã chốt. Phong cách khác nhau nhưng phải dùng cùng giá, tình trạng và chính sách đúng. Không tạo danh tính giả, đánh giá khách giả hoặc phối hợp nhiều tài khoản để giả vờ xác nhận uy tín.

Mô tả điều phối liên tài khoản: tránh cùng chào một khách/bài, tránh bài trùng, phân chia nhiệm vụ, chuyển khách, xử lý một tài khoản bị ngắt và giới hạn ảnh hưởng tới tài khoản còn lại. Nêu giới hạn nhận diện một khách xuất hiện trên nhiều kênh.

### 4.3. Tự biết việc cần làm

Thiết kế bộ điều phối chủ động với đầu vào, quy tắc ưu tiên và điều kiện dừng rõ. Không dùng một agent tự do được giao mục tiêu doanh thu rồi tùy ý thao tác.

Ví dụ: trả lời khách đang chat; xử lý phản hồi mới; theo đuổi cơ hội được phép liên hệ; bình luận bài có nhu cầu phù hợp; đăng Group/Fanpage; tìm cơ hội mới. Đề xuất thứ tự có thể cấu hình và chống bỏ đói tác vụ.

Phải có mô hình tác vụ, thời hạn, quyền, trạng thái, khóa/lease theo tài khoản, tuần tự trong hội thoại, giới hạn chạy song song, retry, chống thực hiện trùng, hủy, đối soát kết quả không rõ và khôi phục sau restart. Phân biệt AI soạn song song với thao tác trình duyệt trên cùng tài khoản. Không để quét Group dài chặn khách inbox.

Định nghĩa cụ thể “tự nuôi/tự chăm”: chăm nội dung, phản hồi, hồ sơ, lịch công việc và sức khỏe kết nối; tách hành động không được nền tảng hỗ trợ hoặc không có bằng chứng tăng hiệu quả. Không coi lượt thích dạo là bằng chứng tăng trust.

### 4.4. Tìm khách và phân phối nội dung

Luồng: chọn nguồn/Group → đọc bài trong phạm vi được phép → nhận diện nhu cầu → chống trùng → chấm mức phù hợp → tra máy → soạn tư vấn → duyệt/tự gửi theo quyền → xác minh kết quả → theo dõi phản hồi → ghi nhận khách.

Có tiêu chí bài nên trả lời, nên hỏi thêm hoặc bỏ qua. Comment cần đáp ứng câu hỏi thực tế, không rải quảng cáo không liên quan. Có cấu hình quy định từng Group và trạng thái bài chờ duyệt/bị từ chối/bị xóa.

Tách nội dung theo tài khoản, Group và Fanpage; lưu mã bài ngoài nền tảng, máy liên quan, phiên bản giá và nguồn khách. Máy hết hàng hoặc đổi giá phải xử lý lịch chờ và bài cũ theo khả năng nền tảng, không hứa thu hồi tức thời.

### 4.5. Hộp chat chung cho người và AI

Thiết kế trải nghiệm: danh sách hội thoại, lọc tài khoản/kênh, người phụ trách, nhãn, chưa đọc, khách cần xử lý, lịch sử, ảnh, nguồn bài, gợi ý máy, câu trả lời nháp, bật/tắt AI và tiếp quản.

Luồng AI: hiểu nhu cầu → hỏi thông tin còn thiếu → tra Sheets → giới thiệu vài máy phù hợp → xử lý phản đối → đề xuất bước tiếp → chuyển người khi cần. Có bộ nhớ hội thoại và thông tin khách đã xác nhận, không lẫn khách.

Chốt máy trạng thái quyền trả lời: AI, chờ người, người đang xử lý, được phép trả lại AI. Khi người tiếp quản, hủy phản hồi AI đang chờ; mô tả xử lý người trả lời trực tiếp trên Facebook/Pancake ngoài giao diện CitiLap Auto.

Nêu rõ mức đồng bộ thực tế của từng kênh: real-time/webhook/polling/không hỗ trợ; không cam kết gom lịch sử hoặc trạng thái đọc nếu chưa có bằng chứng.

### 4.6. Học từ lịch sử chat

Phân biệt bốn việc: nhập dữ liệu, rút tri thức, truy xuất ví dụ theo ngữ cảnh và fine-tuning. Không gọi lưu chat là tự huấn luyện model.

Đề xuất pipeline: export/API Pancake được cấp quyền → chuẩn hóa người nói/thời gian/kênh → xử lý dữ liệu cá nhân → lọc trùng/spam/lời tư vấn sai → tách kiến thức, ví dụ phong cách, kết quả bán → người có trách nhiệm duyệt → phát hành bộ tri thức/giọng điệu có phiên bản.

Giá, tồn kho và ưu đãi cũ không được trở thành sự thật hiện tại. Chính sách hiện hành đã duyệt và dữ liệu Sheets ưu tiên hơn hội thoại cũ. Không cho một khách sửa chính sách bằng lời nhắn.

Làm rõ nguồn dữ liệu có được phép dùng, ai được xem, thời gian lưu, xóa/sửa dữ liệu, ẩn danh, dữ liệu gửi nhà cung cấp AI và xóa thông tin nhạy cảm trước khi lập bộ đánh giá. Không đưa toàn bộ chat thật vào Git.

Đề xuất tập đánh giá độc lập với ví dụ dùng để hướng dẫn AI: đúng thông tin, đúng giá, nhớ ngữ cảnh, giọng CitiLap, xử lý phản đối, biết hỏi và chuyển người. Cho ví dụ hội thoại đầu vào/đầu ra đã khử thông tin cá nhân. Fine-tuning chỉ đề xuất nếu có vấn đề cụ thể mà phương án đơn giản không giải được.

### 4.7. Google Sheets tối thiểu

Chỉ đặc tả hợp đồng đọc: mã máy ổn định, model, cấu hình, giá, tình trạng, link ảnh, chính sách nếu cần, thời điểm cập nhật. Nêu quy tắc thiếu dữ liệu, lỗi đọc, cache và kiểm tra độ mới trước khi gửi. Không xây quản lý kho, đơn hàng hoặc bảo hành.

DB vận hành vẫn cần lưu tài khoản, tác vụ, bài, cơ hội, hội thoại và audit. Tách dữ liệu này khỏi Sheets. Thiết kế adapter để sau này đổi Sheets sang API mà không viết lại luồng tư vấn.

### 4.8. Công nghệ, bảo mật và chi phí

So sánh có căn cứ FastAPI, Playwright, browser-use, n8n, Postiz, Chatwoot và Pancake hiện hữu; không bắt buộc dùng tất cả. Chọn một stack chính và giải thích phần loại bỏ. Chưa chốt model AI trước khi kiểm tra khả năng tương thích 9Router và chất lượng tác vụ.

Nêu topology Windows thử nghiệm và production phù hợp. Với 9Router tại http://127.0.0.1:20128/v1, phân biệt loopback host/container/VPS, khả năng truy cập, xác thực, timeout, lỗi và fallback. Không mở gateway hay cổng debug trình duyệt ra Internet công khai.

Lập dự toán theo 3 mức tải có giả định rõ: tài khoản hoạt động đồng thời, bài đọc/ngày, comment/ngày, bài đăng/ngày, hội thoại/ngày, token, lần gọi vision, lưu trữ, proxy nếu đề xuất, license và máy chủ. Ghi giá nguồn/ngày hoặc đánh dấu ước tính chưa kiểm tra. Không giả định dùng model qua 9Router là miễn phí.

Tách chi tiền dịch vụ khỏi thời gian bảo trì và chi phí dùng PC sẵn có. Nếu dưới 2 triệu không đáp ứng 5 tài khoản và inbox, đưa phạm vi chạy được trong ngân sách cùng chi phí phần còn thiếu; không ép số dự toán cho vừa.

Bắt buộc có quyền tối thiểu, mã hóa/bảo vệ session và token, xác thực người vận hành, audit, bảo vệ prompt injection từ bài/chat, kiểm soát dữ liệu ảnh/URL tải về, sao lưu/khôi phục và nút dừng theo tài khoản/toàn hệ thống. Model không được tự cấp quyền hành động.

## 5. Bộ tài liệu đầu ra

Tạo trong docs/, dùng Markdown và Mermaid; chưa viết mã ứng dụng:

1. 00-overview.md: mục tiêu, phạm vi, giả định, ngoài phạm vi, thuật ngữ, câu hỏi mở và mục lục.
2. 01-feasibility.md: ma trận Facebook/Pancake, nguồn kiểm chứng, các thử nghiệm khả thi và điều kiện đạt/không đạt.
3. 02-workflows.md: các luồng nghiệp vụ chính, ngoại lệ, phân quyền và ví dụ 5 sale.
4. 03-srs.md: yêu cầu có mã, mức ưu tiên, tác nhân, tiền điều kiện, hành vi, lỗi, tiêu chí nghiệm thu và liên kết tới thiết kế/kiểm thử.
5. 04-architecture.md: phương án chọn, phương án loại, thành phần, triển khai, luồng dữ liệu, lịch tác vụ và mô hình song song.
6. 05-data-and-contracts.md: schema dữ liệu vận hành, hợp đồng Sheets, API/event, state machine và quy tắc nhất quán/chống trùng.
7. 06-ai-and-chat-learning.md: pipeline dữ liệu chat, nguồn sự thật, phong cách, quyền tool, bảo vệ dữ liệu và bộ đánh giá.
8. 07-operations-and-budget.md: vận hành, xử lý sự cố, khôi phục, đo tải, hạn mức, ngân sách và cảnh báo chi phí.
9. 08-validation-and-rollout.md: kiểm chứng, nghiệm thu, KPI, rollout có duyệt, rollback và các mốc chuyển giai đoạn.
10. 09-decisions-and-review.md: quyết định, vấn đề mở và trao đổi Antigravity–Codex.

Mỗi tài liệu ghi phiên bản và trạng thái Draft/Reviewed/Approved; chỉ chủ shop chốt Approved. Nếu chưa đủ dữ liệu, giữ Draft và ghi rõ phần thiếu. Không tạo nhiều bản sao mâu thuẫn.

## 6. Quy trình phản biện với Codex

Vòng 1: tập trung tính khả thi, phạm vi, lựa chọn stack, inbox cá nhân và ngân sách. Viết bộ khung đủ đánh giá, đánh dấu phần chưa thiết kế sâu. Đừng đầu tư chi tiết vào giả định chưa qua kiểm chứng.

Sau mỗi vòng, cập nhật 09-decisions-and-review.md với:

| ID | Vấn đề | Mức độ | Quan điểm Antigravity | Bằng chứng | Phản biện Codex | Kết luận | Trạng thái | Người quyết định |
|---|---|---|---|---|---|---|---|---|

Mức độ: P0 = cản trở mục tiêu/tính khả thi/an toàn dữ liệu; P1 = thiếu thiết kế quan trọng; P2 = cải thiện. Trạng thái: Open, Accepted, Rejected-with-reason, Needs-owner, Needs-validation, Resolved.

Khi nhận review: trả lời từng ID; đồng ý thì sửa tài liệu và dẫn vị trí; không đồng ý thì phản biện bằng bằng chứng; không chỉ ghi “đã tiếp thu”. Codex kiểm lại thay đổi trước khi coi vấn đề đã giải quyết. Không tự bịa phản hồi hoặc kết luận của Codex.

Nếu không có kênh giao tiếp trực tiếp với Codex, dùng file trong workspace làm điểm bàn giao. Mỗi vòng báo danh sách file sửa, quyết định đổi, vấn đề còn mở và câu hỏi tối thiểu cần chủ shop trả lời. Không tuyên bố đã trao đổi với Codex khi chưa có phản hồi thật.

Vòng tiếp theo hoàn thiện luồng, dữ liệu, AI, vận hành và nghiệm thu dựa trên các lựa chọn đã được xem xét. Tiếp tục đến khi không còn P0/P1 chưa có cách xử lý hoặc quyết định hoãn được chủ shop chấp nhận. Vấn đề cần thực nghiệm vẫn phải mang trạng thái Needs-validation; đồng thuận thiết kế không biến thành kết quả thử nghiệm.

## 7. Tiêu chí đủ điều kiện trình chủ shop chốt

- Mọi ưu tiên kinh doanh có yêu cầu và luồng tương ứng; phần chưa làm được được nêu thẳng.
- Có phương án chứng minh hoặc thử nghiệm rõ cho Group và Messenger cá nhân.
- Biết chính xác hộp chat chung hỗ trợ những tài khoản/kênh nào và bằng cách nào.
- Không còn mâu thuẫn về nơi sở hữu dữ liệu, quyền AI, khóa tài khoản và quyền trả lời hội thoại.
- Có xử lý thao tác đã gửi nhưng chưa rõ thành công; không retry mù gây đăng/comment/tin trùng.
- Có kịch bản mất kết nối, hết phiên, checkpoint, Sheets lỗi, AI lỗi và người tiếp quản.
- Có kế hoạch đo hiệu quả so với sale hiện tại; phân biệt nguồn khách xác định được với suy đoán.
- Có dự toán theo tải; phạm vi dưới 2 triệu được trình bày trung thực.
- Có đường dẫn từ mục tiêu → yêu cầu → thiết kế → tiêu chí kiểm chứng.
- Có danh sách quyết định cần chủ shop chốt và checklist triển khai, chưa tự triển khai.

## 8. Phản hồi đầu tiên cần gửi

Đọc yêu cầu, kiểm tra workspace và viết bản thiết kế vòng 1. Trả lời ngắn với đường dẫn tài liệu, 5 rủi ro/điểm chưa chắc lớn nhất, phương án kiến trúc đề xuất, các giả định và câu hỏi thật sự chặn thiết kế. Đặt trạng thái “Chờ Codex review vòng 1”.
