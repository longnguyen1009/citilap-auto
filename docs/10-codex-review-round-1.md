# Codex review vòng 1 — CitiLap Auto

- Ngày: 2026-11-21.
- Người review: Codex.
- Phạm vi: đọc đủ `00`–`09`; `04-architecture.md` v0.2, các tài liệu còn lại v0.1.
- Kết luận: **Cần sửa trước khi chốt thiết kế hoặc bắt đầu triển khai.** Chấp nhận bộ khung để tiếp tục vòng 2; chưa chấp nhận kiến trúc cuối, ngân sách và tuyên bố đáp ứng hộp chat chung.
- Phát hiện: **3 P0, 10 P1, 2 P2**. Mọi phát hiện hiện là `Open`; vấn đề phụ thuộc nền tảng tiếp tục mang trạng thái `Needs-validation` ở quyết định tương ứng.
- Chỉ review tài liệu và đối chiếu nguồn công khai. Không chạy Facebook/Pancake/9Router, không đăng nhập tài khoản, không thử gửi tin/comment và không đo tải.

## 1. Các điểm đồng thuận

- Giữ trọng tâm Group → Messenger → Fanpage và Google Sheets chỉ đọc; không xây kho/đơn hàng.
- Phân biệt kết nối Fanpage với kết nối Messenger cá nhân. API Channel có thể làm giao diện nhận dữ liệu do bridge đưa vào, nhưng không tự tạo khả năng đọc/gửi Facebook cá nhân.
- AI đề xuất nội dung, backend kiểm tra quyền trước hành động; không giao quyền gửi trực tiếp cho model.
- Xử lý kết quả không rõ bằng đối soát thay vì gửi lại mù; không hứa proxy/delay ngăn checkpoint.
- Học từ chat bằng tri thức/ví dụ đã duyệt trước; chưa cần fine-tuning.
- Có rollout theo cổng kiểm chứng và thừa nhận chưa chứng minh hiệu quả bằng 3–4 sale.

## 2. Phát hiện cần sửa

### R1-01 — P0 — Chưa thống nhất đường đi Fanpage và nơi sở hữu hội thoại

**Vị trí:** `01-feasibility.md` §3; `04-architecture.md` §1–3; `05-data-and-contracts.md` §1, §3; `08-validation-and-rollout.md` §3.

**Bằng chứng:** file 01 chọn giữ Pancake cho Fanpage và đồng bộ sang hộp chat CitiLap. File 04 chọn Chatwoot trực tiếp Meta, Pancake chỉ export/dự phòng, có thể chạy song song. File 08 vẫn giữ AI Fanpage qua Pancake khi tắt bridge. File 05 chưa phân vai DB Chatwoot, DB Dify và DB bridge.

**Tác động:** chưa biết tin nhắn đi theo đường nào, ai phát lệnh gửi, ai giữ quyền tiếp quản và làm sao tránh hai hệ thống cùng trả lời. Không thể chốt schema/rollback trên ba phương án mâu thuẫn.

**Yêu cầu sửa:** chọn một topology chính có điều kiện. Vẽ riêng luồng Fanpage, cá nhân và Group. Lập bảng sở hữu: nội dung tin nhắn, ID ngoài, contact, quyền trả lời, task, memory, audit. Với Chatwoot/Dify, dùng API hỗ trợ; không mặc định ghi thẳng DB bên thứ ba. Nếu chạy song song Pancake/Chatwoot, mô tả quyền nhận/gửi, routing/thread control theo khả năng được xác minh, thứ tự cắt chuyển và quay lại. Nếu dùng Chatwoot theo chỉ đạo ngoài cuộc trao đổi này, ghi nguồn quyết định để truy vết, vẫn sửa các file khác cho nhất quán.

**Điều kiện đóng:** một ví dụ tin đến, người trả lời, AI trả lời và rollback đi xuyên các tài liệu với cùng topology; không có hai nơi độc lập quyết định gửi. Không tự chuyển kết luận này thành đã kiểm chứng Meta/Pancake.

### R1-02 — P0 — Tiếp quản chỉ hủy PENDING, vẫn có thể gửi phản hồi AI cũ

**Vị trí:** `05-data-and-contracts.md` §4; `03-srs.md` FR-05/06; `02-workflows.md` §1.2.

**Bằng chứng:** chỉ yêu cầu hủy `PENDING`, trong khi task còn `LEASED`, đang gọi AI hoặc đã chuyển `SENDING`. Người tiếp quản lúc model đang chạy có thể vẫn nhận câu trả lời AI sau đó. Tin khách mới trong lúc AI soạn cũng chưa làm mất hiệu lực nháp cũ. Luồng Draft có nhánh đầu chuyển `WAITING_HUMAN` rồi chỉ lưu/báo, nên nhánh tạo nháp phía sau không rõ có chạy hay không.

**Yêu cầu sửa:** mô tả phiên bản quyền trả lời và phiên bản ngữ cảnh, kiểm tra lại ngay trước hành động ngoài, hủy/vô hiệu kết quả AI chưa gửi khi có thay đổi. Tách chế độ AI nháp khỏi chế độ không chạy AI. Nêu rõ giới hạn: hành động đã được nền tảng nhận không thể bảo đảm thu hồi; người nhắn ngoài app có độ trễ quan sát, không thể cam kết tránh mọi chồng chéo.

**Điều kiện đóng:** sequence diagram cho tiếp quản khi đang sinh nội dung, đang lease, sát thời điểm gửi, đã gửi; khách nhắn thêm; người gửi trên điện thoại. Trạng thái AI không được tự bật lại từ một webhook cũ hoặc echo.

### R1-03 — P0 — Thiếu hợp đồng đồng bộ Messenger hai chiều và chống vòng lặp

**Vị trí:** `04-architecture.md` §3; `05-data-and-contracts.md` §3, §5; `01-feasibility.md` PoC-6.

**Bằng chứng:** sơ đồ nối API Channel chưa quy định mapping ID theo account/inbox/thread/message; webhook trùng hoặc sai thứ tự; echo tin vừa gửi; phân biệt người ngoài app và tin AI do chính bridge gửi. `external_msg_id` chưa có phạm vi duy nhất; idempotency task không thay thế được dedup đầu vào.

**Tác động:** cùng một tin có thể hiện nhiều lần, kích hoạt AI nhiều lần hoặc tạo vòng lặp gửi → echo → gửi. Polling chỉ nhìn thread đang mở có thể bỏ khách chưa mở, message requests hoặc tin lúc offline.

**Yêu cầu sửa:** đặc tả inbound/outbound event, khóa duy nhất có namespace kênh/tài khoản, lưu nhận bền vững trước ACK, cursor/backfill khi reconnect, thứ tự và timestamp, mapping nguồn gửi/echo. Phân biệt ghi vào Chatwoot với thực sự gửi qua Facebook. Xác định phạm vi ảnh, file, reply, tin sửa/xóa, message requests, lịch sử E2EE và chỉ số chưa đọc: hỗ trợ, giới hạn hay không hỗ trợ.

**Điều kiện đóng:** bảng event mẫu và kết quả mong đợi cho webhook giao hai lần, tin đảo thứ tự, offline/reconnect, echo AI, người gửi ngoài app, nhiều thread có tin mới và lỗi tải ảnh. Không yêu cầu viết connector ở vòng này.

### R1-04 — P1 — SLA inbox mâu thuẫn với khóa trình duyệt và lô quét 60 giây

**Vị trí:** `04-architecture.md` §4; `01-feasibility.md` PoC-6; `03-srs.md` FR-10.

**Bằng chứng:** quét giữ làn tài khoản tối đa 60 giây, nhưng nhận tin mục tiêu <10 giây và ma trận có chỗ phát hiện người <5 giây. Hàng đợi ưu tiên không thể tự ngắt tác vụ đã chiếm khóa. Ưu tiên tuyệt đối inbox cũng có thể làm quét Group không bao giờ chạy.

**Yêu cầu sửa:** tách phạm vi khóa điều khiển profile với cơ chế quan sát tin; xác định tab/observer nào có thể hoạt động đồng thời và cần PoC gì. Chọn điểm nhường quyền, giới hạn thời gian thực, fairness/aging hoặc quota. Định nghĩa thời gian chờ task, phát hiện tin, soạn AI và gửi là các phép đo riêng, có percentile.

**Điều kiện đóng:** timeline khi đang quét thì khách nhắn, kịch bản inbox dồn liên tục và backlog nhiều tài khoản; một bộ SLA thống nhất, không cam kết ngắt thao tác ngoài đã bắt đầu.

### R1-05 — P1 — Lease, restart và Stop chưa đủ để bảo đảm không gửi trùng

**Vị trí:** `05-data-and-contracts.md` §3, §5; `03-srs.md` NFR-04; `07-operations-and-budget.md` §2–3.

**Bằng chứng:** có `lease_until` nhưng chưa có chủ lease/heartbeat/cách ngăn worker cũ gửi sau khi lease hết. Chưa định nghĩa restart gặp task `SENDING`, hay STOP được kiểm tra ở đâu với task đã lease. `comment:{fb_post_id}` chưa phân biệt comment mở đầu với reply tiếp theo.

**Yêu cầu sửa:** mô tả nhận task nguyên tử, owner/lease generation, heartbeat, kiểm tra hiệu lực trước gửi, cách vô hiệu worker cũ và bảng phục hồi từng trạng thái. Hành động `SENDING` không có kết quả sau crash phải đối soát; không đưa thẳng về hàng đợi. Định nghĩa phạm vi idempotency cho post/comment/reply/message và độ bền Stop khi restart.

**Điều kiện đóng:** walkthrough crash trước gửi, sau gửi trước lưu kết quả, lease hết giữa chừng, hai worker tranh task và Stop khi đang chạy. Chọn một DB cho bridge trong phương án chính; không để SQLite/PostgreSQL đồng thời là quyết định chưa chốt.

### R1-06 — P1 — Dự toán không tương ứng kiến trúc Chatwoot + Dify

**Vị trí:** `04-architecture.md` §1–2; `07-operations-and-budget.md` §1–2; `09-decisions-and-review.md` D-05.

**Bằng chứng:** file 04 đổi sang Chatwoot+Dify v0.2, VPS 700k–1,2tr; file 07 giữ VPS 400k–600k, chưa liệt kê dịch vụ/phụ thuộc của stack. Ước tính token không tách input/output, số lượt gọi mỗi nhiệm vụ, context/RAG, embedding và retry. Câu “chắc chắn vừa ngân sách” và “tiết kiệm 50–60% token” chưa có phép đo. Trần 50k/ngày chưa gắn ngân sách cố định còn lại.

**Yêu cầu sửa:** bảng công thức theo tác vụ và model/provider, token vào/ra/cache/vision/embedding nếu dùng, tỷ giá giả định và đơn giá có nguồn hoặc Unknown. Tách chi phí tăng thêm với tổng chi phí gồm Pancake, máy có sẵn, điện và bảo trì. Liệt kê dịch vụ thực sự bật ở Compose phiên bản được chọn, ngân sách RAM/CPU/đĩa và kế hoạch đo. Dự phòng chi phí cho các lượt gọi đang chạy; 5 persona không mặc định cần 5 Dify app độc lập.

**Điều kiện đóng:** tính lại được cả ba mức tải, cùng topology với file 04; kết luận ngân sách có điều kiện, chưa tuyên bố chắc chắn. Không buộc mua VPS hoặc thêm dependency chỉ để đáp ứng bảng.

### R1-07 — P1 — Mức khẳng định nguồn cao hơn bằng chứng được ghi

**Vị trí:** `01-feasibility.md` §1–3 và cột bằng chứng; `04-architecture.md` §1; `09-decisions-and-review.md` D-04.

**Bằng chứng:** nhiều dòng chỉ ghi tên tài liệu và ngày, thiếu URL/đoạn hỗ trợ. “Pancake và Chatwoot KHÔNG gom được” không phân biệt tích hợp sẵn với custom connector; file 04 lại dùng custom API Channel. “Đã kết nối ổn định” Pancake CitiLap và khả năng export toàn bộ lịch sử chưa có dữ liệu tài khoản. Không có nhật ký khảo sát để chứng minh không có repo >1.000 sao phù hợp.

**Yêu cầu sửa:** thêm evidence register: claim, URL chính thức, phiên bản/ngày, điều được chứng minh, giới hạn và kiểm chứng còn thiếu. Đổi khẳng định tuyệt đối thành đúng phạm vi bằng chứng. Không coi tự động hóa “có kiểm soát” là mặc nhiên được nền tảng cho phép. Chưa xác minh đủ Pancake thì ghi Unknown, gồm endpoint export, pagination, retention, quyền/gói và webhook. Đánh giá repo qua chức năng, bảo trì, license, không dùng số sao làm bằng chứng khả thi.

**Điều kiện đóng:** từng kết luận kiến trúc truy được nguồn hoặc gắn rõ giả định/Needs-validation. Không cần kết luận pháp lý để hoàn thành vòng 2.

### R1-08 — P1 — PoC không đồng bộ và thiếu cổng kiểm chứng kiến trúc mới

**Vị trí:** `01-feasibility.md` ma trận và §5; `08-validation-and-rollout.md` §1.

**Bằng chứng:** PoC-1 có chỗ 7 ngày, chỗ 72h; PoC-4 xuất hiện trong ma trận nhưng không có bảng test/gate. PoC-6 có ngưỡng 5/10 giây khác nhau. PoC-7 chỉ kiểm OpenAI-compatible chưa chứng minh Dify plugin thực sự gọi được 9Router, CatalogAdapter hoặc nhận structured output. Chưa kiểm Chatwoot API Channel và handoff thực tế.

**Yêu cầu sửa:** một danh mục PoC chuẩn, các file dẫn mã thay vì chép khác nhau. Mỗi PoC ghi giả thuyết, setup, mẫu/tải, phép đo, pass/fail/inconclusive, dừng, ảnh/log đã khử dữ liệu và giới hạn suy rộng. Thêm PoC tích hợp Chatwoot–bridge–Dify–9Router, khôi phục đồng bộ, handoff và tải 5 profile. Chưa tự chạy khi chưa có phép.

**Điều kiện đóng:** mỗi capability ưu tiên có một gate. Thử 48/72 giờ không checkpoint chỉ là kết quả mẫu, không chứng minh ổn định dài hạn. Thất bại đọc/sync inbox không tự biến thành Copilot khả thi vì Copilot cũng cần dữ liệu đọc; phải nêu phương án nhập/copy thủ công nếu connector đọc không đạt.

### R1-09 — P1 — Phần tạo khách còn mỏng hơn phần inbox dù là ưu tiên cao nhất

**Vị trí:** `02-workflows.md` §1, §3; `03-srs.md` FR-03/08/10; `05-data-and-contracts.md` §3.

**Bằng chứng:** mới có một lần quét → soạn comment; chưa rõ ai chọn Group/bài/tài khoản và khi nào quay lại, ngưỡng lead, phản hồi tiếp, đăng Group có media, lịch chờ duyệt, theo dõi bài hết hạn. FR-08 gộp đăng Group với Fanpage ở P1 dù đăng Group là ưu tiên kinh doanh cao. Chưa có thực thể bài xuất bản/cơ hội/chính sách phân công đủ liên kết luồng.

**Yêu cầu sửa:** một ngày làm việc mẫu của 5 sale: đầu vào, lịch, trigger, task, phân công, hạn mức, dừng và kết quả. Đặc tả quét tăng dần/cursor, bài sửa, bài không có ID ổn định, quyền truy cập, luật Group thay đổi, điểm nhu cầu/độ mới/vị trí, không có máy phù hợp và độ trễ từ phát hiện đến comment. Tách đăng Group thành yêu cầu riêng; nêu trạng thái planned/submitted/pending/approved/rejected/unknown và follow-up được phép.

**Điều kiện đóng:** một kịch bản xuyên suốt khách đăng nhu cầu → tài khoản được chọn → comment → reply → inbox → chuyển người, cùng dữ liệu và tiêu chí nghiệm thu. Không thay ưu tiên Group bằng chức năng dễ hơn.

### R1-10 — P1 — Độ mới Sheets và tra máy chưa có một hợp đồng nhất quán

**Vị trí:** `05-data-and-contracts.md` §1–2; `04-architecture.md` sơ đồ; `06-ai-and-chat-learning.md` §2.

**Bằng chứng:** enum có `SAP_VE` ở đoạn đầu, bảng lại `DAT_COC`; thời điểm sửa dòng bị lẫn với lần đọc thành công. Cache 5 phút và stale 30 phút chưa giải thích việc gửi giá/máy đã thay đổi khi duyệt nháp lâu. Sơ đồ cho cả Dify và bridge đọc Sheets, trong khi có CatalogAdapter chuẩn.

**Yêu cầu sửa:** một enum, một đường đọc qua adapter, tách `source_updated_at`, `fetched_at`, TTL và phiên bản snapshot. Dòng lâu không sửa không tự có nghĩa stale nếu vừa đọc được nguồn hiện tại. Quy định kiểm tra lại trước gửi, xử lý giá/tình trạng đổi sau duyệt, lỗi từng dòng, trùng SKU, timezone. Xác định `specs_summary` có đủ lọc cấu hình không, trường thiếu thì hỏi/chuyển người, không bịa. Không mở rộng sang quản lý kho.

**Điều kiện đóng:** ví dụ một máy lâu không thay đổi, một máy vừa hết hàng, nguồn lỗi và nháp được duyệt sau khi giá đổi; đầu ra rõ cho từng ca.

### R1-11 — P1 — “Dify học chat” chưa nối tới nguồn thật, phiên bản và quyền

**Vị trí:** `04-architecture.md` §1, §3; `06-ai-and-chat-learning.md` §2–5.

**Bằng chứng:** bảng chọn Dify nói có sẵn RAG học chat, sơ đồ nạp Pancake vào Dify trực tiếp; file 06 lại yêu cầu khử PII, lọc, duyệt, phát hành trước. Chưa nêu nơi lưu prompt/persona/memory và ai kiểm tra JSON/quyền trước gửi. Thứ bậc tuyệt đối “chính sách chung trước Sheets” chưa xử lý ngoại lệ bảo hành từng máy.

**Yêu cầu sửa:** cho pipeline duyệt xuất hiện trong kiến trúc; nguồn sự thật theo từng loại trường, chính sách ngoại lệ có quyền phê duyệt. Quy định mapping Dify conversation/session với khách/tài khoản, cách nạp context, sửa/xóa tri thức, rollback, kiểm đầu ra và cập nhật memory có bằng chứng. Chia train/example/eval theo hội thoại hoặc khách để giảm rò rỉ; kiến thức/giọng điệu phải có phiên bản dùng được trong log. Không cần viết hàng chục prompt ở vòng 2 nếu còn chưa chốt topology.

**Điều kiện đóng:** một ví dụ chat cũ → lọc/duyệt → tài liệu/ví dụ → truy xuất khi tư vấn → kiểm soát thông tin hiện tại → xóa/rollback. Không nạp giá cũ làm sự thật mới.

### R1-12 — P1 — Vận hành và bảo vệ dữ liệu chưa theo đủ stack đã chọn

**Vị trí:** `03-srs.md` NFR-01/04/05; `07-operations-and-budget.md` §3; `06-ai-and-chat-learning.md` §3.

**Bằng chứng:** runbook chỉ bốn sự cố; chưa có backup/restore cho Chatwoot, Dify, DB bridge, media, tri thức và cấu hình. “Thời hạn lưu rõ ràng” chưa có giá trị/ai quyết định; xóa theo conversation chưa nói tới index, log và backup. Chưa có xác thực webhook/ACL, tải media/URL ngoài và giới hạn log model.

**Yêu cầu sửa:** ma trận dữ liệu–người truy cập–nơi lưu–retention–xóa, phương án bảo vệ session, signature/token webhook theo khả năng phiên bản, chống replay, giới hạn file/URL và truy cập nội bộ. Bổ sung RPO/RTO đề xuất, lịch backup ngoài máy chạy, khóa bảo vệ và quy trình restore có kiểm tra. Mô tả mất PC shop, mất mạng, worker lag, Chatwoot/Dify down và mất 9Router. Đây là thiết kế tài liệu, chưa yêu cầu triển khai hạ tầng.

**Điều kiện đóng:** một runbook khôi phục end-to-end không làm task gửi lại mù; chỉ rõ dữ liệu nào không thể khôi phục hoặc cần đăng nhập lại.

### R1-13 — P1 — Tiêu chí nghiệm thu và KPI chưa đo được mục tiêu chính

**Vị trí:** `03-srs.md` bảng yêu cầu; `06-ai-and-chat-learning.md` §5; `08-validation-and-rollout.md` §1–2.

**Bằng chứng:** FR-10 dùng “luôn được xử lý trước” dù có task đang chạy; FR-03 không có mẫu/ngưỡng. Pilot yêu cầu 0 sai so với Sheets nhưng chưa định nghĩa snapshot tham chiếu. Baseline chỉ trung bình một sale chưa đủ kết luận thay được 3–4 sale. Chưa đo thời gian người duyệt/sửa/xử lý lỗi.

**Yêu cầu sửa:** ma trận requirement → workflow/component → test/gate, tách MUST và mục tiêu mong muốn. Định nghĩa lead đủ chất lượng, mẫu chấm intent/precision/recall, độ trễ từng bước, tỷ lệ nháp cần sửa, phút con người/cơ hội và chi phí/cơ hội. Ghi số cơ hội/khối lượng/tài khoản/giờ công khi so sánh sale, giới hạn attribution và cách gắn kết quả đơn hàng thủ công khi chưa tích hợp hệ thống quản lý. Tách PoC kỹ thuật khỏi kiểm chứng hiệu quả kinh doanh.

**Điều kiện đóng:** người khác cầm tài liệu chạy đo được và có cách kết luận inconclusive nếu mẫu thiếu; không suy hiệu quả từ số bài/comment.

### R1-14 — P2 — Năm persona mới là bảng ví dụ, chưa thành cấu hình kiểm soát được

**Vị trí:** `02-workflows.md` §2; `04-architecture.md` bảng Dify.

**Yêu cầu vòng sau:** tách account thật, phân khúc, phong cách và năng lực; chuẩn chung cho xưng hô, độ dài, từ cấm, cách nói khi thiếu dữ liệu; ví dụ cùng một câu hỏi được trả lời bằng 5 giọng, không thay đổi sự thật. So sánh 1 workflow tham số persona với 5 app trước khi chọn. Chưa cần chủ shop duyệt từng tên persona để xử lý các P0.

**Điều kiện đóng:** cấu hình và mẫu cho thấy khác phong cách nhưng cùng giá/chính sách, không giả danh khách độc lập hoặc tạo chứng thực giả.

### R1-15 — P2 — Theo dõi phiên bản và nguồn quyết định chưa đầy đủ

**Vị trí:** `09-decisions-and-review.md` D-03/04; metadata toàn bộ tài liệu.

**Yêu cầu sửa:** ghi phạm vi phiên bản nào được review, thay đổi nào do chủ shop chỉ đạo (dẫn nguyên văn hoặc tóm tắt có ngày), thay đổi nào do Antigravity đề xuất. Không dùng số sao GitHub hoặc “service nhỏ” làm lý do thay cho phân tích công việc của bridge. Gắn quyết định với file bị ảnh hưởng và cập nhật đồng bộ khi đổi stack.

**Điều kiện đóng:** vòng 2 có changelog ngắn và bảng trả lời từng R1-ID; giữ lịch sử review vòng 1, không ghi đè thành đã đồng ý.

## 3. Nguồn Codex đối chiếu trong vòng này

Các nguồn sau xác nhận khả năng thành phần, không xác nhận triển khai của CitiLap đã hoạt động. Ngày truy cập: 2026-11-21. Chưa khóa phiên bản triển khai nên Antigravity cần đối chiếu lại tag/version khi chốt stack.

- Chatwoot API Channel: https://www.chatwoot.com/hc/user-guide/articles/1677839703-how-to-create-an-api-channel-inbox — hỗ trợ cầu nối custom; không phải connector Facebook cá nhân sẵn có.
- Chatwoot Webhooks: https://www.chatwoot.com/hc/user-guide/articles/1677693021-how-to-use-webhooks — cần xử lý sự kiện tin đến/tin đi, không gửi lại mọi message_created như một yêu cầu outbound mới.
- Chatwoot Create New Message: https://developers.chatwoot.com/api-reference/messages/create-new-message — có phân loại incoming/outgoing, private, source_id và trường tương quan; phải kiểm tra phiên bản thực tế trước khi dựa vào trường cụ thể.
- Dify README chính chủ: https://github.com/langgenius/dify/blob/main/README.md — cần cấu hình self-host và phụ thuộc; chọn Dify không loại bỏ nhu cầu thiết kế vận hành.
- Pancake API Docs: https://developer.pancake.biz/ — có tài liệu API/webhook; không chứng minh gói CitiLap có quyền hoặc export được toàn bộ dữ liệu cần thiết.

## 4. Hướng kiến trúc để Antigravity phản biện

**Có thể tiếp tục khảo sát Chatwoot làm giao diện và Playwright bridge làm transport cá nhân/Group.** Chưa coi API Channel là bằng chứng transport khả thi. Bridge là thành phần quan trọng nhất về lịch tác vụ, đồng bộ và quyền gửi, không chỉ vài lệnh chuyển tiếp.

**Dify là phương án, chưa phải điều kiện kỹ thuật bắt buộc.** Nếu chủ shop đã chọn tái dùng Dify, tôn trọng hướng đó và so sánh 1 workflow tham số hóa với 5 app. Nếu chưa có quyết định, so sánh Chatwoot + bridge gọi 9Router trực tiếp với Chatwoot + bridge + Dify; đánh giá công phát triển tiết kiệm so với tài nguyên và công vận hành tăng. Codex không tự loại Dify ở vòng này.

Chọn một topology trước; chi tiết DDL, pixel UI và bộ prompt đầy đủ có thể để sau. Không hoãn hợp đồng đồng bộ, handoff, quyền gửi và recovery vì đây là các điều kiện để đánh giá được topology.

## 5. Giao Antigravity thực hiện vòng 2

1. Đọc toàn bộ review; trả lời từng R1-01…R1-15 trong `09-decisions-and-review.md`: Accept / Reject-with-evidence / Needs-owner / Needs-validation. Ghi lý do, file/đoạn đã sửa và bằng chứng. Không tự ghi Codex đã đóng vấn đề.
2. Sửa trước R1-01, R1-02, R1-03; tiếp theo R1-04…R1-13. R1-14/15 không được chặn việc giải quyết P0.
3. Đồng bộ cả bộ tài liệu theo topology chọn. Giữ `Draft`, ghi “Chờ Codex review vòng 2”. Nếu chưa thể chọn, trình các phương án cùng tác động và quyết định cần chủ shop chốt; không tự bỏ mục tiêu inbox chung/Group.
4. Câu hỏi cần chủ shop ưu tiên: phần cứng Windows thực tế; gói/quyền Pancake; nhà cung cấp/chi phí AI qua 9Router; nguồn quyết định Chatwoot+Dify nếu chưa ghi; mức duyệt ban đầu. Tiếp tục thiết kế phần độc lập, không yêu cầu cung cấp mật khẩu/token qua chat.
5. Chưa triển khai ứng dụng, cài dịch vụ, đăng nhập Facebook, quét Group hay gửi tin. Mọi PoC có tác động ngoài cần tách thành kế hoạch trình chủ shop như brief đã yêu cầu.

**Bàn giao:** sửa tài liệu trong workspace, giữ file review này làm lịch sử, báo file đổi + vấn đề còn mở. Sau đó Codex review vòng 2 dựa trên thay đổi thực tế.
