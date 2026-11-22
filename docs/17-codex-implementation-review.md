# 17 — Codex implementation review và hàng đợi Antigravity

Ngày: 2026-11-21. Trạng thái: **Changes requested — chưa đạt cổng PoC/pilot**.

## Trạng thái mới nhất sau review đợt 3b

Codex chạy sau đợt3b: **88 passed, 1 warning**, Ruff passed, mypy passed (23 files). Hai reviewer regressions HUMAN Group quota và late completion ghi đè quarantine đã qua. IMP-01/02/03/04/05/08 đạt regression offline đã nêu; IMP-03/07 còn cần chứng minh tranh chấp PostgreSQL, lock/FK, fencing/generation. IMP-06/07/09/10/11 còn mở. Không suy kết quả offline thành chứng minh live. Bằng chứng và lịch sử ở docs18; assignment hiện hành đặt đầu docs18. Danh sách findings bên dưới giữ nguyên như snapshot review ban đầu.

Chủ shop yêu cầu Codex giám sát Antigravity, review rồi giao việc tiếp theo theo plan `15`; lặp cho đến khi hoàn tất phần được phép. Không tự chạy Facebook thật, gửi Telegram, đăng bài, đổi cấu hình bảo mật, dùng tài khoản/credential thật hoặc công bố production. Tiếp tục code và kiểm thử offline; thiếu đầu vào thật ghi Needs-owner/Needs-validation rồi chuyển việc độc lập kế tiếp. Không ghi đè DB hiện có; dùng DB tạm cho test.

## Baseline Codex tự kiểm tra

- `uv run pytest -q` tại `bridge/`: 14 passed, 1 warning (2026-11-21).
- `uv run ruff check .`: passed.
- `uv run mypy app`: failed, 6 lỗi `Result` không có `rowcount`, `app/core/engine.py` dòng 245, 269, 293, 337, 342, 612.
- `tests/conftest.py` chỉ tạo SQLite tạm; chưa có bằng chứng PostgreSQL tranh chấp đồng thời.
- Workspace hiện không có `.git`. Không tuyên bố có commit/diff git hoặc push.

## Findings cần xử lý

| ID | Mức | Bằng chứng | Yêu cầu nghiệm thu |
|---|---|---|---|
| IMP-01 | P0 | `app/api/__init__.py`: `/api/webhooks/chatwoot` nhận payload trực tiếp, không gọi HMAC verifier; mutation Admin không xác thực. `chatwoot.py` có verifier nhưng chưa nối endpoint. | Bảo vệ endpoint thật, fail closed khi thiếu secret; xác thực Admin, chặn CSRF cho form; HMAC phải dựa raw bytes. Kiểm thử endpoint từ chối payload không ký/sai chữ ký trước khi ghi DB. Xác định hợp đồng webhook Chatwoot v3.14 thật; không giả định Chatwoot gửi header tự chế. |
| IMP-02 | P0 | `FacebookGroupPipeline.process_scanned_post` chỉ nhánh SHADOW/AI_DRAFT rồi mọi mode khác đều vào enqueue. `authorize_dispatch` không chặn mode Group OFF/HUMAN_ONLY hoặc quyền Group đã tắt. Seed khởi động tạo 5 account `AI_AUTO`, `stop_flag=False`, bất chấp `default_shadow_mode`. | Allowlist AI_AUTO tại enqueue và final dispatch; kiểm lại mode/quyền Group/STOP tại gate. Seed mặc định SHADOW hoặc OFF; không tự nâng quyền. Test OFF/HUMAN_ONLY, đổi mode sau enqueue, tắt quyền Group sau enqueue, account không được phân công. |
| IMP-03 | P1 | `check_account_rate_limit` chỉ gọi khi enqueue; nhiều task queue trước khi gửi đều qua cùng quota. Author dedup check/record qua các transaction rời, không reservation atomic. | Quota và author reservation phải được kiểm/chốt tại gate cùng transaction khóa phù hợp; tính cả hành động đang gửi/UNCERTAIN; 2 account cùng author chỉ 1 được phép. Test quota khi đã có nhiều task queue và race bằng DB thật khi có môi trường. |
| IMP-04 | P1 | `catalog/media.py`: denylist bỏ sót IPv6, 172.16/12, DNS về private; `follow_redirects=True` không kiểm từng đích; đọc `resp.content` trước giới hạn 10MB. | Dùng stdlib ipaddress, validate DNS/redirect từng hop, giới hạn stream; không truy cập mạng thật trong test. Không tuyên bố chặn DNS rebinding nếu chưa pin kết nối/allowlist hợp lý. |
| IMP-05 | P1 | `docs/16` ghi Ready for PoC & Pilot Operations và kiểm chứng T03/T04; test dùng SQLite và gọi tuần tự. README ghi triển khai đầy đủ S1..S8. `poc_runner` đánh giá N2 dựa enum, không gửi/nhận thật. | Phân biệt implemented/offline tested/live unverified; bảng S0..S8 ghi bằng chứng và phần thiếu. PoC 72h/48h/30 ngày không được đánh PASS bằng fixture. |
| IMP-06 | P1 | `GroupPlaywrightDriver` nhận payload/list có sẵn, không có vòng lặp Playwright browser; `PersonalMessengerAdapter` mặc định dry_run, fallback Chatwoot conversation ID `1001`. `MetaPagesPublisher` mới tạo plan. | Lập inventory đường chạy end-to-end và stub; bỏ fallback routing 1001 để tránh nhầm khách; nối adapter/worker thật từng bước với fixture browser cục bộ. Không mở Facebook thật. |
| IMP-07 | P1 | Test SQLite không chứng minh `SKIP LOCKED`, `FOR UPDATE`, takeover race; nhánh acquire lock chưa có row có thể race insert. Fencing callback tùy chọn và supervisor state trong RAM chưa chứng minh out-of-process fencing. | Thêm suite PostgreSQL opt-in chạy 2 connection/transaction thực với synchronization; dùng DB test riêng, không destructive lên DB vận hành; khi chưa có Postgres ghi SKIPPED/Needs-validation. Fail closed nếu không chứng minh fence xong trước reclaim. |
| IMP-08 | P2 | `uv run mypy app` fail 6 lỗi SQLAlchemy `Result.rowcount`. | Sửa typing SQLAlchemy đúng kiểu, không tắt mypy hay bỏ qua toàn file. Ruff, mypy, pytest đạt. |
| IMP-09 | P1 | `infra/backup/manage_ops.ps1` không kiểm `$LASTEXITCODE` của docker/uv; restore chạy SQL trước khi STOP/quarantine, không `ON_ERROR_STOP`; backup ghi thẳng file đích và có thể báo xong khi dump thất bại. | Kiểm exit code mọi native command; backup file tạm rồi đổi tên khi thành công; fail closed restore, dừng worker trước restore, quarantine đúng PostgreSQL đích. Không chạy restore/firewall thật trong review. |
| IMP-10 | P1 | `ai/client.py`: direct_9router dùng timeout 2s thay config 25s, lỗi cả 2 model tự sinh deterministic success; audit ghi tokens 800/1500 và 150/300 cố định. Provider mode bất kỳ rơi vào heuristic. | Chỉ heuristic khi cấu hình test/offline rõ ràng; provider/mode lỗi phải fail closed, token từ usage thực hoặc unknown, không biến số giả thành chi phí/PoC-7. Test 2 model lỗi và mode không hợp lệ bằng mocked HTTP. |
| IMP-11 | P1 | `CatalogAdapter.make_task_validator` lỗi JSON SKU thành `[]` và cho qua; `verify_pre_send` thiếu fingerprint `orig` vẫn cho qua; `authorize_dispatch` validator là tùy chọn. | Payload thương mại thiếu/hỏng SKU/snapshot phải chặn; gate cho task AI thương mại phải bắt buộc validator; regression test malformed/missing fingerprint. Không làm hỏng tin HUMAN không chứa claim catalog. |

## Đợt giao việc 1 (đang chờ Antigravity)

1. Ưu tiên IMP-01, IMP-02 và sửa tính trung thực IMP-05. Không thêm abstraction/dependency không cần.
2. Thêm regression test cho endpoint/gate thật; giữ thay đổi gọn. Không chỉ test helper.
3. Chạy pytest, ruff, mypy; ghi kết quả thật, lỗi còn lại, file sửa vào `docs/18-antigravity-implementation-handoff.md`.
4. Dừng ở điểm bàn giao để Codex kiểm lại. Không tự đánh dấu findings Resolved và không tự bịa review Codex.

## Đợt tiếp theo sau review

- Đợt 2: IMP-03, IMP-04, IMP-08.
- Đợt 3: IMP-07 và đóng gaps chạy offline IMP-06 theo thứ tự S1 → S2 → S3; đối chiếu toàn bộ checklist `15` và quyết định hiện hành `09`.
- Đợt 4: IMP-09 và audit migration/triển khai, backup theo S6; chỉ kiểm bằng fixture, không restore DB thật hoặc chỉnh firewall.
- Đợt 5: IMP-10, IMP-11 theo cổng S1/S2; đánh giá lại guardrail từ final dispatch, không chỉ renderer.
- Cổng thật vẫn Needs-owner/Needs-validation nếu thiếu account test, Sheet thật, lịch sử chat đã duyệt, domain, PostgreSQL hoặc thời gian pilot.

## Bổ sung bằng chứng Codex

- Sau đợt2, kiểm tra tiếp IMP-03/07: `authorize_dispatch` khóa Account `FOR UPDATE` trước Conversation; `sync.py` vẫn khóa Conversation trước rồi flush Message/Task có FK tới Account. PostgreSQL FK `KEY SHARE` có thể xung đột Account `FOR UPDATE`, tạo chu kỳ Account→Conversation / Conversation→Account. Cần thống nhất cả ingest, không chỉ helper engine; test 2 connection thật trước khi xác nhận không deadlock. `authorize_dispatch` cũng phải từ chối nếu account/conversation/group target đổi giữa probe và lock, không đọc Group mới mà không khóa. Thiếu STOP_ALL row cần native bootstrap/lock fail closed, không coi hàng vắng là bằng chứng global gate đã serialize.
- Sau đợt2, miễn quota đang áp cho mọi `origin=HUMAN`, rộng hơn yêu cầu giữ ưu tiên HUMAN Messenger. Cần giới hạn miễn trừ theo `MESSENGER_SEND`; HUMAN Group/Post do hệ thống gửi vẫn phải qua F1. `complete_task_dispatch` hiện không kiểm trạng thái/generation trước khi ghi kết quả, có thể ghi đè QUARANTINED_RESTORE hoặc trạng thái terminal; đưa vào kiểm state machine/fencing IMP-07.
- Hướng sửa ngắn cho lock IMP-07: xem PostgreSQL `FOR NO KEY UPDATE` (`with_for_update(key_share=True)` khi `read=False`) cho Account không đổi primary key; vẫn serialize quota/operator updates nhưng tương thích FK KEY SHARE khi ingest tạo Task. Phải kiểm mọi Account→Task writer và test tranh chấp thật, không chỉ đổi một câu SELECT rồi tuyên bố hết deadlock.
- Bổ sung IMP-11: fingerprint hiện không chứa `model_name`/`battery_test` dù renderer dùng các dữ liệu này cho nội dung gửi khách. Khi model/tình trạng test pin đổi sau draft, kiểm cuối phải phát hiện thay đổi dữ liệu được dùng, không chỉ giá và tồn kho.

- URL validator hiện trả `True` cho `https://172.16.0.1/a.jpg`, `https://[::1]/a.jpg`, `https://[fd00::1]/a.jpg` (chạy trực tiếp hàm, không gọi mạng).
- Đính chính IMP-08: `Settings(_env_file=None).catalog_local_csv_path` tồn tại. `parents[2]` ở đây đúng là root repo; nhận định đường dẫn sai trong bản đầu đã rút lại. Chỉ giữ lỗi mypy.
- Test API/CLI hiện dùng DB mặc định và gọi `stop-all --disable`; chuyển sang DB tạm/dependency override trước khi chạy lại toàn suite, không làm thay đổi DB vận hành.
- Bổ sung IMP-01: Dashboard ghép `p.content_text`, author name, rendered text, error message vào HTML bằng f-string không escape. Nội dung Facebook là dữ liệu không tin cậy: sửa stored XSS bằng `html.escape`/template autoescape; regression test payload `<script>`/attribute không thực thi. Auth/CSRF riêng không ngăn XSS cùng origin.
- Môi trường hiện chưa tìm thấy `docker` trong PATH hoặc `C:\Program Files\Docker\Docker\resources\bin\docker.exe`, không có process/service PostgreSQL và không có listener 5432. Test PostgreSQL thật hiện Needs-validation; không cài server hay tạo bằng chứng giả.
- **IMP-02/07 regression reviewer đã thêm:** `tests/test_dispatch_cached_state.py`, dùng DB tạm fixture, hai `Session` độc lập. Worker giữ `Account` cache, operator ở session khác chuyển OFF, rồi worker gọi `authorize_dispatch`. Kết quả hiện **FAILED**: vẫn `AUTHORIZED_SENDING`. SQLAlchemy `expire_on_commit=False` làm các `session.get()` đọc cache cũ; gate phải đọc/khóa lại các hàng authorization bằng `populate_existing`/refresh hợp lý, bao gồm account, group, global flag, conversation và account lock. Không xóa/xfail test này; sửa hành vi thật. Test SQLite này chứng minh stale identity map, không thay cho PostgreSQL race test.
- Bổ sung IMP-07/S1: `db.py` tạo schema `bridge` nhưng `get_schema_name` chưa được dùng, ORM metadata không gắn schema/search_path; `migrations/0001` import metadata hiện hành rồi create_all/drop_all thay vì snapshot revision cố định. Suite migration cần chứng minh upgrade từ version cũ giữ dữ liệu, schema PostgreSQL đúng và upgrade head thật, không chỉ Base.metadata.create_all mới tinh.
- Bổ sung IMP-09/S0: `.gitignore` hiện không loại `bridge/citilap_bridge.db` hoặc `data/backups/*.sql` (chỉ có `data/*.db`). Chặn runtime DB và dump backup trong Git trước khi khởi tạo repo; không thêm dữ liệu thật vào source. `init-db.sql` hardcode password riêng, không dùng các biến password được truyền vào container; đổi password env hiện có thể khiến Chatwoot/Dify/Bridge không đăng nhập DB. Chỉ sửa/kiểm bằng fixture, không chạy restore/firewall thật.
- Bổ sung IMP-11: file05 §1.1 quy định stale khi quá30phút **hoặc lỗi HTTP**. Hiện `get_snapshot` catch mọi refresh error và trả snapshot cũ, `is_stale` chỉ xét thời gian nên có thể vẫn cho claim thương mại sau lỗi refresh. Cần giữ dữ liệu cũ cho UI nếu hữu ích nhưng chặn commercial validation khi refresh thất bại, có test lỗi nguồn + snapshot còn dưới30phút.
- Bổ sung IMP-06/S1: `CatalogAdapter` hiện chỉ có CSV; chưa có đường đọc Google Sheets dù Settings có spreadsheet/range/service-account path. Không coi source mode `csv_or_sheets`/README nhãn CSV/Sheets là bằng chứng adapter Sheets đã có. Khi người vận hành chọn Sheets mà chưa đọc thành công phải fail closed, không tự dùng CSV mẫu làm giá thật. Cần adapter read-only và test mock; Sheet/credential thật vẫn Needs-owner.
- Bổ sung IMP-06/S3: canary hiện không có DOM đầu vào thì tự coi mọi selector đều hiện diện; CLI có thể trả CANARY_OK mà chưa mở trình duyệt. Không có quan sát live phải báo UNVERIFIED/NOT_RUN, không PASSED. Driver/worker thật phải tính tuổi bài từ timestamp quan sát được, không dùng default `post_age_hours=0.2` như bằng chứng bài mới khi không biết thời gian.


## Codex nghiệm thu đợt4 — IMP-11 offline

pytest: **93 passed, 1 warning**; Ruff passed; mypy passed (23 files). Review strict envelope/fingerprint model_name/battery_test, refresh lỗi stale, final gate bắt validator, closure không I/O dưới row locks, HUMAN noncommercial và reviewer regressions. Chưa kiểm PostgreSQL/live. Giao đợt5 IMP-10 theo đầu docs18.


### Bổ sung review tiếp theo

- IMP-06: không chỉ PersonalMessengerAdapter; `core/kpi.py` nhánh AI_DRAFT cũng dùng `conv.chatwoot_conversation_id or 1001`. Bỏ mọi fallback mapping1001, thiếu mapping phải trả failure/manual handling, không ghi note vào hội thoại khác.
- IMP-10/S2: docs06 §1.2 yêu cầu output schema fail closed cả kiểu dữ liệu, enum, score0..100, SKU/template allowlist. Renderer mới kiểm required keys và một số fields; pipeline cast lead_score và bool(need_handoff) có thể crash hoặc hiểu sai chuỗi. Kiểm response structured tại trust boundary trước consumer; regression malformed scalar/types, không chỉ JSON/envelope syntax.
- IMP-07: kiểm môi trường lần nữa: không tìm thấy docker/postgres/psql executable, service PostgreSQL/Docker hoặc listener5432. Suite thật phải opt-in dedicated test DB; không cài server hệ thống để vượt cổng.

Reviewer bổ sung `bridge/tests/test_ai_review_contract.py`: chạy độc lập trước bàn giao đợt5 cho **8 failed** (score string/bool/ngoài0..100, need_handoff string, SKU list sai kiểu, budget bool, handoff_reason list). Đây là failure thực tại parser, phải sửa trước nghiệm thu IMP-10; không sửa/xóa/xfail reviewer test.


## Codex nghiệm thu đợt5b — IMP-10 offline

pytest: **146 passed, 1 warning**; Ruff passed; mypy passed (23 files). Shared strict schema/domain validator cho Dify và từng attempt9Router; explicit offline, providerfailclosed, usage real/unknown và KPI completeness,8 reviewer regressions đạt. Chưa PoC7 live. Sau đó thêm reviewer `test_lock_review_guards.py`: **5 failed** xác nhận missing/invalid STOP_ALL cho chạy, expired lock reclaim không proof, supervisor không có handle vẫn không trả deny, SENDING completion không cần owner/generation. Giao đợt6 IMP07a.

IMP-07 reviewer bổ sung khi đợt6 đang chạy: `release_account_lock` chưa có caller production/test, nhưng chỉ clear owner/until mà không proof đóng context. Worker mới sau release có thể né nhánh reclaim/fencing. Trước nối runtime, release phải yêu cầu close proof hoặc supervisor đóng verified context trước unlock; regression riêng sau handoff. Same owner với lock còn hạn nên renewal giữ generation hoặc xác minh context trước cấp generation mới; đừng dùng worker_id tái sử dụng làm bằng chứng context chết.


## Codex review đợt6 — Changes requested

Toàn suite **167 passed, 2 failed, 4 skipped, 1 warning**; Ruff/mypy23 passed. Fail: quarantine reviewer nhận TypeError do signature proof thay vì controlled ValueError; test completion mới chèn OutboundDispatch trước Task gây FK error. 4 PostgreSQL tests skip vì chưa có server/opt-in; chưa có validation thật. Reviewer bổ sung3cases: release thiếu closeproof vẫn xóa owner; same-owner renewal tự tăng generation; close() trảFalse vẫn chứng nhận fencing. Chạy file reviewer:5passed3failed. Giao Antigravity đợt6b. PG suite cần Event xác nhận Account lock, bỏ sleep/race5rounds; fixtures catalog thật thay lambdaTrue; không coi SQL/config error là unavailable skip.


## Codex nghiệm thu đợt6b — IMP-07a offline

pytest: **174 passed, 4 skipped, 1 warning**; Ruff/mypy23 passed. 4skips PostgreSQL chủ động không enable vì chưa có máy chủ; không phải PASS. Reviewer5+3guards, releaseproof, renew generation, false close và completion/quarantine đạt offline. PGsuite đổi Event đúng Account/Conversation lock, catalog validator thật, không sleep/race5rounds, chưa chạy thật. Thêm reviewer `test_migration_review_contract.py`: **1 failed** chứng minh baseline0001 tạo cả table được thêm vào ORM sau revision; giao đợt7 IMP07b frozen migration/schema/nullabletokens.
