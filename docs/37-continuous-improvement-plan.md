# CitiLap Auto — kế hoạch cải tiến liên tục

## Cập nhật ngày 13/12/2026

Hai phiên Hộp chat và Săn khách đã có mã tới Inbox V5.0 và Săn khách V4.5. Xem [đối chiếu từng mục CI-01–CI-12](55-citilap-auto-roadmap.md), [biên bản kiểm thử](57-upgrade-verification.md) và [lịch sử thực hiện](39-continuous-improvement-progress.md). Các mốc 531 ca đạt, nghiệm thu trước đây và quy tắc điều phối bên dưới thuộc đợt 10/12.

## Kế hoạch gốc

Ngày: 2026-12-10 (UTC+7). Chủ dự án giao Codex lập kế hoạch, giao Antigravity từng việc, chờ hoàn thành, review độc lập rồi giao tiếp. Không cần xác nhận thường lệ.

## Quy tắc điều phối

- Một task đang sửa source tại một thời điểm. Antigravity ghi `RECEIVED CI-xx`, triển khai đúng phạm vi, ghi `READY_FOR_REVIEW CI-xx` rồi dừng. Codex review diff so với snapshot trước task, chạy regression và ghi ACCEPTED hoặc CHANGES_REQUESTED.
- Không coi CLI exit 0 là nhận việc/xong việc. Cần biên nhận trong file và kết quả review thực tế. Nếu CLI/quota lỗi, ghi BLOCKED cùng lỗi; không báo đang chạy khi chưa có bằng chứng.
- Giữ mọi dirty work có sẵn; không reset/stash/clean/overwrite, commit/push, thay dependency, .env/secrets, dữ liệu vận hành, worker, STOP_ALL, live sends, deploy/restart. Giữ invariant AGENTS.md. Baseline migrations 0001/0002 bất biến.
- Tests dùng DB tạm riêng và mock network. Phân biệt kiểm source/offline, browser fixture, PostgreSQL và tích hợp live. Không suy offline PASS là live PASS.
- Backlog dưới là phạm vi rà soát và hoàn thiện, không phải khẳng định mọi mục đều thiếu. Đọc code/test hiện có trước, bỏ việc đã đủ; ưu tiên sửa lỗi tái hiện được, dùng native/stdlib/dependency sẵn có, diff nhỏ.
- Task tiếp theo được chọn theo lỗi thực tế; findings an toàn/chống mất dữ liệu chen trước tính năng mới. Chỉ tick xong sau nghiệm thu.

## Backlog ưu tiên

Đã nghiệm thu CI-01-C1 (cách ly test DB/files + polling), CI-02A (Zalo không gửi lại khi mơ hồ), CI-02B-C1 (Director raw outbound fail closed), CI-02C-C1 (Pancake receipt/UNCERTAIN), CI-05A (giữ trần quyền account), CI-08A-C1/B/C (care đủ quyền, chống race, hủy task chưa gửi, trạng thái theo receipt và UI). CI-04A/D audits đã hoàn thành, không sửa source ngoài task. Chi tiết từng lượt và giới hạn nằm trong docs/39.

Full validation 2 đã PASS trên source cố định sau chuỗi sửa: **531 passed, 0 skipped, 1 warning in 612.07s**, SQLite + PostgreSQL test riêng. 173 files không added/removed/changed trong lượt kiểm. Ruff toàn app/tests, Mypy70 và JS fixtures PASS; PG care race 3 PASS thực tế. Container test đã dọn đúng ID. Chưa live integration/deploy.

CI-04E đã nghiệm thu: gửi mở rộng giữ nháp/ảnh/banner khi bị chặn hoặc chưa xác nhận, toast đúng trạng thái; root send8/state9/R7/polling/draft recovery PASS. Hiện giao CI-04F routing connector theo docs/52 sau 3 repro đỏ mới; tiếp direct HTTP dispatch guards theo docs/50. Full531 là snapshot trước test routing mới, chưa claim toàn repo hiện xanh. Các nhóm dưới là phạm vi toàn dự án; nhật ký docs/39 tách source/test/browser fixture/PG/live.

| ID | Ưu tiên | Công việc | Điều kiện nghiệm thu |
|---|---|---|---|
| CI-01 | P0 | Chốt R11/R12 cũ: khôi phục nháp Inbox và cách ly DB kiểm thử; lập baseline test/lint/typecheck/JS hiện tại | Sentinel DB không đổi; browser nháp/send-race PASS; mọi lỗi baseline ghi chính xác, không che fail/skip |
| CI-02 | P0 | Rà mọi outbound: STOP_ALL, account ACTIVE/stop_flag, HUMAN_ACTIVE, lock/fencing, UNCERTAIN, partial-send | Regression qua entrypoint thật, không gửi khi bị chặn, không tự replay tình huống mơ hồ; sửa finding xác nhận |
| CI-03 | P0 | Đối chiếu Alembic head với ORM trên SQLite mới và DB đã create_all; bảo toàn upgrade/downgrade | Schema đủ bảng/cột/index/constraints; baseline không đổi; PostgreSQL opt-in báo riêng |
| CI-04 | P1 | Hoàn thiện Inbox: gửi/nhận text/ảnh, echo/dedup, trạng thái queued/sent/uncertain, mất kết nối | Test giả lập lỗi/partial send/reconnect, không mất nháp/đổi khách/gửi trùng; UI nói đúng trạng thái |
| CI-05 | P1 | Sale phối hợp: người phụ trách, unread, tags, notes, tìm kiếm/lọc, lịch sử và takeover | Race hai Sale, watermark unread, phân trang không mất khách quay lại; auth/CSRF đầy đủ |
| CI-06 | P1 | AI tư vấn theo kho thật: kho stale/rỗng, SKU/model-family, failover/timeout, chuyển Sale, policy | Không bịa giá/spec/availability; lỗi AI có handoff rõ; KB không thành nguồn giá; usage thật |
| CI-07 | P1 | CRM/pipeline và closing: giai đoạn, lịch hẹn, outcome/order, attribution, so sánh/trả góp/thu cũ | Validation boundary, dedup đơn, concurrency, tính tiền deterministic; không giả đơn đã chốt |
| CI-08 | P1 | Follow-up và khách cũ: 24h/72h, dừng khi reply/WON/LOST/takeover, đúng giờ Việt Nam | Lịch không gửi trùng, hủy đúng, opt-in OFF mặc định; draft/preview trước đường gửi có sẵn |
| CI-09 | P2 | AI Director: phân quyền tool, audit quyết định, duyệt đề xuất, quota và đối soát | ADVISORY/SEMI_AUTO/FULL_AUTO đúng; chặn side effect sau STOP đổi; RUNNING/UNCERTAIN không replay |
| CI-10 | P2 | Săn lead/đa Sale: matching kho, lead trùng, persona/spec-card, lịch account, circuit breaker | Đúng hàng/cùng model, idempotency/quota và lock giữ nguyên; không tăng spam/tự bật account |
| CI-11 | P2 | Dashboard vận hành: tồn kho, pipeline, SLA, AI cost, lỗi connector và readiness | KPI dựa evidence, thiếu dữ liệu hiện chưa đủ; không lộ token/PII; retry không mù |
| CI-12 | P2 | UX mobile/desktop, accessibility, empty/loading/error; hướng dẫn backup/restore/rollout | Browser fixture desktop/mobile không tràn ngang; keyboard/focus; runbook có kiểm chứng và giới hạn live |

## Hiện trạng đầu đợt

- Branch `main`, HEAD `152ecad47aa667196103383cc993d1330bd9d989`; rất nhiều tracked/untracked thay đổi có sẵn, không gán cho đợt mới.
- Snapshot source/test/migrations/docs trước đợt: `%TEMP%/citilap-auto-review-20261210/`, có `baseline-hashes.json`; không sao chép .env, credential hay DB vận hành.
- Đã đọc tài liệu cũ: docs/23 có READY R11 nhưng chưa acceptance; docs/36 mô tả R12, source conftest đã có DB tạm nhưng chưa receipt R12.
- Codex chạy độc lập: `tests/test_offline_database_isolation.py` 1 PASS; browser `check_inbox_draft_recovery.py` PASS; Node send-races 5 PASS, state-races 9 PASS. Đây là offline/fixture, không live acceptance.
- Nhật ký đợt mới: `docs/39-continuous-improvement-progress.md`; task hiện hành: `docs/38-antigravity-current-task.md`.

## Rà soát schema bổ sung — Codex

Chạy Alembic upgrade head trong SQLite mới ở TemporaryDirectory, so với Base.metadata: không thiếu bảng/cột, không khác nullability/index/FK (bao gồm ondelete). Không tạo migration khi chưa có lỗi. Chưa suy kết luận về server defaults/check/unique constraints hoặc PostgreSQL; giữ CI-03 cho kiểm roundtrip/DB đã create_all và các contract còn lại khi tới lượt.

Chạy độc lập tests/test_migrations.py, test_migration_review_contract.py, test_r6_migrations_cli_and_inbox_copilot.py: **7 passed, 2 skipped, 1 warning in 13.31s**. Hai skipped là PostgreSQL opt-in; không đổi môi trường để giả PASS.

Sau đó Codex tạo container PostgreSQL 16 test riêng từ image có sẵn, DB citilap_test_*; chạy migration/review-contract/R6 + test_postgres_concurrency.py với opt-in: **13 passed, 1 warning in 27.21s**, không skip. Không dùng DB/volume vận hành. Full suite có PostgreSQL đang được kiểm riêng.
