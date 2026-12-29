# 95 — Bằng chứng xác minh PostgreSQL 16 cô lập cho P0.4 A–E

Ngày 29/12/2026 (ICT) · Đối chiếu [kế hoạch 92](92-p04-inbox-plan.md), [nhật ký 93](93-p04-progress.md), [hồ sơ nghiệm thu offline 94](94-p04e-acceptance.md) và [ma trận 88](88-unified-inbox-parity.md).

> [!IMPORTANT]
> Toàn bộ ca kiểm thử trong tài liệu này chạy trên **PostgreSQL 16 thật tạm thời và cô lập** (container loopback dùng image có sẵn, tên DB ngẫu nhiên `citilap_test_*`, thông tin xác thực nội bộ tiến trình, schema tạm `citilap_pgtest_*` tự xóa sau mỗi ca, container tự hủy `--rm`). **Không** kết nối DB hiện có, không đọc `.env`, không gửi tin hay gọi mạng ra ngoài. Kết quả này **chưa mở thử nghiệm nội bộ hay triển khai chính thức**.

---

## 1. Mốc mã nguồn & Tệp mới

- **Bridge HEAD:** `e6ebb5830023fc2dcc6a091e248b63426439fe16` (giữ nguyên toàn bộ thay đổi P0.4A–E chưa commit; không sửa mã nguồn sản phẩm trong bước này)
- **Desk HEAD:** `2bc6653f93b7c1707cd90ba3919f9134ee3bf9d6` (không thay đổi)
- **Tệp kiểm thử mới:** `bridge/tests/test_p04_postgres.py` (`git hash-object`: `c33eee1b40dca3a8f39a37067f7b831952fc35d9`)
- **Runner PG16 dùng:** `%LOCALAPPDATA%\Temp\citilap_p04_pg16_run.py` (không chỉnh sửa; lưu ý Orca gán `$env:TEMP` riêng theo từng worker nên đường dẫn thực của file do điều phối tạo nằm tại `Join-Path $env:LOCALAPPDATA "Temp\citilap_p04_pg16_run.py"`).

---

## 2. Lệnh tái lập & Kết quả thực tế

| # | Phạm vi | Lệnh tái lập (từ `bridge/`) | Đạt | Lỗi | Bỏ qua | Ghi chú |
|---|---|---|---|---|---|---|
| 1 | Ruff | `uv run --offline ruff check tests/test_p04_postgres.py` | 0 lỗi | 0 | 0 | `All checks passed!` |
| 2 | PostgreSQL 16 thật (P0.4 A–E — lượt triển khai) | `$runner = Join-Path $env:LOCALAPPDATA "Temp\citilap_p04_pg16_run.py"; uv run --offline python $runner tests/test_p04_postgres.py` | 4 | 0 | 0 | `Ephemeral PostgreSQL 160016` (`16.x`, schema `citilap_pgtest_*`), `6.02s`, 1 cảnh báo `StarletteDeprecationWarning`, container đã dừng (`--rm`) |
| 3 | PostgreSQL 16 thật (P0.4 A–E — điều phối Gemini Neon kiểm lại độc lập) | `Push-Location bridge; $runner = Join-Path $env:LOCALAPPDATA "Temp\citilap_p04_pg16_run.py"; uv run --offline python $runner tests/test_p04_postgres.py` | 4 | 0 | 0 | `Ephemeral PostgreSQL 160016`, `6.24s`, 1 cảnh báo `StarletteDeprecationWarning`, container tạm tự hủy (`--rm`) |
| 4 | PostgreSQL 16 thật (P0.4 A–E — reviewer chỉ đọc độc lập `task_a589c433a97e` / `ctx_fb3618d9d8bc`) | `Push-Location bridge; uv run --offline ruff check tests/test_p04_postgres.py; $runner = Join-Path $env:LOCALAPPDATA "Temp\citilap_p04_pg16_run.py"; uv run --offline python $runner tests/test_p04_postgres.py` | 4 | 0 | 0 | **APPROVE** (`Ephemeral PostgreSQL 160016`, `7.46s`, 1 cảnh báo, container tạm tự hủy `--rm`, `ruff` 0 lỗi, không sửa mã sản phẩm) |
| 5 | Đối chiếu baseline `e6ebb58` (worktree tách riêng sạch `citilap-baseline-e6ebb58`) | `git worktree add --detach $wt e6ebb58; Push-Location "$wt\bridge"; & "$repo\bridge\.venv\Scripts\python.exe" $runner tests/test_postgres_concurrency.py` | 34 | 1 | 0 | `Ephemeral PostgreSQL 160016`, `126.50s`, lỗi duy nhất `test_pg_parallel_inbox_100_customers` (`QueuePool limit of size 6 overflow 4 reached, timeout 30.00`), container và worktree tạm đã xóa sạch |

---

## 3. Bằng chứng chi tiết 4 ca kiểm thử trên PostgreSQL 16 thật

Mỗi ca đều khẳng định trực tiếp `engine.dialect.name == "postgresql"`, `SHOW server_version` bắt đầu bằng `16.` và `SELECT current_schema()` bắt đầu bằng `citilap_pgtest_` (tuyệt đối không fallback SQLite, không bỏ qua):

1. **`test_pg_p04a_search_around_ties_acl_masking_and_non_marking` (P0.4A):**
   - 155 tin nhắn gồm cụm trùng thời gian (`indices 40..49`, `TIMESTAMP WITH TIME ZONE`), 2 tin `"điện thoại"` hợp lệ ở đầu/cuối, 1 tin `"điện thoại"` đã thu hồi, SĐT `0911222333`, tên tệp `secret_invoice_pg.pdf`, và hội thoại thuộc tài khoản khác.
   - Tìm kiếm phân trang vượt 10 trang (`scan_limit=12`, qua cả các trang quét rỗng) trả đúng `["mpg_0150", "mpg_0005"]`, loại tin thu hồi, `Cache-Control: no-store, private`.
   - Tìm theo SĐT bị ẩn và tên tệp bị từ chối trả `0` kết quả; không lộ SĐT/tên tệp trong payload.
   - `GET /messages/around/mpg_0044` trả cửa sổ đúng thứ tự trong cụm trùng thời gian + cursor tương thích; mục tiêu sai hội thoại trả `404`; hội thoại ngoài phạm vi trả `403`.
   - Tìm kiếm và `around` không làm thay đổi trạng thái chưa đọc (`is_unread=True`).
2. **`test_pg_p04c_group_rename_crm_alias_and_album_identity` (P0.4C):**
   - Đổi tên nhóm `Nhóm 72001` -> `A` -> `B` -> `C` với `autoCopiedCustomerName` không tạo biệt danh CRM giả; nhóm có biệt danh CRM thật `"Khách VIP Laptop PG"` giữ nguyên biệt danh qua lần đổi tên nguồn và giữ tổng thành viên chính thức `25`.
   - Album 4 ảnh thứ tự slot `(3, 1, 0, 2)` cùng `sender_id="uid_same_author_pg"` lưu và trả đúng qua Desk API trên PG16.
3. **`test_pg_p04d_inventory_backfill_dirty_session_rollback_rebind_stop_resume_and_replay` (P0.4D):**
   - Kiểm kê chỉ đọc cô lập chính xác `conn_pg_d1` khỏi `CONN_PG_D1` và `conn_pg_d1:sub` trên PG16.
   - **Xác minh đường nhánh non-SQLite `DIRTY_CALLER_SESSION`:** trên PostgreSQL, phiên đã mở transaction (`db.in_transaction() == True`, kể cả sau `SELECT` hoặc có đối tượng `pending` kể cả khi `should_stop=lambda: True`) bị từ chối fail-closed với `BackfillScopeError("DIRTY_CALLER_SESSION")` mà không `commit` hay `rollback` dữ liệu của caller.
   - **Biên `String(512)` của PostgreSQL trên `sync_checkpoints.last_cursor`:** cursor dài `513` ký tự bị từ chối `INVALID_NEXT_CURSOR` trước khi chạm DB; cursor đúng `512` ký tự lưu thành công vào PG16.
   - Lỗi trang 2 rollback sạch trang 2, giữ nguyên trang 1 đã commit; phiên PG mới đọc lại checkpoint, tôn trọng `should_stop`, hoàn tất trang 2, chạy lại từ đầu idempotent (`groups_updated=0`), giữ biệt danh CRM; đổi `ExternalConnection.account_id` từ phiên PG thứ hai giữa hai trang bị chặn `CONNECTION_BINDING_CHANGED` và không chạm dữ liệu tài khoản mới.
4. **`test_pg_p04e_independent_sale_reads_media_no_store_and_real_lease_uncertain` (P0.4E):**
   - Hai Sale có `StaffRead` độc lập trên PG16 (Sale A đánh dấu đã đọc, Sale B vẫn chưa đọc).
   - Cả Host và Sale nhận `Cache-Control: private, no-store` trên cả 3 route media; thu hồi quyền giữa phiên chặn `403` ngay.
   - Đường dẫn thật `auto-bind` -> gửi lặp cùng `request_id` tạo đúng 1 `Task` -> `outbound-lease` -> `outbound-complete` (biên nhận thật từ fake connector -> `SUCCEEDED`, lặp `409`) -> tin 2 mất ACK -> `mark_crashed_sending_tasks_uncertain` -> `UNCERTAIN`, `outbound-complete` muộn `409`, phiên relay mới gọi `outbound-lease` nhận `leased=None`, gửi `request_id` khác bị chặn `409`.

---

## 4. Đối chiếu baseline `e6ebb58` & Phân tích chỉ đọc lỗi `QueuePool` ở `test_pg_parallel_inbox_100_customers`

(Đối chiếu kết quả chạy PG16 trước đó trên cây làm việc `test_unified_inbox_p03_postgres.py` + `test_postgres_concurrency.py`: `38 pass, 1 fail`, lỗi `QueuePool limit of size 6 overflow 4 reached, connection timed out, timeout 30.00`.)

### Xác minh thực nghiệm trên worktree tách riêng tại baseline `e6ebb58`
- Tạo detached worktree sạch tại `e6ebb58` (`%LOCALAPPDATA%\Temp\citilap-baseline-e6ebb58`, không chứa bất kỳ thay đổi P0.4 nào) và chạy `tests/test_postgres_concurrency.py` bằng cùng runner PG16 cô lập (`Ephemeral PostgreSQL 160016`).
- Kết quả trên **baseline `e6ebb58`**: `1 failed, 34 passed, 1 warning in 126.50s` — tái hiện **y hệt** lỗi ở `test_pg_parallel_inbox_100_customers`:
  - Stack trace: `worker.py:914` (`dispatched += self._send_ready(...)`) -> `worker.py:883` -> `worker.py:354` -> `worker.py:628` -> `worker.py:998` -> `worker.py:2184` (`session.flush()`) -> `sqlalchemy.exc.TimeoutError: QueuePool limit of size 6 overflow 4 reached, connection timed out, timeout 30.00`.
- **Kết luận đối chiếu:** Đây là lỗi **có sẵn từ baseline `e6ebb58`**, **không phải hồi quy do P0.4** (cả `worker.py`, `engine.py`, `db.py`, `test_postgres_concurrency.py`, `test_token_optimized_parallel_architecture.py` đều có `git diff e6ebb58` trống).

### Nguyên nhân gốc xác minh từ mã nguồn (Không chỉnh pool để che lỗi)
- `bridge/tests/test_postgres_concurrency.py:117-118`: fixture `pg_session_factory` đặt `pool_size=6, max_overflow=4` (tối đa **10** kết nối PG đồng thời, `pool_timeout=30s`).
- `bridge/tests/test_token_optimized_parallel_architecture.py:694, 714, 850`: `check_parallel_load` chạy `orch.process_connector_conversations_parallel(..., max_workers=20)` cho **100 hội thoại** trên cùng 1 `account_id`, với 20 luồng worker `_prepare_connector_reply` đồng thời xin kết nối và tranh chấp khóa trên cùng hàng `Account`.
- Luồng chính gọi `self._send_ready(...)` cho từng job hoàn tất; trong `_execute_connector_outbound_task_impl` (`worker.py:2184`), sau khi trả kết nối trước lúc gọi outbound mock, `session.flush()` phải mượn lại 1 kết nối từ `QueuePool` 10 kết nối đang bị 20 luồng chuẩn bị tranh giành liên tục, dẫn tới đói kết nối vượt ngưỡng `30s`.
- **Quyết định:** **Không** tăng `pool_size` / `max_overflow` trong fixture chỉ để che lỗi; giữ nguyên `test_postgres_concurrency.py` và `worker.py` ngoài phạm vi P0.4 để xử lý triệt để ở gói điều phối concurrency riêng.

---

## 5. Giới hạn còn lại — HOLD / NO-GO

- **Đã xác minh PG16 cô lập cho P0.4 A–E (dữ liệu tổng hợp):** `4/4` ca PG16 mới (`test_p04_postgres.py`) đạt độc lập 2 lượt (`6.02s` và `6.24s`); lỗi `QueuePool` ở `test_pg_parallel_inbox_100_customers` đã được chứng minh tái hiện y hệt trên baseline `e6ebb58` (không phải hồi quy P0.4, không chỉnh pool để che lỗi).
- **HOLD mở thử nghiệm nội bộ & NO-GO triển khai chính thức / merge / deploy:**
  1. **Physical Windows WebView2 / DPI 125–150% / bộ gõ tiếng Việt IME thật (A01–A02):** **HOLD / NO-GO** — chưa kiểm chứng trên máy Windows vật lý.
  2. **Mini PC / LAN & đóng cửa sổ Desk giữ connector Rust chạy nền độc lập (A04 / F09):** **HOLD / NO-GO** — chưa kiểm chứng trên Mini PC/LAN thật.
  3. **Tài khoản Zalo thử nghiệm thật & Production DB:** **HOLD / NO-GO** — dữ liệu hoàn toàn tổng hợp với fake connector; tuyệt đối không chạm profile Long Citilap, không chạm DB production (`citilap-postgres`), không gửi tin thật.
  4. **Lỗi tải `QueuePool` có sẵn từ baseline `e6ebb58` (`test_pg_parallel_inbox_100_customers`):** theo dõi và xử lý ở gói concurrency riêng, không chỉnh pool chỉ để che lỗi.
