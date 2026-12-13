# Nhật ký phối hợp Codex — Antigravity

## 13/12/2026 · Hai phiên cải tiến trên codex/inbox-upgrade

- [Hộp chat](56-inbox-upgrade.md) có tám commit từ cải tiến tìm kiếm, tư vấn và kiểm tra báo giá đến kiểm soát AI V5.0 theo tài khoản.
- [Săn khách](55-citilap-auto-roadmap.md) có năm đợt từ V2.0 đến V4.5. [Đợt cuối](hunting-v4-5.md) bổ sung lịch sử nhiều lượt, tư vấn theo kho, chuyển Inbox có xác minh và quản lý cơ hội. Không cần migration mới sau 0016.
- [Đối chiếu ngoại tuyến](57-upgrade-verification.md) trên cùng môi trường Linux cho kết quả 826 → 836 ca đạt, cùng 15 ID lỗi và 12 ca bỏ qua. 262 ca trọng tâm đạt. Chưa nghiệm thu live hoặc triển khai production. Giữ bằng chứng đợt cũ phía dưới để so sánh theo thời điểm.

## ACCEPTED CI-04E + bắt đầu CI-04F — Codex

- Review diff với ci04e-baseline: chỉ extended handler app.js + harness send-races; normal submit byte-unchanged, 5 checks cũ giữ nguyên. Whitelist/JSON guard, blocked/failed giữ nháp/banner/media, recorded_only/ignored toast thật, không retry.
- Root kiểm độc lập: send-races 8 PASS, state-races 9 PASS, R7/polling/draft recovery PASS, JS syntax PASS. Không chạy lại full pytest cho diff chỉ JS; full531 thuộc snapshot backend trước tests routing mới, không giả chứng cứ live.
- Root thêm test routing: 3 failed in 5.37s (meta_msg/meta_cmt/pancake trên custom account id đều DEFERRED_NO_BROWSER_PAGE). Đây là tests mới sau full531, hiện còn đỏ chờ CI04F; không claim current full suite xanh.
- Giao docs/52, snapshot ci04f-baseline trong TEMP review. Resolver inbox_type đã hỗ trợ thread canonical nên không viết lại; chỉ worker routing/tick conditions + strict unknown fallback.

## FULL VALIDATION 2 PASS + bắt đầu CI-04E — Codex

- `uv run pytest -q` với PostgreSQL opt-in DB test riêng: **531 passed, 0 skipped, 1 warning in 612.07s (0:10:12)**, exit0. Warning Starlette/httpx có sẵn. Không xfail/skip/nới assertions để xanh.
- Hash đối chiếu toàn 173 source/test/migration/lock files trước/sau: **added=[], removed=[], changed=[]**. Frozen migrations 0001/0002 khớp snapshot đầu đợt. HEAD vẫn 152ecad; không commit/push/deploy.
- Ruff toàn app/tests, Mypy70, JS syntax/send5/state9/R7/polling/draft recovery đã PASS riêng ngay trước lượt full, không source đổi giữa các kiểm chứng. PG care concurrency auto/draft/cancel-force 3 cases đã chạy thật, cũng nằm trong full opt-in.
- Đã xác minh và stop/remove `485722cde1beb7e6a5c9b4ae3a0e15887e9474625bb4c3c39dde54698ed33d76` cùng anonymous volume. docker ps chỉ còn containers vận hành có sẵn, không đổi DB5432. Đây là source/offline/local PG evidence, chưa live integration/deploy.
- Giao CI04E theo docs/51 mới nhất: root repro unknown/recorded/ignored queued giả, blocked mất nháp thật vì private reply có thể chưa lưu DB. Chỉ JS handler mở rộng + test harness có sẵn; giữ submit thường. Snapshot ci04e-baseline đã lưu, không chạy lại full pytest cho thay đổi JS đơn lẻ nếu không có lý do mới.

## ACCEPTED CI-04D audit — Codex (full validation vẫn đang chạy)

- Đã đọc docs/50: 3 findings đúng phạm vi, phân biệt Node repro thật cho extended reply với source findings routing/direct HTTP chưa có root tests. Chọn CI04E theo docs/51 sau full suite; chưa giao sửa khi freeze.
- Root tái hiện độc lập TEMP: unknown_status/recorded_only/ignored đều xóa text/media và toast queued giả. Blocked cũng xóa text/media; source private_reply trả blocked trước lưu Message/Task, nên CI04E phải giữ nháp blocked trong handler mở rộng. Giữ handler thường và 5 checks cũ.
- Source freeze kiểm lại đủ added/removed/changed trên 173 files: **0 thay đổi**. AGY chỉ docs39/docs50 như được giao. Full suite đang chạy, đã qua mốc 40%, chưa có lỗi ở output hiện tại; chưa claim PASS.

## ACCEPTED CI-08C + FULL VALIDATION 2 bắt đầu — Codex

- Review source projection: bulk queries schedules/tasks/dispatches, fresh ORM, đúng identity, thiếu/mâu thuẫn receipt không fake SENT, history không mutate. Template có nhãn Việt và cancel queued/draft, không replay in-flight/uncertain. AST reviewer function gốc 6 paramcases giữ nguyên.
- Root CI08C/CI08A/CI08B/phase3: **50 passed, 1 warning in 62.76s**. Root Ruff toàn app/tests PASS; Mypy toàn app **70 files PASS**; JS syntax + send5/state9/R7 + polling/draft recovery PASS. Root PG care race **3 passed** đã ghi riêng. Chưa gửi live/deploy.
- Antigravity báo CI08C24 PASS + scoped32 PASS riêng; không cộng trùng thành tổng unique. Nghiệm thu CI08C, các regressions mới đã xanh scoped.
- Chuẩn bị hash snapshot full-validation-2-hashes.json và chạy lại toàn suite với PostgreSQL opt-in container test riêng. Trong lúc chạy, Antigravity chỉ audit docs49, tuyệt đối không source/test/config/migration edits. Chưa claim full suite 2 PASS trước khi command hoàn tất và đối chiếu hash.

## PostgreSQL care concurrency — Codex

- Tạo container test riêng citilap-coord-review-20261210b, ID `485722cde1beb7e6a5c9b4ae3a0e15887e9474625bb4c3c39dde54698ed33d76`, bind localhost:55441, DB citilap_test_coord_20261210b. Không dùng DB5432/containers vận hành.
- Bổ sung 3 wrappers trong test_postgres_concurrency.py tái dùng đúng assertions concurrency CI08A auto/draft 8 Sessions và CI08B cancel/force; fixture PG opt-in tạo schema tạm riêng, tự drop schema sau mỗi case.
- Chạy thực tế PostgreSQL16: **3 passed, 4 deselected in 4.27s**. Đây là bằng chứng PG cho các race care, không chỉ source semantics; chưa gửi live. Container giữ riêng cho full validation sau CI08C và sẽ dọn đúng ID khi xong.

## ACCEPTED CI-08B + bắt đầu CI-08C — Codex

- Review diff với ci08b-baseline: chỉ cancel helper + imports, scope account/conversation đúng, conditional UPDATE tại write time, queued dispatch chỉ đổi sau task hủy, native lock Conversation rồi schedule. AST reviewer cancellation function không đổi.
- Root lượt đầu CI08B/CI08A/phase3: **1 failed, 25 passed in 31.30s**, fail do test AGY mới dùng nhầm LeasedTask.task thay vì task_id; không phải lỗi production. AGY sửa fixture. Root chạy lại toàn CI08B: **9 passed in 10.33s**, Ruff/Mypy file đổi PASS. AGY báo scoped 53 PASS riêng. Không cộng các lượt overlap thành tổng tests unique.
- Nghiệm thu CI08B: hủy task PENDING/LEASED, không lease lại, không ảnh hưởng task khác, stale SENDING không bị ghi đè, cancel/force concurrent không để sót pending; SENDING/UNCERTAIN/SUCCEEDED/FAILED giữ bằng chứng. Chưa PG/live.
- CI08C root repro: **5 failed, 1 passed in 4.72s**: list care vẫn QUEUED sau các trạng thái Task/Dispatch mới. Giao docs/48 projection read-only + UI trạng thái/nút hủy queued. Không claim current full suite xanh vì 5 ca mới đỏ.
- Snapshot ci08c-baseline trong TEMP review đã lưu trước giao task.

## ACCEPTED CI-08A-C1 + bắt đầu CI-08B — Codex

- Bản CI08A đầu vẫn race SQLite: root concurrent force 8 Sessions auto lỗi tasks key; sau savepoint fix auto, root thêm draft: **1 failed, 1 passed, 13 deselected in 5.77s**, UNIQUE messages. Đã trả CI08A-C1, dùng native UPDATE Conversation serialize hai nhánh và bỏ catch IntegrityError nuốt lỗi.
- Root review C1 + tests CI08A/phase3/opt-in: **31 passed in 24.63s**. Thêm ca skip không được rollback caller edits: **1 failed, 15 deselected in 1.39s**; Codex đổi 3 nhánh skip rollback sang commit theo contract function tự commit, giữ dữ liệu caller.
- Sau reviewer fix: root **32 passed, 1 warning in 24.50s**, gồm 16 CI08A cases, 2 race auto/draft 8 Sessions, guard/default/stale/HTML. Ruff toàn app/tests PASS, Mypy toàn app **70 files PASS**. Chưa chạy PG/live trong lượt này, chưa claim end-to-end care delivery.
- Giao CI08B theo docs/47 sau root repro **2 failed, 2 passed in 7.24s**: hủy lịch vẫn để task PENDING/LEASED tiếp tục gửi. Hai ca mới đỏ chưa sửa, không claim current full suite xanh.
- Snapshot ci08b-baseline trong TEMP review; giữ root changes và mọi dirty work. CI08C đối soát trạng thái care chưa được giao.

## ACCEPTED CI-05A + bắt đầu CI-08A — Codex

- Review diff với ci05a-baseline: đúng 2 source files, bỏ account auto-promotion tại route và helper, giữ account gate; invalid handoff HTTP400 trước mutation, row lock/refresh bảo vệ handoff_version. AST xác nhận 2 reviewer functions (4 paramcases) không bị sửa.
- Root CI05A + v24: **12 passed, 1 warning in 23.84s**. Root trust-boundary/R2/auth-CSRF: **37 passed, 1 warning in 57.21s**. Ruff files đổi PASS, Node state-races **9 PASS**. Antigravity báo scoped 54 PASS/Mypy2 PASS riêng; không đánh đồng chứng cứ. Chưa live/PG trong lượt này.
- CI08A repro root: **6 failed in 10.50s**. Care schedule queue sai account mode/handoff/sync và tự ghi SENT khi task mới PENDING. Thêm một file regression, chưa claim current full suite xanh vì 6 ca mới đỏ.
- Snapshot ci08a-baseline đã lưu trong thư mục TEMP review. Giao docs/46, chỉ eligibility/QUEUED/dedup/UI label. Hủy/đối soát care là task CI08B riêng, không tuyên bố hoàn thiện retention end-to-end.

## ACCEPTED CI-02C-C1 + bắt đầu CI-05A — Codex

- Review diff với ci02c-baseline: chỉ 2 source files đúng scope. 15 tests đầu PASS độc lập; 4 cases mở rộng FAIL đã giao sửa CI-02C-C1.
- Review C1 phát hiện HTTP500 JSON error còn bị trả nguyên upstream body qua nhánh transport_uncertain. Thêm regression server_error: 1 failed, 19 deselected in 3.52s; Codex xóa nhánh echo error, dùng duy nhất mã PANCAKE_SEND_UNCERTAIN cho mọi ambiguity (giảm 5 dòng).
- Kiểm độc lập sau sửa: CI02C + 5 file regression Pancake/omnichannel/Inbox **39 passed, 1 warning in 64.07s**. Ruff toàn app/tests PASS; Mypy toàn app **70 files PASS**. Không kiểm live/PG trong lượt này. Nghiệm thu CI-02C-C1 (gồm reviewer fix).
- CI-05A repro độc lập: **4 failed in 7.56s**. Route đổi handoff tự bật account AI_AUTO; helper inbound tự promote AI_DRAFT hoặc queue cả HUMAN_ONLY. Đây là 4 tests đỏ kế tiếp, không claim toàn repo hiện xanh. Full baseline 453 PASS trước đó vẫn chỉ là bản nền cũ.
- Snapshot CI05A: %TEMP%/citilap-auto-review-20261210/ci05a-baseline/. Giao đúng docs/45; không thay dữ liệu/quyền account vận hành.

## CI-02C bắt đầu — Codex

- Sau full baseline 453 PASS, thêm `tests/test_ci02c_pancake_send_certainty.py`: **9 failed in 13.72s** (repro hành vi thật, HTTP mock). Giữ assertions cho HTML/timeout/empty/nested/invalid-ID/nested uncertain, không skip để xanh.
- Đã dọn container test chính xác ID efcda03fe0029d6277654957c2d8e6c624ca0d4dd14c8fe1c3b08e9414eec404 cùng anonymous volume bằng docker stop/rm; docker ps xác nhận chỉ còn containers vận hành cũ. Không đổi DB5432.
- Snapshot trước CI-02C: `%TEMP%/citilap-auto-review-20261210/ci02c-baseline/`. Giao Antigravity task docs/44; trạng thái toàn repo hiện có 9 regression mới đỏ chờ sửa, không claim current full suite xanh sau khi thêm test mới.

## FULL VALIDATION PASS + ACCEPTED CI-04A — Codex

- Bản nền sau CI-01-C1/CI-02A/CI-02B-C1: `uv run pytest -q` với PostgreSQL test opt-in riêng: **453 passed, 0 skipped, 1 warning in 650.84s (0:10:50)**, exit0. Warning Starlette/httpx có sẵn. Root Ruff toàn app/tests PASS, Mypy70 PASS, JS syntax/send/state/R7 PASS.
- Đối chiếu `full-validation-hashes.json`: **0 thay đổi source/test/migration** trong lúc test. Baseline migrations không đổi. Đây là kiểm thử source/offline + local PostgreSQL, không live acceptance và không chứng minh các bug mới ngoài coverage đã hết.
- Nghiệm thu CI-04A audit-only: docs/43 có 5 backlog cụ thể và phân biệt source finding với test thật; root đã tái hiện 5 ca Pancake, chọn CI-02C. Sau khi baseline chốt mới thêm regression đỏ và giao sửa, không hạ assertion cũ để xanh.
- Container PostgreSQL test do đợt này tạo sẽ được dọn trước vòng tiếp; DB/container vận hành không đổi. Chuyển task hiện hành CI-02C theo docs/44.

## Review CI-04A — chọn CI-02C sau full validation

- Đã đọc audit docs/43. Codex tái hiện riêng 5 ca Pancake bằng actual connector + HTTP MockTransport + SQLite TEMP: `{}` tạo sent_uuid; `{data:{}}` tạo 'None'; boolean ID tạo 'True'; HTML tạo sent_uuid; ReadTimeout thiếu uncertain flag.
- Đây là bằng chứng offline thật, không gửi mạng. Chọn CI-02C theo docs/44; chưa giao sửa lúc full suite đang chạy. Các finding còn lại CI-02D/CI-05A/CI-08A/CI-04B còn cần repro/review riêng, không coi source audit là đã test.

## ACCEPTED CI-02B-C1 — Codex; full validation + CI-04A audit-only

- Review diff với ci02b-baseline: thêm một nhánh chặn raw outbound tools, bỏ raw transport calls/imports, mô tả schema trung thực. Không query/decrypt target khi đường raw chưa có safety pipeline. Draft/followup/worker guarded giữ nguyên. So AST, reviewer regression gốc không đổi.
- Chạy độc lập **11 passed in 15.08s**. Toàn Ruff app/tests PASS; Mypy PASS 70 files; JS syntax/send5/state9/R7 PASS. Antigravity regression riêng 68 PASS. Chấp nhận scope fail-closed CI-02B-C1; không đồng nghĩa đã hoàn thành mọi outbound safety.
- PostgreSQL test riêng do Codex tạo: container `citilap-coord-review-20261210`, ID `efcda03fe0029d6277654957c2d8e6c624ca0d4dd14c8fe1c3b08e9414eec404`, localhost55441, DB `citilap_test_coord_20261210`, không mount volume vận hành. Migration/lock/concurrency: **13 passed, 1 warning in 27.21s**, không skip. Container sẽ dọn sau đợt test; không đổi citilap-postgres:5432.
- Bắt đầu full suite với opt-in PostgreSQL trên DB test này, chưa có kết quả cuối tại lúc ghi. Giao CI-04A audit-only theo docs/42 để chọn việc tiếp; source/tests không được thay đổi trong lúc full validation.

## CHANGES_REQUESTED CI-02B-C1 — Codex

- Bản đầu fail-closed đúng hướng, Antigravity báo 5 test mới + 62 regression PASS, Ruff/Mypy PASS; chưa được Codex nghiệm thu.
- Không cần nhiều trăm dòng reload/resolve/decrypt/validate nếu mọi raw send cuối cùng đều luôn bị chặn. Giao thu gọn nhánh chặn sớm và schema copy trung thực; không giảm bảo vệ, không thêm future dispatch scaffold. Task cụ thể ở đầu docs/38.

## ACCEPTED CI-02A — Codex

- Review diff so với ci02-baseline: zalo_mcp.py, worker.py, test mới và fixture definite-rejection cũ; không sửa logic ngoài Zalo. Giữ 7 reviewer cases, không xóa test timeout; ledger giữ khi kết quả mơ hồ, không fallback ảnh/text, worker không tạo fake sent ID.
- Chạy độc lập test CI02 + Zalo/Pancake/brain + lock/quarantine/race + Inbox status: **27 passed, 1 warning in 39.59s**. Antigravity đã chạy riêng 40 scoped PASS, Ruff/Mypy file đổi PASS. Warning Starlette/httpx có sẵn.
- Chấp nhận scope CI-02A; không claim Zalo live hoặc toàn outbound safety đạt. Full suite còn chờ CI-02B đang có reviewer fail.
- Giao tiếp CI-02B theo docs/41: Director HUMAN_ACTIVE/dispatch/truth safety. Chưa giao CRM/tính năng mới.

## Review giữa CI-02A — cần sửa trước nghiệm thu

- Connector đã chặn 3 repro fallback ban đầu. Codex tái hiện thêm msgId bool/list/dict bị str() thành thành công giả; receipt data.uncertain=true với ID vẫn báo ok=true.
- Mở rộng paramcases cùng reviewer test, chạy độc lập **4 failed, 3 passed, 11 deselected in 10.00s**. Chi tiết ở cuối docs/40. Chưa nghiệm thu CI-02A.

## Finding Codex cho CI-02B — chưa giao

- `tests/test_ci02b_director_handoff.py`: **1 failed in 3.34s**. Gọi Director thật tool meta_page_reply_or_post/reply_messenger, FULL_AUTO, account ACTIVE, conversation HUMAN_ACTIVE; Meta graph transport mock vẫn nhận send. Không mạng thật, không customer data.
- Giữ repro; không sửa trong CI-02A. Sau CI-02A ưu tiên chặn đường Director bypass handoff/dispatch safety trước phát triển tính năng mới. Đây là fail mới ngoài baseline cũ, không skip/giảm assertion.

## ACCEPTED CI-01-C1 — Codex, chuyển CI-02A

- Review diff so với snapshot: chỉ conftest.py, check_inbox_list_polling.py và sentinel test reviewer thay đổi; source production cũ không đổi. Env runtime được cách ly trước imports, singleton media/profile khớp TEMP, cleanup giữ reference engine test.
- Chạy độc lập sentinel + realtime Zalo/option-C + standalone/R2 + media validation: **12 passed, 1 warning in 25.44s**. Browser polling và draft recovery PASS, Ruff ba file đổi PASS. Warning Starlette/httpx có sẵn.
- Chấp nhận sửa cách ly DB/file và fixture polling CI-01-C1. Full baseline còn chờ chạy sau safety fixes; không đánh dấu toàn suite/live/PostgreSQL đạt.
- Chuyển task hiện hành CI-02A theo docs/40, chỉ sửa Zalo ambiguity và worker propagation, chưa giao phần outbound còn lại.

## CHANGES_REQUESTED CI-01 — Codex

- Antigravity audit đúng: DB tạm nhưng profile/media/spec-card fallback chưa cách ly; không nghiệm thu audit-only khi còn khả năng ghi file runtime.
- Codex đã dừng full baseline riêng bằng Ctrl+C sau >84% để ngăn ghi profile thêm; không có summary/PASS toàn suite. Không tự sửa/xóa file vận hành do chưa có bằng chứng phân biệt thay đổi hợp lệ.
- Mở rộng sentinel regression để bảo vệ configured runtime directories. Giao sửa CI-01-C1 theo đầu docs/38; fixture polling 2500/4000 lỗi đã tái hiện độc lập. Ruff/Mypy70/JS/R7/draft/send5/state9 PASS; diff-check báo 3 trailing blank lines có sẵn ở routes_autosale.py, models.py, app.css, không quy cho đợt mới.

## Finding Codex cho CI-02 — chưa giao, không sửa trong CI-01

- Reviewer thêm `bridge/tests/test_ci02_zalo_send_uncertainty.py`; 3 ca FAIL độc lập: realtime raise TimeoutError sau attempt, trả uncertain=true, hoặc ok=true thiếu data đều dẫn tới gọi CLI gửi lần hai.
- Mock cả realtime và CLI, SQLite tạm; không gửi thật. Cần fail closed `uncertain=true`, không fallback sau attempt mơ hồ, kiểm send-image fallback cùng rủi ro. Đây là finding mới ngoài baseline CI-01, không giảm assertion/skip để baseline xanh.

## 2026-12-10 — CI-01 chuẩn bị

- Codex lập backlog docs/37 và task docs/38; lưu baseline trước đợt.
- Kiểm tra độc lập: sentinel database 1 PASS; browser draft recovery PASS; Node send 5 PASS, state 9 PASS.
- Chưa gửi task tại thời điểm ghi mục này; chưa có ACK/READY mới, chưa nghiệm thu R12 hay baseline toàn bộ.


## 2026-12-10 — RECEIVED CI-01 (Antigravity)

- `RECEIVED CI-01`: Antigravity đã nhận task `CI-01` theo `docs/37-continuous-improvement-plan.md` và `docs/38-antigravity-current-task.md`.
- Phạm vi: rà source R11/R12 (khôi phục nháp Inbox, cách ly DB kiểm thử, cleanup, PostgreSQL opt-in), chạy baseline offline đầy đủ (pytest với `DATABASE_URL` SQLite tạm riêng, ruff, mypy, node --check, browser/node checks draft/races) với `AI_PROVIDER_MODE=heuristic_fallback`; chỉ sửa diff tối thiểu nếu tái hiện được lỗi thuộc phạm vi CI-01.


## 2026-12-10 — READY_FOR_REVIEW CI-01 (Antigravity — Audit-only)

- `READY_FOR_REVIEW CI-01`
- **Chế độ thực hiện**: Audit-only (không sửa source/test). File duy nhất chỉnh sửa: `docs/39-continuous-improvement-progress.md` (ghi `RECEIVED CI-01` và `READY_FOR_REVIEW CI-01`). Mọi dirty work cũ, `.env`, secrets, DB vận hành, migrations `0001`/`0002`, worker/STOP/account flags được giữ nguyên.

### 1. Kết quả rà soát source R11 (khôi phục nháp Inbox)
- Đã kiểm tra `bridge/app/web/static/app.js` (các dòng 2399–2656, 2716–2822, 3227–3233, 3341–3356, 3573–3590), `bridge/tests/check_inbox_draft_recovery.py`, `bridge/tests/check_inbox_send_races.mjs`, `bridge/tests/check_inbox_state_races.mjs`, `bridge/tests/check_inbox_list_polling.py`.
- Lưu nháp bằng `window.sessionStorage` (`citilap_inbox_drafts_v1`), giới hạn 25 hội thoại / 100.000 ký tự / 4 ảnh, fallback an toàn sang in-memory `convDrafts` Map khi `sessionStorage` bị chặn hoặc vượt quota.
- Lọc metadata ảnh tối thiểu `{id, title, url}`, chặn `javascript:`/`data:` và key prototype pollution (`__proto__`, `constructor`, `prototype`), dọn JSON hỏng, khôi phục đúng khách đang mở mà không auto-send, prune nháp khi gửi được xác nhận (kể cả hoàn tất lệch thứ tự) và giữ nháp khi lỗi/chưa xác nhận.
- **Không phát hiện lỗi trong logic khôi phục nháp R11**.
- **Finding baseline ngoài lõi khôi phục nháp**: `bridge/tests/check_inbox_list_polling.py:65` tìm `qaIntervals.find(i => i.ms === 2500)` trong khi `bridge/app/web/static/app.js:4331` hiện đặt `setInterval(pollInboxRealtime, 4000);` → `FAIL` (`TypeError: Cannot read properties of undefined (reading 'fn')`). Ghi nhận để xử lý ở task sau (ví dụ CI-04), chưa sửa trong CI-01.

### 2. Kết quả rà soát source R12 (cách ly DB kiểm thử & PostgreSQL opt-in)
- Đã kiểm tra `bridge/tests/conftest.py`, `bridge/tests/test_offline_database_isolation.py`, `bridge/app/db.py`, `bridge/app/api/__init__.py`, `bridge/app/api/state.py`, `bridge/app/core/worker.py`, `bridge/app/supervisor/__init__.py`, `bridge/migrations/env.py`, `bridge/tests/test_postgres_concurrency.py`, `bridge/tests/test_migrations.py`.
- **Cách ly DB mặc định**: `conftest.py:10-13` tạo thư mục tạm riêng `citilap_pytest_default_db_*` và đặt `os.environ["DATABASE_URL"]` trước khi import `app.config`/`app.db`; các dòng 36–39 rebind `settings.database_url`, `app.db.engine`, `app.db.SessionLocal.configure(...)` nếu đã import trước. Không có module `app/*` nào import trực tiếp `app.db.engine` theo giá trị; `init_db()` đọc `app.db.engine` động; `worker_manager.start_omnichannel_sync_daemon()` (`worker.py:1487`) không chạy vòng lặp nền khi `ai_provider_mode == "heuristic_fallback"`.
- **PostgreSQL opt-in**: `CITILAP_RUN_POSTGRES_TESTS=1` và `CITILAP_TEST_POSTGRES_URL` (bắt buộc dialect `postgresql` và tên DB `citilap_test_*`, skip rõ ràng khi thiếu/không kết nối được) hoàn toàn không bị `conftest.py` ghi đè.
- **Finding phụ ghi nhận cho Codex đánh giá (không tự sửa source)**:
  1. `conftest.py` (`_isolate_offline_tests`, dòng 100–112) đã cách ly `brains_dir` và `connectors_state_dir`, nhưng **chưa** cách ly `settings.profiles_base_dir` / `supervisor.profiles_base_dir` (được cache tại `bridge/app/supervisor/__init__.py:152`), `media_cache_dir`, `spec_cards_dir`. Test mở `TestClient(app)` mà không tự patch `supervisor.profiles_base_dir` (ví dụ `bridge/tests/test_realtime_zalo_and_option_c.py:78`) sẽ chạy `lifespan` → `seed_initial_demo_data()` (`app/api/state.py:91-98`) → `supervisor.ensure_account_profile_initialized(...)` ghi `citilap_profile.json` & `profile_home.html` vào `data/profiles/profile_acc_sale_1..5` (không đụng DB vận hành, nhưng có ghi file profile trên đĩa nếu không truyền `PROFILES_BASE_DIR`).
  2. `_cleanup_conftest_default_db()` (`conftest.py:42-48`) chỉ gọi `dispose()` nếu `_app_db_mod.engine.url` hiện tại còn kết thúc bằng `default_test_runtime.sqlite`; nếu có test thay `_app_db_mod.engine` mà không khôi phục, handle SQLite tạm trên Windows có thể chưa được đóng trước `shutil.rmtree(..., ignore_errors=True)`. Giữ tham chiếu riêng tới temp engine tạo bởi conftest sẽ đảm bảo dọn sạch chắc chắn mà không bao giờ đóng DB khác.
  3. Các test dùng `TestClient(app)` không patch `SessionLocal` dùng chung 1 file `_CONFTEST_DEFAULT_DB_FILE` trong phiên pytest (an toàn với DB vận hành, nhưng có thể dùng chung dữ liệu seed/mutation giữa các test cùng phiên).

### 3. Kết quả chạy kiểm tra thực tế (Antigravity)
- `uv run ruff check app tests` → `EXIT=0` (`0.23s`): `All checks passed!`
- `uv run mypy app` → `EXIT=0` (`1.84s`): `Success: no issues found in 70 source files`
- `node --check app/web/static/app.js` → `EXIT=0` (`0.12s`)
- `node tests/check_inbox_send_races.mjs` → `EXIT=0` (5/5 PASS) & `node tests/check_inbox_state_races.mjs` → `EXIT=0` (9/9 PASS), tổng `0.42s`
- `uv run python tests/check_inbox_draft_recovery.py` → `EXIT=0` (`4.77s`): `PASS` (Chrome local headless, mock network)
- `uv run python tests/check_inbox_list_polling.py` → `EXIT=1` (`3.85s`): `FAIL` tại dòng 65 (`qaIntervals.find(i => i.ms === 2500)` là `undefined` do `app.js:4331` dùng `4000ms`)
- `uv run pytest -q -rs` (với `DATABASE_URL` SQLite tạm riêng trong `%TEMP%\citilap_ci01_pytest_<guid>\ci01_baseline.sqlite`, `AI_PROVIDER_MODE=heuristic_fallback`) → **INTERRUPTED** do CLI timeout/hủy tiến trình sau >180s (log dừng ở 215 kết quả đầu: 212 `.` và 3 `F` trong nhóm 16% đầu, chưa in summary; không chạy lại theo chỉ đạo vì Codex đang chạy full baseline độc lập; 3 `F` trùng thời điểm với `test_ci02_zalo_send_uncertainty.py` do Codex thêm cho CI-02, không sửa trong CI-01).
- `tests/test_offline_database_isolation.py`: chưa chạy riêng lại trong lượt này (Codex đã xác nhận độc lập 1 PASS ở mục chuẩn bị phía trên).

### 4. Giới hạn chưa kiểm chứng live
- Toàn bộ kết quả trên là kiểm thử **offline / mock network / browser fixture cục bộ / SQLite tạm**.
- **Chưa kiểm chứng live**: PostgreSQL opt-in (`CITILAP_RUN_POSTGRES_TESTS=1`), Meta/Zalo/Pancake/Chatwoot/9Router/Telegram thật, gửi tin thật qua trình duyệt/kênh khách.

- Dừng sửa và bàn giao cho Codex review `CI-01`.


## 2026-12-10 — RECEIVED CI-01-C1 (Antigravity)

- `RECEIVED CI-01-C1`: Antigravity đã nhận yêu cầu sửa `CI-01-C1` theo mục đầu `docs/38-antigravity-current-task.md`.
- Phạm vi: cách ly toàn bộ thư mục runtime (`PROFILES_BASE_DIR`, `MEDIA_CACHE_DIR`, `SPEC_CARDS_DIR`, `BRAINS_DIR`, `CONNECTORS_STATE_DIR`) cùng SQLite TEMP trước app imports trong `bridge/tests/conftest.py`, đồng bộ settings/singleton và giữ tham chiếu riêng engine tạm khi cleanup; sửa fixture `bridge/tests/check_inbox_list_polling.py` chọn đúng `pollInboxRealtime` không đổi production; chạy repro trước/sau và các checks scoped (không chạy full pytest, không sửa production/CI02).


## 2026-12-10 — READY_FOR_REVIEW CI-01-C1 (Antigravity)

- `READY_FOR_REVIEW CI-01-C1`
- **File đổi (chỉ test infra, fixture và nhật ký; 0 file production, giữ nguyên `test_offline_database_isolation.py` và `test_ci02_zalo_send_uncertainty.py`)**:
  - `bridge/tests/conftest.py`:
    - Tạo thư mục gốc tạm `_CONFTEST_DEFAULT_RUNTIME_DIR` (`citilap_pytest_default_runtime_*`) trước mọi `app.*` import; set `DATABASE_URL` cùng 5 biến thư mục runtime (`PROFILES_BASE_DIR`, `MEDIA_CACHE_DIR`, `SPEC_CARDS_DIR`, `BRAINS_DIR`, `CONNECTORS_STATE_DIR`) vào thư mục tạm này (giữ nguyên opt-in `CITILAP_RUN_POSTGRES_TESTS` / `CITILAP_TEST_POSTGRES_URL`).
    - Đồng bộ `settings.*`, singleton `supervisor.profiles_base_dir`, và `inbox_pro.MEDIA_LIBRARY_DIR` / `INBOUND_MEDIA_CACHE_DIR` sang thư mục tạm ở cả mức global fallback và trong autouse per-test `_isolate_offline_tests(tmp_path)`.
    - Giữ tham chiếu riêng `_CONFTEST_DEFAULT_ENGINE` chỉ cho SQLite engine tạm của conftest và dispose đúng engine này trong `atexit` `_cleanup_conftest_default_runtime()` trước `shutil.rmtree(..., ignore_errors=True)` (không bao giờ đóng engine vận hành hay engine thay thế của caller).
  - `bridge/tests/check_inbox_list_polling.py`:
    - Thay lookup magic number `i.ms === 2500` bằng `POLL_FN_JS` chọn theo tên callback `i.fn && i.fn.name === 'pollInboxRealtime'` (khớp `setInterval(pollInboxRealtime, 4000)` trong `app.js` mà không đổi production; báo lỗi rõ nếu callback không đăng ký). Giữ nguyên toàn bộ assertions filtered list, empty/recovery, draft/media, bad responses, overlapping stale polls và chuyển hội thoại.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-01-C1` và `READY_FOR_REVIEW CI-01-C1`.
- **Repro trước sửa (RED)**:
  - `uv run pytest -q tests/test_offline_database_isolation.py` (process-local SQLite TEMP + `AI_PROVIDER_MODE=heuristic_fallback`) → `EXIT=1` (`17.28s`): `AssertionError: Default API lifespan wrote into configured runtime directory: profiles_base_dir` (`profile_acc_sale_1..5`).
  - `uv run python tests/check_inbox_list_polling.py` → `EXIT=1` (`3.85s`): `TypeError: Cannot read properties of undefined (reading 'fn')` tại dòng 65.
- **Checks scoped sau sửa (GREEN; không chạy full pytest)**:
  - `uv run pytest -q tests/test_offline_database_isolation.py` (process-local SQLite TEMP + `AI_PROVIDER_MODE=heuristic_fallback`) → `EXIT=0` (`16.05s`, `1 passed in 10.05s`).
  - `uv run python tests/check_inbox_list_polling.py` → `EXIT=0` (`PASS`) & `uv run python tests/check_inbox_draft_recovery.py` → `EXIT=0` (`PASS`), tổng `10.77s`.
  - `node tests/check_inbox_send_races.mjs` (5/5 PASS), `node tests/check_inbox_state_races.mjs` (9/9 PASS), `node tests/check_r7_inbox_js.mjs` (PASS) → `SEND=0 STATE=0 R7=0` (`0.84s`).
  - `uv run ruff check tests/conftest.py tests/check_inbox_list_polling.py tests/test_offline_database_isolation.py` → `EXIT=0` (`0.26s`, `All checks passed!`).
- **Giới hạn**: chỉ là checks scoped offline / local Chrome fixture / SQLite tạm; chưa chạy lại full pytest (Codex đã dừng trước đó sau >84%, không claim full PASS) và chưa kiểm chứng live/PostgreSQL.
- Dừng sửa và bàn giao cho Codex review `CI-01-C1`.


## 2026-12-10 — RECEIVED CI-02A (Antigravity)

- `RECEIVED CI-02A`: Antigravity đã nhận task `CI-02A` theo `docs/38-antigravity-current-task.md` và `docs/40-ci02-zalo-uncertain-send.md`.
- Phạm vi: sửa nhánh ambiguous realtime/CLI/image fallback trong `bridge/app/connectors/zalo_mcp.py`, truyền `uncertain` & partial send sang `TaskStatus.UNCERTAIN` trong `bridge/app/core/worker.py` (giữ echo ledger & safety invariants), giữ nguyên 3 reviewer regression tests trong `bridge/tests/test_ci02_zalo_send_uncertainty.py`, bổ sung regression tests theo yêu cầu và chạy checks scoped (không chạy full suite, không sửa ngoài phạm vi).


## 2026-12-10 — READY_FOR_REVIEW CI-02A (Antigravity)

- `READY_FOR_REVIEW CI-02A`
- **File đổi (chỉ phạm vi CI-02A; không đụng conftest, production khác, migrations, `.env`, secrets, DB vận hành)**:
  - `bridge/app/connectors/zalo_mcp.py`:
    - Siết `_extract_zalo_cli_msg_id` (`_coerce_valid_zalo_msg_id`): chỉ nhận `str` không rỗng hoặc `int` (từ chối `bool`, `list`, `dict`, `None`). Thêm `_payload_signals_uncertain_or_error`, `_is_zalo_timeout_error`, `_is_zalo_cli_uncertain_error`.
    - `zalo_send_message`: sau khi gọi realtime `zalo_live_pool.send_message_live`, **không bao giờ fallback CLI**. Mọi exception/timeout, `ok != True`, `uncertain=True` (kể cả trong `data`), hoặc thiếu message ID hợp lệ đều fail closed trả `ok=False, uncertain=True` với mã lỗi cố định (`ZALO_LIVE_SEND_TIMEOUT`, `ZALO_LIVE_SEND_UNCERTAIN`, `ZALO_LIVE_SEND_UNCONFIRMED`) không lộ nội dung tin hay credential, và **giữ nguyên** bản ghi `zalo_sent_ledger` (chỉ `confirm` khi có message ID hợp lệ). Đường gửi CLI trực tiếp (`heuristic_fallback`) tương tự: timeout/lỗi mơ hồ/thiếu ID trả `ok=False, uncertain=True` và giữ ledger; chỉ lỗi từ chối rõ ràng trước gửi mới `forget` ledger và trả `uncertain=False`.
    - `zalo_send_image`: bỏ hoàn toàn fallback `msg send -i` sang lần gửi thứ hai; fail closed với `ZALO_IMAGE_SEND_TIMEOUT` / `ZALO_IMAGE_SEND_UNCERTAIN` / `ZALO_IMAGE_SEND_UNCONFIRMED` và giữ ledger khi mơ hồ, chỉ `forget` khi chắc chắn chưa gửi.
  - `bridge/app/core/worker.py`:
    - Nhánh Zalo (`ChannelType.ZALO`): truyền `uncertain=True`, lỗi timeout/mơ hồ, exception và thiếu `message_id` hợp lệ (cả text lẫn image-only) vào `TaskStatus.UNCERTAIN` (không đánh `FAILED` nhầm và không tạo giả `zalo_sent_<task.id>` để báo `SUCCEEDED`).
    - Giữ partial send (text thành công rồi ảnh fail; ảnh 1 thành công rồi ảnh 2 fail) là `TaskStatus.UNCERTAIN` kèm lưu `sent_meta_message_ids` / `partial_sent_count` vào `task.payload_json`, không retry.
  - `bridge/tests/test_ci02_zalo_send_uncertainty.py`:
    - Giữ nguyên toàn bộ reviewer regression cases (kể cả 4 ca bổ sung `msgId: True`, `["bad"]`, `{"bad": "id"}`, `data.uncertain=True`); bổ sung các ca offline: live send thành công đúng 1 lần + confirm ledger, không lộ tin nhắn/secret trong mã lỗi và giữ ledger, CLI timeout/raised TimeoutExpired/thiếu ID vs definite rejection, `zalo_send_image` không fallback trên timeout/exception/unconfirmed/error, worker Zalo text uncertain/thiếu ID, image-only uncertain, và partial send (text→ảnh, ảnh 1→ảnh 2) không retry.
  - `bridge/tests/test_zalo_pancake_and_reasoning_brain.py`:
    - Cập nhật mock lỗi ở dòng 150 từ `"network timeout"` (vốn là lỗi mơ hồ không được forget ledger) sang `"Zalo từ chối thao tác: invalid thread"` + assert `uncertain is False` để tiếp tục kiểm chứng đúng hành vi "definite failed send forgets ledger".
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-02A` và `READY_FOR_REVIEW CI-02A`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci02_zalo_send_uncertainty.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`13.45s`, `3 failed`).
  - Sau sửa — Scoped `pytest` (SQLite TEMP riêng + `AI_PROVIDER_MODE=heuristic_fallback`):
    `uv run pytest -q tests/test_ci02_zalo_send_uncertainty.py tests/test_connectors_meta_zalo.py tests/test_zalo_pancake_and_reasoning_brain.py tests/test_standalone_omnichannel_sync_and_r2.py tests/test_javis_inbox_integration.py tests/test_realtime_zalo_and_option_c.py tests/test_realtime_omnichannel_and_preapproved_post.py`
    → `EXIT=0` (`80.88s`, **`40 passed, 1 warning in 73.13s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/connectors/zalo_mcp.py app/core/worker.py tests/test_ci02_zalo_send_uncertainty.py tests/test_zalo_pancake_and_reasoning_brain.py` → `EXIT=0` (`0.28s`, `All checks passed!`).
  - `uv run mypy app/connectors/zalo_mcp.py app/core/worker.py` → `EXIT=0` (`7.3s`, `Success: no issues found in 2 source files`).
- **Giới hạn**: chỉ chạy checks scoped offline với mock transport và SQLite tạm; chưa chạy full pytest suite (theo quy định task) và chưa kiểm chứng Zalo/live thực tế hay PostgreSQL.
- Dừng sửa và bàn giao cho Codex review `CI-02A`.


## 2026-12-10 — RECEIVED CI-02B (Antigravity)

- `RECEIVED CI-02B`: Antigravity đã nhận task `CI-02B` theo `docs/38-antigravity-current-task.md` và `docs/41-ci02b-director-outbound-safety.md`.
- Phạm vi: rà và chặn đường AI Director (`bridge/app/autosale/ai_director.py`) gửi trực tiếp Meta/Zalo/Pancake bỏ qua `HUMAN_ACTIVE`, trạng thái account, truth guardrail, lock/fencing; kiểm `execute_tool`, `approve_and_execute_decision` và cycle; giữ repro `bridge/tests/test_ci02b_director_handoff.py`, bổ sung regression tests và chạy scoped checks (test mới trước, xanh rồi mới regression liên quan + Ruff/Mypy; không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-02B (Antigravity)

- `READY_FOR_REVIEW CI-02B`
- **File đổi (chỉ phạm vi CI-02B; không đụng connector API/worker gửi tay, conftest, migrations, `.env`, secrets, DB vận hành)**:
  - `bridge/app/autosale/ai_director.py`:
    - Bỏ hoàn toàn các import & lời gọi gửi trực tiếp (`fb_page_post`, `fb_page_reply_comment`, `fb_page_send_messenger_reply`, `zalo_send_message`, `pancake_reply_conversation`) khỏi `AISalesDirector` để đảm bảo Director không thể bypass `AccountLock`/fencing, `HUMAN_ACTIVE`, hay Truth Guardrail.
    - Thêm các hàm kiểm tra tươi từ DB (`.execution_options(populate_existing=True)`, không tin stale ORM object): `_reload_fresh_connection`, `_validate_director_account`, `_validate_director_local_thread`, `_handle_director_meta_write`, `_handle_director_zalo_send`, `_handle_director_pancake_reply`.
    - Áp dụng đồng nhất cho `execute_tool`, `approve_and_execute_decision` (kể cả khi chủ duyệt sau khi Sale thật đã tiếp quản), và `run_autonomous_cycle`:
      - Kiểm `STOP_ALL` (trả `delivery_status="blocked"`, `blocked_by_stop_all=True`), kết nối tồn tại/đang bật/đủ quyền (`full` cho Meta/Pancake, không `readonly` cho Zalo), `Account` tươi (`ACTIVE`, `not stop_flag`, khớp channel), và local `Conversation` tươi (`LOCAL_THREAD_NOT_FOUND` nếu chưa có thread cục bộ — không tạo thread giả, `THREAD_ACCOUNT_MISMATCH` nếu lệch account, chặn `SYNTHETIC_THREAD_NOT_ALLOWED`, `CONVERSATION_CLOSED`, `CONVERSATION_HUMAN_ACTIVE`, `CONVERSATION_NOT_READY`, `CONVERSATION_HANDOFF_NOT_AI_AUTO`, `ACCOUNT_MESSENGER_MODE_NOT_AI_AUTO`).
      - Với mọi đường raw LLM text (`meta_page_reply_or_post` `reply_messenger`/`post`/`reply_comment`, `zalo_send_message_safe`, `pancake_reply_safe`): sau khi kiểm các chốt chặn trên, trả `ok=False, delivery_status="blocked"` với mã lỗi rõ (`RAW_LLM_MESSAGE_BLOCKED_NO_GUARDRAIL_OR_FENCING`, `RAW_META_POST_BLOCKED_NO_GUARDRAIL_OR_FENCING`, `RAW_META_COMMENT_REPLY_BLOCKED_NO_GUARDRAIL_OR_FENCING`) kèm `recommended_workflow` hướng về workflow đã có guardrail/fencing (`draft_proactive_outreach`, `schedule_or_run_followups`, `publish_plan_approval`, `inbox_human_reply`); tuyệt đối không gọi raw send, không nhận giá/spec LLM tự do thành tin đã duyệt, và không tạo `Task(origin=HUMAN)` để lách `HUMAN_ACTIVE`.
      - Trong `approve_and_execute_decision` & `run_autonomous_cycle`, tool trả `ok=False` được ghi nhận `status="FAILED"` cùng `result_json`, không báo `APPROVED`/`EXECUTED` hay delivered giả; đường được phép (`schedule_or_run_followups`) tiếp tục xếp `Task(origin=AI, status=PENDING)` kèm `catalog_snapshot_json` và đánh `FollowUpSchedule.status="QUEUED"` (không báo `SENT`).
  - `bridge/tests/test_ci02b_director_handoff.py`:
    - Giữ nguyên reviewer repro `test_director_meta_reply_does_not_send_into_human_active_thread`.
    - Bổ sung 4 test offline: owner approve sau khi DB lật `HUMAN_ACTIVE` với ORM stale; Meta account missing/stopped/paused, thiếu local thread (không tạo thread giả), mismatch account, raw text/post/reply_comment block, 0 `HUMAN` task; Zalo & Pancake `STOP_ALL`/`HUMAN_ACTIVE`/missing thread/raw text block; `run_autonomous_cycle` audit `FAILED` cho raw Meta reply và `schedule_or_run_followups` xếp hàng `Task(origin=AI, PENDING)` + `QUEUED` không gọi raw transport.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-02B` và `READY_FOR_REVIEW CI-02B`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci02b_director_handoff.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`8.82s`, `1 failed`).
  - Test mới sau sửa (`uv run pytest -q tests/test_ci02b_director_handoff.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`15.41s`, **`5 passed in 9.30s`**).
  - Scoped regression 7 file (`test_ci02b_director_handoff.py`, `test_r1_director_and_followups_trust_boundary.py`, `test_r2_approval_audit_and_concurrency.py`, `test_r3a_catalog_truth_and_outreach.py`, `test_autosale_v2_and_ai_director.py`, `test_connectors_meta_zalo.py`, `test_pancake_chat_connector.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`113.63s`, **`62 passed, 1 warning in 105.95s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/autosale/ai_director.py tests/test_ci02b_director_handoff.py` → `EXIT=0` (`0.27s`, `All checks passed!`).
  - `uv run mypy app/autosale/ai_director.py` → `EXIT=0` (`2.83s`, `Success: no issues found in 1 source file`).
- **Giới hạn**: chỉ kiểm offline/mock upstream với SQLite tạm và bộ regression scoped (không chạy full pytest suite trong lượt này); chưa kiểm chứng live Meta/Zalo/Pancake hay PostgreSQL.
- Dừng sửa và bàn giao cho Codex review `CI-02B`.


## 2026-12-10 — RECEIVED CI-02B-C1 (Antigravity)

- `RECEIVED CI-02B-C1`: Antigravity đã nhận yêu cầu thu gọn `CI-02B-C1` theo mục đầu `docs/38-antigravity-current-task.md` và cuối `docs/41-ci02b-director-outbound-safety.md`.
- Phạm vi: thay các helper resolve/decrypt/validate chỉ phục vụ unconditional denial trong `bridge/app/autosale/ai_director.py` bằng 1 nhánh chặn sớm sau validation/`STOP_ALL` (không đọc connection/credential/DB target), cập nhật `TOOL_SCHEMAS` trung thực, giữ nguyên reviewer test đầu tiên và rút gọn test CI-02B mới sang parameterized behavioral cases, chạy test mới trước rồi scoped regression + Ruff/Mypy (không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-02B-C1 (Antigravity)

- `READY_FOR_REVIEW CI-02B-C1`
- **File đổi (thu gọn tối thiểu; không đụng connector/worker, conftest, migrations, `.env`, secrets, DB vận hành)**:
  - `bridge/app/autosale/ai_director.py`:
    - Xóa toàn bộ 6 helper resolve/decrypt/validate chỉ phục vụ denial (`_reload_fresh_connection`, `_validate_director_account`, `_validate_director_local_thread`, `_handle_director_meta_write`, `_handle_director_zalo_send`, `_handle_director_pancake_reply`), xóa các raw dispatch branches và imports không còn dùng (`meta_graph`, `pancake_chat`, `zalo_mcp`, `ExternalConnection`, `MessengerMode`, cũng như các hàm gửi trực tiếp).
    - Chặn sớm bằng 1 nhánh duy nhất sau argument validation + `STOP_ALL` cho `meta_page_reply_or_post`, `zalo_send_message_safe`, `pancake_reply_safe`: trả `ok=False, delivery_status="blocked", error=f"RAW_OUTBOUND_TOOL_BLOCKED:{valid_tool}"` cùng `recommended_workflow` thật (`draft_proactive_outreach|schedule_or_run_followups|...`). Không đọc connection/credential hay query account/thread khi mọi trường hợp đều bị chặn.
    - Cập nhật mô tả 3 tool trong `TOOL_SCHEMAS` ghi rõ `[BỊ CHẶN — FAIL-CLOSED]` và hướng sang `draft_proactive_outreach` / `schedule_or_run_followups` / quy trình duyệt bài / Sale trả lời trong Hộp chat (không hứa gửi trực tiếp trong `FULL_AUTO`).
  - `bridge/tests/test_ci02b_director_handoff.py`:
    - Giữ nguyên tuyệt đối reviewer test đầu tiên (`test_director_meta_reply_does_not_send_into_human_active_thread`).
    - Rút gọn các test CI-02B thành parameterized behavioral cases: chặn sớm cả 3 raw tools (`reply_messenger`/`post`/`reply_comment`, Zalo, Pancake) không đụng resolver/credential/transport, không tạo `Conversation`/`Task` mới; `STOP_ALL` vẫn trả `STOP_ALL_ACTIVE` + `blocked_by_stop_all=True`; `approve_and_execute_decision` và `run_autonomous_cycle` ghi nhận `FAILED` không báo delivered giả, trong khi `schedule_or_run_followups` xếp hàng `Task(origin=AI, PENDING)` + `QUEUED` (0 `HUMAN` task); kiểm `TOOL_SCHEMAS` mô tả trung thực.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-02B-C1` và `READY_FOR_REVIEW CI-02B-C1`.
- **Kết quả kiểm tra thực tế**:
  - Test mới (`uv run pytest -q tests/test_ci02b_director_handoff.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`21.81s`, **`11 passed in 15.34s`**).
  - Scoped regression 7 file (`test_ci02b_director_handoff.py`, `test_r1_director_and_followups_trust_boundary.py`, `test_r2_approval_audit_and_concurrency.py`, `test_r3a_catalog_truth_and_outreach.py`, `test_autosale_v2_and_ai_director.py`, `test_connectors_meta_zalo.py`, `test_pancake_chat_connector.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`122.07s`, **`68 passed, 1 warning in 114.38s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/autosale/ai_director.py tests/test_ci02b_director_handoff.py` → `EXIT=0` (`0.27s`, `All checks passed!`).
  - `uv run mypy app/autosale/ai_director.py` → `EXIT=0` (`6.12s`, `Success: no issues found in 1 source file`).
- **Giới hạn**: chỉ kiểm offline/mock scoped với SQLite tạm (không chạy full pytest suite trong lượt này); chưa kiểm chứng live Meta/Zalo/Pancake hay PostgreSQL.
- Dừng sửa và bàn giao cho Codex review `CI-02B-C1`.


## 2026-12-10 — RECEIVED CI-04A (Antigravity — Audit-only)

- `RECEIVED CI-04A`: Antigravity đã nhận task `CI-04A` (audit-only) theo `docs/38-antigravity-current-task.md` và `docs/42-ci04a-next-feature-audit.md`.
- Phạm vi: chỉ đọc source/tests (tuyệt đối giữ nguyên 100% source và tests trong lúc Codex chạy full suite SQLite + PostgreSQL), rà kỹ các đường outbound ngoài Director, Inbox, phối hợp Sale, CRM/pipeline, follow-up và dashboard; chọn tối đa 5 việc kế tiếp có bằng chứng source/repro rõ và ghi vào `docs/43-next-feature-audit.md` + `READY_FOR_REVIEW CI-04A` trong `docs/39-continuous-improvement-progress.md`.


## 2026-12-10 — READY_FOR_REVIEW CI-04A (Antigravity — Audit-only)

- `READY_FOR_REVIEW CI-04A`
- **Chế độ thực hiện**: Audit-only (0 file source/test/config bị sửa; giữ nguyên 100% `bridge/` trong lúc Codex chạy full validation SQLite + PostgreSQL).
- **File tài liệu đã tạo/cập nhật**:
  - `docs/43-next-feature-audit.md`: báo cáo audit đầy đủ với 5 việc kế tiếp có bằng chứng `file:line`, phần đã có cần tái dùng, phạm vi diff nhỏ, đề xuất repro offline, tiêu chí nghiệm thu và giới hạn chưa live; ghi rõ các khu vực đã đủ nền tảng không bịa thiếu.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-04A` và `READY_FOR_REVIEW CI-04A`.
- **Tóm tắt 5 việc ưu tiên đề xuất (xếp theo rủi ro an toàn trước)**:
  1. **[P0] Pancake outbound ambiguity, fake `sent_id` (`sent_<uuid>` / `"None"`) và worker đánh `FAILED` thay vì `UNCERTAIN`** (`pancake_chat.py:223-247, 1060-1106`; `worker.py:1081-1141`).
  2. **[P0] 4 đường HTTP outbound ngoài Director bỏ qua `AccountLock`/fencing/idempotency và che `uncertain`** (`routes_ops.py:2064-2155` `private_reply`, `closing_suite.py:978-1140` `reachout_lead_via_zalo`, `routes_connections.py:440-455, 585-609, 786-812`).
  3. **[P0] `set-handoff` 1 hội thoại sang `AI_AUTO` tự ý nâng `Account.messenger_mode = AI_AUTO` cho cả tài khoản** (`routes_ops.py:1727-1731`).
  4. **[P0/P1] `trigger_or_process_due_care_schedules` (`retention_and_qa.py:201-325`) bỏ qua kiểm `AI_AUTO`/`READY`, dùng ORM stale và đánh `SENT` giả ngay khi mới queue `Task(PENDING)`**.
  5. **[P1] Lệch định tuyến connector Meta/Pancake theo prefix `account.id` (`worker.py:349-354` vs `:793`, `routes_ops.py:2192`) và `submitExtendedHumanReply` (`app.js:3331-3376`) thiếu `allowedStatuses`/`jsonParseFailed` guard**.
- **Giới hạn**: Đánh giá read-only từ source/tests hiện tại; không chạy full suite, không tạo test đỏ mới, không gọi mạng thật hay chạm DB vận hành.
- Dừng và chờ Codex review `CI-04A` và chọn đúng 1 task kế tiếp.


## 2026-12-10 — RECEIVED CI-02C (Antigravity)

- `RECEIVED CI-02C`: Antigravity đã nhận task `CI-02C` theo `docs/38-antigravity-current-task.md` và `docs/44-ci02c-pancake-send-certainty.md`.
- Phạm vi: sửa tối thiểu `bridge/app/connectors/pancake_chat.py` (`_pancake_request`, `pancake_reply_conversation`) và nhánh Pancake trong `bridge/app/core/worker.py` (không fake `sent_id`/`"None"`/`bool`/`list`/`dict`, fail-closed `uncertain=True` cho timeout/malformed/unconfirmed, worker truyền vào `TaskStatus.UNCERTAIN` không retry và không chế `pk_out_<task.id>`); giữ toàn bộ 9 reviewer cases trong `bridge/tests/test_ci02c_pancake_send_certainty.py`, bổ sung ca gọn theo yêu cầu và chạy test mới trước rồi scoped regression + Ruff/Mypy (không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-02C (Antigravity)

- `READY_FOR_REVIEW CI-02C`
- **File đổi (chỉ 2 file production, 1 file test CI-02C và nhật ký; không đụng Zalo/Meta/Director/conftest/migrations/secrets/DB vận hành)**:
  - `bridge/app/connectors/pancake_chat.py`:
    - `_pancake_request`: giữ nguyên contract tuple `(ok, status, data)`; phản hồi non-JSON hoặc scalar-JSON không bao giờ tính `ok=True`; trên write (`POST`/`PUT`/`PATCH`/`DELETE`), lỗi transport/timeout, HTTP 2xx non-JSON hoặc HTTP 5xx gắn `_transport_uncertain=True` với mã lỗi tĩnh (`TRANSPORT_ERROR:<Exc>`, `NON_JSON_RESPONSE:<status>`, `INVALID_JSON_RESPONSE:<status>`) không lộ nội dung tin, token hay response body; giữ nguyên lỗi `GET` không bị gắn `_transport_uncertain`, không retry/fallback.
    - `pancake_reply_conversation`: đọc tươi `Account` & `Conversation` (`select(...).execution_options(populate_existing=True)`); trả `ok=False, uncertain=True` cho mọi lỗi transport/mơ hồ; kiểm tra cờ `uncertain`/`ok: false`/`success: false`/`error` ở cả root và `data`; chỉ chấp nhận scalar `id` hợp lệ (`str` không rỗng hoặc `int` không phải `bool`, từ chối `None`/`bool`/`list`/`dict` và bỏ hoàn toàn việc chế `sent_<uuid>` hay `"None"`); nếu thiếu/mơ hồ trả `ok=False, uncertain=True` và không ghi `Message` thành công giả; lỗi từ chối rõ ràng (4xx) giữ `uncertain=False`.
  - `bridge/app/core/worker.py`:
    - Nhánh Pancake trong `_execute_connector_outbound_task`: bọc `try/except` quanh `pancake_reply_conversation`; truyền `uncertain=True`, exception sau attempt, response non-dict/lỗi mơ hồ, và thiếu/invalid `message_id` vào `TaskStatus.UNCERTAIN` (không đánh `FAILED` nhầm, không chế `f"pk_out_{task.id}"` báo `SUCCEEDED`, tick sau không retry); rejection chắc chắn vẫn giữ `TaskStatus.FAILED`; giữ nguyên lock/fencing/idempotency và reconciliation khi thành công có `message_id` thật.
  - `bridge/tests/test_ci02c_pancake_send_certainty.py`:
    - Giữ nguyên tuyệt đối 9 reviewer cases ban đầu (`test_ambiguous_pancake_response_is_not_delivery`).
    - Bổ sung 2 hàm test gọn: success ID string/int thật, explicit 4xx rejection (`uncertain=False`), không lộ token/SĐT/HTML body và 0 `Message` giả, `GET` lỗi không gắn `_transport_uncertain`; và parameterized worker cases (`uncertain`, missing `message_id`, bool `message_id`, raised exception → `UNCERTAIN` không retry; definite rejection → `FAILED`).
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-02C` và `READY_FOR_REVIEW CI-02C`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci02c_pancake_send_certainty.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`21.08s`, `9 failed in 14.86s`).
  - Test mới sau sửa (`uv run pytest -q tests/test_ci02c_pancake_send_certainty.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`55.83s`, **`15 passed in 49.88s`**).
  - Scoped regression 5 file (`test_pancake_chat_connector.py`, `test_realtime_omnichannel_and_preapproved_post.py`, `test_standalone_omnichannel_sync_and_r2.py`, `test_zalo_pancake_and_reasoning_brain.py`, `test_inbox_r1_status.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`53.82s`, **`19 passed, 1 warning in 46.92s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/connectors/pancake_chat.py app/core/worker.py tests/test_ci02c_pancake_send_certainty.py` → `EXIT=0` (`0.26s`, `All checks passed!`).
  - `uv run mypy app/connectors/pancake_chat.py app/core/worker.py` → `EXIT=0` (`8.63s`, `Success: no issues found in 2 source files`).
- **Giới hạn**: chỉ kiểm offline với HTTP `MockTransport` và SQLite tạm (không chạy full suite trong lượt này); chưa kiểm chứng Pancake Public API v2 live hay PostgreSQL.
- Dừng sửa và bàn giao cho Codex review `CI-02C`.


## 2026-12-10 — RECEIVED CI-02C-C1 (Antigravity)

- `RECEIVED CI-02C-C1`: Antigravity đã nhận yêu cầu sửa `CI-02C-C1` theo đầu `docs/38-antigravity-current-task.md` và cuối `docs/44-ci02c-pancake-send-certainty.md`.
- Phạm vi: sửa tối thiểu trong `bridge/app/connectors/pancake_chat.py` (ưu tiên kiểm tra uncertainty root/nested/transport trước nhánh `if not ok` và trả mã lỗi tĩnh không dump upstream error) và `bridge/app/core/worker.py` (kết quả thiếu/sai kiểu bool `ok` như `{}` hoặc `{"ok": "yes"}` phải phân loại `TaskStatus.UNCERTAIN`, chỉ definite `ok is False` không mơ hồ mới `FAILED`); giữ nguyên 19 cases trong `bridge/tests/test_ci02c_pancake_send_certainty.py`; chạy test mới trước, xanh rồi mới chạy scoped regression 5 file + Ruff/Mypy (không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-02C-C1 (Antigravity)

- `READY_FOR_REVIEW CI-02C-C1`
- **File đổi (chỉ 2 source files + nhật ký; giữ nguyên tuyệt đối 19 cases trong `bridge/tests/test_ci02c_pancake_send_certainty.py`)**:
  - `bridge/app/connectors/pancake_chat.py` (`pancake_reply_conversation`): ưu tiên kiểm `explicit_uncertain` (`_transport_uncertain` hoặc `uncertain=True` ở root/`data`) **trước** nhánh `if not ok` để cờ `error`/`success=False` không che mất uncertainty; trả mã lỗi tĩnh (`PANCAKE_SEND_UNCERTAIN` hoặc mã transport tĩnh) mà không dump lỗi upstream.
  - `bridge/app/core/worker.py` (nhánh Pancake): bổ sung `or res_pk_dict.get("ok") is not False` vào `is_uncertain_pk` để kết quả thiếu hoặc sai kiểu bool `ok` (như `{}` hay `{"ok": "yes"}`) luôn phân loại `TaskStatus.UNCERTAIN`; chỉ definite `ok is False` không mơ hồ mới đánh `TaskStatus.FAILED`.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-02C-C1` và `READY_FOR_REVIEW CI-02C-C1`.
- **Kết quả kiểm tra thực tế**:
  - Test mới (`uv run pytest -q tests/test_ci02c_pancake_send_certainty.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`34.23s`, **`19 passed in 27.92s`**).
  - Scoped regression 5 file (`test_pancake_chat_connector.py`, `test_realtime_omnichannel_and_preapproved_post.py`, `test_standalone_omnichannel_sync_and_r2.py`, `test_zalo_pancake_and_reasoning_brain.py`, `test_inbox_r1_status.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`54.0s`, **`19 passed, 1 warning in 46.86s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/connectors/pancake_chat.py app/core/worker.py tests/test_ci02c_pancake_send_certainty.py` → `EXIT=0` (`0.3s`, `All checks passed!`).
  - `uv run mypy app/connectors/pancake_chat.py app/core/worker.py` → `EXIT=0` (`6.4s`, `Success: no issues found in 2 source files`).
- **Giới hạn**: chỉ kiểm offline với HTTP mock và SQLite tạm (không chạy full suite trong lượt này); chưa kiểm Pancake live hay PostgreSQL.
- Dừng sửa và bàn giao cho Codex review `CI-02C-C1`.


## 2026-12-10 — RECEIVED CI-05A (Antigravity)

- `RECEIVED CI-05A`: Antigravity đã nhận task `CI-05A` theo đầu `docs/38-antigravity-current-task.md` và `docs/45-ci05a-handoff-account-scope.md`.
- Phạm vi: sửa tối thiểu `bridge/app/api/routes_ops.py` (`set_conversation_handoff_state_endpoint`) và `bridge/app/autosale/inbox_pro.py` (`trigger_ai_for_inbound_conversation`) để bỏ tự promote `Account.messenger_mode`, đọc tươi + khóa hàng `Conversation`/`Account`, validate `handoff_state` (trả 400 trước mutation nếu sai), fail closed nhánh `AI_AUTO` khi account không ở `AI_AUTO` (giữ positive path khi account đã `AI_AUTO`); giữ nguyên 4 reviewer cases trong `bridge/tests/test_ci05a_handoff_account_scope.py`, bổ sung ca test gọn và cập nhật fixture `test_inbox_ux_fixes_v24.py` theo contract mới; chạy test mới trước rồi scoped regression + Ruff/Mypy + Node state-races (không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-05A (Antigravity)

- `READY_FOR_REVIEW CI-05A`
- **File đổi (chỉ 2 source files + 2 test files + nhật ký; giữ nguyên mọi reviewer fix trước đó và dirty work)**:
  - `bridge/app/api/routes_ops.py` (`set_conversation_handoff_state_endpoint`):
    - Xác thực `handoff_state` thuộc `{HUMAN_ACTIVE, AI_DRAFT, AI_AUTO, WAITING_HUMAN}` và trả HTTP 400 trước bất kỳ mutation nào nếu không hợp lệ.
    - Đọc tươi và khóa hàng `Conversation` bằng `select(Conversation).where(...).with_for_update().execution_options(populate_existing=True)` trước khi tăng `handoff_version` (không ghi đè từ ORM stale).
    - Bỏ hoàn toàn đoạn tự promote `Account.messenger_mode = AI_AUTO`; giữ `commit_takeover` cho `HUMAN_ACTIVE`, giữ auth/CSRF và JSON contract.
  - `bridge/app/autosale/inbox_pro.py` (`trigger_ai_for_inbound_conversation`):
    - Đọc tươi `Conversation` và `Account` bằng `select(...).execution_options(populate_existing=True)`.
    - Bỏ tự promote `acc.messenger_mode = AI_AUTO`; fail closed nhánh `AI_AUTO` trả `ok=False, action=f"SKIPPED_ACCOUNT_MODE:{acc.messenger_mode}"` khi `acc.messenger_mode != AI_AUTO` (không xếp hàng `Task` AI). Giữ nguyên nhánh positive `AI_AUTO` khi tài khoản đã bật `AI_AUTO` rõ ràng và giữ nguyên nhánh `AI_DRAFT`.
  - `bridge/tests/test_ci05a_handoff_account_scope.py`:
    - Giữ nguyên tuyệt đối 4 reviewer regressions ban đầu (`test_conversation_handoff_does_not_enable_account_wide_auto` và `test_inbound_trigger_preserves_account_ceiling`).
    - Bổ sung 2 test gọn: positive queue `Task(origin=AI, MESSENGER_SEND, PENDING)` khi account đã `AI_AUTO` rõ ràng; và invalid `handoff_state` trả HTTP 400 không mutate/không tăng version + stale identity-map `Conversation` không làm lùi `handoff_version`.
  - `bridge/tests/test_inbox_ux_fixes_v24.py` (`test_ai_auto_and_ai_draft_trigger_on_handoff_switch`):
    - Giữ nguyên bước `AI_DRAFT` và toàn bộ assertions về draft/task; trước bước positive `AI_AUTO`, fixture bật rõ `acc.messenger_mode = MessengerMode.AI_AUTO.value` thay vì dựa vào route tự promote.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-05A` và `READY_FOR_REVIEW CI-05A`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci05a_handoff_account_scope.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`14.8s`, `4 failed in 8.79s`).
  - Test mới sau sửa (`uv run pytest -q tests/test_ci05a_handoff_account_scope.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`18.76s`, **`6 passed in 12.31s`**).
  - Scoped regression 6 file (`test_inbox_ux_fixes_v24.py` gồm HTTP auth/CSRF, `test_r1_director_and_followups_trust_boundary.py`, `test_r2_approval_audit_and_concurrency.py`, `test_t03_t04_locks_quarantine_and_race.py`, `test_javis_inbox_integration.py`, `test_inbox_qa_ai_errors.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`108.48s`, **`54 passed, 1 warning in 100.92s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/api/routes_ops.py app/autosale/inbox_pro.py tests/test_ci05a_handoff_account_scope.py tests/test_inbox_ux_fixes_v24.py` → `EXIT=0` (`0.29s`, `All checks passed!`).
  - `uv run mypy app/api/routes_ops.py app/autosale/inbox_pro.py` → `EXIT=0` (`7.74s`, `Success: no issues found in 2 source files`).
  - `node tests/check_inbox_state_races.mjs` → `EXIT=0` (`0.31s`, 9/9 PASS).
- **Giới hạn**: chỉ kiểm offline với SQLite tạm và Node VM (không chạy full suite trong lượt này); chưa kiểm chứng PostgreSQL concurrency hay thao tác live.
- Dừng sửa và bàn giao cho Codex review `CI-05A`.


## 2026-12-10 — RECEIVED CI-08A (Antigravity)

- `RECEIVED CI-08A`: Antigravity đã nhận task `CI-08A` theo đầu `docs/38-antigravity-current-task.md` và `docs/46-ci08a-care-queue-truth.md`.
- Phạm vi: sửa tối thiểu `bridge/app/autosale/retention_and_qa.py` (`trigger_or_process_due_care_schedules` — eligibility `ACTIVE`/không stop/`AI_AUTO`/`READY`/`STOP_ALL=False`, đọc tươi/khóa hàng, idempotency `care:<schedule.id>` chống duplicate/`IntegrityError`, ghi `QUEUED` không `SENT`) và `bridge/app/web/templates/ai_hub.html` (hiển thị nhãn `QUEUED` trung thực, không hiện unknown thành Đã hủy); giữ nguyên 6 reviewer cases trong `bridge/tests/test_ci08a_care_queue_truth.py`, bổ sung ca gọn, chạy test mới trước rồi scoped regression + Ruff/Mypy (không làm CI-08B, không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-08A (Antigravity)

- `READY_FOR_REVIEW CI-08A`
- **File đổi (chỉ 2 source files + 1 comment ORM + 1 test file + nhật ký; không thêm bảng/cột/migration, không làm CI-08B, giữ nguyên toàn bộ dirty work và reviewer fixes trước đó)**:
  - `bridge/app/autosale/retention_and_qa.py` (`trigger_or_process_due_care_schedules`):
    - Đọc tươi và khóa hàng `Conversation` và `PostPurchaseCareSchedule` (`select(...).with_for_update().execution_options(populate_existing=True)`), đọc tươi `Account` (`populate_existing=True`) và kiểm `is_stop_all_enabled(db)` trước khi quyết định auto-queue.
    - Chỉ auto-queue khi `autonomous_send=True`, `STOP_ALL=False`, `acc.status == ACTIVE`, `not acc.stop_flag`, `acc.messenger_mode == AI_AUTO`, `conv.handoff_state == AI_AUTO`, `conv.sync_state == READY`. Giữ nguyên mặc định `autonomous_send=False`, nhánh tạo nháp (`DRAFT_CREATED`) và nội dung chăm sóc hiện có.
    - Giữ idempotency key `care:<schedule.id>`: kiểm `existing_task` trước khi tạo mới (không tự replay `SENDING`/`UNCERTAIN`/`FAILED`; chỉ chuẩn hóa `SCHEDULED`/`DRAFT_CREATED` → `QUEUED` nếu `existing_task` đang `PENDING`), bọc tạo `Task(PENDING)` + `OutboundDispatch` + `row.status = "QUEUED"` trong savepoint `db.begin_nested()` và bắt `IntegrityError` (expire row, bỏ qua an toàn) để nhiều luồng/lần gọi force đồng thời không tạo trùng dispatch hay ném `IntegrityError`.
    - Ghi `row.status = "QUEUED"` thay vì `"SENT"` giả khi xếp hàng `Task(PENDING)`.
  - `bridge/app/web/templates/ai_hub.html`:
    - Cập nhật badge trạng thái bảng retention: `QUEUED` → `badge-warn` (`Đang chờ gửi (Queued)`), `SENT` → `badge-ok` (`Đã gửi (Sent)`), `SCHEDULED` (`Đã hẹn lịch`), `DRAFT_CREATED` (`Đã tạo nháp trong Inbox`), `CANCELLED` → `badge-neutral` (`Đã hủy`), và mọi trạng thái lạ khác hiển thị nguyên `{{ r.status }}` thay vì gộp vào `Đã hủy`.
  - `bridge/app/core/models.py`:
    - Chỉ cập nhật comment dòng `PostPurchaseCareSchedule.status` bổ sung `QUEUED` (0 thay đổi schema/migration).
  - `bridge/tests/test_ci08a_care_queue_truth.py`:
    - Giữ nguyên tuyệt đối 6 reviewer cases (`test_care_queue_eligibility_and_status`) và bài race 8 luồng (`test_concurrent_care_force_creates_one_dispatch`).
    - Bổ sung gọn các ca: `STOP_ALL`, tài khoản `PAUSED`/`stop_flag`, `HUMAN_ACTIVE`, `BACKFILLING`; stale Session trên cả `Conversation` và `Account`; default `autonomous_send=False` chỉ tạo draft; positive `AI_AUTO`/`READY` ghi đúng `expected_handoff_v`/`expected_context_v` và không replay `Task(UNCERTAIN)`; kiểm render `ai_hub.html` với `QUEUED`, `SENT`, `CANCELLED` và trạng thái unknown.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-08A` và `READY_FOR_REVIEW CI-08A`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci08a_care_queue_truth.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`19.13s`, `6 failed in 13.28s`).
  - Test mới sau sửa (`uv run pytest -q tests/test_ci08a_care_queue_truth.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`31s`, **`14 passed in 20.24s`**, gồm 6 reviewer cases + 8-thread race + các ca bổ sung + render HTML).
  - Scoped regression 5 file (`test_phase3_retention_and_qa_v23.py`, `test_r1_director_and_followups_trust_boundary.py`, `test_r2_approval_audit_and_concurrency.py`, `test_r3c3_automation_opt_in.py`, `test_autosale_v2_and_ai_director.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`1m52s`, **`57 passed, 1 warning in 99.44s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/autosale/retention_and_qa.py app/core/models.py tests/test_ci08a_care_queue_truth.py` → `EXIT=0` (`All checks passed!`).
  - `uv run mypy app/autosale/retention_and_qa.py app/core/models.py` → `EXIT=0` (`Success: no issues found in 2 source files`).
- **Giới hạn**: chỉ kiểm offline với SQLite tạm và Jinja template (không chạy full suite trong lượt này); chưa kiểm chứng PostgreSQL concurrency thật hay gửi tin live; đối soát `SENT` theo worker dispatch và hủy pending task để dành riêng cho `CI-08B`.
- Dừng sửa và bàn giao cho Codex review `CI-08A`.


## 2026-12-10 — RECEIVED CI-08A-C1 (Antigravity)

- `RECEIVED CI-08A-C1`: Antigravity đã nhận yêu cầu sửa `CI-08A-C1` theo đầu `docs/38-antigravity-current-task.md` và phần review cuối `docs/46-ci08a-care-queue-truth.md`.
- Phạm vi: sửa tối thiểu `bridge/app/autosale/retention_and_qa.py` dùng native no-op `UPDATE Conversation` (như pattern trong `followups.py`) trước khi đọc tươi `Conversation`/`PostPurchaseCareSchedule`/`Account`/`Task`/`Message`, giữ thứ tự khóa nhất quán `Conversation` → `PostPurchaseCareSchedule`, commit/rollback theo từng lịch để serialize cả nhánh auto và draft trên SQLite lẫn PostgreSQL; bỏ `begin_nested()` / `except IntegrityError` dư thừa nuốt lỗi; không dùng process-local lock; giữ nguyên 15 cases trong `bridge/tests/test_ci08a_care_queue_truth.py`. Chạy test mới trước, xanh rồi mới scoped regression + Ruff/Mypy (không full suite, không CI-08B).


## 2026-12-10 — READY_FOR_REVIEW CI-08A-C1 (Antigravity)

- `READY_FOR_REVIEW CI-08A-C1`
- **File đổi (chỉ 1 file source + nhật ký; giữ nguyên tuyệt đối 15 cases trong `bridge/tests/test_ci08a_care_queue_truth.py` và các file CI-08A đã đạt)**:
  - `bridge/app/autosale/retention_and_qa.py` (`trigger_or_process_due_care_schedules`):
    - Thêm native DB write lock bằng no-op `update(Conversation).where(Conversation.id == conv_id).values(id=Conversation.id).execution_options(synchronize_session=False)` (cùng pattern với `followups.py::schedule_followups_for_conversation` và cùng thứ tự khóa `Conversation` → `PostPurchaseCareSchedule`) ngay đầu mỗi lượt xử lý lịch, trước khi đọc tươi `Conversation`, `PostPurchaseCareSchedule` (`with_for_update()`), `Account`, `Task`, và `Message`.
    - Commit/rollback theo từng lịch để giữ khóa ngắn nhất và serialize thực sự trên cả SQLite lẫn PostgreSQL cho cả nhánh `autonomous_send=True` (auto queue) lẫn `autonomous_send=False` (draft `Message`).
    - Bỏ hoàn toàn `begin_nested()`, `except IntegrityError:` và import `IntegrityError` dư thừa; không dùng process-local lock; đọc tươi `existing_msg` bằng `select(Message).where(Message.source_id == src_key).execution_options(populate_existing=True)` trong nhánh draft sau khi đã giữ khóa.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-08A-C1` và `READY_FOR_REVIEW CI-08A-C1`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci08a_care_queue_truth.py -k test_concurrent_care_force_creates_one_dispatch`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`18s`, `1 failed, 1 passed, 13 deselected in 7.18s`; draft lỗi `UNIQUE constraint failed: messages.channel_type, messages.account_id, messages.external_msg_id`).
  - Test CI-08A-C1 sau sửa (`uv run pytest -q tests/test_ci08a_care_queue_truth.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`34s`, **`15 passed in 23.34s`**, gồm 6 reviewer cases + 2 ca race 8 luồng `auto=True/False` + các ca bổ sung + render HTML).
  - Scoped regression 5 file (`test_phase3_retention_and_qa_v23.py`, `test_r1_director_and_followups_trust_boundary.py`, `test_r2_approval_audit_and_concurrency.py`, `test_r3c3_automation_opt_in.py`, `test_autosale_v2_and_ai_director.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`1m52s`, **`57 passed, 1 warning in 99.65s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/autosale/retention_and_qa.py app/core/models.py tests/test_ci08a_care_queue_truth.py` → `EXIT=0` (`All checks passed!`).
  - `uv run mypy app/autosale/retention_and_qa.py app/core/models.py` → `EXIT=0` (`Success: no issues found in 2 source files`).
- **Giới hạn**: chỉ kiểm thực thi offline trên SQLite tạm (không chạy full suite, chưa chạy test opt-in PostgreSQL thật hay gửi tin live); semantics khóa `UPDATE Conversation` → `FOR UPDATE PostPurchaseCareSchedule` đã kiểm trên source cho cả SQLite và PostgreSQL; `CI-08B` để riêng.
- Dừng sửa và bàn giao cho Codex review `CI-08A-C1`.


## 2026-12-10 — RECEIVED CI-08B (Antigravity)

- `RECEIVED CI-08B`: Antigravity đã nhận task `CI-08B` theo đầu `docs/38-antigravity-current-task.md` và `docs/47-ci08b-care-cancel-dispatch.md`.
- Phạm vi: sửa tối thiểu `bridge/app/autosale/retention_and_qa.py` (`cancel_post_purchase_care`) dùng native conditional `UPDATE` tại DB write time hủy `Task` cùng `idempotency_key="care:<schedule.id>"` (đúng `account_id`/`conversation_id`) khi đang `PENDING`/`LEASED` → `CANCELLED_STALE`, cập nhật `OutboundDispatch(queued)` → `cancelled` chỉ cho task đã hủy, serialize cùng thứ tự khóa với `CI-08A` (`Conversation` → `PostPurchaseCareSchedule`) trong cùng transaction; tuyệt đối không đổi `SENDING`/`UNCERTAIN`/`SUCCEEDED`/`FAILED` hay mở đường replay; giữ nguyên 4 reviewer cases trong `bridge/tests/test_ci08b_care_cancel_dispatch.py`, bổ sung ca gọn, chạy test mới trước rồi scoped regression + Ruff/Mypy (không CI-08C, không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-08B (Antigravity)

- `READY_FOR_REVIEW CI-08B`
- **File đổi (chỉ 1 file source + 1 file test + nhật ký; giữ nguyên mọi reviewer fixes CI-08A-C1, không đụng worker/engine/UI/schema/CI-08C)**:
  - `bridge/app/autosale/retention_and_qa.py` (`cancel_post_purchase_care`):
    - Serialize cùng thứ tự khóa với `trigger_or_process_due_care_schedules`: native no-op `update(Conversation).where(Conversation.id == conv_id).values(id=Conversation.id)` trước rồi đọc tươi & khóa `PostPurchaseCareSchedule` (`with_for_update()` + `populate_existing=True`).
    - Thực hiện native conditional `UPDATE Task` tại DB write time cho `Task.idempotency_key == f"care:{row.id}"`, đúng `account_id` và `conversation_id`, chỉ khi `status IN ('PENDING', 'LEASED')` → `CANCELLED_STALE` (tuyệt đối không chạm `SENDING`, `UNCERTAIN`, `SUCCEEDED`, `FAILED`).
    - Chỉ khi câu `UPDATE Task` có `rowcount > 0`, cập nhật `OutboundDispatch` cùng `task_id` đã chuyển `CANCELLED_STALE` và `account_id` từ `delivery_status == "queued"` → `"cancelled"`.
    - Chỉ đổi `row.status = "CANCELLED"` khi đang ở `("SCHEDULED", "DRAFT_CREATED", "QUEUED")` (giữ nguyên bằng chứng `SENT`, idempotent khi hủy lặp) và `db.commit()` trong cùng transaction (không `db.rollback()` làm mất caller edits).
  - `bridge/tests/test_ci08b_care_cancel_dispatch.py`:
    - Giữ nguyên tuyệt đối 4 reviewer cases (`test_cancel_care_stops_only_unsent_task`).
    - Bổ sung gọn: bảo toàn `SUCCEEDED`/`FAILED` và dispatch kèm theo; stale Session khi `Task` đã sang `SENDING` trong DB; cách ly phạm vi không đụng schedule/task khác, cancel lặp idempotent, schedule không task, và kiểm chứng `engine.lease_next_task` không bao giờ lease lại task care đã hủy; race đồng thời giữa `cancel_post_purchase_care` và `trigger_or_process_due_care_schedules(autonomous_send=True, force_schedule_id=...)`.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-08B` và `READY_FOR_REVIEW CI-08B`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci08b_care_cancel_dispatch.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`11s`, `2 failed, 2 passed in 3.95s`).
  - Test CI-08B sau sửa (`uv run pytest -q tests/test_ci08b_care_cancel_dispatch.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`23s`, **`9 passed in 13.47s`**).
  - Scoped regression 4 file (`test_ci08a_care_queue_truth.py`, `test_phase3_retention_and_qa_v23.py`, `test_r1_director_and_followups_trust_boundary.py`, `test_r2_approval_audit_and_concurrency.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`1m21s`, **`53 passed, 1 warning in 72.16s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/autosale/retention_and_qa.py tests/test_ci08b_care_cancel_dispatch.py` → `EXIT=0` (`All checks passed!`).
  - `uv run mypy app/autosale/retention_and_qa.py` → `EXIT=0` (`Success: no issues found in 1 source file`).
- **Giới hạn**: chỉ kiểm offline trên SQLite tạm (không chạy full suite, chưa kiểm opt-in PostgreSQL thật hay gửi tin live); đối soát trạng thái care theo worker dispatch thuộc `CI-08C` riêng.
- Dừng sửa và bàn giao cho Codex review `CI-08B`.


## 2026-12-10 — RECEIVED CI-08C (Antigravity)

- `RECEIVED CI-08C`: Antigravity đã nhận task `CI-08C` theo đầu `docs/38-antigravity-current-task.md` và `docs/48-ci08c-care-delivery-status.md`.
- Phạm vi: sửa read-only projection trong `bridge/app/autosale/retention_and_qa.py` (`list_post_purchase_care_schedules`) đọc tươi theo batch `Task` (`care:<id>`) và `OutboundDispatch` (không N+1, không mutate DB/scheduling history, không đổi engine/worker) để tính trạng thái giao hàng thực tế (`QUEUED`/`SENDING`/`UNCERTAIN`/`FAILED`/`CANCELLED`/`SENT`/`UNCONFIRMED`) theo đúng bằng chứng + receipt hợp lệ + khớp `account_id`/`conversation_id`/`source_id`; cập nhật `bridge/app/web/templates/ai_hub.html` hiển thị nhãn Việt trung thực và cho phép hủy lịch `SCHEDULED`/`DRAFT_CREATED`/`QUEUED` qua form CSRF sẵn có (không thêm nút gửi lại cho `SENDING`/`UNCERTAIN`/`UNCONFIRMED`). Giữ nguyên 6 reviewer cases trong `bridge/tests/test_ci08c_care_delivery_status.py`, bổ sung ca gọn, chạy test mới trước rồi scoped regression + Ruff/Mypy (không full suite).


## 2026-12-10 — READY_FOR_REVIEW CI-08C (Antigravity)

- `READY_FOR_REVIEW CI-08C`
- **File đổi (chỉ 2 file source/template + 1 file test + nhật ký; giữ nguyên toàn bộ fixes CI-08A/CI-08B, không đụng engine/worker/schema/migration)**:
  - `bridge/app/autosale/retention_and_qa.py` (`list_post_purchase_care_schedules` + `_project_care_status`, `_has_valid_care_receipt`):
    - Read-only projection theo batch (tối đa 3 câu `SELECT`: schedules, tasks `care:<id>`, dispatches `task_id IN (...)`, không N+1) với `execution_options(populate_existing=True)` để đọc tươi DB ngay cả khi Session cache ORM cũ; không mutate `PostPurchaseCareSchedule` hay scheduling history.
    - Khớp chặt `Task.account_id == r.account_id`, `Task.conversation_id == r.conversation_id` và `OutboundDispatch.account_id == r.account_id`, `OutboundDispatch.source_id == f"br:care:{r.id}"`; bản ghi lệch identity không được dùng để xác nhận `SENT`.
    - Ánh xạ trung thực: `PENDING`/`LEASED` + `queued` → `QUEUED`; `SENDING`/`sending` → `SENDING`; `UNCERTAIN`/`uncertain` → `UNCERTAIN`; `FAILED`/`failed` → `FAILED`; `CANCELLED_STALE`/`cancelled` → `CANCELLED`; `SUCCEEDED` + `sent` + receipt không rỗng (`external_msg_id` hợp lệ) → `SENT`; thiếu hoặc mâu thuẫn bằng chứng thành công → `UNCONFIRMED`.
    - Bằng chứng `SENDING`/`UNCERTAIN`/`SENT` vẫn hiển thị ngay cả khi snapshot schedule là `CANCELLED`; lịch không có task giữ nguyên `SCHEDULED`/`DRAFT_CREATED`/`CANCELLED`, còn `SENT`/`QUEUED` cũ không có bằng chứng trả `UNCONFIRMED` (không sửa DB).
  - `bridge/app/web/templates/ai_hub.html`:
    - Cập nhật nhãn Việt rõ cho `SENDING` (`Đang gửi (Sending)`), `UNCERTAIN` (`Chưa rõ kết quả gửi (Uncertain)`), `FAILED` (`Gửi thất bại (Failed)`), `UNCONFIRMED` (`Chưa đủ bằng chứng gửi (Unconfirmed)`), giữ nhãn `QUEUED`/`SENT`/`CANCELLED` và hiển thị nguyên trạng thái lạ.
    - Cho phép hủy lịch `SCHEDULED`, `DRAFT_CREATED`, `QUEUED` qua form POST CSRF `/api/autosale/retention/{{ r.id }}/cancel` sẵn có; giữ trigger nháp chỉ cho `SCHEDULED`; giữ nút mở Inbox và không đưa nút gửi lại/replay cho `SENDING`/`UNCERTAIN`/`UNCONFIRMED`/`FAILED`/`SENT`; không lộ lỗi transport/token/customer text.
  - `bridge/tests/test_ci08c_care_delivery_status.py`:
    - Giữ nguyên tuyệt đối 6 reviewer cases (`test_care_list_projects_current_delivery_evidence`).
    - Bổ sung gọn: `LEASED`, `CANCELLED_STALE`, receipt trắng/mâu thuẫn, snapshot `CANCELLED` không che `SENDING`/`UNCERTAIN`/`SENT`; 4 ca mismatch `account_id`/`conversation_id`/`source_id`; 5 ca không có task (kể cả legacy `SENT`/`QUEUED` → `UNCONFIRMED`); kiểm chứng bulk read tươi không N+1 (`<= 3` SELECTs) sau raw SQL UPDATE; kiểm render `ai_hub.html` (nhãn Việt, nút cancel CSRF, trigger chỉ `SCHEDULED`, không nút replay).
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-08C` và `READY_FOR_REVIEW CI-08C`.
- **Kết quả kiểm tra thực tế**:
  - Repro trước sửa (`uv run pytest -q tests/test_ci08c_care_delivery_status.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=1` (`5 failed, 1 passed in 5.48s`).
  - Test CI-08C sau sửa (`uv run pytest -q tests/test_ci08c_care_delivery_status.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`36s`, **`24 passed in 29.40s`**).
  - Scoped regression 4 file (`test_ci08a_care_queue_truth.py`, `test_ci08b_care_cancel_dispatch.py`, `test_phase3_retention_and_qa_v23.py`, `test_inbox_ux_fixes_v24.py`, SQLite TEMP + `heuristic_fallback`) → `EXIT=0` (`1m1s`, **`32 passed, 1 warning in 52.99s`**; warning `StarletteDeprecationWarning` có sẵn).
  - `uv run ruff check app/autosale/retention_and_qa.py tests/test_ci08c_care_delivery_status.py` → `EXIT=0` (`All checks passed!`).
  - `uv run mypy app/autosale/retention_and_qa.py` → `EXIT=0` (`Success: no issues found in 1 source file`).
- **Giới hạn**: chỉ kiểm offline trên SQLite tạm và render Jinja template (không chạy full suite, chưa kiểm opt-in PostgreSQL thật hay gửi tin live).
- Dừng sửa và bàn giao cho Codex review `CI-08C`.


## 2026-12-10 — RECEIVED CI-04D (Antigravity — Audit-only, source freeze)

- `RECEIVED CI-04D`: Antigravity đã nhận task audit-only `CI-04D` theo đầu `docs/38-antigravity-current-task.md` và `docs/49-ci04d-post-retention-audit.md` trong lúc Codex chạy Full Validation 2 (SQLite + PostgreSQL trên source hash freeze).
- Cam kết tuyệt đối: 0 thay đổi source/tests/migrations/config/lockfile; chỉ đọc source hiện tại và ghi báo cáo tối đa 3 findings + chọn 1 task kế tiếp ưu tiên vào `docs/50-next-task-after-retention.md` và `READY_FOR_REVIEW CI-04D` vào `docs/39-continuous-improvement-progress.md`.


## 2026-12-10 — READY_FOR_REVIEW CI-04D (Antigravity — Audit-only, source freeze)

- `READY_FOR_REVIEW CI-04D`
- **Chế độ thực hiện**: Audit-only tuyệt đối (0 thay đổi source/tests/migrations/config/lockfile trong suốt thời gian source freeze).
- **File tài liệu đã tạo/cập nhật**:
  - `docs/50-next-task-after-retention.md`: báo cáo audit gọn với 3 findings có bằng chứng `file:line`, tái hiện offline (có xác minh thực tế qua script Node tạm ngoài workspace trong `$env:TEMP` và đã xóa), phạm vi diff tối thiểu, tiêu chí nghiệm thu và giới hạn chưa live; chọn đúng 1 task kế tiếp ưu tiên.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-04D` và `READY_FOR_REVIEW CI-04D`.
- **Tóm tắt 3 findings & ưu tiên đề xuất**:
  1. **[Ưu tiên #1 — Đề xuất chọn `CI-04E`] `submitExtendedHumanReply` (`app.js:3297-3383`)**: chưa có `allowedStatuses`/`jsonParseFailed` như `pkReplyForm`; `unknown`/`recorded_only` xóa composer/media/nháp và báo queued giả; `blocked` xóa mất composer/media/nháp dù không lưu DB; HTTP 200 JSON lỗi/thiếu `delivery_status` không hiện cảnh báo "chưa xác nhận trạng thái gửi — giữ nguyên bản nháp". Diff nhỏ 1 file JS + mở rộng `tests/check_inbox_send_races.mjs`.
  2. **[Ưu tiên #2] Lệch định tuyến connector Meta/Pancake theo prefix cứng `account.id`** (`worker.py:349-353, 671, 1081-1086`; `routes_ops.py:2200`): account không mang prefix `acc_meta_`/`acc_pancake_` dù thread có `meta_msg:`/`meta_cmt:`/`pancake:` bị rơi sang `DEFERRED_NO_BROWSER_PAGE`/Playwright và không chạy immediate tick.
  3. **[Ưu tiên #3] Guard `AccountLock` + chống ẩn `uncertain`/fake receipt cho 2 luồng gửi trực tiếp của Sale** (`routes_ops.py:2072-2163` `private_reply` và `closing_suite.py:1087-1159` `reachout_lead_via_zalo(send_now=True)`): giữ nguyên nút gửi thủ công, thêm khóa `AccountLock` + kiểm `ACTIVE`/`stop_flag`, không báo `sent` khi thiếu receipt và không rơi xuống draft khi `uncertain=True`.
- **Giới hạn**: Audit-only trên snapshot hiện tại (chỉ chạy 1 probe Node read-only trong `$env:TEMP` cho `app.js`); không chạy pytest/full suite, không gọi mạng thật hay chạm DB vận hành.
- Dừng và chờ Codex hoàn tất Full Validation 2, chốt source hashes và giao task kế tiếp.


## 2026-12-10 — RECEIVED CI-04E (Antigravity)

- `RECEIVED CI-04E`: Antigravity đã nhận task `CI-04E` theo đầu `docs/38-antigravity-current-task.md` và `docs/51-ci04e-extended-reply-status.md` (bản mới nhất).
- Phạm vi: chỉ sửa `submitExtendedHumanReply` trong `bridge/app/web/static/app.js` (whitelist `allowedStatuses`, `jsonParseFailed`, giữ composer/media/saved draft/AI draft banner khi unknown/missing/non-string/invalid JSON/HTTP error/`failed`/`blocked`, toast trung thực cho `recorded_only`/`ignored`/`queued`/`sent`/`uncertain`, giữ nguyên handler submit thường `pkReplyForm` và không sửa backend); mở rộng `bridge/tests/check_inbox_send_races.mjs` giữ nguyên 5 checks submit thường, chạy RED trước sửa → GREEN sau sửa + các JS regression checks (`node --check`, send/state/R7/polling/draft recovery; không full pytest).


## 2026-12-10 — READY_FOR_REVIEW CI-04E (Antigravity)

- `READY_FOR_REVIEW CI-04E`
- **File đổi (chỉ 1 file JS + 1 file Node test + nhật ký; 0 thay đổi backend/API/submit thường `pkReplyForm`/migrations/config)**:
  - `bridge/app/web/static/app.js` (`submitExtendedHumanReply`):
    - Bổ sung kiểm `jsonParseFailed`, `res.ok`, `data.ok === true`, `typeof data.delivery_status === "string"` và whitelist `allowedStatuses = new Set(["sent", "queued", "blocked", "failed", "uncertain", "recorded_only", "ignored"])` theo đúng pattern `pkReplyForm`.
    - Chỉ xóa composer/media/saved draft & ẩn AI draft banner khi `validPayload && st` và `st !== "failed" && st !== "blocked"` (bảo toàn composer/media/saved draft/AI draft banner trên `blocked`, `failed`, unknown/missing/non-string status, JSON hỏng và HTTP error; không tự retry).
    - Bổ sung nhánh `else if (res && res.ok)` cảnh báo trung thực chưa xác nhận trạng thái gửi & giữ nguyên bản nháp; tách toast trung thực cho `recorded_only` (lưu trên Bridge), `ignored` (trùng/bỏ qua), `queued` (hàng đợi chưa xác nhận tới khách), `sent`, `blocked`, `failed`, `uncertain`.
    - Giữ nguyên `targetConvId` capture, chống double-send, cách ly `A -> B`, bảo toàn edits/ảnh mới khi pending, `overrideText`/`clearComposerOnSuccess=false`, và không đụng handler submit thường `pkReplyForm`.
  - `bridge/tests/check_inbox_send_races.mjs`:
    - Giữ nguyên tuyệt đối 5 checks handler submit thường; thêm tùy chọn `fixture({includeExtended: true})` nạp trực tiếp slice `submitExtendedHumanReply` thật từ `app.js` (không copy harness sang file mới).
    - Bổ sung 3 checks: unknown/missing/non-string/whitespace status + invalid JSON/missing `.json()` + HTTP 422/500 errors; `blocked`/`failed` giữ composer/media/draft/banner + toast trung thực cho `uncertain`/`sent`/`queued`/`recorded_only`/`ignored`; double-click, `A -> B`, edits/ảnh mới khi pending, và AI `overrideText`.
  - `docs/39-continuous-improvement-progress.md`: ghi `RECEIVED CI-04E` và `READY_FOR_REVIEW CI-04E`.
- **Kết quả kiểm tra thực tế**:
  - RED trước sửa (`node tests/check_inbox_send_races.mjs`) → `EXIT=1` (5 checks thường PASS, 2 checks extended mới FAIL `'' !== 'draft A'` cho unknown status & blocked, 1 check extended concurrency PASS).
  - GREEN sau sửa (`node tests/check_inbox_send_races.mjs`) → `EXIT=0` (**8/8 PASS**).
  - `node --check app/web/static/app.js` → `EXIT=0`.
  - `node tests/check_inbox_state_races.mjs` → `EXIT=0` (**9/9 PASS**).
  - `node tests/check_r7_inbox_js.mjs` → `EXIT=0` (**PASS**).
  - `uv run python tests/check_inbox_list_polling.py` → `EXIT=0` (**PASS**).
  - `uv run python tests/check_inbox_draft_recovery.py` → `EXIT=0` (**PASS**).
- **Giới hạn**: chỉ kiểm offline qua Node VM và Playwright fixture local (không chạy full pytest vì chỉ đổi JS, không gọi mạng thật/Meta Graph/DB vận hành).
- Dừng sửa và bàn giao cho Codex review `CI-04E`.


## 2026-12-10 — RECEIVED CI-04F (Antigravity)

- `RECEIVED CI-04F`: Antigravity đã nhận task `CI-04F` theo đầu `docs/38-antigravity-current-task.md` và `docs/52-ci04f-connector-thread-routing.md`.
- Phạm vi: sửa tối thiểu `bridge/app/core/worker.py` (outer routing `run_account_tick` + fail-closed nhánh Pancake trong `_execute_connector_outbound_task` cho target không hợp lệ, giữ nguyên legacy `acc_meta_`/`acc_pancake_` và `ChannelType.ZALO` mà không suy Zalo chỉ từ prefix khi channel sai) và `bridge/app/api/routes_ops.py` (điều kiện immediate/background tick ở human reply và AI handoff; không viết lại `_resolve_conversation_inbox_type`); giữ nguyên 3 reviewer cases trong `bridge/tests/test_ci04f_connector_routing.py`, bổ sung ca gọn, chạy test mới trước rồi scoped regression + Ruff/Mypy (không full suite, không direct HTTP guards).
