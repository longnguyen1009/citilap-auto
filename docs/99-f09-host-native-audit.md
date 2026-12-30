# F09 trên Host và đối chiếu Native → Bridge

Ngày 30/12/2026, giờ UTC+7. **F09 đạt một phần. Chưa mở ghi bù hoặc triển khai cho Sale.**

## Phạm vi

- Host REDMI Book Pro 16, Windows, một tài khoản do chủ máy chỉ định. Không có hai máy Sale. Không mở phiên thứ hai để thử va chạm trên dữ liệu thật.
- Bridge `fdbb5c2` cùng thay đổi tại cây làm việc. Desk và gitlink `fbe7929e`. PostgreSQL `0021_inbox_v2_requests`. Rust 0.2.1 biên dịch bằng `cargo build --locked --offline --release --bin ctdozlite`. SHA-256 của binary là `C5FED119538B30A78D6B1F5059B5EE187220139268AC5DCF33F7660E36703570`.
- Chạy riêng supervisor cho một binding đã đăng ký, xác minh UIN trong RAM, không gọi worker gửi, AI, Chatwoot hay API đánh dấu đã đọc. Không sửa STOP_ALL. Không chạy GUI hoặc khay Desk. Lưu trạng thái supervisor và dữ liệu nhận Native. Các lượt thử nhập tin dùng giao dịch PostgreSQL ngoài với savepoint và rollback.

## Quan sát

| Giờ | Bằng chứng |
|---|---|
| 09:02:07 | Supervisor chặn khởi động với `SAME_BOOT_CHILD_RUNNING`. Trạng thái cũ `CONNECTED` từ 08:21:34 hôm trước. Không có PID, listener hoặc khóa thư mục. Không suy đoán tiến trình đã thoát chỉ từ thời gian cũ. |
| 09:03:04–08 | Đăng ký lại bằng `enroll_managed_connection` cho đúng thư mục đã xác minh. Không đổi phiên đăng nhập. `CONNECTED`, listener bật, đúng UIN, khóa được giữ. PID 33020 không đổi qua ba vòng kiểm tra. |
| 09:04:18 | Khi API Bridge và GUI không chạy, số ID tin đến trong SQLite tăng từ 8.050 lên 9.178. Có tải lại lịch sử. Chưa xác nhận một tin thử có thời điểm gửi sau lúc tắt GUI. |
| 09:04:37–56 | Dừng đúng child có handle. Supervisor báo BACKOFF rồi STARTING và CONNECTED với PID 8472. Mất khoảng 19 giây từ lúc dừng, 14,84 giây từ vòng kiểm tra phục hồi. Mỗi lần quan sát chỉ có một tiến trình connector và không có cửa sổ. |
| 09:05:31–53 | Vẫn có thêm 1.128 ID tin đến so với ban đầu. Trước và sau restart, mỗi lần thử Bridge nhập 356 tin, nhận diện 714 trùng, 0 bị từ chối, `partial_read=true`. Hai giao dịch riêng đều rollback. Đã dừng child và đưa supervisor về chờ worker. |
| 09:08:20–31 | Kiểm tra bản sửa dừng sạch. PID 3280 kết nối, sau đó thoát và ghi STOPPED lúc 09:08:27. Một supervisor mới khởi động PID 30172, kết nối sau 4,4 giây với cùng binding và generation. Không đăng ký lại. |
| 09:08:32–59 | Trong cùng giao dịch ngoài, số tin tài khoản lần lượt là 8.487 → 8.843 → 8.843. Lượt 1 thêm 356, trùng 714. Lượt 2 thêm 0, trùng 1.070. Đều đọc một phần và không từ chối bản ghi. Sau rollback còn 8.487. Dừng sạch, xác minh STOPPED, không giữ khóa hoặc cổng. |

## Xử lý lỗi và kiểm tra

Bridge qua 96 ca ngoại tuyến, một cảnh báo Starlette. Gemini Neon Medium kiểm tra lại độc lập sau sửa, qua 14 ca ownership và 2 ca cold boot. Kết thúc thử đã dừng connector và Docker Desktop như trước khi thử. Không thay đổi trạng thái Tailscale.

Lệnh chạy trong `bridge` với `ADMIN_API_TOKEN` giả lập cho riêng tiến trình kiểm thử:

```powershell
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider tests/test_desk_zalo_sync.py tests/test_p05b_admin_connector_status.py tests/test_p05_zalo_ownership.py tests/test_phase9_2b_zalo_supervisor.py tests/test_phase9_3_zalo_reboot_recovery.py tests/test_phase9_zalo_port_registry.py tests/test_ctdozlite.py tests/test_unified_inbox_p02_connector.py tests/test_p04e_acceptance.py::test_p04e_h2_f07_real_lease_fencing_uncertain_no_re_lease_and_genuine_receipt --tb=short -x
```

- `ctdozlite.py` kiểm tra chủ phiên trước khi đọc, sau xác minh UIN và trước khi đổi offset. Mốc đọc phải qua kiểm tra chủ phiên, khóa tài khoản và xác minh lại trước POST.
- `worker.py` và `ctdozlite_supervisor.py` ghi nhận dừng sạch sau khi xác minh child đã thoát, khớp binding, chủ tiến trình và lượt khởi động. Không tự xóa trạng thái khi không xác minh được tiến trình. Nếu worker bị ngắt đột ngột và mất handle, vẫn có thể cần kiểm tra thủ công.
- Review độc lập phát hiện nguy cơ mất bằng chứng CONNECTED khi dừng sạch trước reboot. Đã bổ sung kiểm tra bằng chứng theo boot trước, giữ điều kiện opt-in. Thử đường này bằng boot marker giả sau lượt 09:08, không reboot Host.
- Rust `cargo test --locked --offline --test managed_headless` qua 6 ca. Ruff qua các tệp thay đổi. Mypy báo 8 lỗi trong 5 tệp phụ thuộc không sửa ở gói này gồm `zalo_ownership.py`, `zalo_mcp.py`, `phone_lookup.py`, `routes_ops.py` và `routes_desk.py`.

## Đối chiếu chỉ đọc

Từ thư mục `bridge`, dùng `.venv/Scripts/python.exe -B -m scripts.native_history_audit --port 17890`. Công cụ xác minh chủ phiên và chủ SQLite, đọc theo lô 500, đối chiếu tài khoản, kênh, ID tin, hội thoại, loại nhóm và UID người gửi. Chỉ in số đếm. Chỉ số matched tính theo định danh tin và hội thoại. Chênh lệch người gửi được đếm riêng. Không đánh giá nội dung, avatar, CRM, thu hồi, trích dẫn hoặc bố cục album bằng các số này.

| Mẫu | Native | Khớp | Thiếu ở Bridge | Nhóm | Cá nhân | Đến | Đi |
|---|---:|---:|---:|---:|---:|---:|---:|
| Trước kết nối | 8.637 | 7.360 | 1.277 | 1.277 | 0 | 1.271 | 6 |
| 09:04 | 9.808 | 7.360 | 2.448 | 2.347 | 101 | 2.399 | 49 |

Không phát hiện xung đột binding hoặc UID trong các mẫu đã ghép. Số thiếu chỉ là chênh lệch tại thời điểm đọc khi worker đồng bộ dừng. Không tự gửi lại tin đi hoặc ghi bù từ số đếm.

## Còn mở

Theo [88](88-unified-inbox-parity.md) và [96](96-zalo-native-citilap-chat-architecture.md), còn cần thử đóng GUI đang hoạt động, tin thử có ID xác định trước/trong/sau mất kết nối, ngắt mạng, dừng API đang đồng bộ, khởi động lại máy, hai Sale qua LAN, mốc đọc và số lần thực thi lệnh có biên nhận. Chưa chứng minh nhận đủ mọi trang. Không thử gửi tới khách hàng. P0.6 mới có đối chiếu trước ghi. Chưa nghiệm thu F01–F05.
