# Codex review vòng 3 — CitiLap Auto

- Ngày: 2026-11-21.
- Phạm vi: đọc đủ file `00`–`09` v0.4, kiểm từng phản hồi R2 và đối chiếu các vòng trước. File 03 có metadata v0.4 nhưng phần lớn nội dung vẫn là yêu cầu vòng 2.
- Kết luận: **Chấp nhận hướng kiến trúc và phân kỳ; cần sửa một vòng thu hẹp trước khi chốt tài liệu. Chưa xác nhận sẵn sàng triển khai sản phẩm hoặc chạy Facebook thật.**
- Kết quả R2: **6/10 đóng ở mức thiết kế**, 4 còn mở. Đóng thiết kế không có nghĩa PoC đã chạy.
- Phát hiện còn phải xử lý: **1 P0, 4 P1, 1 P2**. Đây là danh sách hợp nhất, không cộng dồn với R1/R2 để phóng đại số lỗi.
- Không cài dịch vụ, đăng nhập tài khoản hoặc gửi comment/tin. Chỉ đọc tài liệu, kiểm tra nội bộ, tính lại dự toán và đối chiếu nguồn công khai.

## 1. Phạm vi mới được ghi nhận

Theo chỉ đạo mới của chủ shop được Antigravity ghi trong file 09 §7:

- **Phase 1:** tự động tìm khách/comment/đăng Group; Messenger cá nhân và Fanpage gom vào Chatwoot để người trực tiếp trả lời (`HUMAN_ONLY`).
- **Phase 2:** bật AI Messenger 24/24 sau khi đạt điều kiện riêng.
- Giữ Chatwoot + Dify + Bridge, Google Sheets chỉ đọc, PC Windows có sẵn. Không hỏi lại các lựa chọn đã chốt.
- Không ép Phase 1 phải hoàn thành toàn bộ AI Messenger của Phase 2. Nhưng transport hộp chat cá nhân hai chiều vẫn là yêu cầu Phase 1, không được tự bỏ nếu PoC khó.

Hướng này giảm phạm vi thực hiện trước mà giữ đúng ưu tiên tạo khách. Không cần đổi stack hoặc viết lại cả bộ tài liệu để xử lý vòng review này.

## 2. Kiểm lại R2-01…R2-10

| ID | Kết quả Codex | Căn cứ / Phần còn lại |
|---|---|---|
| R2-01 | Open, thu hẹp | Route người/AI, takeover ACK và giới hạn in-flight đã đúng hướng. Chưa đặc tả thao tác cấp phép dispatch tuần tự với commit takeover; R3-01. |
| R2-02 | Resolved (design) | Router tách native/API Channel, unknown outgoing không đoán nguồn, ingest nguyên tử và backfill có sync_gap thay cho mất tin âm thầm. Cần PoC chứng minh ID/cursor/echo thực tế; bổ sung test khi đang backfill ở R3-04. |
| R2-03 | Resolved (design) | Có task lease + account lock, kiểm hạn lease/Stop, fencing tiến trình và quarantine outbound sau restore. Runbook vẫn chưa dùng quy tắc mới; phải đồng bộ R3-02 trước nghiệm thu vận hành. |
| R2-04 | Open, thu hẹp | File 00/04/05/08 đã ghi phân kỳ mới, SRS và ví dụ vẫn yêu cầu cũ; R3-02/04. |
| R2-05 | Resolved (design) | Đã chọn Workflow stateless và Bridge giữ memory/history; có request và schema output. Response envelope, run log/xóa dữ liệu cần hoàn thiện R3-05. |
| R2-06 | Open, thu hẹp | Fixture 5 persona đã sửa đúng nguồn, pre-send áp dụng mọi chế độ. Guardrail regex và điều kiện status chưa đạt; R3-03. |
| R2-07 | Resolved (design) | Đã có publisher Page riêng, HTTPS ingress, Dify plugin/SSRF và DB tách. Tag/route/firewall/interface thực tế là điều kiện kiểm trước PoC, chưa xác nhận triển khai chạy được. |
| R2-08 | Resolved (design) | Có hard eligibility, không auto bài không ID và chính sách phân chia theo phase. Chấp nhận thuật toán ở mức hướng; cập nhật SRS/test theo đúng tỷ lệ mới, không dùng 70/30 cũ. |
| R2-09 | Open, thu hẹp | Có Auto comment test, Fake Transport và UI vận hành được phân vai; còn thiếu ma trận cổng theo phase và các ca cụ thể R3-04. |
| R2-10 | Resolved (design) | Có workload và giả định đơn giá/giới hạn rõ; chưa phải chi phí đo thật. Sai số cộng token cần sửa ở R3-06, không chặn thiết kế lõi. |

## 3. Các sửa đổi cần hoàn tất

### R3-01 — P0 — Commit tiếp quản và cấp phép SENDING phải dùng chung cơ chế tuần tự

**Vị trí:** `04-architecture.md` §2 (conversation_dispatch_lock chỉ được nhắc ở route AI Fanpage); `05-data-and-contracts.md` §2 và §4.2; `03-srs.md` FR-05.

**Phản ví dụ chưa được xử lý:**

1. Worker đọc hội thoại `AI_AUTO`, version=1.
2. Người tiếp quản commit `HUMAN_ACTIVE`, version=2, ghi `takeover_acked_at`.
3. Worker chạy câu UPDATE task sang `SENDING` tại §4.2. Câu này chỉ xét lease/account lock/Stop, không xét version, mode hay state hội thoại.
4. Worker gửi. Task chưa SENDING khi ACK nhưng vẫn gửi, trái tiêu chí mới.

Gắn nhãn task là in-flight sau bước 3 không giải quyết interleaving này. Chỉ bổ sung một lần đọc version riêng trước UPDATE cũng chưa đủ nếu hai transaction không tranh cùng khóa.

**Sửa tối thiểu:** đặc tả một thao tác `authorize_dispatch` với phạm vi rõ: giữ khóa hàng hội thoại (hoặc cơ chế tuần tự tương đương) trong transaction ngắn; kiểm mode/phase, state, expected handoff/context/policy, sync completeness, task/account lease và Stop; chuyển task sang SENDING trước commit. Transaction takeover phải tranh cùng khóa hội thoại và chỉ trả ACK sau commit. Task `origin=HUMAN` bỏ điều kiện AI, vẫn phải qua Stop, dedup và lane hợp lệ. Không giữ transaction DB trong suốt network/DOM call.

**Tiêu chí đóng:** pseudocode hoặc SQL/timeline cho hai transaction tranh khóa. Nếu takeover thắng thì AI chưa SENDING bị hủy; nếu dispatch thắng thì chỉ task đó được coi in-flight trước ACK. Nêu scope Phase 2 cho AI Messenger; quy tắc Stop/lease vẫn áp dụng Phase 1 Group. Không cần viết mã ứng dụng để đóng lỗi thiết kế này.

### R3-02 — P1 — Đồng bộ bản đặc tả hiện hành; không chỉ đổi số phiên bản

**Vị trí cụ thể:**

- File 03 FR-02 vẫn cho `hash phụ`, trái file 02: không có ID ổn định phải `UNCERTAIN_ID`, không auto.
- File 03 FR-05 vẫn cam kết 0 tin sau khi bấm tiếp quản, chưa dùng ACK/in-flight và chưa phân Phase 1/2.
- File 03 FR-06/08b vẫn dẫn `PoC-4` thay vì `4a/4b`; FR-10 vẫn 70/30, trái file 04 chọn 80/20 ở Phase 2.
- Các link file 05 §5, §2.3, §4 cho sync đã sai sau khi đánh lại mục.
- File 01 ma trận vẫn gộp đăng bài Page qua Chatwoot và dùng PoC-4, dù bảng PoC bên dưới đã sửa.
- File 02 ví dụ xuyên suốt vẫn người duyệt comment rồi AI tư vấn inbox, trái Phase 1 hiện hành; cần gắn rõ ví dụ Phase 2 hoặc viết lại ví dụ Phase 1.
- File 07 runbook restore chỉ rà SENDING/UNCERTAIN rồi mở tài khoản, chưa bắt buộc `post-restore-quarantine` cho PENDING/LEASED/SENDING. Dòng reconnect dẫn §4.3 nhưng backfill đã chuyển sang §3.3.

**Sửa tối thiểu:** cập nhật các đoạn hiện hành, giữ lịch sử review nguyên. Lấy file 03 làm danh mục yêu cầu có cột Phase, Priority và gate tương ứng; mọi tài liệu dẫn về một quy tắc chuẩn thay vì chép nhiều phiên bản.

**Khôi phục phần bị lược mất:** file 05 không còn hợp đồng cột Sheets đầy đủ, danh mục thực thể DB/mapping và khóa idempotency theo hành động từng có ở các vòng trước. Bổ sung bảng ngắn đủ định nghĩa kiểu, required, unique, state transitions và nơi sở hữu. Không cần DDL/migration hoặc thiết kế kho. Ví dụ: bảng tasks phải biết trạng thái/lease/idempotency/deadline/origin; mapping thread/message phải có phạm vi account/channel; bảng Sheets phải có quy tắc SKU/giá/status/URL lỗi.

**Restore:** runbook phải quarantine trước Resume và nêu khoảng lịch sử gửi mất do RPO. Không tự tạo lại tác vụ cùng bài trong khoảng mất dữ liệu chỉ vì dedup DB chưa có; đối soát hoặc giới hạn discovery sau restore trước mở auto. Quarantine task có trong backup chưa phục hồi được log những task tạo sau backup.

**Đóng khi:** SRS, ma trận kênh, workflow và runbook cho cùng hành vi, cùng Phase; tham chiếu tồn tại. Đây là sửa tính nhất quán, không yêu cầu thêm tính năng.

### R3-03 — P1 — Guardrail nội dung còn phản ví dụ lọt và chặn nhầm

**Vị trí:** `06-ai-and-chat-learning.md` §2; `05-data-and-contracts.md` §1.

**Các phản ví dụ cần dùng làm test:**

- Nguồn `battery_test=null`, AI viết “pin dùng được sáu tiếng” thay cho đúng chuỗi `pin 4-5`: rule từ khóa hiện tại không bắt.
- Hai SKU giá 10,5tr và 12tr, AI đổi giá cho nhau: kiểm “mọi giá thuộc tập giá SKU” vẫn có thể qua dù gán sai máy.
- Câu “Ngân sách bạn 12 triệu, chiếc này 10,5 triệu” bị chặn nếu mọi số tiền phải bằng giá sản phẩm, dù 12tr là nhu cầu khách.
- Máy đổi từ CON_HANG sang DAT_COC hoặc SAP_VE: pre-send hiện chỉ yêu cầu hủy nếu HET_HANG/đổi giá.
- Nháp có warranty_note thay đổi nhưng giá/status không đổi: dữ liệu tham chiếu có warranty, hành động mismatch chưa quy định đầy đủ.

**Sửa tối thiểu:** với nội dung auto thương mại, ưu tiên các đoạn giá/cấu hình/bảo hành được render từ trường đã xác minh theo SKU; AI chọn cách nói/ý tư vấn trong phạm vi được cấp. Nếu giữ free text factual, phải có cách gắn claim tới nguồn và xử lý unknown, không gọi vài blacklist là bảo đảm không bịa. Rule tiền tệ phải phân biệt giá chào bán với ngân sách khách, trả góp/ship nếu được cấp policy. `status != CON_HANG` chặn quảng bá máy đó; policy/warranty/spec dùng trong bài phải được kiểm khi thay đổi. Nêu cache/freshness được chấp nhận, nguồn lỗi thì không tự khẳng định giá/tồn.

**Đóng khi:** decision table và output mong đợi cho các ca trên, áp dụng comment/post Phase 1 và chat AI Phase 2. Không cần classifier/phân tích ngôn ngữ phức tạp nếu template dữ liệu đã đủ.

### R3-04 — P1 — Cổng PoC cần theo Phase và có test cho hộp chat người dùng thật

**Vị trí:** `01-feasibility.md` PoC-6/7/8; `08-validation-and-rollout.md` Cổng 1; `04-architecture.md` Admin UI.

Phase 1 không bật AI Messenger, nhưng file 08 vẫn buộc đạt toàn bộ PoC-1…8 không phân phần Phase 2. Không cần giữ mục tiêu AI Messenger chưa làm để chặn Group + hộp chat người trả lời. Ngược lại, Phase 1 vẫn cần transport cá nhân đúng; không được coi việc AI tắt là miễn kiểm gửi/echo/mất tin.

**Sửa tối thiểu:** thêm ma trận PoC/test → Phase 1 bắt buộc / Phase 2 bắt buộc / không áp dụng. PoC-8 tách module mô phỏng theo phase, giữ crash/lease/restore Group và đồng bộ người Phase 1; test takeover AI Messenger trước bật Phase 2. Chốt điều kiện vượt Pilot → 3–5 tài khoản và điều kiện bật AI 24/24 riêng.

**Các ca test cụ thể còn cần ghi:**

- Đang backfill thì có tin mới; chặn tạo/gửi phản hồi AI cho tới khi sync hoàn chỉnh. Cursor checkpoint phải giữ mốc trước reconnect, không tiến sai hướng khi đọc ngược; vượt giới hạn thì hiển thị sync_gap, không âm thầm mất tin.
- Người trả lời trong Chatwoot API Channel: tin đang queued/sending/sent/failed/uncertain phải được hiển thị hoặc ghi cảnh báo ở nơi xác định; tạo tin trong Chatwoot chưa có nghĩa Facebook đã nhận. Worker down/Stop phải cho người thấy chưa gửi, không báo thành công giả.
- Crash trước/giữa/sau send; webhook lặp, hai worker cùng account; restart bình thường với SENDING phải đối soát. Giữ lại test thay vì làm mất khi rút ngắn tài liệu.
- Test giao tranh transaction của R3-01 trước bật AI Messenger; test các claim R3-03 cho Group auto ngay Phase 1.

**Đóng khi:** có ID test, setup, expected result và gate; dữ liệu giả đủ cho kiểm logic. Thực nghiệm Facebook/PoC vẫn chờ chủ shop chốt kế hoạch, không cần tự chạy để hoàn thành tài liệu.

### R3-05 — P1 — Workflow stateless không có nghĩa Dify không lưu dữ liệu chạy

**Vị trí:** `06-ai-and-chat-learning.md` §1, câu chỉ xóa Chatwoot + Bridge; `07-operations-and-budget.md` ma trận dữ liệu còn `dify_conversation_id`.

Đã sửa đúng việc Workflow không giữ conversation state giữa các lượt. Nhưng Dify có workflow run history/logs; input/output gửi vào Workflow có thể còn trong hệ thống Dify và backup. Xóa Chatwoot/Bridge không tự xóa các bản này. File 07 vẫn yêu cầu xóa một ID hội thoại không dùng nữa.

**Sửa tối thiểu:** thêm Dify run input/output, logs, uploads và KB/vector vào ma trận dữ liệu: có lưu gì, quyền xem, retention/xóa được hỗ trợ ở version chọn, backup hết hạn thế nào. Nếu chưa có API xóa tương ứng thì ghi giới hạn và cấu hình retention/minimize inputs, không hứa xóa tức thời toàn bộ. Không cần bật truy cập DB ứng dụng của Dify từ Bridge.

Hợp đồng ví dụ phải phân biệt JSON nghiệp vụ `data.outputs` với response envelope của `/workflows/run` (run/task/status/errors và output) theo version chọn. Trace các ID này thay vì dify_conversation_id. Raw response lỗi/failed không được coi là một reply hợp lệ chỉ vì HTTP 200.

**Đóng khi:** một ví dụ success/failed response đã bóc output và quy trình xử lý yêu cầu xóa ở cả Chatwoot, Bridge, Dify, file/backup có phạm vi rõ.

Nguồn đối chiếu ngày 2026-11-21: [Dify Workflow API](https://docs.dify.ai/en/api-reference/guides/workflow) mô tả từng run độc lập nhưng có run detail/logs; [Chatwoot Create Message](https://developers.chatwoot.com/api-reference/messages/create-new-message) mô tả tạo bản ghi tin, không chứng minh transport cá nhân custom đã gửi thành công. Đối chiếu lại API ở tag triển khai, không lấy tài liệu web hiện hành làm bằng chứng hệ thống CitiLap đã chạy.

### R3-06 — P2 — Sửa phép cộng token theo bảng workload đã chọn

**Vị trí:** `07-operations-and-budget.md` §1.

Tính lại đúng các hệ số input/output trong bảng, 30 ngày và +15%:

| Mức tải | Input triệu token | Output triệu token | AI VND/tháng theo giá tham chiếu |
|---|---:|---:|---:|
| Pilot | 5,175 | 0,98325 | 69.676 |
| 3 tài khoản | 56,0625 | 8,5905 | 691.747 |
| 5 tài khoản | 106,95 | 16,4565 | 1.321.736 |

Giá tham chiếu vẫn là 0,30 USD/M input, 1,20 USD/M output và 25.500 VND/USD, không phải giá nhà cung cấp đã kiểm tra. File hiện dùng 55,9/9,8 và 107,6/18,7 nên chưa tái lập đúng. Nếu muốn có dự phòng ngoài 15%, tách dòng dự phòng thay vì cộng ngầm. Tổng thêm backup tương ứng khoảng 119.676 / 791.747 / 1.471.736 VND. Chi phí vision/embedding thực vẫn Needs-validation nếu đơn vị tính khác.

**Đóng khi:** sửa bảng/công thức; giữ ngân sách tổng còn chờ chủ shop chốt và không chặn việc sửa P0 vì đơn giá chưa có.

## 4. Giao Antigravity vòng sửa tiếp — Không mở rộng thiết kế

1. Giữ stack và phân kỳ hiện tại. Sửa R3-01 bằng transaction/timeline cụ thể; không chỉ thêm câu “có lock”.
2. Đồng bộ R3-02, sửa R3-03 và R3-05, chia test/gate R3-04; R3-06 là phép tính nhỏ có thể sửa cùng lượt.
3. Trả lời từng R3-ID trong file 09, dẫn đúng file/mục đã sửa. Giữ lịch sử vòng 1–3. Không tự ghi Codex đã đóng lỗi.
4. Không cần thêm module mới, prototype UI, migration hoặc triển khai dịch vụ trong vòng này. Khôi phục hợp đồng tối thiểu bị lược, không sao chép lại hàng loạt bản cũ.
5. Hoàn tất thì ghi “Chờ Codex review vòng 4”. Nếu đạt các điều kiện đóng, review tiếp chỉ kiểm thay đổi để chốt thiết kế có điều kiện PoC; không cần phát sinh vòng chỉ để kéo dài tài liệu.
