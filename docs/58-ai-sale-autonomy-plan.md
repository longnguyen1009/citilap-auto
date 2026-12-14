# AI Sale tự chủ trong Hộp chat

[Lộ trình](55-citilap-auto-roadmap.md) · [Tính năng hiện có](56-inbox-upgrade.md) · [Kết quả kiểm chứng](57-upgrade-verification.md)

**Cập nhật ngày 14/12/2026** · Đã nạp V5.2 vào Studio cục bộ. [Cách dùng](56-inbox-upgrade.md) · [Kết quả thử](57-upgrade-verification.md). V5.3–V5.5 đã có bản thử trong mã nguồn, chưa nạp vào Studio. Các mục sau ghi hiện trạng đầu kỳ và tiêu chí nghiệm thu. Giữ nguyên phạm vi gửi hiện tại.

## Ai quyết định việc gì?

**AI quyết định toàn bộ nội dung tư vấn.** AI đọc lời khách, tự hiểu nhu cầu, cân nhắc thông tin mâu thuẫn, nhớ điều quan trọng, chọn công cụ, chọn máy, tự kiểm giá và cấu hình, viết câu trả lời hoặc quyết định chờ. AI cũng quyết định khi nào cần Sale giúp một việc, tiếp quản cuộc chat hoặc dừng liên hệ theo yêu cầu khách.

**Ứng dụng cung cấp bằng chứng và thực thi đúng quyền.** Giữ nguyên lời khách sau khi bảo vệ dữ liệu riêng tư. Cung cấp nguồn, thời gian, trạng thái, quyền đọc và công cụ. Không phân loại trước bằng từ khóa, chấm điểm để quyết định gửi, thay SKU, ghép câu mẫu hay tự viết lại câu AI. Điểm QA V4.5 và kết quả WON dùng để xem lại chất lượng và chọn ví dụ học. Bỏ đề xuất dùng ngưỡng 60/75/90/95 để điều khiển từng lượt.

**Ví dụ xuyên suốt** · Khách xin ảnh thật, Sale nhận chụp, khách hỏi tiếp “Con đó RAM bao nhiêu?”. AI thấy đúng máy đang nói tới, việc chụp ảnh đã có người nhận và ảnh chưa gửi. AI có thể tra RAM rồi trả lời ngay. Việc chụp ảnh vẫn mở. Đây là tình huống kiểm thử, không tạo nhánh xử lý theo chữ “ảnh” hay “RAM”.

## Cấu hình và bằng chứng

Luồng chat trực tiếp qua 9Router và Cloud AI đã để model tự hiểu tin chữ và chọn công cụ khi cần. Sáu công cụ hiện có hỗ trợ tìm máy, tra chi tiết, tìm ảnh, đọc tri thức, đọc lịch sử và cập nhật trí nhớ. Với `inherit`, không có ngưỡng QA để tự gửi. Chế độ `pilot` riêng vẫn yêu cầu SKU còn hàng và cơ hội ở trạng thái `OPEN` hoặc `QUALIFIED`. Không cần đổi sang `pilot` hay bật toàn quyền AI Director để AI tư vấn tốt hơn.

| Kiểm tra | Kết quả ngày 14/12 | Ý nghĩa |
| --- | --- | --- |
| 9Router | `direct_9router`, chính `citilap-pool`, dự phòng `cx/gpt-5.6-sol`. Danh sách chia tải trống, giữ model theo hội thoại bật, chuyên gia tắt. | Giữ cấu hình để đo. Chưa có bằng chứng hai bí danh có hạn mức độc lập. |
| Mỗi lượt | 16 yêu cầu AI đồng thời mỗi tiến trình, gom tin 3 giây, lấy 8 tin gần nhất gồm cả tin mới, tối đa 4 vòng công cụ, 90 giây mỗi yêu cầu. | Lần thử một tin mới chỉ có 7 tin cũ. Hồ sơ và tin mới xuất hiện đúng một lần. Đã có công cụ đọc thêm lịch sử. |
| Kho và quyền | Google Sheets lưu đệm 300 giây, ngưỡng cũ 1.800 giây. Fanpage dùng `inherit`. Một hội thoại `AI_AUTO`, 9 nháp, 3 người thật xử lý. | Trạng thái lưu trong DB không chứng minh phiên thử còn chạy. `SEMI_AUTO` thuộc AI Director riêng. Giữ lịch Director và chăm sóc tự động tắt. |
| Nhật ký cũ 11–13/12 | 7/16 lượt soạn thành công, trung vị 27,55 giây và khoảng 19.994 token vào trong 7 lượt. Có 4 lần quá hạn, 3 lỗi kiểm giá, 1 lỗi HTTP, 1 lần chờ Sale. | Đây là kết quả xử lý, chưa xác nhận gửi. Mã lỗi kiểm giá chưa chứng minh model báo sai. |
| Thử mới trên DB riêng | Hai cuộc chat giả qua 9Router thật mất 12,30 và 15,78 giây, dùng 5.079 và 4.834 token vào. Lô 50 khách với AI và Meta mô phỏng mất 14,14 giây. | Chưa đo 50 khách với model thật. Khác bộ tình huống, thiếu số liệu cache, chưa thể tính phần trăm tiết kiệm. |

## V5.1 · Đã triển khai phần trí nhớ và ngữ cảnh

Đã lưu [30 tình huống giả lập nhiều lượt](../bridge/tests/test_inbox_v51.py) trước khi sửa, tách khỏi nguồn học. Đo đối chiếu dữ liệu vào với kho thử cố định và model mô phỏng. Bảng sau giữ các vấn đề trước khi sửa. Chưa có đánh giá của Sale về câu trả lời được dùng nguyên bản hoặc lý do sửa.

| Vấn đề trước V5.1 | Thay đổi trong V5.1 | Cách nghiệm thu |
| --- | --- | --- |
| [Chỉ dẫn và kỹ năng](../bridge/app/ai/chat_tools.py) · `sale_3` yêu cầu cuối mỗi tin đều mời xem ảnh/video, ghé showroom hoặc nhận COD. Chỉ mục bị cắt ở 420 ký tự, chỉ đủ 8/13 tên, thiếu Ultrabook và xử lý phản đối giá. | Mô tả phong cách và mục tiêu Sale. Cho AI tự chọn lúc mời. Đưa đủ mã và tên kỹ năng, đọc nội dung theo mã khi cần. | AI nhìn thấy đủ 13/13 tên và đọc được đúng tài liệu. Câu trả lời ngắn có thể kết thúc tự nhiên. |
| [Ngữ cảnh Inbox](../bridge/app/autosale/inbox_pro.py) · Thử với ghi chú Sale và [bàn giao Group](../bridge/app/hunting/journey.py) cho thấy cả hai đều vắng trong yêu cầu gửi model. | Tách “Chỉ dẫn cho AI” khỏi ghi chú riêng. Đưa vào đúng hội thoại đã liên kết phần bàn giao được phép, báo giá cũ có ngày, việc Sale đã nhận và trạng thái. Phân biệt lời khách, lời Sale, chỉ dẫn một lượt và sở thích lâu dài. | Gợi ý, nháp, tự trả lời đều hiểu cùng bối cảnh. Ghi chú riêng không đi ra ngoài. Khách đổi ngân sách trong Inbox không bị áp lại ngân sách cũ từ Group. |
| [Sửa trí nhớ](../bridge/app/autosale/advisor_memory.py) · Trong thử nghiệm, sửa một sở thích làm lịch sử AI đọc được giảm từ 8 tin xuống 0 và bật chờ tin mới. [Sửa hồ sơ tay](../bridge/app/brain/customer_profiles.py) đổi phiên bản hồ sơ nhưng giữ nguyên `context_version`. | Tách sửa khỏi đặt lại. Mỗi chỉ dẫn có nguồn, thời gian, phạm vi và hiệu lực. Khi Sale sửa dữ kiện dành cho AI, tăng phiên bản và hủy kết quả soạn cũ. AI tự cập nhật tóm tắt dựa trên lời khách, phân biệt xác nhận với suy đoán. | Sửa giữ được mạch chat, không tự phát lại tin. Đặt lại chặn mọi đường đọc dữ liệu trước mốc, kể cả tra sâu và tạo lại hồ sơ. Sửa trong lúc AI soạn khiến bản cũ mất hiệu lực. |
| [Gợi ý và nháp](../bridge/app/api/routes_ops.py) có thể ghi ngay vào hồ sơ. Lịch sử thiếu thời điểm và trạng thái gửi. | Gắn nguồn, ID tin, thời gian, trạng thái. Ghi riêng dữ kiện khách vừa cung cấp và hành động dự định. Chỉ ghi việc đã làm khi có bằng chứng tương ứng. | Nháp đã bỏ, gửi lỗi, đang chờ và `UNCERTAIN` không biến thành lời đã nói hoặc ảnh đã gửi. Mỗi tin mới xuất hiện một lần, kể cả cụm có hai tin giống nhau. |

**Hướng dẫn Sale đề xuất để so sánh với bản hiện tại**

> Tư vấn như Sale CitiLap đang theo sát khách. Ưu tiên điều khách đang muốn biết, dùng lại điều khách đã xác nhận và để ý điều vừa thay đổi. Giữ giọng tự nhiên, gọn, rõ. Em tự chọn khi nào nên hỏi thêm, mời xem máy, nhờ đồng nghiệp hoặc để khách có thời gian cân nhắc.

## V5.2 · Đã triển khai AI tự quyết định và tự kiểm chứng

**Ba lỗi tái hiện tại bước soạn** · Dùng model mô phỏng, máy A có RAM 8 GB, giá 10.500.000đ và máy B có RAM 16 GB, giá 11.800.000đ. Không gửi ra ngoài.

| Câu thử | Trước V5.2 | Kết quả [thử V5.2](../bridge/tests/test_inbox_v52.py) |
| --- | --- | --- |
| “Máy này chưa có kết quả đo, em chưa thể hứa pin 10 tiếng.” | Chặn vì chứa cụm “pin 10 tiếng”, dù AI đang từ chối cam kết. | AI tự phân biệt lời khách, phủ định và cam kết. Không chặn câu chỉ vì cụm từ. |
| “Model A RAM 16 GB, giá 10.500.000đ.” | Chấp nhận vì SKU và giá hợp lệ. | AI tra lại trường RAM của A và tự sửa. |
| “Model A giá 11.800.000đ. Model B giá 10.500.000đ.” | Chấp nhận khi khai báo cả hai SKU. | AI đối chiếu từng giá với đúng máy. Không gửi bản bị đảo giá. |

1. [AI](../bridge/app/ai/chat_tools.py) tự tra và đối chiếu từng nhận định, dẫn đoạn nguyên văn, SKU, trường và phiên bản [kho](../bridge/app/catalog/adapter.py). [Ứng dụng](../bridge/app/content/guardrail.py) đối chiếu số liệu với nguồn AI đã chỉ ra, gồm dự toán [trả góp](../bridge/app/autosale/copilot.py). Không suy SKU từ giá. Không dùng bộ duyệt bình luận thủ công cho chat. AI chịu trách nhiệm phân biệt phủ định, ngân sách, báo giá cũ và đề nghị bán. Kiểm tra tham chiếu không chứng minh được mọi ngữ nghĩa của lời văn.
2. Nếu lệch lúc soạn, [bộ soạn](../bridge/app/ai/client.py) trả lỗi cùng dữ liệu đang có cho AI tự sửa hoặc đổi quyết định một lần trong giới hạn cũ. Không bắt buộc gọi thêm model khi nguồn hợp lệ. Tin AI dẫn máy được đọc lại nguồn kho trước khi cấp quyền gửi, kể cả máy sắp về. Nếu thay đổi tại bước cuối thì dừng lượt, không gửi lại.
3. Một quyết định cho mỗi lượt gồm trả lời, chờ, giữ nháp, bàn giao hoặc dừng liên hệ. Chờ kết thúc lượt hợp lệ, không gửi hoặc đặt lịch. [Worker](../bridge/app/core/worker.py), [Chatwoot](../bridge/app/core/kpi.py), [Messenger cá nhân](../bridge/app/transport/playwright_facebook.py) và nháp tự động dùng [cùng cách thực thi](../bridge/app/autosale/inbox_pro.py). Yêu cầu Sale làm một việc là ghi chú riêng. Lỗi kỹ thuật không tự chuyển cuộc chat sang chờ Sale trong luồng 9Router và Cloud AI.
4. **Tích lũy kinh nghiệm** · AI cập nhật trí nhớ của đúng khách và có thể tự đề xuất kinh nghiệm chung trong cùng phản hồi. [Bộ nhớ Sale](../bridge/app/autosale/semantic_memory.py) lưu đề xuất theo hồ sơ Sale sau lượt chờ hoặc biên nhận thành công. Chỉ bài đã duyệt mới được tra cứu qua `search_knowledge`. Thu hồi xóa nội dung khỏi kho bài học và giữ khóa chống nạp lại nguyên mẫu. Chưa có thước đo cho thấy chất lượng đã tăng theo thời gian.

## Kết quả triển khai cục bộ

Xem [cách dùng](56-inbox-upgrade.md) và [số liệu thử](57-upgrade-verification.md). Đã có tra ví dụ theo mã, quyền đọc ảnh, học khi nhận biên nhận muộn, cache kỹ năng theo phiên bản tệp, phân vị hiệu năng và lệnh thử SHADOW. Chưa đánh giá mù với Sale, xác minh quota độc lập, thử tải model thật hoặc đối chiếu bản sao DB shop. Chưa mở rộng gửi.

## V5.3 · Đọc đúng tài liệu, xem được ảnh, học đúng ý Sale

- **Tri thức** · Có 108 ví dụ duyệt, 78 dùng được cho `sale_3` gồm 77 chung và 1 riêng. Chưa có ví dụ mang nguồn `owner_inbox_confirmed`. [Tìm ví dụ](../bridge/app/autosale/semantic_memory.py) đang so độ trùng từ, tra kho yêu cầu khớp mọi từ truy vấn. Cho AI đọc theo mã, xem nguồn, hiệu lực, trang tiếp và tự đổi truy vấn. Phân biệt lỗi đọc nguồn với kết quả rỗng. Chỉ bổ sung tìm kiếm theo nghĩa nếu bộ thử cho thấy thiếu kết quả khi khách diễn đạt khác.
- **Ảnh** · Thư viện có 8 tệp, chưa tệp nào gắn SKU. Số này chưa tính ảnh trên Sheets. Đối chiếu ảnh thật với đúng máy, phân biệt ảnh minh họa và quyền đính kèm. Phiên thử hiện hạn chế tệp nội bộ. [Meta](../bridge/app/connectors/meta_graph.py) đang bỏ qua kích hoạt AI khi có tệp kèm cả lời nhắn. Chuyển cho AI phần chữ và ảnh được phép đọc hoặc trạng thái chưa đọc được. Kiểm tra cả webhook và đồng bộ bù, giữ chống trùng và giới hạn tin mới.
- **Học từ Sale** · V5.2 đã gắn tin khách trước khi gửi và bỏ học khi thiếu xác nhận. Tiếp tục gắn cặp ID cho tác vụ xếp hàng có biên nhận đến sau, bổ sung lý do Sale sửa nếu được phép. Đo trên tình huống mới cùng vấn đề, không yêu cầu lặp nguyên văn.

## V5.4 · Tăng tốc sau khi đo

Giữ phần chung ổn định theo Sale và phiên bản tri thức. Mỗi lượt chỉ mang hồ sơ do AI cập nhật, chỉ dẫn còn hiệu lực, sự kiện liên quan, tin gần và tin mới. AI tự tra lịch sử sâu. Không dùng chung trí nhớ riêng giữa khách. Một model có thể phục vụ nhiều hội thoại. Việc giữ bí danh theo hội thoại không tự lưu ký ức hay bảo đảm được giảm token.

| Chỉ số đối chiếu trên cùng bộ thử | Tiêu chí đề xuất trước khi mở rộng |
| --- | --- |
| Đúng ý Sale | Sale đánh giá ẩn tên phiên bản. Báo số câu dùng nguyên bản trên tổng câu cần trả lời, số lần hỏi lại điều đã rõ, bỏ sót chỉ dẫn, chờ hoặc bàn giao sai. So với bản đầu, ưu tiên tăng tỷ lệ dùng ngay và giảm can thiệp. |
| Chính xác và quyền gửi | Không có ca sai máy, giá, cấu hình, nhầm khách, lộ ghi chú, gửi trùng, gửi sau dừng hoặc lấn quyền Sale trong bộ thử. Chấm cả ca cần im lặng, tránh tăng tỷ lệ bằng cách bỏ qua ca khó. |
| Tốc độ và quota | Đo từ nhận tin đến quyết định và đến biên nhận, tách thời gian gom tin, xếp hàng, model và tra cứu. Báo P50/P95, số vòng, token vào/ra, cache nếu có, lỗi 429/503 và timeout. So riêng lượt có và không gọi công cụ. |

Thử lại [tải đồng thời](../bridge/tests/test_token_optimized_parallel_architecture.py) trên [PostgreSQL riêng](../bridge/tests/test_postgres_concurrency.py). Tăng dần 1, 5, 10 rồi 50 hội thoại giả ở chế độ chỉ soạn theo hạn mức. So model chính với danh sách chia tải, giữ cùng dữ liệu và mức song song. Chỉ mở thêm năng lực khi xác minh hạn mức độc lập và P95 tốt hơn với chất lượng tương đương. Chưa có cơ sở mua 50 tài khoản.

## V5.5 · Mở rộng từng bước

1. Thử ngoại tuyến rồi chạy nháp trên dữ liệu được phép. Chỉ thử gửi thật trong phạm vi đã được phép, đúng tài khoản, ID hội thoại và tin mới. Không phát lại tin cũ. Khi cần dừng, chuyển về `AI_DRAFT` hoặc dùng `STOP_ALL` khi khẩn cấp.
2. Chạy [hành trình từ Group đến WON/LOST](../bridge/tests/test_hunting_journey.py) với dữ liệu thử, gồm đổi Sale, đổi ngân sách, kho đổi và người thật tiếp quản. PostgreSQL shop ghi Alembic `0009`, mã tới `0016`. Đối chiếu schema, diễn tập sao lưu và khôi phục trên bản sao trước khi di trú shop.
3. Chuyển dần phần chọn máy, nhận định khách và soạn lời trong [báo hàng](../bridge/app/autosale/stock_watch.py), [chăm sóc](../bridge/app/autosale/followups.py), [Săn khách](../bridge/app/transport/__init__.py) sang AI. Thử bằng nháp hoặc `SHADOW`. Quyền trả lời Inbox không cấp quyền chủ động liên hệ, đăng Group hay tự chạy thêm tài khoản.

Mọi lần gửi vẫn kiểm tra [quyền tài khoản và hội thoại](../bridge/app/autosale/inbox_control.py), yêu cầu ngừng liên hệ, `HUMAN_ACTIVE`, `STOP_ALL`, trạng thái `ACTIVE`, `stop_flag`, phiên bản ngữ cảnh, đúng đích, nguồn kho và [khóa tài khoản](../bridge/app/core/engine.py) còn hiệu lực. Không gửi lại tác vụ `UNCERTAIN` khi chưa đối soát. Mọi chỉ số trên phục vụ đánh giá phiên bản, không điều khiển lời tư vấn lúc chạy.
