# 72 — Bằng chứng gói P1.1: Độ chính xác và trải nghiệm chat Zalo

**Mốc áp dụng:** Gói **P1.1** theo thứ tự kế hoạch `docs/70-mini-pc-desk-sale-gemini-plan.md` (sau P3.3, P3.4).
**Phạm vi kiểm thử:** Hoàn toàn **offline** bằng fixture ẩn thông tin dựng từ các lỗi thực tế trên CitiGroup; chưa đụng DB/phiên live của Long Citilap, chưa gửi tin thật.

## 1. Tóm tắt thay đổi theo từng hạng mục P1.1

1. **Định danh người gửi nhóm, gộp bong bóng & mention:**
   - Nhãn fallback khi thiếu định danh người gửi nhóm thống nhất thành **`Chưa xác định người gửi`** trên cả Web (`app.js`) và Desk (`citilap_desk.rs`). Các biến thể placeholder cũ (`Thành viên nhóm`, `Chưa xác định người gửi`, `Khách`) đều được nhận diện trong Bridge (`message_parity.py`, `desk_sync.py`, `zalo_mcp.py`), Web và Desk (`is_generic_sender_name`) để nâng cấp ngay khi có hồ sơ thật.
   - Gộp bong bóng tin nhóm (`same_desk_message_sender_identity` và Web `renderMessagesIntoStream`) chỉ gộp khi cùng `sender_id` đã xác thực — không gộp khi thiếu `sender_id`.
   - Bổ sung trích xuất, lưu trữ, đồng bộ và hiển thị `mentions` (`uid`, `pos`, `len`, `display_name`) đồng nhất giữa Bridge REST/SSE, Desk và Web (tôn trọng quyền `view_phone` và xóa sạch khi thu hồi).
2. **Trích dẫn kèm thumbnail, nhảy trang & quay lại vị trí cũ:**
   - `build_resolved_reply_to` phát `thumbnail_url` an toàn cho tin gốc dạng ảnh/video khi có quyền `read_attachments` và chưa bị thu hồi; ẩn hoàn toàn khi thiếu quyền hoặc đã thu hồi.
   - Web và Desk đều hiển thị thumbnail trích dẫn, hỗ trợ nhảy tới tin gốc kể cả khác trang (tự tải tối đa 5 trang cũ), làm nổi bật tin gốc và hiển thị nút **`↩ Quay lại vị trí cũ`** để quay lại đúng bong bóng đã bấm.
3. **Đa dạng loại tin, thứ tự album & dòng xem trước sạch:**
   - Bổ sung hàm chuẩn hóa dòng xem trước (`format_message_preview_text` / `format_thread_last_preview` ở Bridge, `sanitize_desk_preview_text` ở Desk, `formatInboxSnippetText` ở Web): không bao giờ hiển thị raw Markdown (`[Ảnh đính kèm: ...](https://...)`, `**...**`, `` `...` ``) hay chuỗi JSON thô trong danh sách hội thoại và ô trích dẫn.
   - Bảo toàn `album_index` khi nhập và hợp nhất đính kèm để album đến lệch thứ tự (T11) hội tụ đúng thứ tự `0..N` trên cả Bridge, Desk và Web.
   - Hỗ trợ hiển thị thẻ liên kết (`pk-link-card`), tệp (kèm tên tệp + dung lượng), video, thoại (kèm thời lượng), sticker và cuộc gọi.
4. **Hợp nhất sự kiện cập nhật đến trước tin gốc & khóa quyền:**
   - Sự kiện sửa / thu hồi / reaction / ghim đến **trước** tin gốc không còn bị từ chối `EMPTY_CONTENT` trên Bridge (`zalo_mcp.py`), và được hợp nhất theo ID trên Desk (`apply_sync_event`) lẫn Web (`mergeSingleMessageRecord`).
   - Trạng thái `is_recalled` đơn điệu (không bao giờ sống lại khi gói tin gốc đến trễ), đồng thời xóa sạch nội dung, caption, đính kèm, thumbnail, mention và khóa `can_quote=False`.
   - Tin đã sửa giữ bản mới khi gói tin gốc chưa sửa đến trễ; placeholder reaction/ghim nhận đủ nội dung khi tin gốc đến sau.
5. **Giữ mốc cuộn khi ảnh tải xong & bàn phím/bộ gõ tiếng Việt:**
   - Web lưu mốc bong bóng đầu đang thấy khi cuộn lên và giữ vị trí khi ảnh phía trên tải xong (`load` listener); Desk lưu `first_visible_msg_id` và khóa `older_scroll_anchor` khi `DeskEvent::ImageLoaded` hoàn tất lúc đang cuộn lên.
   - Nút về cuối hiện số tin mới (`↓ N tin nhắn mới`) hoặc `↓ Tin nhắn mới nhất` khi đang cuộn lên.
   - Web và Desk đều chặn gửi sớm khi bộ gõ tiếng Việt đang tổ hợp (`compositionstart`/`compositionend`/`isComposing`/`keyCode === 229` trên Web; `egui::Event::Ime(Preedit/Commit)` trên Desk), hỗ trợ `Shift+Enter` xuống dòng và dán ảnh.

## 2. Ma trận mẫu đầu vào và kết quả mong đợi (fixture ẩn thông tin)

| Loại tin / Tình huống | Mẫu đầu vào (ẩn danh) | Kết quả mong đợi (Bridge / Desk / Web) | Giới hạn từ nguồn |
| --- | --- | --- | --- |
| Người gửi ẩn danh → cập nhật hồ sơ | `senderId=""`, `senderName="Chưa xác định người gửi"` rồi replay `senderId="u_dung"`, `senderName="Anh Dũng"` | Hiển thị `Chưa xác định người gửi`, không gộp bong bóng, không lấy tên nhóm; cập nhật thành `Anh Dũng` sau refresh | Phụ thuộc native DB / event có trả `senderId` & `dName` |
| Mention có SĐT + ACL | `mentions=[{uid:"u_nam",pos:0,len:19,display_name:"@Anh Nam 0912345678"}]` | Hiển thị highlight `@Anh Nam ...`; khi `view_phone=False` ẩn SĐT thành `[SĐT đã ẩn]` trên cả REST & SSE | Chỉ có khi nguồn Zalo gửi mảng `mentions` |
| Trích dẫn ảnh khác trang + quay lại | `replyToId="cli_61001"` trỏ tới ảnh trang trước | Hiện tác giả + mô tả sạch + thumbnail; bấm nhảy tự tải trang cũ, highlight tin gốc, hiện `↩ Quay lại vị trí cũ`; khi `read_attachments=False` hoặc thu hồi thì ẩn thumbnail | Nếu tin gốc nằm ngoài cửa sổ lịch sử 5 trang hoặc nguồn không có -> chỉ hiện `preview_only` không nhảy |
| Album lệch thứ tự (T11) | Ảnh có `album_index: 2, 0` rồi bổ sung `album_index: 1` | Hội tụ đúng thứ tự `[0, 1, 2]` ở cả Bridge, Desk, Web; giữ caption | Nếu nguồn không gửi chỉ số thứ tự thì giữ thứ tự nhận được |
| Video / Thoại / Tệp / Sticker / Link / Cuộc gọi | Payload có `file_name`, `size_bytes`, `duration_seconds`, `call_metadata`, `url` | Hiển thị đúng thẻ tương ứng, giữ caption/tên tệp/dung lượng; preview không lộ Markdown hay JSON thô | Link thumbnail phụ thuộc metadata từ `raw_json` |
| Thu hồi đến trước tin gốc | Event `is_recalled=True, text=""` đến trước, rồi tin gốc kèm ảnh + mention đến sau | Giữ trạng thái `[Tin nhắn đã thu hồi]`, không làm sống lại nội dung/ảnh/mention, `can_quote=False` | Chỉ kích hoạt được khi connector gửi mã tin trùng khớp |
| Sửa / Reaction / Ghim đến trước tin gốc | Event `is_edited=True` hoặc `reactions`+`is_pinned=True` đến trước tin gốc | Bản đã sửa không bị tin gốc ghi đè; placeholder reaction/ghim nhận đủ nội dung khi tin gốc đến | Hành động gửi sửa/ghim/reaction chiều đi phụ thuộc capability connector |
| Cuộn lên + ảnh tải xong + IME + dán ảnh | Cuộn lên giữa luồng, ảnh phía trên tải xong; gõ bộ gõ tiếng Việt + `Shift+Enter` + dán ảnh PNG | Giữ mốc tin đầu đang thấy, hiện nút về cuối với số tin mới; IME/Shift+Enter không gửi sớm; dán ảnh tải lên an toàn | Nghiệm thu tương tác UI thật (ảnh chụp màn hình live) chờ bước kiểm thử giao diện |

## 3. Sửa sau rà soát độc lập ngày 27/12/2026

Gemini Neon Medium yêu cầu sửa tại `ctx_030a8786937f` trên HEAD gốc `96e303d` và Desk `4884522`. ChatGPT sửa trên cây có sẵn, giữ nguyên các phần P2.1. Gemini duyệt lại tại `ctx_8265893ed512`, **APPROVED** riêng P1.1 offline. Bridge đạt 48/48, Chromium 1/1, Web 16/16 và 11/11, Desk 90/90, invariants 13/13, rules 8/8. Ruff và cú pháp JS đạt.

| Phát hiện | Thay đổi và cách kiểm chứng |
| --- | --- |
| Cao, URL riêng tư trong thumbnail | `message_parity.py` kiểm tra URL khi nhập và khi xuất lại metadata cũ. Kiểm tra REST Desk, Web và sự kiện đồng bộ với chữ ký trong query và mã phiên trong fragment. |
| Trung bình, mất mention qua HTTP | Hai schema trong `routes_desk.py` nhận danh sách mention. Kiểm thử gọi cả `events` và `ensure-thread` bằng TestClient. Host Rust chỉ chuyển tối đa 32 mention đã lọc trường. `store.rs` và `zalo_push_queue.rs` giữ thông tin này qua bản ghi cục bộ và phục hồi từ SQLite thử. |
| Trung bình, mất vị trí ảnh | `inbox_media.py` giữ số nguyên không âm `album_index`. Xác nhận thứ tự 0, 1, 2 trên hai API và payload `message.updated` khi ảnh 1 đến muộn. |
| Thấp, cập nhật thừa sau thu hồi | `desk_sync.py` bỏ qua media đến muộn trên tin đã thu hồi, tránh đổi loại tin và phát cập nhật rỗng. |
| Thấp, mention sau khi che số và cuộn khi ảnh tải | `app.js` dùng nhãn đã che, đo chiều cao ảnh sau khi chèn và bù cả khi tăng lẫn giảm. Kiểm tra DOM giả lập. Bản thử đầu làm 6 ca đồng thời lỗi do gọi API thiếu trong DOM giả lập. Sau khi chuyển sang lưu tham chiếu ảnh ngay khi tạo, cả 11 ca đạt. |

Trường `mentions` là tùy chọn. Hàng đợi cũ thiếu trường này vẫn đọc được. Không có migration hay cờ bật riêng. Nếu cần quay lui, giữ nguyên DB, hàng đợi và phiên, chỉ dùng bản tương thích trong môi trường cô lập đến khi xác nhận không còn lộ URL. Bản chạy thật chưa thay đổi.

## 4. Phần còn cần nghiệm thu ngoài phạm vi offline

- Chụp ảnh kiểm tra trực quan (đã che thông tin cá nhân) trên Desk Host, Desk Client và Web Inbox đối chiếu với CitiGroup thật theo bước **Quan sát Long** ở mục 7 của `docs/70-mini-pc-desk-sale-gemini-plan.md`.
- Xác minh sự kiện thật cho từng loại (sửa, thu hồi, reaction, ghim/bỏ ghim) từ `ctdozlite` bản mới sau khi chủ shop cho phép nạp binary mới trong cửa sổ vận hành.
