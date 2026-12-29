# Nhật ký P0.4 — giờ ICT

## 29/12/2026 00:10 — A đang triển khai

- Bridge main `e6ebb5830023fc2dcc6a091e248b63426439fe16`, Desk main `2bc6653f93b7c1707cd90ba3919f9134ee3bf9d6`. Hai index trống. Chưa có commit hoặc PR mới cho P0.4.
- Orca run `run_7d1806cf8359`, Gemini Neon Medium task `task_7228689b9ac5`, dispatch `ctx_c3d2ccd2f527`. Một người triển khai. Phạm vi A gồm phần tìm kiếm trong routes_ops.py, helper lịch sử và test_p04_history_search.py.
- Trước A đã có thay đổi ở routes_ops.py (11 dòng diff), routes_desk.py, routes_ui.py, connectors, message_semantics.py, Web, workflow, test và 7 tệp Rust. Có sẵn test_unified_inbox_p04_browser.py chưa theo dõi. Tách phần có sẵn khi đối chiếu. Giữ nguyên gitlink và dữ liệu.
- Chưa có số liệu test A. Chờ xác minh riêng của điều phối và review chỉ đọc độc lập. B–E chưa bắt đầu theo kế hoạch 92. Chưa đủ bằng chứng mở thử hoặc merge.

## 29/12/2026 00:13 — A đã có mã, đang review

- Gemini báo 10 + 6 test đạt. Điều phối kiểm tra diff, chạy từ bridge `uv run --offline pytest -q tests/test_p04_history_search.py tests/test_unified_inbox_p02_history.py tests/test_desk_history.py tests/test_p1_1_zalo_chat_fidelity.py tests/test_inbox_qa_history.py` đạt 22, lỗi 0, bỏ qua 0, một cảnh báo Starlette. Hai lượt có test trùng nhau. `uv run --offline ruff check app/core/message_history.py app/api/routes_ops.py tests/test_p04_history_search.py` và git diff --check hai tệp nguồn đều đạt.
- Git hash-object của routes_ops.py (gồm sửa đổi có trước) `a424b63e83ce68dd5b8a32bcd2f17989843f2007`, message_history.py `136937e0f377ec17691b84e86b3229a6a4dbb253`, test_p04_history_search.py `7d592576549d5f4fd0d0e7a028031d35a0506967`. Chưa commit, chưa có PR.
- Phiên Gemini Neon Medium độc lập chỉ đọc `task_a6b08cb9d7ff` / `ctx_1da5a4e73199` đã nhận việc. Chờ kết luận trước B. Cần chú ý dữ liệu trích dẫn và media khi cờ thu hồi có nhiều dạng. Chưa chạy PostgreSQL, Chromium hoặc máy thật cho A.

## 29/12/2026 00:17 — A bị chặn sau review

- Reviewer chạy lại 10 test lịch sử và 44 test hồi quy quyền, tệp và chưa đọc. Tổng 54 đạt, 0 lỗi, 0 bỏ qua. Ruff đạt. Ba mã tệp ở trên không đổi. Chưa có commit/PR.
- Dữ liệu giả tái hiện hai lỗi nghiêm trọng ngoài bộ test. Tin thu hồi vẫn trả metadata ảnh, nhắc tên, avatar hoặc liên kết trả lời. Trích dẫn tin cha đã thu hồi vẫn hiện chữ và ảnh thu nhỏ. Cần thống nhất nhận diện các dạng thu hồi, thêm test hồi quy và bổ sung tìm theo tên người gửi đã lọc quyền theo tài liệu 86 dòng 160.
- Giữ B–E ở trạng thái chờ sửa và kiểm lại độc lập.

## 29/12/2026 00:23 — A đã sửa, chờ kiểm lại

- Gemini `ctx_485bbc728851` báo 12 + 44 + 17 test đạt. Điều phối kiểm tra diff và chạy từ bridge `uv run --offline pytest -q tests/test_p04_history_search.py tests/test_unified_inbox_p02_history.py tests/test_desk_history.py tests/test_zalo_desk_parity_p0_p1.py tests/test_p01_parity_ack_and_preview.py` đạt 29, lỗi 0, bỏ qua 0, một cảnh báo Starlette. Ruff đạt trên cả bốn tệp. Git diff --check không báo lỗi khoảng trắng, có cảnh báo LF/CRLF ở message_parity.py.
- Mã Git của routes_ops.py `a2cba846388eb6a6bc42a927d4cdcc6b49aa0853`, message_history.py `906777440dd8a930b4bbb72dd9b34a58500eae18`, message_parity.py `b462fb22f0bb7ad20b7b10a82f9ac9a70a2e65a1`, test_p04_history_search.py `45c9fcafee7940d4181fdbd2fc0402f81df11c16`. Hai index trống, chưa commit/PR.
- Reviewer độc lập đã nhận lại H1, H2, M1, L1 qua `ctx_f37db04ae137`. Chờ kết luận trước B.

## 29/12/2026 00:26 — A đạt offline, đã giao B

- Reviewer `ctx_f37db04ae137` APPROVE. Bốn mã Git lúc 00:23 khớp. Thử lại H1/H2/M1/L1 và payload đồng bộ Desk bằng dữ liệu giả đều đạt. Ruff đạt. Pytest offline 73 đạt, 0 lỗi, 0 bỏ qua. Gồm 29 ca đã ghi lúc 00:23 và 44 ca từ `uv run --offline pytest -q tests/test_p1_1_zalo_chat_fidelity.py tests/test_inbox_qa_history.py tests/test_phase11_permissions_and_cache_safety.py tests/test_phase17a_web_sale_rbac.py tests/test_inbox_qa_attachments.py tests/test_inbox_qa_unread.py`. Không cộng trùng các lượt.
- B giao Gemini `task_77f466ca83fe` / `ctx_4df56d180002`. Mốc trước B theo git hash-object gồm app.js `3c2b69d8cf410d9097f7d6cc520236950b4f9114`, app.css `d4df399012777f907878b8afa024e3bc416828c1`, inbox.html `5db7ddf57bfdc5dfd4b298b44b57f07305ef67af`, test_unified_inbox_p04_browser.py `34d903dcedfb646585766afdd7b69b74aaccbc87`.
- C cần kiểm tra can_quote ở routes_desk.py dòng 1375–1383 với các dạng thu hồi ngoài is_recalled. Chưa có kết quả Chromium cho B, PostgreSQL hoặc Mini PC/LAN. Chưa commit/PR, chưa triển khai.

## 29/12/2026 00:41 — B chờ review

- Điều phối chạy lại từ bridge với P03_CHROMIUM_PATH trỏ tới Chrome cài sẵn, ngữ cảnh tạm cô lập. `uv run --offline pytest -q tests/test_unified_inbox_p04_browser.py tests/test_p04_search_browser.py tests/test_p04_history_search.py` đạt 11 (4 trình duyệt, 7 API), 0 lỗi, 0 bỏ qua. Trang album dùng phản hồi giả, tìm kiếm dùng TestClient/SQLite và giả lập độ trễ, lỗi và trang trống. `node tests/check_inbox_send_races.mjs` đạt 8/8, `node --check app/web/static/app.js`, Ruff hai tệp test trình duyệt và git diff --check Web đạt.
- Mã Git theo thứ tự app.js, app.css, inbox.html, test_unified_inbox_p04_browser.py, test_p04_search_browser.py là `6cb0d0457342321612d05238c2d093c85380d5ad`, `9057757e5485e6d8e9c05fda90754d630e8a0783`, `2f766fb6d6a2e7d79dfee6ce036bb88b7ad3ca94`, `2f24508393c171ed8c1148b8a4177cc8460ea8bb`, `141158593bc74a678c4574f3fe9aaa568c961cd3`.
- Reviewer độc lập `ctx_22029cb01f87` kiểm tra thêm nguy cơ hiện lại tin cũ khi khôi phục anchor.messages sau thu hồi hoặc giảm quyền, vị trí cuộn và kết quả sau chỉnh sửa. Chờ kết luận trước C. Chưa commit/PR.

## 29/12/2026 00:45 — B bị chặn sau review

- Reviewer chạy lại đạt 11/11 pytest, 8/8 ca gửi, cú pháp JS và Ruff. Bốn tình huống bổ sung trên Chrome tái hiện lỗi. H1 quay lại hiện dữ liệu cũ sau giảm quyền, sửa hoặc thu hồi tin. H2 phản hồi muộn chèn tin vào danh sách vừa khôi phục. M1 số kết quả sai và điều hướng bị kẹt khi mất kết quả đầu. M2 tin cao bị lệch 150 px khi quay lại.
- Đã giao lại Gemini `task_44a01dae2bfb` / `ctx_d2f2f03b7314` sửa và thêm test, yêu cầu đọc lại dữ liệu theo quyền hiện tại và giữ sai lệch vị trí trong 2 px. Chờ kiểm lại độc lập trước C. Chưa commit/PR.

## 29/12/2026 00:50 — B đã sửa, chờ kiểm lại

- Điều phối kiểm tra luồng quay lại và chạy lại các lệnh lúc 00:41. Đạt 14/14 pytest (7 Chrome, 7 API), 0 lỗi, 0 bỏ qua, một cảnh báo Starlette. 8/8 ca gửi đạt. Cú pháp JS, Ruff và git diff --check Web đạt.
- Git hash-object app.js `ef5a4fd66b86f4e748d58d9067f25613dfb71cf1`, test_p04_search_browser.py `53cd057c2c60a5b301e48f573778c070829491a3`. Hai index trống, chưa commit/PR.
- Đã giao reviewer ban đầu kiểm lại H1/H2/M1/M2 qua `ctx_ac978f900642`. Chưa sang C.

## 29/12/2026 00:55 — B đạt offline, đã giao C

- Reviewer `ctx_ac978f900642` APPROVE trên đúng hai mã Git lúc 00:50. Đạt 14/14 pytest, 0 bỏ qua, 8/8 ca gửi, cú pháp JS và Ruff. Thử lại H1/H2/M1/M2 bằng Chrome cô lập đạt. Không hiện lại nội dung đã mất quyền, giữ nháp, không đánh dấu đọc hay gửi. Độ lệch vị trí 0,484 px. Chưa kiểm chứng PostgreSQL, SSE trực tiếp, WebView2/DPI/IME hoặc Mini PC/LAN.
- Gemini `task_39cf4a3ef3d6` / `ctx_057df9427c88` nhận C theo A11/A12, F01–F04 và lưu ý can_quote của Desk. Mốc đối chiếu các tệp mã và test đang sửa trước C ở `%TEMP%/citilap-p04c-2912-before.txt`, SHA-256 `D1E57AF5AC641DEC0296A762A31E1FF2068739F277EC9DF0D64CDB7AE3099743`. Chưa có kết quả C. Chưa commit/PR hoặc triển khai.

## 29/12/2026 01:09 — C chờ review độc lập

- Đối chiếu mốc trước C thấy 8 tệp thay đổi và một test mới. Mã Git rút gọn của routes_desk.py `148d3f5f3da1`, routes_ops.py `c70515a98891`, routes_ui.py `ad090afa747d`, message_semantics.py `502370a511df`, app.js `5ca235713d36`, inbox.html `9407b1667d3b`, citilap_bridge.rs `a792ba140d8d`, citilap_desk.rs `2d89c0fea90d`, test_p04c_group_album_parity.py `9a582c7abab5`.
- Điều phối chạy lại Bridge với Chrome cô lập như B. `uv run --offline pytest -q tests/test_p04c_group_album_parity.py tests/test_ctdozlite.py tests/test_zalo_desk_parity_p0_p1.py tests/test_p01_parity_ack_and_preview.py tests/test_unified_inbox_p04_browser.py tests/test_p04_search_browser.py tests/test_p04_history_search.py` đạt 70, lỗi 0, bỏ qua 0, một cảnh báo Starlette. 8/8 ca gửi, cú pháp JS, Ruff phạm vi C và git diff --check đạt.
- Desk `cargo test --offline --locked --test api_mcp_regressions --test photo_album_regressions --test sync_photo_album_regressions --test desk_zalo_chat_ui -- --test-threads=1` đạt 42, lỗi 0, bỏ qua 0. Chưa thử cửa sổ Host/Sale thật.
- Reviewer `ctx_e893652b6a46` nhận kiểm tra bổ sung album 9 ảnh qua hai trang, sự kiện lặp, ảnh tới muộn, thiếu UID, quyền tải và đối chiếu dữ liệu trả về với giao diện. Chờ kết luận trước D. Hai index trống, chưa có commit/PR mới.

## 29/12/2026 01:18 — C bị chặn sau review

- Reviewer chạy lại đạt 70/70 pytest, 42/42 Rust, 8/8 ca gửi, cú pháp JS và Ruff. Kiểm tra bổ sung trên dữ liệu giả xác nhận album 5 và 9 ảnh qua hai trang và từ chối tải khi thu hồi quyền.
- H1 đổi tên nhóm tạo biệt danh CRM giả từ tên nguồn cũ. M1 tên tạm có dấu hoặc lỗi mã hóa vẫn hiện trong CRM. M2 Web và Desk có thể ghép nhầm ảnh nhóm khi thiếu UID vì dựa vào tên và thời gian. Hai lỗi đầu xuất hiện trong C, lỗi cuối có sẵn và vi phạm F04.
- Đã giao Gemini `task_82d65083d439` / `ctx_04c9f60ae268` sửa và bổ sung test nhập dữ liệu, Chrome và Rust. D chờ kiểm tra độc lập lần nữa. Chưa commit/PR.

## 29/12/2026 01:25 — C vẫn bị chặn sau lần sửa đầu

- Điều phối chạy lại các lệnh lúc 01:09, thêm zalo_mcp.py vào Ruff. Đạt 73/73 pytest, 42/42 Rust, 8/8 ca gửi, cú pháp JS, Ruff và kiểm tra diff. Mã Git rút gọn của message_semantics.py `d5481659eb64`, zalo_mcp.py `4ca56a0cfde1`, app.js `b093714a3a8f`, citilap_desk.rs `a2f7362a9b63`, test_p04c_group_album_parity.py `b5a29a412b65`, test_unified_inbox_p04_browser.py `f9f5c639eaab`, desk_zalo_chat_ui.rs `1b1550eaa9fd`.
- Gọi trực tiếp is_generated_zalo_placeholder_name với mã 92001 trả True cho cả “Nhóm Zalo VIP CitiLap” và “Khách Zalo bảo hành”. Kiểm tra tiền tố có thể làm ẩn hoặc ghi đè biệt danh thật. Đã giao lại `ctx_351a915f945c` sửa M1 và kiểm tra hồi quy ảnh trùng mã nguồn với cùng UID. Chờ kiểm lại độc lập cả ba phát hiện trước D. Chưa commit/PR.

## 29/12/2026 01:31 — C chờ kiểm lại độc lập

- Thử lại trực tiếp 6 trường hợp. Hai tên hợp lệ lúc 01:25 và tên có hậu tố khác mã nhóm được giữ. Ba tên tạm khớp mã đầy đủ hoặc 6 ký tự cuối được nhận diện. Web và Desk kiểm tra trùng external_msg_id khi ghép album.
- Gemini báo 73 pytest đạt. Điều phối chạy riêng `uv run --offline pytest -q tests/test_p04c_group_album_parity.py tests/test_ctdozlite.py` đạt 41, lỗi 0, bỏ qua 0. Đạt 42/42 Rust theo lệnh 01:09, 8/8 ca gửi, cú pháp JS, Ruff và git diff --check. Hai index trống, chưa commit/PR.
- Mã Git rút gọn của message_semantics.py `43b80c4eb849`, ctdozlite.py `c4c9dd65ad88`, app.js `e46f849b3ea8`, citilap_desk.rs `d2d08e36efbe`, test_p04c_group_album_parity.py `3b1153b82028`, desk_zalo_chat_ui.rs `4a1435ec05fe`. Reviewer ban đầu nhận kiểm lại qua `ctx_c0c23e5636f1`. D chờ kết luận.

## 29/12/2026 01:35 — C đạt phạm vi offline, đã giao D

- Reviewer `ctx_c0c23e5636f1` APPROVE sau khi kiểm lại H1/M1/M2, kể cả nhóm cũ chưa có cờ, đổi tên nhiều lần, thiếu UID và phát lại mã ảnh. Sáu mã Git lúc 01:31 khớp. Chạy lại bộ lệnh 01:09 đạt 73/73 pytest, 42/42 Rust, 8/8 ca gửi, cú pháp JS và Ruff. Không có ca bỏ qua.
- Đưa vào đánh giá E các điểm còn thiếu. Kênh zalo_ctdozlite đang tắt quyền trích dẫn, Desk có thể xếp 4 ảnh ngang thành 2+1+1 thay vì 2×2, số thành viên Web chờ JS, tải album chưa chỉ định no-store ở trình duyệt. Chưa nghiệm thu PostgreSQL, WebView2, Mini PC/LAN.
- Gemini `task_d6e3b7b06df0` / `ctx_dd7547d7d152` nhận D. Kiểm kê chỉ đọc theo kết nối, thử đồng bộ bù metadata trên SQLite và nguồn giả, dừng và tiếp tục sau lỗi, kiểm tra chạy lại không đổi dữ liệu nghiệp vụ. Chưa có kết quả D, chưa chạy trên dữ liệu thật, chưa commit/PR.

## 29/12/2026 01:46 — D chờ review độc lập

- Hai tệp mới có mã Git inbox_backfill.py `e2c3599f19ced94346716a1ded011518d0279a3a` và test_p04d_inbox_backfill.py `1b31e328ec622f9f7efff4b69ac3fd9f90dbe998`. D chỉ dùng nguồn trang giả, không tích hợp vào dịch vụ đang chạy.
- Điều phối chạy `uv run --offline pytest -q tests/test_p04d_inbox_backfill.py tests/test_p04c_group_album_parity.py tests/test_p04_history_search.py tests/test_ctdozlite.py` đạt 52, lỗi 0, bỏ qua 0, một cảnh báo Starlette. Ruff hai tệp đạt. Worker báo thêm 17 ca đạt từ test_zalo_desk_parity_p0_p1.py và test_p01_parity_ack_and_preview.py.
- Reviewer `ctx_c50a57f8b8ed` kiểm tra thêm giao dịch có thay đổi chưa lưu, cách ly theo kết nối, giới hạn trang, dừng và khôi phục sau lỗi. E chờ kết luận. Chưa commit/PR, chưa nhập bù thật.

## 29/12/2026 01:52 — D bị chặn sau review

- Reviewer xác nhận hai mã Git không đổi, 52 + 17 pytest đạt và Ruff đạt. Chín phép thử bổ sung trên SQLite giả lập phát hiện tám lỗi.
- H1 ghi hoặc hủy thay đổi không liên quan trong phiên gọi. H2 đổi tài khoản giữa hai trang có thể ghi vào tài khoản mới bằng điểm tiếp tục cũ. H3 so khớp tiền tố có thể tính nhầm dữ liệu của kết nối khác.
- M1 thiếu kiểm tra kiểu và giới hạn trang. M2 vẫn lấy trang sau khi có lệnh dừng trong lúc chờ. M3 chưa nhận diện hai dạng URL tệp Bridge. M4 dữ liệu cũ có thể ghi đè thông tin mới hơn. L1 báo thiếu chính xác khi có hội thoại trống xen giữa và có thể quét quá giới hạn.
- Đã giao lại `task_2f9d8e6bf5ca` / `ctx_036ec01394ff` sửa cả tám lỗi và thêm kiểm thử. Chưa chạy dữ liệu thật, chưa commit/PR. Chờ kiểm lại độc lập trước E.

## 29/12/2026 02:02 — D đã sửa, chờ kiểm lại

- Gemini báo 57 + 17 pytest đạt. Điều phối kiểm tra mã và chạy `uv run --offline pytest -q tests/test_p04d_inbox_backfill.py` đạt 9/9, gồm 5 test mới. Ruff đạt trên cả hai tệp. Không cộng trùng các lượt.
- Git hash-object inbox_backfill.py `1915680a7371d37682c4a66413e2745e7799a754` và test_p04d_inbox_backfill.py `6d5ba692717bbd8882ddd981a64226b448b0c3ab`. Hai index trống. Chưa commit/PR.
- Reviewer ban đầu nhận `ctx_1248d6d03728` để thử lại chín tình huống độc lập trên SQLite và kiểm chứng tám phát hiện. Chưa sang E, chưa thử PostgreSQL hoặc dữ liệu thật.

## 29/12/2026 02:05 — D đạt offline, đã giao E

- Reviewer `ctx_1248d6d03728` APPROVE. Hai mã Git lúc 02:02 khớp. Chạy lại hai bộ pytest lúc 01:46 đạt 57 + 17, lỗi 0, bỏ qua 0. Ruff đạt. Chín phép thử SQLite xác nhận cả tám lỗi đã sửa, chạy thử và tiếp tục sau khi dừng vẫn hoạt động.
- Gemini `task_ac828a9a0aa8` / `ctx_4d8381ed24ab` nhận E. Mô phỏng Host và hai Sale với quyền khác nhau, kiểm tra chéo A–D, thu hồi quyền, nháp, trạng thái đọc, mất phản hồi và biên nhận. Ghi bằng chứng A11–A16 và F01–F10 theo từng môi trường trong tài liệu 94. Chờ kết quả và review độc lập.
- Bridge vẫn ở `e6ebb5830023fc2dcc6a091e248b63426439fe16`, Desk `2bc6653f93b7c1707cd90ba3919f9134ee3bf9d6`. Hai index trống. Chưa commit/PR mới, chưa mở thử hoặc triển khai. PostgreSQL, WebView2 và Mini PC/LAN chưa được kiểm chứng.

## 29/12/2026 02:17 — E chờ review độc lập

- Gemini tạo test_p04e_acceptance.py `4855c5f6ef689e18645516210c90c7b232e75d89` và [báo cáo 94](94-p04e-acceptance.md) `6a4ad0468dec3dffa9de279b2da230d62824e5a1`. Worker báo 236 pytest, 73 Rust, 8 ca Node đạt. Chưa sửa mã sản phẩm trong E.
- Điều phối chạy từ bridge với Chrome cô lập `uv run --offline pytest -q tests/test_p04e_acceptance.py` đạt 4, lỗi 0, bỏ qua 0, 60 cảnh báo Starlette và cookie. Ruff tệp E đạt. Chạy lại tám bộ Rust theo mục 2 tài liệu 94 đạt 73, lỗi 0, bỏ qua 0.
- Reviewer `ctx_ca4c04abd970` nhận đối chiếu kết quả với bằng chứng, đặc biệt việc xác nhận thủ công trạng thái gửi, chuyển người dùng và thu hồi quyền. Chưa duyệt mở thử hay triển khai. Bốn điểm về trích dẫn, ảnh ngang, tổng thành viên và bộ nhớ đệm còn mở. Hai index trống, chưa có commit/PR mới.

## 29/12/2026 02:25 — E bị chặn, chưa mở thử

- Reviewer xác nhận kết quả 236 pytest, 73 Rust, 8 ca Node, cú pháp JS và Ruff. Hai mã Git lúc 02:17 khớp. Hồ sơ 94 bản này chưa đủ bằng chứng. Không dùng số test đạt để duyệt mở thử hoặc triển khai.
- H1 tái hiện lộ nháp trả lời giữa hai Sale trên cùng tab với dữ liệu giả. H2 bài thử tự đổi trạng thái tác vụ và dùng đối soát thủ công, chưa chứng minh số lần thực thi kênh, biên nhận từ connector hay khởi động lại. M1 kiểm thử chấp nhận thiếu bảo vệ bộ nhớ đệm Host và thiếu tổng thành viên khi kết xuất HTML. M2 dùng chung kho cookie và thiếu thử truy vấn quanh ID sau thu hồi. L1 đính chính: saveAlbum đã dùng no-store.
- Gemini `task_a1014fe11738` / `ctx_7e0bbdedf336` nhận sửa và thử lại, gồm cả bố cục 4 ảnh ngang Desk. Giữ tắt trích dẫn ra ngoài trên zalo_ctdozlite vì chưa hỗ trợ. Chờ review độc lập trước khi xét lại E. Chưa commit/PR hay triển khai.

## 29/12/2026 02:38 — E đã sửa, chờ kiểm lại

- Worker báo 242 pytest, 73 Rust và 8 ca Node đạt. Điều phối chạy lại `uv run --offline pytest -q tests/test_p04e_acceptance.py tests/test_p04_search_browser.py` với Chrome cô lập đạt 10/10, một cảnh báo Starlette. Đạt 73/73 Rust theo mục 2 tài liệu 94, 8/8 ca gửi, cú pháp JS, Ruff hai tệp routes và test E, git diff --check. Không cộng trùng các lượt.
- Kiểm thử dùng chung tab khi đổi Sale. Hai ca gửi độc lập dùng API cấp quyền thực thi và ghi nhận kết quả của Bridge với kênh giả. Một ca có phản hồi thành công, ca mất phản hồi giữ UNCERTAIN và từ chối cấp lại. Chưa chứng minh giao tin thật hoặc khởi động lại máy thật.
- Mã Git rút gọn của app.js `d493fe165486`, inbox.html `f88d38eacbcf`, routes_ops.py `ee510e42d5f0`, routes_desk.py `e9226066230c`, test_p04e_acceptance.py `b02293c8368e`, citilap_desk.rs `165c1c855546`, desk_zalo_chat_ui.rs `e4ec08e53236`, tài liệu 94 `15e3cb54009e`. Hai index trống. Reviewer ban đầu nhận `ctx_8e6b60b68417` để kiểm lại. Chưa duyệt mở thử, chưa commit/PR hoặc triển khai.

## 29/12/2026 02:45 — E đạt offline, PostgreSQL còn lỗi

- Reviewer `ctx_8e6b60b68417` APPROVE gói offline, HOLD mở thử và BLOCK triển khai. Tám mã Git khớp. Chạy lại 19 tệp pytest đạt 242, một cảnh báo, 8 bộ Rust đạt 73, Node đạt 8, cú pháp JS và Ruff đạt. Không có ca bỏ qua. Đã xác nhận H1/H2/M1/M2/L1. Kênh zalo_ctdozlite vẫn tắt trích dẫn ra ngoài.
- Điều phối chạy từ bridge `uv run --offline python (Join-Path $env:TEMP 'citilap_p04_pg16_run.py') tests/test_unified_inbox_p03_postgres.py tests/test_postgres_concurrency.py` trên PostgreSQL 16.16 thật, dữ liệu giả, container Docker tạm chỉ mở loopback, không gắn dữ liệu máy. Kết quả 38 đạt, 1 lỗi, 0 bỏ qua. test_pg_parallel_inbox_100_customers hết thời gian chờ QueuePool 30 giây (6 + 4 kết nối). Chưa xác định nguyên nhân. Đã dừng container tạm.
- Gemini `task_3f3d4ce323df` / `ctx_8a2b0a97699c` nhận bổ sung kiểm thử PG16 riêng P0.4 và phân tích lỗi tải. Chờ đánh giá độc lập. Còn thiếu kiểm tra Windows, tài khoản thử và Mini PC/LAN. Chưa commit/PR, chưa mở thử hay triển khai.

## 29/12/2026 03:08 — Gemini Neon tiếp quản điều phối, xác minh PG16 & đối chiếu baseline e6ebb58

- Phiên điều phối ChatGPT `cfe999a2-a931-409b-95c8-cf43fe38aece` thất bại lặp lại; Gemini Neon (Medium) tiếp quản điều phối và thực thi trong repo CitiLap Auto duy nhất, giữ nguyên `data/`, `profiles`, `secrets`, `data/brains/CitiLap Default` và gitlink `desk`.
- Điều phối chạy lại độc lập `bridge/tests/test_p04_postgres.py` (`git hash-object` `c33eee1b40dca3a8f39a37067f7b831952fc35d9`) qua runner PG16 tạm cô lập (`Ephemeral PostgreSQL 160016`, loopback, `--tmpfs`, `--rm`): đạt **4/4**, 0 lỗi, 0 bỏ qua, 1 cảnh báo Starlette (`6.24s`), container đã dừng. Không chạm `citilap-postgres` production DB.
- Đối chiếu lỗi tải trên worktree tách riêng sạch tại baseline `e6ebb58` (`%LOCALAPPDATA%\Temp\citilap-baseline-e6ebb58`, không chứa thay đổi P0.4): chạy `tests/test_postgres_concurrency.py` trên `Ephemeral PostgreSQL 160016` đạt **34 passed, 1 failed**, 0 skipped (`126.50s`), tái hiện y hệt `test_pg_parallel_inbox_100_customers` (`QueuePool limit of size 6 overflow 4 reached, timeout 30.00` tại `worker.py:914 -> _send_ready -> worker.py:2184 session.flush()`). Xác nhận đây là lỗi có sẵn từ baseline `e6ebb58`, không phải hồi quy P0.4; không chỉnh `pool_size` để che lỗi. Worktree tạm và container tạm đã dọn sạch.
- Đã cập nhật [tài liệu 95](95-p04-postgres.md). Đang gửi reviewer độc lập chỉ đọc Gemini Neon (Medium) thẩm định gói PG16 + phạm vi commit P0.4 trước khi đóng nhánh candidate / draft PR. **HOLD / NO-GO** cho kiểm thử vật lý Windows WebView2/DPI/IME, Mini PC/LAN, mở thử nội bộ, merge và deploy.

## 29/12/2026 03:11 — Reviewer độc lập APPROVE PG16, đóng scoped commit trên nhánh candidate

- Reviewer chỉ đọc độc lập Gemini Neon (Medium) (`task_a589c433a97e` / `ctx_fb3618d9d8bc`) **APPROVE** gói P0.4 PG16 (`test_p04_postgres.py` `c33eee1b40dca3a8f39a37067f7b831952fc35d9`, `ruff` 0 lỗi, chạy độc lập trên `Ephemeral PostgreSQL 160016` đạt **4 passed, 0 failed, 0 skipped, 1 warning in 7.46s**, container tạm đã dừng; xác nhận `worker.py`, `engine.py`, `db.py`, `test_postgres_concurrency.py` giữ nguyên so với `e6ebb58`).
- Kiểm tra trước CI ghi nhận: `node tests/check_inbox_send_races.mjs` đạt 8/8, `node tests/test_inbox_web_zalo_parity.mjs` đạt 17/17; riêng `node tests/check_inbox_state_races.mjs` (do sửa đổi có sẵn trong `.github/workflows/inbox-p03.yml` thêm vào trước P0.4A) chưa tương thích với tìm kiếm bất đồng bộ P0.4B và khóa nháp fail-closed P0.4E, nên **không** stage `.github/workflows/inbox-p03.yml` vào commit P0.4.
- Tách nhánh candidate `dot/unified-inbox-p04-candidate` từ `main` (`e6ebb58`), chỉ stage đích danh 26 tệp P0.4 Bridge/Web/Tests/Docs. Loại trừ hoàn toàn `data/`, `profiles`, `secrets`, `data/brains/CitiLap Default`, gitlink subrepo `desk`, và `.github/workflows/inbox-p03.yml`.
- Giữ nguyên cổng **HOLD / NO-GO** cho kiểm thử vật lý Windows WebView2/DPI/IME, Mini PC/LAN, tài khoản Zalo thật, production DB, mở thử nội bộ, merge và deploy.

## 29/12/2026 03:22 — PR #4 mở draft, sửa harness JS, thêm workflow CI P0.4 riêng & kiểm kê Desk native

- Draft PR #4 đã mở trên GitHub cho commit `6a48c980a283d555d663b905cfb9ccf562ef166e` (nhánh `dot/unified-inbox-p04-candidate` -> `main` `e6ebb58`).
- **Sửa harness `bridge/tests/check_inbox_state_races.mjs` (`7ab0cf232cd8cc8f475337433b7d26d569929646`):** Xác minh **0 lỗi sản phẩm** trong `app.js` (giữ nguyên hash đã duyệt `d493fe16548602b1d3b90520f44444cc7556bb1c`). Cả 3 lỗi trước đó đều do harness thiếu mock cho P0.4B async search (`POST /messages/search`, `GET /messages/around/{id}`, `AbortController`, `document.addEventListener`/`querySelector`) và P0.4E fail-closed draft (`data-actor-id`, `origin`, `sessionStorage`). Giữ nguyên toàn bộ assertion cũ, bổ sung khẳng định `POST` + `cache: "no-store"` + `around/2` và thêm ca mới xác nhận fail-closed khi thiếu `actorId`. Đạt **12/12 PASS** (`check_inbox_send_races.mjs` **8/8**, `test_inbox_web_zalo_parity.mjs` **17/17**, `node --check app.js` đạt).
- **Thêm workflow CI riêng `.github/workflows/inbox-p04.yml` (`526d41a150e204c71c0b499ef9f7dc9cc6525c5b`):** Giữ nguyên thay đổi có sẵn ở `.github/workflows/inbox-p03.yml` (không xóa/ghi đè/stage). Workflow mới chạy 3 job độc lập: `offline` (Ruff 16 tệp P0.4 + 17 tệp pytest), `postgres` (service `postgres:16` cô lập + `tests/test_p04_postgres.py` + kiểm tra JUnit đúng 4 ca, 0 skip/fail/error), `browser-node` (3 bộ Node JS + Ruff + 3 tệp pytest Playwright Chromium: chạy cục bộ đạt **12 passed, 0 failed, 0 skipped, 28.47s**).
- **Review chỉ đọc độc lập (`task_126898371ab1` / `ctx_051c772a0ea2`):** Gemini Neon (Medium) **APPROVE** cả `check_inbox_state_races.mjs` và `inbox-p04.yml`, xác nhận chạy lại độc lập `12/12` + `8/8` + `17/17` Node, `node --check`, YAML parse, Ruff 16 tệp (`0` lỗi), `app.js` không đổi và `inbox-p03.yml` / `desk` / `data/brains/CitiLap Default` không bị chạm.
- **Kiểm kê `desk/` native (`2bc6653` + 8 tệp sửa cục bộ) & tách patch cô lập ngoài repo Bridge:**
  - Phần đã review/APPROVE trong P0.4C/E (3 tệp: `src/citilap_bridge.rs` `a792ba140d8d`, `src/gui/citilap_desk.rs` `165c1c855546`, `tests/desk_zalo_chat_ui.rs` `e4ec08e53236`) xuất ra `desk-p04-reviewed-only.patch` (SHA-256 `B1F1618F41A931B4D3C6EA0224591792BBB6FE1CDA5035815631C8BE3E30F054`).
  - Phần có sẵn trước P0.4 chưa qua review độc lập riêng (5 tệp: `src/api_mcp.rs`, `src/background_accounts.rs`, `src/chat.rs`, `src/gui.rs`, `tests/api_mcp_regressions.rs`) xuất ra `desk-pre-p04-unreviewed.patch` (SHA-256 `BA265E0224195002E87EF314FD042A6E276C4A45D0724ABE3E776D109CED4FF4`).
  - **Không** stage/push gitlink `desk` vào PR #4 và **không** push/merge subrepo `desk` khi chưa có phê duyệt và xác minh remote riêng.
- **Ghi chú kế hoạch nghiên cứu riêng lỗi baseline `QueuePool` (`test_pg_parallel_inbox_100_customers`, ngoài PR #4):** Không tăng `pool_size` để che lỗi. Kế hoạch tách riêng cho đợt concurrency sau: (1) đo số kết nối DB đang mượn đồng thời trong `process_connector_conversations_parallel`, (2) tách hoặc giới hạn pha kiểm tra/ghi DB của `_prepare_connector_reply` so với `_send_ready` (`worker.py:2184`) để luồng chính không bị đói kết nối khi 20 worker cùng tranh chấp hàng `Account` trên pool `6+4`, (3) kiểm lại trên PG16 cô lập mà không nới `pool_size` trong fixture.
- **Cổng HOLD / NO-GO giữ nguyên:** Chưa kiểm chứng vật lý Windows WebView2/DPI/IME, Mini PC/LAN, tài khoản Zalo thật hay production DB; **không mở thử nội bộ, không merge, không deploy**.

## 29/12/2026 03:38 — Khắc phục 4 lỗi CI GitHub Actions (run 52378049550) trên PR #4

- Kết quả GitHub Actions run `52378049550` trên commit `ed8b153`: `postgres` PG16 và `browser-node` (Windows + Ubuntu) đều **PASS** (3/5 jobs). `offline` Windows FAIL (`237 passed, 1 failed`: `test_p1_same_scope_three_pages_counts_order_and_group_identity` -> `503 ADMIN_AUTH_NOT_CONFIGURED`); `offline` Ubuntu FAIL (`233 passed, 4 failed, 1 skipped`: cùng lỗi `503`, `test_p04c_f02_f03_f04_web_browser_group_header_albums_quote_middle_and_acl_download` thiếu Chromium trong job `offline`, và 2 ca Win32/`WindowsPath` trong `test_ctdozlite.py`).
- **Phân biệt baseline & khắc phục (không giảm assertion, không xóa coverage):**
  1. `bridge/tests/test_p01_parity_ack_and_preview.py` (`dfa54e83424b`): lỗi có sẵn từ baseline `e6ebb58` (thiếu `admin_api_token` trên runner không có `.env`) -> bổ sung `monkeypatch.setattr(settings, "admin_api_token", "offline-p1-scope")` (test-only, không chạm secret thật).
  2. `.github/workflows/inbox-p04.yml` (`0a49c1c18bc5`): tách duy nhất 1 ca trình duyệt (`-k "not _web_browser_"`) khỏi job `offline` sang job `browser-node` (chạy trên cả Windows và Ubuntu đã cài Playwright Chromium). Giữ nguyên `.github/workflows/inbox-p03.yml` chưa stage.
  3. `bridge/tests/test_ctdozlite.py` (`3d66e414e8b5`): lỗi có sẵn từ baseline `e6ebb58` trên Linux -> gắn `@pytest.mark.skipif(sys.platform != "win32", ...)` cho `test_start_focuses_existing_window_and_routes_flash_message` và `test_focus_existing_ctdozlite_window_win32_safety` (vẫn chạy và đạt đầy đủ trên Windows CI, skip rõ ràng trên Ubuntu Linux CI).
- **Xác minh cục bộ (với `ADMIN_API_TOKEN=""`):** YAML `['offline', 'postgres', 'browser-node']`, Ruff `0` lỗi, `offline` đạt **237 passed, 1 deselected, 0 failed, 0 skipped** (`166.77s`), `browser-node` đạt **13 passed, 0 failed, 0 skipped** (`30.23s`).
- **Review chỉ đọc độc lập (`task_e3ce6d1ca668` / `ctx_868fbda44b80`):** Gemini Neon (Medium) **APPROVE** cả 3 tệp (0 phát hiện; chạy lại độc lập `3 passed, 0 skipped` với `ADMIN_API_TOKEN=""`, `1 passed` ca browser P0.4C, Ruff `0` lỗi, YAML hợp lệ, `inbox-p03.yml` / `desk` / `data/brains/CitiLap Default` không đổi).
- Đã commit và push có phạm vi lên `origin/dot/unified-inbox-p04-candidate` để Dot kiểm lại CI GitHub trên PR #4. Giữ nguyên cổng **HOLD / NO-GO** cho Windows vật lý, Mini PC/LAN, Zalo thật, production DB, mở thử, merge và deploy.

## 29/12/2026 04:05 ICT — Đối chiếu sau khi tiếp quản lại

- [Bridge PR nháp #4](https://github.com/longnguyen1009/citilap-auto/pull/4) trỏ tới `94d7e170aad4b8ce1aed241e4ace425b2ebe01ca`. [P0.4](https://github.com/longnguyen1009/citilap-auto/actions/runs/52380795825) và [P0.3](https://github.com/longnguyen1009/citilap-auto/actions/runs/52380795859) đạt. [P0.2](https://github.com/longnguyen1009/citilap-auto/actions/runs/52380795864) lần đầu lỗi managed_headless.rs dòng 238, nhận 0 thay vì 1 tin sau 80 ms. Đã yêu cầu chạy lại job lỗi trên cùng SHA.
- Kiểm lại độc lập bằng runner PG16.16 tạm ở mục 02:45 với `tests/test_p04_postgres.py` đạt 4/4, không bỏ qua. Checkout riêng sạch `e6ebb5830023fc2dcc6a091e248b63426439fe16` chạy riêng test_pg_parallel_inbox_100_customers lỗi tại dòng 857 của test_token_optimized_parallel_architecture.py (85 so với 100, 222,17 giây). Lượt này chạy cùng lúc build Rust, không tái hiện đúng thông báo QueuePool lần trước. Không dùng thời gian này để đánh giá hiệu năng.
- [PR nháp #5 riêng](https://github.com/longnguyen1009/citilap-auto/pull/5) tại `d9b2957236047107581c0e47f0ac6594eb6a73a3` chuyển kiểm tra phát sự kiện sau khi trả kết nối. Trên checkout riêng đạt 2/2 ca tải 100 khách và test_pg_desk_sync_broadcast_no_nested_pool_deadlock_on_single_connection_pool, 34 ca không chọn. Không tăng pool. Các container thử đã dừng. PR #4 không chứa sửa đổi #5.
- [Desk PR nháp #1](https://github.com/longnguyen1009/ctdozlite/pull/1) tại `31167bba950f087dbff175e29881c7be18d02721` từ `2bc6653`, chỉ ba tệp ở mục P0.4C/E. Giữ hàm group_avatar_for_push ở mức riêng tư như bản gốc, không đưa thay đổi phục vụ năm tệp ngoài phạm vi. Không đổi gitlink Bridge. Build sạch cần thêm CMake của Visual Studio vào PATH tiến trình. 8 bộ Rust mục 2 tài liệu 94 cùng managed_headless đạt 78/78, 6 bộ của job rust-managed đạt 45/45 có trùng ca, chạy riêng managed_inbound_connect_disconnect_persist_and_dedup đạt 10/10. Đạt 13 quy tắc và 8 test kiểm tra quy tắc. Chưa thấy GitHub Actions riêng cho Desk.
- Chưa đủ log xác định nguyên nhân phiên shell cũ bị ngắt. Không có bằng chứng hết quota. HOLD mở thử, NO-GO triển khai. Còn Windows DPI/IME, WebView2, Mini PC/LAN và chạy nền khi đóng Desk. Không dùng hồ sơ Zalo, không merge hoặc deploy.

## 04:07 ICT — Xác nhận lỗi QueuePool trên baseline

Chạy riêng lần hai sau khi build Rust kết thúc, cùng checkout sạch e6ebb58, cùng PostgreSQL 16.16 tạm. Đặt `PYTEST_ADDOPTS=-k test_pg_parallel_inbox_100_customers --tb=short` cho tiến trình kiểm thử tệp tests/test_postgres_concurrency.py. Kết quả 1 lỗi, 34 ca không chọn, 98,36 giây. Đã tái hiện đúng QueuePool 6 + 4, timeout 30 giây trong _send_ready qua worker.py dòng 914. Đã dừng container. Lỗi tồn tại trước P0.4. Hai ca trên PR #5 đạt riêng, chưa gộp vào PR #4.

## 04:11 ICT — Kiểm tra bản Desk tách riêng

Gemini Neon Medium nhận review chỉ đọc `ctx_ca1a6e30ce4e` trên đúng commit 31167bb trong clone riêng. Job rust-managed của PR #4 vẫn đang chạy lại tại lần kiểm tra gần nhất. Chưa có kết quả Actions của Desk #1. Giữ bản ghi tiếp quản cục bộ để không thay SHA đang kiểm thử.

## 04:14 ICT — Desk #1 được duyệt offline

- Reviewer `ctx_ca1a6e30ce4e` APPROVE đúng ba tệp ở 31167bb, đạt 78/78 Rust, 13/13 quy tắc và 8/8 test quy tắc. Bản Desk chỉ hiển thị dữ liệu Bridge cung cấp. Chưa chứng minh nguồn đẩy có đủ dữ liệu. Ảnh nhóm cũ thiếu UID xác thực không được ghép.
- Gemini `ctx_ad0cbf18628e` nhận bổ sung test giao diện dùng dữ liệu Bridge, xử lý khoảng trắng trong biệt danh và dấu phân cách thừa. Chỉ sửa ở clone riêng, chưa cập nhật PR. Hai job rust-managed của Bridge #4 và #5 còn chạy tại lần kiểm tra 04:13, PostgreSQL và các job offline P0.2 đã đạt. HOLD mở thử, NO-GO triển khai.

## 04:17 ICT — CI Bridge đạt, Desk chờ review phần bổ sung

- Đã xác nhận cả bốn job P0.2 của [PR #4](https://github.com/longnguyen1009/citilap-auto/actions/runs/52380795864) và [PR #5](https://github.com/longnguyen1009/citilap-auto/actions/runs/52384602830) đều đạt, kể cả rust-managed sau khi chạy lại. Chưa xác định nguyên nhân lần lỗi đầu.
- Clone Desk riêng có hai thay đổi chưa commit sau 31167bb, citilap_desk.rs `48c0764a32ce` và desk_zalo_chat_ui.rs `05baa070d754`. Điều phối chạy lại 9 bộ Rust đạt 79/79, gồm test hiển thị tiêu đề nhóm từ Bridge. Đã giao reviewer ban đầu `ctx_73adc6e3f465` kiểm lại trước khi cập nhật PR #1. Chưa thấy CI riêng cho Desk. HOLD mở thử và NO-GO triển khai.

## 04:18 ICT — Đã cập nhật Desk PR nháp #1

- Reviewer `ctx_73adc6e3f465` APPROVE cả ba điểm bổ sung. Đối chiếu đúng hai mã tệp trước commit. [Desk #1](https://github.com/longnguyen1009/ctdozlite/pull/1) trỏ tới `4075332ab7955c8497459f1adf349d3fa310c22d`, tổng cộng ba tệp so với 2bc6653. Đạt 79/79 Rust, 13/13 quy tắc và 8/8 test quy tắc trong clone riêng. Chưa thấy Actions riêng của Desk. Chỉ kiểm tra phía hiển thị dữ liệu từ Bridge.
- GitHub xác nhận [Bridge #4](https://github.com/longnguyen1009/citilap-auto/pull/4) tại 94d7e17 đạt P0.2, P0.3 và P0.4. [QueuePool #5](https://github.com/longnguyen1009/citilap-auto/pull/5) tại d9b2957 đạt P0.2. Ba PR đều mở dạng nháp. Không thay gitlink hay stage thay đổi ở hai cây gốc. Chưa kiểm chứng tổ hợp ba nhánh trên máy thật. Giữ HOLD mở thử và NO-GO triển khai.

## 29/12/2026 04:57 ICT — Nghiệm thu kết hợp, chỉ dữ liệu tổng hợp

- [Bridge #4](https://github.com/longnguyen1009/citilap-auto/pull/4) tại `94d7e170aad4b8ce1aed241e4ace425b2ebe01ca` trong checkout tạm. Từ [#5](https://github.com/longnguyen1009/citilap-auto/pull/5) tại `74de7fab73faa952fb5ad2ac45560dc9f2c8d9a2` chỉ áp dụng `bridge/app/core/desk_sync.py` và `bridge/tests/test_postgres_concurrency.py`. Hai tệp khớp chính xác #5, kể cả dòng trống cuối tệp test. SHA-256 pg.patch `65404E145B1855E7940266FE6463CBF469021A3411E3F2AECFCAA7F7E1C3D50E`. Không thay main hoặc PR Bridge.
- PostgreSQL 16.16 tạm, loopback, tmpfs, đã dừng. pg.xml ghi 6 đạt, 0 lỗi, 0 bỏ qua, 34 không chọn. Gồm 4 ca P0.4, 100 khách với 20 worker và pool 6+4 giữ nguyên (19,29 giây), kiểm tra chống kẹt với một kết nối. Không coi đây là cam kết hiệu năng thực tế.
- 19 tệp theo mục 2 tài liệu 94 đạt 242/242 trên SQLite và Chrome cô lập, một cảnh báo Starlette. Lượt đầu 239 đạt, 3 lỗi. Bổ sung đúng data/sample_catalog.csv (blob 627522641994219cc5d50ec9f1474d4bafd29637) từ chính checkout vì sparse checkout thiếu fixture cho hai ca. Ca F03/F04 lỗi click nút tải cũ bị tách khỏi DOM trong lúc build, đạt khi chạy lại toàn bộ và thêm 3 lượt riêng không đổi timeout. Chưa loại trừ lỗi không ổn định. Node đạt 12 + 8 + 17, cú pháp JS đạt.
- [Desk #1](https://github.com/longnguyen1009/ctdozlite/pull/1) tách riêng tại `4075332ab7955c8497459f1adf349d3fa310c22d`. Chạy cargo build --locked --offline --release --bin citilap-desk trong clone tạm. Lưu bản build trước khi Cargo biên dịch lại cho test. Không chạy ứng dụng. Đạt 79/79 test Rust Release, 13/13 quy tắc, 8/8 test quy tắc. Có cảnh báo biên dịch. Probe riêng lấy JSON danh sách và chi tiết của hai quyền Sale từ Bridge TestClient, đọc đủ bốn đối tượng bằng DeskThread và xác minh nhãn egui, tên, 25 thành viên, biệt danh và quyền che số. Không chứng minh đồng bộ nguồn Zalo hay hai máy thật.
- Artifact tại `C:\Users\Admin\Desktop\CitiLap-Acceptance-20261229-0430\`. Tệp `citilap-desk-4075332-offline.exe` SHA-256 `7A5744ADB4D6AC5FA7E4C8229C68EBC674FD30B34782CD66C2F592C041166FA4`. Có log, JUnit, mã probe và manifest SHA256SUMS.txt. Không sử dụng thay binary vận hành.
- Gemini Neon Medium `ctx_fdadcf8bc413` APPROVE blob `1e31eacd129ebad54709dca76dd0297a7f7accf2`, kiểm lại 79/79 và các quy tắc bằng Windows PowerShell. Đã đẩy duy nhất `.github/workflows/desk-native-offline.yml` qua commit `d08408589a13a51d2a1459b6515da935051afdde` trên Desk #1 hiện có. [Run 52391735828](https://github.com/longnguyen1009/ctdozlite/actions/runs/52391735828) đạt trên windows-latest, 79/79 qua chín bộ, 0 bỏ qua.
- [Workflow Linux có sẵn](https://github.com/longnguyen1009/ctdozlite/actions/runs/52391735627/job/162058006542) lỗi E0382 tại src/gui/citilap_desk.rs dòng 17274. Biến child đã chuyển vào closure tại dòng 17265 và bị dùng lại. Các dòng này thuộc 48a43ad, tổ tiên của 2bc6653. Không sửa ngoài phạm vi. CodeQL đang chạy lúc kiểm tra. Chưa thể coi toàn bộ PR Desk đã xanh.
- HOLD mở thử và NO-GO triển khai theo 86–88. A01–A02 còn kiểm tra cửa sổ Windows/WebView2, DPI 100/125/150%, IME và clipboard. A04/F09 cần Mini PC với Desk đóng, kết nối lại và khởi động lại. A05–A10, A14–A16 và F06–F07 cần tài khoản thử được phép, hai Sale qua LAN, quyền, tệp, mốc đọc và biên nhận thực tế. Trích dẫn ra ngoài trên zalo_ctdozlite vẫn tắt. F08/F10 và các cổng P1/P2 chưa được nghiệm thu toàn diện. Không dùng phiên Zalo thật, không merge, không triển khai.
