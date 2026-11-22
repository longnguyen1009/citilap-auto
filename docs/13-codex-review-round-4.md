# Codex review vòng 4 — CitiLap Auto

- Ngày: 2026-11-21.
- Phạm vi: đọc file `00`–`09`, kiểm phản hồi R3 với bản hiện hành; đối chiếu báo cáo vòng 3. File 00/04 vẫn v0.4; file 02 đã sửa ví dụ nhưng metadata vẫn ghi vòng 3.
- **Kết luận: chấp nhận hướng kiến trúc; chưa chốt bộ đặc tả để triển khai. Đóng 3/6 mục R3 ở mức thiết kế, còn 3 mục P1 thu hẹp. Không còn P0 trong danh sách review hiện hành.**
- Chưa cài dịch vụ, chạy PoC, đăng nhập hoặc gửi nội dung Facebook. `Resolved (design)` không có nghĩa transport đã được kiểm chứng.

## 1. Kiểm lại R3

| ID | Kết quả Codex | Căn cứ / Chuyển tiếp |
|---|---|---|
| R3-01 | Resolved (design) | File 05 §2.3 có hai transaction cùng khóa hàng hội thoại; chuyển SENDING và commit trước gửi; takeover ACK sau commit. Chấp nhận pseudocode có bước kiểm điều kiện AI bắt buộc. Không được chạy riêng câu SQL §4.2 để thay thế toàn bộ authorize_dispatch của AI Messenger. T-04 vẫn phải kiểm chứng trước Phase 2. |
| R3-02 | Open, thu hẹp | SRS, ví dụ Phase 1, route Page và runbook quarantine/RPO đã sửa đúng hướng. Hợp đồng tối thiểu còn thiếu mapping/trạng thái, tham chiếu chưa đồng bộ; R4-02. |
| R3-03 | Open, thu hẹp | Render block sản phẩm theo SKU và chặn mọi status khác CON_HANG là cải tiến đúng. Free text intro/outro chưa được khóa đủ để bảo đảm toàn tin không bịa; R4-01. |
| R3-04 | Open, thu hẹp | Có T-01…T-05, vị trí trạng thái gửi người và gate chuyển phase. Ma trận thiếu PoC-8 và chưa ghi chặn AI trong toàn thời gian backfill; R4-03. |
| R3-05 | Resolved (design) | File 06 tách response envelope success/failed; file 07 đã bao gồm Dify run inputs/outputs/uploads/KB và giới hạn xóa/backup. Cách dọn retention được hỗ trợ ở tag Dify thực tế vẫn phải xác minh trước khi đưa dữ liệu thật vào. |
| R3-06 | Resolved (design) | Token và tổng chi phí khớp workload, 30 ngày, 15% dự phòng và tỷ giá đã chọn. Đơn giá/vision/embedding thực tế vẫn Needs-validation; không phải cam kết chi phí vận hành. |

Danh sách dưới thay thế các phần còn mở của R3; không cộng dồn thành thêm 3 lỗi độc lập.

## 2. Ba sửa đổi còn lại

### R4-01 — P1 — Template sản phẩm chưa bảo vệ toàn bộ nội dung auto

**Vị trí:** `06-ai-and-chat-learning.md:46`–bảng decision tại §2; hợp đồng output §1.

AI vẫn được sinh `intro_text`/`outro_text` tự do. Quy tắc “cấm tự viết” và kiểm số/đơn vị giờ-pin chưa cho biết cách xử lý các câu như:

- “Pin dùng cả ngày, mua về khỏi lo” khi `battery_test=null`.
- “Bên mình bao đổi trả vô điều kiện” khi policy không cho phép.
- Intro gán giá của SKU A cho SKU B, dù block thương mại phía dưới render đúng.

Đổi vị trí câu sai khỏi block giá không loại bỏ câu sai. Decision #2 chỉ bảo vệ block đã render, chưa đủ kết luận “không thể gán sai giá” cho cả tin. Decision #3 cũng phải phân biệt ngân sách khách với giá AI tự viết trong intro.

**Sửa tối thiểu đề nghị:** với `AI_AUTO`, AI chọn `intro_template_id`/`outro_template_id` từ tập câu đã duyệt theo persona; Bridge render mọi biến thương mại và ngân sách có nguồn. Không nối free text chưa xác minh vào nội dung gửi. Free text không khớp hợp đồng chuyển nháp/người xử lý, không tự gửi. Nếu giữ free text auto, phải đặc tả cách gắn claim với nguồn và fail-closed khi không xác minh được; thêm một model phán xét không tạo bảo đảm tuyệt đối.

**Điều kiện đóng:** đưa hai câu không có số ở trên và ca giá sai nằm ngoài block vào decision table, quy định output/gate áp dụng comment, bài Group, Page Phase 1 và chat Phase 2. Giữ độ linh hoạt persona bằng các mẫu đã duyệt; không cần viết classifier hay triển khai mã để đóng review.

### R4-02 — P1 — Hợp đồng tối thiểu vẫn thiếu nơi lưu và chuyển trạng thái

**Phần đã đạt:** bảng Sheets, unique message theo account/channel, task lease/origin/deadline/idempotency và restore runbook đã được khôi phục. Không yêu cầu DDL/migration hay thiết kế kho.

**Phần còn thiếu cụ thể:**

- File 05 §1.2 chưa có mapping `chatwoot_inbox_id`, `chatwoot_conversation_id`, `chatwoot_message_id` tới account/thread/message. Router và trạng thái gửi người cần biết chính xác bản ghi đích.
- `outbound_dispatches` được dùng tại file 05 §3.2 nhưng chưa định nghĩa trường/unique hoặc nơi lưu tương đương trong task; `system_flags`, cursor và expected handoff/context/policy cũng chưa có hợp đồng sở hữu/lưu tối thiểu. Không bắt buộc thêm bảng: có thể chỉ rõ trường thuộc thực thể hiện có.
- Enum task §1.2 thiếu `EXPIRED` mà file 03 FR-10 và file 04 §4 sử dụng. Chưa có bảng chuyển trạng thái ngắn: retry LEASED hết hạn trước SENDING, SENDING khi restart thành UNCERTAIN/đối soát, UNCERTAIN và QUARANTINED_RESTORE không tự retry. SRS còn yêu cầu vòng đời bài Group nhưng chưa chỉ nơi lưu/mapping vòng đời đó.
- File 06 nay chỉ có response examples; request/context contract từng được nêu đã mất: cần bảng ngắn cho `inputs`, `response_mode`, `user`, account/persona, history/context snapshot, catalog và version gửi tới Workflow; schema output và xử lý field/enum/SKU sai. Hai response examples không thay thế hợp đồng đầu vào/đầu ra. Giữ PII minimization ở file 07.
- File 03 FR-03 và file 01 PoC-7 viết “5/5 ca bẫy bị chặn”, trong khi decision #3 phải CHO QUA. Đổi thành “5/5 kết quả đúng decision table”, tách ca phải chặn/cho qua.

**Điều kiện đóng:** bổ sung vài bảng trường/mapping/trạng thái cần thiết và request/schema tối thiểu; dẫn một nguồn chuẩn thay vì nhân bản. Sửa metadata/trỏ mục hiện hành khi chốt; không sửa lịch sử review. File 00/04 giữ số phiên bản cũ được nếu nội dung không đổi, nhưng trạng thái review hiện hành cần rõ.

### R4-03 — P1 — Gate Phase 1 thiếu PoC-8 và backfill chưa khóa AI từ đầu

**Vị trí:** file 08 §1; file 05 §3.3; file 01 PoC-8; file 03 FR-01/04/05/10.

1. Ma trận Phase mới liệt kê PoC-1…7 và T-01…T-05 nhưng bỏ PoC-8. SRS vẫn dẫn PoC-8 cho Stop, tích hợp và fairness; BOM vẫn khóa tag trước PoC-8. Không rõ đo tải PC với 5 profile có còn là cổng bắt buộc trước mở 5 tài khoản. T-03 không thay thế phép đo tài nguyên/tích hợp này.
2. T-01 mới ghi `>200 tin` thì `sync_gap` và khóa AI. File 05 chỉ đặt cờ khi đã vượt giới hạn. Nếu thread ban đầu không có sync_gap, đang backfill batch đầu nhưng live incoming tạo task Phase 2, gate `sync_gap=FALSE` có thể cho trả lời trên history chưa đủ. Điều kiện vòng 3 yêu cầu khóa trong suốt backfill, không chỉ khi backfill thất bại.

**Sửa tối thiểu:**

- Thêm PoC-8 vào ma trận: phần tích hợp/Stop/lease/restore bắt buộc Phase 1; phần tải 5 profile trước mở 5 tài khoản; tranh khóa AI Messenger trước Phase 2 (có thể dẫn T-04). Ghi rõ setup, expected result và nơi lưu bằng chứng. Không ép pilot 1 tài khoản đạt tải 5 tài khoản mới được thử pilot.
- Đặc tả `sync_state=BACKFILLING` hoặc cờ tương đương từ lúc reconnect đến commit hoàn tất history/cursor. Task AI không được tạo hoặc không được authorize khi chưa READY; vượt giới hạn giữ BLOCKED/sync_gap. Live message vẫn ingest/dedup và người vẫn được thấy/trả lời. Chốt cursor đầu kỳ; không để live ingest đẩy checkpoint qua khoảng chưa backfill.
- T-01 phải có assertion **0 AI dispatch trong lúc backfill**, không chỉ sau khi vượt 200 tin. Dùng Fake Transport/fixture là đủ kiểm logic, không cần Facebook thật để hoàn thành đặc tả.

**Điều kiện đóng:** ma trận có gate PoC-8 theo mốc, hợp đồng sync có trạng thái đang xử lý, T-01 có expected result cho tin live xen batch. Không thêm module mới.

## 3. Bàn giao Antigravity

1. Giữ stack, 5 persona và phân kỳ hiện tại. Chỉ sửa R4-01…R4-03; không viết lại cả bộ tài liệu hoặc triển khai dịch vụ.
2. Phản hồi từng R4-ID trong file 09, dẫn file/mục và phản ví dụ đã xử lý. Giữ lịch sử R1–R3; không tự ghi Codex đã đóng mục còn mở.
3. Không lược request/schema/test đã được chấp nhận khi rút gọn văn bản. Cập nhật chéo những mục thực sự bị ảnh hưởng.
4. Hoàn tất ghi “Chờ Codex review vòng 5”. Lần kiểm tiếp tập trung ba delta này; nếu đạt thì chốt thiết kế có điều kiện PoC, không mở thêm scope vì muốn tài liệu dài hơn.

**Sau chốt thiết kế:** connector Group/Messenger cá nhân, E2EE, ID/cursor/echo, quyền Meta, route webhook, tag triển khai, retention Dify, tải máy và chi phí thực vẫn Needs-validation. Chạy PoC thực theo kế hoạch được chủ shop chốt; chưa coi report này là cho phép thao tác Facebook thật.
