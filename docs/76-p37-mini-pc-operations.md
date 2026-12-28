# P3.7 — Vận hành Mini PC, quan sát và nghiệm thu ngoại tuyến

Tiếp quản phần P3.7 ngoại tuyến từ phiên Codex bị gián đoạn theo [kế hoạch triển khai Mini PC](70-mini-pc-desk-sale-gemini-plan.md), giữ nguyên toàn bộ diff sẵn có. HEAD gốc Bridge `96e303d`, Desk `4884522` (cả hai còn thay đổi chưa commit). Tài liệu này ghi lại hợp đồng vận hành, runbook triển khai Mini PC, bằng chứng kiểm thử bằng fixture và **danh sách rõ ràng các phần chưa chứng minh được**.

> **Gemini Neon Medium đã duyệt P3.7 ngoại tuyến**, gồm cả hai bản sửa ở mục 4.7. Mục 4.6 ghi kết quả lần rà soát đầu tiên. T15 và T16 còn thiếu bằng chứng thực tế ở mục 5.

---

## 1. Phân tách 6 trách nhiệm và khóa chống chạy trùng

| Trách nhiệm | Thành phần mã nguồn | Chạy ở `all` | Chạy ở `api_only` | Chạy ở `worker_only` |
| --- | --- | --- | --- | --- |
| 1. Bridge API & SSE | `app/api/__init__.py`, `app/cli.py serve` | Có | Có (kèm `DeskSyncDbTailer`) | Từ chối trước khi mở DB (exit 2 / `RuntimeError`) |
| 2. Connector từng nick | `ctdozlite_supervisor.py`, Desk Host | Theo cấu hình nick | Không khởi động daemon | Khởi động qua worker |
| 3. Worker tin nhắn & gửi đi | `app/core/worker.py`, `app/cli.py worker` | Có | Bị chặn (`API_ONLY`) | Có |
| 4. Media & thumbnail | `app/core/desk_media.py` (`mirror_inbound_cdn_images`) | Lịch media riêng, tối đa 15 bản ghi mỗi lượt | Không chạy vòng nền | Có trong vòng `_run_worker` |
| 5. AI & SLA nền | `app/core/desk_collab.py` (`escalate_overdue_waiting_conversations`) | Lịch SLA riêng và đường gọi API | Có đường gọi từ API, không chạy vòng nền | Có trong vòng `_run_worker` |
| 6. Đối soát & dọn khóa khởi động | `mark_crashed_sending_tasks_uncertain`, `clear_stale_idle_account_locks` | Có khi `serve` | Bỏ qua ở `api_only` | Có khi `worker` |

- **Khóa chống chạy trùng.** `serve` trong chế độ `all` và lệnh `worker` giữ cùng khóa `<PROFILES_BASE_DIR>/.bridge_launch_citilap_worker.lock`. Fixture thử lấy khóa hai lần trong một tiến trình, sau đó thử lấy lại khi đã nhả. Chưa thử hai tiến trình thật. Không chạy thêm worker bên cạnh `serve` chế độ `all` để bù vòng định kỳ.
- **Chặn lệch vai trò sớm:** `cli.main` từ chối `worker` khi `BRIDGE_PROCESS_ROLE=api_only` và từ chối `serve` khi `BRIDGE_PROCESS_ROLE=worker_only` với mã thoát `2` trước khi gọi `init_db()`. `BackgroundWorkerManager` (`start`, `run_single_cycle`, `restore_persisted_state`, `start_omnichannel_sync_daemon`) cũng chặn ở `api_only`.
- **Schema & tương thích:** Không sửa migration `0001`/`0002`, không thêm bảng bắt buộc mới.

---

## 2. Quan sát vận hành và cảnh báo

Triển khai tại `bridge/app/core/mini_pc.py`, `bridge/app/core/observability_rollout.py`, `bridge/app/api/routes_desk.py` và `bridge/app/web/templates/system.html`:

- **Độ trễ Host push theo bước (`record_push`):** Lưu trong bộ nhớ tiến trình có giới hạn 256 kết nối (`OrderedDict` + `Lock`), chỉ giữ `received_at`, `ack_ready_at` và các mốc số `lock_wait_ms`, `tx_hold_ms`, `commit_ms`, `total_ms`. Không lưu nội dung tin, mã tin, số điện thoại hay token.
- **Dung lượng & trạng thái hàng đợi (`enrich_admin_snapshot`):**
  - Chỉ gắn vào snapshot quản trị (`include_host_resources=True` và `allowed_set is None`); phiên Sale bị giới hạn phạm vi tài khoản không thấy `storage` và `host_push`.
  - `storage.database_bytes`: tính bằng `PRAGMA page_count * PRAGMA page_size` (SQLite) hoặc `pg_database_size(current_database())` (PostgreSQL).
  - `storage.media_asset_bytes`: tổng `MediaAsset.size_bytes` đã lập chỉ mục trong DB (chưa quét toàn bộ dung lượng vật lý trên ổ đĩa).
  - `queue.age_alert` và `connections[].queue_alert`: bật khi `oldest_queue_age_seconds >= sale_handoff_sla_seconds` và tự tắt khi tác vụ quá hạn kết thúc hoặc chuyển sang `UNCERTAIN`.
  - `/system` hiển thị vai trò Bridge, dung lượng DB/Media đã lập chỉ mục, số SSE đang mở, số lần reconnect/resync, tuổi hàng đợi lâu nhất, số `UNCERTAIN` và bảng thời điểm nhận lô / ACK gần nhất theo từng nick.

---

## 3. Runbook vận hành Mini PC (tham chiếu triển khai thực tế — chưa chạy live)

Chi tiết nền tảng nằm ở [65 — LAN, bảo mật và sao lưu](65-mini-pc-lan-sync-security-backup.md). Khi được chủ shop phê duyệt cửa sổ vận hành mới thực hiện các bước sau:

1. **Mạng LAN, HTTPS và tường lửa:**
   - Gán IP LAN cố định cho Mini PC (DHCP reservation). Giữ Bridge lắng nghe `127.0.0.1:8080`, chấm dứt TLS qua Reverse Proxy (`infra/minipc/Caddyfile`) hoặc Tailscale Serve trên cổng `443` với tắt buffering cho SSE (`X-Accel-Buffering: no`, `proxy_buffering off`).
   - Tường lửa Windows chỉ cho phép subnet LAN vào cổng `443`; giữ localhost-only cho PostgreSQL (`5432`), Redis (`6379`), 9Router (`20128`), Dify (`5001`), Chatwoot (`3000`) và cổng Zalo native (`17890–17909`).
2. **Nguồn điện và khởi động cùng máy:**
   - Tắt chế độ ngủ/ngủ đông khi cắm điện trên Mini PC (`powercfg` theo cấu hình Windows của shop) và cấu hình tự khởi động sau reboot bằng Task Scheduler gọi `infra/minipc/start_minipc_stack.ps1` (kiểm tra trước để không chạy chồng tiến trình).
3. **Sao lưu mã hóa đồng bộ mốc DB + Media:**
   - Dùng `infra/backup/manage_ops.ps1 -Action backup` (PostgreSQL) hoặc `sqlite3.backup()` (SQLite WAL) đi kèm bản sao `MEDIA_LIBRARY_DIR` cùng mốc thời gian (`infra/minipc/backup_321_nightly.ps1`, lịch qua `register_nightly_backup_task.ps1`), đóng gói mã hóa (AES-256/7z `-mhe=on`, `age` hoặc ổ mã hóa BitLocker) và lưu bản ngoài máy.
4. **Quy trình phục hồi an toàn (fail-closed) và quay lui:**
   - Dừng Bridge/worker trước khi ghi đè; không thay đổi `STOP_ALL` thật khi chưa đối soát.
   - Phục hồi đồng bộ DB + `MEDIA_LIBRARY_DIR` vào **môi trường cách ly chặn outbound** trước.
   - Chạy bắt buộc:
     ```powershell
     uv run python -m app.cli post-restore-quarantine --set-stop-all --database-url "<TARGET_DATABASE_URL>"
     uv run python -m app.cli doctor --database-url "<TARGET_DATABASE_URL>"
     ```
   - Xác minh `stop_all: true`, `PENDING/LEASED/SENDING` đã chuyển `QUARANTINED_RESTORE`, `UNCERTAIN` giữ nguyên, mẫu lịch sử và `MediaAsset` mở được, rồi mới kiểm soát mở khóa từng nick.
   - Khi quay lui: giữ nguyên DB/hàng đợi/nhật ký, khóa gửi nhánh gặp sự cố, quay về binary tương thích, đối soát mọi lệnh `UNCERTAIN`/`QUARANTINED_RESTORE`, không tự hạ migration phá dữ liệu và không tự gửi lại `UNCERTAIN`.

---

## 4. Bằng chứng kiểm thử ngoại tuyến (fixture cô lập)

- **Môi trường đo:** Windows `10.0.26200.0`, CPU `Intel(R) Core(TM) Ultra 5 225H`, RAM `31.4 GB`, Python `3.15.2`, pytest `9.2.0`, SQLite cục bộ chạy trong tiến trình (`offline_test_mode=True`, chặn outbound). Không đụng DB thật, không đụng phiên Zalo Long Citilap, không đổi `STOP_ALL` thật.

### 4.1. Lệnh đã chạy từ `bridge/`

```powershell
uv run --offline pytest -s -v --tb=short tests/test_p37_operations.py tests/test_p37_load.py
uv run --offline pytest -q --tb=short tests/test_phase4_split_process_and_doctor.py tests/test_phase16_observability_and_rollout.py tests/test_phase9_3_zalo_reboot_recovery.py tests/test_t03_t04_locks_quarantine_and_race.py tests/test_phase17a_web_sale_rbac.py tests/test_screen_completeness.py
uv run --offline ruff check app/core/mini_pc.py app/core/observability_rollout.py app/core/worker.py app/cli.py app/api/__init__.py app/api/routes_desk.py tests/test_p37_operations.py tests/test_p37_load.py
node --check app/web/static/app.js
uv run --offline mypy app
```

### 4.2. Kết quả từng lệnh

| Lệnh / Bộ kiểm thử | Mã thoát | Kết quả | Ghi chú |
| --- | ---: | --- | --- |
| `tests/test_p37_operations.py` + `tests/test_p37_load.py` | 0 | **9 passed, 0 failed, 0 skipped** (32.73s) | 6 ca vận hành/phục hồi giả lập + 3 mức tải 2/5/10 phiên |
| Bộ hồi quy liên quan (`phase4`, `phase16`, `phase9_3`, `t03_t04`, `phase17a`, `screen_completeness`) | 0 | **38 passed, 0 failed, 0 skipped** (47.42s) | 1 cảnh báo `StarletteDeprecationWarning`; xác nhận `/system`, `doctor`, `api_only`, `post_restore_quarantine` |
| `ruff check` (8 tệp P3.7) | 0 | **All checks passed** | Không lỗi lint trong phần P3.7 |
| `node --check app/web/static/app.js` | 0 | **Đạt** | Cú pháp JS hợp lệ |
| `uv run --offline mypy app` | 1 | **4 lỗi có sẵn ở 3 tệp ngoài P3.7** (116 tệp kiểm tra) | `ctdozlite.py:1560/1570`, `customer_profiles.py:354`, `routes_connections.py:1015` (giống mốc P3.4–P3.6; 0 lỗi ở `mini_pc.py` và các tệp P3.7) |

### 4.3. Số đo mô phỏng 2 / 5 / 10 phiên (`tests/test_p37_load.py`)

Mỗi mức tải chạy **201 tin** (1 mẫu lạnh đầu tiên + 100 mẫu bình thường có SSE + 100 mẫu mất kết nối/nối lại và giả lập mất ACK mỗi tin thứ 10 gây đẩy trùng). Không chạy FastAPI lifespan, delivery worker, trình duyệt hay nhà cung cấp thật.

| Số phiên mô phỏng | Lạnh `(ack, sync)` ms | Host ACK `[P50 / P95 / P99 / max]` ms | Sync bình thường `[P50 / P95 / P99 / max]` ms | Khôi phục sau ngắt `[P50 / P95 / P99 / max]` ms | Mất / trùng tin | Rò subscriber SSE |
| ---: | ---: | --- | --- | --- | --- | --- |
| 2 | `(50.37, 25.47)` | `17.53 / 20.58 / 23.97 / 31.95` | `5.62 / 6.55 / 7.15 / 7.42` | `5.71 / 6.39 / 6.99 / 8.13` | `0 / 0` (201/201) | `0` |
| 5 | `(33.78, 45.05)` | `17.94 / 22.46 / 28.37 / 48.19` | `13.76 / 17.36 / 18.25 / 19.00` | `13.35 / 16.69 / 18.08 / 18.30` | `0 / 0` (201/201) | `0` |
| 10 | `(33.11, 68.64)` | `19.29 / 22.97 / 28.03 / 31.80` | `42.94 / 51.77 / 53.66 / 54.94` | `49.63 / 54.45 / 57.72 / 59.00` | `0 / 0` (201/201) | `0` |

### 4.4. Đối chiếu log và chạy lại trên diff hiện tại

Bảng 4.3 giữ số đo đã ghi trước đó. Log riêng `%TEMP%/p37load2.log` ghi 3/3 trong 29,15 giây. P95 theo thứ tự ACK, đồng bộ, tải bù ở 2 phiên là 21,03 / 6,55 / 6,40 ms, 5 phiên là 21,38 / 14,93 / 16,29 ms và 10 phiên là 23,01 / 47,19 / 52,59 ms. Không gộp các lần đo. Log `p37ops.log` ghi 6/6. Bộ 39 ca trong `p37core.log` khác danh sách 38 ca mục 4.1.

Chạy lại từ `bridge` bằng `uv run --offline pytest -q -s --tb=short tests/test_p37_operations.py tests/test_p37_load.py`. Log `%TEMP%/p37-recheck.log` ghi **10/10 trong 17,19 giây**, mã thoát 0. Hai thông báo CLI từ chối sai vai trò là kết quả dự kiến. Ruff và cú pháp JS đạt. Đã thêm kiểm tra tắt/bật một bản ghi connector giả, kiểm tra ACK của bản ghi còn lại, mở lại bản sao SQLite bằng Session mới sau cách ly và so khớp nội dung đủ 201 tin mỗi mức tải.

| Phiên | Lần đầu ACK / đồng bộ | ACK | Đồng bộ | Tải bù |
| ---: | --- | --- | --- | --- |
| 2 | 22,54 / 23,39 | 8,43 / 11,35 / 14,78 / 15,36 | 2,41 / 3,69 / 4,78 / 5,55 | 2,35 / 3,07 / 4,71 / 5,02 |
| 5 | 15,63 / 30,28 | 8,19 / 10,12 / 12,56 / 14,08 | 5,80 / 8,28 / 8,78 / 9,96 | 5,94 / 7,77 / 9,42 / 9,51 |
| 10 | 13,62 / 46,19 | 8,32 / 10,81 / 13,49 / 14,03 | 25,72 / 28,41 / 29,38 / 29,80 | 25,56 / 28,52 / 29,52 / 30,68 |

Đơn vị ms, lần lượt P50 / P95 / P99 / lớn nhất sau mẫu đầu. Mỗi mức có 200 mẫu ACK, 100 mẫu đồng bộ và 100 mẫu tải bù. Gọi trực tiếp hàm xử lý Bridge. ACK đo đến khi hàm trả về, chưa đo HTTP hay Host nhận ACK. Đồng bộ đo đến khi cả nhóm đọc xong qua các Session riêng. Tải bù mô phỏng đăng ký lại sau một tin. Kiểm tra subscriber của bus nội bộ trở về mức ban đầu mỗi vòng. Chưa đo kết nối SSE qua mạng, UI, tồn đọng kéo dài, khởi động lạnh hệ điều hành hoặc ngắt tiến trình thật.

**Lưu ý trước vận hành.** Script `start_minipc_stack.ps1` có bước dừng tiến trình cũ. Script `backup_321_nightly.ps1` tạo dump và chép media tuần tự, có bước dọn thư mục cũ, không tự bảo đảm cùng mốc hoặc mã hóa. Chưa sử dụng các script này. Cần xác minh phạm vi đích, cô lập ghi hoặc dùng snapshot nhất quán, kiểm tra mã hóa và khôi phục trước khi cấu hình lịch.

### 4.5. Đối chiếu mã nghiệm thu T15, T16 (mục 7 tài liệu 70)

| Mã | Đã chứng minh bằng fixture ngoại tuyến | Chưa chứng minh / còn thiếu |
| --- | --- | --- |
| **T15** | Mô phỏng 2/5/10 phiên cục bộ trên SQLite với 201 tin, giả lập mất kết nối, mất ACK lặp lại mỗi 10 tin, kiểm tra khớp 201/201 không mất/trùng và không tăng số subscriber SSE; giả lập hết đĩa (`ENOSPC`) dọn `.tmp` và phục hồi khi thử lại; kiểm tra khóa 1 worker/gốc hồ sơ và cảnh báo hàng đợi quá hạn tự gỡ. | **Chưa thử** 2/5/10 máy Client thật qua LAN/HTTPS, **chưa có** soak liên tục 72 giờ, **chưa thử** tắt connector/dừng API/mất mạng thật trên Mini PC, **chưa đo** tranh chấp PostgreSQL đa tiến trình (`api_only` + `worker_only` chạy đồng thời thật). |
| **T16** | Diễn tập mã hóa/giải mã AES-256-GCM trên **SQLite tạm tổng hợp** + 1 ảnh PNG giả lập (`test_encrypted_restore_offline`): phát hiện sửa đổi ciphertext (`InvalidTag`), `PRAGMA integrity_check == ok`, `post_restore_quarantine` chuyển 3 tác vụ `PENDING/SENDING/LEASED` sang `QUARANTINED_RESTORE`, bật `STOP_ALL=True`, giữ nguyên `UNCERTAIN`, mở đúng lịch sử và ảnh, không đụng DB nguồn. | **Thiếu diễn tập phục hồi cô lập trên PostgreSQL / bản sao Mini PC thật** (`manage_ops.ps1 -Action backup/restore` + `robocopy` `MEDIA_LIBRARY_DIR` + `cli post-restore-quarantine` trên DB PostgreSQL tách biệt) và **chưa thử** quay lui binary/phiên bản cũ đọc dữ liệu mới. |

---

### 4.6. Kết quả rà soát độc lập

Gemini Neon Medium, `task_814e5cf66153` / `ctx_1223ac9f89e8`, kết luận **APPROVED cho phạm vi ngoại tuyến**. Phiên chỉ đọc đã kiểm tra diff Bridge, giữ nguyên Desk và chạy lại 10/10 ca vận hành và tải trong 30,30 giây, 38/38 ca hồi quy trong 29,10 giây với một cảnh báo Starlette. Ruff trên 8 tệp và kiểm tra cú pháp JS đều thoát 0. Mypy thoát 1 với cùng 4 lỗi có sẵn ở mục 4.2, không có lỗi mới trong P3.7.

Số đo riêng lần kiểm tra độc lập tính bằng ms. Sau cột lần đầu, mỗi ô ghi P50 / P95 / P99 / lớn nhất theo cách đo ở mục 4.4.

| Phiên | Lần đầu ACK / đồng bộ | ACK | Đồng bộ | Tải bù |
| ---: | --- | --- | --- | --- |
| 2 | 50,95 / 23,98 | 17,43 / 21,39 / 33,36 / 84,34 | 4,96 / 6,05 / 9,73 / 14,13 | 5,38 / 6,71 / 8,62 / 10,16 |
| 5 | 28,41 / 37,20 | 17,80 / 26,71 / 38,17 / 51,83 | 13,14 / 15,48 / 15,74 / 16,08 | 13,65 / 18,60 / 20,54 / 22,46 |
| 10 | 77,66 / 153,03 | 18,80 / 30,68 / 43,98 / 277,97 | 34,35 / 53,07 / 77,80 / 120,99 | 41,55 / 48,61 / 49,66 / 73,95 |

Mỗi mức khớp đủ 201 tin, không mất hoặc trùng và số subscriber nội bộ trở về mức ban đầu. Không có lỗi chặn trong phạm vi này. Hai lưu ý ban đầu về lịch nền và dung lượng lưu trữ đã được xử lý ở mục 4.7.

### 4.7. Hai bản sửa đã được duyệt lại ngoại tuyến

Gemini Neon Medium rà soát chỉ đọc tại `task_8887e5e2af5a` / `ctx_65cc5e37bffb`, xác nhận cả hai lưu ý đã được xử lý. Lần chạy độc lập đạt 64/64 trong 88,66 giây, một cảnh báo Starlette. Ruff và kiểm tra cú pháp JS thoát 0. Mypy thoát 1 với bốn lỗi cũ ở mục 4.2, không có lỗi mới trong P3.7.

Phiên rà soát nêu khả năng thiếu hằng `stat.FILE_ATTRIBUTE_REPARSE_POINT` trên POSIX. Kiểm tra tại máy thử cho thấy `Lib/stat.py` của CPython 3.15.2 khai báo trực tiếp hằng này với giá trị 1024. Chưa chạy trên POSIX để xác nhận nhận xét đó. Không có thay đổi mã nguồn sau khi duyệt.

- Khi chạy `serve` với `BRIDGE_PROCESS_ROLE=all`, trong phạm vi khóa sở hữu worker, Bridge chạy hai lịch riêng. Mỗi lịch chờ 15 giây trước lần đầu và sau mỗi lượt. Lỗi của một lịch chỉ ghi loại lỗi, không làm dừng lịch kia. Mỗi lượt dùng Session riêng. Khi tắt, Bridge báo dừng và chờ các lượt đang chạy hoàn tất trước khi nhả khóa. Nếu tải media chậm, thời gian tắt có thể kéo dài. Chế độ offline tắt hai lịch tự động. Fixture thay thế tác vụ và cấu hình riêng của bộ lập lịch, vẫn giữ chặn outbound toàn cục. Giữ điều kiện bỏ qua tải ảnh trong `heuristic_fallback`.
- `worker` tiếp tục dùng chu kỳ CLI và dùng chung hàm xử lý từng tác vụ. Không thêm lịch cho `api_only` hoặc chạy thêm tiến trình. Chưa thử vòng đời tiến trình thật.
- Chỉ quản trị có quyền xem tài nguyên máy thấy `media_folder_bytes` và `volume_total_bytes`, `volume_used_bytes`, `volume_free_bytes`. Thư mục tính kích thước logic của tệp thường, gồm tệp chưa lập chỉ mục và thumbnail, bỏ qua liên kết và điểm chuyển hướng bên trong. Kết quả quét được giữ 60 giây. Nếu vượt ngân sách 250 ms khi duyệt tệp hoặc không đọc được, giao diện hiện dấu gạch thay cho số liệu thiếu. Số liệu phân vùng lấy riêng qua `disk_usage` khi đọc snapshot. Tổng phân vùng bao gồm cả dữ liệu ngoài thư mục media.

Chạy tại `bridge` với fixture cô lập, đạt 64/64 trong 90,24 giây, một cảnh báo Starlette. Ruff và cú pháp JS đạt. Mypy còn bốn lỗi cũ ở mục 4.2.

```powershell
uv run --offline pytest -q --tb=short tests/test_p37_operations.py tests/test_p37_load.py tests/test_phase4_split_process_and_doctor.py tests/test_phase16_observability_and_rollout.py tests/test_phase9_3_zalo_reboot_recovery.py tests/test_t03_t04_locks_quarantine_and_race.py tests/test_phase17a_web_sale_rbac.py tests/test_screen_completeness.py tests/test_phase3_routing_sla_nightshift.py tests/test_phase1_media_and_mirror.py
uv run --offline ruff check app/core/mini_pc.py app/core/observability_rollout.py app/core/worker.py app/cli.py app/api/__init__.py app/api/routes_desk.py tests/test_p37_operations.py tests/test_p37_load.py
node --check app/web/static/app.js
uv run --offline mypy app
```

## 5. Phần chưa chứng minh được (không tuyên bố đạt)

1. **Khóa và khôi phục tiến trình.** Chưa kiểm tra hai tiến trình thật tranh khóa, khởi động lại API trong khi worker xử lý lệnh hoặc dừng và phục hồi connector thật.
2. **Không tuyên bố đạt LAN / HTTPS / tường lửa:** Chưa chạy Bridge sau Reverse Proxy/Tailscale Serve trên IP LAN cố định, chưa kiểm chứng chặn cổng nội bộ qua tường lửa Windows, chưa đo độ trễ mạng thật giữa Mini PC và máy Sale.
3. **Không tuyên bố đạt nhiều nick thật:** Chỉ dùng nick giả lập; chưa chạm phiên Long Citilap, chưa xác minh lại UIN Quyết (cổng 17891), chưa gửi tin thật ra khách hàng hay nhóm thật.
4. **Không tuyên bố đạt soak 72 giờ:** Mới có mô phỏng ngắn trong bộ nhớ/SQLite (201 tin/mức tải trong ~33 giây), chưa có theo dõi RAM/CPU/DB/WAL/backlog/SSE liên tục 72 giờ.
5. **Thiếu diễn tập phục hồi cô lập mức hạ tầng (PostgreSQL + Mini PC):** `test_encrypted_restore_offline` chỉ là fixture SQLite tổng hợp trong `tmp_path` khi mọi writer đứng yên; chưa diễn tập sao lưu/phục hồi PostgreSQL cô lập có tải thực và chưa thử quay lui binary thực tế.
6. **Chưa xác minh vận hành Windows dài hạn:** Chưa kiểm chứng chống ngủ máy, tự chạy sau reboot, không chạy chồng tiến trình khi `start_minipc_stack.ps1` chạy thật, và bản build release Desk / tiến trình đang chạy của shop chưa được cập nhật.
7. **Giới hạn chỉ số media.** Chưa đối chiếu số đo phân vùng trên Mini PC thực tế. Tổng kích thước logic tệp có thể khác số byte cấp phát vật lý. Thư mục lớn có thể vượt ngân sách quét.
