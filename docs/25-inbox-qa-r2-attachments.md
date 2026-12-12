# INBOX-QA-R2 — nhận/gửi ảnh và kết quả một phần

## Codex nghiệm thu R1

- Đã đọc READY_FOR_REVIEW trong docs/23. Node send races 5 ca PASS, state races 3 ca PASS, R7 Node PASS.
- Pytest độc lập `tests/test_inbox_r1_status.py tests/test_inbox_ux_fixes_v24.py tests/test_r7_inbox_copilot_and_modal.py`: 14 passed, 1 warning, 12.09s. Không bị lỗi quyền ghi như sandbox Antigravity, nhưng test upload cũ nên dùng tmp_path để không tạo file mồ côi trong media vận hành.
- Ruff all app/tests PASS, Mypy 65 files PASS, node syntax PASS. git diff --check có 3 lỗi blank EOF trong file thay đổi từ trước (routes_autosale.py/models.py/app.css); không sửa lạc scope.
- Chrome headless riêng 1440/390: không pageerror, không tràn ngang, composer bật sau tải thành công. Chặn toàn bộ POST và HTTP ngoài localhost, không gửi thật. Chưa restart Bridge/chưa nghiệm thu live Facebook.

## Antigravity nhận R2

Ghi RECEIVED INBOX-QA-R2 trong docs/23, giữ mọi sửa R1 và sửa của chủ dự án. Chỉ R2 bên dưới, không tự nhận AI/timezone.

1. Hai repro thật trong `bridge/tests/test_inbox_qa_attachments.py` đang FAIL:
   - Meta webhook image không caption bị skip, ingested_messages=0.
   - Mock `fb_page_send_messenger_image` trả ok=false/QA_IMAGE_REJECTED, worker vẫn ghi SUCCEEDED.
   Giữ kỳ vọng test, sửa source. Không nới test cho PASS.
2. Nhận ảnh có/không caption và echo ảnh: lưu vào hội thoại, không mất mid/unread; cùng mid gửi lại idempotent. UI hiển thị ảnh hoặc liên kết ảnh rõ ràng, giữ caption, nội dung text dùng textContent; chỉ URL HTTPS an toàn, không javascript/data/file/private URL. Không tự fetch/download attachment URL trên server nếu chưa dùng cơ chế SSRF đã có. Với loại chưa hỗ trợ (audio/video/file), ít nhất placeholder rõ ràng để không nuốt tin im lặng. Không tự bật AI tư vấn nội dung ảnh vì chưa có vision. Echo ảnh external phải giữ takeover HUMAN_ACTIVE và hủy pending AI đúng contract hiện có; own echo không tạo trùng. Tận dụng schema hiện có, không sửa baseline.
3. Worker gửi ảnh: kiểm đủ asset + public URL trước side effect; đọc kết quả từng send; image-only phải có message_id thật từ Meta, không fake meta_img_task. Thiếu URL/asset hoặc Meta reject thì không SUCCEEDED. Nếu text/ảnh trước đã gửi thành công mà ảnh sau lỗi, ghi partial/UNCERTAIN và không tự retry toàn task. Timeout/exception sau gửi không biết kết quả phải UNCERTAIN. Giữ STOP_ALL, active account, AccountLock/fencing và authorize_dispatch. Không đổi connector safety thành đường gửi riêng.
4. Tests offline ngắn cho: captionless+caption+duplicate mid+ảnh echo takeover; image success+reject+missing URL+partial send+timeout. Có thể gộp vào file test mới đang có. Test upload cũ v24 dùng tmp_path/monkeypatch MEDIA_LIBRARY_DIR để không ghi data/media_library thật.
5. Chạy tests file đổi + standalone R2 + v24 và Node races hiện có. Ruff/mypy file đổi, JS syntax. Không cần full suite giữa lượt. Ghi READY_FOR_REVIEW INBOX-QA-R2, file đổi, checks, hạn chế vào docs/23 rồi dừng.

Giới hạn: không live sends, không bật/tắt worker hay STOP_ALL toàn cục, không đổi .env/secrets/quyền/DB vận hành, không migration baseline, không commit/push/dependency/subagent. Không xóa tin trùng lịch sử. Codex sẽ review và giao vòng kế tiếp.
