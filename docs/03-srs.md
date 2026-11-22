# 03 - Đặc tả yêu cầu hệ thống (SRS)

- **Phiên bản:** v0.5 (Vòng 4 — Đồng bộ toàn bộ SRS với phân kỳ Phase 1/Phase 2, R3-01, R3-02, R3-03, R3-04)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Phân loại mức ưu tiên & Phân kỳ
- **Phase 1:** Group `AI_AUTO` (quét, comment, đăng bài) + Hộp chat chung Chatwoot `HUMAN_ONLY` (gom Fanpage & 5 TK cá nhân để người trực tiếp trả lời).
- **Phase 2:** Bật Messenger `AI_AUTO` 24/24 với cơ chế Handoff & `authorize_dispatch`.

---

## 2. Danh mục yêu cầu chức năng (FR) & Ma trận truy vết (R3-02)

| Mã | Phase | Mức | Tên yêu cầu | Hành vi cốt lõi (đồng bộ v0.5) | Tiêu chí nghiệm thu đo được | Truy vết Thiết kế & Cổng |
|---|---|---|---|---|---|---|
| **FR-01** | P1 | P0 | Quản lý tài khoản & Nút dừng bền vững | Tách `group_mode` & `messenger_mode`; `stop_flag`/`STOP_ALL` lưu PostgreSQL; gặp checkpoint/2FA/E2EE PIN → `NEEDS_HUMAN_AUTH`. | 100% tác vụ chưa `SENDING` của TK bị chặn sau Stop (kể cả sau restart); 0 ảnh hưởng TK khác. | `04-architecture.md` §2, `05-data-and-contracts.md` §1.2 & §4, **PoC-8** |
| **FR-02** | P1 | P0 | Khóa chống trùng bài Group | Khóa toàn cục theo `fb_post_id` ổn định; bài không có `fb_post_id` ổn định → `UNCERTAIN_ID` duyệt tay (không dùng hash nội dung cho auto). | 0 trường hợp 2 TK cùng comment 1 bài; 0 auto-comment trên bài không có ID ổn định. | `02-workflows.md` §1, `05-data-and-contracts.md` §1.2, **PoC-1** |
| **FR-03** | P1 | P0 | Tìm khách & Tự động comment Group | Hard Eligibility Filter trước chấm điểm → `CatalogAdapter` → Dify Workflow stateless → Template-rendered Guardrail → gửi `AI_AUTO`. | Precision ≥ 80% trên 30 bài mẫu; 8/8 kết quả đúng Decision Table (`06-ai-and-chat-learning.md` §2: chặn 7 ca sai, cho qua ca hợp lệ); 0% sai giá/tình trạng. | `02-workflows.md` §1, `06-ai-and-chat-learning.md` §1–2, **PoC-1, PoC-3, PoC-7, T-05** |
| **FR-04** | P1 | P0 | Account Lock, Lease, Fencing & Chống retry mù | Tách `account_locks` + `tasks` lease, fencing kill worker cũ, `SENDING` crash → `UNCERTAIN`, restore → `QUARANTINED_RESTORE`. | 0 gửi trùng trong mọi ca test `T-03` (crash, hết lease, 2 worker, restore backup cũ). | `05-data-and-contracts.md` §4, **PoC-8, T-03** |
| **FR-05** | P1 / P2 | P0 | Hộp chat chung (Chatwoot) & Handoff tuần tự | **Phase 1:** Gom Fanpage + 5 TK cá nhân vào Chatwoot (`HUMAN_ONLY`), hiển thị trạng thái gửi tin người (`queued/sent/failed/uncertain`). **Phase 2:** Bật `AI_AUTO` dùng `authorize_dispatch` tranh khóa hàng `conversations` với `commit_takeover`. | **P1:** Pass `T-02` (không báo gửi thành công giả khi worker down). **P2:** 100% task AI chưa `SENDING` tại `takeover_acked_at` bị hủy (`T-04`). | `04-architecture.md` §2, `05-data-and-contracts.md` §2.3, **PoC-8, T-02, T-04** |
| **FR-06** | P1 | P0 | Đồng bộ 2 chiều, Webhook Router & Backfill | Router phân biệt `FANPAGE_NATIVE` vs `PERSONAL_API_CHANNEL`, `source_id=br:...` chặn echo, `UNKNOWN_OUTGOING` fail-safe, backfill phân trang (batch 20, tối đa 200 tin); `sync_state=BACKFILLING`/`SYNC_GAP` khóa AI, chỉ `READY` mới được authorize. | 0 echo loop; backfill >20 tin không mất tin, 0 AI dispatch trong lúc backfill (`T-01`); p95 phát hiện tin ≤ 25s (cá nhân) / ≤ 8s (Fanpage). | `05-data-and-contracts.md` §3, **PoC-4a, PoC-6, T-01** |
| **FR-07** | P1 | P0 | `CatalogAdapter` đọc Google Sheets | 1 đường đọc duy nhất qua Bridge, 1 enum (`CON_HANG`/`HET_HANG`/`DAT_COC`/`SAP_VE`), chặn mọi `status != CON_HANG`, kiểm `(price, status, warranty, specs, policy)` trước gửi. | Pass 8/8 kết quả đúng Decision Table `T-05` (`06-ai-and-chat-learning.md` §2). | `05-data-and-contracts.md` §1, **PoC-7, T-05** |
| **FR-08a** | P1 | P0 | Đăng bài Group có theo dõi trạng thái | Vòng đời `PLANNED`→`SUBMITTED`→`PENDING_APPROVAL`→`APPROVED`/`REJECTED`/`UNKNOWN`; tự dừng khi SKU đổi khỏi `CON_HANG`. | 3/3 bài test đăng không trùng, tự dừng khi SKU không còn `CON_HANG`. | `02-workflows.md` §1, **PoC-2** |
| **FR-08b** | P1 | P1 | Đăng bài Fanpage độc lập | Bridge gọi **Meta Pages API** (`/{page-id}/feed`, `/photos`) trực tiếp (tách khỏi Chatwoot). | 3/3 bài đăng thành công trên Page test. | `04-architecture.md` §2, **PoC-4b** |
| **FR-09** | P1 | P1 | Pipeline học chat Pancake/Text → Dify KB | Export/text → khử PII → lọc → chia 70/30 theo hội thoại → chủ shop duyệt → Dify KB có `kb_version`. | 0 mẫu PII lọt vào KB & Eval Set; rollback được phiên bản. | `06-ai-and-chat-learning.md` §3, **PoC-5** |
| **FR-10** | P1 / P2 | P1 | Thuật toán chia thời gian (Fairness) | Weighted Round-Robin cửa sổ 600s, lát ≤ 15s: **Phase 1** Human P0 + Group 40/30/20/10; **Phase 2** tối đa 80% Messenger / tối thiểu 20% Group (8 lát 15s). | Trong 30 phút inbox dồn, Group vẫn đạt tối thiểu 20% thời lượng (Phase 2); backlog >50 hoặc comment >4h tự `EXPIRED`. | `04-architecture.md` §4, **PoC-8** |

---

## 3. Yêu cầu phi chức năng (NFR)

| Mã | Mức | Hạng mục | Yêu cầu cụ thể |
|---|---|---|---|
| **NFR-01** | P0 | Bảo mật, Ingress & Firewall | `cloudflared` chỉ expose route Meta Webhook (`X-Hub-Signature-256`); 9Router giới hạn Windows Firewall cho Docker subnet; media ≤ 10MB, chống SSRF. |
| **NFR-02** | P0 | Chống Prompt Injection | Dify Workflow stateless chỉ trả JSON trong `data.outputs`; Bridge kiểm `data.status == "succeeded"` và render dữ liệu thương mại từ `CatalogAdapter`. |
| **NFR-03** | P1 | Kiểm soát chi phí & Log | Log token input/output/vision theo tài khoản; giữ cảnh báo chi phí (hard cap tổng chờ chủ shop chốt). |
| **NFR-04** | P0 | Backup, Restore Quarantine | Backup PostgreSQL (Chatwoot/Dify/Bridge) + KB ra ngoài máy; restore bắt buộc `STOP_ALL` + `post-restore-quarantine` + đối soát khoảng RPO. |
| **NFR-05** | P1 | Retention & Xóa dữ liệu | Áp dụng ma trận retention & giới hạn xóa cho cả Chatwoot, Bridge, Dify run logs và backup (`07-operations-and-budget.md` §3). |
