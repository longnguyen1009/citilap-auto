# 08 - Kế hoạch kiểm chứng, KPI và Lộ trình Rollout

- **Phiên bản:** v0.6 (Vòng 5 — Bổ sung PoC-8 theo mốc và assertion `0 AI dispatch` trong `BACKFILLING` tại `T-01` theo R4-03)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Ma trận Cổng PoC & Kiểm thử theo Phase (Giải quyết R4-03)

**Đây là kế hoạch cổng kiểm thử, không phải bảng kết quả thực nghiệm.** “Đã đạt” trong các cột giai đoạn sau nghĩa là kế thừa kết quả nếu đã pass ở giai đoạn trước; hiện chưa có PoC nào được xác nhận pass. Phải kiểm lại khi đổi tag/cấu hình/transport ảnh hưởng kết quả. Mỗi PoC lưu tag/cấu hình, setup/fixture, log, phép đo và kết luận vào hồ sơ bằng chứng riêng trước quyết định mở giai đoạn.

| Mã PoC / Test | Mô tả ngắn | Phase 1 (Pilot 1–2 TK) | Mở rộng 3–5 TK (Phase 1) | Phase 2 (Messenger `AI_AUTO` 24/24) |
|---|---|---|---|---|
| **PoC-1, 2, 3** | Quét, đăng bài, comment `AI_AUTO` trên Group test | **Bắt buộc** | Đã đạt | Đã đạt |
| **PoC-4a, 4b** | Fanpage Messenger (`cloudflared`) & Đăng Page (Meta Pages API) | **Bắt buộc** | Đã đạt | Đã đạt |
| **PoC-5** | Export Pancake / text → khử PII → Dify KB | **Bắt buộc** | Đã đạt | Đã đạt |
| **PoC-6** | Đồng bộ Messenger cá nhân 2 chiều vào Chatwoot API Channel | **Bắt buộc** *(fail → trình chủ shop chốt giảm phạm vi)* | Đã đạt | Đã đạt |
| **PoC-7** | Dify Workflow stateless → 9Router + `CatalogAdapter` + Guardrail | **Bắt buộc** (Group) | Đã đạt | Kiểm lại cho chat |
| **PoC-8a** | Tích hợp thật Chatwoot–Bridge–Dify (khóa tag BOM, Stop, lease, restore) | **Bắt buộc** | Đã đạt | Đã đạt |
| **PoC-8b** | Đo tải RAM/CPU/đĩa trên PC Windows shop với **5 profile trình duyệt** | Không chặn Pilot 1–2 TK | **Bắt buộc trước mở 5 TK** | Đã đạt |
| **PoC-8c** | Tranh khóa AI Messenger (dẫn chiếu `T-04`) | Không bắt buộc | Không bắt buộc | **Bắt buộc trước bật P2** |
| **T-01 (Fake)** | Reconnect đặt `sync_state=BACKFILLING`; tin live xen giữa batch: **0 AI dispatch trong suốt lúc backfill**, `backfill_anchor_cursor` không tiến sai hướng; >200 tin → `SYNC_GAP` | **Bắt buộc** | Đã đạt | **Bắt buộc** |
| **T-02 (Fake)** | Người trả lời trên Chatwoot API Channel: hiện trạng thái `queued`/`sending`/`sent`/`failed`/`uncertain`; worker down/`STOP` báo lỗi rõ, không báo thành công giả | **Bắt buộc** | Đã đạt | **Bắt buộc** |
| **T-03 (Fake)** | Crash trước/giữa/sau send; webhook lặp; 2 worker cùng account; `SENDING` restart → `UNCERTAIN`; restore backup cũ → `QUARANTINED_RESTORE` | **Bắt buộc** | Đã đạt | **Bắt buộc** |
| **T-04 (Fake)** | Tranh khóa transaction `authorize_dispatch` vs `commit_takeover` (R3-01) | Không chặn P1 | Không chặn P1 | **Bắt buộc trước bật P2** |
| **T-05 (Fake)** | 8 ca Decision Table Guardrail (R4-01/R4-02: chặn đúng 7 ca sai, cho qua đúng ca ngân sách khách) | **Bắt buộc** | Đã đạt | **Bắt buộc** |

### Điều kiện chuyển giai đoạn riêng biệt
- **Vượt Pilot Phase 1 (1–2 TK) → Mở rộng 3–5 TK (Phase 1):** Chạy 30 ngày không gửi trùng, 0 sai giá so với snapshot, lấy mẫu hậu kiểm 50 comment/tuần đạt ≥ 80%, hộp chat chung Chatwoot đồng bộ ổn định cho người trực tiếp trả lời.
- **Bật Phase 2 (Messenger `AI_AUTO` 24/24):** Đạt xong Phase 1 **VÀ** pass **T-04** + bộ Eval 30–50 hội thoại Messenger đã khử PII với độ chính xác giá/chính sách 100% và được chủ shop phê duyệt riêng.

---

## 2. Bộ KPI đo lường hiệu quả kinh doanh (Giải quyết R1-13)

Để kiểm chứng giả thuyết *"hiệu quả tương đương 3–4 sale Facebook"* mà **không suy diễn từ số lượng bài/comment**, hệ thống đo đồng thời 4 nhóm chỉ số:

| Nhóm chỉ số | Định nghĩa đo lường cụ thể | Cách thu thập & Ghi chú |
|---|---|---|
| **1. Chất lượng tìm khách (Group)** | - **Lead đủ chất lượng (Qualified Lead):** Khách có nhu cầu mua laptop thực tế trong tầm giá CitiLap có bán và đã tương tác lại (reply comment hoặc nhắn inbox).<br>- **Intent Precision / Recall:** Chấm mẫu thủ công 50 bài/tuần. | Tách rõ nguồn **xác định được** (reply trực tiếp, inbox từ comment) với nguồn **suy đoán** (khách tự nhắn Fanpage không rõ nguồn). |
| **2. Hiệu suất vận hành & Con người** | - **Tỷ lệ nháp cần sửa** (%).<br>- **Phút con người / 1 cơ hội** (tính cả thời gian duyệt nháp, sửa lỗi, xử lý checkpoint).<br>- **Độ trễ từng bước** (p50/p95 phát hiện, soạn AI, gửi). | Đo từ `audit_logs` của Bridge & Chatwoot. Nếu phút con người/cơ hội không giảm so với làm tay → mô hình chưa đạt hiệu quả. |
| **3. Chi phí & Kết quả bán hàng** | - **Chi phí AI + hạ tầng / 1 Qualified Lead**.<br>- **Đơn hàng chốt được:** Gắn nhãn kết quả thủ công (`WON` / `LOST` + mã đơn) trong Chatwoot/Bridge vì chưa tích hợp API hệ thống đơn hàng. | Phản ánh hiệu quả kinh doanh thật thay vì chỉ đếm lượng tin nhắn. |
| **4. Đối chứng với Sale thật (Baseline)** | So sánh trên **cùng kỳ 30 ngày**, ghi rõ: số tài khoản, tổng giờ công nhân viên, số Qualified Lead và số đơn chốt được giữa nhóm dùng CitiLap Auto vs dữ liệu nền của đội sale hiện tại. | **Tiêu chí `Inconclusive` (Chưa đủ kết luận):** Nếu tổng mẫu < 50 Qualified Leads trong 30 ngày hoặc thiếu dữ liệu baseline của sale hiện tại → kết luận `Inconclusive`, kéo dài thời gian đo thay vì khẳng định đạt 3–4 sale. |

---

## 3. Kế hoạch Rollback thống nhất (Đồng bộ R1-01)

- **Rollback tức thời toàn hệ thống:** Bấm `STOP_ALL` trong Bridge → dừng toàn bộ worker Playwright và tự gửi AI. Nhân viên quay lại trả lời khách thủ công trực tiếp trên **Facebook/Messenger** (cho tài khoản cá nhân) và **Chatwoot hoặc Pancake** (cho Fanpage, tùy trạng thái cắt chuyển).
- **Rollback từng phần:** Tắt riêng worker Group hoặc worker Messenger cá nhân nếu gặp checkpoint bất thường, trong khi vẫn giữ phần **AI hỗ trợ nháp cho Fanpage trên Chatwoot** hoạt động bình thường.
