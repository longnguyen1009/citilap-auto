# 07 - Vận hành, Bảo mật dữ liệu & Dự toán chi phí

- **Phiên bản:** v0.5 (Vòng 4 — Sửa phép cộng token theo R3-06, bổ sung Dify run logs vào ma trận dữ liệu theo R3-05, đồng bộ Restore Quarantine & RPO gap theo R3-02)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Bảng Workload & Công thức tính chi phí tái lập (Sửa chính xác theo R3-06)

> [!NOTE]
> Chủ shop đã xác nhận (2026-11-21): **PC Windows tại shop đủ RAM (16–32GB)** chạy cục bộ (VPS = 0 VND) và **chia tải ChatGPT / Gemini / DeepSeek qua 9Router** nên chi phí token không chặn thiết kế. Các con số dưới đây dùng đơn giá tham chiếu (`0,30 USD/1M in`, `1,20 USD/1M out`, tỷ giá `25.500 VND/USD`, đã nhân 30 ngày và +15% dự phòng retry) — vẫn là `Needs-validation` cho tới khi đo thực tế ở PoC-7.

| Thông số tải / ngày | Phase 1: Pilot (1–2 TK, Group `AI_AUTO` + Inbox `HUMAN_ONLY`) | Phase 2: Chuẩn (3 TK, Group + Inbox `AI_AUTO`) | Phase 2: Mục tiêu 5 TK đầy đủ |
|---|---|---|---|
| Bài Group lọc & chấm điểm (`800 in / 150 out`) | 150 bài | 400 bài | 800 bài |
| Comment / Bài đăng Group (`1.500 in / 300 out`) | 20 lượt | 55 lượt | 110 lượt |
| Lượt AI tư vấn Messenger (`2.500 in / 350 out`) | **0 lượt** *(Người trực tiếp trả lời)* | 480 lượt *(80 hội thoại × 6 lượt)* | 900 lượt *(150 hội thoại × 6 lượt)* |
| Lượt AI Vision (`1.500 in / 300 out`) | 0 lượt | 15 lượt | 30 lượt |
| **Tổng Token / tháng (30 ngày × 1,15)** | **5,175M in / 0,98325M out** | **56,0625M in / 8,5905M out** | **106,95M in / 16,4565M out** |
| **Chi phí Token tham chiếu (VND/tháng)** | **69.676 VND** | **691.747 VND** | **1.321.736 VND** |
| **Backup Cloud ngoài máy chạy** | 50.000 VND | 100.000 VND | 150.000 VND |
| **Tổng chi phí tăng thêm (Chạy PC shop)** | **119.676 VND/tháng** | **791.747 VND/tháng** | **1.471.736 VND/tháng** |

*(Ghi chú: Chi phí vision/embedding nếu nhà cung cấp tính đơn vị khác vẫn ở trạng thái `Needs-validation`. Ngân sách cứng tổng tháng giữ là quyết định mở cho chủ shop chốt sau PoC-7.)*

---

## 3. Ma trận Bảo vệ dữ liệu, Retention & Bảo mật (Giải quyết R1-12)

| Loại dữ liệu | Nơi lưu | Ai được truy cập | Thời hạn lưu (Retention đề xuất — Chủ shop chốt) | Quy trình xóa khi có yêu cầu |
|---|---|---|---|---|
| **Session trình duyệt / Token API** | Thư mục mã hóa / Windows Credential / `.env` ngoài Git | Chỉ Admin & tiến trình Bridge | Đến khi thu hồi / hết hạn | Xóa file profile + thu hồi token |
| **Chat thô export từ Pancake** | Thư mục cục bộ riêng tư (ngoài Git) | Chỉ Admin | 90 ngày sau khi đã rút tri thức & duyệt | Xóa file gốc; dữ liệu đã khử PII trong Dify KB giữ theo phiên bản |
| **Hội thoại & Tin nhắn vận hành** | Chatwoot DB + Bridge PG (`bridge`) | Sale được phân công + Admin | 12 tháng | Xóa theo `conversation_id` trên Chatwoot API và Bridge PG |
| **Dify Workflow Run Logs, Inputs, Uploads & KB/Vector** *(R3-05)* | Dify DB (`dify`) + `pgvector` + volume Dify | Chỉ Admin | 90 ngày (run logs); KB giữ theo phiên bản | **Công khai giới hạn:** Dify lưu lịch sử `workflow_run` (input/output); Bridge **không truy cập thẳng DB Dify**. Giảm thiểu rủi ro bằng cách **khử PII trước khi gửi vào Dify**, dọn định kỳ theo chính sách retention của version Dify chọn; bản lưu trong backup cũ sẽ tự hết hạn theo vòng đời backup (30 ngày) chứ không cam kết xóa tức thời. |
| **Ảnh tải từ khách (Media)** | Storage cục bộ có giới hạn ≤ 10MB/file | Sale + Admin | 90 ngày | Tự động dọn định kỳ; chỉ tải URL từ domain cho phép (chống SSRF) |
| **Audit logs & Log gọi model** | Bridge PG (đã che PII trước khi ghi log model) | Admin | 12 tháng | Không lưu số điện thoại/địa chỉ thô trong log debug |

- **Bảo mật Webhook & Mạng:** Xác thực chữ ký/secret token trên mọi endpoint webhook Chatwoot → Bridge; kiểm tra timestamp/nonce chống replay; chỉ bind Chatwoot/Dify/9Router trên mạng nội bộ/LAN, không mở cổng 20128 hay cổng debug trình duyệt ra Internet công khai.

---

## 4. Backup, Restore & Runbook sự cố mở rộng (Giải quyết R1-12)

- **Mục tiêu đề xuất:** `RPO ≤ 24 giờ` (backup tự động hàng đêm ra Cloud/ổ cứng ngoài máy chạy, có mã hóa mật khẩu), `RTO ≤ 4 giờ`. Kiểm thử restore định kỳ 1 lần/tháng trên môi trường test.

### Runbook khôi phục End-to-End không gây gửi trùng (Đồng bộ R3-02)
1. **Mất PC shop / Hỏng ổ cứng:** Dựng lại Docker Compose trên máy dự phòng → restore bản dump PostgreSQL (Chatwoot, Dify, Bridge) + kho tri thức → **bật mặc định `STOP_ALL = TRUE`** trước khi khởi động Bridge → **chạy bắt buộc `bridge-cli post-restore-quarantine`** (chuyển toàn bộ outbound tasks `PENDING`/`LEASED`/`SENDING` trong bản backup sang `QUARANTINED_RESTORE`) → **xử lý khoảng RPO mất lịch sử gửi** (các bài Group/tin nhắn đã gửi sau thời điểm backup 00:00 không có trong DB restore: đặt mốc `discovery_after = NOW()` cho quét Group để không tự động phát hiện và comment lại bài cũ trong khoảng mất dữ liệu; đối soát thủ công nếu cần) → đăng nhập lại thủ công 5 profile trình duyệt → tắt `STOP_ALL` và mở lại từng tài khoản.
2. **Mất mạng Internet tại shop:** Bridge tạm dừng worker; khi có mạng lại chạy backfill phân trang theo cursor ([05-data-and-contracts.md](05-data-and-contracts.md) §3.3) để không mất tin nhắn.
3. **Chatwoot hoặc Dify bị sập (Down):** Bridge chuyển trạng thái nhận diện lỗi HTTP 5xx → dừng tự gửi AI, ghi nhận tin đến vào Bridge DB và gửi cảnh báo cho sale trực trực tiếp trên Facebook/Pancake.
4. **9Router lỗi / timeout:** Chuyển hội thoại sang `WAITING_HUMAN`, không retry vô hạn.
5. **Worker lag / kẹt hàng đợi:** Cảnh báo khi hàng đợi P0 > 10 tin hoặc độ trễ > 60 giây → Admin kiểm tra RAM/CPU hoặc tạm tắt quét Group (`P4`).
