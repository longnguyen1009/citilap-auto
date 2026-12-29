# 98 — P0.5B · Trạng thái vận hành connector cho quản trị

Gói P0.5B tiếp nối [P0.5A trong tài liệu 97](97-p05-connector-ownership.md) và [mục 3 gói đầu tiên của P0.5 trong tài liệu 96](96-zalo-native-citilap-chat-architecture.md#gói-đầu-tiên-của-p05). Mục tiêu là cung cấp trạng thái vận hành chỉ đọc cho quản trị viên trên một endpoint riêng, không nhân đôi truy vấn vào đường nóng `/system` hoặc `/api/system/observability`, không đọc hay xuất token, payload, thông tin khách hàng, đường dẫn thư mục, UIN hay `account_id`.

## 1. Hợp đồng API quản trị

- **Endpoint:** `GET /api/system/connectors/status` ([routes_ops.py](../bridge/app/api/routes_ops.py)).
- **Phân quyền:** `Depends(require_admin_read)` (`verify_admin_auth`). Fail-closed `503 ADMIN_AUTH_NOT_CONFIGURED` khi `ADMIN_API_TOKEN` rỗng; `401 ADMIN_AUTH_REQUIRED` khi chưa xác thực hoặc dùng token/cookie Desk Sale. Các endpoint cho Desk (`/api/desk/v1/health`, `/api/desk/v1/observability/summary`) không nhận trường P0.5B này.
- **Chi phí truy vấn:** [connector_status.py](../bridge/app/core/connector_status.py) chạy số truy vấn gộp SQL hằng số `O(1)` (không có N+1 theo từng kết nối, kể cả kết nối `zalo_ctdozlite` đang tắt). Không ghi DB, không đổi ORM state, không dò mạng hay tiến trình con.

| Trường | Ý nghĩa và bất biến |
|---|---|
| `ok`, `generated_at`, `stop_all`, `process_role`, `ingress_evidence_window_hours` | Ngữ cảnh tổng quan và cửa sổ tìm bằng chứng `DeskSyncEvent` (`24` giờ theo chỉ mục `ix_desk_sync_events_created_at`). |
| `summary` | Tổng kết nối (`connections_total`, `connections_enabled`, `connections_ready`, `connections_writable`, `connections_stopped_or_blocked`) và `unresolved_commands` toàn cục (gồm cả `unattributed_total`, `unattributed_active`, `unattributed_reconcile`). |
| `connections[].id`, `provider`, `label`, `perm_level`, `enabled`, `status` | Định danh vận hành đã lọc sạch (không xuất `external_id`, `account_id`, `home_dir`, `credentials_encrypted`). |
| `state`, `ready`, `effective_writable`, `stopped_reason`, `stopped_reasons` | Nhất quán lẫn nhau: `effective_writable == True` luôn kéo theo `ready == True` và `stopped_reason is None`; có `stopped_reason` luôn kéo theo `ready == False` và `effective_writable == False`. Quyền `readonly` (hoặc `pancake_chat` không ở mức `full`) giữ `ready == True` nếu khỏe nhưng `effective_writable == False`. Chỉ xuất mã lý do trong danh sách cho phép (`STOP_ALL_ACTIVE`, `ROLLED_BACK`, mã chặn P0.5A, mã supervisor/poll hợp lệ), không lặp lại chuỗi tự do từ DB. |
| `session_ownership` | Chỉ cho `zalo_ctdozlite` (dùng lại bộ phân loại P0.5A): `owner_kind`, `command_path`, `receive_path`, `reason`, `conflicting_connection_ids`. Khi chuyển sang `DESK_RELAY`, bỏ qua trạng thái cục bộ/supervisor cũ (kể cả `RESTORE_QUARANTINE_INVALIDATED` hoặc `local_poll` ngoại tuyến trước đó). |
| `unresolved_commands` | Đếm gộp `MESSENGER_SEND` và `ZALO_REACTION` chưa kết thúc theo `active_total` (`pending`, `leased`, `sending`), `reconcile_total` (`uncertain`, `quarantined_restore`), `oldest_active_age_seconds`, `oldest_reconcile_age_seconds` và `by_type`. Không gán nhầm khi nhiều kết nối trùng khóa. |

## 2. Tuổi bằng chứng nhận tin và độ trễ đo được

P0.5B tách bạch **tuổi kể từ bằng chứng gần nhất** khỏi **độ trễ xử lý đo được**, không suy diễn độ trễ mạng từ `now - timestamp` của kênh đang yên lặng:

- **Bằng chứng nhận tin đã xác nhận (`last_ingress_evidence_at`, `last_ingress_evidence_age_seconds`, `ingress_evidence_source`):**
  - Chỉ lấy từ 3 nguồn trực tiếp: `host_push` (mẫu đã ACK trong [mini_pc.py](../bridge/app/core/mini_pc.py)), `desk_sync_event` (`DeskSyncEvent` loại `message.created`, nguồn connector hợp lệ trong cửa sổ 24 giờ, chỉ `SenderOrigin.CUSTOMER`, loại bỏ `"is_historical": true` và các thao tác không phải nhận tin như ghi chú nội bộ, đánh dấu đọc, phản hồi gửi đi), hoặc `zalo_live_push` (`zalo_personal` có `push_seq > 0`).
  - Loại bỏ mọi mốc thời gian tương lai (`> now_utc`) **trước khi chọn** bằng chứng. Nếu không có bằng chứng hợp lệ (chưa từng đồng bộ, chỉ poll rỗng, hoặc không phân định duy nhất kết nối), trả `null`.
- **Tách riêng bằng chứng chờ ACK (`pending_ingress_at`, `pending_ingress_age_seconds`):**
  - `mini_pc.record_push()` giữ danh sách giới hạn riêng `acked_samples` và `pending_samples`. Lần push chưa ACK (`acked=False`) hoặc mốc tương lai không bao giờ ghi đè mẫu ACK hợp lệ cuối cùng; nếu mới hơn mẫu ACK cuối và `<= now_utc`, chỉ xuất ở `pending_ingress_*` rồi tự xóa khi có mẫu ACK mới hơn.
- **Độ trễ chỉ từ phép đo thực tế:**
  - `measured_ingress_processing_ms`: chỉ lấy `total_ms` từ đúng mẫu `acked_samples` được chọn khi `ingress_evidence_source == "host_push"` và mọi stage ghi nhận đều hợp lệ; không mượn từ mẫu cũ hay nguồn khác.
  - `measured_poll_duration_ms`: chỉ lấy từ mẫu đo poll còn tươi (`worker_manager.channel_health_snapshot` không `STALE` hoặc `local_poll` đúng cổng còn hạn).
  - `last_sync_at` / `last_sync_age_seconds`: báo riêng lần đồng bộ/poll thành công gần nhất (cũng loại mốc tương lai).

## 3. Cách kiểm tra ngoại tuyến

Chạy từ `bridge/` trong worktree cô lập với bộ kiểm thử ngoại tuyến (SQLite tạm, không gọi kênh thật, chỉ cấp `ADMIN_API_TOKEN` giả lập trong tiến trình test):

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:ADMIN_API_TOKEN = "synthetic-p05-test-token"
python -B -m pytest -q -p no:cacheprovider tests/test_p05b_admin_connector_status.py tests/test_p05_zalo_ownership.py
python -B -m pytest -q -p no:cacheprovider tests/test_p05b_admin_connector_status.py tests/test_desk_p4_health.py tests/test_p37_operations.py tests/test_phase16_observability_and_rollout.py -k "not playwright"
python -B -m ruff check --no-cache app/core/connector_status.py app/core/mini_pc.py app/api/routes_ops.py tests/test_p05b_admin_connector_status.py
python -B -m mypy --no-incremental app/core/connector_status.py app/core/mini_pc.py
```

Kết quả ngoại tuyến đã xác nhận: `12 passed` cho hai bộ P0.5 (`7/7` P0.5B + `5/5` P0.5A), `36 passed` cho P0.5B + hồi quy sức khỏe/observability (`1 deselected` UI Playwright), `ruff` và `mypy` đều `0` lỗi.

## 4. Giới hạn hiện tại và F09 chờ nghiệm thu

- `host_push` (`acked_samples` / `pending_samples`) lưu trong RAM tiến trình API, mất khi khởi động lại và không dùng chung giữa hai tiến trình tách `api_only` / `worker_only`.
- Bằng chứng `DeskSyncEvent` bị giới hạn trong cửa sổ 24 giờ và chính sách cắt gọn `desk_sync_event_retention`; kênh không có tin khách mới quá cửa sổ sẽ báo `null` cho `last_ingress_evidence_*`.
- Webhook `zalo_oa` và `tiktok_business` hiện chỉ cập nhật `ExternalConnection.last_synced_at` (chưa ghi `DeskSyncEvent`), nên chỉ hiện ở `last_sync_at` / `last_sync_age_seconds`.
- Ca kiểm thử P0.5A `test_desk_relay_lease_blocks_contradictory_managed_and_relay_and_preserves_guards` vẫn cần biến môi trường `ADMIN_API_TOKEN` giả lập khi chạy trong worktree sạch không có `.env`.
- Kiểm tra chéo chủ phiên cho `poll_messages` và `mark_read` (nêu ở [tài liệu 97](97-p05-connector-ownership.md#4-việc-còn-lại-của-p05)) chưa nằm trong gói P0.5B này.
- **F09 trên thiết bị thật vẫn đang chờ nghiệm thu:** kết quả ngoại tuyến P0.5B chưa chứng minh dịch vụ Rust chạy nền khi đóng hẳn Desk/khay hệ thống, ngắt mạng/Bridge, khởi động lại Mini PC và chuyển chủ phiên trên Mini PC cùng hai máy Sale với tài khoản thử được phép.
