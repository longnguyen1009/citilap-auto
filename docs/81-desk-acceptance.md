# 81 — Ma trận nghiệm thu Desk Host và Desk Sale theo docs/77

**Kết luận hiện tại** — Đã chạy phần có thể cách ly tại chỗ. Chưa nghiệm thu Windows hoặc hai máy. Không triển khai. Các số liệu cũ và mới có kiểm thử trùng nhau, không cộng dồn.

## Phạm vi và bằng chứng

[70](70-mini-pc-desk-sale-gemini-plan.md) mô tả kiến trúc và mục tiêu. [76](76-p37-mini-pc-operations.md) nêu giới hạn vận hành Mini PC. Chỉ chấm các mục trong [77](77-desk-host-sale-pancake.md). “Đạt offline” giới hạn ở các khẳng định đã kiểm tra bằng dữ liệu giả. “Một phần” còn thiếu phép đo đã nêu. Không dùng sơ đồ HTML thay cho ảnh ứng dụng.

| Mục | Mã nguồn và bằng chứng đã có | Lần kiểm tra cách ly này | Còn thiếu |
|---|---|---|---|
| P0 · Phân vai | main.rs, gui.rs và citilap_desk.rs dùng window_title theo vai trò cả khi cập nhật số chưa đọc | Đạt offline. desk_p3_1_host_client_separation kiểm tra chọn chế độ, Client chưa cấu hình, kết nối, mất Host, không phát lệnh native, không hiện điều khiển Zalo cục bộ, khóa hồ sơ tạm | Thanh tiêu đề Windows thật khi đổi số chưa đọc, hai tiến trình trên máy thử |
| P1 · Bố cục | [73](73-p2-1-sale-layout-and-crm.md), render_panels đặt mặc định 300 và 320 điểm cho hai cột biên khi đủ rộng | Đạt trong egui theo ma trận bên dưới. Nút thu/mở, ngăn CRM 880, danh sách 480, tìm kiếm và nháp. Giữ lựa chọn trong phiên | Một phần. Chưa xác minh lưu trạng thái qua khởi động lại, ảnh và tốc độ thao tác thật, tìm khách trong tối đa hai thao tác |
| P1 · Danh sách, đọc và đồng bộ | [71](71-desk-sync-recovery.md), desk_p1_list_replay và desk_chat_fidelity_regressions | Đạt offline. Cùng SALE và tài khoản, 60 → 120 → 135, so tổng, số theo người, chưa đọc, ID, thứ tự, người gửi, huy hiệu và URL ảnh nhóm. Có ca trên 200, tải bù, giữ nháp, mốc đọc và quyền | Chưa đo SSE thực qua proxy, mất mạng hai máy, ảnh tải từ nhà cung cấp |
| P2 · Hội thoại | [72](72-p1-1-zalo-chat-fidelity.md), [78](78-desk-p2-conversation.md), lần duyệt trước 74 Desk và 38 Bridge. Ghim trong dữ liệu đã tải, trích dẫn qua trang, album, tên nhóm, cuộc gọi, tệp, nhãn, thu hồi, ảnh lỗi, UNCERTAIN | Dùng bằng chứng đã duyệt. Lần này kiểm tra thêm cuộn, nháp và tương thích dữ liệu cũ | Quyền tùy kênh theo docs/78. Không xác nhận gửi cảm xúc, gọi trực tiếp qua Bridge hoặc biên nhận ngoài hệ thống |
| P2 · Khách hàng và đơn | [79](79-desk-p2-customers-orders.md), 54 Desk và 31 Bridge. Lịch sử đúng nguồn, che điện thoại, kho, giá, cọc và chống trùng | Đạt offline cho ghi chú tách khỏi trả lời, hiển thị CRM và giữ nháp. Không chạy lại luồng tạo đơn | Chưa đo hành trình thật, không mở đơn thật hay xác nhận đơn |
| P3 · Phối hợp Sale | [74](74-p35-multi-sale.md), [75](75-p36-routing-sla.md), [80](80-desk-p3-sale-collaboration.md), 93 Desk và 53 Bridge. Cùng phiên bản chỉ một người nhận được, 409 không hủy AI, bàn giao, SLA 180 giây, 403/401, HUMAN_ACTIVE, STOP_ALL | Dùng kết quả đã duyệt. Lần này kiểm tra quyền trên luồng SSE với phiên giả | Cạnh tranh PostgreSQL, nhiều tiến trình, SLA bắt đầu trước giờ đóng cửa, ứng dụng cũ không gửi phiên bản và kết nối thực |

## Ma trận egui không mở cửa sổ

Cùng vai trò SALE, cùng quyền xem, gửi, phân công và phạm vi một tài khoản giả. Dùng kênh lệnh trong bộ nhớ, không khởi chạy Bridge hoặc ứng dụng. Mỗi ô gồm Host và Client × sáng và tối × trả lời và ghi chú. Mỗi chiều rộng là **điểm logic** ở chiều cao 760. Tỷ lệ đặt trong RawInput của egui và kiểm tra lại qua pixels_per_point, không thay đổi màn hình Windows.

| Rộng | 100% | 125% | 150% | Bố cục kiểm tra |
|---:|---:|---:|---:|---|
| 480 | 8/8 | 8/8 | 8/8 | Chat hẹp |
| 880 | 8/8 | 8/8 | 8/8 | Danh sách và chat |
| 1280 | 8/8 | 8/8 | 8/8 | Danh sách, chat và CRM |
| 1600 | 8/8 | 8/8 | 8/8 | Danh sách, chat và CRM |

48 tổ hợp, 96 trạng thái. Kiểm tra hình chữ nhật của vùng nhập, nút, nhãn, chữ trên nút, tin cuối không bị vùng soạn che, nháp chat và ghi chú riêng, đúng hội thoại. Không suy ra mọi chuỗi dài đều vừa hoặc độ tương phản đạt chuẩn. Tại 480 × 860, kiểm tra riêng cuộn 40 tin bằng bánh xe giả, đổi sang danh sách rồi trở lại. Cả hai chế độ giữ đúng tin đầu nhìn thấy với sai lệch theo chiều dọc tối đa một điểm logic.

## Đo điều hướng mô phỏng

Mỗi chế độ chạy năm lượt độc lập với chiều cao 860, cấu hình egui mặc định. Mỗi lượt gồm năm lần bấm giả vào chữ đã vẽ. Thu CRM ở 1280, mở lại ở 1600, về danh sách rồi trở lại chat ở 480, cuối cùng mở CRM ở 880. Kiểm tra tab CRM, khách đang chọn, nháp và ghi chú. Mở CRM ở 880 khi đã chọn khách cần một lần bấm trong mô phỏng.

| Chế độ | Năm thời gian toàn chuỗi, sắp tăng dần (ms) | Trung vị (ms) | Lỗi |
|---|---|---:|---:|
| Host | 24,693 · 25,092 · 25,615 · 26,752 · 37,746 | 25,615 | 0/5 |
| Client | 23,839 · 24,540 · 24,884 · 25,207 · 25,760 | 24,884 | 0/5 |

Số đo gồm dựng nhiều khung hình debug và kiểm tra tự động, không gồm thời gian suy nghĩ, nhập liệu, GPU hiển thị hay mạng. Không dùng để kết luận chế độ nào nhanh hơn. Riêng luồng mở khách → tìm máy → lưu nháp có kết quả API TestClient cũ 45,76 ms và Gemini 44,75 ms trong docs/80. Không coi đây là số đo Windows hoặc Pancake.

## Đồng bộ và tương thích

- Hai luồng SSE trong tiến trình dùng after_cursor và Last-Event-ID, 20 vòng kết nối lại với gợi ý đảo thứ tự và lặp. Kiểm tra luồng riêng tư, thu hồi quyền trên phiên giả, tràn bộ đệm, resync, đóng đăng ký và 5/20/50 cặp luồng chờ. Ca tràn ban đầu lỗi vì gọi hàm FastAPI trực tiếp mà thiếu principal. Đã sửa riêng bộ thử bằng danh tính giả và SessionLocal nối với SQLite tạm. Không thay đổi xác thực hoặc SSE của ứng dụng.
- Client cũ chỉ kiểm tra dạng dữ liệu. Thiếu Customer 360 vẫn đọc được, thiếu trạng thái gửi chưa rõ không xóa cờ cũ. GET mark_read của Sale không thay cho xác nhận đọc có phiên bản. Không chạy binary cũ.
- Hàng đợi dùng TempDir, SQLite tổng hợp, phong bì mã hóa và phản hồi giả. Đọc lại payload dự phòng thực sự thiếu groupAvatar, kiểm tra cách ly tài khoản và nguồn, phục hồi mục đang chờ, khử trùng và ACK cũ. Đây là tệp mới tạo bằng bộ thử hiện có, không phải tệp lịch sử hay phục hồi phiên thật. Không thử lại lệnh gửi UNCERTAIN.

## Chạy lại có chọn lọc

Desk 25/25, Bridge 13/13, Ruff đạt, quy tắc 13/13 và kiểm thử quy tắc 8/8. Có cảnh báo Rust và Starlette. Không chạy toàn bộ kho kiểm thử. Debug ở target/debug, bản release đang chạy không thuộc phạm vi.

```powershell
# desk
cargo test --offline --locked --target-dir target --test desk_p2_1_layout_and_crm --test desk_p3_1_host_client_separation --test desk_p1_list_replay --test phase13_customer_360 --test zalo_push_queue_regressions --test desk_ui_transport_regressions --test desk_chat_fidelity_regressions -- --nocapture docs77_ p21_desk_geometry p21_internal_note desk_p1_fold quick_queue resolve_runtime_mode_priority clean_client_creates client_works_without client_headless_ui host_single_instance same_sale_scope group_avatar_push refresh_above_api host_native_avatar legacy_thread_detail p0_durable_queue_encrypted p0_account_and_origin p01_per_item_ack additive_bridge_dtos sse_resync_same_seq sse_event_header_resync slow_older_page p1_scroll_preserved review1_visible_mark_read
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
# bridge
uv run --offline --no-sync pytest -q --tb=short tests/test_p3_3_replay.py::test_p33_master_live_stream_skips_private_staff_reads_across_pages tests/test_p3_3_replay.py::test_p33_reordered_hints_snapshot_gap_and_twenty_reconnects tests/test_phase17a_web_sale_rbac.py::test_p33_shared_source_personal_read_and_stale_ack tests/test_phase17a_web_sale_rbac.py::test_phase17a_sse_scoping_and_instant_revocation tests/test_phase11_permissions_and_cache_safety.py::test_accountless_sync_events_guarded_and_open_sse_revocation_leaks_zero_data tests/test_realtime_omnichannel_and_preapproved_post.py::test_sse_overflow_resync_and_cancel tests/test_realtime_omnichannel_and_preapproved_post.py::test_idle_sse_does_not_occupy_executor
uv run --offline --no-sync ruff check tests/test_realtime_omnichannel_and_preapproved_post.py
```

## Đối soát độc lập cuối đợt

Gemini Neon Medium rà soát chỉ đọc và chạy lại tuần tự cả năm lệnh. Desk đạt 25/25, Bridge đạt 13/13, quy tắc đạt 13/13, kiểm thử quy tắc đạt 8/8 và Ruff đạt. Không phát hiện lỗi mã nguồn. Trung vị độc lập của chuỗi năm lần bấm giả qua năm lượt là 24,224 ms trên Host và 21,796 ms trên Client. Đây là số đo của bộ dựng egui.

Ca tràn bộ đệm SSE của inbox dùng OWNER giả để kiểm tra resync và đóng đăng ký. Phạm vi quyền và thu hồi phiên Sale được kiểm tra ở các ca riêng trong test_phase11_permissions_and_cache_safety.py và test_phase17a_web_sale_rbac.py.

## Điều kiện và checklist nghiệm thu còn chặn

1. **Cách ly trước khi thao tác.** Chuẩn bị máy ảo Windows dùng một lần, hồ sơ và thư mục dữ liệu trống, bản thử riêng không ghi đè bản chạy. Chỉ dùng danh mục, ảnh, hội thoại đã đọc và token giả. Chặn kết nối ra ngoài, tắt worker, connector và gửi, không sao chép .env, cookie hay phiên Zalo. Dừng ngay khi không thể chứng minh cách ly.
2. **Windows.** Cần môi trường thử có sẵn từng mức DPI, không đổi thiết lập máy người dùng. Đo kích thước vùng nội dung vật lý và logic, sáng/tối cho bốn chiều rộng trên cả hai vai trò. Kiểm tra đăng nhập giả, mất Host, tiêu đề, cột, cuộn, ẩn/hiện CRM, giữ nháp, IME, nút và cảnh báo. Kiểm tra riêng sau khi mở lại hồ sơ thử. Không có phiên GUI thử cách ly trong lượt này.
3. **Đo thao tác.** Dùng cùng bộ 135 hội thoại và quyền trên mỗi giao diện thử, kể cả đối chiếu Pancake chỉ khi có sandbox riêng. Từ cùng trạng thái ban đầu, chạy mỗi tác vụ 5 lần. Ghi số bấm, phím, thời gian đến khi thấy kết quả, lỗi và ảnh đã che. Kiểm tra tìm khách ≤2 thao tác, xem hồ sơ ≤1, đổi chat, xem ghim, quay về trích dẫn, xem lịch sử và tìm SKU. Chỉ dùng màn hình giả không lưu cho bước cuối, không xác nhận đơn, không gửi. Nếu không có sandbox thì để trống số đo.
4. **PostgreSQL.** Không có cờ CITILAP_RUN_POSTGRES_TESTS hoặc URL thử trong môi trường lần này. Cần cụm thử cục bộ dùng một lần, xác minh đích và quyền độc lập với sản xuất, DB citilap_test_* rỗng, schema tạm và dữ liệu giả. Chỉ khi đó mới đo hai kết nối và hai tiến trình nhận cùng phiên bản, một thành công, một 409, một nhật ký. Không chạy migration hay thao tác trên DB vận hành.
5. **HTTPS và LAN.** Không tìm thấy cặp máy chủ và máy khách HTTPS thử đã cách ly. Cần hai máy thử mạng riêng, chứng thư thử hợp lệ, không tuyến ra hệ thống thật. Đo một máy trước, rồi hai máy với quyền tương đương, ngắt riêng đường truyền thử, nối lại, so cursor, ID, huy hiệu, mốc đọc, nháp, sự kiện trùng và độ trễ. Không tắt kiểm tra TLS hay khởi động lại dịch vụ thật.
6. **Tương thích cũ.** Cần bản thử cũ độc lập và tệp tổng hợp do đúng phiên bản đó tạo. Xác minh thiếu handoff_version, phát lại qua bộ nhận giả, ACK và khử trùng. Đối với SLA qua giờ đóng cửa cần quy tắc tính thời gian được xác nhận trước khi chấm. Không dùng tệp của người dùng.

Đây là điểm dừng của docs/77. Không chuyển sang tính năng hay triển khai mới.
