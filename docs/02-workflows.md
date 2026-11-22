# 02 - Luồng nghiệp vụ chính, Tạo khách Group & Mô hình 5 sale

- **Phiên bản:** v0.4 (Vòng 3 — Bổ sung Hard Eligibility Filter & Decision Table theo R2-08, sửa Fixture chuẩn cho 5 persona theo R2-06)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Luồng tìm khách & Đăng bài Group — Ưu tiên Phase 1 (Giải quyết R2-08)

### 1.1. Bộ lọc điều kiện cứng (Hard Eligibility Filter) TRƯỚC khi chấm điểm
Mọi bài viết quét được bắt buộc đi qua 4 điều kiện cứng; **chỉ cần trượt 1 điều kiện → BỎ QUA ngay, không chấm điểm và không hỏi thêm**:
1. **Đúng loại bài tìm mua / hỏi tư vấn:** Loại bỏ ngay bài rao bán máy của đối thủ/cá nhân khác, bài tuyển dụng, bài spam.
2. **Group cho phép tương tác:** Cờ `allow_comment == true` trên bảng `groups`.
3. **Chưa từng tương tác:** `fb_post_id` chưa có trong `discovered_posts` đã comment/đang chờ.
4. **Độ định danh bài viết:** Nếu bài viết **không có `fb_post_id` ổn định** trên DOM → gắn trạng thái `UNCERTAIN_ID`, **không tự động comment** (chuyển hàng đợi người xem xét thủ công; không dùng hash nội dung có thể thay đổi để chống trùng tự động).

### 1.2. Decision Table xử lý bài Group (Điều kiện đóng R2-08)

| Tình huống bài viết | Kết quả Hard Filter | Hành động bắt buộc |
|---|---|---|
| Bài bán máy của đối thủ vừa đăng | Trượt (#1) | **Bỏ qua ngay** (không rơi vào nhánh hỏi thêm) |
| Bài hỏi mua laptop cũ > 6 giờ | Đạt filter, điểm độ mới thấp | Chỉ comment nếu `lead_score ≥ 70` và chưa quá 15 comment bán hàng |
| Bài đã comment rồi bị tác giả chỉnh sửa | Trượt (#3) | **Không comment lại**, chỉ theo dõi nếu có reply mới |
| Bài không trích xuất được `fb_post_id` ổn định | Trượt (#4) | Đưa vào `UNCERTAIN_ID` để người duyệt thủ công |
| Bài hỏi mua hợp lệ nhưng Sheets không có máy khớp | Đạt filter | Không bịa cấu hình; bỏ qua hoặc chuyển cảnh báo để người tự quyết |

### 1.2. Kịch bản xuyên suốt — **Phase 1** (Group `AI_AUTO` + Inbox `HUMAN_ONLY`, đồng bộ R3-02)
1. **09:10** — Khách A đăng bài trong Group *Chợ Laptop Sinh Viên*: *"Cần tìm máy tầm 10tr học kế toán, pin ổn, có phím số càng tốt"*.
2. **09:18** — Bridge (Sale 1) quét lát 15s, bài vượt qua Hard Eligibility Filter với `fb_post_id=P991` ổn định, khóa toàn cục `P991` cho Sale 1.
3. **09:18:10** — `CatalogAdapter` trả về 2 máy `CON_HANG` khớp tầm giá 9–11tr; Dify Workflow stateless chấm `lead_score=88`, trả về `recommended_skus` + `intro_template_id`/`outro_template_id` đã duyệt; Bridge render toàn bộ nội dung từ template và dữ liệu xác minh theo file 06 §2, không nối free text chưa xác minh.
4. **09:18:15** — Ở chế độ **`AI_AUTO`**, Bridge chạy Pre-send Catalog Check (`status == CON_HANG`, giá/bảo hành không đổi) → gửi comment → xác minh DOM → tạo `opportunity_id=OPP-101`.
5. **09:35** — Khách A reply comment: *"Ib mình xem ảnh thật máy Dell nhé"*. Observer phát hiện reply → tạo cảnh báo cho chủ shop/Sale 1.
6. **09:42** — Khách A nhắn vào Messenger cá nhân Sale 1 → đồng bộ vào **Chatwoot API Channel** → **chủ shop/nhân viên trực tiếp trả lời và tư vấn trên Chatwoot (`HUMAN_ONLY`)**. *(Sang **Phase 2**, bước 6 mới bật AI tự động tư vấn 24/24 và chỉ chuyển `WAITING_HUMAN` khi khách chốt đơn/trả giá sâu.)*

---

## 2. Luồng tư vấn Messenger (Sửa nhánh Draft theo R1-02)

```mermaid
flowchart TD
    M[Tin nhắn khách mới] --> S{Trạng thái handoff_state}
    S -- HUMAN_ACTIVE / WAITING_HUMAN --> N[Chỉ lưu vào Chatwoot & báo sale\nKHÔNG gọi AI]
    S -- AI_DRAFT --> D1[Gọi Dify soạn nháp]
    D1 --> D2[Ghi Private Note nháp vào Chatwoot\nKHÔNG tự gửi ra Facebook]
    S -- AI_AUTO --> A1[Gọi Dify soạn câu trả lời]
    A1 --> A2{Cần chuyển người?\nChốt đơn / Trả giá sâu / Bảo hành}
    A2 -- Có --> HO[Đổi WAITING_HUMAN + báo sale]
    A2 -- Không --> GATE{Pre-send Gate:\nhandoff_v & context_v & STOP}
    GATE -- Lệch / Đã tiếp quản --> ABORT[Hủy bỏ CANCELLED_STALE]
    GATE -- Hợp lệ --> SEND[Gửi ra Facebook & xác minh]
```

---

## 3. Cấu hình kiểm soát 5 Persona Sale (Giải quyết R1-14)

### So sánh 1 Dify Workflow tham số hóa vs 5 Dify App độc lập
- **Chọn: 1 Dify Workflow tham số hóa theo `persona_id`** (nhận `persona_config` từ Bridge).
- *Lý do:* Đồng bộ tức thì mọi cập nhật luật giá/chính sách/chống prompt injection cho cả 5 tài khoản chỉ ở 1 nơi; giảm 80% công bảo trì so với 5 App riêng biệt.

### Khung luật chung bắt buộc cho cả 5 Persona
- **Sự thật bất biến:** Cùng giá bán, cùng tình trạng `CON_HANG`, cùng chính sách bảo hành chuẩn.
- **Độ dài & Từ cấm:** Comment Group ≤ 450 ký tự; cấm cam kết "rẻ nhất thị trường", cấm chê đối thủ, cấm tự ý giảm giá, cấm giả danh khách hàng cũ để tung hứng.
- **Câu chuẩn khi thiếu dữ liệu:** *"Thông số này để mình kiểm tra trực tiếp trên máy rồi báo lại bạn chính xác nhé."*

### Ví dụ 1 câu hỏi khách → 5 giọng điệu trên CÙNG 1 Fixture nguồn (Giải quyết R2-06)
- **Fixture nguồn duy nhất từ `CatalogAdapter`:** `sku: CL-DL-5420-01`, `model_name: Dell Latitude 5420`, `specs_summary: i5-1135G7 / RAM 16GB / SSD 256GB`, `price_vnd: 10500000`, `status: CON_HANG`, `warranty_note: BH 6 tháng`, `battery_test: null` *(chưa có số đo pin)*. Policy `policy_v1.0` không cấp cụm từ "bao test 7 ngày".
- *Khách hỏi:* *"Máy Dell Latitude 5420 i5 16GB bên bạn giá sao, pin ổn không?"*
1. **Sale 1 (Sinh viên — Thân thiện):** *"Chào bạn, Dell Latitude 5420 (i5-1135G7/16GB/256GB) bên mình đang sẵn máy giá 10.500.000đ, bảo hành 6 tháng nhé. Về thời lượng pin thực tế của chiếc này để mình kiểm tra trực tiếp trên máy rồi báo lại bạn chính xác nhé."*
2. **Sale 2 (Kỹ thuật — Chuyên sâu):** *"Dell Latitude 5420 cấu hình i5-1135G7 / RAM 16GB / SSD 256GB hiện có sẵn giá 10.500.000đ, bảo hành 6 tháng. Hiện mình chưa có kết quả đo pin thực tế của chiếc này, để mình test trực tiếp trên máy rồi gửi thông số chính xác cho bạn."*
3. **Sale 3 (Doanh nhân — Ngắn gọn, lịch sự):** *"Dạ chào anh/chị, Latitude 5420 (i5-1135G7/16GB/256GB) hiện sẵn hàng giá 10.500.000đ, bảo hành 6 tháng. Về tình trạng pin thực tế em xin phép kiểm tra trực tiếp trên máy rồi báo lại anh/chị ngay ạ."*
4. **Sale 4 (Săn kèo — Thực tế, nhanh gọn):** *"Con Latitude 5420 (i5-1135G7/16GB/256GB) đang sẵn hàng giá 10.500.000đ, BH 6 tháng nha bạn. Pin chiếc này để mình check trực tiếp trên máy rồi báo chuẩn cho bạn, không nói ước lượng."*
5. **Sale 5 (Chăm sóc — Điềm đạm, kỹ lưỡng):** *"Chào bạn, mẫu Dell Latitude 5420 bản i5-1135G7/16GB/256GB hiện giá 10.500.000đ kèm bảo hành 6 tháng. Về pin, để đảm bảo chính xác mình sẽ kiểm tra trực tiếp trên máy trước khi báo lại bạn nhé."*
