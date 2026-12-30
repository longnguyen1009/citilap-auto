# P0.7 · Kho tệp và cache trên Mini PC

Ngày 30/12/2026. Cơ sở kiểm tra là Bridge `7b13165` và Desk `fbe7929` cùng thay đổi trong hai cây làm việc. Phạm vi F06 theo [ma trận 88](88-unified-inbox-parity.md) và [kiến trúc 96](96-zalo-native-citilap-chat-architecture.md). Chưa nghiệm thu LAN trên hai máy Sale.

## Đường đi của tệp

1. Bridge giữ bản gốc trong `MEDIA_LIBRARY_DIR`. Đường lưu tệp Desk dùng SHA-256, kiểm tra kích thước và nội dung trước khi tái sử dụng. Kiểm tra quyền xem và quyền đọc tệp theo tài khoản trước khi tra cứu ảnh, kể cả yêu cầu tải tiếp.
2. Ảnh thu nhỏ WebP tối đa 360 px nằm trong `thumbs`. Web ưu tiên URL thumbnail do Bridge cấp và vẫn dùng URL gốc khi mở. Desk nhận được đường dẫn có đúng một biến thể `thumb` hoặc `original`. Nếu không thể ghi cache, Bridge dựng ảnh nhỏ trong bộ nhớ. Tệp trả về dùng `private, no-store`.
3. Desk giữ phần đã tải trong RAM và thử tiếp tối đa một lần khi GET nội bộ đứt giữa chừng. Phải có độ dài và ETag mạnh. Yêu cầu mới mang quyền hiện tại, Range và If-Range. Chỉ ghép khi nhận 206, cùng ETag, đúng Content-Range và đúng số byte. Nếu máy chủ trả 200, 403 hoặc thay đổi tệp thì bỏ phần dở. Không lưu phần dở qua lần tắt ứng dụng, không áp dụng cho CDN hay lệnh gửi.
4. Khi đang xem ảnh hoặc tài liệu, Desk Sale yêu cầu cập nhật quyền sau 10 giây thay vì đợi chu kỳ làm mới thông thường. Khi nhận thay đổi quyền, Desk xóa cache theo phạm vi, đóng trình xem và hủy tác vụ cũ. Kiểm tra lại trước thao tác clipboard và sau hộp thoại lưu. Web kiểm tra lại tin chứa ảnh nội bộ đang mở mỗi 10 giây. Khi xác minh thất bại, hủy thao tác đang chờ và đóng ảnh. Thu hồi không xóa bản đã lưu ngoài ứng dụng. Mạng lỗi hoặc ứng dụng bị treo có thể làm chậm cập nhật quyền.

## Dung lượng và khôi phục

| Biến cấu hình | Mặc định | Tác dụng |
|---|---:|---|
| `MEDIA_MIN_FREE_BYTES` | 536870912 | Chừa 512 MiB trước khi ghi tệp mới. Desk báo 507 khi thiếu chỗ. Bản đã có và còn nguyên vẫn đọc được. |
| `MEDIA_THUMB_BUDGET_BYTES` | 268435456 | 256 MiB cho thumbnail trên Host. Khi ghi mới, dọn WebP được tạo tự động theo thời điểm dùng gần nhất. Không xóa bản gốc, inbound hoặc tệp khác. |

Hai biến dùng đơn vị byte, không âm. Snapshot quản trị có hai ngưỡng và dung lượng ổ đĩa. Khi thiếu chỗ ghi bản gốc, Bridge thử dọn thumbnail trong kho nếu dung lượng có thể thu hồi là đủ. Khóa ghi hoạt động trong từng tiến trình. Nhiều tiến trình ghi cùng lúc có thể tạm vượt hạn mức. Desk giữ giới hạn sẵn có cho cache đĩa theo phạm vi là 256 tệp và 128 MiB.

Sao lưu bằng `infra/minipc/backup_321_nightly.ps1` với `-MediaLibraryDir` trỏ đúng kho đang dùng. Dừng ghi trong thời gian sao lưu để PostgreSQL và kho tệp nhất quán. Kiểm tra `manifest_sha256.txt`, phục hồi vào thư mục và DB cô lập, kiểm tra STOP_ALL và cách ly hàng đợi sau phục hồi trước khi bật dịch vụ. Không phát lại UNCERTAIN. Kiểm tra SHA-256 bản gốc rồi yêu cầu thumbnail khi không có thư mục thumbs. Thiếu bản gốc phải khôi phục từ bản sao lưu.

## Bằng chứng và giới hạn

Kết quả trên Windows với token giả lập và Chrome cục bộ. Bridge qua 152 ca, gồm 7 ca Chrome. Chạy thêm 12 ca media và attachment, 26 ca ngoài bộ lọc. Desk qua 46 ca. Kiểm tra quy tắc Rust, Ruff, cú pháp JS và bộ đối chiếu Web bằng Node đều đạt. Mypy vẫn báo 8 lỗi ở 5 tệp như mốc 99.

Gemini Neon Medium kiểm tra lại độc lập sau sửa và xác nhận đã xử lý 1 phát hiện mức vừa và 4 mức thấp. Chạy lại 7 ca Bridge và 8 ca Desk trong các bộ trên. Chưa có ca riêng để hủy đúng giữa lúc đọc luồng byte hoặc ngay sau khi mã hóa ảnh trước khi ghi clipboard hệ điều hành.

Từ `bridge`, đặt `P03_CHROMIUM_PATH` tới Chrome đã cài và `ADMIN_API_TOKEN` giả trong tiến trình kiểm tra.

```powershell
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider tests/test_phase1_media_and_mirror.py tests/test_phase17a_web_sale_rbac.py tests/test_p37_operations.py tests/test_desk_routing_media.py tests/test_desk_p3_media_private.py tests/test_p04e_acceptance.py tests/test_p1_1_zalo_chat_fidelity.py tests/test_p11_media_copy_browser.py
.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider tests/test_desk_bridge_contract.py tests/test_loop2_inbox_fullscreen_and_media.py tests/test_inbox_qa_media_validation.py -k "media or attachment"
node --check app/web/static/app.js
node --test tests/test_inbox_web_zalo_parity.mjs
```

Từ `desk` với CMake trên PATH.

```powershell
cargo test --locked --offline --test citilap_multisale_sync_cache --test desk_p07_resume --test phase11_permissions_and_cache_safety --test desk_ctdozlite_ux --test desk_zalo_chat_ui
python -B scripts/check_invariants.py
python -B tests/check_invariants_rules.py
```

- `test_phase17a_web_sale_rbac.py` dùng hai Sale giả, cùng tệp và khác quyền. Kiểm tra 206, 416, ETag cũ, 403 sau thu hồi và Sale còn quyền tiếp tục đọc.
- `test_phase1_media_and_mirror.py` kiểm tra hạn mức, giữ bản gốc, dựng lại ảnh và lỗi hết chỗ. `test_p37_operations.py` phục hồi SQLite và ảnh giả từ bản sao mã hóa, dựng lại thumbnail rồi kiểm tra hàng đợi.
- `desk_p07_resume.rs` dùng HTTP loopback giả lập mất kết nối. `phase11_permissions_and_cache_safety.rs` kiểm tra mất quyền khi đang mở ảnh và tài liệu, sau đó yêu cầu mở lại không được phát lệnh tải. `test_p11_media_copy_browser.py` kiểm tra Chrome với dữ liệu giả, gồm thu hồi quyền đính kèm trong khi vẫn đọc được hội thoại.
- Chưa chạy sao lưu hay khôi phục PostgreSQL thật, chưa thử ngắt LAN với hai máy Sale hoặc triển khai binary. Các mốc F09 và ghi bù P0.6 giữ trạng thái ở [biên bản 99](99-f09-host-native-audit.md).
