# 80 — P3 Phối hợp Sale

Theo [77](77-desk-host-sale-pancake.md), kế thừa [74](74-p35-multi-sale.md) và [75](75-p36-routing-sla.md). Chỉ dùng SQLite tạm, danh mục CSV giả, phiên thử và đồng hồ giả cho SLA.

## Các lỗi đã tái hiện và sửa

- Giao từng khách trên Web và giao hàng loạt đều nhận Sale chỉ có quyền xem. Hai ca thử không nhận được lỗi từ chối. Bridge nay lọc danh sách người nhận theo quyền xem và gửi, kiểm tra lại ở hai đường ghi và giữ kiểm tra phạm vi tài khoản. Khi bị từ chối, chủ hội thoại, phiên bản và tín hiệu hủy AI không đổi.
- Khách nhắn lại sau lần Sale trả lời trước, chuyển ca thủ công vẫn giữ mốc phản hồi cũ. Hai ca thử đều không chuyển cấp khi đến hạn. Bridge nay xóa mốc phản hồi trước khi có lượt mới chưa được trả lời, tính hạn từ tin đầu tiên của lượt mới.

### Hai phát hiện bổ sung sau rà soát độc lập

- Sale có quyền phân công nhưng thiếu quyền gửi từng tự nhận được khách trên Web. Nay cả Web và Desk trả 403 cho thao tác tự nhận này. Quyền giao cho người khác vẫn tách riêng.
- Desk từng phát tín hiệu hủy AI trước khi kiểm tra phiên bản, kể cả khi trả 409. Nay chỉ dùng tín hiệu sẵn có sau khi ghi nhận tiếp quản thành công. Kiểm thử xác nhận tín hiệu thay đổi khi thành công và giữ nguyên sau 409.

## Bằng chứng ngoại tuyến

| Kịch bản | Kết quả |
|---|---|
| Hai Sale cùng quyền trên một tài khoản | Hai phiên SQLAlchemy ở hai luồng chờ nhau sau khi đọc cùng phiên bản. Gọi trực tiếp hàm xử lý nhận khách. Một thành công, một HTTP 409. Người phụ trách khớp nhật ký nhận việc duy nhất và trạng thái HUMAN_ACTIVE. Phép thử trả lời trước đó chỉ tạo một tác vụ giả. |
| Bàn giao và SLA | A rời ca, giao B sau 20 giây. Giây 179 chưa chuyển, giây 180 chuyển sang C đúng một lần, hạn mới là giây 360. Kiểm tra giao từng khách và hàng loạt. Tin đến lúc 22 giờ Việt Nam vào hàng đợi sáng, hạn 08 giờ 03. |
| Thu hồi phiên | Token thử đã thu hồi bị từ chối 401 khi mở chat, nhận khách và lưu nháp. Số nháp giữ nguyên. |
| AI và dừng gửi | Lệnh AI đã lấy khỏi hàng đợi bị chặn trước SENDING khi HUMAN_ACTIVE hoặc STOP_ALL, có nhật ký lý do. API gửi thủ công trả 423 khi bật STOP_ALL trong DB thử. |

## Thời gian mở khách, tìm máy và lưu nháp

Mỗi lượt cùng một Sale và hội thoại giả, ba yêu cầu TestClient liên tiếp. Mở tin với mark_read=false, tìm T14 qua CatalogAdapter, dùng giá và phiên bản trả về để tạo nháp cục bộ với khóa riêng. Sau 5 lượt có 5 nháp và 0 tác vụ gửi trong ca đo.

| Lần chạy | Năm thời gian toàn luồng (ms) | Trung vị (ms) | Lỗi |
|---|---|---:|---:|
| Kiểm thử tập trung | 543,55 · 44,62 · 43,73 · 43,43 · 47,89 | 44,62 | 0 |
| Hồi quy Bridge | 66,58 · 46,62 · 48,17 · 42,46 · 41,86 | 46,62 | 0 |
| Gemini trước khi sửa hai phát hiện bổ sung | 70,16 · 41,65 · 42,04 · 42,36 · 38,92 | 42,04 | 0 |
| Bridge sau sửa | 79,67 · 46,33 · 45,76 · 43,97 · 43,70 | 45,76 | 0 |
| Gemini sau sửa | 76,71 · 45,32 · 44,75 · 39,74 · 39,74 | 44,75 | 0 |

Giữ cả lượt đầu. Chỉ đo API trong tiến trình, chưa đo thao tác người dùng hoặc độ trễ mạng.

## Chạy lại

Bridge 53/53, Ruff đạt. Desk debug 93/93, 13/13 quy tắc và 8/8 kiểm thử bộ quy tắc. Có cảnh báo Starlette và cảnh báo biên dịch Rust.

```powershell
# bridge
uv run --offline --no-sync pytest -q -s --tb=short tests/test_phase3_routing_sla_nightshift.py tests/test_phase5_multisale_concurrency.py tests/test_phase14_connector_ai_and_single_owner.py tests/test_phase2_rbac_and_presence.py tests/test_phase8_web_inbox_assign_and_relay.py tests/test_phase17a_web_sale_rbac.py tests/test_phase11_permissions_and_cache_safety.py tests/test_phase12_sale_inbox_ux.py::test_phase12_bulk_assign_permissions_versions_conflicts_and_zero_customer_send tests/test_phase15_in_context_sales_tools.py::test_p3_open_search_save_offline_five_times_and_revoke tests/test_desk_api.py::test_desk_threads_messages_send_handoff_tags_notes tests/test_desk_bridge_contract.py::test_suggest_ai_dify_releases_lock_rechecks_versions_and_preserves_human_active tests/test_dispatch_review_guards.py tests/test_dispatch_cached_state.py
uv run --offline --no-sync ruff check app/core/desk_collab.py tests/test_phase17a_web_sale_rbac.py tests/test_phase3_routing_sla_nightshift.py tests/test_phase15_in_context_sales_tools.py app/api/routes_desk.py app/api/routes_ops.py

# desk
cargo test --locked --offline --test desk_safety --test desk_p2_1_layout_and_crm --test desk_ui_transport_regressions --test phase11_permissions_and_cache_safety --test citilap_multisale_sync_cache --test desk_p1_p2_sync --test phase12_sale_inbox_ux --test phase15_in_context_sales_tools
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
```

## Rà soát độc lập sau sửa

Gemini Neon Medium đã chạy lại tuần tự cả năm lệnh ở trên, kết quả khớp với bộ kiểm thử sau sửa. Cả hai phát hiện đã được xử lý, không có phát hiện mới trong phạm vi rà soát. Quyền giao cho người khác vẫn độc lập với quyền tự nhận. Chỉ lần tiếp quản thành công mới phát tín hiệu hủy AI sau khi ghi giao dịch.

## Giới hạn và bước còn lại

- Chưa xác minh ứng dụng cũ thiếu phiên bản bàn giao, khóa PostgreSQL, nhiều tiến trình, SSE thực, hàng đợi cũ trên đĩa hoặc LAN/TLS. Chưa thay đổi chính sách SLA đã bắt đầu trước giờ đóng cửa.
- P3 là mục cuối bảng docs/77. Còn nghiệm thu Windows theo độ rộng và DPI, đo 5 lượt cùng vai trò trên hai giao diện bằng dữ liệu thử, đếm thao tác, ghi lỗi và ảnh đã che thông tin, rồi đối chiếu một máy và hai máy HTTPS. Không triển khai hay thay đổi dữ liệu, phiên và dịch vụ thực.
