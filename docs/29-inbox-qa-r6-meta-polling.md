# INBOX-QA-R6 — Meta polling không ngang webhook

Người dùng yêu cầu tiếp tục vòng QA. R1–R5 đã nghiệm thu offline (382 passed, 9 skipped; Ruff/Mypy/JS PASS). Restart Bridge bị tool từ chối `blocked by policy`, PID 16448 vẫn chạy backend cũ. KHÔNG được tự restart hoặc dùng công cụ khác để vượt rejection.

Repro Codex `uv run pytest -q tests/test_inbox_qa_polling.py`: **3 FAIL**:

1. Polling bỏ tin ảnh không caption dù Graph có attachment; source không request attachments và `if not mid or not text: continue`.
2. `created_time=2026-11-28T10:15:00+0000` bị lưu thời gian sync hiện tại, sai lịch sử/thứ tự/inbox.
3. Sale nhắn trực tiếp Facebook, miss webhook: polling ingest outgoing nhưng hội thoại vẫn AI_AUTO và task AI PENDING, có thể AI chen trả lời.

Yêu cầu sửa nhỏ trong nhánh polling Meta, tái dùng helper an toàn đang có:

- Request đúng Graph fields cho attachment; chuẩn hóa Graph attachment shape (image_data/file_url/mime_type) thành biểu diễn safe HTTPS/placeholder hiện có. Captionless ảnh phải hiển thị; audio/video/file unsupported có placeholder. Không fetch URL đính kèm, không suy đoán vision hoặc kích AI trên attachment. Có caption vẫn lưu caption.
- Parse created_time về UTC bằng stdlib; xử lý offset/naive/lỗi không crash hoặc làm mất tin (fallback có chủ ý khi thiếu/lỗi). Không rewrite lịch sử DB đã lưu. Nếu xử lý timestamp webhook cùng helper nhỏ là cần thiết, thêm test và nêu rõ, không refactor lớn.
- Outgoing poll mới phải phân biệt own echo (local mid/sent_meta_message_ids) và external Sale. Own echo không duplicate hoặc takeover; external reply chuyển HUMAN_ACTIVE, tăng version, clear draft/cancel pending AI bằng quy tắc hiện có. Không đổi UNCERTAIN hay retry lịch sử. Duplicate polling không tăng unread/handoff_version liên tục.
- Trong cùng batch, attachment/external Sale mới hơn không được để AI trả lời text cũ đã lưu trong map latest_customer_text. Ưu tiên an toàn khi thứ tự hoặc timestamp không rõ.
- Giữ 3 repro gốc, thêm checks ảnh caption/unsafe URL, lặp poll/dedup, own secondary image echo, text inbound thường còn kích AI, timestamp +07/lỗi. Không dùng mạng thật, fixtures SQLite/MockTransport.
- Chạy targeted pytest R6 + R2/echo + standalone/realtime, lint/type file đổi; ghi RECEIVED rồi READY_FOR_REVIEW INBOX-QA-R6 docs/23, dừng source để Codex review. Không tự nhận vòng mới.

Giữ AGENTS/user changes và mọi sửa R1–R5. Không .env/secrets/DB vận hành/live sends/worker restart/STOP_ALL/migration/dependency/commit/push/subagent. Không thao tác browser hoặc nhắn khách.
