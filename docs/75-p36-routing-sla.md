# P3.6 — Phân công, SLA và giới hạn từng kênh

Tiếp nối P3.5 được duyệt tại `ctx_88486526859e`. HEAD gốc `96e303d`, Desk `4884522`. Bản làm việc chưa commit. Gemini Neon Medium duyệt offline tại `ctx_8a1b5bde6931`, chạy lại toàn bộ lệnh với kết quả khớp, không có lỗi chặn. Hai lưu ý mức thấp liên quan tới hạn SLA đã bắt đầu trước giờ đóng cửa và thao tác gán thủ công trên Web kiểm tra quyền xem của người nhận mà chưa kiểm tra quyền gửi. Không coi đây là nghiệm thu kênh thật.

## Quy tắc vận hành

- Bridge ưu tiên người đã chăm trong 30 ngày theo hội thoại hoặc liên kết đã xác minh. Lọc quyền xem và gửi, tài khoản, hiện diện 45 giây và tải chờ. Sau đó xét chuyên môn và tải. Chọn mặc định `SALE_MAX_WAITING_CONVERSATIONS=20` trên mỗi Sale, tính WAITING_HUMAN trên mọi nguồn, loại hội thoại đang xét. Đây là ngưỡng cấu hình ban đầu, chưa đo năng lực thực tế.
- Hết chỗ nhận thì Web và Desk báo `waiting_capacity`. Khi kiểm tra lại, Bridge xét ca, phiên và quyền, giữ HUMAN_ACTIVE. Quản lý vẫn có thể phân công thủ công. SLA bắt đầu từ tin khách đầu tiên sau lần trả lời HUMAN_CHATWOOT gần nhất. Giữ hạn khi phân công lại trong cùng lượt, sau chuyển cấp có 180 giây cho người tiếp theo.
- Ca mặc định 08–22 giờ Việt Nam. Tin ngoài ca chờ đến giờ mở cửa, không bật tự động ban đêm. Chính sách tùy chọn có thể tạo lệnh giữ chỗ, nhưng bước cấp phép AI vẫn yêu cầu AI_AUTO và chặn WAITING_HUMAN. Không xác nhận khả năng gửi ban đêm.
- T14 dùng lệnh giả đã lấy từ hàng đợi. Khi STOP_ALL giả lập, khóa tài khoản thử hoặc HUMAN_ACTIVE, kiểm tra từ chối trước SENDING và AuditLog AI_DISPATCH_BLOCKED theo tài khoản, lệnh, tác nhân và mã lý do. Không lưu nội dung tin vào nhật ký này. Giữ cơ chế CatalogAdapter, guardrail, AccountLock và UNCERTAIN.
- Không đổi schema. Khi quay lui dùng bộ phiên bản Bridge, Web và Desk tương thích, giữ dữ liệu, nhật ký và hàng đợi, đối soát lệnh dở dang trước khi vận hành lại. Client cũ có thể thiếu cảnh báo mới.

## Ma trận bằng chứng ngoại tuyến

Đọc là nhận dữ liệu vào inbox. Cột biên nhận phân biệt xác nhận gửi và báo đã đọc. “Khóa” theo hợp đồng giao diện build_thread_contract. “Chưa đo” cần kiểm tra thêm trước khi nghiệm thu kênh. Mọi kết quả dùng dữ liệu giả.

| Kênh | Đọc | Gửi chữ | Ảnh | Trích dẫn gửi | Riêng bình luận | Biên nhận | Lịch sử |
|---|---|---|---|---|---|---|---|
| Zalo Host ctdozlite | đồng bộ | relay | v2 | khóa 422 | khóa | ledger, v2 báo đọc có điều kiện | đồng bộ giả |
| Zalo MCP | đồng bộ | MCP | chưa đo đủ | phụ thuộc chế độ, khóa khi heuristic | khóa | chưa đo đầy đủ | khử trùng |
| Meta Messenger | webhook | giả lập | multipart | khóa | khóa | receipt giả | kiểm tra chủ nguồn |
| Meta bình luận | webhook | theo Page | khóa | khóa | kiểm tra Page | phản hồi riêng | chưa đo |
| Pancake | đồng bộ | tuyến gốc | chỉ dự phòng Meta cùng tài khoản | khóa | khóa | kiểm tra gửi không chắc chắn | kiểm tra chủ nguồn |
| Zalo OA | chữ ký | định tuyến giả | chưa đo đủ | khóa | khóa | chưa đo đầy đủ | chưa đo |
| TikTok | kiểm tra business | khóa | khóa | khóa | khóa | chưa đo | tách khách |
| Chatwoot cw | theo inbox | khóa trên tuyến trực tiếp | khóa | khóa | khóa | chưa đo | kiểm tra biên inbox |
| Messenger cá nhân | fixture | cần phiên quản lý | khóa | khóa | khóa | chưa đo | chưa đo |

Không suy ra đã giao tin thật từ kết quả tạo lệnh. Còn thiếu chuỗi thử đầy đủ cho từng ô chưa đo, kiểm tra nút trên giao diện thật, cạnh tranh khóa PostgreSQL, nhiều máy LAN/TLS và vận hành Mini PC. Không mở thêm khả năng gửi. Không thay đổi STOP_ALL thật, không chạy dịch vụ gửi hoặc triển khai.

## Lệnh chạy từ bridge

```powershell
uv run --offline pytest -q --tb=short tests/test_phase3_routing_sla_nightshift.py tests/test_phase5_multisale_concurrency.py tests/test_phase14_connector_ai_and_single_owner.py tests/test_phase2_rbac_and_presence.py tests/test_phase8_web_inbox_assign_and_relay.py tests/test_ci02b_director_handoff.py tests/test_t05_and_poc_guardrail.py tests/test_phase17a_web_sale_rbac.py tests/test_dispatch_review_guards.py tests/test_dispatch_cached_state.py
uv run --offline pytest -q --tb=short tests/test_connectors_meta_zalo.py::test_zalo_agent_mcp_dedup_cli_safety_inbox_sync_and_stop_all tests/test_phase17_native_zalo_draft.py tests/test_desk_bridge_contract.py::test_suggest_ai_dify_releases_lock_rechecks_versions_and_preserves_human_active
uv run --offline pytest -q --tb=short tests/test_connectors_meta_zalo.py::test_private_reply_checks_page_and_receipt tests/test_connectors_meta_zalo.py::test_meta_webhook_signature_messenger_echo_and_comments_ingestion tests/test_connectors_meta_zalo.py::test_meta_messenger_human_agent_7day_fallback_and_multipart_image_upload tests/test_desk_meta_receipts.py tests/test_desk_p3_media_private.py
uv run --offline pytest -q --tb=short tests/test_pancake_chat_connector.py tests/test_ci02c_pancake_send_certainty.py tests/test_desk_routing_media.py
uv run --offline pytest -q --tb=short tests/test_javis_os_0712_upgrades.py::test_zalo_oa_signature_token_rotation_send_and_worker_routing
uv run --offline pytest -q --tb=short tests/test_provider_history.py::test_tiktok_requires_one_matching_business_and_keeps_customer_separate
uv run --offline pytest -q --tb=short tests/test_provider_history.py -k 'not tiktok'
uv run --offline pytest -q --tb=short tests/test_ci04f_connector_routing.py tests/test_desk_unified.py::test_read_watermark_handoff_and_channel_capabilities tests/test_desk_unified.py::test_personal_human_dispatch_targeted_and_no_browser_honest_status
uv run --offline pytest -q --tb=short tests/test_ctdozlite.py -k 'v2_capabilities or v2_readonly or v2_dispatch_file or v2_partial_send or v2_invalid_native'
uv run --offline ruff check app/core/desk_collab.py app/config.py tests/test_phase3_routing_sla_nightshift.py tests/test_phase5_multisale_concurrency.py tests/test_phase14_connector_ai_and_single_owner.py tests/test_postgres_concurrency.py app/core/engine.py
uv run --offline mypy app
node --check app/web/static/app.js
node tests/test_inbox_web_zalo_parity.mjs
node tests/check_inbox_state_races.mjs
Set-Location ../desk
$env:CMAKE_POLICY_VERSION_MINIMUM='3.5'
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
cargo test --locked --offline --test desk_safety --test desk_p2_1_layout_and_crm --test desk_ui_transport_regressions --test phase11_permissions_and_cache_safety --test citilap_multisale_sync_cache --test desk_p1_p2_sync --test zalo_push_queue_regressions --test desk_p1_1_chat_fidelity
```

## Kết quả của người triển khai

- Lần đầu 39 đạt, 4 lỗi. Đã sửa việc tải lại bản ghi làm mất cờ hàng chờ sáng, đồng bộ thời điểm tin giả với đồng hồ SLA, tách thu hồi quyền khỏi ca luân phiên và dùng quyền Host cho relay. Chạy lại 43/43, sau khi thêm kiểm tra nhật ký và hai bộ dispatch đạt 46/46.
- Tám lượt kiểm tra connector theo thứ tự trên đạt 21, 112, 127, 1, 1, 9, 14 và 13 ca, tổng 298. Các lượt này chạy trước bản bổ sung nhật ký T14. Có cảnh báo Starlette httpx và các ca loại bằng bộ lọc -k.
- Ruff và node --check thoát 0. Web parity 17/17 và state races 11/11. Desk invariants 13/13, rules 8/8, Cargo 96/96. Mypy thoát 1 với 4 lỗi đã ghi ở P3.5 tại ctdozlite.py 1560/1570, customer_profiles.py 354 và routes_connections.py 1015.
