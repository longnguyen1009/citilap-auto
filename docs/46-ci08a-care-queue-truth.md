# CI-08A — chăm sóc sau bán đủ quyền, trạng thái xếp gửi trung thực

Chỉ bắt đầu khi docs/38 chọn sau CI-05A. Hiện đây là backlog đã có repro, không giao song song.

## Repro độc lập

`tests/test_ci08a_care_queue_truth.py`: **6 failed in 10.50s**, SQLite TEMP, không gọi mạng. `trigger_or_process_due_care_schedules` vẫn tạo AI task khi account AI_DRAFT/HUMAN_ONLY, conversation AI_DRAFT/WAITING_HUMAN hoặc SYNC_GAP. Ca đủ điều kiện tạo PENDING task nhưng schedule lập tức SENT.

## Scope tối thiểu

- Trong retention_and_qa.py, chỉ queue tự động khi account ACTIVE/không stop, messenger_mode AI_AUTO, conversation AI_AUTO và sync READY, STOP_ALL off. Đọc tươi Conversation/Account trước quyết định; không dùng identity map cũ. Giữ mặc định autonomous_send=False, đường nháp và nội dung chăm sóc hiện có.
- Queue thành công ghi QUEUED, không SENT. Không tự replay Task SENDING/UNCERTAIN/FAILED. Task idempotency key care:<schedule.id> giữ nguyên. Khóa/đọc tươi schedule trước xử lý, kiểm task cùng key để không tạo bản gửi thứ hai hoặc IntegrityError khi force/repeat; không thêm bảng/cột.
- UI retention trong ai_hub.html phải hiện QUEUED là đang chờ gửi, SENT chỉ dùng cho giao hàng có bằng chứng; không hiện unknown status thành Đã hủy. Cập nhật comment ORM nếu cần, không schema/migration.
- Giới hạn rõ: task này sửa eligibility/queued state; đối soát SENT theo dispatch và hủy pending task là CI-08B riêng. Không suy queue PASS là đã gửi thật. Không tự sửa lịch SENT/DB cũ.

## Kiểm chứng

- Giữ 6 reviewer cases. Bổ sung gọn STOP_ALL, stop/inactive, HUMAN_ACTIVE/BACKFILLING, stale Session khi account/conv bị đổi, gọi force hai lần chỉ 1 Task/Dispatch, default draft không queue. Positive AI_AUTO/READY vẫn queue đúng expected versions và không gọi transport.
- Tests mới trước; xanh rồi test_phase3_retention_and_qa_v23.py và regression followups/Director liên quan. Kiểm HTML QUEUED label bằng fixture/template hiện có, không cần framework mới. Ruff/Mypy các file đổi. Không full suite trong lượt Antigravity.
- Source dự kiến retention_and_qa.py + ai_hub.html + comment models.py nếu cần; một file test gọn. Không abstraction/service/config mới.

Ghi RECEIVED CI-08A / READY_FOR_REVIEW CI-08A vào docs/39 rồi dừng. Không secrets/.env/runtime DB/live sends/worker/account flags thật/restart/deploy/commit/push/dependency/migration/subagent. Không tự nhận CI-08B.

## Review bổ sung Codex — concurrent SQLite

Codex thêm `test_concurrent_care_force_creates_one_dispatch`: 8 Session độc lập cùng force 1 schedule, Barrier ở entrypoint; **1 failed, 13 deselected in 4.41s**, UNIQUE constraint failed: tasks.idempotency_key. Query FOR UPDATE không khóa trên SQLite; đọc cùng schedule SCHEDULED rồi cùng INSERT.

Cần serialize native trước đọc tươi schedule/conv, như no-op UPDATE Conversation pattern có sẵn trong followups.py, giữ thứ tự lock nhất quán. Không chỉ catch IntegrityError rồi trả ok giả, không process-local lock vì nhiều worker/process. Giữ root concurrency regression và 6 reviewer cases đầu. Kiểm cả source SQLite/PostgreSQL semantics, không tự claim PG thực thi nếu chưa chạy opt-in.

Review source lúc 01:57: bản begin_nested + except IntegrityError: expire(row); continue chưa đáp ứng yêu cầu. Nó nuốt cả IntegrityError khác khóa trùng, và đường nháp vẫn có thể cùng INSERT Message.source_id. Dùng native lock như trên cho cả draft/auto; bỏ savepoint/catch dư thừa khi đã serialize. Ưu tiên diff ngắn, không thêm exception scaffold.

Codex đã mở rộng concurrency regression thành auto=True/False: **1 failed, 1 passed, 13 deselected in 5.77s**. Ca draft 8 Sessions lỗi UNIQUE messages.channel_type, messages.account_id, messages.external_msg_id tại db.commit. Đây là repro thật cho nhận xét source trên, chưa nghiệm thu bản savepoint chỉ bao nhánh auto.
