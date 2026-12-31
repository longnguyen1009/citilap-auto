# P1.2 · Bán hàng trên Desk và Web

Ngày 30/12/2026. Đối chiếu [96](96-zalo-native-citilap-chat-architecture.md) và [88](88-unified-inbox-parity.md). Dùng dữ liệu giả trên Bridge `7473835`, Desk `80fff43` cùng các thay đổi cục bộ. Giữ nguyên phiên Long CitiLap.

## Phạm vi đã kiểm tra

| Ca | Bằng chứng và giới hạn |
|---|---|
| B01 | Bộ Phase 12 kiểm tra bộ lọc đã lưu và thu hồi quyền. Chưa so đủ ID và tổng số trên mọi trang giữa Host, Sale và Web khi có cập nhật đồng thời. |
| B02 | Phase 3 kiểm tra phân công và SLA. F08 kiểm tra hai Sale cùng nhận một phiên bản hội thoại trên PostgreSQL. |
| B03 | Phase 12 kiểm tra nhãn và ghi chú. F08 kiểm tra ghi chú của người nhận khách không tạo tin hay lệnh gửi. Chưa xem cảnh báo nhập trên hai máy. |
| B04 | Phase 2 kiểm tra nhường khi Sale gõ. F08 kiểm tra bỏ kết quả AI sau khi chuyển sang người thật. Chưa kiểm tra mẫu nhanh trên hai máy. |
| B05 | Phase 13 kiểm tra trùng tên, trùng số, liên kết và hủy liên kết hồ sơ theo quyền. |
| B06 | Phase 15 kiểm tra kho, trả góp, so sánh và xác nhận giá. Khi cập nhật giá, Web và Desk gửi giá đang hiển thị. Bridge đối chiếu CatalogAdapter. Nếu giá lại đổi, trả 409 và giữ phiên bản cũ. Client cũ thiếu giá phải tải bản mới để chấp nhận giá thay đổi. |
| B07 | Phase 15, 17b và shipment kiểm tra xác nhận lặp, hủy, lịch hẹn và vận chuyển. F10 kiểm tra giữ máy. Chỉ xác nhận đơn cục bộ. |
| B08 | API KPI lọc tài khoản cho số Sale trực tuyến và mẫu chờ duyệt, tính trung vị hai giá trị giữa khi số mẫu chẵn. Xuất hội thoại che số trong mã đơn và phân trang theo thời điểm tạo rồi ID. Chưa có ảnh chụp dữ liệu chung tại một mốc thời gian cho nhiều lần gọi. |

## Hai ca đồng thời

**F08** dùng hai kết nối cùng nhận khách trong lúc AI giả lập đang soạn. Một Sale nhận thành công, Sale kia nhận 409. Người thắng ghi một ghi chú nội bộ. Trước sửa, nhánh AI dự phòng vẫn lưu nháp cũ. Sau sửa, Bridge đọc lại trạng thái, quyền hoạt động của tài khoản và phiên bản hội thoại trước khi lưu. Kết quả là `STALE_CONTEXT`, không lưu nháp cũ, không thêm tin khách, tác vụ hoặc lệnh gửi.

**F10** dùng hai đơn ở hai tài khoản tranh cùng serial viết khác hoa thường và khoảng trắng. PostgreSQL khóa theo serial chuẩn hóa trong cùng giao dịch từ lúc kiểm tra hết hạn đến lúc tạo lượt giữ. SQLite vào giao dịch ghi trước khi đọc. Cả khi chưa có lượt giữ và khi lượt trước đã hết hạn, chỉ một đơn thắng. Đơn còn lại nhận 409, không thấy ID giao dịch kia. Giá khác báo giá chặn giữ máy. Phải bỏ giữ trước khi đổi SKU.

## Giá, đơn và báo cáo

Khi đổi SKU, Bridge yêu cầu giá của SKU mới. Nếu giá thay đổi lần nữa sau khi hiện cảnh báo, Web nhận 409, tải lại báo giá của hội thoại đang chọn và chờ Sale bấm lại. Lệnh hủy nháp chỉ nhận đơn `DRAFT` hoặc trả lại kết quả đã hủy trước đó. Đơn `CONFIRMED_LOCAL` không thể bị hủy bằng lệnh này.

Hai API `GET /api/desk/v1/kpi/team` và `GET /api/desk/v1/export/threads` cùng nhận `account_id`, `created_from` và `created_before`. Khoảng lọc tính theo thời điểm tạo hội thoại, gồm đầu khoảng và loại cuối khoảng. Các mốc cần kèm múi giờ và được chuyển sang UTC. Ví dụ, để lọc ngày 30/12 tại Việt Nam, dùng `2026-12-29T17:00:00Z` và `2026-12-30T17:00:00Z`. Khi lấy trang tiếp theo, giữ các bộ lọc và truyền `next_before_id` vào `before_id`.

KPI phản ánh trạng thái hiện tại của nhóm hội thoại đã lọc. Chỉ số Sale trực tuyến phản ánh trạng thái hiện tại theo quyền tài khoản. Chưa có bộ chọn khoảng thời gian chung trên giao diện Desk và Web.

## Bằng chứng kiểm thử

Gemini Neon Medium kiểm tra độc lập 23/23 ca Rust và 3/3 ca PostgreSQL 16.16 tạm trong `test_p12_postgres.py` gồm F08 và hai tình huống F10. Sau khi sửa kiểm tra giá khi đổi SKU, hủy đơn và khoảng thời gian, Gemini chạy lại 28/28 ca Bridge thuộc Phase 15, 17b, Phase 3 và `test_p12_sales.py`. Không cộng các lần chạy lại cùng một ca vào tổng.

Sáu bộ Bridge còn lại đạt 41/41, tổng cộng 69/69 ca chính. Gemini chạy lại 10/10 ca Phase 15 sau sửa đổi cuối trên Web, gồm ca Chrome đổi giá hai lần. Bộ hồi quy mở rộng về AI, kho, Inbox và vận chuyển tác vụ đạt 98/98. Ruff và kiểm tra cú pháp JavaScript đạt. Pytest có cảnh báo Starlette về phiên bản thư viện HTTP dùng trong TestClient.

## Cọc, nhả serial và COD khi hai phiên cùng cập nhật · 31/12/2026

Hai luồng dùng hai phiên SQLAlchemy độc lập trên cùng tệp SQLite tạm, chờ nhau ngay sau khi đọc cùng bản ghi bằng `with_for_update=True`. Trước khi sửa, cả ba ca đều ghi hai audit và hai sự kiện sync. SQLite bỏ qua khóa dòng này. Bridge hiện kiểm tra nguồn và trạng thái ngay trong lệnh cập nhật, kèm phiên bản với serial và vận đơn. Chỉ phiên cập nhật được dòng mới ghi audit và sync trong cùng giao dịch.

| Ca kiểm thử giả lập | Kết quả sau sửa |
|---|---|
| Một người xác nhận, một người từ chối cọc trong `ACCOUNTING_QUEUE` | Một quyết định thành công, một HTTP 409 `DEPOSIT_ALREADY_REVIEWED`. Người duyệt và ghi chú thuộc cùng quyết định thắng. |
| Hai người cùng xác nhận `MATCHED_PENDING_REVIEW` | Chỉ xác nhận một lần. Yêu cầu còn lại nhận cùng lỗi 409. |
| Hai người nhả cùng serial đang giữ | Cả hai nhận cùng kết quả `RELEASED`, cùng lý do và phiên bản 2. |
| Hai người đối soát COD đang chờ | Một lần chuyển sang `RECONCILED`, phiên bản 2. Ghi chú gốc còn nguyên và chỉ nối một ghi chú mới. Yêu cầu còn lại nhận HTTP 409 `COD_NOT_PENDING_RECONCILE`. |

Bốn ca trên có nguồn hội thoại và tài khoản, đúng một audit và một sự kiện sync. Số tin nhắn, tác vụ và lệnh gửi không tăng. Việc duyệt cọc và đối soát COD vẫn cần quyết định thủ công qua tuyến quản trị.

Hai ca bổ sung kiểm tra trường hợp đặc biệt. Khi hai phiên cùng duyệt cọc chưa gắn tài khoản và hội thoại, chỉ có một audit `system`, không phát sự kiện hội thoại. Khi phiên khác tăng phiên bản serial nhưng vẫn giữ trạng thái `ACTIVE`, yêu cầu nhả cũ nhận 409 `RESERVATION_VERSION_CONFLICT`. Phiếu và ghi chú mới giữ nguyên, không ghi audit hay sync nhả serial.

Từ `bridge`, bộ kiểm thử sau đạt 18/18. Trước khi thêm hai ca bổ sung, bốn ca đồng thời ở bảng trên đạt 4/4 ở cả ba lượt chạy lại. Ruff đạt trên mã nguồn và tệp kiểm thử mới. Chưa chạy PostgreSQL cho bản sửa này vì không có cơ sở dữ liệu thử dùng một lần được chỉ định.

```powershell
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider --tb=short -rs tests/test_sales_review_concurrency.py tests/test_phase17b_and_p1_serial_deposit.py tests/test_p1_3_shipments_and_p2_channel_policy.py tests/test_p12_sales.py tests/test_p2_appointments.py
.venv/Scripts/ruff.exe check --no-cache app/autosale/sales_tools.py tests/test_sales_review_concurrency.py
```

## Tranh chấp giữa các thao tác trên cùng phiếu và vận đơn · 31/12/2026

Hai phiên độc lập trên tệp SQLite tạm. Phiên thứ nhất đọc hết kết quả truy vấn và giữ đối tượng trong bộ nhớ. Phiên thứ hai ghi và commit trước khi phiên thứ nhất tiếp tục. Hai luồng phối hợp bằng tín hiệu, không dựa vào thời gian chờ ngẫu nhiên.

### Giữ và nhả serial

Trước khi sửa, luồng hết hạn đọc phiên bản 1 có thể ghi `EXPIRED` lên phiếu đã được nhả ở phiên bản 2. Hai lượt hết hạn cũng có thể cùng báo thành công.

Nhả thủ công, nhả theo đơn hủy và hết hạn nay cùng kiểm tra mã phiếu, tài khoản, hội thoại, đơn liên kết, serial, `ACTIVE` và phiên bản trong câu lệnh cập nhật. Hết hạn còn yêu cầu đúng hạn đã đọc và hạn đó đã đến. Chỉ phiên thắng ghi audit và sync. Phiên thua bỏ bản cũ trong bộ nhớ. Nhả lại phiếu đã kết thúc trả trạng thái hiện tại.

Tám ca SQLite bao gồm nhả trước, hết hạn cùng lúc, hủy đơn trước, gia hạn có hoặc không đổi phiên bản, hết hạn trước hai đường nhả và xử lý một lô có cả dòng thắng lẫn dòng thua. Lệnh hủy đơn đã khóa ghi trước khi đọc trên SQLite. Ca kiểm tra nhả theo đơn thua cuộc gọi trực tiếp hàm nhả để kiểm tra riêng điều kiện ghi. Với `commit=False`, bên gọi có thể hoàn tác cả thay đổi lẫn audit và sync của lô mà vẫn giữ kết quả đã commit của phiên khác. Danh sách hội thoại rỗng không xử lý phiếu nào.

### Vận chuyển và đối soát COD

Trước khi sửa, sự kiện trả hàng có thể báo COD vẫn chờ dù kế toán đã đối soát. Hai lần giao thất bại đồng thời có thể chỉ tăng số lần giao một lần. Sự kiện vận chuyển nay tính phiên bản, số lần giao và trạng thái thu tiền từ dòng hiện tại. API, audit và sự kiện `shipment_updated` dùng cùng kết quả ghi.

| Thứ tự ghi trên vận đơn phiên bản 1 | Kết quả kiểm thử |
|---|---|
| Kế toán đối soát trước, hãng báo trả hàng sau | Phiên bản 2 đã đối soát. Phiên bản 3 là `RETURNED`, COD vẫn `RECONCILED`, giữ người duyệt và ghi chú. |
| Kế toán đối soát trước, hãng báo đã thu tiền sau | Phiên bản 3 vẫn `RECONCILED`. Không mở lại hàng chờ hoặc ghi thêm lần đối soát. |
| Hãng báo trả hàng trước khi yêu cầu đối soát cũ ghi | Phiên bản 2 vẫn chờ COD. Yêu cầu cũ nhận 409 `SHIPMENT_VERSION_CONFLICT`, không thêm ghi chú, audit hay sync. Cần đọc lại và quyết định thủ công. Trong kiểm thử, một yêu cầu mới xác nhận phiên bản 3. |
| Hai sự kiện giao thất bại | Phiên bản 2 ghi lần giao thứ nhất và phiên bản 3 ghi lần thứ hai. |

Hai yêu cầu đối soát cùng lúc vẫn chỉ có một lần thành công. Yêu cầu thua nhận 409 `COD_NOT_PENDING_RECONCILE` nếu đã đối soát. Không tự gửi tin hoặc tự xác nhận COD.

Hai ca bổ sung kiểm tra dữ liệu cũ trong phiên và việc đổi nguồn. Khi phiên đã nạp phiếu phiên bản 1, một phiên khác gia hạn lên phiên bản 2 trước lệnh nhả. Lệnh nhả đọc lại phiếu và trả đúng phiên bản 3 cùng ghi chú gia hạn, không truy vấn lại sau commit. Khi nguồn hội thoại của vận đơn đổi trong lúc xử lý sự kiện vận chuyển, yêu cầu cũ nhận 409 `SHIPMENT_VERSION_CONFLICT`. Số lần giao, trạng thái, audit và sync giữ nguyên. Hai truy vấn khóa nhiều phiếu lấy cùng thứ tự ID.

Chạy lại đúng lệnh pytest năm tệp và Ruff ở mục trên sau khi thêm 14 ca. Kết quả **32/32** gồm 20 ca trong `test_sales_review_concurrency.py` và 12 ca liên quan. Có một cảnh báo Starlette về TestClient. Ruff đạt. Chưa chạy PostgreSQL cho đợt này vì không có cơ sở dữ liệu dùng một lần được chỉ định. Chưa thử với hãng vận chuyển hoặc dữ liệu thật.

## Tái kiểm tra

Từ Bridge với token thử, môi trường kiểm thử cô lập và Chrome cục bộ, chạy các bộ sau. Các ca PostgreSQL dùng riêng cơ sở dữ liệu tạm theo [95](95-p04-postgres.md).

```powershell
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider -rs tests/test_phase12_sale_inbox_ux.py tests/test_phase13_authorized_customer_360.py tests/test_phase14_connector_ai_and_single_owner.py tests/test_phase15_in_context_sales_tools.py tests/test_phase17a_web_sale_rbac.py tests/test_phase17b_and_p1_serial_deposit.py tests/test_phase2_rbac_and_presence.py tests/test_phase3_routing_sla_nightshift.py tests/test_p1_3_shipments_and_p2_channel_policy.py tests/test_p12_sales.py
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider -rs tests/test_imp11_catalog_fail_closed.py tests/test_s3_s8_transport_kpi_and_phase2.py tests/test_inbox_v52.py tests/test_overnight_worker_and_chatwoot.py tests/test_imp06_imp09_adapters_sheets_canary_and_ops.py tests/test_brain_pro_sale_and_browser_compliance.py tests/test_deep_brain_and_self_updating_context.py
node --check app/web/static/app.js
```

Từ Desk với CMake trong PATH chạy các bộ Rust sau.

```powershell
cargo test -j 3 --offline --locked --test phase12_sale_inbox_ux --test phase13_customer_360 --test phase15_in_context_sales_tools --test desk_p2_1_layout_and_crm
```

Chưa xác minh giao dịch thật với CitiLap Admin, kho, đơn vị vận chuyển, thanh toán hay hai máy Sale qua LAN. Khóa serial chỉ có hiệu lực trong cùng cơ sở dữ liệu Bridge. Chưa triển khai lên máy vận hành.
