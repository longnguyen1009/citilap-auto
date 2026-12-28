# CitiGroup và Desk – kiểm tra theo từng gói

Ảnh Desk 12:56 do Long mô tả chỉ gợi ý tình huống cần tái hiện. Không có cặp ảnh gốc trong lượt này để đo lại. Hai đường dẫn đang chạy là desk/target/release và data/Desk-Release-20261227-1941. Không thay tệp, chạy thử trên hồ sơ đang dùng hay suy ra độ trễ đồng bộ từ hai ảnh. Đối chiếu docs/69, 72, 77–81 và mã hiện tại với dữ liệu giả.

| Gói | Điều kiện nghiệm thu | Trạng thái |
|---|---|---|
| P0 | Đúng người gửi, quyền ảnh, mention, ghim và trích dẫn | Gemini duyệt, chạy lại cùng kết quả, 0 lỗi |
| P1 | Bố cục, mật độ, thao tác nhanh và nháp ở 4 chiều rộng × 3 DPI × 2 giao diện | Gemini duyệt sau sửa tương phản, 40/40, 0 lỗi |
| P2 | Ảnh, album, chú thích, cảm xúc, thử lại an toàn | Gemini duyệt lại 70/70, 0 lỗi |
| P3 | Thẻ theo quyền, ghi chú, CRM và định danh khách/đơn | Gemini duyệt lại 89 Desk, 45 Bridge, 0 lỗi |
| P4 | Host và Sale cùng phạm vi, phân trang, SSE, quyền, an toàn và tương thích cũ | Gemini duyệt lại 144 Desk, 52 Bridge, 0 lỗi |
| P5 | Ma trận cuối, bản Release cách ly và SHA256, không triển khai | Gemini Neon Medium duyệt offline, 0 phát hiện |

Mỗi gói cần Gemini Neon Medium đọc độc lập và chạy lại trước khi chuyển tiếp. Giữ nguyên phiên Zalo, dữ liệu, dịch vụ, nháp và các thay đổi ngoài phạm vi. Không gửi tin, tạo đơn thật hay tự thử lại UNCERTAIN.

## P0 – danh tính và trích dẫn

- Mẫu parity82 tái hiện tên cũ trong trích dẫn dù đã tải bản gốc của Mai Anh, mention bị tách ở khoảng trắng sau emoji và thiếu ảnh thành viên khi có ID khớp. Bridge thiếu ảnh ở phản hồi có quyền.
- Desk ưu tiên tác giả có tên hợp lệ từ bản gốc đã tải, đọc vị trí UTF-16 cho cả tên nhiều từ, giữ mention khi nhập lịch sử và chỉ gom tin nhóm có cùng ID hợp lệ. Ghim đếm trên tin đã tải còn hiệu lực. Kiểm tra lại nhảy qua trang, quay về và thu hồi bằng các ca sẵn có.
- Ảnh từ thành viên nhóm Zalo đã biết, khớp ID số và CDN hợp lệ. Kiểm tra quyền tệp và phạm vi tài khoản, dùng chữ đại diện khi thiếu dữ liệu. Mẫu 61002 nhận ảnh muộn, 61001 từ chối ảnh khác ID, 61003 kiểm tra REST và SSE hạn chế. Không gọi CDN hoặc xác nhận ảnh thật từ nhà cung cấp.
- Desk 47/47, Bridge 24/24, Ruff đạt, bất biến 13/13 và kiểm tra quy tắc 8/8. SSE dùng dữ liệu giả. Chưa nghiệm thu Windows, LAN hay hồ sơ thật.

```powershell
# desk
cargo test --offline --locked --target-dir target --no-fail-fast --test desk_chat_fidelity_regressions --test desk_p1_1_chat_fidelity --test desk_zalo_chat_ui --test desk_p1_list_replay --test zalo_push_queue_regressions
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
# bridge
uv run --offline --no-sync pytest -q --tb=short tests/test_p1_1_zalo_chat_fidelity.py tests/test_zalo_desk_parity_p0_p1.py tests/test_phase11_permissions_and_cache_safety.py
uv run --offline --no-sync ruff check app/api/routes_desk.py app/connectors/ctdozlite.py app/connectors/zalo_mcp.py app/core/desk_sync.py app/core/desk_collab.py app/core/message_parity.py tests/test_p1_1_zalo_chat_fidelity.py
```

## P1 – bố cục và mật độ

- Trước sửa ở 1600 × 760, khung tin x=310..1270, cộng lề 10 mỗi bên cho tỷ lệ 18,75 / 61,25 / 20 khi mở CRM. Sau sửa x=426..1174, tỷ lệ 26 / 48 / 26. Thu cửa sổ xuống 1280 cho khoảng 27 / 46 / 27. Hai thanh bên vẫn kéo được trong khoảng co giãn mới, có giới hạn theo chiều rộng. CRM đóng và ngăn nổi giữ thao tác cũ.
- Giảm đệm dọc tiêu đề, bong bóng văn bản và khung soạn 2 điểm mỗi phía, giảm khoảng giữa các cụm 2 điểm. Vùng tin Host sáng 1600 tăng từ 392 lên 399 điểm. Giữ chỗ cho cảnh báo gửi ở Sale và xuống dòng. Kiểm tra vùng tin rộng, cao, vị trí nút, tin cuối, nháp chat và ghi chú riêng.
- docs77_same_sale_host_client_layout_matrix chạy 96 trạng thái egui trên 480/880/1280/1600 × 100/125/150% × sáng/tối × Host/Client × chat/ghi chú. Đo từ màu sRGB mặc định trong theme.rs cho chữ tin đến/đi, thông tin phụ và nút chính, tỷ lệ thấp nhất sáng 4,75:1, tối 5,17:1. Chưa đo trên màn hình Windows hay bảng màu tùy chỉnh.
- Gemini chạy lại 40/40 và 96 trạng thái, phát hiện riêng nút “Lưu ghi chú” dùng chữ trắng trên nền vàng ở chế độ tối. Tái hiện bằng màu chữ trong lệnh vẽ egui. Chọn đen hoặc trắng theo độ tương phản của nền cảnh báo, giữ màu vàng để phân biệt ghi chú. Với nút bật và màu mặc định, tối tăng từ 1,67:1 lên 12,58:1, sáng giữ 5,43:1. Kiểm tra màu chữ trong cả 48 trạng thái ghi chú.
- 40/40 Desk, 13/13 bất biến, 8/8 quy tắc. Trung vị 5 lần chạy chuỗi 5 click mô phỏng đóng/mở CRM, danh sách, quay lại, mở ngăn CRM là Host 28,389 ms và Client 24,026 ms. Đây là thời gian xử lý egui, chưa đo thao tác người dùng thực.

```powershell
# desk
cargo test --offline --locked --target-dir target --no-fail-fast --test desk_p2_1_layout_and_crm --test desk_layout --test desk_zalo_chat_ui --test desk_chat_fidelity_regressions -- --nocapture
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
```

## P2 – ảnh và cảm xúc

- Trước sửa, ảnh đã nạp vẫn hiện [Hình ảnh] và chuỗi ba ảnh có nhãn giả ở đầu, chú thích ở cuối bị tách thành 2 + 1. Desk dùng chung cách loại tiền tố [Hình ảnh] và [Photo] khi nhận diện chú thích album và vẽ ảnh. Giữ nguyên chữ ở giữa câu, nhãn khi thiếu nguồn ảnh và dữ liệu gốc.
- Trước đây chỉ tin đầu cụm được đọc cảm xúc. Nay hiển thị theo từng tin còn hiệu lực với số thứ tự ảnh trong cụm, biểu tượng, tên và số lượt. Biểu tượng chưa có tên dùng nhãn Cảm xúc. Kiểm tra ảnh 2 có hai lượt thích, mở đúng ảnh thứ hai và thứ tự cả ba URL. Kiểm tra lưới 2/4/9/20 ảnh, mở rộng và thu gọn.
- Gemini phát hiện bấm thử lại ô ảnh lỗi trong album đồng thời mở trình xem. Tái hiện với album hai ảnh rồi sửa để chỉ tải lại ảnh đó. Kiểm tra cả ảnh đơn và album không mở trình xem khi thử lại. Ô +5 chỉ mở rộng album, không thử lại ảnh lỗi nằm dưới nhãn. Sau phản biện của Gemini, sửa mẫu thử nhầm chỉ số 14 thành shown − 1 = 15 (16 ô cho 20 ảnh). Kiểm tra nhãn Thử lại vắng mặt trước khi mở rộng và xuất hiện đúng một lần sau đó.
- Desk 70/70, bất biến 13/13, quy tắc 8/8. p2_failed_image_needs_manual_retry_and_uncertain_draft_stays_locked kiểm tra không tự tải lại ảnh lỗi, bấm thử lại chỉ phát một FetchImage, không SendMessage và giữ khóa nháp. Chưa xác minh CDN, trình đọc màn hình, font emoji Windows hay nhà cung cấp thật.

```powershell
# desk
cargo test --offline --locked --target-dir target --no-fail-fast --test desk_zalo_chat_ui --test desk_ctdozlite_ux --test desk_chat_fidelity_regressions --test desk_p1_1_chat_fidelity --test desk_safety --test desk_p2_1_layout_and_crm
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
```

## P3 – thẻ nhanh và định danh CRM

- Tái sử dụng thẻ màu gần ô soạn, kiểm tra quyền gửi, phạm vi, kết nối và bootstrap. Bài p2_tag_strip_requires_send_scope_and_online_bootstrap kiểm tra thêm/gỡ, nháp và lệnh gửi. Giữ phím tắt, ghi chú riêng và nút CRM. Không thay cách nhận diện qua tên.
- Mẫu GROUP tái hiện nút chốt đơn, API nhận đơn nháp HTTP 200, Customer 360 lấy số từ tin thành viên, và phản hồi chi tiết chứa hồ sơ cũ. Desk ẩn công cụ định danh và chốt đơn ở nhóm, giữ thẻ, nháp, ghi chú và hướng dẫn sang chat riêng. Bridge từ chối đơn nháp và kết quả bán hàng nhóm (409), loại nhóm khỏi liên kết và ngữ cảnh bán hàng, không quét điện thoại thành viên. Không sửa dữ liệu cũ.
- Dựa vào ConversationContext.peer_kind GROUP, kể cả bản ghi mới chưa flush khi thu số điện thoại. Kiểm tra liên kết VERIFIED cũ, cùng mã đơn và nhóm còn hồ sơ. Chưa xác minh hội thoại cũ thiếu metadata nhóm từ nhà cung cấp. Không có đối chiếu bằng dữ liệu thật.
- Desk 58/58, bất biến 13/13, quy tắc 8/8. Bridge có một lần Playwright quá 5 giây khi chờ nút cập nhật giá ở hội thoại cá nhân trong bộ giả lập. Chạy lại nguyên bộ đạt 44/44, Ruff đạt.
- Sau review Gemini, xác nhận nhóm giữ được serial với HTTP 200 và nút lập đơn trong kho vẫn hiện. Bridge nay trả 409 GROUP_NOT_CUSTOMER, không tạo giữ chỗ. Desk kiểm tra quyền gửi, tài khoản, trạng thái kết nối và bootstrap trước khi cập nhật kết quả, lưu ghi chú ở cả hai vị trí và chọn SKU lập đơn. Không dùng quyền gửi thay cho quyền liên kết. Sáu tình huống egui kiểm tra hội thoại thường, nhóm, thiếu quyền, sai tài khoản, ngoại tuyến và chưa bootstrap.
- Playwright lặp lại lỗi chờ nút trong lần chạy mở rộng và khi chạy riêng. Bổ sung kiểm tra HTTP 409 khi xác nhận giá cũ, chọn đúng điều khiển bằng thuộc tính xác nhận, giữ hạn chờ 5 giây. Đạt hai lần chạy riêng. Chưa xác định nguyên nhân gián đoạn và không sửa logic giá.
- Bộ mở rộng sau sửa đạt Desk 89/89, Bridge 45/45, Ruff đạt, bất biến 13/13 và quy tắc 8/8.

```powershell
# desk
cargo test --offline --locked --target-dir target --no-fail-fast --test phase13_customer_360 --test phase15_in_context_sales_tools --test desk_p2_1_layout_and_crm --test desk_zalo_chat_ui --test desk_p3_1_host_client_separation --test desk_p1_list_replay --test desk_safety --test desk_ui_transport_regressions
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
# bridge
uv run --offline --no-sync pytest -q --tb=short tests/test_phase13_authorized_customer_360.py tests/test_phase15_in_context_sales_tools.py tests/test_p2_1_sale_layout_and_crm.py tests/test_phase11_permissions_and_cache_safety.py tests/test_closing_suite_v22.py tests/test_phase12_sale_inbox_ux.py::test_phase12_tags_and_internal_notes_never_send_customer_messages tests/test_p1_1_zalo_chat_fidelity.py tests/test_phase17b_and_p1_serial_deposit.py::test_p1_serial_reservation_exclusivity_expiry_and_cancel_release
uv run --offline --no-sync ruff check app/api/routes_desk.py app/autosale/identity_links.py app/autosale/closing_suite.py app/autosale/sales_tools.py tests/test_phase15_in_context_sales_tools.py
```

## P4 – tích hợp, phân quyền và phục hồi

- Cùng SALE, tài khoản và dữ liệu giả trên Host/Client. Mẫu 135 hội thoại tải 60 + 60 + 15. Ngắt kết nối sau msg11, nhận lại msg12 trùng trong delta, kết thúc đúng bốn tin 11–14. Kiểm tra ID, tên, URL ảnh từng thành viên và trích dẫn từ msg14 về msg11, giữ nháp, thứ tự, chưa đọc và không tự gửi. Mở rộng kiểm tra thẻ, ghi chú, quyền lập đơn cho cả hai chế độ với sáu tổ hợp mỗi bên.
- Ma trận ban đầu có một lỗi Bridge. Mẫu ACL cũ kỳ vọng hồ sơ và bài đăng liên kết của cá nhân trong nhóm. Tách cùng dữ liệu thành PERSON và GROUP, tái hiện Web CRM vẫn trả hồ sơ cũ cho nhóm. Sửa get_customer_profile_for_inbox. Kiểm tra nhóm không nhận hồ sơ hay bài đăng liên kết, cá nhân vẫn có dữ liệu theo quyền, cả hai giữ ghi chú và kiểm tra che số, tệp, trích dẫn và SSE.
- Desk 144/144, bất biến 13/13, quy tắc 8/8, Bridge 51/51, Ruff đạt. Gồm trang cũ trả chậm, vị trí cuộn, SSE dự phòng, tràn, 20 vòng kết nối lại giả, thu hồi phiên thử, STOP_ALL, HUMAN_ACTIVE, UNCERTAIN, giải mã DTO cũ và hàng đợi giả lập. Không chứng minh đồng bộ hai máy, độ trễ mạng, PostgreSQL, máy khách cũ thật hoặc phát lại tệp hàng đợi của phiên thật. Không kết luận mất đồng bộ từ ảnh khác thời điểm.
- Sau review, kiểm tra bổ sung phát hiện số trong tên tác giả và tệp trong ghi chú. Dùng chung bộ lọc cho tác giả và nội dung khi lấy chi tiết, thêm ghi chú và ensure-thread. Kiểm tra HTTP trực tiếp cho chi tiết và thêm ghi chú. Nhánh ensure-thread dùng cùng hàm, chưa có mẫu Host hạn chế đọc ghi chú riêng.
- Web trả 409 trước khi lưu hoặc làm mới hồ sơ GROUP. PERSON che số và tệp cả khi lưu, xung đột và làm mới (hàm làm mới giả lập). Chạy lại Bridge mở rộng 52/52, Ruff đạt. Desk giữ nguyên sau lần kiểm tra 144/144.

```powershell
# desk
cargo test --offline --locked --target-dir target --no-fail-fast --test phase13_customer_360 --test phase15_in_context_sales_tools --test desk_p2_1_layout_and_crm --test desk_zalo_chat_ui --test desk_p3_1_host_client_separation --test desk_p1_list_replay --test desk_safety --test desk_ui_transport_regressions --test desk_chat_fidelity_regressions --test desk_p1_p2_sync --test zalo_push_queue_regressions --test phase11_permissions_and_cache_safety --test citilap_multisale_sync_cache
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
# bridge
uv run --offline --no-sync pytest -q --tb=short tests/test_p3_3_replay.py tests/test_phase17a_web_sale_rbac.py tests/test_phase11_permissions_and_cache_safety.py tests/test_realtime_omnichannel_and_preapproved_post.py::test_sse_overflow_resync_and_cancel tests/test_realtime_omnichannel_and_preapproved_post.py::test_idle_sse_does_not_occupy_executor tests/test_p1_1_zalo_chat_fidelity.py tests/test_zalo_desk_parity_p0_p1.py tests/test_phase15_in_context_sales_tools.py::test_group82_no_group_order_or_outcome tests/test_phase15_in_context_sales_tools.py::test_group82_pending_context_and_legacy_link tests/test_phase12_sale_inbox_ux.py::test_phase12_tags_and_internal_notes_never_send_customer_messages tests/test_desk_bridge_contract.py::test_suggest_ai_dify_releases_lock_rechecks_versions_and_preserves_human_active tests/test_desk_p3_media_private.py::test_p3_private_reply_full_lifecycle_retry_uncertain_conn_id_and_stop_all tests/test_dispatch_review_guards.py tests/test_dispatch_cached_state.py tests/test_javis_inbox_integration.py::test_inbox_api_delta_sync_guided_draft_profile_yield_and_private_reply
uv run --offline --no-sync ruff check app/api/routes_desk.py app/autosale/identity_links.py app/autosale/closing_suite.py app/autosale/sales_tools.py tests/test_phase15_in_context_sales_tools.py app/autosale/inbox_pro.py tests/test_zalo_desk_parity_p0_p1.py app/api/routes_ops.py
```

## P5 – ma trận nghiệm thu cuối

Các hàng ghi bằng chứng cục bộ từ mã hiện tại. Tổng P5 dùng hợp các bài kiểm tra của năm gói, mỗi bài tính một lần. Các số P0–P4 là kết quả tại thời điểm duyệt từng gói.

| Phạm vi | Bằng chứng kiểm tra được | Cần môi trường cách ly để xác nhận thêm |
|---|---|---|
| P0 | ID thành viên và quyền ảnh qua REST, SSE giả và lệnh lấy ảnh. Mention UTF-16, ghim trong trang đã tải, trích dẫn, nhảy và quay lại, thu hồi | CDN, lịch sử do nhà cung cấp thực trả về, font và ảnh dự phòng trên Windows |
| P1 | 96 trạng thái egui, 26/48/26 khi mở CRM ở 1600, nháp và vị trí cuộn qua chuyển màn hình | DPI Windows, IME, phối màu tùy chỉnh, thao tác người thật và đối chiếu cùng dữ liệu với Pancake |
| P2 | Ảnh đơn, album, chú thích, cảm xúc, thử tải lại đúng ô, không gửi lại UNCERTAIN | Trình đọc màn hình, phông emoji và tệp từ kênh thật |
| P3 | Phân quyền thẻ, ghi chú, kết quả, đơn và serial. Nhóm tách khỏi Customer 360 và liên kết cá nhân | Nhóm cũ thiếu metadata, tải lại hồ sơ thật. Playwright từng quá hạn chờ, nguyên nhân chưa xác định |
| P4 | 135 hội thoại, cùng vai trò và phạm vi, phát lại và lọc dữ liệu, chống trùng, chặn gửi và giữ HUMAN_ACTIVE | HTTP ensure-thread với Host hạn chế xem ghi chú, hai máy HTTPS/LAN, SSE qua mạng, PostgreSQL đồng thời, binary cũ và hàng đợi từ bản cũ |
| P5 | Biên dịch Rust ngoại tuyến, kiểm tra SHA256 bản sao và danh sách tệp | Chưa chạy chương trình mới. Bản exe chỉ chứa Desk, không bao gồm cập nhật Bridge |

Dùng checklist cuối docs/81 khi có môi trường thử độc lập. Không thay đổi cấu hình màn hình, phiên, dữ liệu hay dịch vụ để nghiệm thu. Không có ảnh chụp mới, phép đo người dùng hay kết luận về hiệu năng mạng.

### Bản Release cách ly

- Đầu ra duy nhất trong [thư mục ứng viên](../data/Desk-Release-82-e7b527a0a8/) là [citilap-desk.exe](../data/Desk-Release-82-e7b527a0a8/citilap-desk.exe) (79.768.576 byte) và [citilap-desk.exe.sha256](../data/Desk-Release-82-e7b527a0a8/citilap-desk.exe.sha256).
- SHA256 `33A98029A8F15249B4D153DA206A03D269256BC4EEE0514BE480CAA3D8263E48`. Trùng giữa tệp biên dịch, bản sao và tệp kiểm tra. Hai bản trước vẫn chạy với cùng PID và SHA256 như trước khi biên dịch.
- Dùng nguồn làm việc hiện tại gồm các thay đổi chưa commit, không đóng gói cấu hình, hồ sơ hay dữ liệu. Thư mục đích Cargo mới trong TEMP, tách khỏi target/release. Lượt đầu thiếu CMake trên PATH. Nạp VsDevCmd.bat x64 của Visual Studio 2022 Build Tools và CMake đi kèm cho tiến trình riêng, dùng NMake Makefiles và CMAKE_POLICY_VERSION_MINIMUM=3.5. Chạy lại thành công trong cùng thư mục tạm mới. Có 239 cảnh báo thư viện Rust và cảnh báo manifest. Không chạy cargo fix.
- Lệnh đã dùng trong desk là `cargo build --locked --offline --release --bin citilap-desk --target-dir "$env:TEMP\Desk82-e7b527a0a8"`. Khi tái tạo phải chọn thư mục trống mới. Không chạy exe, không triển khai Bridge hay thay thế bất kỳ bản đang chạy nào.

### Kiểm tra cuối

Gemini Neon Medium đã chạy lại độc lập và xác nhận SHA256 cùng kích thước bản Release, không chạy tệp exe. Kết quả trùng với lần kiểm tra cục bộ. Desk 167/167 từ 16 bộ, Bridge 76/76 (một cảnh báo Starlette), Ruff đạt, bất biến 13/13 và quy tắc 8/8. Các lệnh dùng dữ liệu thử. Chạy tuần tự từ thư mục ghi ở từng nhóm, kiểm tra SHA256 tại thư mục gốc.

```powershell
# desk
cargo test --offline --locked --target-dir target --no-fail-fast --test desk_chat_fidelity_regressions --test desk_p1_1_chat_fidelity --test desk_zalo_chat_ui --test desk_p1_list_replay --test zalo_push_queue_regressions --test desk_p2_1_layout_and_crm --test desk_layout --test desk_ctdozlite_ux --test desk_safety --test phase13_customer_360 --test phase15_in_context_sales_tools --test desk_p3_1_host_client_separation --test desk_ui_transport_regressions --test desk_p1_p2_sync --test phase11_permissions_and_cache_safety --test citilap_multisale_sync_cache
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
# bridge
uv run --offline --no-sync pytest -q --tb=short tests/test_p1_1_zalo_chat_fidelity.py tests/test_zalo_desk_parity_p0_p1.py tests/test_phase11_permissions_and_cache_safety.py tests/test_phase13_authorized_customer_360.py tests/test_phase15_in_context_sales_tools.py tests/test_p2_1_sale_layout_and_crm.py tests/test_closing_suite_v22.py tests/test_phase12_sale_inbox_ux.py::test_phase12_tags_and_internal_notes_never_send_customer_messages tests/test_phase17b_and_p1_serial_deposit.py::test_p1_serial_reservation_exclusivity_expiry_and_cancel_release tests/test_p3_3_replay.py tests/test_phase17a_web_sale_rbac.py tests/test_realtime_omnichannel_and_preapproved_post.py::test_sse_overflow_resync_and_cancel tests/test_realtime_omnichannel_and_preapproved_post.py::test_idle_sse_does_not_occupy_executor tests/test_desk_bridge_contract.py::test_suggest_ai_dify_releases_lock_rechecks_versions_and_preserves_human_active tests/test_desk_p3_media_private.py::test_p3_private_reply_full_lifecycle_retry_uncertain_conn_id_and_stop_all tests/test_dispatch_review_guards.py tests/test_dispatch_cached_state.py tests/test_javis_inbox_integration.py::test_inbox_api_delta_sync_guided_draft_profile_yield_and_private_reply
uv run --offline --no-sync ruff check app/api/routes_desk.py app/connectors/ctdozlite.py app/connectors/zalo_mcp.py app/core/desk_sync.py app/core/desk_collab.py app/core/message_parity.py tests/test_p1_1_zalo_chat_fidelity.py app/autosale/identity_links.py app/autosale/closing_suite.py app/autosale/sales_tools.py tests/test_phase15_in_context_sales_tools.py app/autosale/inbox_pro.py tests/test_zalo_desk_parity_p0_p1.py app/api/routes_ops.py
# repo root
$folder='data/Desk-Release-82-e7b527a0a8'
$exe=Join-Path $folder 'citilap-desk.exe'
$hash=(Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash
if ((Get-Content -LiteralPath ($exe+'.sha256') -Raw).Trim() -cne ($hash+'  citilap-desk.exe')) {throw 'SHA256 mismatch'}
if ((Get-ChildItem -LiteralPath $folder -Force | Measure-Object).Count -ne 2) {throw 'unexpected files'}
$hash
```
