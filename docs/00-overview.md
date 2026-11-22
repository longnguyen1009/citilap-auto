# 00 - Tổng quan hệ thống CitiLap Auto

- **Phiên bản:** v0.4 (Vòng 3 — Đồng bộ toàn bộ quyết định chủ shop theo R2-04 & phân kỳ Phase 1/Phase 2)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21
- **Người soạn:** Antigravity (Kiến trúc sư chính)

---

## 1. Mục tiêu dự án

CitiLap Auto là hệ thống hỗ trợ tìm kiếm khách hàng, phân phối nội dung và tư vấn bán laptop trên Facebook cho shop CitiLap, kết hợp giữa **AI soạn thảo/điều phối** và **người thật kiểm soát/tiếp quản**.

### Mục tiêu nghiệp vụ đã chốt với chủ shop
1. **Ưu tiên 1 — Facebook Group:** Tìm bài viết có nhu cầu mua laptop trong các Group, bình luận tư vấn đúng nhu cầu và đăng bài Group theo quy định.
2. **Ưu tiên 2 — Tư vấn Messenger:** Trả lời nhiều khách hàng, xử lý song song giữa Messenger Fanpage và Messenger cá nhân.
3. **Ưu tiên 3 — Hiện diện Fanpage:** Đăng bài Fanpage định kỳ và chăm sóc tương tác.
4. **Mục tiêu dài hạn — 5 tài khoản cá nhân như 5 sale:** Vận hành tối đa 5 tài khoản Facebook cá nhân với phong cách giao tiếp khác nhau, dùng chung nguồn dữ liệu giá/tồn kho/chính sách chuẩn.
5. **Hộp chat chung (Unified Inbox):** Trải nghiệm tương tự Pancake, cho phép người và AI phối hợp, phân biệt rõ Messenger Fanpage và Messenger cá nhân.
6. **Khai thác lịch sử chat:** Học cách tư vấn của sale và chủ shop từ dữ liệu Pancake (được cấp quyền) để AI hiểu sản phẩm, nghiệp vụ và giọng điệu CitiLap.
7. **Ngân sách vận hành mục tiêu:** Dưới **2.000.000 VND/tháng** (chưa gồm công phát triển).
8. **Giả thuyết kinh doanh cần đo:** Hiệu quả tương đương 3–4 sale Facebook *(chưa phải cam kết đã chứng minh; cần đo thực tế ở giai đoạn pilot)*.

---

## 2. Phạm vi & Ngoài phạm vi

### Trong phạm vi (In-scope)
- Khảo sát, kiểm chứng tính khả thi nền tảng (Facebook Group, Messenger cá nhân, Messenger Fanpage, Pancake).
- Thiết kế kiến trúc điều phối đa tài khoản, hộp chat chung, pipeline học từ lịch sử chat và adapter đọc dữ liệu máy từ Google Sheets.
- Quy trình vận hành an toàn, kiểm soát chi phí, kế hoạch thử nghiệm (PoC) và rollout có duyệt.

### Ngoài phạm vi (Out-of-scope)
- **Không xây lại** hệ thống quản lý kho, đơn hàng, bảo hành (CitiLap đã có sẵn; giai đoạn sau mới tích hợp API).
- **Không xây** tính năng vượt CAPTCHA, vượt checkpoint, né phát hiện nền tảng hoặc tạo danh tính giả/review giả.
- **Chưa triển khai mã nguồn** hoặc thao tác tài khoản Facebook thật trong giai đoạn thiết kế này.

---

## 3. Quyết định đã chốt với chủ shop vs Giả định còn lại (Cập nhật R2-04)

| Hạng mục | Phân loại | Ghi chú |
|---|---|---|
| Stack nền tảng: **Chatwoot + Dify + FastAPI/Playwright Bridge** | **Đã chốt (2026-11-21)** | Không tự viết lại Hộp chat chung và lõi AI |
| **Phân kỳ Phase 1:** AI tự động Group (quét, comment, rao vặt, đăng bài — `AI_AUTO`); Messenger chỉ gom inbox vào Chatwoot để **chủ shop trực tiếp trả lời (`HUMAN_ONLY`)** | **Đã chốt (2026-11-21)** | Phase 2 mới bật AI tự động trả lời Messenger 24/24 |
| PC Windows tại shop đủ cấu hình (≥ 16GB–32GB RAM) chạy Docker cục bộ | **Đã chốt (2026-11-21)** | Vẫn cần đo tải thực tế CPU/RAM/đĩa tại PoC-8 |
| Nguồn lịch sử chat Pancake (API/export hoặc file text chủ shop cung cấp) | **Đã chốt (2026-11-21)** | Quyền API chi tiết vẫn kiểm chứng ở PoC-5 |
| 9Router chia tải ChatGPT / Gemini / DeepSeek; chi phí token không chặn thiết kế | **Đã chốt (2026-11-21)** | Vẫn giữ log token và cảnh báo; không coi là miễn phí/gọi vô hạn |
| Google Sheets chỉ đọc tạm cho danh sách máy, giá, cấu hình, tình trạng, ảnh | **Đã chốt** | Thay bằng API kho ở giai đoạn sau |
| 5 tài khoản Facebook là tài khoản thật, có chủ sở hữu hợp lệ | **Giả định (A4)** | Không dùng tài khoản ảo/mua clone |

---

## 4. Thuật ngữ chính

- **Messenger Fanpage:** Hộp thư của Facebook Page; có Meta Messenger Platform API chính thức.
- **Messenger cá nhân:** Hộp thư của tài khoản Facebook cá nhân (`facebook.com` / `messenger.com`); **không có API chính thức từ Meta**.
- **Handoff (Tiếp quản):** Cơ chế chuyển quyền trả lời hội thoại giữa AI và nhân viên bán hàng (áp dụng khi bật AI Messenger ở Phase 2).
- **Adapter Google Sheets (`CatalogAdapter`):** Lớp trung gian duy nhất trong Bridge đọc dữ liệu laptop từ Sheets theo hợp đồng cố định.
- **Checkpoint:** Yêu cầu xác minh danh tính/bảo mật từ Facebook; quy tắc bắt buộc là **dừng ngay tài khoản và chuyển người xử lý**.

---

## 5. Điểm còn chờ chủ shop chốt (Không hỏi lại các mục đã chốt)

1. **Chốt kế hoạch chạy PoC-1…PoC-8:** Sau khi Codex xác nhận xong thiết kế, chủ shop phê duyệt tài khoản/Group thử nghiệm để bắt đầu chạy PoC kỹ thuật.
2. **Mốc thời hạn lưu dữ liệu (Retention) & trần cảnh báo chi phí tổng:** Xác nhận mốc mặc định đề xuất (12 tháng hội thoại/audit, 90 ngày media/export thô) và ngưỡng cảnh báo chi phí hàng tháng.

---

## 6. Mục lục bộ tài liệu

1. [00-overview.md](00-overview.md) — Tổng quan, phạm vi, giả định và câu hỏi mở.
2. [01-feasibility.md](01-feasibility.md) — Ma trận tính khả thi Facebook/Pancake, bằng chứng và kịch bản kiểm chứng PoC.
3. [02-workflows.md](02-workflows.md) — Luồng nghiệp vụ chính, ngoại lệ, phân quyền và ví dụ 5 phong cách sale.
4. [03-srs.md](03-srs.md) — Đặc tả yêu cầu hệ thống (SRS) có mã truy vết.
5. [04-architecture.md](04-architecture.md) — So sánh stack, kiến trúc đề xuất, triển khai và điều phối song song.
6. [05-data-and-contracts.md](05-data-and-contracts.md) — Schema dữ liệu vận hành, hợp đồng Sheets, state machine và chống trùng.
7. [06-ai-and-chat-learning.md](06-ai-and-chat-learning.md) — Pipeline học từ lịch sử chat, nguồn sự thật, bảo vệ dữ liệu và đánh giá AI.
8. [07-operations-and-budget.md](07-operations-and-budget.md) — Vận hành, xử lý sự cố, giới hạn tải và dự toán ngân sách 3 mức.
9. [08-validation-and-rollout.md](08-validation-and-rollout.md) — Kế hoạch kiểm chứng, KPI và lộ trình rollout có duyệt.
10. [09-decisions-and-review.md](09-decisions-and-review.md) — Nhật ký quyết định, vấn đề mở và bảng phản biện Antigravity–Codex.
