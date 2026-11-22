# 01 - Kiểm chứng tính khả thi Facebook & Pancake

- **Phiên bản:** v0.5 (Vòng 4 — Đồng bộ ma trận Fanpage tách `PoC-4a`/`PoC-4b` theo R3-02)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Sổ bằng chứng nguồn công khai (Evidence Register — Giải quyết R1-07)

Mọi nhận định về khả năng nền tảng dưới đây đều tách bạch giữa **điều tài liệu chính thức chứng minh** và **điều còn `Unknown` / `Needs-validation`**:

| Mã | Khẳng định (Claim) | URL chính thức | Phiên bản / Ngày kiểm tra | Điều được chứng minh | Giới hạn & Phần còn `Unknown` |
|---|---|---|---|---|---|
| **EV-01** | Facebook Groups API đã bị gỡ bỏ hoàn toàn | https://developers.facebook.com/docs/graph-api/changelog/version19.0 | Graph API v19.0 (2026-11-21) | Deprecate từ 23/01/2024 và gỡ trên mọi phiên bản từ 22/04/2024 (`publish_to_groups`, `groups_access_member_info`). | Không có API chính thức nào cho Group; mọi giải pháp trình duyệt nằm ngoài điều khoản hỗ trợ của Meta. |
| **EV-02** | Meta Messenger Platform API chỉ hỗ trợ Fanpage, không hỗ trợ tài khoản cá nhân | https://developers.facebook.com/docs/messenger-platform | Messenger Platform Docs (2026-11-21) | Yêu cầu Page Access Token, quyền `pages_messaging`, định danh `PSID` và cửa sổ nhắn tin 24h. | Không có endpoint/webhook chính thức cho Messenger cá nhân. |
| **EV-03** | Chatwoot hỗ trợ Fanpage chính thức và cung cấp API Channel cho cầu nối custom | https://www.chatwoot.com/hc/user-guide/articles/1677839703-how-to-create-an-api-channel-inbox và https://www.chatwoot.com/hc/user-guide/articles/1677693021-how-to-use-webhooks | Chatwoot Docs (2026-11-21) | Chatwoot **không có connector sẵn** cho Messenger cá nhân, nhưng cho phép tạo API Channel để Bridge tự đẩy/nhận tin nhắn. | API Channel chỉ là lớp giao diện; không chứng minh được khả năng đọc/gửi Messenger cá nhân của Bridge. |
| **EV-04** | Pancake có tài liệu API & Webhook cho Fanpage | https://developer.pancake.biz/ | Pancake Docs (2026-11-21) | Có tài liệu REST API và Webhook cho Page. | **Unknown:** Chưa xác minh gói Pancake hiện tại của CitiLap có quyền bật API/Webhook không, giới hạn pagination/retention khi export lịch sử chat là bao nhiêu (cần PoC-5). |
| **EV-05** | Dify hỗ trợ self-host Docker và kết nối OpenAI-compatible API | https://github.com/langgenius/dify/blob/main/README.md | Dify README (2026-11-21) | Có thể tự host bằng Docker Compose và cấu hình model provider. | **Unknown:** Chưa kiểm chứng thực tế plugin Dify gọi 9Router (`127.0.0.1:20128/v1`) có hỗ trợ ổn định JSON structured output hay không (cần PoC-7). |

> [!WARNING]
> **Nguyên tắc an toàn:** Không coi tự động hóa trình duyệt ("Playwright có kiểm soát") là được Facebook cho phép. Gặp CAPTCHA, checkpoint hoặc yêu cầu 2FA/E2EE PIN bắt buộc **dừng ngay tài khoản và chuyển người xử lý**.

---

## 2. Ma trận tính khả thi theo kênh (Tóm tắt chuẩn hóa)

| Kênh / Nghiệp vụ | Phương thức chính thức | Phương án Bridge (Playwright) | Bằng chứng | Rủi ro tài khoản | PoC kiểm chứng | Phương án khi PoC KHÔNG ĐẠT |
|---|---|---|---|---|---|---|
| Đọc & tìm bài Group | Không có | Quét DOM theo lát cắt ≤ 15s | EV-01 | Cao | **PoC-1** | Người duyệt/copy link bài thủ công vào hệ thống để AI soạn nháp |
| Đăng bài & theo dõi duyệt Group | Không có | Composer web + kiểm tra trạng thái | EV-01 | Cao | **PoC-2** | AI soạn nội dung + ảnh, nhân viên copy đăng thủ công |
| Comment Group & đọc reply | Không có | Gửi comment có xác minh DOM | EV-01 | Rất cao | **PoC-3** | AI soạn nháp, nhân viên mở link bài bấm gửi thủ công |
| Messenger Fanpage | **Có** (Meta API qua Chatwoot + `cloudflared`) | Không cần | EV-02, EV-03 | Thấp | **PoC-4a** | Dùng thủ công trên Pancake / Meta Business Suite |
| Đăng bài Fanpage | **Có** (Meta Pages API trực tiếp từ Bridge) | Không cần | EV-02 | Thấp | **PoC-4b** | Đăng thủ công trên Meta Business Suite |
| Export lịch sử chat Pancake | **Có** (tùy gói Pancake) | Không cần | EV-04 | Thấp | **PoC-5** | Export CSV/JSON thủ công từ giao diện Pancake (nếu có) |
| Đồng bộ Messenger cá nhân 2 chiều | Không có | Tab Observer + Action Lock + API Channel | EV-02, EV-03 | Rất cao | **PoC-6** | **Lưu ý (R1-08):** Nếu connector *đọc* cũng không đạt thì **Copilot tự động cũng không khả thi** → phải chuyển sang nhân viên copy câu hỏi của khách dán vào công cụ AI để lấy gợi ý máy |

---

## 3. Vai trò của Pancake trong Topology thống nhất (R1-01)
- Trong topology mục tiêu (**Chatwoot + Dify + Bridge**), **Chatwoot** là Hộp chat chung chính (gồm cả Fanpage và các API Channel của tài khoản cá nhân).
- **Pancake** không chạy song song auto-reply với Chatwoot để tránh gửi đè tin nhắn; Pancake chỉ dùng để **export dữ liệu chat lịch sử** (PoC-5) và làm **kênh rollback thủ công** cho Fanpage khi cần.

---

## 4. Danh mục PoC chuẩn duy nhất (Giải quyết R1-08)

Tất cả các tài liệu khác chỉ dẫn chiếu mã `PoC-1`…`PoC-8` tại đây. **Chưa chạy bất kỳ PoC nào khi chưa có sự đồng ý của chủ shop.**

`PoC-8` là nhóm gồm `PoC-8a` (tích hợp/Stop/lease/restore), `PoC-8b` (tải 5 profile trước mở 5 TK), `PoC-8c` (tranh khóa AI Messenger trước Phase 2). Mốc bắt buộc theo ma trận file 08 §1; không dùng yêu cầu tải 5 profile hoặc AI Messenger để chặn pilot 1–2 TK Phase 1. Bằng chứng mỗi phần gồm tag/cấu hình, fixture/tải, log và kết quả pass/fail; chưa có bằng chứng chạy thực tại thời điểm review vòng 5.

> [!IMPORTANT]
> **Giới hạn suy rộng:** Kết quả chạy thử 48–72 giờ không gặp checkpoint chỉ là **bằng chứng mẫu ban đầu**, không chứng minh tài khoản sẽ ổn định dài hạn.

| Mã PoC | Giả thuyết kiểm chứng | Setup & Mẫu tải | Phép đo chính | Điều kiện ĐẠT (Pass) | Điều kiện KHÔNG ĐẠT (Fail) / Inconclusive |
|---|---|---|---|---|---|
| **PoC-1** | Bridge đọc bài mới từ Group ổn định theo lát cắt ≤ 15s | 1 TK test, 3 Group test, chu kỳ 20 phút trong **72 giờ** | Tỷ lệ chu kỳ đọc thành công, số lần checkpoint, thời gian mỗi lát quét | ≥ 95% chu kỳ thành công, 0 checkpoint, lát quét ≤ 15s | Checkpoint lặp lại hoặc DOM vỡ liên tục (`Inconclusive` nếu Group ít bài mới) |
| **PoC-2** | Bridge đăng bài Group có ảnh & nhận diện trạng thái duyệt | 1 TK test, 3 bài đăng trên Group test được phép | Tỷ lệ đăng đúng 1 lần, độ chính xác trạng thái Pending/Approved | 3/3 bài không trùng, xác minh được trạng thái | Đăng trùng hoặc bị chặn tính năng |
| **PoC-3** | Bridge gửi comment **`AI_AUTO`** (trên Group test được cấp phép) & phát hiện reply mới | 1 TK test, 10 comment tự động có Pre-send Catalog Check | 0 comment trùng, xác minh DOM sau gửi, 0 sai giá | 10/10 gửi đúng 1 lần, đúng giá Sheets, phát hiện reply trong 1 chu kỳ | Comment trùng, sai giá hoặc bị hạn chế comment |
| **PoC-4a** | Chatwoot kết nối Fanpage test qua Cloudflare Tunnel (chỉ nhận/gửi Messenger) | 1 Page test + Meta App + `cloudflared` | Độ trễ webhook, xác thực `X-Hub-Signature-256` | p95 nhận tin ≤ 8s, gửi thành công 100%, không mở UI ra Internet | Không qua được webhook HTTPS hoặc lỗi chữ ký |
| **PoC-4b** | Bridge đăng bài Fanpage độc lập qua **Meta Pages API** *(tách khỏi Chatwoot — R2-07)* | 1 Page test + Page Access Token riêng | Đăng text + ảnh, lấy `external_post_id` | 3/3 bài đăng thành công | Lỗi quyền `pages_manage_posts` |
| **PoC-5** | Kiểm tra gói Pancake CitiLap cho phép API/Export lịch sử chat (hoặc file text chủ shop cung cấp) | Tài khoản Pancake thật (chỉ đọc) / file text | Lấy được ≥ 100 hội thoại mẫu có đủ timestamp/người nói | Trích xuất & khử PII sạch 100% | Không có API → dùng luồng file text chủ shop cung cấp |
| **PoC-6** | Đồng bộ Messenger cá nhân 2 chiều vào Chatwoot API Channel (Phase 1 `HUMAN_ONLY`) & phát hiện người nhắn ĐT | 1 TK test chạy **48 giờ**, gồm kịch bản >20 tin offline & E2EE | p95 nhận tin ≤ 25s, 0 echo loop, backfill đủ >20 tin | 0 echo loop, 0 mất tin, 0 checkpoint | Mất tin do E2EE/backfill hoặc checkpoint → **trình chủ shop chốt giảm phạm vi, không tự coi là Đạt** |
| **PoC-7** | Chuỗi **Dify Workflow stateless** → 9Router (ChatGPT/Gemini/DeepSeek) + `CatalogAdapter` + Guardrail template | 30 câu mẫu tiếng Việt + 8 ca Decision Table (`06-ai-and-chat-learning.md` §2) | Tỷ lệ JSON hợp lệ, 8/8 kết quả đúng Decision Table (chặn 7 ca sai, cho qua ca ngân sách khách), đo đơn giá thực tế | ≥ 95% JSON hợp lệ, 8/8 đúng Decision Table, p95 ≤ 20s | Sai bất kỳ ca nào trong Decision Table hoặc lỗi gọi 9Router |
| **PoC-8** | Kiểm thử tích hợp **Chatwoot ↔ Bridge ↔ Dify** (dùng **Fake Transport** cho test lỗi & tải thật 5 profile trên PC shop) | Mô phỏng concurrency: race handoff, hết lease chưa reclaim, webhook lặp, sync gap, crash/restore backup cũ + mở 5 profile thật | RAM/CPU đỉnh trên PC shop; 0 gửi trùng trong mọi ca mô phỏng | RAM trong giới hạn máy; 100% pass các ca race/lease/restore quarantine | Hết RAM/OOM hoặc gửi trùng ở bất kỳ ca nào |
