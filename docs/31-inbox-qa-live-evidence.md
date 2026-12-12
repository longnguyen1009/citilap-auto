# Inbox live QA — 2026-11-29, tiếp tục sau R1–R5

Chỉ thao tác cuộc chat **Long Nguyen ↔ CitiLap Ultrabook - Laptop Văn Phòng** trên các tab Facebook và `https://auto.citilap.vn/inbox` đã mở. Native Chrome DevTools MCP persistent connection hoạt động; không đổi quyền browser/auth hoặc dùng API riêng để vượt UI.

## Bằng chứng live trên tiến trình hiện tại

| Ca | Kết quả | Bằng chứng |
| --- | --- | --- |
| Khách gửi text | PASS | 08:50 gửi đúng một tin `QA-INBOX-20261129-R6: Shop còn laptop văn phòng tầm 15 triệu không? Mình cần máy nhẹ.`; Facebook hiện Đã gửi, DB test conversation đúng một bản inbound. |
| AI trả lời text | PASS luồng vận chuyển, nội dung còn lỗi cũ | Tác vụ AI SUCCEEDED, phản hồi page hiện trên Facebook lúc08:50. Vẫn lộ `BH theo policy_v1.0` vì backend đang chạy chưa nạp sửa R3. Không dùng kết quả này để nghiệm thu source mới. |
| Sale trả lời text qua Inbox | PASS | `QA-INBOX-20261129-HUMAN: Kiểm tra trả lời thủ công từ Inbox.` gửi một lần qua composer; một local Message, task HUMAN SUCCEEDED, xuất hiện bên Facebook lúc08:52. |
| Human takeover | PASS | Sau human-reply, Conversation chuyển HUMAN_ACTIVE. Tin khách `QA-INBOX-20261129-HANDOFF: Mình đang chờ nhân viên tư vấn.` lúc08:56 được nhập đúng một bản; không có AI task mới kể từ tin đó. Không đổi STOP/account flags hoặc bật AI lại. |
| Khách gửi ảnh không caption | FAIL trên backend hiện chạy | Ảnh PNG320x180 chữ `CitiLap Inbox QA / 20261129 R6` gửi một lần lúc08:54; Facebook có bubble Đã gửi/Mở ảnh. DB vẫn không có Message ảnh tương ứng sau nhiều chu kỳ sync. Source đã có sửa webhook R2 và polling R6, chưa nạp runtime. |
| Ghi chú nội bộ | PASS | Một note `QA-INBOX-20261129:` được gửi bằng form; DB đúng một bản, UI hiển thị, không gửi ra Facebook. Note ghi rõ lỗi ảnh hiện tại và chờ nạp bản sửa. |
| Nhãn CRM | PASS | Gắn nhãn `da-bao-gia` bằng button, DB đúng một assignment và UI is-selected; gỡ lại bằng button, DB assignment về0. |
| Upload và gửi ảnh từ Inbox | PASS vận chuyển | Tạo folder **QA Inbox 20261129**, upload duy nhất ảnh test `qa-inbox-outbound-20261129.png`, UI báo1 ảnh7KB, gắn đúng ảnh vào composer Long Nguyen. Gửi một lần lúc08:58: một local Message, task HUMAN SUCCEEDED. Facebook có message do page gửi lúc08:58 với ảnh320x180 tải hoàn tất. Folder/asset giữ lại cho QA và thumbnail lịch sử, không gắn SKU thương mại. |

## Hạn chế phiên bản runtime

Port8080 vẫn PID16448. Lệnh restart trước đã bị tool từ chối `blocked by policy`; không thử lại qua đường khác hoặc nhờ Antigravity làm thay. Source R1–R7 không đồng nghĩa backend runtime đã cập nhật.

Frontend mới giữ lại draft/ảnh QA sau gửi khi API backend cũ thiếu delivery_status. Không tự retry. Chỉ sau khi kiểm tra task SUCCEEDED và tin thật trên Facebook, mới xóa chính draft/attachment QA vừa gửi bằng UI; không xóa nội dung người dùng khác. Cả hai composer hiện không để lại bản nháp test chờ gửi.

Chưa có live nghiệm thu ảnh inbound trên backend mới, delivered/read receipts, hồi phục mất kết nối, quyền nhiều Sale hoặc đầy đủ quy trình đơn hàng như Pancake. Không tuyên bố tương đương Pancake từ các ca trên.

## Source QA vòng tiếp

- R6: ba repro polling FAIL trước sửa (ảnh không caption, timestamp, external Sale takeover). Sau Antigravity sửa: Codex chạy độc lập19 pytest polling/attachment/echo/standalone/realtime PASS, Ruff/Mypy file đổi PASS.
- R7: actual JS handler xóa unread khi GET history503, repro FAIL. Antigravity sửa watermark/read-after-render, Node9/send5/R7modal PASS,17 pytest PASS. Codex review thêm cached context version gây stale mark-read, repro FAIL; follow-up đọc mới bằng populate_existing và FOR UPDATE trên PostgreSQL ở nhánh watermark đã qua ca tái kiểm độc lập. Nhánh legacy giữ nguyên, không thêm schema.

Đối soát cuối test conversation sau08:50: CUSTOMER2, HUMAN_CHATWOOT2, AI1; task SUCCEEDED3 (AI text, Sale text, Sale image). Ảnh inbound không có trong5 Message vì lỗi runtime cũ đã nêu. Không có task AI chen vào sau human takeover.

Thử mở thêm ca manual-unread dừng ngay tại guard vì tab Inbox không còn chọn Long Nguyen. Không bấm nút hoặc gửi vào hội thoại khác; không suy kết luận là bug tự đổi khách khi chưa có repro (có thể người dùng/luồng điều hướng đang đổi tab). Không đưa ca chưa chạy này vào PASS. Kết nối MCP QA đã đóng, browser của người dùng vẫn mở.

Suite toàn bộ sau R6–R7 đã chạy độc lập: **391 passed, 9 skipped, 1 warning**, 381.73s. Warning là StarletteDeprecationWarning của testclient/httpx; không đổi dependency. Ruff, Mypy (65 source files), JS syntax và ba bộ Node đều PASS. Kết quả này xác minh source, chưa thay thế nghiệm thu live trên backend mới.
