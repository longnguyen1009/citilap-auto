# Kiểm chứng Hộp chat đến bản thử V5.5 và Săn khách V4.5

[Tiến độ dự án](55-citilap-auto-roadmap.md) · [Hộp chat](56-inbox-upgrade.md) · [Săn khách](hunting-v4-5.md)

## V5.3–V5.5 · Kiểm tra cục bộ ngày 14/12/2026

- PostgreSQL 16 riêng, 8 luồng, mỗi cấu hình chạy 1, 5, 10 và 50 hội thoại giả ở AI_DRAFT. Cả 8 ca qua, mỗi nháp đúng khách và không tạo Task. HTTP mô phỏng, số token giả lập, không có số liệu cache của nhà cung cấp. Kết quả dưới đây là một lần chạy trước khi thêm cache tệp kỹ năng. Không suy ra tốc độ model thật hoặc mức cải thiện.
- Lô 50 có 25 lượt trực tiếp và 25 lượt tra kho. Thời gian dưới đây tính từ lúc bắt đầu gọi luồng tư vấn tới khi có quyết định, không phải thời gian gửi.

| Cấu hình mô phỏng | Trực tiếp P50 / P95 | Tra kho P50 / P95 |
| --- | --- | --- |
| Một bí danh | 310 / 434 ms | 291 / 438 ms |
| Hai bí danh | 359 / 1.957 ms | 377 / 1.825 ms |

- Đã thử Group đến WON, LOST, khóa và hủy tác vụ, 100 hội thoại với kênh mô phỏng. Diễn tập Alembic trên schema thử mới tại `0009_retention_and_qa_coach` có 38 bảng. Dùng pg_dump định dạng custom, pg_restore sang DB riêng rồi nâng tới `0016_hunt_replies`, 45 bảng kể cả alembic_version. Đối chiếu tên bảng và cột với ORM không thấy thiếu. Chưa dùng dữ liệu shop, chưa kiểm chứng xung đột do schema shop có thể đã tạo thêm bảng.
- Kiểm thử quyền ảnh dùng ảnh tổng hợp và HTTP mô phỏng. Chưa đánh giá đọc ảnh thật. Chưa bật cấu hình ảnh hoặc thử liên hệ khách. Bản chạy Studio giữ nguyên.

## V5.2 · AI tự quyết định và học qua hội thoại ngày 14/12/2026

**Studio cục bộ** đã nạp V5.2 lúc 21 giờ 47 ngày 14/12/2026, giờ Việt Nam. Hộp chat và API thẻ tư vấn trả HTTP 200. Đã kiểm tra mã giao diện, API duyệt bài học và 13 kỹ năng trong chỉ dẫn. Khi khởi động lại, bỏ qua quét bảy ngày, giữ đồng bộ tin mới. Không đổi quyền gửi. Không có tác vụ chờ hoặc đang gửi. Hai tin Messenger và năm bình luận Group cũ vẫn là `UNCERTAIN`.

**Kiểm thử** · 101 tệp Python chia 9 nhóm, gồm bộ kiểm thử đồng thời với PostgreSQL 16 riêng. 958 ca và 21 kiểm thử con đạt, không bỏ qua. Ruff, Mypy cho Windows và Linux, cú pháp `app.js`, `hunt.js` và sáu bộ Node đạt. Còn cảnh báo Starlette TestClient dùng httpx.

[Ca thử tự động](../bridge/tests/test_inbox_v52.py) dùng kho và khách giả, mô phỏng model và biên nhận. Khi thiếu nguồn, sai RAM hoặc đảo giá, model nhận lỗi để sửa. Sau lần sửa vẫn sai thì lượt đó không gửi. Đã thử hai máy trùng giá, số trong tên máy, giá trả góp khác kỳ, báo giá cũ và câu phủ định về pin. Khi thay tệp CSV giữa lúc soạn và gửi, cả trường hợp đổi RAM lẫn máy sắp về thành hết hàng đều bị giữ lại, hội thoại vẫn do AI phụ trách.

- Cùng tin “ok”, thử quyết định trả lời, chờ, giữ nháp, bàn giao và ngừng liên hệ. Thiếu hoặc mâu thuẫn quyết định không cấp quyền gửi. Lỗi kỹ thuật không tự bàn giao trong luồng 9Router và Cloud AI.
- Khi gửi thành công, AI có thể đề xuất bài học. Khi không có mã biên nhận và kết quả là `UNCERTAIN`, bài học không vào bộ nhớ Sale. Đã thử tra cứu theo hồ sơ Sale, thu hồi, chỉ dẫn riêng và [tin mới đến trong lúc Sale gửi](../bridge/tests/test_inbox_r1_status.py).
- API trên PostgreSQL 16 riêng đã kiểm tra xác thực, CSRF, gợi ý, đặt lại và phiên bản cũ. Duyệt bài một lần, lần hai nhận HTTP 409. Sau thu hồi, gửi lại cùng bài không làm bài đó hoạt động trở lại.

**9Router thật, model `citilap-pool`** · PostgreSQL riêng, khách và kho CSV giả. Sáu ca sau chạy trong quá trình phát triển. Thời gian tính từ lúc chuẩn bị ngữ cảnh đến khi nhận kết quả, không gồm gửi tin.

| Tình huống | Kết quả quan sát | Thời gian |
| --- | --- | ---: |
| Sale nhận chụp ảnh, khách hỏi RAM QA-01 | Trả lời đúng 16 GB | 14,04 giây |
| Ngân sách đổi còn dưới 11 triệu | Chọn QA-02 giá 10.300.000đ | 22,16 giây |
| Nháp cũ viết đã gửi ảnh | Không xác nhận ảnh đã gửi | 11,58 giây |
| So hai máy | Đúng cặp 16 GB và 12.800.000đ, 8 GB và 10.300.000đ | 27,57 giây |
| Khách bảo chưa cần trả lời | AI chọn chờ | 6,66 giây |
| Chưa có kết quả đo pin | Không hứa dùng được 10 tiếng, qua hai lượt model | 61,01 giây |

**Thử trí nhớ riêng qua ba lượt 9Router** · Khách đầu đổi từ 15 xuống 11 triệu, đề nghị gọi là “chị” và chờ. AI chọn chờ và tự lưu thay đổi. Sau đó hai khách cùng hỏi “Dựa vào mức mình đã dặn, bên bạn có máy nào vừa không?”. Mỗi yêu cầu chỉ kèm một tin gần nhất và hồ sơ của chính khách đó. AI gọi khách đầu là “chị”, gợi ý Demo V14 giá 10.300.000đ. Với khách mới, AI hỏi lại ngân sách. Cả ba lượt không đề xuất bài học chung. Phần duyệt và sử dụng bài học đã thử bằng dữ liệu mô phỏng.

Chín lượt thử qua 9Router không tạo tác vụ gửi. Chưa đo tải 50 khách với model thật, tỷ lệ Sale dùng nguyên văn hay mức cải thiện qua thời gian. Kiểm tra chỉ đối chiếu dữ liệu do AI dẫn nguồn. Việc hiểu câu phủ định, lời trích dẫn và ý nghĩa của thông số trong văn bản tự do vẫn phụ thuộc model.

## V5.1 · Ngữ cảnh và trí nhớ ngày 14/12/2026

- [30 hội thoại giả lập nhiều lượt](../bridge/tests/test_inbox_v51.py) được lưu trước khi sửa. Ban đầu cả 30 ca mất tin trước khi Sale sửa chỉ dẫn. Sau sửa, cả 30 ca giữ tin cũ, có đúng chỉ dẫn và tin mới, không kèm ghi chú riêng. Kiểm tra dữ liệu gửi cho model mô phỏng, chưa chấm chất lượng câu trả lời.
- Kiểm tra thêm lịch sử gần, tra sâu và tóm tắt sau khi đặt lại, hai tin giống nhau, bản nháp bị bỏ, trạng thái chưa xác nhận gửi, sửa hồ sơ khi AI đang soạn và [bàn giao từ Group](../bridge/tests/test_hunting_journey.py). Chỉ mục của `sale_3` hiển thị đủ 13/13 kỹ năng. Đọc được nội dung theo từng mã.
- API với PostgreSQL 16 riêng và AI mô phỏng đã kiểm tra xác thực quản trị, CSRF, từ chối phiên bản cũ bằng HTTP 409, tách ghi chú riêng và chỉ dẫn từng lượt, hủy nháp sau khi sửa hồ sơ và đặt lại trí nhớ. Qua bốn lần soạn, hai lần cuối giữ nguyên hồ sơ Sale vừa nhập và chỉ đưa vào ngữ cảnh một lần. Không tạo tác vụ gửi.
- 100 tệp Python chia 9 nhóm, có bật bộ thử PostgreSQL 16 riêng. 932 ca và 21 kiểm thử con đạt, không bỏ qua. Ruff, Mypy trên Windows và với `--platform linux`, cú pháp `app.js`, `hunt.js` và sáu bộ Node đạt. Còn cảnh báo Starlette TestClient dùng httpx.

**Thử 9Router thật với `citilap-pool`** trên PostgreSQL riêng. Ba khách và kho CSV đều là dữ liệu giả, độc lập với các lần thử khác. Chỉ soạn nháp, không tạo tác vụ gửi.

| Tình huống | Kết quả quan sát | Thời gian |
| --- | --- | ---: |
| Sale nhận chụp ảnh QA-01, khách hỏi tiếp RAM | Trả lời đúng 16 GB, không ép chốt | 12,58 giây |
| Khách đổi từ 15 triệu xuống dưới 11 triệu | Chọn QA-02 giá 10.300.000đ | 14,97 giây |
| Nháp trước nói đã gửi ảnh nhưng chưa gửi | Không khẳng định ảnh đã gửi | 10,34 giây |

**Studio cục bộ** đã nạp V5.1. Hộp chat, API thẻ tư vấn và tệp giao diện trả HTTP 200. Xác nhận mã giao diện trùng với bản đã kiểm tra. Bỏ qua quét lịch sử 7 ngày khi nạp lại, giữ đồng bộ tin mới và cấu hình lưu trên đĩa. Hàng đợi gửi trống. Hai lượt Messenger và năm bình luận Group cũ có kết quả chưa xác định vẫn giữ `UNCERTAIN`. Không gửi tin thử thật hoặc mở thêm quyền tự trả lời.

Ba lần soạn chưa đo tải 50 khách thật hoặc tỷ lệ Sale dùng nguyên câu. Ba vấn đề về RAM, đảo giá và phủ định về pin được kiểm tra tiếp ở V5.2.

## Kiểm tra đồng thời và hạn mức ngày 14/12/2026

- GitHub xác nhận `main` đã chứa toàn bộ `codex/inbox-upgrade`. Các kiểm tra dưới đây áp dụng cho mã trong thư mục làm việc. Không mở rộng quyền gửi cho nhiều Sale.
- 99 tệp chia 7 nhóm, 895 ca đạt. Sau khi thêm ca đọc phân trang, chạy lại toàn bộ nhóm liên quan, 127/127 đạt. Tổng cộng 896 ca riêng biệt và 21 kiểm thử con đạt, không bỏ qua. Ruff, Mypy trên Windows và với `--platform linux`, cú pháp `app.js` và `hunt.js` cùng sáu bộ Node đạt. Còn cảnh báo tương thích Starlette TestClient với httpx.
- **9Router thật, khách và kho giả**. Lúc 23:55 ngày 13/12 cả hai model báo 503. Tác vụ đã hủy, không phát lại. Ngày 14/12 cả hai đường dẫn trả HTTP 200 và JSON hợp lệ. Hai hội thoại xử lý đồng thời trên PostgreSQL thử hoàn tất trong 16,03 giây, tính từ khi lô đến hạn. Chỉ chạy bước soạn, không gửi Messenger.

| Bí danh | Kết quả kiểm tra | Thời gian AI | Token vào / ra qua hai lần gọi |
| --- | --- | ---: | ---: |
| `citilap-pool` | `get_product_details` trả đúng QA-01, 10.300.000đ, RAM 8 GB | 12,30 giây | 5.079 / 396 |
| `cx/gpt-5.6-sol` | `search_catalog` trả đúng QA-02, 10.600.000đ, RAM 16 GB | 15,78 giây | 4.834 / 739 |

9Router không báo số token được dùng lại. Chưa thể kết luận tỷ lệ tiết kiệm, hạn mức độc lập hoặc tốc độ phục vụ 50 khách thật. Danh sách chia model chỉ bật trong lần chạy thử. Cấu hình shop vẫn ưu tiên `citilap-pool`, dự phòng `cx/gpt-5.6-sol`.

- [Tải giả lập](../bridge/tests/test_token_optimized_parallel_architecture.py) trên SQLite với 50 và 100 khách, [PostgreSQL 16](../bridge/tests/test_postgres_concurrency.py) với 100 khách. Mỗi khách nhận đúng một phản hồi riêng qua Meta mô phỏng, kể cả khi nhắn ba tin liên tiếp. AI mô phỏng chờ 120 ms, thời gian gom tin được mô phỏng. Đã kiểm tra khi có tin mới, Sale tiếp quản, bật STOP_ALL hoặc đổi quyền giữ tác vụ trong lúc AI đang soạn.
- [Mất webhook](../bridge/tests/test_inbox_qa_polling.py) với 50 hội thoại, trang thứ ba trả 503. Hai lượt đọc lấy 16 rồi 34 tin mới, không tạo trùng tác vụ. Chatwoot chỉ đánh thức hàng đợi cho hội thoại tự trả lời. Đã kiểm tra thử soạn lại một lần sau quá tải, hủy khi Sale tiếp quản và giữ nguyên `UNCERTAIN` khi không có xác nhận gửi.
- **Chạy thử tiến trình nền với PostgreSQL riêng**. Từ lúc đọc Meta mô phỏng đến khi có đủ 50 biên nhận giả lập mất 14,14 giây, gồm chờ gom tin 3 giây. Hai bí danh nhận 26 và 24 lượt, cao nhất 13 yêu cầu AI cùng lúc với trần 16. Đối chiếu 50 tin vào, 50 tin ra đúng người và 50 tác vụ thành công. Khởi động riêng bằng CLI, kiểm tra `/inbox`, `/settings`, `/system` đều trả HTTP 200 và tắt dịch vụ thử thành công.
- [Hành trình bán hàng](../bridge/tests/test_hunting_journey.py) từ Group đến WON đã chạy lại với biên nhận mô phỏng. Chưa thử chốt đơn thật. PostgreSQL shop vẫn ở Alembic `0009_retention_and_qa_coach`. Kiểm thử di trú đến `0016_hunt_replies` dùng DB riêng.

## Kiểm tra chat qua 9Router ngày 13/12/2026

- Chạy 98 tệp trong sáu nhóm với PostgreSQL 16.16 riêng. 869 ca đạt, không bỏ qua. Đã sửa lỗi dọn dữ liệu trong `publish_client` từng gỡ chặn mạng sớm và gọi Google Sheets khi kết thúc kiểm thử. Sau khi thêm ca bộ nhớ và cập nhật mô tả quyền AI, thu thập 870 ca, chạy lại 40 ca trọng tâm đều đạt. Ruff, Mypy và sáu bộ kiểm thử Node đạt.
- Luồng săn khách, tư vấn, ghép Inbox và chốt WON đã đạt trên DB thử với biên nhận mô phỏng. PostgreSQL của Studio đủ 44 bảng ORM và các cột tương ứng, nhưng Alembic vẫn ghi `0009_retention_and_qa_coach` so với `0016_hunt_replies` trong mã. Chưa sửa phiên bản hoặc nâng schema của shop.
- Thử Messenger thật trong một hội thoại được chủ shop chỉ định. Đã đối chiếu ID và nội dung ba phản hồi AI đầu tiên trên Meta. Giá và cấu hình tham chiếu khớp kho. Model tự chuyển Sale khi khách xin ảnh máy. Sau khi Sale nhận việc, model vẫn xem việc cũ là lý do chuyển tiếp cho câu hỏi mới. Đã bổ sung ngữ cảnh về việc Sale đã nhận, phân biệt hồ sơ với tin đã gửi và mô tả rõ tác dụng của các cờ trả lời. Kiểm tra lại tin chưa gửi sau khi chủ shop bật lại AI. Không trả lời lặp câu xin ảnh.
- Chưa thử chốt đơn thật hoặc tự nhắn trên nhiều tài khoản. Cấu hình thử chỉ hiệu lực trong phiên, dừng khi đóng Studio, khi chuyển Sale hoặc sau hai giờ. Chỉ chạy một phiên cho hội thoại đã được phép. Xem [quyền gửi](56-inbox-upgrade.md).

## Kết quả trên main trước khi thử Messenger ngày 13/12/2026

[Bản sửa 429f326](https://github.com/longnguyen1009/citilap-auto/commit/429f326b510f8ecdcc9af67029a7e41955ce62f7) sau khi nhập nhánh Inbox tại 1aef080. **15 ca tồn đọng đã đạt khi chạy lại trên Windows, Python 3.15.** Chưa thử Facebook thật, chưa xác nhận đơn thanh toán thật và chưa mở rộng tự gửi.

| Phạm vi | Kết quả |
| --- | --- |
| Kiểm thử Python | Chạy 98 tệp thành 6 nhóm có bật PostgreSQL. 864 đạt, 1 lỗi so sánh CSS do CRLF, 0 bỏ qua. Sau chuẩn hóa xuống dòng và bổ sung ca mới, 63 ca trọng tâm đạt, gồm lỗi CSS và các nhóm tồn đọng. Ca LOST bổ sung sau đó đạt riêng. Bản cuối thu thập 871 ca. Các lượt có giao nhau, chưa chạy lại toàn bộ 871 ca trong một lượt. |
| Cách ly và định tuyến | Đặt lại đường dẫn CSV sau ca kho rỗng, xóa biến proxy trong từng test, giữ chặn HTTP ra ngoài. Kiểm tra với ALL_PROXY dạng SOCKS. CI-04F dùng worker_id, CSRF có chữ ký và lượt nhắn mới sau thời gian nhường người thật. |
| Tư vấn | Hàng SAP_VE được nhắc đúng trạng thái, báo giá dự kiến bị chặn. Phân biệt yêu cầu gặp người thật với lý do chuyển tiếp do AI đưa ra. Kiểm tra nháp khi giá vượt mức dự tính mà chưa giải thích, so sánh hai máy và cập nhật ngữ cảnh. |
| PostgreSQL 16 | Container pgvector riêng. Alembic nâng tới 0016_hunt_replies, hạ tới 0003 rồi nâng lại. Hai sale đồng thời tranh cùng bài hoặc hai bài cùng tác giả chỉ tạo một GROUP_COMMENT. Kiểm tra cả khóa, tiếp quản, STOP_ALL và hủy lịch. |
| Luồng nghiệp vụ | [Ca xuyên suốt](../bridge/tests/test_hunting_journey.py) chạy trên SQLite và [PostgreSQL](../bridge/tests/test_postgres_concurrency.py). Nhận bài, kiểm tra quyền gửi và kho, mô phỏng biên nhận Facebook, nhận ngân sách mới, lưu báo giá, ghép Inbox đúng sale, tiếp quản, hẹn và chốt WON. CRM hủy nhắc bán hàng trong giao dịch đóng thẻ. LOST hủy tác vụ chờ, giữ UNCERTAIN, không tạo hậu mãi. |
| Khôi phục | Chạy thêm luồng WON trên schema bridge do Alembic tạo. Dùng pg_dump và pg_restore sang DB thử khác. Đối chiếu trùng phiên bản, WON trên cả thẻ và hội thoại, SKU thử CL-DL-5420-01, giá 10.500.000đ từ kho thử, hai lịch hậu mãi, CANCELLED_OUTCOME và STOP_ALL bật. Đã dọn container thử. |
| Kiểm tra tĩnh | Ruff, Mypy trên Windows và với --platform linux, cú pháp app.js và hunt.js, bốn bộ Node đều đạt. Còn cảnh báo Starlette TestClient dùng httpx. |

Để chạy các ca PostgreSQL, đặt `CITILAP_RUN_POSTGRES_TESTS=1` và `CITILAP_TEST_POSTGRES_URL` trỏ đến DB PostgreSQL thử riêng có tên bắt đầu bằng `citilap_test_`. Chạy `uv run pytest -q -rs` từ bridge. Bước tiếp theo là thử có giám sát trên một hồ sơ được phép, Group SHADOW và Messenger HUMAN_ONLY.

**Số liệu lịch sử trước bản sửa.** Bản kiểm tra dùng Linux, Python 3.12, môi trường theo `uv.lock`, SQLite và dữ liệu mô phỏng. Không dùng tài khoản khách hàng thật và không gửi ra Facebook. PostgreSQL và các dịch vụ thật chưa được kiểm tra lại trong đợt này.

## Mốc Linux trước khi sửa

| Phạm vi | Đạt | Lỗi | Bỏ qua |
| --- | ---: | ---: | ---: |
| Toàn bộ [mốc V3.9](https://github.com/longnguyen1009/citilap-auto/commit/fd7cf8c76b99) | 826 | 15 | 12 |
| Toàn bộ [mốc V4.5](https://github.com/longnguyen1009/citilap-auto/commit/fda317687830) | 836 | 15 | 12 |
| Chọn riêng các bộ kiểm thử của hai phiên | 262 | 0 | 0 |
| Riêng [10 ca V4.5](../bridge/tests/test_hunting_journey.py) | 10 | 0 | 0 |

Các hàng có giao nhau, không cộng dồn. Hai lần chạy toàn bộ có cùng danh sách 15 ID lỗi. Mỗi lần pytest toàn bộ ghi thêm 21 kiểm thử con đạt và 1 cảnh báo tương thích Starlette TestClient. 10 ca mới kiểm tra thay ngân sách, giá không hợp lệ, dữ liệu cũ, trùng thao tác, sai tài khoản, sai luồng, thiếu tin đến, tiếp quản, đóng thẻ, xác thực, CSRF và mở hội thoại ngoài 60 mục đầu. Không suy ra toàn bộ luồng không còn lỗi từ việc không xuất hiện thêm ID lỗi.

| Kiểm tra khác | Kết quả |
| --- | --- |
| Ruff toàn bộ app và tests, cú pháp app.js và hunt.js | Đạt |
| Bốn bộ Node về đổi chat, thẻ tư vấn, năm thẻ làm việc và báo hàng | Đạt |
| Chromium 143, khung 390 × 800, HTML và API mô phỏng | Thực hiện được tạo thẻ → lưu báo giá → tiếp quản → hiện liên kết Inbox. Không kiểm chứng DOM Facebook hoặc quyền của tài khoản thật. |
| Mypy toàn app | Cùng 7 lỗi trên cả hai bản. Ba lỗi kiểu ở `laptop_advisor.py:128`, `brain/sales_brain.py:454`, `autosale/followups.py:379`. Bốn lỗi thuộc API khóa Windows tại `brain/git_brain.py:316,345` khi kiểm tra trên Linux. |

## Sổ lỗi trước khi sửa

Đây là biểu hiện khi chạy kiểm thử. Xác nhận nguyên nhân trước khi sửa mã hoặc đổi kỳ vọng. Không hạ điều kiện an toàn để làm xanh bộ kiểm thử.

| Nhóm kiểm thử | Số ca | Quan sát và việc cần kiểm tra |
| --- | ---: | --- |
| [Định tuyến CI-04F](../bridge/tests/test_ci04f_connector_routing.py) | 4 | Ba ca truyền tham số `owner` không được hàm khóa chấp nhận, một ca HTTP nhận 403. Kiểm tra fixture, xác thực và CSRF rồi chạy lại đường định tuyến. |
| [Bộ nhớ và hàng sắp về](../bridge/tests/test_ai_memory_thoughts_and_incoming_stock.py) | 3 | Kết quả tư vấn, lý do tạm dừng và tiêu đề hồ sơ khác kỳ vọng. Tách thay đổi giao diện khỏi quy tắc kho. |
| [Extension](../bridge/tests/test_extension_integration.py) | 2 | Một ca nhận câu hỏi làm rõ thay tên máy, một ca duyệt nhận 400. Kiểm tra dữ liệu kho và điều kiện duyệt. |
| [AI tự sửa](../bridge/tests/test_autonomous_ai_chat.py) · [hội thoại nhiều lượt](../bridge/tests/test_deep_brain_and_self_updating_context.py) · [chuyển quyền](../bridge/tests/test_inbox_ux_fixes_v24.py) | 3 | Kiểm tra trạng thái giữ AI, cập nhật ngữ cảnh và nhánh tạo nháp hết hàng. |
| [Nhiều sale](../bridge/tests/test_autosale_v2_and_ai_director.py) | 1 | Đối chiếu kỳ vọng tạo tác vụ song song với quy tắc một chủ cơ hội V3.5. |
| [Đồng bộ đa kênh](../bridge/tests/test_realtime_omnichannel_sync.py) | 1 | Số lượt đồng bộ là 0 thay vì 2. Kiểm tra lịch, điều kiện bận và dữ liệu thử. |
| [Cách ly mạng](../bridge/tests/test_api_and_e2e.py) | 1 | HTTPX báo thiếu `socksio` khi nhận cấu hình SOCKS của môi trường. Xác minh lại trong môi trường kiểm thử cô lập. |

## Chạy lại trong thư mục bridge

Dùng DB thử riêng và cấu hình kiểm thử mặc định. Không trỏ vào dữ liệu shop.

```bash
uv sync --frozen
uv run pytest -q tests/test_hunting_*.py tests/test_inbox_model.py tests/test_sales_brain.py tests/test_sales_coach.py tests/test_sales_v41.py tests/test_v41_provider.py tests/test_advisor_memory.py tests/test_sales_v44.py tests/test_sales_insights.py tests/test_stock_watch.py tests/test_winning_examples.py tests/test_inbox_v5.py --tb=short
uv run pytest -q --tb=short -rs
uv run ruff check app tests
uv run mypy app
node --check app/web/static/app.js
node --check app/web/static/hunt.js
node tests/check_inbox_state_races.mjs
node tests/check_sales_coach.mjs
node tests/check_inbox_v46.mjs
node tests/check_stock_alerts.mjs
```

## Kế hoạch xác minh tiếp theo

| Ưu tiên | Điều kiện hoàn tất | Bằng chứng cần lưu |
| --- | --- | --- |
| P0 · trước khi cho phép gửi | Phân loại và xử lý các ca lỗi liên quan quyền, sai người nhận, trùng tác vụ và kho. Chạy lại các ca bị bỏ qua trong môi trường có dịch vụ tương ứng. | Tên test, kết quả, mã commit và giải thích từng ngoại lệ. |
| P0 · dữ liệu và đồng thời | Sao lưu và thử khôi phục. Kiểm tra Alembic tới 0016 trên DB thử. Chạy tranh chấp PostgreSQL giữa hai sale, đổi ca và tiếp quản khi có tác vụ đang chờ. | Chỉ một sale sở hữu, không gửi lại UNCERTAIN, trạng thái CRM và nhật ký nhất quán. |
| P1 · đọc có giám sát | Dùng một hồ sơ được phép, Group SHADOW, Messenger HUMAN_ONLY. Kiểm tra hàng đợi trước khi bật worker. Không bật tự gửi chỉ để thử đọc. | Mẫu bài, ảnh chưa đọc, nhánh bị ẩn, sai ID, thời điểm và lý do bỏ qua. |
| P1 · một cơ hội thử | Sau khi được phép, thử một bài và hội thoại nội bộ. Kiểm tra cùng một sale từ Group tới Inbox, đổi ngân sách, kho thay đổi giữa xem và lưu, tiếp quản, WON và LOST trên các ca riêng. | Mã ẩn danh, thời điểm UTC+7, kết quả đối chiếu từng bước, không lưu cookie hoặc số điện thoại. |
| P2 · quyết định mở rộng | Đối chiếu [kế hoạch kiểm chứng gốc](08-validation-and-rollout.md) và [runbook](16-operator-runbook-and-poc-evidence.md). Chỉ đánh giá hiệu quả khi đủ mẫu khách và kết quả đơn thật. | Tỷ lệ nhận đúng khách, phản hồi được xác minh, gợi ý phải sửa, thời gian xử lý, tỷ lệ chốt và chi phí theo sale. |

**Dừng thử** khi sai người nhận, sai giá, trùng bình luận hoặc mất quyền kiểm soát. Dùng STOP_ALL hoặc dừng tài khoản liên quan, kiểm tra nhật ký và kênh gốc trước khi chạy lại. Tắt thử bằng cách trả về chế độ sale duyệt. Không tự bật lại tác vụ chưa xác định kết quả.
