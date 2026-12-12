# INBOX-QA-20261129 — vòng 1

Chủ dự án yêu cầu Codex kiểm thử rồi giao Antigravity sửa lặp lại. Ưu tiên này thay thứ tự các task cũ docs/22. Không xóa/thay đổi các sửa đang có; working tree rất nhiều thay đổi của chủ dự án.

## Đã xác minh độc lập

- Bridge /health HTTP 200, catalog_stale=false, 100 SKU bán được. Không thay STOP_ALL hay bật worker.
- `uv run pytest -q tests/test_inbox_ux_fixes_v24.py tests/test_standalone_omnichannel_sync_and_r2.py tests/test_realtime_omnichannel_and_preapproved_post.py`: 12 passed, 1 warning.
- Inbox thật render được bằng Chrome headless riêng. Chỉ đọc; chưa gửi tin tới Facebook. Chrome người dùng port 9222 trả 404 /json/version và timeout WebSocket trong DevToolsActivePort, nên chưa kiểm E2E Facebook.
- Node repro `node tests/check_inbox_send_races.mjs`: FAIL Enter hai lần tạo 2 request; FAIL gửi A chậm rồi chuyển B xóa bản nháp B và ảnh B. Đây là actual handler của app.js, không network.
- Source handler AI gợi ý và set-handoff cũng dùng selectedConvId sau await, có nguy cơ response A áp sang B; cần regression xác nhận.
- UI gửi chỉ kiểm HTTP res.ok, trong khi human-reply trả ok=true cả khi chỉ tạo task; toast lại nói đã gửi và đồng bộ. Phải phân biệt queued/sent/blocked/uncertain, không báo thành công giả.
- Hội thoại test Long Nguyen có cặp tin ảnh/báo giá trùng lịch sử; AI trả câu hỏi vật liệu bằng template cấu hình và lộ `policy_v1.0`. Chưa xác định nguồn/race lịch sử; không xóa DB hay gộp tin theo nội dung vì khách có thể gửi lặp hợp lệ.

## Antigravity sửa vòng 1

1. Ghi RECEIVED INBOX-QA-R1 vào docs/23-inbox-live-qa.md. Sửa ít nhất hai lỗi đã tái hiện; khóa submit ở handler chứ không chỉ disabled button. Chụp recipient và draft/media khi submit, không xóa/ghi đè bản nháp/ảnh của khách khác hoặc nội dung người dùng gõ thêm trong khi chờ. Chặn gửi nhầm nội dung cũ khi đổi hội thoại; quản lý draft theo hội thoại bằng cách nhỏ nhất.
2. Chặn stale AI suggestion/handoff/CRM response ghi vào khách khác, dùng generation/recipient hiện có nếu phù hợp. Loading/error khi đổi khách không giữ stream/AI draft của khách trước rồi bật nút gửi ngay.
3. Hiển thị trạng thái gửi trung thực theo kết quả dispatcher/task, giữ UNCERTAIN không retry mù. Không tự tạo đường gửi khác, không bỏ STOP_ALL/account lock/CSRF/HUMAN_ACTIVE/truth guardrail. Nếu phạm vi API lớn, ưu tiên toast queued và phân biệt failure có sẵn; báo rõ phần chưa làm.
4. Giữ check Node của Codex chạy được, không làm yếu assert. Có thể sửa fixture để cấp biến mới do handler cần, nhưng không đổi kỳ vọng. Thêm check race AI và load error tối thiểu phù hợp code. Không framework/dependency mới.
5. Chạy checks gọn nếu được; ghi READY_FOR_REVIEW INBOX-QA-R1, file đổi, kết quả, hạn chế trong docs/23. Dừng source để Codex review. Không tự nhận vòng 2.

Không live sends, không tác động hội thoại khách thật, không đổi .env/secrets/quyền truy cập/DB vận hành/migration baseline, không bật/tắt worker hoặc global STOP_ALL, không commit/push, không subagent. Được đọc/sửa source và test offline. Thay đổi server đang chạy phải chờ review và chỉ restart đúng Bridge nếu cần.

## Tiêu chí các vòng tiếp theo

Nhận/gửi text đúng chiều, không trùng echo, giao nhận có trạng thái thật; gửi ảnh thật chứ không link nội bộ; unread/tìm kiếm/lọc; tags/notes/sale ownership và collision; AI draft/auto/human takeover; catalog truth; lỗi mạng/reconnect; desktop/mobile. Mỗi mục cần bằng chứng, không tuyên bố ngang Pancake từ số test offline.

## Findings cho vòng 2 — CHƯA GIAO

- `uv run pytest -q tests/test_inbox_qa_attachments.py`: FAIL, ảnh khách gửi không caption có mid hợp lệ bị bỏ qua (ingested_messages=0 thay vì 1). Test dùng SQLite fixture và URL ví dụ, không HTTP.
- Đã thêm và chạy ca `test_meta_rejected_image_must_not_report_success`: mock Meta trả ok=false/QA_IMAGE_REJECTED cho tin chỉ ảnh, worker vẫn ghi Task.SUCCEEDED. Đây là repro hành vi thật, không phải chỉ đọc source. Fixture đã flush đúng FK và không mạng.
- Đọc source worker Meta: biến `res_meta` khởi tạo thành công giả `meta_img_{task.id}`, kết quả `fb_page_send_messenger_image` bị bỏ qua, asset/URL thiếu bị continue rồi đánh SUCCEEDED. Cần test fake Meta lỗi/không URL/image-only/text thành công nhưng ảnh thất bại. Không retry cả task sau partial send; UNCERTAIN nếu không biết side effect, lưu trạng thái thật.
- Webhook echo ảnh không caption cũng bị skip trước khi HUMAN_ACTIVE takeover. Cần kiểm regression.
- Đã đọc đúng chat Long Nguyen trên Facebook bằng chrome-devtools-mcp `--autoConnect`: tin khách đòi giá 18tr5 còn chưa có câu trả lời sau khoảng 15 phút. Chưa gửi tin mới. Các lần kết nối sau có 403 hoặc không tìm thấy chat DOM; không vượt quyền hay thay cài đặt remote-debugging.
- Ảnh chụp Facebook cho thấy giờ 07:xx trong khi Bridge hiển thị 00:xx cho cùng sự kiện. Chưa xác định timezone dữ liệu hay format; cần test UTC/+07 trước khi sửa DB.
- Read-only DB: hội thoại test Long Nguyen vẫn AI_AUTO/READY, account ACTIVE, stop_flag=false, messenger_mode=AI_AUTO. Hai AI task gần nhất CANCELLED_STALE với `AI_HANDOFF_OR_FAIL:NO_SELLABLE_CATALOG_ITEMS`. Worker chỉ chuyển WAITING_HUMAN khi ai_out.need_handoff=true, không khi lỗi/không kho. Cần xử lý lỗi hiện rõ cho Sale, tránh im lặng mang nhãn AI tự động. Không suy kết luận kho hiện tại sai từ lỗi task quá khứ.
- `uv run pytest -q tests/test_inbox_qa_ai_errors.py`: FAIL thực tế, giả lập get_sellable_items=[] trên adapter fixture, worker giữ AI_AUTO thay WAITING_HUMAN. Test cho vòng 3, không thuộc R2.
- Full suite trước R1 hoàn tất: 358 passed, 9 skipped, 1 failed (chính test ảnh mới), 1 warning, 246.47s. Ruff PASS, Mypy PASS 65 files. Các checks chạy giữa lúc Antigravity sửa R1 nên cần check lại file đổi sau READY_FOR_REVIEW.

## Review giữa vòng 1 — 07:58 +07

CLI timeout 10 phút, conversation `1b3ed945-4f37-4043-ba70-853437e12f67` idle. Không tạo task song song. Node hai ca ban đầu hiện PASS. Chưa READY_FOR_REVIEW, còn cần:

- Submit handler hiện `accepted = res.ok && (!data || data.ok !== false)`: JSON lỗi/null không được coi accepted/queued rồi xóa draft. Yêu cầu data object hợp lệ, ok=true và delivery status rõ; nếu không xác định thì giữ draft và báo chưa xác nhận, không retry tự động.
- Không thêm nhiều `typeof helper === function` / fallback thuộc tính `__sendingConvIds` vào product chỉ để tương thích fixture tách handler. Fixture được phép cấp helper/Set mới, kỳ vọng hai ca giữ nguyên. Dùng helper thật cho test quan trọng nếu đủ gọn.
- Thêm tests AI stale/draft edited while pending/load error và API status trước READY_FOR_REVIEW. Không cần chạy full suite mỗi lần. Chạy node hai file, pytest inbox v24 + R7, ruff/mypy file đổi.
- Ghi READY_FOR_REVIEW và dừng. Test ảnh mới đang FAIL thuộc vòng 2, không claim full suite PASS.
