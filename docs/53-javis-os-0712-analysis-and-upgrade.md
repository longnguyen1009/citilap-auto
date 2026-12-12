# Phân tích Javis OS `0.712.6` & Lộ trình Tích hợp vào CitiLap Auto

> **Ngày phân tích:** 2026-12-11
> **Nguồn đối chiếu:** `C:\Users\Admin\Desktop\javis-os` (git commit `838ea70c`, phiên bản `0.712.6`) vs `c:\Users\Admin\Desktop\citilap-auto`.

---

## 1. Phân tích các điểm mới quan trọng trong Javis OS (từ `0.708.1` → `0.712.6`)

Qua phân tích `CHANGELOG.md` và mã nguồn `server/` trong bản cập nhật mới nhất của **Javis OS (`0.712.6`)**, các thay đổi nổi bật tập trung ở 5 trụ cột:

1. **Đa nhà cung cấp Cloud AI & An toàn tài khoản (`0.709.0`, `0.709.1`, `provider_presets.py`, `model_routing.py`, `turn_lead_in.py`):**
   - **Cầu dao khóa tài khoản (Lock Breaker):** Khi nhà cung cấp trả về lỗi khóa tài khoản / vi phạm ToS (`401`/`403`, *"disabled in this account for violation of Terms of Service"*) hoặc cạn quota, Javis OS ngắt ngay thẻ đó ở mọi đường gọi (chat, chatbot, workflow, dictation, vision) và tự chuyển sang thẻ kế tiếp theo thứ tự ưu tiên — **chỉ tin lỗi từ engine/HTTP**, tuyệt đối không để tin nhắn khách hàng dụ làm ngắt thẻ. Chủ shop quyết định lúc nào mở lại thẻ.
   - **One-tap Provider Presets (`provider_presets.py`):** Gom toàn bộ các nhà cung cấp AI tương thích OpenAI / Anthropic (Gemini, ChatGPT/OpenAI, Claude/Anthropic, OpenRouter, DeepSeek, Grok, Kimi Code, GLM Coding Plan, Qwen, MiniMax, Mistral, Cerebras, Together, Fireworks, NVIDIA NIM, Hugging Face, MiMo) vào 2 gateway chuẩn thay vì nhân bản code cho từng hãng.
   - **Lọc câu dẫn trước khi gọi tool (`0.712.5` — `turn_lead_in.py`, `#2255`):** Cắt bỏ đoạn model tự viết trước khi gọi công cụ (`<= 280` ký tự, ví dụ *"Để em kiểm tra kho..."*) để khách chỉ nhận câu trả lời thật sau khi tra cứu xong.

2. **Zalo Cá nhân (`javis-zalo` `v1.16.0`) & Zalo OA (`zalo_oa_bot.py`):**
   - **Zalo Personal QR hardening (`0.712.5`, `#2238`):** Tái sử dụng phiên QR đang chạy khi người dùng mở lại hộp thoại, đọc fallback ảnh QR/account từ thư mục phiên nếu CLI chưa flush JSON stdout, dọn sạch thư mục phiên hỏng/hủy/trùng để tránh rác, và báo rõ nguyên nhân stderr nếu Zalo không trả QR.
   - **Zalo Group Photos, Multi-image & PDF (`0.708.1`–`0.708.2`):** Pin `javis-zalo v1.16.0` khôi phục đọc ảnh nhóm Zalo, gom nhiều ảnh liên tiếp (20s) thành 1 lượt trả lời, đọc PDF/vị trí/sticker gửi đầu cuộc chat.
   - **Khớp tên an toàn (`0.689.6`):** Phân tách `exact` / `word` / `partial` để nhắn `"Quý"` không bao giờ gửi nhầm sang `"Quỳnh"`.
   - **Zalo OA (`zalo_oa_bot.py`):** Cơ chế `TokenKeeper` khóa theo kết nối để xoay vòng `refresh_token` dùng 1 lần một cách nguyên tử, xác thực `X-ZEvent-Signature` (`app_id + body + timestamp + oa_secret`), chia chunk <= 2000 ký tự, dịch mã lỗi Zalo (`-213`, `-230`, `-216`).

3. **Messenger Fanpage (`0.705.0`–`0.712.6`, `messenger_bot.py`, `chatbot_runtime.py`):**
   - **`MetaClock` bù lệch giờ máy chủ (`0.712.2`, `#2243`):** Đọc header `Date` từ phản hồi Graph API, lấy trung vị 5 mẫu gần nhất để quy đổi tuổi sự kiện webhook về giờ của Meta — tránh việc máy chủ nhanh giờ khiến bot coi mọi tin mới của khách là tin trễ và im lặng; đồng thời cảnh báo NTP trên thẻ bot nếu lệch > 5 phút.
   - **Đối chiếu tin nhắn bị lỡ (`0.711.0`, `#2229`):** So sánh inbox thực tế trên Page với Hộp thư nội bộ để phát hiện tin khách bị lỡ webhook và đưa vào Hộp thư an toàn (không để bot tự trả lời tin cũ).
   - **Nhường nhân viên 1 chiều (`0.705.1`, `#2186`):** Chỉ coi tin phản hồi từ Page là auto-reply khi nó đến *sau* tin khách trong `[ -2s, +10s ]`, tránh việc khách nhắn lại nhanh sau nhân viên khiến bot chen ngang.
   - **Gửi tin riêng trước bình luận công khai (`0.705.0`, `#2169`) & gắn tên người bình luận (`0.688.0`).**

4. **Vận hành & Cộng tác (`0.704.0`–`0.712.3`):**
   - **Nút bấm tương tác trên Telegram (`0.711.0`, `#2229`):** Duyệt/Sửa/Bỏ ngay trên Telegram thay vì gõ lại.
   - **Webhook chạy thẳng công cụ (`0.711.0`, `#2229`):** Không qua AI nên 0 tốn token và phản hồi tức thì cho sự kiện có cấu trúc.
   - **Thẻ "Cần bạn" / "Đang chờ" hành động trực tiếp (`0.712.0`, `#2230`)** trên bảng công việc của AI.
   - **Playwright hỗ trợ Edge fallback trên Windows (`0.712.5`, PR #2254).**
   - **Pancake bật/tắt AI theo từng cuộc chat (`0.712.5`, `#2256`).**
   - **Tự học chỉ chạy khi chủ chat, bỏ qua hội thoại chatbot khách (`0.704.0`, `#2161`)** & **`javis_wiki` tìm đúng đoạn (`0.692.0`)**.

---

## 2. Bảng đối chiếu Javis OS `0.712.6` vs CitiLap Auto (Trước & Sau đợt nâng cấp này)

| Nhóm tính năng | Javis OS `0.712.6` | CitiLap Auto (Trước) | CitiLap Auto (Sau nâng cấp này) |
|---|---|---|---|
| **Cloud AI Đa nhà cung cấp** | Gemini, ChatGPT, Claude, OpenRouter, Grok, Presets + Fallback order | Chỉ `9Router` / `Dify` / `Heuristic` | **Đã tích hợp** `app/ai/providers.py`: `cloud_ai` hỗ trợ Gemini, ChatGPT/OpenAI, Claude (Anthropic `/v1/messages` + tool-use), OpenRouter, DeepSeek, Grok & 15 Presets |
| **Cầu dao khóa tài khoản AI** | Ngắt thẻ khi 401/403/quota, không tin text khách | Chưa có | **Đã tích hợp** `ProviderCircuitBreaker` trong `app/ai/providers.py` + UI nút "Mở lại thẻ" tại `/settings` |
| **Lọc câu dẫn trước tool (`turn_lead_in`)** | Cắt đoạn `<= 280` ký tự trước tool call | Chưa có | **Đã tích hợp** `TurnText` & `strip_bot_lead_in` trong `app/ai/providers.py` |
| **Zalo Cá nhân (QR & Khớp tên)** | `javis-zalo v1.16.0`, reuse QR, watch folder, dọn rác, match an toàn | Đã có `v1.16.0`, thiếu reuse QR/watch folder/dọn rác/name matcher | **Đã nâng cấp** `app/connectors/zalo_mcp.py`: reuse phiên QR sống, `_qr_watch_folder_worker`, `_qr_drain_stderr_worker`, dọn thư mục lỗi, `zalo_resolve_thread_by_name_safe` |
| **Zalo OA (2 chiều)** | OAuth v4 + `TokenKeeper` xoay refresh token + gửi `/v3.0/oa/message/cs` | Chỉ có OAuth v4 + nhận webhook, chưa có gửi 2 chiều & xoay token | **Đã nâng cấp** `app/connectors/oa_tiktok.py` & `worker.py`: `ZaloOATokenKeeper`, `refresh_zalo_oa_access_token`, `zalo_oa_send_message`/`image`, xác thực chữ ký v3/v4 chuẩn |
| **Messenger Fanpage** | `MetaClock` NTP skew, audit tin lỡ, staff-yield 1 chiều | Có Webhook + Polling + Takeover, chưa bù lệch giờ & đối chiếu tin lỡ | **Đã nâng cấp** `app/connectors/meta_graph.py`: `META_CLOCK`, `is_meta_event_late`, `is_channel_auto_reply`, `audit_meta_page_missed_messages` + `/reconcile` |
| **Telegram / AI Hub / Browser / Wiki** | Nút bấm Telegram, Direct Webhook Tool, Edge fallback, `javis_wiki` | Đã có `TelegramNotifier` text, Playwright Chrome, Brain search | **Đề xuất triển khai tiếp theo** ở Mục 3 bên dưới |

---

## 3. Đề xuất các cải tiến tiếp theo từ Javis OS áp dụng vào CitiLap Auto

Sắp xếp theo mức độ tác động thực tế cho vận hành bán laptop tại CitiLap:

### Ưu tiên P1 — Tác động cao, ít rủi ro
1. **Nút bấm tương tác trên Telegram cho AI Director (`0.711.0`, `#2229`):**
   - Hiện `AI Sales Director` tạo quyết định `PROPOSED` và gửi cảnh báo Telegram dạng text, chủ shop phải mở Web UI `/ai-hub` để bấm Duyệt.
   - **Đề xuất:** Thêm `inline_keyboard` (`[✅ Duyệt chạy ngay]` / `[❌ Bỏ qua]`) + webhook/long-poll callback handler để chủ shop duyệt quyết định follow-up hoặc gửi Spec-Card ngay trên điện thoại qua Telegram.
2. **Thẻ "Cần bạn" & "Đang chờ" thao tác trực tiếp tại AI Hub & Inbox (`0.712.0`, `#2230`):**
   - Hiển thị rõ quyết định đang kẹt gì (`HUMAN_ACTIVE`, `PROPOSED`, `UNCERTAIN`), lý do chờ, thời gian đã chờ, và nút hành động 1 chạm ngay trên thẻ thay vì mở modal.
3. **Playwright tự fallback sang Microsoft Edge trên Windows (`0.712.5`, PR #2254):**
   - Trong `bridge/app/supervisor/__init__.py`, nếu máy Windows không cài Chrome chuẩn mà có sẵn Edge (`channel="msedge"`), tự fallback thay vì báo lỗi thiếu trình duyệt.

### Ưu tiên P2 — Tối ưu chi phí token & độ chính xác đa kênh
4. **Pancake bật/tắt AI theo từng cuộc chat (`0.712.5`, `#2256`):**
   - Cho phép gạt `"A.I. ở đây"` độc lập trên từng hội thoại Pancake (TikTok/FB) để không ảnh hưởng toàn Page khi có ca khách VIP cần Sale chăm riêng.
5. **Webhook chạy thẳng công cụ không qua LLM (`0.711.0`, `#2229`):**
   - Cho phép các rule webhook cố định (VD: đơn hàng mới từ web `citilap.vn`, khách điền form Google Form) gọi thẳng `reverse_matching` hoặc `zalo_oa_send_message` với 0 token AI.
6. **Tìm kiếm Second Brain theo từng mục chuẩn xác (`javis_wiki`, `0.692.0`) & Tách luồng Tự học (`0.704.0`, `#2161`):**
   - Nâng cấp `app/brain/vault.py` chỉ trả đoạn khớp nhất + đếm broken link/orphan note (~1500 ký tự thay vì nạp nhiều file), và đảm bảo bộ học tự động chỉ học từ hội thoại chốt đơn của Sale/Chủ shop, không học nhầm văn phong nháp của bot.
7. **Tự động điều hướng `TurnText` (`strip_bot_lead_in`) vào luồng AI Reply stream/multi-step:**
   - Khi mở rộng `AI Sales Director` hoặc `MessengerAIConsultant` sang agent đa bước có gọi tool kiểm kho, luôn bọc câu trả lời qua `strip_bot_lead_in` để khách không bao giờ nhận dòng trung gian *"Để em kiểm tra kho ạ"*.
