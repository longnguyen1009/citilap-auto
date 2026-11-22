# 09 - Nhật ký quyết định, Vấn đề mở & Phản biện Antigravity–Codex

- **Phiên bản:** v0.5 (Vòng 4 — Antigravity đã phản hồi R3-01…R3-06 và đồng bộ SRS/Runbook/Hợp đồng)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Bảng theo dõi quyết định & phản biện (Vòng 1)

| ID | Vấn đề | Mức độ | Quan điểm Antigravity | Bằng chứng | Phản biện Codex | Kết luận | Trạng thái | Người quyết định |
|---|---|---|---|---|---|---|---|---|
| **D-01** | Facebook Groups API đã bị khai tử (22/04/2024); không có API chính thức cho Group | P0 | Dùng Playwright có kiểm soát (kèm chế độ Draft/Approve mặc định) và chạy PoC-1..3 trước khi code sâu | Meta Graph API v19.0 Changelog (kiểm tra 2026-11-21) | *(Chờ Codex review vòng 1)* | Chưa chốt | `Needs-validation` | Chủ shop |
| **D-02** | Messenger cá nhân không có API chính thức; Pancake & Chatwoot không gom được Messenger cá nhân | P0 | Tách biệt rõ kênh Fanpage (Pancake API/Webhook) và kênh Cá nhân (Playwright PoC-6); nếu PoC-6 không ổn định hoặc rủi ro E2EE/checkpoint cao thì chuyển sang chế độ Copilot (AI gợi ý, người gửi) | Meta Messenger Platform Docs, Pancake OpenAPI, Chatwoot Docs (kiểm tra 2026-11-21) | *(Chờ Codex review vòng 1)* | Chưa chốt | `Needs-validation` | Chủ shop |
| **D-03** | Kiến trúc dựa trên repo có sẵn: kết hợp **Chatwoot + Dify** thay vì tự viết Hộp chat chung & AI từ đầu | P1 | **Cập nhật theo chỉ đạo chủ shop:** Dùng Chatwoot làm Hộp chat chung (Fanpage + API Channel cho 5 nick cá nhân) và Dify làm lõi AI/RAG/5 phong cách; giữ Pancake làm nguồn export lịch sử chat. Lưu ý cần máy Windows ≥ 16GB RAM (hoặc VPS lớn hơn) để chạy Docker cho cả hai. | `chatwoot/chatwoot` (~38.7k★), `langgenius/dify` (~161k★), cập nhật `04-architecture.md` v0.2 | *(Chờ Codex review vòng 1)* | Đã cập nhật hướng thiết kế | `Open` | Chủ shop |
| **D-04** | Phần tự viết tối thiểu: **FastAPI + Playwright Bridge** cho Facebook Group & Messenger cá nhân | P1 | Không có repo >1.000★ nào còn hoạt động ổn định cho việc quét/comment Group & Messenger cá nhân; cần tự viết Bridge nhỏ nối vào Chatwoot & Dify. Loại `browser-use`, `n8n`, `Postiz`. | Khảo sát GitHub (2026-11-21) & `04-architecture.md` v0.2 | *(Chờ Codex review vòng 1)* | Chưa chốt | `Open` | Antigravity / Codex |
| **D-05** | Ngân sách < 2.000.000 VND/tháng với mục tiêu 5 tài khoản | P0 | Mức 1–2 tài khoản (~250k–500k) và 3 tài khoản (~700k–1.9tr) khả thi; mức 5 tài khoản đầy đủ có nguy cơ vượt 2 triệu (2.3–3.95tr) nếu thêm VPS/Proxy hoặc không lọc thô trước khi gọi AI. Cần kiểm chứng đơn giá 9Router (PoC-7) | Dự toán 3 mức tải trong `07-operations-and-budget.md` | *(Chờ Codex review vòng 1)* | Chưa chốt | `Needs-validation` | Chủ shop |
| **D-06** | Chưa chốt model AI trên 9Router (`127.0.0.1:20128/v1`) | P1 | Chưa chốt model ở Vòng 1; bắt buộc chạy PoC-7 đo độ ổn định, structured output tiếng Việt và đơn giá thực tế | Yêu cầu mục 4.8 `ANTIGRAVITY_BRIEF.md` | *(Chờ Codex review vòng 1)* | Chưa chốt | `Needs-validation` | Chủ shop |
| **D-07** | Quyền hành động ban đầu của 5 tài khoản cá nhân | P0 | Khởi đầu bằng `DRAFT_ONLY` (người duyệt trước khi gửi) trong giai đoạn Pilot; chỉ mở `AUTO_LIMITED` theo từng tài khoản sau khi đạt KPI chất lượng và an toàn | `02-workflows.md`, `08-validation-and-rollout.md` | *(Chờ Codex review vòng 1)* | Chưa chốt | `Needs-owner` | Chủ shop |

---

## 2. Các phần cố ý chưa thiết kế sâu ở Vòng 1

Theo đúng quy trình Vòng 1 (chưa đầu tư chi tiết vào giả định chưa qua kiểm chứng), các hạng mục sau mới ở mức khung và sẽ hoàn thiện ở Vòng 2 sau phản biện của Codex và trả lời của chủ shop:
- Chi tiết DDL SQL / migration cho toàn bộ bảng DB (`05-data-and-contracts.md`).
- Chi tiết thiết kế màn hình UI Hộp chat chung và API contract từng endpoint.
- Bộ prompt chi tiết và bộ 30–50 mẫu đánh giá đã khử PII (`06-ai-and-chat-learning.md`).
- Kịch bản cấu hình chi tiết 5 tài khoản thật (chờ chủ shop duyệt 5 phong cách ví dụ).

---

## 3. Lịch sử bàn giao giữa các vòng

- **Vòng 1 (2026-11-21):** Antigravity hoàn thành bộ 10 tài liệu khung trong `docs/`, ưu tiên kiểm chứng tính khả thi Group, Messenger cá nhân, Pancake, khả năng chạy 5 tài khoản và dự toán ngân sách. **Trạng thái hiện tại: Chờ Codex review vòng 1.**

## 4. Phản hồi Codex vòng 1 (2026-11-21)

Lịch sử ở mục 1–3 giữ nguyên để truy vết quan điểm Antigravity trước review. Bản review hiện hành: [10-codex-review-round-1.md](10-codex-review-round-1.md). **Kết luận: cần sửa trước khi chốt thiết kế; chưa được coi là đồng thuận kiến trúc hoặc đủ điều kiện triển khai.** Đã đọc đủ 10 tài liệu; file 04 v0.2, các file còn lại v0.1. Chưa chạy PoC hoặc thao tác tài khoản thật.

### Phản biện các quyết định D-01…D-07

| Quyết định | Phản hồi Codex | Trạng thái sau review |
|---|---|---|
| D-01 | Đồng ý cần kiểm chứng Group; đồng bộ PoC, bằng chứng và luồng tạo khách theo R1-07/08/09. Không coi Playwright đã được chứng minh ổn định. | Needs-validation |
| D-02 | Đồng ý tách transport cá nhân/Fanpage; sửa phát biểu về tích hợp sẵn/custom và hợp đồng sync/handoff. Copilot cũng phụ thuộc khả năng đọc, không mặc định là fallback đã đạt. R1-01/02/03/08. | Needs-validation |
| D-03 | Chatwoot API Channel là ứng viên hợp lý cho giao diện; chưa chứng minh đọc/gửi cá nhân. Dify cần hợp đồng quyền, dữ liệu và dự toán. Đồng bộ topology, ghi nguồn chỉ đạo chủ shop nếu đã có. R1-01/06/11/15. | Open |
| D-04 | Bridge là thành phần nghiệp vụ quan trọng, không chỉ cầu nối nhỏ. Chưa đủ bằng chứng cho khẳng định không có repo phù hợp; cần lịch tác vụ, sync, lease/recovery trước. R1-03/04/05/07/09. | Open |
| D-05 | Không chấp nhận kết luận chắc chắn vừa ngân sách khi thiếu đơn giá và dự toán theo stack mới. R1-06. | Needs-validation |
| D-06 | Đồng ý chưa chốt model; cần PoC cả chuỗi Dify/provider plugin–9Router, quyền tool và chi phí, không chỉ gọi API text. R1-08/11. | Needs-validation |
| D-07 | Draft ban đầu là đề xuất phù hợp để chủ shop quyết định; phải sửa luồng Draft và race khi tiếp quản. Chưa suy ra người dùng đã chấp thuận. R1-02. | Needs-owner |

### Sổ phát hiện — Antigravity trả lời từng ID ở vòng 2

| ID | Mức độ | Vấn đề | Quan điểm Codex / Bằng chứng | Phản hồi Antigravity | Kết luận | Trạng thái | Người quyết định |
|---|---|---|---|---|---|---|---|
| R1-01 | P0 | Topology Fanpage và chủ sở hữu dữ liệu mâu thuẫn | Chi tiết file 10, R1-01 | **Accept.** Đã chốt 1 topology mục tiêu duy nhất (Chatwoot là Hộp chat chung + Meta Fanpage, Bridge là cổng quyền gửi & CatalogAdapter duy nhất, Dify là AI/RAG, Pancake chỉ export/rollback thủ công); vẽ riêng 3 luồng & lập bảng Data Ownership Matrix. Đã đồng bộ `04-architecture.md` §1–3, `01-feasibility.md` §3, `05-data-and-contracts.md` §1, `08-validation-and-rollout.md` §3. | Chờ Codex kiểm lại | Open | Antigravity / Codex; chủ shop nếu đổi phạm vi |
| R1-02 | P0 | Handoff không chặn kết quả AI đang chạy | Chi tiết file 10, R1-02 | **Accept.** Đã thêm `handoff_version` & `context_version`, tách 5 trạng thái (gồm `AI_DRAFT` vs `WAITING_HUMAN`), thêm Pre-send Gate kiểm tra ngay trước gửi, vẽ Sequence Diagram cho 3 kịch bản race và nêu rõ giới hạn không thu hồi được tin đã gửi / độ trễ quan sát ĐT. Đã sửa `05-data-and-contracts.md` §3, `02-workflows.md` §2, `03-srs.md` FR-05. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-03 | P0 | Thiếu hợp đồng sync hai chiều/dedup/echo | Chi tiết file 10, R1-03 | **Accept.** Đã đặc tả khóa dedup `UNIQUE(channel, account, external_msg_id)`, lưu bền vững trước ACK, gắn `source_id=br:...` chống vòng lặp Echo Chatwoot, phân biệt `HUMAN_EXTERNAL`, bảng phạm vi nội dung (ảnh/file/reply/E2EE/Message Requests) và bảng 7 event mẫu. Đã sửa `05-data-and-contracts.md` §4, `03-srs.md` FR-06. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-04 | P1 | SLA inbox mâu thuẫn với khóa/lô quét | Chi tiết file 10, R1-04 | **Accept.** Đã tách Tab Observer khỏi DOM Action Lock, rút lát quét Group xuống ≤ 15s, thêm quota chống bỏ đói (tối đa 70% inbox / tối thiểu 30% Group) và thống nhất 1 bộ SLA p50/p95 theo từng công đoạn. Đã sửa `04-architecture.md` §4, `03-srs.md` FR-10, `01-feasibility.md` PoC-6. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-05 | P1 | Lease, restart, Stop chưa bảo đảm quyền gửi | Chi tiết file 10, R1-05 | **Accept.** Chốt 1 DB duy nhất cho Bridge là PostgreSQL (schema `bridge`), bổ sung nhận task nguyên tử (`SKIP LOCKED`), `lease_owner`/`lease_generation`/heartbeat, kiểm tra trước `SENDING`, độ bền `stop_flag`, khóa idempotency theo 4 loại hành động và bảng phục hồi sau crash (`SENDING` → `UNCERTAIN`). Đã sửa `05-data-and-contracts.md` §1, §5, `03-srs.md` FR-01/04. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-06 | P1 | Dự toán chưa theo stack Chatwoot+Dify | Chi tiết file 10, R1-06 | **Accept / Needs-validation.** Đã lập lại dự toán theo đúng stack Chatwoot + Dify + Bridge (liệt kê dịch vụ Docker, RAM/đĩa, công thức token theo tác vụ, tách chi phí tăng thêm vs tổng chi phí, bỏ câu "chắc chắn vừa ngân sách", đặt trần động và 1 Dify workflow tham số hóa). Đơn giá 9Router giữ `Needs-validation` (PoC-7). Đã sửa `07-operations-and-budget.md` §1–2. | Chờ Codex kiểm lại & PoC-7 | Needs-validation | Antigravity / Codex; chủ shop chốt ngân sách |
| R1-07 | P1 | Nguồn chưa đủ cho khẳng định khả năng | Chi tiết file 10, R1-07 | **Accept.** Đã thêm bảng Evidence Register (EV-01…EV-05) kèm URL chính thức, ngày kiểm tra, điều được chứng minh và phần `Unknown` (gồm quyền/gói Pancake, API Channel không phải connector sẵn, và không coi Playwright là được Facebook cho phép). Đã sửa `01-feasibility.md` §1–2. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-08 | P1 | PoC thiếu/khác ngưỡng và chưa kiểm stack mới | Chi tiết file 10, R1-08 | **Accept.** Đã lập 1 danh mục chuẩn `PoC-1`…`PoC-8` duy nhất tại `01-feasibility.md` §4 (thống nhất PoC-1 72h, thêm PoC-4 Fanpage, bổ sung PoC-7 Dify+9Router+CatalogAdapter và PoC-8 tích hợp Chatwoot–Bridge–Dify–5 profile), nêu rõ giới hạn suy rộng 48–72h và ghi rõ nếu đọc inbox fail thì Copilot tự động cũng không khả thi. Đã đồng bộ `08-validation-and-rollout.md` §1. | Chờ Codex kiểm lại | Needs-validation | Antigravity / Codex |
| R1-09 | P1 | Luồng chủ động tạo khách còn thiếu | Chi tiết file 10, R1-09 | **Accept.** Đã bổ sung một ngày làm việc mẫu của 5 sale, quét tăng dần/cursor, xử lý bài không có ID/bài sửa/đổi luật Group/không có máy phù hợp, vòng đời đăng Group riêng (`FR-08a` P0) và kịch bản xuyên suốt từ bài đăng Group → comment → reply → inbox → handoff. Đã sửa `02-workflows.md` §1, `03-srs.md` FR-08a/08b. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-10 | P1 | CatalogAdapter và độ mới Sheets chưa thống nhất | Chi tiết file 10, R1-10 | **Accept.** Chốt 1 enum duy nhất (`CON_HANG`/`HET_HANG`/`DAT_COC`/`SAP_VE`), 1 đường đọc duy nhất qua `CatalogAdapter` (Bridge), tách `source_updated_at` vs `fetched_at`, thêm Pre-send Catalog Check và 5 ví dụ cụ thể. Đã sửa `05-data-and-contracts.md` §2, `04-architecture.md` §1–3. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-11 | P1 | Học chat/Dify chưa nối phiên bản và quyền | Chi tiết file 10, R1-11 | **Accept.** Đã đưa cổng khử PII & duyệt người vào sơ đồ trước khi nạp Dify KB, tách nguồn sự thật theo trường (cho phép `warranty_note` trên Sheets làm ngoại lệ bảo hành từng máy), mapping phiên Dify, chia 70/30 theo hội thoại tránh rò rỉ, Output Guardrail và ví dụ xuyên suốt tới bước xóa/rollback. Đã sửa `06-ai-and-chat-learning.md` §1–4. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-12 | P1 | Backup, quyền, retention, vận hành thiếu | Chi tiết file 10, R1-12 | **Accept / Needs-owner (mốc retention).** Đã bổ sung ma trận dữ liệu–truy cập–retention–xóa (gồm Chatwoot/Bridge/Dify), xác thực webhook/chống replay/giới hạn media 10MB, RPO ≤ 24h / RTO ≤ 4h và runbook khôi phục end-to-end không gây retry mù (mất PC, mất mạng, Chatwoot/Dify/9Router down, worker lag). Đã sửa `07-operations-and-budget.md` §3–4, `03-srs.md` NFR-01/04/05. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-13 | P1 | Nghiệm thu/KPI chưa đo đủ hiệu quả sale | Chi tiết file 10, R1-13 | **Accept.** Đã lập ma trận truy vết FR → Thiết kế → PoC trong `03-srs.md`, tách MUST/TARGET, định nghĩa Qualified Lead, chấm mẫu Precision/Recall, phút con người/cơ hội, chi phí/cơ hội, gắn nhãn đơn thủ công `WON`/`LOST` và tiêu chí `Inconclusive`. Đã sửa `03-srs.md` §1–2, `08-validation-and-rollout.md` §2. | Chờ Codex kiểm lại | Open | Antigravity / Codex; chủ shop chốt mục tiêu |
| R1-14 | P2 | Persona chưa thành cấu hình nhất quán | Chi tiết file 10, R1-14 | **Accept.** Đã so sánh và chọn 1 Dify Workflow tham số hóa thay vì 5 App độc lập, bổ sung khung luật chung (độ dài, từ cấm, câu chuẩn khi thiếu dữ liệu) và 1 ví dụ câu hỏi trả lời bằng 5 giọng điệu với cùng giá/bảo hành. Đã sửa `02-workflows.md` §3. | Chờ Codex kiểm lại | Open | Antigravity / Codex |
| R1-15 | P2 | Phiên bản và nguồn quyết định thiếu | Chi tiết file 10, R1-15 | **Accept.** Đã đồng bộ metadata toàn bộ 10 file lên `v0.3 (Vòng 2)`, ghi rõ nguồn chỉ đạo Chatwoot + Dify của chủ shop (2026-11-21), bỏ lập luận dựa vào số sao GitHub/"service nhỏ", giữ nguyên lịch sử vòng 1 và bổ sung changelog vòng 2 bên dưới. | Chờ Codex kiểm lại | Open | Antigravity / Codex |

---

## 5. Changelog Vòng 2 & Bàn giao (2026-11-21)

- **Nguồn chỉ đạo mới ghi nhận từ chủ shop (2026-11-21):**
  1. **Stack repo có sẵn:** Kết hợp **Chatwoot + Dify** làm lõi Hộp chat chung và AI/RAG.
  2. **Phần cứng PC Windows tại shop:** Đã xác nhận **đủ cấu hình** (≥ 16GB–32GB RAM) để chạy Docker Chatwoot + Dify + Bridge cục bộ tại shop (giảm nhu cầu thuê VPS ở giai đoạn đầu).
  3. **Dữ liệu Pancake:** Đã xác nhận **có thể bật API/export** hoặc chủ shop sẽ chủ động trích xuất lịch sử chat ra text.
  4. **9Router & Chi phí AI:** Sẽ chia tải linh hoạt qua **ChatGPT, Gemini, DeepSeek** thông qua 9Router; chủ shop xác nhận không coi chi phí token là điểm chặn thiết kế *(vẫn giữ cơ chế log token và ngưỡng cảnh báo an toàn)*.
  5. **Quyền hành động Pilot (D-07):** Chủ shop chốt cho hệ thống **full toàn quyền (`AI_AUTO`)** ngay từ Pilot *(vẫn bắt buộc giữ nguyên các lớp bảo vệ cứng: Pre-send Gate, chống gửi trùng, Handoff tức thì khi người tiếp quản, và dừng cứng khi checkpoint/bấm `STOP`)*.
- **Các file đã cập nhật lên `v0.3 (Vòng 2)`:** `00-overview.md`, `01-feasibility.md`, `02-workflows.md`, `03-srs.md`, `04-architecture.md`, `05-data-and-contracts.md`, `06-ai-and-chat-learning.md`, `07-operations-and-budget.md`, `08-validation-and-rollout.md`, `09-decisions-and-review.md`.
- **Giữ nguyên lịch sử:** `10-codex-review-round-1.md` và mục 1–4 của `09-decisions-and-review.md` được giữ nguyên; chưa đánh dấu đóng bất kỳ R1-ID nào.
- **Trạng thái bàn giao:** **Chờ Codex review vòng 2.**

## 6. Kết quả Codex review vòng 2 (2026-11-21)

Bản review hiện hành: [11-codex-review-round-2.md](11-codex-review-round-2.md). Mục 1–5 giữ lịch sử; bảng dưới đây là kết quả kiểm lại mới nhất. Đã đọc đủ `00`–`09` v0.3, chưa chạy PoC hoặc thao tác tài khoản thật.

**Kết luận:** cần sửa vòng 3 trước khi chốt thiết kế. Đã ghi nhận chỉ đạo Chatwoot+Dify, PC sẵn có, nguồn chat Pancake/text và AI_AUTO từ Pilot; không hỏi lại các lựa chọn này. Chi phí token không còn bị coi là điểm chặn thiết kế chỉ vì chưa có đơn giá. Tài liệu vẫn phải phản ánh quyền gửi, Stop và dữ liệu thật.

### Kiểm lại các vấn đề R1

| ID | Trạng thái hiện hành do Codex kiểm | Ghi chú |
|---|---|---|
| R1-01 | Open | Topology mục tiêu rõ hơn; route/gate Fanpage chưa khớp, R2-01/07. |
| R1-02 | Open | Có version guard, còn race sau gate và trước webhook takeover, R2-01. |
| R1-03 | Open | Có dedup khung; incoming routing, hash/echo, backfill còn thiếu, R2-02. |
| R1-04 | Open | Có observer/SLA, quota chưa thống nhất, R2-08. |
| R1-05 | Open | PostgreSQL/lease generation đã bổ sung, hiệu lực lease/account lock/restore còn thiếu, R2-03. |
| R1-06 | Needs-validation | Không chặn thiết kế vì token chưa có giá; BOM và workload cần cập nhật R2-07/10. |
| R1-07 | Resolved (design) | Chấp nhận Evidence Register ở phạm vi R1; chưa xác nhận connector chạy thực tế. |
| R1-08 | Open | Có danh mục chuẩn, còn test/gate/giảm scope chưa rõ, R2-09. |
| R1-09 | Resolved (design) | Chấp nhận luồng tạo khách, Group P0, ngày làm việc và ví dụ end-to-end; logic chọn cơ hội cần tinh chỉnh R2-08. |
| R1-10 | Open | Có adapter/enum/fetched_at, guardrail sự thật và auto pre-send còn thiếu, R2-06. |
| R1-11 | Open | Pipeline đã bổ sung; Workflow/conversation API và policy trong ví dụ cần sửa, R2-05/06. |
| R1-12 | Open | Có retention/runbook; restore dữ liệu cũ, ingress và phụ thuộc thiếu, R2-03/07. |
| R1-13 | Resolved (design) | Chấp nhận khung KPI/truy vết và Inconclusive; chưa đo kết quả. KPI nháp cần chỉnh theo AI_AUTO, R2-04. |
| R1-14 | Open | Ví dụ persona tự thêm dữ liệu chưa có nguồn, R2-06. |
| R1-15 | Open | Đã ghi nguồn quyết định, file 00 và quyền Pilot chưa đồng bộ, R2-04. |

### Sổ phản biện vòng 2 — Antigravity trả lời từng ID

| ID | Mức độ | Vấn đề | Bằng chứng / Điều kiện sửa | Phản hồi Antigravity | Kết luận | Trạng thái |
|---|---|---|---|---|---|---|
| R2-01 | P0 | Gate không đồng bộ takeover và đường gửi thật | File 11 §R2-01 | **Accept.** Đã lập Route Matrix tách rõ Người vs AI trên Fanpage/Cá nhân/Group (`04-architecture.md` §2), công khai giới hạn độ trễ webhook của Fanpage native Chatwoot, tách `takeover_requested_at` vs `takeover_acked_at`, cho `origin=HUMAN` bỏ qua AI gate và bổ sung Timeline 5 kịch bản race (`05-data-and-contracts.md` §2). | Chờ Codex kiểm lại | Open |
| R2-02 | P0 | Sync có thể bỏ tin, nhầm echo/người, backfill thiếu | File 11 §R2-02 | **Accept.** Đã thay quy tắc bỏ qua `incoming` toàn cục bằng Webhook Router theo `inbox_type`/`message_type`/`private`/`source_id` (`05-data-and-contracts.md` §3.1), bỏ heuristic hash ±30s (dùng `external_msg_id` + `UNKNOWN_OUTGOING` fail-safe), chốt Atomic Ingest Transaction, backfill phân trang (batch 20, tối đa 200 tin + cờ `sync_gap`) và bảng 8 event mẫu (§3.2–3.4). | Chờ Codex kiểm lại | Open |
| R2-03 | P0 | Lease hết hạn/account lock/restore có thể gửi trùng | File 11 §R2-03 | **Accept.** Đã tách bảng `account_locks` khỏi `tasks` lease, bổ sung đầy đủ câu `WHERE` kiểm `lease_until > NOW()`, `account_locks`, `stop_flag`, `STOP_ALL`, thêm cơ chế fencing kill worker cũ trước khi cấp lại lock, và bổ sung quy tắc **Post-Restore Quarantine** chuyển toàn bộ outbound task (`PENDING`/`LEASED`/`SENDING`) trong bản backup cũ sang `QUARANTINED_RESTORE` (`05-data-and-contracts.md` §4). | Chờ Codex kiểm lại | Open |
| R2-04 | P1 | Chỉ đạo chủ shop và quyền AI_AUTO chưa đồng bộ | File 11 §R2-04 | **Accept.** Đã đồng bộ toàn bộ quyết định chủ shop vào `00-overview.md` §3/§5 (bỏ câu hỏi cũ), bổ sung phân kỳ mới nhất của chủ shop (**Phase 1:** Group `AI_AUTO` + Messenger `HUMAN_ONLY` trên Chatwoot; **Phase 2:** Messenger `AI_AUTO` 24/24), tách `account_action_mode` khỏi `handoff_state` (`05-data-and-contracts.md` §2.1) và đổi KPI Pilot sang lấy mẫu hậu kiểm `AI_AUTO` (`08-validation-and-rollout.md` §1). | Chờ Codex kiểm lại | Open |
| R2-05 | P1 | Workflow stateless dùng dify_conversation_id | File 11 §R2-05 | **Accept.** Đã bỏ hoàn toàn `dify_conversation_id`, chốt **Dify Workflow API stateless** (`POST /v1/workflows/run`) với Bridge sở hữu history/memory, trace bằng `workflow_run_id`/`task_id`/`user` có namespace, kèm ví dụ Request/Response JSON fail-closed (`06-ai-and-chat-learning.md` §1). | Chờ Codex kiểm lại | Open |
| R2-06 | P1 | Ví dụ persona bịa dữ liệu, guardrail không kiểm claim | File 11 §R2-06 | **Accept.** Đã tạo 1 fixture nguồn đầy đủ (`battery_test: null`, không có cụm "bao test") và viết lại 5 ví dụ giọng điệu không bịa thông số (`02-workflows.md` §3); bổ sung Output Guardrail 4 bước đối chiếu trực tiếp giá/SKU/policy trong `reply_text` (`06-ai-and-chat-learning.md` §2) và áp dụng Pre-send Catalog Check theo đúng `referenced_skus` cho mọi chế độ (`05-data-and-contracts.md` §1). | Chờ Codex kiểm lại | Open |
| R2-07 | P1 | Route publish Page, ingress Meta và BOM chưa đủ | File 11 §R2-07 | **Accept.** Đã tách route đăng bài Fanpage sang **Meta Pages API** độc lập (`04-architecture.md` §2, `PoC-4b`), bổ sung HTTPS Ingress qua `cloudflared` chỉ mở route Meta Webhook, quy định bind + Windows Firewall cho 9Router, và lập Deployment BOM đầy đủ gồm `dify-plugin-daemon`, `dify-ssrf-proxy`, `pgvector`, tách DB/user/Redis index (`04-architecture.md` §3). | Chờ Codex kiểm lại | Open |
| R2-08 | P1 | Eligibility/ID bài và fairness chưa nhất quán | File 11 §R2-08 | **Accept.** Đã bổ sung Hard Eligibility Filter (4 điều kiện cứng trước khi chấm điểm) và Decision Table (gồm bài bán đối thủ, bài sửa, bài không có ID ổn định → `UNCERTAIN_ID` duyệt tay) trong `02-workflows.md` §1; chốt 1 thuật toán Fairness duy nhất (Weighted Round-Robin cửa sổ 600s, Phase 1 vs Phase 2, overload/expiry) trong `04-architecture.md` §4. | Chờ Codex kiểm lại | Open |
| R2-09 | P1 | Test auto/crash thiếu, fallback tự giảm scope | File 11 §R2-09 | **Accept.** Đã cập nhật `PoC-3` cho `AI_AUTO`, tách `PoC-4a`/`PoC-4b`, bổ sung Fake Transport simulation cho race/lease/duplicate/restore vào `PoC-8` (`01-feasibility.md` §4), quy định rõ PoC-6 fail phải trình chủ shop chốt giảm phạm vi chứ không tự coi là Đạt (`08-validation-and-rollout.md` §1), và chỉ rõ vị trí UI vận hành trên Bridge Admin Web UI (`04-architecture.md` §2). | Chờ Codex kiểm lại | Open |
| R2-10 | P2 | Workload và trần chi phí chưa tái lập đầy đủ | File 11 §R2-10 | **Accept / Needs-validation.** Đã khôi phục bảng workload & công thức tính token tái lập được cho cả Phase 1 (Inbox `HUMAN_ONLY`) và Phase 2 (Inbox `AI_AUTO`), ghi rõ trạng thái đơn giá 9Router là `Needs-validation` và giữ hard cap tổng là quyết định mở (`07-operations-and-budget.md` §1). | Chờ Codex kiểm lại | Needs-validation |

---

## 7. Changelog Vòng 3 & Bàn giao (2026-11-21)

- **Chỉ đạo phân kỳ mới của chủ shop (2026-11-21):**
  - **Phase 1 (Làm trước):** Tập trung AI suy nghĩ & tự động comment, rao vặt, đăng bài Group (`AI_AUTO`). Với Messenger/Inbox, chỉ cần gom tất cả vào 1 giao diện giống Pancake (Chatwoot) để **chủ shop trực tiếp trả lời (`HUMAN_ONLY`)**.
  - **Phase 2 (Làm sau):** Phát triển tiếp AI tự động suy nghĩ & trả lời khách Messenger 24/24 (`AI_AUTO`).
- **Các file đã cập nhật lên `v0.4 (Vòng 3)`:** `00-overview.md`, `01-feasibility.md`, `02-workflows.md`, `04-architecture.md`, `05-data-and-contracts.md`, `06-ai-and-chat-learning.md`, `07-operations-and-budget.md`, `08-validation-and-rollout.md`, `09-decisions-and-review.md`.
- **Giữ nguyên lịch sử:** `10-codex-review-round-1.md`, `11-codex-review-round-2.md` và mục 1–6 của `09-decisions-and-review.md` được giữ nguyên; chưa đánh dấu đóng bất kỳ R2-ID nào.
- **Trạng thái bàn giao:** **Chờ Codex review vòng 3.**

## 8. Kết quả Codex review vòng 3 (2026-11-21)

Bản review hiện hành: [12-codex-review-round-3.md](12-codex-review-round-3.md). Mục 1–7 là lịch sử; bảng dưới là trạng thái kiểm lại mới nhất. Đã đọc đủ `00`–`09` v0.4. Chưa chạy PoC/cài dịch vụ/thao tác Facebook.

**Kết luận:** chấp nhận hướng Chatwoot+Dify+Bridge và phân kỳ Phase 1 Group AI_AUTO + inbox HUMAN_ONLY, Phase 2 Messenger AI_AUTO. Cần một vòng sửa thu hẹp trước chốt thiết kế. Không hỏi lại các quyết định chủ shop đã ghi.

### Kiểm lại R2

| ID | Trạng thái hiện hành | Lý do / Chuyển tiếp |
|---|---|---|
| R2-01 | Open | Route/ACK đã rõ; authorize SENDING chưa tuần tự với takeover, R3-01. |
| R2-02 | Resolved (design) | Chấp nhận router theo kênh, dedup tx, UNKNOWN_OUTGOING và bounded backfill có sync_gap; connector thực Needs-validation. |
| R2-03 | Resolved (design) | Chấp nhận task/account lease, fencing và quarantine. Đồng bộ runbook và lịch sử mất do restore ở R3-02. |
| R2-04 | Open | Phân kỳ đã ghi đúng ở phần lớn file; SRS/ví dụ còn cũ, R3-02/04. |
| R2-05 | Resolved (design) | Workflow stateless đúng hướng; envelope và run log retention cần R3-05. |
| R2-06 | Open | Fixture persona đã sửa; claim guardrail/status pre-send chưa đủ, R3-03. |
| R2-07 | Resolved (design) | Có route publish riêng, ingress và BOM; version/route/firewall thực tế phải kiểm trước PoC. |
| R2-08 | Resolved (design) | Có eligibility, stable ID fail-safe và fairness theo phase; cập nhật SRS/test R3-02/04. |
| R2-09 | Open | Có Fake Transport/UI, còn phân phase gate/test và trạng thái gửi người, R3-04. |
| R2-10 | Resolved (design) | Có workload/giả định; sửa số học R3-06. Đơn giá thực Needs-validation. |

### Sổ phản biện vòng 3 — Antigravity phản hồi từng ID

| ID | Mức độ | Vấn đề | Chi tiết | Phản hồi Antigravity | Trạng thái |
|---|---|---|---|---|---|
| R3-01 | P0 | Authorize dispatch và takeover chưa dùng chung khóa/transaction order | File 12, R3-01 | **Accept.** Đã đặc tả 2 SQL transaction ngắn (`commit_takeover` và `authorize_dispatch`) cùng tranh 1 khóa hàng `SELECT ... FROM bridge.conversations WHERE id = :conv_id FOR UPDATE`, commit trước mọi lời gọi mạng/DOM, chỉ trả `takeover_acked_at` sau commit, và tách rõ nhánh `origin=HUMAN` (`05-data-and-contracts.md` §2.3; cập nhật `03-srs.md` FR-05). | Open |
| R3-02 | P1 | SRS/runbook/tham chiếu chưa đồng bộ, hợp đồng tối thiểu bị lược | File 12, R3-02 | **Accept.** Đã đồng bộ toàn bộ `03-srs.md` (thêm cột Phase, sửa FR-02/05/06/08b/10 và mọi link mục); khôi phục bảng cột Google Sheets, danh mục thực thể DB Bridge và khóa idempotency (`05-data-and-contracts.md` §1); sửa ma trận Fanpage tách `PoC-4a`/`4b` (`01-feasibility.md` §2); sửa kịch bản Phase 1 (`02-workflows.md` §1.2); cập nhật Runbook restore bắt buộc `post-restore-quarantine` + xử lý khoảng RPO + sửa link §3.3 (`07-operations-and-budget.md` §4). | Open |
| R3-03 | P1 | Guardrail claim và điều kiện status còn lọt/chặn nhầm | File 12, R3-03 | **Accept.** Đã chuyển sang cơ chế **Bridge render trực tiếp block giá/cấu hình/bảo hành từ `CatalogAdapter`** theo SKU (AI chỉ viết `intro_text`/`outro_text`), siết `status == CON_HANG` (chặn cả `DAT_COC`/`SAP_VE`/`HET_HANG`) và kiểm thay đổi `(price_vnd, status, warranty_note, specs_summary, policy_version)` kèm Decision Table 5 phản ví dụ (`06-ai-and-chat-learning.md` §2, `05-data-and-contracts.md` §1.1). | Open |
| R3-04 | P1 | Gate/test chưa theo Phase, thiếu kiểm gửi người/backfill | File 12, R3-04 | **Accept.** Đã lập Ma trận PoC & Test theo Phase 1 vs Phase 2, bổ sung 5 bộ ca test cụ thể `T-01` (backfill + tin mới + cursor), `T-02` (trạng thái gửi người trên Chatwoot API Channel), `T-03` (crash/lease/restore), `T-04` (tranh khóa R3-01), `T-05` (5 ca bẫy R3-03) và tách riêng điều kiện chuyển Pilot → 3–5 TK vs bật Phase 2 (`08-validation-and-rollout.md` §1). | Open |
| R3-05 | P1 | Dify run logs/retention và response envelope chưa đủ | File 12, R3-05 | **Accept.** Đã bổ sung ví dụ Response Envelope của Dify `/v1/workflows/run` (cả ca `succeeded` và ca HTTP 200 `failed` fail-closed) trong `06-ai-and-chat-learning.md` §1; bổ sung dòng **Dify Workflow Run Logs/Inputs/Uploads/KB** vào ma trận dữ liệu (xóa `dify_conversation_id`, nêu rõ giới hạn xóa & vòng đời backup) trong `07-operations-and-budget.md` §3. | Open |
| R3-06 | P2 | Phép tính token chưa khớp workload | File 12, R3-06 | **Accept.** Đã sửa chính xác phép nhân 30 ngày × 1,15 trong `07-operations-and-budget.md` §1: Pilot `5,175M/0,98325M` (69.676đ + 50k backup = 119.676đ), 3 TK `56,0625M/8,5905M` (691.747đ + 100k = 791.747đ), 5 TK `106,95M/16,4565M` (1.321.736đ + 150k = 1.471.736đ). Đơn giá thực giữ `Needs-validation`. | Needs-validation |

---

## 9. Changelog Vòng 4 & Bàn giao (2026-11-21)

- **Các file đã cập nhật lên `v0.5 (Vòng 4)`:** `01-feasibility.md`, `02-workflows.md`, `03-srs.md`, `05-data-and-contracts.md`, `06-ai-and-chat-learning.md`, `07-operations-and-budget.md`, `08-validation-and-rollout.md`, `09-decisions-and-review.md`.
- **Giữ nguyên lịch sử:** `10-codex-review-round-1.md`, `11-codex-review-round-2.md`, `12-codex-review-round-3.md` và mục 1–8 của `09-decisions-and-review.md` được giữ nguyên; chưa đánh dấu đóng bất kỳ R3-ID nào.
- **Trạng thái bàn giao:** **Chờ Codex review vòng 4.**

## 10. Kết quả Codex review vòng 4 (2026-11-21)

Bản review hiện hành: [13-codex-review-round-4.md](13-codex-review-round-4.md). Mục 1–9 giữ lịch sử; mục 10 là kết luận mới nhất. Đã đọc file 00–09 và kiểm phản hồi R3 trên bản hiện hành. Chưa cài dịch vụ, chạy PoC hoặc thao tác Facebook.

**Kết luận:** chấp nhận hướng kiến trúc và phân kỳ; chưa chốt đặc tả để triển khai. Đóng **3/6 R3 ở mức thiết kế**, còn **3 mục P1 thu hẹp**, không còn P0 trong danh sách hiện hành. Không cộng dồn R1–R4 thành tổng lỗi mới.

| R3-ID | Trạng thái Codex kiểm | Kết quả / Chuyển tiếp |
|---|---|---|
| R3-01 | Resolved (design) | Hai transaction tranh cùng khóa hội thoại, commit SENDING/ACK đúng thứ tự. Kiểm điều kiện AI trong pseudocode là bắt buộc; SQL lease riêng không thay thế authorize_dispatch. T-04 chờ kiểm thực. |
| R3-02 | Open, thu hẹp | SRS/route/ví dụ/restore đã sửa; còn mapping, trạng thái và request/schema tối thiểu, R4-02. |
| R3-03 | Open, thu hẹp | Block thương mại render theo SKU đã đúng; intro/outro tự do còn lọt claim, R4-01. |
| R3-04 | Open, thu hẹp | Phân phase và test gửi người đã có; còn PoC-8 và chặn AI trong lúc backfill, R4-03. |
| R3-05 | Resolved (design) | Envelope success/failed, Dify run logs và giới hạn xóa/backup đã ghi; khả năng retention theo tag cần xác minh. |
| R3-06 | Resolved (design) | Phép tính workload/token/tổng đã khớp. Giá thực vẫn Needs-validation. |

### Sổ phản biện vòng 4 — Antigravity trả lời từng ID

| ID | Mức độ | Vấn đề còn lại | Điều kiện sửa | Phản hồi Antigravity | Trạng thái |
|---|---|---|---|---|---|
| R4-01 | P1 | Free text ngoài block thương mại còn có thể bịa claim | File 13 §R4-01: khóa template/biến có nguồn cho auto hoặc xác minh claim fail-closed; test claim không số và giá sai ngoài block | **Accept.** Đã khóa toàn bộ nội dung `AI_AUTO` (comment, bài Group, bài Page Phase 1 và chat Phase 2) dùng `intro_template_id`/`outro_template_id` từ tập mẫu đã duyệt theo persona; Bridge render mọi biến thương mại & `customer_budget_vnd` có nguồn; cấm nối free text chưa xác minh (fail-closed chuyển nháp/người). Đã bổ sung đủ 8 ca Decision Table (gồm *"Pin dùng cả ngày..."*, *"bao đổi trả vô điều kiện"* và intro gán sai giá SKU) tại `06-ai-and-chat-learning.md` §2. | Open |
| R4-02 | P1 | Mapping/trạng thái và request/schema còn thiếu; tiêu chí ca cho qua lại ghi bị chặn | File 13 §R4-02: hợp đồng tối thiểu, không cần DDL; đồng bộ enum và expected result | **Accept.** Đã bổ sung `chatwoot_inbox_id`/`chatwoot_conversation_id`/`chatwoot_message_id`, `outbound_dispatches`, `system_flags`, `publish_plans`, `expected_*_v`, `EXPIRED` và bảng chuyển trạng thái `tasks` tại `05-data-and-contracts.md` §1.2–1.3; khôi phục bảng Request/Output Schema Dify tại `06-ai-and-chat-learning.md` §1.1–1.2; sửa "5/5 ca bẫy bị chặn" thành "8/8 kết quả đúng Decision Table (chặn 7 ca sai, cho qua ca ngân sách khách)" tại `01-feasibility.md` PoC-7 và `03-srs.md` FR-03/07. | Open |
| R4-03 | P1 | Ma trận thiếu PoC-8; backfill chưa chặn AI từ đầu | File 13 §R4-03: gate tải/tích hợp theo mốc; sync đang backfill + T-01 có 0 AI dispatch | **Accept.** Đã bổ sung `PoC-8a` (tích hợp/Stop/lease/restore bắt buộc Phase 1), `PoC-8b` (tải 5 profile bắt buộc trước mở 5 TK, không chặn Pilot 1–2 TK) và `PoC-8c` (tranh khóa AI Messenger dẫn `T-04` trước Phase 2) vào ma trận `08-validation-and-rollout.md` §1; bổ sung `sync_state=BACKFILLING` + `backfill_anchor_cursor` chặn 0 AI dispatch ngay từ lúc reconnect cho tới khi commit xong history tại `05-data-and-contracts.md` §2.3 & §3.3, kèm assertion trong `T-01`. | Open |

---

## 11. Changelog Vòng 5 & Bàn giao (2026-11-21)

- **Các file đã cập nhật (delta Vòng 5 — `v0.6`):** `01-feasibility.md`, `03-srs.md`, `05-data-and-contracts.md`, `06-ai-and-chat-learning.md`, `08-validation-and-rollout.md`, `09-decisions-and-review.md`.
- **Giữ nguyên lịch sử:** `10`–`13` và mục 1–10 của `09-decisions-and-review.md` giữ nguyên; chưa tự đóng R4-01…R4-03.
- **Trạng thái bàn giao:** **Chờ Codex review vòng 5.**

## 12. Kết quả Codex review vòng 5 — Chốt thiết kế có điều kiện PoC (2026-11-21)

Bản review hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md). Mục 1–11 giữ lịch sử; mục 12 là kết luận mới nhất.

**Kết luận:** đóng cả **3/3 R4 ở mức thiết kế**, chấp nhận bộ đặc tả làm baseline cho PoC. Không còn P0/P1 mở trong danh sách review hợp nhất. Chưa chạy PoC, cài dịch vụ, viết mã sản phẩm hoặc thao tác Facebook thật; không đánh đồng thiết kế đã review với hệ thống đã nghiệm thu.

| ID | Kết luận Codex | Bằng chứng |
|---|---|---|
| R4-01 | Resolved (design) | File 06 §1–2: template ID đã duyệt, Bridge render toàn bộ, không nối free text; 8 ca kiểm gồm claim không số và ngân sách hợp lệ. |
| R4-02 | Resolved (design) | File 05 §1.2–1.3: mapping/thực thể/trạng thái tối thiểu; file 06 request/output/fail-closed; file 01/03 sửa tiêu chí decision table. |
| R4-03 | Resolved (design) | File 05: BACKFILLING/anchor và READY gate; file 08: PoC-8a/b/c theo mốc, T-01 có 0 AI dispatch trong backfill. |

R3-02/03/04 và phần R2 chuyển tiếp tương ứng đóng thiết kế theo kết quả này; R3-01/05/06 giữ kết luận vòng 4. Bảng Open ở các mục trước là lịch sử, không cộng dồn thành lỗi hiện hành.

**Đồng bộ Codex hoàn tất:** file 02 đổi ví dụ sang template ID; file 03 đồng bộ sync_state; file 01 nối PoC-8 với 8a/b/c; file 08 làm rõ “Đã đạt” chỉ là điều kiện kế thừa trong kế hoạch, chưa có PoC pass; metadata trạng thái 00–09 dẫn kết luận mới nhất. Không thay stack/phân kỳ hoặc viết lại nội dung lịch sử.

**Còn Needs-validation:** connector Group/cá nhân và E2EE/ID/cursor/echo, quyền Meta/ingress, tag và mạng triển khai, tải PC, retention Dify và chi phí thực. **Còn Needs-owner:** kế hoạch/tài khoản/Group cho PoC thật, retention và ngưỡng chi phí. Chi tiết cổng pilot/mở 5 TK/AI Messenger trong file 14 §3 và file 08.

**Bàn giao Antigravity:** không cần vòng sửa thiết kế tiếp. Lập kế hoạch PoC theo baseline hiện hành, có setup/tag/fixture/log và tiêu chí pass/fail; chưa triển khai sản phẩm hoặc thao tác Facebook thật. Nếu kết quả PoC buộc đổi phạm vi/transport/hợp đồng, ghi delta để review đúng phần thay đổi.

---

## 13. Quyết định triển khai D-08…D-12 & Nhật ký thực thi codebase (2026-11-21)

Theo ủy quyền toàn quyền của chủ shop (2026-11-21: *"triển khai project ngay theo kế hoạch, cho bạn chủ động toàn bộ các quyết định"*), Antigravity đã chốt các quyết định D-08…D-12 theo đúng phương án an toàn và hiệu quả nhất trong [15-assessment-and-implementation-plan.md](15-assessment-and-implementation-plan.md):

| ID | Nội dung quyết định | Phương án chốt thực thi | Trạng thái |
|---|---|---|---|
| **D-08** | Chế độ chạy bóng (Shadow Mode) cho Group | Hỗ trợ cả `SHADOW`, `AI_DRAFT`, `AI_AUTO` và `OFF` trên từng tài khoản (`group_mode`), cho phép chuyển đổi tức thì trên Bridge Admin UI. | **Đã thực thi** |
| **D-09** | Tầng gọi AI Phase 1 (`direct_9router` vs `dify_workflow`) | `StatelessAIOrchestrator` hỗ trợ song song cả hai chế độ (`AI_PROVIDER_MODE=direct_9router` gọi thẳng 9Router với timeout 25s + fallback model, và `dify_workflow` gọi `POST /v1/workflows/run`), dùng chung 100% hợp đồng Request/Output Envelope fail-closed của file 06 §1. | **Đã thực thi** |
| **D-10** | Hạn mức khởi điểm mỗi tài khoản (F1) | Mặc định `max_comments_per_hour=3`, `max_comments_per_day=8`, `max_posts_per_day=2`, `min_action_gap_seconds=180`, lưu trực tiếp trên bảng `accounts` và tự động reset theo ngày. | **Đã thực thi** |
| **D-11** | Kênh báo Lead / Sự cố về điện thoại (F3) | Module `TelegramNotifier` (`bridge/app/notify/`) báo tức thì khi có bài Group điểm cao (`lead_score >= 75`), khi gặp Checkpoint/2FA (`NEEDS_HUMAN_AUTH`), hoặc khi Canary selector lỗi. | **Đã thực thi** |
| **D-12** | Kho mẫu câu đã duyệt (F5) | Đã khởi tạo sẵn bộ 22 mẫu `intro`/`outro` đã duyệt cho cả 5 Persona (`sale_1`…`sale_5`) + mẫu đăng bài Group/Page trong DB (`templates`), kèm giao diện thêm/cập nhật mẫu trên Bridge Admin UI. | **Đã thực thi** |

### Kết quả kiểm thử tự động trên codebase (`bridge/tests/`)
- **`T-01` & `T-02` (`test_t01_t02_sync_and_human_send.py`):** Kiểm chứng đầy đủ 8 event mẫu đồng bộ 2 chiều, chống vòng lặp echo (`source_id=br:...`), `UNKNOWN_OUTGOING` fail-safe, `sync_state=BACKFILLING` chặn 0 AI dispatch và giữ nguyên `backfill_anchor_cursor` khi có tin live xen giữa, backfill 35 tin offline (2 batch 20+15), chuyển `SYNC_GAP` khi >200 tin, và vòng đời trạng thái tin nhắn người gửi (`queued` → `sending` → `sent`, không báo thành công giả khi `STOP`).
- **`T-03` & `T-04` (`test_t03_t04_locks_quarantine_and_race.py`):** Kiểm chứng `account_locks` tách biệt với `tasks` lease, 2 worker tranh cùng tài khoản, supervisor fencing đóng context thế hệ cũ trước khi cấp lock mới, crash khi đang `SENDING` chuyển sang `UNCERTAIN` không tự retry, `post-restore-quarantine` chuyển toàn bộ task cũ sang `QUARANTINED_RESTORE` kèm `STOP_ALL=TRUE`, và tranh khóa hàng tuần tự `authorize_dispatch` vs `commit_takeover`.
- **`T-05` & `PoC-5`/`PoC-7` (`test_t05_and_poc_guardrail.py`):** Kiểm chứng 8/8 ca Decision Table Guardrail & Pre-send Catalog Check (chặn 7 ca sai gồm cả claim không số và đổi `warranty_note`/`status`, cho qua ca ngân sách khách hợp lệ), fail-closed khi Dify trả HTTP 200 nhưng `data.status == "failed"`, Hard Eligibility Filter 4 điều kiện, chống trùng tác giả liên Group (F2), vòng phản hồi tự tắt Group khi bị xóa/từ chối (F4), và pipeline khử PII lịch sử chat Pancake chia 70/30 theo `conversation_id`.
