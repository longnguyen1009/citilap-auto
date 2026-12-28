# 79 — P2 Khách hàng và đơn trên Desk Host và Desk Sale

Phạm vi theo docs/77. Dùng lại Customer 360, ghi chú nội bộ, CatalogAdapter và đơn cục bộ của Bridge.

## Luồng thao tác

- Mở Khách hàng để xem lịch sử chỉ đọc. Hội thoại hiện tại phải khớp ID, tài khoản và loại kênh. Các hội thoại đã liên kết và được Bridge cho phép nằm trong nhóm thu gọn. Không ghép theo tên. Phân biệt mã đơn, cơ hội và đơn đã chốt. Xem được quá năm mục bằng cuộn. Mã đơn trên hội thoại không có ngày đặt đáng tin cậy nên không gán ngày tạo chat cho đơn.
- Bridge che số điện thoại theo quyền, kể cả trong tên tài khoản và SKU của cơ hội. Loại cơ hội hoặc đơn nháp sai tài khoản. Giữ ghi chú nội bộ riêng với ô trả lời.
- Mở Đơn nháp tại Khách hàng hoặc Kho máy. Chọn SKU đã tải còn hàng, giá dương, có phiên bản. Kiểm tra cọc nguyên đồng từ 0 đến tổng đơn, để trống là 0. Bridge kiểm tra lại kho, quyền và phiên bản. Phải mở lại đơn đã thay đổi trước khi sửa. Không gửi lại ghi chú và địa chỉ không đổi khi sửa để tránh ghi đè bằng dữ liệu che.
- Chuyển hội thoại xóa biểu mẫu đơn chưa lưu, gồm địa chỉ, ghi chú đơn và cọc. Nháp chat và ghi chú nội bộ vẫn riêng theo hội thoại. Đơn đã lưu nằm tại Bridge. Chỉ áp dụng cho hội thoại Bridge, không tạo đơn từ chat Zalo native chưa liên kết.
- Khóa tạo gắn với biểu mẫu trong bộ nhớ, người dùng, tài khoản và hội thoại. Bridge dùng khóa chính hiện có. Lặp cùng yêu cầu hợp lệ trả lại nháp ban đầu, đổi nội dung hoặc phiên bản trả xung đột. Khách API cũ không gửi khóa vẫn theo luồng cũ. Sau khi chuyển chat, mở lại ứng dụng hoặc chọn tạo mới, kiểm tra danh sách nếu lần lưu trước bị mất phản hồi. Không có đồng bộ đơn ngoài, giữ hàng hay gửi tin.

## Kiểm thử offline

Desk 54/54, quy tắc 13/13. Bridge 31/31, Ruff đạt. Dùng dữ liệu giả và SQLite kiểm thử. Có cảnh báo biên dịch Rust và cảnh báo Starlette TestClient. Lệnh chạy trong desk rồi bridge theo hai nhóm sau.

```powershell
cargo test --offline --locked --no-fail-fast --test phase13_customer_360 --test phase15_in_context_sales_tools --test desk_p2_1_layout_and_crm --test desk_zalo_chat_ui --test desk_p3_1_host_client_separation --test desk_p1_list_replay --test desk_safety
python -B scripts/check_invariants.py

uv run --offline --no-sync pytest -q tests/test_phase13_authorized_customer_360.py tests/test_phase15_in_context_sales_tools.py tests/test_p2_1_sale_layout_and_crm.py tests/test_phase11_permissions_and_cache_safety.py --tb=short
uv run --offline --no-sync ruff check app/api/routes_desk.py app/autosale/identity_links.py app/autosale/sales_tools.py tests/test_phase13_authorized_customer_360.py tests/test_phase15_in_context_sales_tools.py --output-format concise
```

Sau lần rà soát đầu của Gemini Neon Medium, đã bổ sung che số điện thoại ở tên tài khoản liên kết, mã đơn và SKU trong bảo hành và lịch chăm sóc. Loại giao dịch đã chốt và lịch chăm sóc sai tài khoản ngay cả khi người xem có quyền trên cả hai tài khoản. Bridge trả ngày trống khi chỉ có mã đơn trên hội thoại. Chọn mã máy khác từ Kho sẽ bỏ khóa tạo cũ, chọn lại cùng mã khi chưa nhận kết quả vẫn giữ khóa. Trong lúc đang lưu, thao tác đổi máy từ Kho bị chặn.

Đã thử lặp yêu cầu tuần tự. Chưa đo tranh chấp PostgreSQL thật, thao tác GUI Windows/DPI, thời gian và số lần bấm, LAN hai máy, SSE thực, nhà cung cấp thật hay phát lại hàng đợi cũ trên đĩa. Không đổi phiên, dữ liệu vận hành, dịch vụ hoặc bản chạy.

## Kết quả đối soát độc lập

Gemini Neon Medium xác nhận đã xử lý cả bốn phát hiện, không còn lỗi mã nguồn tái hiện được trong phạm vi rà soát. Desk đạt 54/54, quy tắc 13/13, Ruff đạt. Một ca Playwright hết thời gian chờ 5 giây khi chạy cùng lúc với Cargo. Chạy riêng Bridge đạt 31/31. Sau đối soát, Codex mở rộng kiểm thử chọn SKU để kiểm tra khóa tạo đơn vẫn được giữ khi đang lưu, chạy lại Desk đạt 54/54. Không đổi mã vận hành sau đối soát.

Bước kế tiếp theo docs/77 là P3 Phối hợp Sale.
