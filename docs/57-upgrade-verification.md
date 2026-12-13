# Kiểm chứng Hộp chat V5.0 và Săn khách V4.5

[Tiến độ dự án](55-citilap-auto-roadmap.md) · [Hộp chat](56-inbox-upgrade.md) · [Săn khách](hunting-v4-5.md)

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
