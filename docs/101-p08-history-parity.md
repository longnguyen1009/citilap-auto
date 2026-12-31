# P0.8 · Đối chiếu lịch sử từ Native đến Desk và Web

Ngày 30/12/2026. Kiểm tra trên Bridge `7473835` và Desk `80fff43` cùng thay đổi cục bộ. Repo chính còn trỏ tới Desk `fbe7929`. Khi tái hiện cần có `desk/tests/p08_history.rs`, `test_p08_history.py`, `test_p08_postgres.py` và `check_desk_web_parity.py` trong cây tương ứng. Phạm vi theo [96](96-zalo-native-citilap-chat-architecture.md) và [88](88-unified-inbox-parity.md).

## Chạy lại ngoại tuyến

Từ thư mục gốc trên Windows với Rust, CMake và Chrome đã cài, các phụ thuộc Cargo đã có sẵn và môi trường Python của Bridge đã đồng bộ. Dùng cửa sổ PowerShell riêng.

```powershell
Set-Location bridge
$env:ADMIN_API_TOKEN = "synthetic-p08-token"
$env:P08_RUST = "1"
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider tests/test_p08_history.py -rs
```

Nếu Chrome ở vị trí khác, đặt `P03_CHROMIUM_PATH` tới tệp thực thi. Thiếu trình duyệt hoặc bỏ `P08_RUST` sẽ bỏ qua phần tương ứng. Chỉ tính đủ bằng chứng khi không có ca bị bỏ qua. Rust nhận dữ liệu giả từ pytest qua tệp tạm. Chạy Cargo thông thường sẽ bỏ qua ca tích hợp này.

## Cùng một bộ 150 tin

1. Rust ghi ngược thứ tự rồi ghi lại toàn bộ tin vào SQLite trong bộ nhớ. Đọc theo thứ tự thời gian, kiểm tra từng bản ghi và chuyển kết quả sang Bridge bằng HTTP giả lập.
2. Bridge nhập 80 tin. Khi truy vấn trạng thái hết thời gian hoặc UID thay đổi, số tin vẫn là 80. Sau khi kết nối đúng chủ, Bridge nhập thêm 70. Phát lại toàn bộ cho 150 tin trùng và 0 tin mới. Kiểm tra không gửi, không báo đã đọc và không sinh tác vụ.
3. Đối chiếu bản ghi Bridge với hai API theo các trang 37, 37, 37, 37 và 2 tin. Kiểm tra ID, UID dù trùng tên, tên nhóm đổi, bí danh CRM, tổng 25 thành viên, nội dung, ảnh qua ranh giới trang, trích dẫn, thu hồi và trạng thái đọc. Tìm “dien thoai” chỉ trả tin đầu và cuối.
4. Desk Rust giải mã phản hồi thật từ API thử, kiểm tra thông tin nhóm và mốc đọc, ghép mỗi trang hai lần rồi so với SQLite. Chrome chạy mã Web với HTML và các trang API đã thu từ cùng ca, so thứ tự ID sau mỗi lần tải và kiểm tra trích dẫn, thu hồi cùng URL bốn ảnh. Ảnh dùng phản hồi giả. Chưa kiểm tra giao diện đồ họa Desk trên máy Sale.
5. Năm ca lỗi ở trang thứ hai kiểm tra công cụ phát hiện lệch người gửi, trạng thái giao, phiên bản đọc, trùng ID và lặp con trỏ. Lỗi chỉ nêu trường hoặc loại sai khác.

## Đối chiếu PostgreSQL

`bridge/tests/check_desk_web_parity.py` đọc toàn bộ trang của từng hội thoại trong danh sách Zalo và kiểm tổng số tin. Công cụ dùng một giao dịch PostgreSQL chỉ đọc ở mức REPEATABLE READ, không khởi động worker, không đánh dấu đã đọc. Chạy từ Bridge bằng `uv run python tests/check_desk_web_parity.py` trên bản phục hồi cô lập có cấu hình xác thực riêng. Không dùng token giả của pytest cho bước này. Lượt quét có thể kéo dài với kho lớn. Kết quả chỉ so hai API với số lượng từ danh sách, chưa chứng minh Native có đủ mọi sự kiện.

Ca `test_p08_postgres.py` dùng cùng bộ 150 tin và schema tạm của `pg_session_factory`. Dữ liệu giả được tạo trước khi mở giao dịch chỉ đọc. Với runner cục bộ của [95](95-p04-postgres.md), từ Bridge chạy lệnh sau trong môi trường thử ở trên.

```powershell
.venv/Scripts/python.exe -B (Join-Path $env:LOCALAPPDATA "Temp/citilap_p04_pg16_run.py") tests/test_p08_postgres.py tests/test_p04_postgres.py
```

Runner nằm ngoài repo. Nếu thiếu runner, dùng PostgreSQL thử cô lập theo tài liệu 95 và fixture `test_postgres_concurrency.py`. Không trỏ fixture vào cơ sở dữ liệu đang vận hành.

## Kết quả theo lượt chạy

| Bộ kiểm tra | Kết quả |
|---|---|
| P0.8 với Rust và Chrome | 8/8, không bỏ qua |
| P0.8 cùng P0.4C, tìm kiếm, P0.4E, phân quyền Sale, chủ phiên, phục hồi khi khởi động, sao chép ảnh và đồng bộ Zalo | 71/71 trước khi thêm 5 ca cố ý gây lệch. Có 3 ca trùng với lượt P0.8 |
| Tìm kiếm trên Chrome, hủy AI, ghi chú và kho ảnh | 19/19 |
| PostgreSQL 16.16 tạm, P0.8 và P0.4 | 5/5. Một hội thoại, 150 tin, 2 trang khi quét chỉ đọc với giới hạn 100. Container đã dừng và tự xóa |
| Desk `managed_headless`, `desk_p07_resume`, `phase11_permissions_and_cache_safety` | 14/14, thêm 13 quy tắc và 8 ca kiểm tra quy tắc đạt |
| Desk `desk_ctdozlite_ux`, `desk_zalo_chat_ui`, `history_pagination_regressions`, `photo_album_regressions`, `sync_photo_album_regressions` | 59/59, không bỏ qua |

Gemini Neon Medium chạy lại độc lập 8/8 ca P0.8 và 1/1 ca PostgreSQL tạm, không bỏ qua ca nào. Ruff đạt trên cả ba tệp Python. Kết luận PASS WITH GAPS, không có lỗi mã chặn bước thử tiếp theo. Ghi chú về thiếu tên tệp và lệnh PostgreSQL đã được cập nhật ở trên.

## Phạm vi nghiệm thu

| Ca | Kiểm tra bổ sung ngoài bộ 150 tin | Phần còn cần thử trên thiết bị |
|---|---|---|
| F01–F05 | Hai tài khoản trùng ID, nhóm đổi tên, album 4/5/9 ảnh, tìm kiếm và quay lại vị trí cũ | So với dữ liệu kiểm soát trên GUI Desk, Web và PostgreSQL |
| F06 | Quyền ảnh, thu hồi, tải tiếp và cache theo [100](100-p07-media-cache.md) | Hai máy Sale qua LAN và phục hồi kho |
| F07 | Mất phản hồi, chặn cấp lại lệnh và nhận biên nhận qua relay giả lập | Đếm lần thực thi với kênh thử riêng |
| F08 | Hai kết nối Sale tranh nhận khách, hủy AI khi gõ và ghi chú nội bộ trong các ca riêng | Kết hợp các thao tác đồng thời trên hai máy |
| F09 | Mất kết nối giả lập, phát lại, kiểm tra chủ phiên và phục hồi khi khởi động | Đóng GUI, dừng API giữa đồng bộ, khởi động lại máy và đếm sự kiện theo [99](99-f09-host-native-audit.md) |

Các ca trên không cho phép kết luận đã nghiệm thu vận hành hoặc tự động ghi bù dữ liệu.
