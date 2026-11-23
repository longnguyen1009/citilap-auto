# Phân tích & Đề xuất Giải pháp Công nghệ và Ý tưởng Tính năng Mới cho Hệ thống CitiLap AUTO Sale

> **Ngày lập:** 2026-11-23  
> **Trạng thái thực tế (đã đối chiếu mã nguồn & test offline):** Đã triển khai 8 phân hệ + `AISalesDirector` tại `bridge/app/autosale/` và `/ai-hub` ở mức **verified offline (SQLite + 8 test PostgreSQL opt-in cho concurrency/migration/attribution)**; **chưa kiểm chứng vận hành live** với Facebook/Playwright, 9Router, Chatwoot, Telegram thật. Xem bảng Ma trận Xác minh ở cuối tài liệu để biết chính xác phạm vi đã kiểm và giới hạn.
> **Nguyên tắc an toàn bắt buộc:** 3 cấp quyền `ADVISORY` / `SEMI_AUTO` / `FULL_AUTO`, automation nền mặc định **OFF (opt-in)**, luôn giữ chốt `STOP_ALL`, `HUMAN_ACTIVE`, Truth Guardrail theo `CatalogAdapter`, và không tự replay tác vụ `UNCERTAIN`.

---

## 1. Đánh giá điểm mạnh & khoảng trống của hệ thống hiện tại

### Điểm mạnh đã xây dựng rất vững
1. **Kiến trúc an toàn tài khoản & chống gửi trùng:** Có `AccountLock` + fencing generation, `idempotency_key`, trạng thái `UNCERTAIN` bắt buộc đối soát, giãn cách thao tác (`min_action_gap_seconds`), giới hạn giờ/ngày (`F1`), chống spam trùng khách (`F2`), và chốt tự tắt Group khi bị xóa/từ chối (`F4`).
2. **Truth Guardrail chống AI bịa giá / bịa thông số:** Mọi bình luận & tin nhắn đều bắt buộc đối chiếu trực tiếp Google Sheets/CSV kho máy (`CON_HANG`) và kho mẫu câu đã duyệt (`F5`).
3. **Đa Sale song song & Hộp chat chung Chatwoot:** Hỗ trợ mở rộng nhiều nick Facebook cá nhân cô lập bằng Playwright, phân tách rạch ròi quyền AI / Sale (`HandoffState`) để AI không bao giờ nói xen khi Sale đã tiếp quản.

### 5 khoảng trống lớn nhất của hệ thống AUTO Sale hiện nay (cơ hội tạo đột phá doanh thu)
1. **Thiếu vòng đời bám đuổi khách (Follow-up Drip Automation):** Thực tế bán laptop, 70% khách không chốt ngay ở tin nhắn đầu tiên — họ hay "để anh/em suy nghĩ thêm", "để cuối tuần qua xem". Hiện hệ thống chưa có cơ chế tự nhắc lịch chăm sóc sau 24h / 72h hoặc báo lại khi có máy mới đúng tầm giá họ từng hỏi!
2. **Chưa có tính năng "Khớp ngược kho máy mới về" (Reverse Demand Matching):** Khi shop nhập lô máy mới lên Google Sheets (ví dụ mới về Dell XPS 9310 giá 13.5tr), hệ thống đang không biết có **bao nhiêu khách đã từng hỏi mua tầm 13–14tr trong 14 ngày qua** mà lúc đó shop hết máy!
3. **Bình luận Group chỉ mới là chữ (Text-only) — thiếu Ảnh thực tế / Spec Card tự động:** Trên Facebook Group mua bán laptop, một bình luận có **ảnh thật máy + bảng tóm tắt cấu hình & giá rõ nét (Watermark CitiLap)** có tỷ lệ khách inbox cao gấp 2.5–3x so với bình luận chỉ toàn chữ.
4. **Chưa có AI Copilot hỗ trợ Sale chốt đơn trực tiếp (Objection Handling & Trade-in Estimator):** Khi Sale tiếp quản khách (`HUMAN_ACTIVE`), Sale vẫn phải tự tính giá thu cũ đổi mới (Trade-in), tự so sánh 2 mã máy (ví dụ: ThinkPad T14 Gen 2 vs Dell Latitude 7420), hoặc tự tính trả góp 0% qua thẻ / CCCD.
5. **Chưa có cảnh báo giá thị trường & phân tích nhu cầu nóng (Market Demand Intelligence):** Hệ thống quét hàng nghìn bài viết Group mỗi tuần nhưng chưa tổng hợp thành báo cáo: *"Tuần này khách hỏi nhiều nhất tầm giá nào? Dòng máy nào shop đang thiếu hàng (Missed Demand)?"*

---

## 2. Top 8 Ý tưởng Tính năng Mới & Giải pháp Công nghệ đột phá cho AUTO Sale

Dưới đây là 8 giải pháp được sắp xếp theo **Tác động Doanh thu (ROI) × Tính khả thi triển khai ngay trên stack hiện tại** (FastAPI + Python + Playwright + 9Router + PostgreSQL/SQLite + Chatwoot):

---

### Ý tưởng 1: Reverse Demand Matching — "Máy mới về kho → Tự tìm khách cũ từng hỏi" (ROI cực cao)
* **Bài toán thực tế:** Thứ 2 có 8 khách trên Group/Inbox hỏi *"Tìm ThinkPad tầm 10–12tr"*, nhưng hôm đó kho hết máy ngon. Thứ 4 kho vừa nhập 3 chiếc ThinkPad T14 Gen 2 giá 11.5tr lên Google Sheets. Bình thường Sale quên sạch 8 khách hôm thứ 2.
* **Giải pháp công nghệ:**
  * Lưu nhu cầu chuẩn hóa (`budget_min`, `budget_max`, `preferred_brands`, `use_case`) từ `DiscoveredPost` và `Conversation` (hiện DB đã có cột `customer_budget_vnd`!).
  * Khi `CatalogAdapter.prepare_snapshot()` phát hiện **SKU mới xuất hiện** hoặc **SKU đổi trạng thái sang `CON_HANG`** hoặc **giảm giá**:
    * Chạy bộ khớp ngược (Reverse Matcher) trong 14–30 ngày gần nhất.
    * Tạo danh sách **"Khách cũ khớp máy mới về"** + soạn sẵn tin nhắn/bình luận gợi ý (chế độ duyệt tay `AI_DRAFT` để tránh spam) và bắn 1 tin Telegram cho chủ shop: *"Kho vừa về 2 máy ThinkPad T14 (11.5tr) — có 6 khách tuần trước hỏi đúng tầm giá này!"*
* **Chi phí thêm:** **0 VND** (chạy hoàn toàn bằng Python + SQL trên DB hiện có).

---

### Ý tưởng 2: Auto Spec-Card Image Generator — Tự tạo Ảnh Thẻ Thông Số + Ảnh Thật Máy khi bình luận/đăng bài
* **Bài toán thực tế:** Đăng bài Group hay comment có hình ảnh đẹp, rõ giá, có đóng dấu logo CitiLap + cam kết bảo hành giúp tăng độ tin cậy và tỷ lệ click inbox vượt trội, đồng thời **tránh bị Facebook đánh dấu trùng lặp ảnh (duplicate image hash)** khi 5 nick cùng đăng bán các máy trong kho.
* **Giải pháp công nghệ:**
  * Dùng thư viện Python **Pillow (`PIL`)** (nhẹ, chạy cục bộ, 0 chi phí API) tự động ghép:
    * Ảnh thật máy từ `MediaCacheManager` (đã có sẵn SSRF guard!)
    * Khung thông số hiện đại: Tên máy, CPU/RAM/SSD/Màn hình, Tình trạng pin, **Giá bán thật từ Google Sheets**, tem `CitiLap · Bao test 7 ngày · BH 6 tháng`.
    * Tự động biến thiên nhẹ layout/viền/EXIF theo từng nick Sale (`sale_1`..`sale_5`) để mỗi ảnh xuất ra có hash duy nhất.
* **Chi phí thêm:** **0 VND** (Pillow chạy offline dưới 150ms/ảnh).

---

### Ý tưởng 3: Smart Follow-up Cadence — Nhắc lịch & Chăm sóc Khách chưa chốt tự động
* **Bài toán thực tế:** Khách hỏi máy, Sale báo giá xong khách im lặng (seen không rep). Nếu 24h sau Sale hỏi nhẹ 1 câu có giá trị (ví dụ: *"Anh ơi mã Dell 7420 hôm qua bên em còn 1 cây pin 92%, anh cần em quay video test máy gửi anh xem trước không ạ?"*), tỷ lệ hồi sinh đơn đạt 15–25%.
* **Giải pháp công nghệ:**
  * Bổ sung bảng `followup_schedules` gắn với `Conversation` (chỉ áp dụng khi `lead_outcome` chưa là `WON`/`LOST`).
  * Quy tắc an toàn: Tối đa **2 lần nhắc** (sau 24h và sau 72h), tự động **HỦY ngay lập tức** nếu khách nhắn lại hoặc Sale đổi trạng thái đơn.
  * Mặc định đẩy bản nháp vào Chatwoot Private Note hoặc hàng đợi duyệt (`AI_DRAFT`), không tự spam khi khách đã từ chối.
* **Chi phí thêm:** **0 VND** (chạy ngay trong `BackgroundWorkerManager`).

---

### Ý tưởng 4: AI Market Demand & Missed-Inventory Radar — Báo cáo "Khách cần gì mà kho mình đang thiếu?"
* **Bài toán thực tế:** Chủ shop nhập hàng theo cảm tính rất dễ ôm hàng chậm quay vòng. Trong khi đó CitiLap Auto đang đọc hàng trăm nhu cầu mua thật mỗi tuần từ các Group!
* **Giải pháp công nghệ:**
  * Tổng hợp dữ liệu `DiscoveredPost` (có `intent == BUY_LAPTOP`) theo tuần:
    * **Phân khúc giá nóng nhất:** VD: `8–10tr (34%)`, `10–13tr (41%)`, `15–20tr Gaming (18%)`.
    * **Từ khóa / Dòng máy được hỏi nhiều nhất:** ThinkPad, Dell XPS, Legion, MacBook M1, học Kế toán, chạy AutoCAD...
    * **Cảnh báo "Thiếu hàng bán" (Missed Demand):** Liệt kê các bài khách có điểm AI ≥ 80 nhưng kho không có SKU nào phù hợp ngân sách/nhu cầu → Gợi ý trực tiếp cho chủ shop **nên nhập dòng máy nào tuần tới**!
* **Chi phí thêm:** **0 VND** (Analytics dashboard ngay trên Web UI).

---

### Ý tưởng 5: Sale Copilot Tools trong Hộp Chat — So sánh 2 máy, Tính Trả góp & Định giá Thu cũ Đổi mới
* **Bài toán thực tế:** Khách thường hỏi 3 câu cực tốn thời gian của Sale:
  1. *"Con ThinkPad T14 Gen 2 với Dell Latitude 7420 con nào hơn em?"*
  2. *"Trả góp con này 6 tháng / 9 tháng mỗi tháng đóng bao nhiêu?"*
  3. *"Anh có con Dell Inspiron 3501 cũ muốn lên đời thì bù thêm bao nhiêu?"*
* **Giải pháp công nghệ:**
  * Thêm 3 **Quick Command / Copilot Button** (chạy qua Chatwoot Private Note hoặc modal Inbox):
    * `/compare SKU1 SKU2`: Lấy thông số thật từ Google Sheets → sinh bảng so sánh ưu/nhược điểm khách quan trong 2 giây.
    * `/installment SKU`: Tính sẵn bảng trả góp theo công thức cố định của shop (trả trước 20%/30%, kỳ hạn 3/6/9/12 tháng) — **tính bằng code Python chuẩn xác 100%, không để AI tự nhân chia sai số!**
    * `/tradein`: Quy trình hỏi 4 câu chuẩn (Model, Cấu hình, Ngoại hình/Pin, Lỗi) → xuất khung khoảng giá thu dự kiến cho Sale duyệt.
* **Chi phí thêm:** Rất thấp (~10.000–30.000 VND/tháng tiền token cho `/compare`).

---

### Ý tưởng 6: Semantic Vector Memory (pgvector) — Học & Tra cứu Kinh nghiệm Chốt đơn từ Lịch sử Pancake
* **Bài toán thực tế:** Hạ tầng Docker của CitiLap đã cài sẵn **PostgreSQL 16 + `pgvector`**! Hiện pipeline ẩn danh Pancake mới dừng ở ẩn danh PII và chia tập 70/30, chưa tận dụng `pgvector` để tìm các tình huống xử lý phản đối (objection handling) xuất sắc nhất của chủ shop.
* **Giải pháp công nghệ:**
  * Đưa tập Train Pancake đã ẩn danh & được chủ shop duyệt vào bảng `kb_examples` có cột `embedding vector(768/1536)`.
  * Khi khách phản đối (*"Sao bên kia bán rẻ hơn 500k?"*, *"Máy cũ pin có chai không?"*, *"Ở tỉnh mua có được kiểm hàng không?"*), hệ thống truy xuất **Top 3 câu trả lời chốt đơn thật** của chủ shop bằng cosine similarity làm few-shot context cho AI (nhưng giá & tồn kho vẫn khóa cứng theo Google Sheets).
* **Chi phí thêm:** ~20.000–50.000 VND/tháng cho Embedding API (hoặc 0 VND nếu chạy local embedding model nhẹ như `bge-m3` / `multilingual-e5-small`).

---

### Ý tưởng 7: Active Hours Schedule & Human-like Rhythm — Lịch giờ làm tự nhiên cho 5 nick Sale
* **Bài toán thực tế:** Hiện 5 nick Sale có cùng giãn cách cố định (`min_action_gap_seconds`) và chạy bất kể ngày đêm nếu Worker đang bật. Một nick Facebook bình luận lúc 2h30 sáng liên tục dễ gây bất thường và cũng không phải giờ khách online mua hàng.
* **Giải pháp công nghệ:**
  * Cấu hình **Khung giờ làm việc riêng từng nick Sale** (VD: Sale 1 ca sáng 08:00–12:00 & 13:30–18:00; Sale 4 chuyên gaming trực tối 19:00–23:00).
  * Tự động nghỉ giữa phiên (micro-break ngẫu nhiên) và **Smart Priority Window**: ưu tiên quét nhanh hơn vào các khung giờ vàng trên Facebook Group (11:30–13:30 và 20:00–22:30).
* **Chi phí thêm:** **0 VND**.

---

### Ý tưởng 8: Mini-CRM & Attribution Link (Mã tư vấn theo nguồn) — Đo nguồn khách theo bằng chứng mã
* **Bài toán thực tế:** Khách thấy bình luận trên Group, lưu SĐT hoặc chạy thẳng qua cửa hàng mua, hoặc gọi điện — khiến tỷ lệ quy đổi (Attribution) trên hệ thống bị thiếu (`unattributed_direct_leads`), khó đánh giá hiệu quả thật của từng Group & từng nick Sale.
* **Giải pháp công nghệ:**
  * Gắn **Mã ưu đãi ngắn theo nguồn** (VD: `SV-T11` map tới `group_id` + `account_id`) và lưu bằng chứng idempotent theo tin nhắn khách thật (`attribution_mentions`) và đơn chốt duy nhất (`attribution_won_orders`). Báo cáo tách rõ số đơn có mã và chưa gán mã (không tuyên bố đo 100% đơn thực tế hay ROI doanh thu tiền).
  * Bổ sung bảng **Chỉ số chuyển đổi theo Group**: theo dõi bài quét, khách nét, bình luận/phản hồi và đơn `WON` gắn mã/nguồn để gợi ý tạm dừng các Group nhiều spam.
* **Chi phí thêm:** **0 VND**.

---

## 3. Lộ trình tích hợp đề xuất (3 Giai đoạn, giữ ngân sách < 2 triệu/tháng)

| Giai đoạn | Tính năng ưu tiên | Thời gian ước tính | Chi phí vận hành thêm | Giá trị mang lại ngay |
|---|---|---|---|---|
| **Pha A (Làm ngay — Quick Wins)** | 1. **Active Hours Schedule** (Lịch giờ làm 5 Sale)<br>2. **Market Demand & Missed-Inventory Radar**<br>3. **Reverse Demand Matching** (Máy mới về khớp khách cũ) | 3–5 ngày | **0 VND** | Không bỏ sót khách cũ khi hàng về; nhập hàng đúng nhu cầu thị trường; lịch chạy an toàn tự nhiên. |
| **Pha B (Tăng mạnh tỷ lệ Inbox & Chốt đơn)** | 4. **Auto Spec-Card Image Generator** (Pillow)<br>5. **Sale Copilot** (`/compare`, `/installment`)<br>6. **Smart Follow-up Cadence** (Nhắc khách sau 24h/72h) | 5–7 ngày | **~30k VND/tháng** | Tăng 2–3x tỷ lệ khách rep bình luận; giảm 50% thời gian Sale gõ bảng so sánh/trả góp; cứu đơn khách im lặng. |
| **Pha C (Tối ưu sâu bằng dữ liệu riêng)** | 7. **pgvector Pancake Semantic Memory**<br>8. **Attribution Code + Group ROI Pruning** | 5–7 ngày | **~50k VND/tháng** | AI trả lời đúng "chất" chủ shop CitiLap; đo chính xác ROI từng Group & từng Sale. |

---

## 4. Các quyết định cần Chủ shop chốt trước khi triển khai Pha A–C

1. **Chính sách trả góp & bảo hành chuẩn** (lãi suất/phí chuyển đổi 0%, kỳ hạn 3/6/9/12 tháng, điều kiện bao test) để đưa vào công cụ `/installment` và mẫu Spec-Card.
2. **Logo CitiLap PNG nền trong suốt** + màu thương hiệu để tích hợp vào Auto Spec-Card Image Generator.
3. **Khung giờ trực mong muốn** cho từng nick Sale (`sale_1`..`sale_5`) và có muốn bật ưu tiên giờ vàng (11:30–13:30, 20:00–22:30) hay không.
4. **Thứ tự ưu tiên:** Bạn muốn mình triển khai trước tính năng nào trong **Pha A** (Reverse Demand Matching / Market Demand Radar / Active Hours) hay **Pha B** (Auto Spec-Card / Follow-up)?


---

## 4. Ma trận Xác minh Thực tế (Cập nhật R5 — 2026-11-23)

> **Lưu ý trung thực:** Các con số tăng trưởng/ROI dự kiến ở Mục 1–3 chỉ là giả thuyết kinh doanh ban đầu, **chưa có số liệu đo lường live thực tế**. Trạng thái kỹ thuật hiện tại của từng phân hệ như sau:

| # | Phân hệ | Đã triển khai & kiểm chứng Offline | Chưa kiểm chứng Live | Giới hạn & Ghi chú vận hành |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **Reverse Demand Matching** (`reverse_matching.py`, `ai_director.py`) | Có — lọc `CON_HANG`, loại `WON`/`LOST`/`HUMAN_ACTIVE`/synthetic, reload DB tươi, chống tạo nháp trùng, copy thương mại lấy từ catalog. | Chưa chạy trên dữ liệu Group/Inbox production thật. | Nguồn `DiscoveredPost` chỉ tạo nháp (`AI_DRAFT`/`SYNC_GAP`), không auto-send nếu chưa có Messenger thread thật. |
| 2 | **Auto Spec-Card PNG** (`spec_card.py`, `routes_autosale.py`) | Có — Pillow 1080×720, chặn `CATALOG_STALE` (`503`), non-`CON_HANG` (`409`), path-traversal, không bịa pin/promo ngoài DB active. | Chưa đo tỷ lệ tương tác thực tế khi đăng lên Facebook Group. | Chỉ tạo ảnh cục bộ; cần ảnh/font hệ thống hợp lệ trên máy chạy thật. |
| 3 | **Smart Follow-up Cadence** (`followups.py`, `sync.py`, `worker.py`) | Có — cadence 24h/72h, hủy tự động khi khách nhắn lại (Chatwoot & Messenger) hoặc chốt/đóng, khóa `Conversation` trước claim, `QUEUED` không báo `SENT` giả, opt-in nền mặc định OFF. | Chưa chạy live Playwright Messenger send thật. | Cần bật opt-in + worker mới tự xử lý lịch đến hạn; mọi lỗi/mơ hồ dừng chờ đối soát. |
| 4 | **Market Demand & Missed-Inventory Radar** (`market_radar.py`) | Có — phân biệt `STALE_OR_UNAVAILABLE` vs hết hàng, matching theo dòng máy/hãng/nhu cầu + giá, cửa sổ `days` chuẩn. | Chưa chạy trên volume lớn production. | Báo cáo là **chỉ số chuyển đổi theo nguồn** (số lượng bài/khách/đơn `WON`), **không phải ROI doanh thu/chi phí tiền**. |
| 5 | **Sale Copilot** (`copilot.py`, `app.js`) | Có — `/compare` & `/installment` xác định từ catalog `CON_HANG` tươi; `/tradein` chuyển sang phiếu tiếp nhận **định giá thủ công** (`manual_valuation_required=True`, không bịa giá thu). | Chưa tích hợp trực tiếp vào thanh chat Chatwoot ngoài màn hình `/ai-hub`. | Nút trên UI chỉ **sao chép bản nháp** để Sale kiểm tra trước khi gửi, không auto-send. |
| 6 | **KB Tri thức Pancake** (`semantic_memory.py`, `ai/client.py`) | Có — validate nested + bounds, dedup nguyên tử `ON CONFLICT DO NOTHING`, ẩn danh PII & xóa giá cũ cả lúc ingest lẫn read boundary, nối tối đa 3 ví dụ approved (`persona` hoặc `ALL`) vào selector context. | Chưa test chất lượng trả lời live với 9Router/Dify thật. | Dùng **sparse token cosine** (chưa dùng dense embeddings/`pgvector`); KB chỉ làm tham khảo văn phong, không thay Truth Guardrail. |
| 7 | **Active Hours Schedule** (`schedule.py`, `worker.py`) | Có — hỗ trợ `timezone_offset=0`, ca/nghỉ qua đêm, fail-closed cho mọi cấu hình lỗi (`INVALID_SCHEDULE_CONFIG`). | Chưa chạy dài ngày trên lịch vận hành thật. | Cần thiết lập rõ `work_start != work_end` khi bật giới hạn giờ. |
| 8 | **Attribution theo Mã** (`attribution.py`, `kpi.py`, `sync.py`) | Có — bằng chứng idempotent theo message (`attribution_mentions`) & đơn `WON` duy nhất (`attribution_won_orders`), đã kiểm concurrency & chống deadlock trên cả SQLite và PostgreSQL opt-in. | Chưa kiểm với webhook Chatwoot/Messenger thật ở production. | Chỉ đo được phần đơn có bằng chứng mã/nguồn; **không tuyên bố bao phủ 100% đơn thực tế**. |
| + | **AI Sales Director & Opt-in Automation** (`ai_director.py`, `worker.py`) | Có — allowlist tool 1-1, claim nguyên tử `PROPOSED → EXECUTING`, re-check `STOP_ALL` sau planner trước side effect, đóng read tx trước HTTP, reconcile có `expected_run_token` + `owner_acknowledged` + yêu cầu job OFF & `STOP_ALL` ON. | Chưa chạy chu kỳ tự chủ live với 9Router/Telegram thật. | 4 bảng phụ mới (`task_schedules`, `attribution_mentions`, `attribution_won_orders`, `automation_job_states`) hiện tạo qua `init_db` (`create_all`); trước khi rollout PostgreSQL production cần cân nhắc bổ sung Alembic revision `0003` (baseline `0001`/`0002` giữ nguyên). |
