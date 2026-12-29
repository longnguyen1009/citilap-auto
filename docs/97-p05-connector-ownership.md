# 97 — P0.5A · Kiểm soát chủ phiên Zalo và đường gửi

Gói đầu tiên của [P0.5 trong tài liệu 96](96-zalo-native-citilap-chat-architecture.md#gói-đầu-tiên-của-p05) xử lý một câu hỏi trước khi khởi động tiến trình hoặc gửi tin. Với tài khoản này, tiến trình nào được giữ phiên và nhận lệnh?

Bridge đọc các kết nối `zalo_ctdozlite` đang bật trong DB. Khi nhiều kết nối cùng nhận một tài khoản hoặc UIN, Bridge chặn khởi chạy và gửi qua các đường đã tích hợp. Người vận hành cần xác minh rồi xử lý cấu hình trùng. Bridge không tự chọn một kết nối theo thứ tự bản ghi.

## 1. Ma trận chủ phiên

Các UIN dưới đây là dữ liệu giả lập trong [test_p05_zalo_ownership.py](../bridge/tests/test_p05_zalo_ownership.py). Tài khoản tương ứng có dạng `acc_zalo_<UIN>`. Cột nhận mô tả đường dữ liệu dự kiến. Việc kiểm tra chéo các kết nối cho mọi luồng nhận còn nằm trong phần việc tiếp theo.

| UIN thử | Chủ phiên và chế độ | Nhận sự kiện | Đường lệnh | Khóa và giới hạn |
|---|---|---|---|---|
| 101001 | Tiến trình Rust do `ZaloProcessSupervisor` quản lý, `SUPERVISED_HEADLESS` | Bridge đọc qua cổng 17890 trên Mini PC | Gửi HTTP trực tiếp | Khóa khởi chạy, `ctdozlite.lock` trên tiến trình và `AccountLock` khi gửi. Không cấp lệnh relay. |
| 102002 | Phiên cục bộ hiện có, `LEGACY_LOCAL` | Bridge đọc qua cổng 17891 | Gửi HTTP trực tiếp | Giữ khóa của ứng dụng cục bộ và `AccountLock`. Supervisor không tự tiếp quản. |
| 103003 | Desk Host giữ phiên, `DESK_RELAY` | Host đẩy sự kiện về Bridge | Host xin lệnh qua `POST /api/desk/v1/zalo/outbound-lease` | `AccountLock` và thế hệ khóa. Chặn supervisor và gửi HTTP trực tiếp. |
| 104004 | Hai kết nối local và relay cùng bật | Cần đối soát | `BLOCKED` | `AMBIGUOUS_LOCAL_RELAY_SPLIT` |
| 105005 | Cờ relay là chuỗi thay vì boolean | Cần sửa cấu hình | `BLOCKED` | `MALFORMED_RELAY_MODE` |
| 106006 | Cổng đăng ký giám sát khác cổng đang cấu hình | Cần xác minh đăng ký | `BLOCKED` | `MANAGED_BINDING_MISMATCH` |
| 107007 | Cùng bản ghi bật relay và giám sát | Cần chọn một chế độ | `BLOCKED` | `CONFLICTING_RELAY_AND_MANAGED` |
| 110010 | Hai bản ghi cùng UIN | Cần đối soát | `BLOCKED` | `AMBIGUOUS_UIN_BINDING` trên bản ghi hợp lệ bị trùng |

## 2. Điểm kiểm tra trong mã

- [zalo_ownership.py](../bridge/app/connectors/zalo_ownership.py) đọc riêng các cột định danh, trạng thái bật và cấu hình. Tra cứu lại theo ID giúp phát hiện đối tượng cũ sau khi DB đổi chế độ. Truy vấn này giữ nguyên chỉnh sửa ORM chưa lưu trên tài khoản khác. Kiểm tra định dạng UIN, tên tài khoản, kiểu cờ relay, trùng cổng local và thông tin đăng ký giám sát. Không ghi DB, thêm bảng hay mở API mới.
- [ctdozlite_supervisor.py](../bridge/app/connectors/ctdozlite_supervisor.py) đối chiếu danh sách khi chạy `reconcile_tick`, trước khi khởi chạy và ngay sau khi tạo tiến trình. Chỉ chạy `--mode host --api-only` cho kết nối đã đăng ký hợp lệ. Khi mất quyền, chỉ dừng tiến trình con do supervisor giữ handle. Giữ quy tắc cách ly sau khôi phục, `STOP_ALL`, điều kiện phục hồi sau reboot và giới hạn ba lần khởi động trong năm phút.
- [ctdozlite.py](../bridge/app/connectors/ctdozlite.py) kiểm tra trước khi mở HTTP và kiểm tra lại sau khi xác minh danh tính trong `dispatch_text` và `dispatch_file`. Nếu tài khoản, UIN, đích, cổng hoặc thế hệ đăng ký thay đổi, dừng trước khi gửi. Khi có thể đã gửi nhưng mất biên nhận, giữ `UNCERTAIN` để đối soát.
- [routes_desk.py](../bridge/app/api/routes_desk.py) kiểm tra chủ phiên trước khi cấp lệnh relay. Vẫn kiểm tra vai trò, quyền theo tài khoản, `STOP_ALL`, tài khoản hoạt động và thế hệ khóa. Không chuyển lệnh sang đường khác khi bị chặn.

## 3. Cách kiểm tra ngoại tuyến

Chạy từ `bridge/` trong môi trường thử cô lập. Dùng tiến trình giả và HTTP mock. Không dùng hồ sơ thật hoặc gửi tin ra kênh.

```powershell
.venv/Scripts/python.exe -B -m pytest -q tests/test_p05_zalo_ownership.py tests/test_phase9_2b_zalo_supervisor.py tests/test_ctdozlite.py tests/test_unified_inbox_p02_connector.py
.venv/Scripts/python.exe -B -m pytest -q tests/test_phase9_3_zalo_reboot_recovery.py tests/test_phase9_zalo_port_registry.py tests/test_ci02_zalo_send_uncertainty.py tests/test_p11_reactions.py
.venv/Scripts/python.exe -B -m pytest -q tests/test_p04e_acceptance.py::test_p04e_h2_f07_real_lease_fencing_uncertain_no_re_lease_and_genuine_receipt
```

Ca mới bao gồm chuyển từ kết nối chạy nền sang cấu hình xung đột, mất quyền khi đang tạo tiến trình, bảo vệ tiến trình bên ngoài, thay đổi cấu hình giữa bước xác minh và gửi, cùng điều kiện cấp lệnh relay. F07 kiểm tra không cấp lại lệnh chưa rõ kết quả và tiếp nhận biên nhận hợp lệ.

## 4. Việc còn lại của P0.5

- **Đường nhận và mốc đọc.** Kiểm tra chéo chủ phiên cho `poll_messages` và `mark_read`. Hiện `_port` đã chặn cờ relay sai kiểu nhưng chưa áp dụng đủ quy tắc chéo bản ghi cho mọi đường này.
- **Khôi phục thông tin nhóm.** Desk lấy thông tin nhóm lúc khởi động và xóa cache khi mất kết nối. Kiểm tra tải lại sau khi nối lại để tránh thiếu tổng thành viên. Không suy tổng từ số người trong một trang.
- **P0.5B.** Bổ sung trạng thái quản trị gồm thời điểm nhận sự kiện cuối, độ trễ, lý do dừng và lệnh cần đối soát. Giới hạn theo quyền, không ghi token hay nội dung khách hàng.
- **F09 trên thiết bị.** Dùng tài khoản thử được phép, Mini PC và hai máy Sale. Đóng hẳn GUI và khay hệ thống, ngắt mạng và Bridge, khởi động lại Mini PC rồi đổi chủ phiên có kiểm soát. Ghi số tiến trình, số lần thực thi, mốc đọc và biên nhận. Lỗi trước khi gửi phải có 0 lần gửi. Khi đã gửi nhưng mất phản hồi, chỉ có 1 lần thực thi. Không cho phép hai chủ phiên hoặc chấp nhận biên nhận sai thế hệ.

Kết quả ngoại tuyến chưa chứng minh binary Rust chạy xuyên suốt khi đóng Desk trên máy thật. Giữ trạng thái chờ nghiệm thu trước khi mở thử.
