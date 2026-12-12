# INBOX-QA-R3 — lỗi AI không được để khách chờ im lặng

ĐÃ GIAO sau Codex nghiệm thu R2. Chỉ thực hiện R3 bên dưới.

Codex nghiệm thu R2: 9 pytest ảnh/echo/standalone PASS; 18 pytest inbox/R1/R7/realtime PASS; Node send races 5, state races 4, R7 PASS; Ruff app/tests PASS, Mypy 65 files PASS, JS syntax PASS. Review source xác nhận không fake image message_id, kiểm kết quả từng phần, UNCERTAIN khi partial/timeout. Ca độc lập secondary image echo của Codex PASS. Chưa live Facebook, chưa restart Bridge.

## Repro / bằng chứng

- Read-only hội thoại test Long Nguyen: AI_AUTO/READY, account ACTIVE, stop_flag=false, messenger_mode=AI_AUTO. Task AI cuối CANCELLED_STALE, error `AI_HANDOFF_OR_FAIL:NO_SELLABLE_CATALOG_ITEMS`, chat vẫn hiện AI tự động, câu khách chưa có phản hồi. Không sửa DB để che lỗi.
- `uv run pytest -q tests/test_inbox_qa_ai_errors.py`: FAIL, mock catalog.get_sellable_items=[] thì sau worker hội thoại vẫn AI_AUTO thay WAITING_HUMAN. Test offline, không HTTP.
- Source worker chỉ handoff khi ai_out.need_handoff=true, không khi provider lỗi/no catalog/guardrail reject. Cần fail-closed khi gửi thương mại đồng thời báo Sale xử lý, không bật fallback heuristic âm thầm.
- Render product khi warranty_note trống lộ `BH theo policy_v1.0` cho khách (đã thấy trên Facebook). Không có chính sách cụ thể thì dùng câu cần xác nhận hoặc bỏ mục bảo hành trống; không tự bịa số tháng hay dùng LLM tạo chính sách.

## Phạm vi dự kiến

1. Khi AI_AUTO không chuẩn bị được câu trả lời (no sellable catalog/provider/schema/guardrail), ghi trạng thái lỗi an toàn, chuyển đúng hội thoại sang WAITING_HUMAN + unread để Sale thấy. Không tạo tin thương mại không kiểm chứng, không retry task bị hủy/UNCERTAIN, không auto-send lời xin lỗi bằng đường riêng. Lỗi AI_DRAFT cũng hiện rõ cho người dùng, không hiển thị nháp cũ như mới thành công.
2. Recheck handoff/context sau LLM và chỉ chuyển trạng thái nếu task vẫn ứng với phiên bản đang xử lý. Không ghi đè HUMAN_ACTIVE/hội thoại có tin mới khi provider trả chậm. Tận dụng lifecycle và cancel pending hiện có. Không tăng phạm vi gửi hay quyền account.
3. Bỏ policy version khỏi nội dung bảo hành gửi khách nhưng giữ fingerprint/audit version nội bộ. Catalog giá/spec/battery/stock giữ nguyên contract.
4. Tests ngắn: no catalog (ca Codex), provider fail, stale/human takeover trong lúc AI chờ, guardrail fail, nhánh success không bị hỏng; warranty_note có/trống không leak version hay bịa policy.
5. Chạy tests liên quan, ruff/mypy file đổi, Node checks nếu JS đổi. Ghi READY_FOR_REVIEW INBOX-QA-R3 trong docs/23 và dừng. Không làm timezone/CRM feature thêm trong lượt.

Giữ AGENTS.md, mọi sửa R1/R2 và của chủ dự án. Không .env/secrets/migration baseline/DB vận hành/live sends/worker/commit/push/dependency/subagent.
