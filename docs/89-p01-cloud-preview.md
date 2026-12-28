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
| Chromium headless | **CI lần 1 và 2, 52/52 trên mỗi Ubuntu/Windows** ([run 1](https://github.com/longnguyen1009/citilap-auto/actions/runs/52245063708), [run 2](https://github.com/longnguyen1009/citilap-auto/actions/runs/52245831323), commit UI 2bdb5a2). Cloud trực tiếp thiếu browser | 10 ảnh mỗi OS, DPR mô phỏng; run 2 xác minh cả phần UI lấy cảm hứng Pancake |
| Rust 6 bộ gốc | Chưa chạy: cloud không có Cargo | Không sửa Rust ở đợt này |
| Windows WebView2, DPI, IME, clipboard thực, nội bộ/Zalo | Chưa thử | Bắt buộc trước chuyển P0.2 |
| Gemini Neon Medium độc lập | Chưa có Orca/Gemini trên cloud này | Không tự thay reviewer hoặc đánh dấu đạt |

CI chỉ chạy test offline và xuất ảnh P0.1, không dùng secrets hệ thống, không triển khai. Kết quả Chromium là bằng chứng mô phỏng browser; không thay thế WebView2 Windows, thiết bị và tài khoản thử. Tiếp tục P0.1 cho đến khi kiểm tra đủ điều kiện trong 87–88; không chuyển P0.2 sớm.

Đã đối chiếu ảnh synthetic Windows 1600×900 sáng và 480×760 tối của run 2. ZIP artifact 18029731907 SHA-256 `bfccaf57c4fe5b1c42fa0b2b717caa4e6cc7a8266e4e88706734b4832dca9e26` khớp. Thẻ nhanh, lọc, mẫu trả lời và tab thông tin/tạo đơn đều được kiểm thử trên Chromium; không phải UI Windows native.

## Đối chiếu quy trình Pancake (quan sát giao diện, 28/12)

Chỉ ghi cấu trúc UI, không sao chép ảnh, tin nhắn, nội dung mẫu trả lời, số điện thoại, tên người hoặc đơn thật.

- Màn rộng 1363×936: thanh điều hướng dọc ~52 px, danh sách ~320 px, chat ~622 px, panel CRM ~369 px. Danh sách avatar nhóm, thời gian, người gửi + preview và thẻ màu; ghim/tin mới, mention và cảm xúc gọn; toolbar không chiếm timeline.
- Bộ lọc thẻ có include/exclude, điều kiện VÀ/HOẶC, tìm thẻ và không gắn thẻ; thẻ nhanh đặt phía trên ô soạn. Bản thử P0.1 dùng bộ dữ liệu giả để thử include/exclude, VÀ/HOẶC, chip thao tác tại chỗ; không đổi trạng thái khách thật.
- Mẫu trả lời nhanh có ký tự tắt, chủ đề và nội dung xem trước. Bản thử chỉ chèn nháp khi chọn, không tự gửi.
- Panel phải có tab Thông tin/Tạo đơn; ghi chú riêng và danh sách đơn gấp/mở; bố cục tạo đơn theo khách đã xác minh → kho/sản phẩm/SL/giá → thanh toán/phí → giao hàng/phân công/ghi chú → nút xác nhận. Không tự liên kết khách từ số trong chat nhóm. Bản thử mô phỏng bố cục, chặn đơn nhóm và không có thao tác ghi. Logic thật ở P1.2 theo B02–B08 tài liệu 88, giá/tồn lấy từ CatalogAdapter, chống trùng serial/đơn và bảo vệ phân quyền.
- Giữ tương đồng Zalo của phần chat theo 86; không biến UI Pancake thành nghiệp vụ song song hoặc thay chuẩn Zalo cho album.

## Quay lui

Không có migration, API mới, tài khoản thật hoặc thay đổi đường vận hành. Đóng bản thử; bỏ nhánh thử/PR là đủ. Để chuyển thật phải tuân thủ 87 §4: thử khôi phục, xác định chủ phiên, dừng cấp lệnh, theo dõi lease và đối soát. Giữ Desk84/Bridge đang chạy cho đến khi đủ bằng chứng.

## Tiếp tục nghiệm thu trên runner Windows (28/12)

- CI thêm job **native-webview2**: khởi động đúng vỏ pywebview / edgechromium của bản thử, xác minh renderer và URL loopback, kết nối CDP chỉ trong tiến trình test runner. Kiểm thử F01–F06 có chọn mẫu, album, tìm lịch sử, nháp offline, đổi quyền giả và Enter khi có sự kiện composition mô phỏng. Chụp ảnh WebView2 sau khi đổi kích thước cửa sổ thật; lưu kích thước client/DPR quan sát được và báo cáo JSON. Thử dán bitmap tạo riêng trên clipboard của runner Windows, ghi rõ đạt hay chưa xác minh. Không bật cổng debug khi chạy bản thử thông thường.
- Bật native save dialog cho download album giả (pywebview mặc định chặn tải xuống). Kiểm tra native bước nhận link; vẫn phải thử thực sự chọn thư mục, hủy và tải ZIP.
- CI thêm job **rust-baseline**: checkout đúng gitlink desk, tải dependency có khóa, rồi chạy offline 6 bộ Rust gốc theo 87 §7, không khởi tạo Zalo. Không đổi gitlink hay nguồn Rust.
- Các job mới **chờ kết quả**, không đóng cổng A01/A02. Nếu runner không có WebView2, desktop tương tác, SDK Rust hay clipboard, ghi blocker chính xác; không thay native bằng Chromium headless rồi kết luận đạt.

### Brief nghiệm thu độc lập và trên thiết bị

Phạm vi review chỉ diff PR P0.1, các fixture F01–F10, script CI và hợp đồng 86–88; không đọc session, DB, token hoặc tin thật. Gemini Neon Medium ở phiên riêng đọc-only, kiểm tra quyền, CSP/loopback, điều hướng ngoài và khả năng truy cập native từ JS, không có ghi/gửi production, thứ tự album và đích ảnh, nháp/IME, phân biệt F07–F10 contract với backend tests. Chạy lại 5 bộ Bridge kèm fixture/Chromium, 6 bộ Rust và native smoke; báo lệnh, SHA, ảnh, số test và findings có vị trí file/dòng, mức độ và cách tái hiện. Không tự sửa trong phiên review. Sau khi sửa, reviewer khác retest theo AGENTS.md.

Trên Windows/Mini PC thật còn phải mở đúng bản thử `uv run python -m app.inbox_preview`, chụp cùng mẫu ở 1280×800, 1600×900 và 100/125/150% DPI; gõ tiếng Việt bằng IME thực và Enter trong quá trình ghép dấu; dùng ảnh giả để dán, kéo thả, thử chọn/hủy nơi lưu album; so link ngoài mở trình duyệt mặc định và không đọc file/truy cập API native. Xác nhận các nút không bị cắt, đúng nick/ID đích, không mất nháp hoặc gửi sớm. Chỉ sau khi đủ bằng chứng và review độc lập mới chốt WebView2 và tiếp nhận P0.2.

### Kết quả và bổ sung lúc 15:45 ICT

Run [52254606773](https://github.com/longnguyen1009/citilap-auto/actions/runs/52254606773), commit c73bd36, đạt cả bốn job:
- Linux/Windows Chromium headless: 52/52 mỗi OS.
- Native WebView2: renderer edgechromium, 5 nhóm kiểm tra, bitmap clipboard Windows dán đúng một ảnh, 0 lỗi. Artifact 18032942202 (SHA-256 `934432787726220e5e5b4954cbdcf181fd5a264e9f16a978184df9f56a97f5a8`) có 4 ảnh và JSON. **Kích thước thực tế cùng 1028×749 DPR 1** dù yêu cầu 1280×800 và 1600×900. Không tính hai kích thước đó là đã đạt.
- Rust checkout sạch đúng desk gitlink `2fbeaf42b44a2c209ef2ad68cecb10bc8e6837f5`: 7 + 4 + 12 + 5 + 20 + 12 = **60/60** (khác mốc local 64 ở 87 do mốc local có thay đổi chưa commit); không thay nguồn Rust. Có cảnh báo cleanup submodule không có URL `data/brains/CitiLap Default`; không ảnh hưởng sáu bộ test, không checkout thư mục đó. Tách workflow Rust để chỉ chạy lại khi gitlink thay đổi hoặc chạy thủ công, giữ bằng chứng hiện tại.

Bổ sung trên vỏ preview: chỉ giữ URL loopback và danh sách tệp cố định; hủy navigation ngoài, handoff ngoài HTTP(S) có thao tác người dùng sang trình duyệt mặc định; chặn file/custom scheme, popups sai nguồn, localhost/service port khác và thông tin xác thực trong URL. Native test bắt cả same-tab và popup với callback giả (không mở web thật), xác minh vị trí URL không đổi; test policy thuần Python kiểm tra URL bất hợp lệ. Native smoke thử hai kích thước **khác nhau thực sự** trên runner, ghi kích thước đo được vào tên ảnh và JSON; thử native DownloadStarting với đường dẫn ZIP riêng trên runner, kiểm tra nội dung ZIP; không đánh dấu đã kiểm tra hộp thoại lưu file thật. Kết quả lần bổ sung đang chờ CI. Thiết bị thật ở 100/125/150%, IME tiếng Việt thực, thao tác drag-drop/lưu/hủy, browser mặc định trên máy thật và Gemini độc lập vẫn là các cổng chưa đạt.

CI 52260371793 xác nhận 2 đường handoff do thao tác người dùng, không handoff popup script hoặc file; CDP vẫn quan sát *ý định* request same-tab và firewall test đã hủy trước mạng. Bổ sung chặn ở sự kiện WebResourceRequested native, độc lập CSP/NavigationStarting; thử listener loopback biệt lập khác cổng (không dùng bất kỳ URL thật nào), cho request probe đi qua firewall test và xác nhận listener không nhận dữ liệu, kể cả khi tạm bypass CSP trong tiến trình CI riêng. Chưa đánh dấu đạt cho tới CI tiếp theo.
