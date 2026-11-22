# Codex review vòng 2 — CitiLap Auto

- Ngày: 2026-11-21.
- Phạm vi: đọc đủ `00`–`09`, đều khai báo v0.3; đối chiếu review vòng 1 và nguồn chính thức ghi ở cuối.
- Trạng thái: **Cần sửa thiết kế vòng 3. Chưa đủ điều kiện chốt bộ tài liệu để triển khai sản phẩm.**
- Không chạy PoC, cài dịch vụ, đăng nhập Facebook hoặc gửi tin/comment.
- Phát hiện vòng này: **3 P0, 6 P1, 1 P2**. Các vấn đề R1 được đánh giá riêng tại mục 2; không đếm R1 và R2 như hai lỗi độc lập khi cùng một vấn đề.

## 1. Quyết định và tiến bộ đã ghi nhận

Theo thông tin chủ shop đã trao đổi với Antigravity và được ghi tại file 09 §5, review này lấy các quyết định sau làm đầu vào, không yêu cầu chủ shop trả lời lại:

- Chatwoot + Dify là stack đã chọn; không tiếp tục đề nghị bỏ Dify chỉ để giảm thành phần.
- PC Windows có sẵn, đã xác nhận đủ cấu hình cho hướng local; số CPU/RAM/đĩa thực tế vẫn cần ghi khi lập kế hoạch đo tải.
- Có thể cấp export/API Pancake hoặc chủ shop cung cấp text; quyền API chi tiết chưa phải đã thử thành công.
- AI chia tải qua ChatGPT/Gemini/DeepSeek bằng 9Router; chi phí token không phải điểm chặn thiết kế. Vẫn ghi chi phí và cần chốt cách ngân sách tổng áp dụng, không diễn giải là model miễn phí hoặc gọi vô hạn.
- Chủ shop chọn tự động từ Pilot (`AI_AUTO`). Đây là quyền vận hành nghiệp vụ trong phạm vi được cấu hình, không có nghĩa bỏ xác thực, quyền tài khoản, handoff, Stop hoặc tự xác nhận thanh toán.
- Vẫn chỉ thiết kế trong giai đoạn hiện tại. Quyền AI_AUTO không tự cho phép hai agent bắt đầu PoC/triển khai trước khi chủ shop chốt tài liệu.

Vòng 2 đã có bước tiến thực chất: topology mục tiêu rõ hơn; phân vai dữ liệu; thêm `handoff_version/context_version`, Draft riêng, dedup đầu vào, lease generation và phục hồi `SENDING`; bổ sung pipeline chat có duyệt, nguồn sự thật theo trường, KPI có giờ công và ví dụ luồng tạo khách.

## 2. Kết quả kiểm lại R1-01…R1-15

`Resolved (design)` chỉ đóng góp ý về thiết kế ở phạm vi đã yêu cầu; không phải xác nhận đã chạy đúng. Những capability cần nền tảng thật vẫn phải qua PoC.

| ID cũ | Kết quả Codex | Lý do / Chuyển tiếp |
|---|---|---|
| R1-01 | Open — sửa một phần | Topology mục tiêu đã thống nhất, nhưng gate và route Fanpage chưa khớp transport; R2-01/07. |
| R1-02 | Open — sửa một phần | Version guard xử lý được lúc sinh nháp, chưa xử lý lúc gate vừa qua / Chatwoot webhook chưa tới; R2-01. |
| R1-03 | Open — sửa một phần | Có dedup/echo khung, nhưng bỏ qua incoming toàn cục, đối soát hash và backfill còn sai/thiếu; R2-02. |
| R1-04 | Open — sửa một phần | Có Observer và SLA mục tiêu; quota 30% khác xa 1 lát/10 phút, chưa có thuật toán thống nhất; R2-08. |
| R1-05 | Open — sửa một phần | Đã chọn PostgreSQL; điều kiện lease và phục hồi quyền gửi chưa kín; R2-03. |
| R1-06 | Needs-validation; không còn là điểm chặn chỉ vì token chưa có giá | Chủ shop đã giải tỏa việc token chặn thiết kế. Cần sửa mô tả stack/triển khai R2-07; bổ sung workload/tổng chi phí R2-10 trước khi cam kết ngân sách. |
| R1-07 | Resolved (design) | Evidence Register đã tách tích hợp sẵn/custom, có URL và Unknown. Các claim mới về đăng Fanpage qua Chatwoot cần sửa riêng ở R2-07. |
| R1-08 | Open — sửa một phần | Danh mục PoC thống nhất, có fallback đọc thủ công; test/gate chưa bao phủ lỗi và scope fallback chưa đúng; R2-09. |
| R1-09 | Resolved (design) | Đã có ngày làm việc, vòng đời đăng Group, yêu cầu Group riêng P0 và kịch bản end-to-end. R2-08 bổ sung tính đúng của quy tắc chọn cơ hội, không đòi viết lại toàn bộ luồng. |
| R1-10 | Open — sửa một phần | Có enum/fetched_at/adapter thống nhất; kiểm tra trước gửi chủ yếu viết cho nháp, guardrail chưa kiểm sự thật trong reply_text; R2-06. |
| R1-11 | Open — sửa một phần | Pipeline và quyền đã rõ hơn; Workflow lại dùng dify_conversation_id và tri thức/policy còn lẫn trong ví dụ; R2-05/06. |
| R1-12 | Open — sửa một phần | Có retention/RPO/RTO/runbook. Restore từ backup cũ có thể gửi lại task đã thành công, và inbound Meta chưa có đường mạng; R2-03/07. |
| R1-13 | Resolved (design) | Có bảng truy vết, Qualified Lead, giờ công, kết quả WON/LOST thủ công và Inconclusive. Cần test kiểm chứng thực tế và điều chỉnh KPI nháp cho AI_AUTO theo R2-04/09. |
| R1-14 | Open — sửa một phần | Một workflow tham số hóa và luật chung hợp lý; ví dụ 5 giọng tự thêm thông số/pin/chính sách chưa có nguồn, R2-06. |
| R1-15 | Open — sửa một phần | Nguồn quyết định đã ghi; file 00 còn nguyên câu hỏi cũ, quyền Pilot chưa đồng bộ, R2-04. |

## 3. Phát hiện vòng 2

### R2-01 — P0 — Gate trong DB chưa đảm bảo tiếp quản ở giao diện và đường gửi thực tế

**Vị trí:** `04-architecture.md` §1–3 (đặc biệt Single Policy Gatekeeper và Handoff qua webhook); `05-data-and-contracts.md` §3.2–3.3; `03-srs.md` FR-05; PoC-8.

**Phản ví dụ:** worker kiểm DB thấy AI_AUTO; nhân viên bấm tiếp quản hoặc gửi trên Chatwoot; webhook chưa tới Bridge; worker bấm gửi. Ngay cả khi webhook đã xử lý sau gate, khoảng từ commit kiểm tra tới hành động mạng/DOM vẫn tồn tại. Các sequence diagram hiện chỉ xét người tiếp quản trước gate.

Với Fanpage native Chatwoot, nhân viên có thể gửi qua transport của Chatwoot mà không qua Bridge; câu “mọi quyết định gửi đều do Bridge” chưa đúng phạm vi. Gate có điều kiện `handoff_state != AI_AUTO` cũng chưa phân biệt task AI với task người: người trả lời chuyển HUMAN_ACTIVE rồi task của chính người có thể bị gate chặn nếu dùng chung quy tắc.

**Sửa tối thiểu:** lập ma trận route cho AI/người × Fanpage/cá nhân/Group. Chọn nơi tuần tự hóa tiếp quản và cấp phép dispatch; phân biệt yêu cầu tiếp quản với đã tiếp quản được xác nhận. Nêu chính xác mốc lệnh gửi đã được chấp nhận và cách xử lý in-flight. Gate AI và gate gửi của người có quyền khác nhau. Nếu dùng native Chatwoot không có hook đồng bộ, công khai giới hạn và chọn cơ chế tích hợp có thể chứng minh; không viết “0 tin sau bấm nút” như tính chất đã được bảo đảm.

**Đóng khi:** có timeline cho người bấm trước/sau gate, webhook trễ, người gửi trực tiếp Fanpage, task đã SENDING và task người; tiêu chí test dựa trên mốc xác nhận điều khiển được. Không cần bảo đảm thu hồi tin đã gửi.

### R2-02 — P0 — Đồng bộ có thể bỏ tin, gán nhầm người gửi và không hồi phục đầy đủ

**Vị trí:** `05-data-and-contracts.md` §4.1, §4.3, dòng backfill tối đa 20 tin; `04-architecture.md` luồng native Fanpage.

**Phản ví dụ:** quy tắc bỏ qua mọi `message_type == incoming` đúng để tránh chuyển ngược API Channel, nhưng nếu áp dụng cho webhook Fanpage native thì Bridge không kích hoạt AI từ tin khách. `source_id` không có trong webhook lặp sau một lỗi ghi/đọc cũng không đủ tự nhận diện nguồn.

Hash nội dung ±30s là heuristic: người có thể gửi đúng “Dạ được”, hoặc tin AI chỉ được observer thấy sau 30s. Không được coi khớp hash là chứng minh nguồn gửi. Offline nhận 35 tin nhưng chỉ lấy 20 tin cuối thì mất 15 tin, trái cam kết “không mất”. Việc dedup bảng messages cũng chưa bảo đảm cập nhật context và tạo task chỉ một lần nếu crash giữa các bước.

**Sửa tối thiểu:** router theo inbox/channel, sender/private/type và dispatch mapping; incoming native phải kích hoạt xử lý đúng một lần, incoming phản chiếu API Channel không gửi ngược. Dùng ID nền tảng khi lấy được; không xác định được nguồn thì giữ trạng thái unknown, tạm dừng auto ở hội thoại để đối soát thay vì đoán người/AI. Quét bù đến cursor đã biết bằng phân trang hoặc đánh dấu sync gap và không trả lời trên context thiếu; 20 chỉ là kích thước batch. Định nghĩa transaction lưu event, cập nhật version và tạo tác vụ bền vững.

**Đóng khi:** event table có tin native Fanpage, incoming API Channel, private note, webhook lặp, echo trễ, cùng text người/AI, crash sau lưu message và >20 tin offline; không mất tin âm thầm/không gửi lặp.

### R2-03 — P0 — Lease hết hạn và restore backup vẫn có thể cho phép gửi trùng

**Vị trí:** `05-data-and-contracts.md` §5, câu WHERE của kiểm lease; `07-operations-and-budget.md` §4 bước restore.

**Phản ví dụ lease:** WHERE không có `lease_until > now`, trạng thái task, stop toàn hệ thống hoặc khóa tài khoản. Lease đã hết nhưng chưa có worker khác tăng generation thì worker cũ vẫn cập nhật được một dòng. `SKIP LOCKED` trên task không cấm hai task khác nhau cùng tài khoản chạy đồng thời. Một worker đã được gate cho phép nhưng treo trước gửi còn chưa được vô hiệu bằng generation ở bên ngoài DB.

**Phản ví dụ restore:** backup 00:00 lưu task `PENDING`; 09:00 task đã gửi thành công; 12:00 mất ổ đĩa. Restore lại bản 00:00 khiến task trở thành PENDING. Rà SENDING/UNCERTAIN không phát hiện, Resume có thể đăng/comment lại.

**Sửa tối thiểu:** đặc tả riêng account Action Lock và task lease, điều kiện hiệu lực đầy đủ, cùng cơ chế dừng/vô hiệu tiến trình điều khiển profile cũ trước cấp lại lane. Với mất DB/restore, quarantine các outbound task có thể đã chạy trong khoảng dữ liệu mất, kể cả PENDING/LEASED trong backup; đối soát trước Resume hoặc hủy kế hoạch cũ và lập lại có chủ đích. RPO 24h không tự bảo đảm lịch sử gửi đủ mới.

**Đóng khi:** test hết lease chưa reclaim, hai task một account, DB mất giữa gate và click, Stop toàn cục và restore task PENDING đã thực hiện sau thời điểm backup. Không yêu cầu hệ thống ngoài hỗ trợ exactly-once nếu không có.

### R2-04 — P1 — Các câu trả lời chủ shop chưa được áp dụng xuyên suốt

**Vị trí:** `09-decisions-and-review.md` §5; `00-overview.md` §3/§5; `04-architecture.md` Cutover; `05-data-and-contracts.md` §3.1; `08-validation-and-rollout.md` Pilot/KPI.

File 09 ghi PC đã xác nhận, có nguồn chat, Chatwoot+Dify và AI_AUTO từ Pilot. File 00 vẫn hỏi lại các điểm này và coi PC là giả định; file 05 vẫn ràng quyền AUTO_LIMITED chưa có định nghĩa mới; file 04 vẫn ghi Draft 1–2 ngày, trong khi file 08 ghi Auto ngay Pilot. Cutover kỹ thuật khác Pilot có thể hợp lý, nhưng phải phân biệt rõ, không âm thầm đổi quyền đã chốt.

**Sửa:** cập nhật decision register hiện hành và file 00 từ câu trả lời đã ghi; giữ Unknown cho thứ chưa kiểm thực tế, không hỏi lại lựa chọn. Tách `account_action_mode` với trạng thái hội thoại, chốt phạm vi auto cho từng hành động. Nêu chính sách báo giá, giảm giá, liên hệ chủ động, chuyển người, thông báo khi không có người trực. Đổi KPI “nháp được duyệt” sang lấy mẫu đánh giá hậu kiểm cho AI_AUTO; Draft vẫn là chế độ tùy chọn.

**Đóng khi:** tất cả luồng Pilot dùng cùng quyền, có manual takeover/Stop và xử lý ngoài giờ. Không cần chủ shop trả lời lại những điều đã ghi.

### R2-05 — P1 — Chọn Workflow stateless nhưng hợp đồng lại cần Dify conversation

**Vị trí:** `04-architecture.md` Dify Workflow API; `06-ai-and-chat-learning.md` §3; `07-operations-and-budget.md` xóa dify_conversation_id.

Tài liệu Dify phân biệt Workflow mỗi lần gọi độc lập, không giữ conversation state, với Chatflow có context hội thoại. Hợp đồng hiện ánh xạ `(account_id, conversation_id) → dify_conversation_id` trong khi kiến trúc chọn Workflow.

**Sửa tối thiểu:** giữ một Workflow tham số hóa như đã chọn và để Bridge sở hữu history/memory; mapping sang `workflow_run_id/task_id`, `user` có namespace và bản workflow phát hành. Hoặc nếu chọn Chatflow, sửa hợp đồng/state/privacy tương ứng, không tự diễn giải hai API là một. Định nghĩa schema request/output có ví dụ cho classify, comment, chat và kiểm JSON fail-closed; cách route model/embedding qua 9Router và điều kiện fallback không mất guardrail.

**Đóng khi:** một request/response mẫu đúng API đã chọn, có ID để trace, cập nhật memory, hủy tác vụ và dọn log/dữ liệu; không còn dify_conversation_id nếu dùng Workflow thuần.

Nguồn: [Dify Workflow API](https://docs.dify.ai/en/api-reference/guides/workflow), [Dify Chatflow API](https://docs.dify.ai/en/api-reference/guides/chatflow). Chưa chọn tag triển khai; kiểm lại theo version trước code.

### R2-06 — P1 — Ví dụ persona đang dạy AI bịa pin/cấu hình/chính sách; guardrail chưa bắt được

**Vị trí:** `02-workflows.md` §3 ví dụ 5 giọng (dòng 59–65); `06-ai-and-chat-learning.md` §2–4; `05-data-and-contracts.md` §2.

Đầu vào ví dụ chỉ xác định mẫu máy i5/16GB, giá 10,5tr, BH 6 tháng; câu trả lời tự thêm pin 4–5h, CPU i5-1145G7, SSD 512GB, bao test 7 ngày và khẳng định độ bền. Nếu dùng làm ví dụ phong cách thì lỗi có thể lan sang cả 5 sale. Guardrail chỉ kiểm recommended_skus đang có hàng và từ cấm, chưa kiểm giá/thông số/chính sách trong `reply_text`. Reply có SKU hợp lệ nhưng giá sai vẫn qua.

Pre-send Catalog Check hiện chủ yếu viết cho nháp được người duyệt; phải áp dụng cả AI_AUTO, comment và post. Nếu snapshot thay đổi ở máy không liên quan thì không cần hủy mọi nội dung; đối chiếu đúng trường đã dùng. Policy cũng cần version và hiệu lực; xóa style cũ không tự thu hồi ưu đãi còn trong memory/log/context.

**Sửa:** cung cấp một fixture nguồn đầy đủ cho 5 ví dụ; chưa có pin thì mọi giọng phải nói chưa có kết quả kiểm tra. Cấu trúc hóa các claim cần bảo đảm và liên kết về nguồn, ưu tiên render trường thương mại từ dữ liệu xác minh. Chặn câu trả lời không có bằng chứng; cơ chế tối giản đủ kiểm giá/cấu hình/policy, không chỉ tìm từ cấm. Nêu quy tắc hết hạn nguồn lúc tự gửi và lúc đổi policy.

**Đóng khi:** có test đúng SKU/sai giá, tự thêm pin, bảo hành riêng, bao test không được cấp, policy đổi khi đang soạn, giá đổi trong AI_AUTO. Không yêu cầu mở rộng quản lý kho.

### R2-07 — P1 — Transport Fanpage, webhook local và phụ thuộc Dify chưa có thiết kế chạy được

**Vị trí:** `01-feasibility.md` ma trận và PoC-4; `04-architecture.md` sơ đồ; `07-operations-and-budget.md` §1/§3/§4.

1. Ma trận/PoC-4 gộp đăng bài Fanpage “qua Chatwoot”, nhưng tài liệu được dẫn chứng minh Messenger, không chứng minh publisher bài Page. FR-08b lại chọn Meta Pages API. Cần route đăng bài riêng, quyền và token riêng khi cần.
2. Meta không gọi webhook vào LAN shop trực tiếp. Câu “chỉ bind Chatwoot/Dify trên LAN” thiếu HTTPS ingress cho Meta, domain/verify/signature và route. Thiết kế tối giản có thể dùng tunnel/reverse proxy chỉ công khai endpoint cần thiết; 9Router/debug và DB vẫn nội bộ.
3. Danh sách “dịch vụ thực sự bật” Dify bỏ các thành phần có trong Compose chính chủ như plugin daemon/SSRF proxy, tùy tag và profile. Chưa chọn vector backend, version PostgreSQL/extension, cách tách DB/user/Redis namespace và backup media/upload/vector/plugin/app keys. Không cần tất cả service mặc định, nhưng không được bỏ phụ thuộc rồi vẫn gọi danh sách hoàn chỉnh.

**Sửa/đóng:** chốt tag Chatwoot/Dify và deployment bill of materials có service bật/tắt, port/network, volume và credential; route Fanpage publish riêng; sequence inbound Meta → HTTPS ingress → Chatwoot → Bridge. Với 9Router host, mô tả bind thực sự và firewall cho container; chỉ thay hostname không chứng minh truy cập được dịch vụ chỉ lắng nghe loopback.

Nguồn: [Chatwoot Messenger](https://www.chatwoot.com/features/facebook-integration), [Dify Compose chính chủ](https://github.com/langgenius/dify/blob/main/docker/docker-compose.yaml). `main` chỉ dùng đối chiếu thiếu sót, không thay tag triển khai.

### R2-08 — P1 — Quy tắc tìm khách và chia thời gian còn cho kết quả sai

**Vị trí:** `02-workflows.md` §1.1; `04-architecture.md` §4; `03-srs.md` FR-10.

**Phản ví dụ:** bài bán máy của đối thủ mới đăng có thể đạt điểm độ mới/khu vực/có máy tương tự rồi rơi vào nhánh 40–69 “hỏi thêm”, nếu không có hard filter bài tìm mua trước. Bản vòng 2 đã bỏ danh mục loại trừ rõ ở vòng 1. Hash nội dung+tên tác giả+Group thay đổi khi bài sửa, có thể thành “bài mới” và bị comment lại; tên không phải ID tác giả ổn định.

Quota 30% thời gian không tương đương 1 lát 15s mỗi 10 phút (~2,5%). FR-10 tối thiểu 3 lát trong 30 phút cũng không kiểm 30%. Hai chính sách này có tải/SLA khác nhau.

**Sửa:** hard eligibility trước scoring (bài cần mua/tư vấn, Group cho phép, chưa liên hệ, nhu cầu phù hợp); bài không có ID ổn định cần trạng thái uncertain/manual hoặc quy tắc nhận dạng bảo thủ, không coi hash mutable là chống trùng chắc chắn. Chọn một thuật toán fairness có cửa sổ/quota/deadline rõ, cách xử lý overload, giới hạn backlog và hạn dùng comment. Cho cả đăng bài và follow-up cơ hội đủ lượt chạy, không chỉ quét.

**Đóng khi:** decision table có bài bán máy, bài mua cũ, bài chỉnh sửa, không có ID, không có máy; timeline 30 phút inbox dồn cho ra số lát/tác vụ đúng chính sách đã chọn.

### R2-09 — P1 — Gate PoC chưa bao phủ tự động gửi và đang tự giảm phạm vi khi fail

**Vị trí:** `01-feasibility.md` §4; `08-validation-and-rollout.md` §1; `03-srs.md` FR/NFR.

PoC-3 chỉ comment có duyệt, trong khi chủ shop chọn tự động từ Pilot. PoC-8 ghi 0 race chung nhưng chưa có mẫu/concurrency/event replay/crash/restore/sync gap tương ứng các P0. PoC-4 đo webhook không chứng minh đăng Page. PoC-6 fail thì file 08 tự “chốt” triển khai Fanpage+Group dù inbox chung cá nhân là mục tiêu chính; fallback là đề xuất giảm phạm vi cần chủ shop quyết định, không được biến thành đạt mục tiêu.

**Sửa:** bổ sung kịch bản fake transport/mô phỏng cho race, lease, duplicate events và restore; chỉ các bước xác nhận nền tảng mới cần tài khoản được cấp quyền. Tách setup đồng ý trước mỗi comment với quyền auto trong task. Ghi sample count, pass/fail/inconclusive, điều kiện dừng và năng lực nào còn thiếu. Không đồng nhất việc spec được review với PoC đã chạy. Thêm màn hình/route thật cho Stop/Resume, takeover ACK, queue Group, draft/private note và cảnh báo; nêu dùng Chatwoot sẵn, custom extension hay UI Bridge.

**Đóng khi:** mỗi P0 có test cụ thể và chuỗi cổng không tuyên bố hoàn thành yêu cầu khi fallback bỏ chức năng. Chưa cần dựng app; tài liệu test/mẫu event đủ cho vòng 3.

### R2-10 — P2 — Chi phí đã bớt là điểm chặn nhưng vẫn cần bảng tính tái lập

**Vị trí:** `07-operations-and-budget.md` §2; `09-decisions-and-review.md` §5.

Đã có đơn giá và token tham chiếu; các khoảng giá không nhất thiết sai nhưng chưa suy ra được từ số lượng bài/hội thoại/lượt và context. Ví dụ dùng đúng giá tham chiếu, 15M input + 3M output = 8,1 USD trước dự phòng; thêm 15% và tỷ giá 25.500 thành khoảng 237.533 VND. Đây chỉ là điểm tính minh họa, không phải báo giá thực tế hoặc bác bỏ khoảng dự toán.

**Yêu cầu vòng sau:** khôi phục bảng workload theo từng mức và phép tính in/out/vision/embedding/model route; phân biệt ngân sách token do chủ shop điều chỉnh với trần tổng cũ, cơ chế cảnh báo với hard stop. Khi chưa rõ có hard cap tổng mới thì ghi quyết định còn mở, không tự nới hoặc coi token là miễn phí. Bổ sung backup/media và chi phí dịch vụ thực sự chọn; không hỏi lại chỉ để trì hoãn thiết kế.

**Đóng khi:** có thể tính lại từ đầu vào và đơn giá giả định/Unknown; số giá thực nghiệm tiếp tục Needs-validation. Không ngăn xử lý P0 chỉ vì chưa có hóa đơn AI.

## 4. Thứ tự sửa vòng 3 và điều kiện dừng review

1. Sửa R2-01/02/03 bằng route/event/timeline/recovery cụ thể. Đây là sửa cơ chế, không chỉ thêm từ “transaction”, “version” hoặc “exactly once”.
2. Đồng bộ quyết định chủ shop R2-04, hợp đồng Dify R2-05, sự thật trong nội dung R2-06, topology chạy được R2-07.
3. Hoàn thiện R2-08/09; R2-10 có thể giữ Needs-validation với bảng giả định đủ rõ. Không cần thiết kế pixel UI, viết mã ứng dụng hay triển khai PoC ngay.
4. Trả lời từng R2-ID trong file 09, dẫn file/đoạn sửa, có thể phản biện bằng nguồn hoặc phản ví dụ. Giữ lịch sử R1/R2; chỉ Codex ghi trạng thái đã kiểm lại.
5. Giữ thiết kế Draft và ghi “Chờ Codex review vòng 3”. Chủ shop chốt triển khai sau khi các P0/P1 thiết kế đã giải quyết, với các giới hạn platform/PoC còn mở được nêu rõ. Không buộc tài liệu phải chứng minh trước kết quả thực nghiệm chưa được phép chạy.

Khi các cơ chế trên rõ và nhất quán, có thể chốt tài liệu để chủ shop duyệt kế hoạch PoC; không cần tiếp tục vòng review chỉ để thêm độ dài.
