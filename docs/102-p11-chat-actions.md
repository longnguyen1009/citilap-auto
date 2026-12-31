# P1.1 · Thao tác tin nhắn trên Desk và Web

Ngày 30/12/2026. Mốc Bridge `7473835`, Desk `80fff43` và thay đổi cục bộ trong hai cây làm việc. Đối chiếu [96](96-zalo-native-citilap-chat-architecture.md) và [88](88-unified-inbox-parity.md).

## Luồng thao tác

| Ca | Thao tác và giới hạn |
|---|---|
| Z01 | Mở menu ngay trên bong bóng hoặc ô ảnh bằng chuột phải hoặc nút ba chấm của Desk. Web hỗ trợ Shift+F10 và Esc. Menu tin trong Desk không chuyển sang Zalo gốc để gửi. |
| Z02 | Chọn biểu tượng hoặc bỏ cảm xúc khi Bridge cấp quyền và relay hỗ trợ. Desk gửi ID tác vụ trước, phiên bản hội thoại, mã yêu cầu mới và thao tác riêng. Chặn tác vụ mới khi biên nhận trước còn chờ hoặc chưa rõ. |
| Z03 | Chỉ chuyển văn bản hợp lệ. Chọn trong danh sách hội thoại đã tải, xem nick gửi, người nhận và nội dung do Bridge lọc. Phải xác nhận bằng phiếu gắn với nguồn, đích và nhân viên. Sau 120 giây hoặc khi dữ liệu thay đổi cần xem lại. |
| Z04 | Trước khi ghi clipboard, Desk đọc lại đúng ID qua `GET /api/desk/v1/threads/{conversation_id}/messages/{message_id}/copy`. Bridge áp dụng quyền đọc, che số điện thoại và loại tin đã thu hồi. Desk bỏ phản hồi cũ khi đổi phiên hoặc hội thoại. Cho phép liên kết HTTPS thông thường, chặn liên kết nội bộ, thông tin xác thực và cả liên kết có chuỗi truy vấn hoặc fragment. |
| Z05 | Tin ghim trên kênh được hiển thị theo dữ liệu nguồn. Lưu riêng chỉ đánh dấu ID trong bộ nhớ của thẻ Web hoặc phiên Desk. Danh sách chỉ hiện tin đã tải, có thể nhảy về tin gốc. |
| Z06 | Ẩn riêng có xác nhận và nút hiện lại. Ẩn chỉ tác động luồng chat đang xem, đồng thời bỏ lưu riêng. Tin vẫn có thể xuất hiện trong tìm kiếm, trích dẫn hoặc danh sách hội thoại. Không xóa dữ liệu nguồn. |
| Z07–Z09 | Giữ xử lý mention theo UID, emoji, sticker, xem tệp và media, nhóm và tìm kiếm hiện có. Việc hiển thị loại tin không chứng minh khả năng gửi loại tin đó. |

Lưu và ẩn riêng không đồng bộ giữa máy hoặc lưu qua lần mở lại. Chưa bật lệnh ghim, bỏ ghim, xóa phía tài khoản hoặc thu hồi trên kênh từ menu quản lý. Không dùng tài khoản khách để thử các thao tác này.

Desk cần Bridge có các API tương ứng. Phản hồi lỗi hoặc thiếu biên nhận không kích hoạt đường gửi thay thế. Bộ thử dùng dữ liệu giả cho giao diện egui và hợp đồng HTTP. Phiên Long CitiLap được giữ nguyên. Không gửi tin khách hàng hoặc triển khai binary lên máy Sale.

## An toàn trích dẫn

Bridge giữ cả ID nội bộ và ID kênh. Khi cấp quyền thực thi, Bridge tra lại quan hệ giữa tin gửi và tin nguồn cùng tài khoản, kênh, hội thoại, loại và trạng thái thu hồi. Tác vụ cũ lấy ID nội bộ từ metadata của tin gửi. Thiếu bằng chứng thì dừng. Relay chưa có hợp đồng gửi trích dẫn nên không được nhận lệnh dưới dạng tin thường.

Khi nguồn đổi trước cấp quyền, tác vụ chuyển `CANCELLED_STALE` và biên nhận hàng đợi chuyển `cancelled`. Nếu phát hiện sau cấp quyền nhưng trước gọi connector, tác vụ chuyển `FAILED`. Cả hai trường hợp không gọi kênh. Nếu đã gọi nhưng mất phản hồi thì vẫn giữ quy tắc `UNCERTAIN`. Việc kiểm tra phía Bridge không ngăn được sự kiện thu hồi đến sau lần kiểm tra cuối. Desk giữ bản nháp khi tin nguồn biến mất, bị thu hồi hoặc trùng ID.

## Bằng chứng và giới hạn

| Phạm vi | Kết quả |
|---|---|
| Bridge và Chrome | Lượt đầu đạt 101/102. Sau khi bỏ `force=True` để Playwright kiểm tra nút trước khi bấm ô ảnh thứ ba, vẫn yêu cầu đúng ID 302. Gemini chạy lại toàn bộ đạt 102/102. |
| Desk Rust | 70/70 trong 7 bộ thử, gồm chọn ô thứ ba trong album, chuyển tiếp có xác nhận, bỏ cảm xúc, ẩn và hiện lại tin, bỏ phản hồi sao chép sau đổi hội thoại |
| PostgreSQL 16.16 cô lập | 2/2 ca cạnh tranh tạo tác vụ cảm xúc và chuyển tiếp. Container tạm đã tự xóa |
| Kiểm tra mã | Ruff trên các tệp Python đã sửa, cú pháp JavaScript, rustfmt trên hai tệp Rust mới, 13 quy tắc Desk và 8 ca kiểm tra quy tắc đều đạt |
| Gemini Neon Medium | Vòng hai chạy lại 60 ca Bridge và 26 ca Desk. Vòng ba chạy lại 19 ca Bridge và 22 ca Desk sau sửa đổi cuối, không có lỗi chặn. Các lượt này có ca trùng với bộ kiểm tra chính |

Trong lượt thử album, phản hồi giả rỗng ở `/api/inbox/live` làm biến mất hội thoại khi trình duyệt tự làm mới. Hai bộ thử sao chép đã dùng API đọc danh sách với cùng phiên Sale và dữ liệu thử. Cả 12 ca Chrome chạy lại đều đạt.

## Nghiệm thu độc lập Z01–Z09 ngày 30/12/2026

Gemini Neon Medium chạy lại 102 ca Bridge và Chrome, 70 ca Desk, 13 quy tắc Desk và 8 ca kiểm tra quy tắc. Sau khi Docker hoạt động lại, cả hai ca PostgreSQL 16.16 đều đạt. Các số này trùng bộ kiểm thử ở trên. Chỉ đạt phần đã triển khai trong môi trường cô lập.

| Ca | Phần còn thiếu hoặc cần kiểm chứng |
|---|---|
| Z01 | Menu Desk giới hạn ở Zalo, thiếu Shift+F10 và chưa có ca tự động đóng menu bằng Esc. |
| Z02 | Desk cần báo rõ khi thiếu phiên bản hội thoại để thao tác cảm xúc. Chưa xác minh biên nhận thật. |
| Z03 | Đích chuyển tiếp giới hạn trong danh sách đã tải và chỉ hỗ trợ văn bản. Relay chưa hỗ trợ trích dẫn gốc. |
| Z04 | Menu Desk còn khác Web ở sao chép ảnh, lưu tệp và xử lý liên kết. |
| Z05 | Thiếu ghim và bỏ ghim trên kênh. Lưu riêng mất khi đóng phiên. |
| Z06 | Thiếu xóa phía tài khoản và thu hồi trên kênh. Ẩn riêng chưa bao phủ tìm kiếm, trích dẫn và xem trước. |
| Z07 | Thiếu gửi mention theo UID và gửi sticker. Cần kiểm tra hiển thị người trùng tên khi che số điện thoại. |
| Z08 | Chưa gửi được tin thoại và video theo đúng loại tin. |
| Z09 | Thiếu kho media từng hội thoại và danh sách thành viên nhóm đầy đủ. |

Chưa duyệt phát hành. Gitlink Desk ở repo gốc là `fbe7929`, khác bản Desk `80fff43` có thay đổi cục bộ đã thử. Còn thiếu nghiệm thu Windows, hai máy Sale qua LAN và hành vi trên kênh thật.

Repo chính vẫn trỏ đến Desk `fbe7929`. Để tái hiện cần lấy đúng cây Desk nêu ở đầu tài liệu, gồm cả `src/citilap_bridge/message_actions.rs` và `tests/desk_p11_actions.rs`. Chưa nghiệm thu trên hai máy Sale hoặc kênh thật. Còn phải kiểm tra quyền và biên nhận cho thao tác thay đổi ghim, xóa, thu hồi trên kênh, gửi mention, sticker và các loại media, cùng kho media và danh sách thành viên nhóm theo Z05–Z09.

## Chạy lại

Từ thư mục Bridge trong PowerShell với dữ liệu thử, Chrome và môi trường Python đã cài sẵn.

```powershell
$env:ADMIN_API_TOKEN = "synthetic-p11-offline"
$env:P03_CHROMIUM_PATH = "C:/Program Files/Google/Chrome/Application/chrome.exe"
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider -rs tests/test_p11_reply_safety.py tests/test_p11_forward.py tests/test_p11_reactions.py tests/test_p11_read_copy_browser.py tests/test_p11_media_copy_browser.py tests/test_p1_1_zalo_chat_fidelity.py tests/test_ci02_zalo_send_uncertainty.py tests/test_p04c_group_album_parity.py tests/test_p04e_acceptance.py
node --check app/web/static/app.js
```

Với PostgreSQL dùng runner tạm theo [95](95-p04-postgres.md) cho `test_p11_reactions_postgres.py` và `test_p11_forward_postgres.py`. Từ thư mục Desk chạy với Rust và CMake trong PATH.

```powershell
cargo test --offline --locked --test desk_p2_p3_transport --test desk_p1_1_chat_fidelity --test desk_zalo_chat_ui --test desk_ctdozlite_ux --test desk_safety --test desk_layout --test desk_p11_actions
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
```
