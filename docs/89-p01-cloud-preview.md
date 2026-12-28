# 89 — P0.1 · Bản thử Inbox dùng chung trên cloud

**Trạng thái: đang thực hiện; chưa đạt cổng chuyển P0.2.** Thực hiện theo [86](86-unified-inbox-zalo-pancake.md), [87](87-unified-inbox-rollout.md) và [88](88-unified-inbox-parity.md) trên checkout sạch ở 8189612, desk 2fbeaf4. Không dùng tài khoản, token hoặc dữ liệu thật.

## Bàn giao thử nghiệm

- `bridge/app/web/inbox_p01/`: một HTML/CSS/JS cho cả trình duyệt và vỏ Desktop thử riêng. Không được mount vào static của /inbox đang vận hành. Dữ liệu rõ nhãn giả, không có đường gọi API Bridge hoặc trình thực thi kênh.
- `fixture.json`: F01–F10 có đầu vào và đáp án cố định. F01–F06 có dữ liệu hiển thị trong bản thử; F07–F10 là đầu vào hợp đồng cho các đợt tiếp theo, chưa phải kiểm thử backend đạt.
- `app.inbox_preview`: HTTP chỉ loopback cổng ngẫu nhiên, danh sách tệp cho phép, kiểm tra Host, CSP, không ghi log yêu cầu, không nhận POST, không nhập Bridge runtime. Tệp ZIP chỉ chứa SVG giả. Mọi nháp, ghi chú và nút gửi trong bản thử đều chỉ tác động RAM UI. Không khởi tạo Zalo worker, DB hoặc API nghiệp vụ.
- Bố cục 3 cột, ngăn trượt màn hẹp, sáng/tối; lọc nick, tên gốc và biệt danh riêng, ghim, album theo thứ tự nguồn. F03 dùng **2×2** theo 88, không sao chép mẫu 2–1–1 của Desk84. F04 có 5/9 ảnh, trùng ID và người khác UID trùng tên. Tìm không dấu xuyên 150 tin và bỏ tin thu hồi, nhảy đúng ID, giữ nháp/neo cuộn; nút gửi mô phỏng bị khóa khi mất mạng hoặc IME đang ghép dấu. Phân quyền ở bản thử chỉ là mô phỏng hiển thị; **không** thay thế quyền kiểm tra trên Bridge.
- Vỏ Windows dùng pywebview/edgechromium có sẵn trong lock, private mode, không truyền token/JS API riêng, mở cùng URL loopback. Chưa thử WebView2 tại máy Windows thật. Không kết luận giới hạn điều hướng/clipboard hệ điều hành đã đạt.

## Chạy

Từ thư mục bridge (Python 3.12, uv sync --locked --group dev).

```bash
uv run python -m app.inbox_preview --browser
```

Mở URL loopback được in ra. Ctrl+C để dừng. Windows thử vỏ riêng:

```powershell
uv run python -m app.inbox_preview
```

Không dùng lệnh desktop.py, start stack hoặc bất kỳ URL/token của hệ thống thật. Không dán ảnh khách thật.

## Hợp đồng trước P0.2

Phiên bản fixture `p0.1-fixture-1` (chỉ thử UI, không phải API sản xuất). Dữ liệu có `account_id`, `conversation_id`, `peer_id`, `kind`, nguồn tên và biệt danh CRM riêng, tổng thành viên nullable, `sender_id`, `sequence`, `album.id/index/total`, `media.id`, thu hồi. Không dùng tên, số điện thoại hoặc ID người nhận trùng giữa nick làm khóa. Quyền `view`, `read_attachments`, `view_phone`, `send`, `assign`, `ai`, `export` tiếp tục do Bridge quyết định. Lệnh v2 phải theo hợp đồng 86: request_id, ID đích từ server, phiên bản ngữ cảnh/bàn giao, trạng thái QUEUED/UNCERTAIN và biên nhận; không tự gửi lại UNCERTAIN. Chưa đóng băng schema API vì chưa hoàn tất đối chiếu route, cấu hình quyền và WebView2.

## Bằng chứng tại cloud Linux ngày 28/12

| Hạng mục | Kết quả | Giới hạn |
|---|---|---|
| 5 bộ Bridge gốc (87 §7) | 49 đạt, 1 lỗi môi trường trước sửa | Test launcher giả lập đổi global os.name khiến pathlib thành WindowsPath trên Linux |
| Portability của test launcher | Đã sửa chỉ test, không đổi logic vận hành; ca riêng đạt | Windows thật vẫn cần chạy |
| 5 bộ Bridge + fixture/server | 51/51 đạt, 1 cảnh báo Starlette | Không xác minh production; không tính F07–F10 đạt |
| JS syntax/Ruff | Đạt trên tệp mới và test sửa | Không suy ra UI thật |
| Chromium headless | Chưa chạy được: executable hệ thống thiếu, tải browser lock bị HTTP 403, browser cloud khác không thấy loopback | Có test Playwright và workflow CI Linux/Windows để chạy lại |
| Rust 6 bộ gốc | Chưa chạy: cloud không có Cargo | Không sửa Rust ở đợt này |
| Windows WebView2, DPI, IME, clipboard thực, nội bộ/Zalo | Chưa thử | Bắt buộc trước chuyển P0.2 |
| Gemini Neon Medium độc lập | Chưa có Orca/Gemini trên cloud này | Không tự thay reviewer hoặc đánh dấu đạt |

CI chỉ chạy test offline và xuất ảnh P0.1, không dùng secrets hệ thống, không triển khai. Nếu Chromium CI đạt thì đó là bằng chứng mô phỏng browser; vẫn không thay thế WebView2 Windows, thiết bị và tài khoản thử. Tiếp tục P0.1 cho đến khi kiểm tra đủ điều kiện trong 87–88; không chuyển P0.2 sớm.

## Quay lui

Không có migration, API mới, tài khoản thật hoặc thay đổi đường vận hành. Đóng bản thử; bỏ nhánh thử/PR là đủ. Để chuyển thật phải tuân thủ 87 §4: thử khôi phục, xác định chủ phiên, dừng cấp lệnh, theo dõi lease và đối soát. Giữ Desk84/Bridge đang chạy cho đến khi đủ bằng chứng.
