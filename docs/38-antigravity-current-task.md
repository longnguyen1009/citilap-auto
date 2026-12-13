# Công việc cần xác minh sau hai phiên cải tiến

**13/12/2026** · [Kế hoạch tổng hợp](55-citilap-auto-roadmap.md) · [Kiểm thử và các lỗi còn mở](57-upgrade-verification.md)

Việc ưu tiên tiếp theo là tái hiện bốn ca lỗi CI-04F trong môi trường cách ly. Kiểm tra tham số của hàm khóa và quyền HTTP trước khi đánh giá khả năng định tuyến. Giữ nguyên các rào chắn gửi, không dùng tin thật làm phép thử. Tiếp đó đối chiếu các lỗi còn lại và kiểm tra PostgreSQL trước khi mở rộng. Đây là danh sách đề xuất, chưa có biên nhận đang triển khai.

## Lịch sử giao việc CI-04F

CI04E đã nghiệm thu: root send-races8/state9/R7/polling/draft recovery/JS syntax PASS, normal submit byte-unchanged. Chỉ triển khai docs/52-ci04f-connector-thread-routing.md sau 3 root regressions đỏ. Giữ các UI/backend/root fixes đã nghiệm thu; scope worker + routes_ops + test gọn. Ghi RECEIVED/READY_FOR_REVIEW CI04F docs/39 rồi dừng, không tự nhận direct HTTP guards hay full suite.

---

# Lịch sử CI-04E

Full Validation 2 đã PASS: 531 passed, 0 skipped, 1 warning in 612.07s; 173 frozen files không added/removed/changed. Container PG test riêng đã dọn đúng ID, DB vận hành giữ nguyên. CI04D audit đã nghiệm thu. Chỉ triển khai docs/51-ci04e-extended-reply-status.md bản mới nhất (bao gồm giữ nháp BLOCKED ở extended handler). Snapshot ci04e-baseline trong TEMP review. Giữ 5 checks submit thường, mở rộng harness hiện có; không backend/full pytest. Ghi RECEIVED/READY_FOR_REVIEW CI04E docs/39 rồi dừng chờ review.

---

# Lịch sử CI-04D (audit-only, source freeze)

CI-08C đã nghiệm thu root 50 scoped tests, Ruff toàn app/tests, Mypy70, JS syntax/send/state/R7/polling/draft recovery PASS. Root bắt đầu full validation SQLite + PostgreSQL test riêng. Chỉ làm docs/49-ci04d-post-retention-audit.md: KHÔNG sửa source/tests/migrations/config; chỉ docs/50 + RECEIVED/READY_FOR_REVIEW CI04D docs/39. Khi READY dừng; chưa nhận sửa tiếp đến khi root chốt full suite/hashes.

---

# Lịch sử CI-08C

CI-08B đã nghiệm thu root 9 tests PASS + Ruff/Mypy; điều kiện UPDATE task tại DB và native lock đúng scope. Chỉ triển khai docs/48-ci08c-care-delivery-status.md; root 5 failed/1 passed repro mới. Giữ projection chỉ đọc, scheduling history và root fixes CI08A. Ghi RECEIVED/READY_FOR_REVIEW CI-08C rồi dừng. Không full suite/task khác.

---

# Lịch sử CI-08B

CI-08A-C1 đã nghiệm thu gồm reviewer fix giữ dữ liệu caller (3 nhánh skip commit thay rollback). Root 32 tests PASS, Ruff toàn app/tests, Mypy70 PASS. Chỉ triển khai docs/47-ci08b-care-cancel-dispatch.md; 2 failed/2 passed repro mới đã có. Giữ CI08A/root fixes, không tự sửa đối soát trạng thái care (CI08C), không full suite. Ghi RECEIVED/READY_FOR_REVIEW CI-08B rồi dừng chờ review.

---

# Lịch sử CI-08A-C1

CHANGES_REQUESTED CI-08A-C1: đọc review cuối docs/46. Root mở rộng race 8 Sessions cho cả auto/draft: 1 failed, 1 passed, 13 deselected in 5.77s; draft lỗi UNIQUE messages. Bản savepoint/catch không đạt serialize SQLite. Dùng native no-op UPDATE như followups.py trước đọc tươi, bỏ catch IntegrityError dư thừa/nuốt lỗi; giữ 15 cases hiện tại. Test mới trước rồi regression scoped/Ruff/Mypy, không full suite. Ghi RECEIVED/READY_FOR_REVIEW CI-08A-C1 rồi dừng. Chưa nhận CI08B.

---

# Lịch sử CI-08A

CI-05A đã nghiệm thu: root 12 + 37 tests PASS, Node state-races 9 PASS; diff đúng scope, reviewer functions giữ nguyên. Chỉ triển khai docs/46-ci08a-care-queue-truth.md sau 6 repro đỏ độc lập. Ghi RECEIVED/READY_FOR_REVIEW CI-08A rồi dừng chờ review, không tự nhận CI-08B hoặc task khác. Không full suite.

---

# Lịch sử CI-05A

CI-02C-C1 đã nghiệm thu, gồm reviewer fix không echo HTTP500 body; root 39 tests PASS, Ruff/Mypy70 PASS. Chỉ triển khai docs/45-ci05a-handoff-account-scope.md. Ghi RECEIVED/READY_FOR_REVIEW CI-05A và dừng. Giữ 4 reviewer tests mới và mọi dirty work. Không full suite hay task khác.

---

# Lịch sử CI-02C-C1

CHANGES_REQUESTED CI-02C-C1: Codex review bản READY CI-02C, 15 tests đầu PASS độc lập nhưng 4 ca bổ sung FAIL (4 failed, 15 passed in 25.76s). Chỉ sửa tiếp CI-02C theo phần review cuối docs/44. Ghi RECEIVED/READY_FOR_REVIEW CI-02C-C1 và dừng, chưa nhận task mới. Giữ toàn bộ 19 ca hiện tại.

# Lịch sử CI-02C

Full validation bản nền sau CI-01-C1/CI-02A/CI-02B-C1 đã PASS: 453 passed, 0 skipped, 1 warning. CI-04A audit đã được review; Codex tái hiện 5 lỗi Pancake, chọn CI-02C theo `docs/44-ci02c-pancake-send-certainty.md`. Chỉ triển khai task đó, ghi RECEIVED/READY_FOR_REVIEW CI-02C và dừng chờ review. Không tự nhận CI-02D. Các mục dưới là lịch sử.

---

# Lịch sử task CI-04A

CI-02B-C1 đã được Codex nghiệm thu scoped, xem docs/39. Chỉ triển khai `docs/42-ci04a-next-feature-audit.md`: đọc/source audit và ghi docs, KHÔNG sửa source/tests. Codex đang chạy full suite SQLite + PostgreSQL test riêng; cần source đứng yên. Ghi RECEIVED/READY_FOR_REVIEW CI-04A, chờ Codex chọn task sửa tiếp. Các mục dưới là lịch sử.

---

# Lịch sử task CI-02B

## CHANGES_REQUESTED CI-02B-C1 — thu gọn fail-closed

Codex review thấy các handler/validator mới resolve/decrypt/query account/thread rồi cuối cùng luôn blocked mọi raw tool. Đây là scaffold không cần tồn tại. Không nghiệm thu bản nhiều trăm dòng này dù 62 tests xanh.

- Giữ thiết kế chặn raw sends, nhưng chặn sớm bằng một nhánh cho meta_page_reply_or_post/zalo_send_message_safe/pancake_reply_safe sau validation/STOP_ALL hiện có. Trả ok=false, delivery_status=blocked, error ổn định và recommended_workflow thật. Không đọc connection/credential/account/thread khi mọi trường hợp đều bị chặn.
- Xóa toàn bộ resolver/validator/handler mới chỉ phục vụ unconditional denial; bỏ imports không còn dùng và raw dispatch branches. Không đụng các worker/connector hoặc thay đổi guard đang có. Không xây khả năng future dispatch chưa được triển khai.
- Trong TOOL_SCHEMAS mô tả rõ raw tool bị chặn, hướng sang draft/guarded workflow; không hứa trực tiếp gửi trong FULL_AUTO. Giữ API tool-name nếu cần compatibility, không tạo config cờ bật đường unsafe.
- Giữ nguyên reviewer test đầu tiên và mọi kỳ vọng không send/không HUMAN task/approval-cycle không delivered giả. Tests mới của chính CI-02B có thể rút gọn thành parameterized cases kiểm behavior blocked, tránh hàng trăm dòng fixture chỉ để assert mã lỗi chi tiết do helpers vừa thêm. Không nới test cũ trước CI-02B.
- Chạy test mới trước, regression scoped đã chọn khi xanh, Ruff/Mypy. Ghi RECEIVED CI-02B-C1 và READY_FOR_REVIEW CI-02B-C1 vào docs/39; báo ngắn rồi dừng. Không full suite.

Chi tiết review nằm cuối docs/41. Giữ mọi invariant và dirty work, không secrets/runtime DB/live sends/restart/deploy/commit/push/subagent.

CI-02A đã được Codex nghiệm thu scoped, xem docs/39. Chỉ triển khai `docs/41-ci02b-director-outbound-safety.md`. Ghi RECEIVED CI-02B và READY_FOR_REVIEW CI-02B vào docs/39, dừng source chờ review. Các mục dưới là lịch sử. Chạy test mới trước, xanh rồi mới regression liên quan; không full suite trong lượt.

---

# Lịch sử task CI-02A

CI-01-C1 đã được Codex nghiệm thu scoped, xem docs/39. Chỉ triển khai `docs/40-ci02-zalo-uncertain-send.md`. Ghi RECEIVED CI-02A và READY_FOR_REVIEW CI-02A vào docs/39, dừng source chờ review. Các mục CI-01 dưới là lịch sử, không chạy lại. Toàn suite sẽ kiểm sau các sửa safety, chưa claim PASS.

---

# Lịch sử task CI-01

## CHANGES_REQUESTED CI-01 — review sau báo cáo audit-only

Codex chưa nghiệm thu. Antigravity đã phát hiện đúng file-profile isolation thiếu; đây thuộc task an toàn kiểm thử, sửa ngay trong CI-01:

- Isolate các thư mục ghi runtime (profiles/media/spec-cards/brains/connectors) trước app imports trong conftest, cùng SQLite TEMP root. Giữ settings và singleton supervisor/cache khớp thư mục tạm; autouse per-test có thể tăng isolation nhưng không bỏ global fallback. Không chạm thư mục thật. Giữ reference riêng engine test để cleanup dispose đúng engine, không đóng engine vận hành/thay thế của caller.
- Reviewer đã mở rộng test_offline_database_isolation.py để sentinel dirs bên cạnh DB không bị ghi. Giữ assertions; chạy xác nhận đỏ trước sửa, xanh sau sửa.
- Fix check_inbox_list_polling.py fixture chọn đúng pollInboxRealtime hiện dùng 4000ms; không đổi nhịp production để chiều test. Giữ đầy đủ assertions filtered list/draft/media/overlap/error, không xóa coverage. Có thể chọn theo callback name thay magic number nếu gọn.
- Full pytest độc lập Codex đã INTERRUPTED bằng Ctrl+C sau >84% khi xác nhận rủi ro ghi file profile, chưa có summary; không claim full PASS. Không chạy lại full trong lượt sửa. Chỉ sentinel pytest, browser list/draft, Node send/state/R7, Ruff file đổi. Source production giữ nguyên; không sửa Zalo CI02.
- Ghi RECEIVED CI-01-C1, file đổi/checks/finding và READY_FOR_REVIEW CI-01-C1. Báo ngắn, dừng source. Không cần xin xác nhận thường lệ.

Đọc AGENTS.md và docs/37-continuous-improvement-plan.md. Chủ dự án yêu cầu Codex giao việc tuần tự, Antigravity làm, chờ Codex review rồi mới task sau. Tài liệu này thay task cũ docs/22, docs/24 trong đợt 2026-12-10; không xóa lịch sử.

Ghi `RECEIVED CI-01` trong docs/39-continuous-improvement-progress.md trước khi làm. Chỉ CI-01. Không tự nhận CI-02, không subagent.

1. Rà source R11/R12 có sẵn: bridge/app/web/static/app.js (draft sessionStorage), bridge/tests/conftest.py, test_offline_database_isolation.py và browser checks draft/list polling. Codex đã chạy sentinel 1 PASS, draft recovery PASS, Node send5/state9 PASS. Không viết lại phần đã đúng. Kiểm tra còn đường startup/fixture nào dùng operational DB, cách cleanup và explicit PostgreSQL opt-in.
2. Chạy baseline offline đầy đủ và checks theo AGENTS.md bằng dependency sẵn có. Trước pytest đặt DATABASE_URL process-local tới SQLite file trong thư mục tạm mới, AI_PROVIDER_MODE=heuristic_fallback, tuyệt đối không đọc/in credential hoặc dùng DB vận hành. Không sửa .env. Nếu quyền chạy lệnh bị chặn, ghi chính xác NOT RUN; không đổi mode/quyền hoặc né chặn, Codex sẽ chạy.
3. Nếu phát hiện lỗi thuộc cách ly DB/khôi phục nháp, tái hiện bằng test nhỏ rồi sửa diff tối thiểu. Lỗi baseline ngoài phạm vi chỉ ghi file/test/error vào báo cáo để Codex chọn task sau; không mở rộng sửa hàng loạt, không giảm assertion/skip/xfail để xanh.
4. Ghi file đổi, command/exit/kết quả/thời lượng, baseline fail/skip, giới hạn chưa live và `READY_FOR_REVIEW CI-01` trong docs/39. Nếu không cần sửa source, báo audit-only là hợp lệ. Dừng sửa và trả báo cáo; chờ Codex.

Giữ dirty work hiện có và mọi invariant AGENTS.md. Không commit/push/deploy/restart, .env/secrets/DB vận hành, thay worker/STOP/account flags, live sends, dependency mới, sửa baseline migrations 0001/0002. Không dùng các tài liệu lịch sử làm lý do tự chạy outbound.
