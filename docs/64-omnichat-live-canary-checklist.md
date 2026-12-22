# Checklist Canary Live & Rollback — Omnichannel CitiLap Desk

Tài liệu vận hành để chuyển từ kiểm thử offline sang **canary live** từng kết nối một. Đọc toàn bộ và hoàn thành **Pre-flight Gate** trước khi mở gửi thật trên bất kỳ kênh nào.

---

## 1. Ranh giới bằng chứng (Offline vs. Live Canary)

| Đã kiểm chứng offline (KHÔNG thay thế live) | Bắt buộc nghiệm thu live canary |
| --- | --- |
| Migration `0020_customer_identity_links` (SQLite roundtrip & PG SQL compile), pytest, ruff, mypy, `node --check`. | Nâng cấp DB production thật (`alembic upgrade head`) và đối chiếu schema `bridge`. |
| Hợp đồng thống nhất `/api/inbox/live` ↔ `/api/desk/v1/threads` (cursor, `who_counts`, `capabilities`, `source_refs`). | Tải thật, độ trễ SSE/poll, và đối chiếu hiển thị trên trình duyệt / Windows GUI. |
| Lớp tham chiếu `CustomerIdentityLink` không gộp định tuyến, kiểm PII/secret, `AuditLog`. | Dữ liệu khách thật, xác nhận chéo kênh bởi Sale thật. |
| Mock HTTP / fake transport cho `ctdozlite`, Meta Graph, Pancake. | Token thật, webhook HMAC thật, biên nhận `msgId`/`mid` thật từ nhà cung cấp, và trải nghiệm Windows GUI `egui 0.38.1`. |

> **Nguyên tắc cứng:** Kết quả test offline **không** chứng minh giao hàng thật, phiên đăng nhập sống, hay tương thích UI trên Windows thật.

---

## 2. Pre-flight Gate (Bắt buộc trước mọi canary)

- [ ] **Bật `STOP_ALL=TRUE`** qua `/system` hoặc từ `bridge/`:
  ```powershell
  uv run python -m app.cli stop-all
  ```
- [ ] **Sao lưu cơ sở dữ liệu:**
  - PostgreSQL: `pg_dump --schema=bridge -Fc <DB_URL> -f bridge-pre-0020.dump`
  - SQLite: sao chép nguyên file `.sqlite` (cùng `-wal`/`-shm` nếu có) sau khi dừng tiến trình ghi.
- [ ] **Sao lưu desktop trước nâng cấp:** copy nguyên thư mục bản cũ & dữ liệu vào `desk-pre-upgrade-backup/` (không đính kèm `.secret_key` khi chia sẻ log).
- [ ] **Kiểm tra phiên bản migration:** chạy từ `bridge/`:
  ```powershell
  uv run alembic current
  ```
  Kỳ vọng sau nâng cấp: `0020_customer_identity_links (head)`.
- [ ] **Chốt allowlist người nhận thử nghiệm:** chỉ dùng tài khoản nội bộ của shop (SĐT/Zalo/FB test của owner hoặc Sale phụ trách). **Tuyệt đối không gửi sang khách hàng thật.**
- [ ] **Xác nhận hàng đợi sạch:** kiểm tra `/system` và `GET /api/desk/v1/health` không còn tác vụ `SENDING`, `UNCERTAIN`, hoặc `QUARANTINED_RESTORE` tồn đọng trên kết nối sắp canary.

---

## 3. Xác minh Shadow / Read-only từng kênh (vẫn giữ `STOP_ALL=TRUE`)

Thực hiện lần lượt cho từng kênh đang bật (`perm_level="readonly"` hoặc giữ `STOP_ALL=TRUE`):

- [ ] **Zalo `ctdozlite`:** đồng bộ tin tới, kiểm tra phân loại `PERSON` / `GROUP`, kiểm tra không trùng khi REST poll và Desk push cùng nhận 1 tin (`external_msg_id`), và xác nhận tin cũ có `is_historical=true` không tạo AI task.
- [ ] **Meta Fanpage:** kiểm tra kéo tin & bình luận (`meta_msg:` / `meta_cmt:`), giữ đúng `account_id`, kiểm tra dedup echo không nhân đôi tin đã gửi.
- [ ] **Pancake:** kiểm tra đồng bộ luồng và đối soát `native_mid` không tạo bản sao giữa Pancake và Meta Page.
- [ ] **Messenger cá nhân / TikTok / Website:** xác nhận hiển thị đúng `channel_short`, `peer_kind`, và `capabilities.send_text=false` đối với kênh chưa có transport gửi hoặc thiếu phiên trình duyệt.
- [ ] **Sức khỏe & tham chiếu danh tính:** mở `GET /api/desk/v1/health` (không lộ token/bí mật). Thử `GET /api/desk/v1/threads/{id}/identity-links` (chỉ đọc, không phát sinh ghi DB) và xác nhận `CustomerIdentityLink` không làm thay đổi `external_thread_id` hay `account_id`.

---

## 4. Live Canary — Mở từng kết nối một (chỉ với allowlisted test recipient)

Chỉ tắt `STOP_ALL` sau khi Pre-flight và Shadow Gate đạt 100%, và **chỉ mở đúng 1 kết nối mỗi lượt**:

### 4.1 Zalo `ctdozlite` (`97984a4` / v0.2.0+)
- [ ] Kiểm tra `GET http://127.0.0.1:<port>/api/v1/status` trả `logged_in=true`, đúng `uin`, và `version >= 0.2.0`.
- [ ] Kiểm tra `CTDOZLITE_MCP_FILE_ROOTS` chỉ chứa các thư mục media/spec-card được phép (không chứa `connectors_state_dir`, `profiles_base_dir`, `brains_dir`, hoặc `.secret_key`).
- [ ] Gửi 1 tin văn bản tới allowlisted test recipient qua Desk/Inbox → xác nhận biên nhận `msgId` và trạng thái `sent`.
- [ ] Thử `POST /api/v1/messages/send-file` (1 ảnh library + 1 Spec-Card `CON_HANG`) → xác nhận nhận đủ ảnh và đúng `msgId` (không retry mù nếu `UNCERTAIN`).
- [ ] Mở lại hội thoại và gửi xác nhận đã đọc (`seenv2`) qua `POST /api/desk/v1/threads/{id}/read` → kiểm tra `provider_read_synced=true` và điện thoại Zalo test cập nhật đã xem.

### 4.2 Meta Fanpage
- [ ] Xác minh chữ ký webhook `X-Hub-Signature-256` HMAC-SHA256 hợp lệ trên payload thật, và payload sai chữ ký bị từ chối.
- [ ] Gửi 1 tin nhắn trong cửa sổ 24h tới allowlisted PSID → kiểm tra `message.metadata` mang định dạng `citilap:task:<tid>:dsp:<did>` khớp echo webhook để đối soát khi xảy ra `UNCERTAIN`.
- [ ] Mô phỏng/kiểm tra nhánh `UNCERTAIN`: xác nhận hệ thống chặn gửi tiếp cho tới khi echo metadata hoặc operator đối soát xong (không tự gửi lại mù quáng).
- [ ] Thử 1 lần `private-reply` từ bình luận test (`meta_cmt:`) và kiểm tra tin riêng tới đúng người bình luận.

### 4.3 Pancake
- [ ] Bật đồng bộ live (webhook + polling) trên 1 Page test.
- [ ] Gửi 1 tin từ Bridge và 1 tin trực tiếp từ Pancake/Sale ngoài → kiểm tra bộ đếm `reconciled_uncertain` đối soát chính xác echo và không nhân đôi bong bóng tin nhắn.

### 4.4 Nghiệm thu Windows GUI (`egui 0.38.1`)
- [ ] Khởi chạy bản build Windows CitiLap Desk mới trên máy vận hành thật.
- [ ] Kiểm tra layout responsive ở các độ rộng `480px`, `880px`, `1280px`, `1600px` (composer luôn dùng được, không che nút gửi).
- [ ] Kiểm tra album ảnh (nhiều ảnh), đính kèm tài liệu/ảnh, dán ảnh clipboard (`Ctrl+V`), và UX trích dẫn (`quote` chỉ bật đúng theo `capabilities.quote`).
- [ ] Ngắt mạng/timeout giả lập khi gửi: xác nhận **draft được giữ nguyên** theo từng hội thoại, không mất chữ.
- [ ] Bật `STOP_ALL=TRUE`: xác nhận mọi nút gửi / private-reply / Spec-Card bị khóa ngay lập tức.

---

## 5. Quy trình Rollback chính xác

Thực hiện theo đúng thứ tự khi phát hiện lỗi nghiêm trọng, gửi sai tài khoản, trùng tin, hoặc lỗi GUI:

1. **Khóa gửi khẩn cấp (`STOP_ALL`):**
   - Bật `STOP_ALL=TRUE` trên `/system` hoặc chạy từ `bridge/`:
     ```powershell
     uv run python -m app.cli stop-all
     ```
2. **Quay về giao diện web cổ điển ngay lập tức:**
   - Điều hướng Sale sang `/inbox?view=classic` (không sửa DB, không mất kết nối đang có).
3. **Khôi phục bản desktop CitiLap Desk cũ (`desk-pre-upgrade-backup/`):**
   - Thoát hoàn toàn tiến trình `ctdozlite.exe` / `citilap-desk.exe` (kể cả biểu tượng dưới khay hệ thống).
   - Giữ bản lỗi ra thư mục riêng để điều tra, sau đó chép lại binary & cấu hình từ `desk-pre-upgrade-backup/`.
4. **Hạ cấp schema DB khi cần (chỉ xóa bảng mới `customer_identity_links`):**
   - Chạy từ `bridge/`:
     ```powershell
     uv run alembic downgrade 0019_inbox_thread_indexes
     ```
   - Thao tác này giữ nguyên toàn bộ bảng hội thoại, tin nhắn, tác vụ, và lịch sử migration `0001`..`0019`. Chỉ khôi phục bản dump toàn phần nếu có hỏng dữ liệu ngoài phạm vi `0020`.
5. **Giữ `STOP_ALL=TRUE`** cho tới khi xác minh lại nguyên nhân, dọn/đối soát mọi task `UNCERTAIN`, và có xác nhận của owner trước khi thử canary lại.
