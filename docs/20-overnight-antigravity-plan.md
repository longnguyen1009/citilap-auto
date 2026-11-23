# Điều phối Codex / Antigravity — 2026-11-23, UTC+7

Owner đã giao Codex quản lý, review và quyết định ưu tiên; Antigravity triển khai. Mốc nền: `c78cfaa`. Chỉ Codex cập nhật kết luận nghiệm thu; không tự ghi PASS khi chưa chạy kiểm tra. Đây là chỉ thị triển khai hiện tại, thay phạm vi chỉ-tài-liệu cũ trong ANTIGRAVITY_BRIEF.md.

## Quy tắc chung

- Đọc AGENTS.md. Giữ CatalogAdapter truth, STOP_ALL, Account ACTIVE/stop_flag, HUMAN_ACTIVE, AccountLock/fencing, UNCERTAIN, auth/CSRF, baseline migrations và offline tests.
- Không thay `.env`, credentials, DB vận hành, quyền bảo mật; không gửi Facebook/Messenger/Telegram thật, không triển khai public, không cài dependency mới. Không bật worker hoặc FULL_AUTO trên hệ thống đang chạy. Không sửa test để giảm yêu cầu an toàn, không sửa migrations 0001/0002.
- Codex chỉ đọc/review/chạy kiểm tra và ghi tài liệu; Antigravity sửa mã. Một đợt một phạm vi, tránh sửa khi Codex đang kiểm tra. Không commit/push nếu chưa được giao.
- Ghi nhận nhiệm vụ trong `docs/21-antigravity-progress.md` trước khi sửa: `RECEIVED R1`, thời gian, phạm vi. Khi xong ghi `READY_FOR_REVIEW R1`, file thay đổi, kiểm thử thực chạy, rủi ro/chưa kiểm chứng. Không chờ owner trả lời cho lựa chọn kỹ thuật thường lệ. Nếu chặn bởi công cụ, ghi rõ lỗi.

## Thứ tự kế hoạch

1. **R1 — P0:** làm kín trust boundary AI Director và follow-up, giữ hành vi hợp lệ, có regression tests offline.
2. **R2 — P0:** review chéo diff R1, sửa findings; duyệt approval/idempotency, race/transaction và đường outbound liên quan.
3. **R3 — P1:** đối chiếu tám tính năng AUTO Sale với UI/API/worker, sửa chức năng đứt đường chạy, không tạo thêm phạm vi suy đoán.
4. **R4 — P1:** UI hiển thị đúng nháp/đã xếp hàng/đã gửi/thất bại; lỗi API không báo thành công; validation và khả năng truy cập thao tác chính.
5. **R5:** chạy toàn bộ checks, tổng hợp đã đạt/offline-only/live-unverified và hướng dẫn sáng bàn giao. Không thể rút ngắn PoC 48–72h thành một đêm.

Chỉ triển khai R1 trước. Codex gửi nhiệm vụ vòng sau sau review. UI cải tiến nhỏ dùng Jinja/CSS/JS hiện có, chưa đổi stack.

## R1 — nhiệm vụ cụ thể

### A. AI Director trust boundary

Files chính: `bridge/app/autosale/ai_director.py`, tests liên quan; API chỉ chỉnh nếu cần trả lỗi đúng.

- `_plan_with_9router_llm`: kiểm kiểu toàn bộ envelope/choices/message/tool_calls/function/arguments, chỉ nhận object arguments, tool allowlist và kiểu/phạm vi tham số; malformed JSON/list/null/bool/unknown tool không gây crash hoặc biến thành `{}` rồi thực thi mutation mặc định. Giới hạn kế hoạch hiện tại giữ nguyên. Unknown autonomy level phải từ chối, không tự nâng sang SEMI_AUTO.
- `execute_tool` phải áp dụng cùng validation khi gọi trực tiếp/API/approve, không chỉ ở planner. Tận dụng Pydantic đã cài, tránh thêm dependency hay framework.
- Spec-card SKU không có, không CON_HANG hoặc catalog stale phải báo lỗi rõ; không tự đổi sang SKU đầu tiên. Kiểm persona/path input theo hàm sinh ảnh hiện có.
- Catalog/output không hợp lệ và exceptions phải thành kết quả/audit lỗi hữu ích, không ghi thành công giả. Không phát sinh side effect từ input bị từ chối.
- Không mở rộng danh sách tool chức năng lúc này; registry quảng bá phải khớp tool được phép gọi.

### B. Follow-up lifecycle

Files chính: `bridge/app/autosale/followups.py`, có thể `core/sync.py` nếu cần nối hủy reply.

- Account không ACTIVE, stop flag, STOP_ALL, HUMAN_ACTIVE hoặc mode/sync không phù hợp: không xếp outbound. Giữ recheck chuẩn ở dispatcher, không tạo đường gửi riêng.
- Một cadence/step đã hoàn tất hoặc đã queued không được tạo lại mỗi chu kỳ. Hủy khi khách trả lời, WON/LOST; kiểm liên kết thực tế, không chỉ có hàm chưa được gọi.
- Task commercial phải có catalog fingerprint đúng contract dispatcher. Stale catalog không được tạo outbound giá cũ.
- Không gắn SENT cho task chỉ mới PENDING. Dùng trạng thái QUEUED phù hợp với UI/cancel logic; chỉ báo SENT sau xác nhận gửi, hoặc giữ rõ QUEUED nếu chưa có completion hook an toàn.
- Không bịa tồn kho số lượng `1 cây`, lịch `cuối tuần`, trao đổi `hôm qua em có gửi` nếu dữ liệu không chứng minh. Giá/spec/trạng thái chỉ CatalogAdapter; chính sách từ brand_policy hiện có, không tự phát minh ưu đãi.
- Giữ phạm vi nhỏ; không thay baseline schema. Nếu race cần uniqueness trên bảng mới FollowUpSchedule, xác định cách init_db/migration hoạt động trước khi chọn.

### Nghiệm thu

- Regression tests offline thật cho planner malformed payload, direct tool invalid args, invalid autonomy, unknown/stale/out-of-stock SKU; follow-up account inactive/STOP/HUMAN_ACTIVE, repeat scheduling, reply/outcome cancellation, queued vs sent, snapshot.
- Không làm yếu test cũ. Chạy `uv run pytest -q`, `uv run ruff check app tests`, `uv run mypy app`, `node --check app/web/static/app.js` từ bridge nếu quyền công cụ cho phép. Nếu không chạy được, ghi NOT RUN và giao Codex chạy.
- Báo READY_FOR_REVIEW R1 rồi dừng sửa source cho đến nhận review.

## Bằng chứng nền của Codex

- Git: `c78cfaa`, working tree sạch trước khi tạo tài liệu điều phối.
- Ruff: PASS. Mypy: PASS (43 source files). JS syntax: PASS.
- Pytest: `220 passed, 5 skipped, 1 warning in 40.36s`. Năm bài PostgreSQL cần opt-in, không coi là đã kiểm chứng PostgreSQL lần này. Warning Starlette/httpx là deprecation hiện có; không đổi dependency chỉ để tắt cảnh báo.

## Review R0 — bằng chứng độc lập, chưa sửa

Codex đã chạy tám ca tái hiện bằng Python với fixture `tests/conftest.py`, SQLite trong TemporaryDirectory và HTTPTransport bị chặn; không dùng DB vận hành, không gửi mạng thật. Những xác nhận sau là lỗi hiện tại, KHÔNG phải regression checks đã PASS cho hành vi mong muốn:

| ID | Phát hiện đã tái hiện | Kỳ vọng khi nghiệm thu |
|---|---|---|
| R0-01 | `compare_skus(CON_HANG, DAT_COC)` trả `ok=True`, copy quảng bá cả hai sẵn hàng. | SKU không bán được phải bị từ chối hoặc trạng thái thể hiện đúng, không khẳng định còn hàng. |
| R0-02 | `execute_tool(generate_spec_card, sku=MISSING-SKU)` thành công với SKU đầu tiên khác yêu cầu. | Báo SKU không tồn tại, không sinh ảnh thay thế. |
| R0-03 | `execute_tool(generate_spec_card, sku=DAT_COC, autonomy_level=INVALID)` vẫn sinh ảnh thành công. | Validate autonomy và tồn kho ở entry point dùng chung. |
| R0-04 | Follow-up của account `PAUSED` vẫn tạo task `PENDING`; schedule gắn `SENT`. | Không queue khi account không ACTIVE; queued không đồng nghĩa đã gửi. Dispatcher hiện vẫn có chốt từ chối nên ca này chưa chứng minh đã gửi thật. |
| R0-05 | Task follow-up có referenced SKUs nhưng `catalog_snapshot_json=None`. `make_task_validator()(task)` trả `False, BLOCKED_CATALOG_INVALID:missing_catalog_snapshot_json`. | Tạo fingerprint chính xác để task hợp lệ có thể đi qua dispatcher; không bỏ kiểm tra dispatcher. |
| R0-06 | Gọi schedule sau khi step 1 mang `SENT` tạo thêm step 1. | Idempotent cho step đã queued/completed, không lặp mỗi cycle. |
| R0-07 | Planner nhận `arguments=NOT_JSON`, biến thành `{}` và trả plan `schedule_or_run_followups`. | Malformed arguments không trở thành mutation với defaults. |
| R0-08 | Planner nhận `arguments=[]` và trả list thay object. | Chặn sai kiểu ngay tại boundary, không cast thành defaults trong cycle. |

Các ca R0-02..08 thuộc R1. R0-01 đưa vào R3 nếu không dùng chung validation catalog trong R1.

### Findings từ đọc mã — cần test xác nhận trước sửa

- `approve_and_execute_decision`: đọc status rồi thực thi, không claim nguyên tử; cho retry FAILED dù một số tool commit riêng trước khi audit. Có nguy cơ lặp side effect nếu hai approve cùng chạy hoặc lỗi sau commit. `reject_decision` có thể đổi quyết định đã thực thi sang REJECTED. R2 cần kiểm state transition và idempotency; không giữ DB row lock qua HTTP hoặc dùng retry mù.
- `approve_ai_decision_endpoint` redirect thành công kể cả `res.ok=False`; UI cần báo đúng lỗi và không khiến owner tưởng đã thực thi. R4.
- `cancel_followups_for_conversation` chỉ được tìm thấy caller outcome trong `core/kpi.py`, chưa thấy nối vào customer inbound `core/sync.py`; cancel một schedule ở API chỉ đổi row, chưa xử lý task đã queued. R1 kiểm cả webhook Chatwoot và Messenger observer, giữ `SENDING`/`UNCERTAIN` đúng contract.
- `spec_card.py` đưa `persona_id` trực tiếp vào filename; card luôn ghi sẵn hàng và có fallback khẳng định đã test pin dù catalog không có battery_test; `promo_code` bất kỳ tạo cam kết tặng quà cố định. R1 chặn persona/path input ở hàm dùng chung; R3 giữ truth qua cả HTTP endpoint lẫn tool.
- `copilot.py` dùng snapshot trực tiếp chưa check stale/status; battery fallback khẳng định đã test; trade-in có bảng giá thu hardcode ngoài CatalogAdapter. R3 phải đối chiếu Truth Guardrail, không coi giá ước tính hardcode là báo giá đã xác minh. Khi chưa có nguồn giá thu được owner cấu hình/duyệt, trả cần định giá thủ công thay vì bịa mức giá. Không tự chọn lại lãi suất/phí.
- `multi_sale.py` tạo synthetic author ID khi thiếu stable ID, chỉ lưu `stagger_seconds` trong payload; chưa thấy consumer thực thi delay trong worker/transport. R3 cần chặn author không xác minh và dùng cơ chế lịch sẵn có cho stagger; không dùng sleep chặn worker, không giảm AccountLock/fencing/quota.
- `BackgroundWorkerManager`/lifespan hiện chưa thấy gọi Director cycle hoặc due follow-up. Có chức năng chạy thủ công qua API nhưng chưa đủ để tuyên bố tự chạy lịch. R3 cần chọn scope scheduler nhỏ, opt-in, giữ STOP_ALL; không khởi động live để kiểm.
- Attribution có CRUD và báo cáo nhưng chưa thấy cập nhật `mentions_count`/`won_orders_count` từ sync/outcome. R3 cần test source attribution và chống đếm lặp trước khi gọi là đo ROI đầy đủ.
- `semantic_memory.py` là sparse token cosine trong Python, chưa phải pgvector embedding. Giữ cách hiện tại nếu đủ nhu cầu; UI/docs phải nói đúng, không đổi công nghệ chỉ vì tên tính năng. Ingest JSON hiện kiểm list cấp ngoài; cần nested validation và size bounds, không làm lộ PII trong lỗi.

## Trạng thái giao nhận

- CLI `antigravity-ide.cmd chat --reuse-window --mode agent --add-file ...` đã trả exit 0, nhưng chưa có `docs/21-antigravity-progress.md` nên CHƯA xác nhận Antigravity nhận R1.
- `computer-use` qua node_repl trả `sky requires node_repl; configure NODE_REPL_TRUSTED_SERVICES`. Không tự đổi trust/security config để vượt lỗi.
- Đã yêu cầu owner gửi một prompt trong Antigravity: `Đọc C:\Users\Admin\Desktop\citilap-auto\docs\20-overnight-antigravity-plan.md, thực hiện R1; ghi RECEIVED R1 vào docs/21-antigravity-progress.md trước khi sửa.`
- Chưa có phiên Antigravity được xác nhận và chưa có cơ chế tự đánh thức Codex sau khi lượt kết thúc. Tài liệu không phải daemon/scheduler; không ghi nhận là hai agent đã chạy suốt đêm.

### Cập nhật kết nối sau yêu cầu owner cấu hình trực tiếp

- Antigravity IDE đã cài sẵn. Đã khởi chạy bundled `@oai/cua-repl` bằng Node runtime đi kèm, dùng `CUA_REPL_ENABLED_SURFACES=computer`, `CUA_REPL_NODE_REPL_PATH` trỏ đúng `node_repl.exe`, module/trusted-code roots giới hạn thư mục package runtime cài sẵn. Các biến chỉ áp dụng cho process phiên này, không sửa bảo mật toàn hệ thống hoặc mã ứng dụng.
- `sky.list_apps()` đã trả về `Google.AntigravityIDE` và cửa sổ `Untitled (Workspace) - Antigravity IDE`.
- Đọc cửa sổ tạo yêu cầu quyền MCP thực: `Allow Codex to use Antigravity IDE?` (`computer-use`, low risk). Đã chuyển nguyên yêu cầu tới owner, xin quyền trong phiên. Chưa có trả lời nên chưa chấp nhận quyền, chưa đọc/nhập chat và chưa khẳng định Antigravity đã nhận R1.

### Quyền và giao việc trong phiên

- Owner đã cho phép Computer Use với Antigravity IDE trong phiên này; MCP đã nhận chấp thuận. Thông tin chờ quyền ở trên là lịch sử, không còn trạng thái hiện tại.
- Đã nhập và gửi chỉ thị R1 trực tiếp trong chat Antigravity trên project citilap-auto (Local Checkout). Chỉ xác nhận nhận việc khi có phản hồi hoặc RECEIVED R1; chưa coi giao diện gửi thành công là nghiệm thu.

### Xác nhận nhận R1 và bằng chứng R2 bổ sung

- Antigravity đã tạo docs/21-antigravity-progress.md với RECEIVED R1 lúc 2026-11-23 05:51:11 +07:00; đã xác nhận giao nhận thực tế.
- Review R2 offline: SQLite tạm qua fixture conftest, block HTTP và thay execute_tool bằng hàm thuần chỉ đếm invocation. Hai Session giữ cùng row PROPOSED trong identity map; approve lần lượt từ hai phiên trả ok=True cả hai và gọi execute_tool hai lần. reject sau APPROVED trả ok=True, status=REJECTED. Chưa sửa source; đưa vào tiêu chí R2 sau khi R1 qua review. Cần conditional atomic claim theo trạng thái ở DB; đừng chỉ refresh row hoặc thêm kiểm tra Python.

### Bằng chứng R3 bổ sung (chưa giao triển khai)

- Cùng fixture SQLite tạm và HTTP bị chặn: reverse matching vẫn trả source của Conversation LOST + HUMAN_ACTIVE có tin hỏi Dell Latitude. R3 cần loại hội thoại đóng/handoff người thật khỏi gợi ý chủ động và giữ original thread khi tạo nháp; không tạo synthetic thread rồi dùng follow-up để lách handoff.
- KB ingest nhận [null] hoặc messages chứa null làm AttributeError thay vì lỗi validation hữu ích. R3 cần validate nested payload và giới hạn số conversation/message/độ dài trước mọi ghi DB, kiểm không ghi nửa batch; không trả PII trong lỗi.

### Review giữa R1 — cần sửa trước READY_FOR_REVIEW

- Đã tái hiện với mã R1 đang sửa: HTTP Client giả trả 200 + tool schedule_or_run_followups có arguments NOT_JSON. Gọi toàn bộ run_autonomous_cycle(FULL_AUTO), execute_tool thay hàm thuần chỉ đếm: used_llm_planner=False nhưng vẫn thực thi analyze_catalog_and_demand, schedule_or_run_followups, generate_spec_card, send_owner_briefing qua deterministic fallback. Như vậy malformed input vẫn dẫn đến mutation mặc định.
- Phân biệt LLM không khả dụng (None, có thể fallback) với phản hồi nhận được nhưng tool_calls không hợp lệ/không có hành động ([], không fallback sang mutation). Nhánh chọn kế hoạch cần kiểm is not None thay vì truthiness. Thêm regression gọi toàn bộ cycle chứ không chỉ assert hàm planner trả None. Giữ fallback offline khi chưa dùng LLM.

### Review R1 bổ sung — cadence bị tái tạo sau hủy

- Đã tái hiện offline trên diff R1: schedule tạo 2 bước; cancel_followups_for_conversation(CUSTOMER_REPLIED) hủy 2 bước; schedule_followups_for_conversation ngay sau đó lại tạo 2 bước mới. Chu kỳ Director gọi schedule cho mọi hội thoại mở nên hủy do reply/manual không bền.
- Với schema hiện tại chỉ một cadence/conversation, coi mọi bước từng tồn tại (kể cả cancelled) là đã có; chỉ cho reset cadence qua chức năng rõ ràng nếu sau này được yêu cầu. Thêm test schedule → inbound/manual cancel → schedule/cycle không tạo lại. Không thêm config hay cadence framework cho R1.

## R2 — chỉ bắt đầu sau thông báo nghiệm thu R1 của Codex

1. Approval: claim nguyên tử bằng conditional UPDATE ở DB từ PROPOSED sang EXECUTING; chỉ phiên claim thành công được gọi tool. Không giữ row lock qua HTTP, ghi claim trước side effect. Không approve lại FAILED/EXECUTING/APPROVED/EXECUTED/UNCERTAIN; trạng thái đang thực thi hoặc mơ hồ phải để owner đối soát, không tự retry. Exception/crash sau claim không được làm tool thành có thể replay. Reject cũng conditional transition chỉ từ PROPOSED; không sửa quyết định đã thực thi. Giữ tên status thành công APPROVED để tương thích UI/tests hiện có.
2. Transaction/audit: kiểm exceptions và các tool tự commit; lỗi DB không để Session poisoned rồi cố audit, không rollback làm mất audit/claim đã thực thi. Kết quả thiếu ok=True không báo thành công. Scope tối thiểu, không xây framework tool execution mới.
3. Follow-up concurrency: process_due_followups phải claim từng SCHEDULED bằng điều kiện DB trước tạo Message/Task/Dispatch, chống hai phiên tạo draft/task lặp; không dựa vào snapshot Python. Cancellation task dùng conditional UPDATE chỉ PENDING/LEASED tại thời điểm ghi, không để race ghi đè SENDING/UNCERTAIN. Giữ lock order với inbound/dispatcher.
4. Tests offline: hai Session giữ row PROPOSED cũ rồi approve lần lượt phải chỉ gọi fake pure executor 1 lần; approve sau FAILED/EXECUTING/APPROVED từ chối; reject executed từ chối; malformed persisted payload không chạy mutation; hai lượt processing với stale schedule snapshot không tạo draft/task lặp; cancellation không ghi đè task đã SENDING/UNCERTAIN. Kiểm dispatcher/HUMAN_ACTIVE/STOP_ALL còn nguyên.
5. Bổ sung UI lỗi approve/reject liên quan ngay trong vòng này nếu cần để state transition không báo thành công giả. Chạy checks và ghi READY_FOR_REVIEW R2; chưa commit/push, chưa live.

R2 audit bổ sung từ review R1: planner HTTP 200 bị từ chối hiện trả [] nhưng cycle vẫn báo ok=True/used_llm_planner=False và audit SUCCEEDED. Giữ không mutation đã sửa ở R1; R2 cần ghi rõ rejected/empty/unavailable trong audit/kết quả, không coi response malformed như một chu kỳ thực thi thành công. Có thể thêm lý do parse/validation vào trạng thái của Director hiện tại; không cần framework planner mới. HTTP 200 hợp lệ với không có tool calls có thể là NO_ACTION, phân biệt malformed.

## Codex nghiệm thu R1 — cho phép bắt đầu R2

- Đã review diff và hai lần yêu cầu sửa: malformed HTTP 200 fallback mutation; cancelled cadence bị tạo lại. Cả hai có regression toàn luồng sau sửa.
- Codex tự chạy: pytest 238 passed, 5 skipped, 1 warning in 45.39s; Ruff PASS; Mypy PASS 43 source files; node --check PASS; git diff --check PASS. Baseline migrations không đổi.
- Chấp nhận phạm vi R1 đã sửa: strict tool args/autonomy, Spec-Card không đổi SKU và chặn persona traversal, follow-up safety gate/snapshot/QUEUED/inbound cancellation và hủy bền vững.
- Chưa tuyên bố tool hoàn thiện: approval/audit và concurrency follow-up tiếp tục trong R2 bên trên; catalog truth toàn API/copilot/outreach/scheduler/attribution/KB tiếp tục R3; UI tổng thể R4. PostgreSQL và gửi thực tế chưa kiểm.
- Giao Antigravity R2 theo mục R2 và audit bổ sung; ghi RECEIVED R2 trước sửa, READY_FOR_REVIEW R2 cùng checks rồi dừng source chờ review.

## Phân nhỏ R3 để review từng phần (chưa bắt đầu)

### R3A — Catalog truth và nháp khớp khách cũ

- `copilot.py`, `spec_card.py`, endpoint Spec-Card, reverse matching và outreach: prepare snapshot + reject stale/missing/non-CON_HANG trước báo giá/sinh card. Không khẳng định đã test pin khi battery_test trống. Card dùng warranty_note từ catalog nếu có; policy shop chỉ bổ sung điều kiện đã xác minh.
- Promo code chỉ hiển thị perk từ AttributionCode đang active/owner đã cấu hình. Mã tùy ý không tạo lời hứa quà tặng. Generator dùng chung không tự phát minh perk; endpoint/multi_sale lookup dữ liệu đã duyệt nếu cần.
- Trade-in: xóa bảng giá thu hardcode không có nguồn duyệt. Chưa có nguồn định giá thu thì trả cần Sale định giá thủ công, giá trị ước tính/top-up null, hướng dẫn lấy thông tin máy. Giữ so sánh/trả góp thật từ catalog, không tự thay phí/lãi. Cập nhật test cũ đúng contract mới (đây là bỏ giá bịa, không giảm chốt an toàn).
- Reverse matching loại WON/LOST/HUMAN_ACTIVE và account inactive/stopped khỏi outreach tự động; bản nháp cho Conversation giữ original thread/handoff, không dựng proactive_<conversation_id> để lách HUMAN_ACTIVE. Source Post chỉ tạo nháp có nguồn xác minh, không đưa thread giả vào AI_AUTO/auto-followup; nếu thiếu target Messenger thật, hiển thị nháp/chưa thể gửi. Validate source/account/SKU khi execute trực tiếp, không chỉ planner; không append nháp trùng mỗi cycle. Nội dung thương mại tạo từ catalog/template, không lưu giá/spec bịa từ message_text LLM như nội dung đã xác minh.
- Tests các entrypoint service/API cho stale, DAT_COC, SKU thiếu, pin trống, promo unknown/inactive, trade-in thủ công, closed/human thread, repeated draft. Chạy checks và ghi READY_FOR_REVIEW R3A.

### R3B — Multi-sale và lịch thực thi

- Không bịa stable author ID. Thiếu author xác minh thì chặn rõ, không tạo nhiệm vụ.
- Stagger phải được dispatcher/lease thực thi thật qua due time, không chỉ payload metadata, không sleep chặn worker. Ưu tiên cột/bảng lịch sẵn có; nếu chưa có, bảng phụ mới keyed task_id + due_at thay vì sửa baseline tables. Kiểm các callsite leasing/direct authorization đều tôn trọng due time.
- Giữ AccountLock/fencing/idempotency/quota/STOP_ALL/group/account mode; task trì hoãn không bị gửi sớm khi restart hoặc worker nhiều tài khoản. Test clock-controlled trước/sau due, không đợi thời gian thật; giữ test fanout hiện có đúng intent.
- Không biến persona/ảnh hash thành cơ chế vượt chốt nền tảng; mục tiêu là quản lý task đúng lịch và nội dung mỗi Sale.

### R3C — Nối automation, attribution, KB

- Nối due follow-up và Director vào BackgroundWorkerManager hiện có bằng opt-in mặc định OFF, interval có giới hạn, tránh lặp cycle từ concurrent ticks/restart. Không khởi động hệ thống live để thử. Dùng cùng các tool đã validation và modes, không có đường gửi riêng. UI hiển thị rõ thủ công/tự chạy và trạng thái opt-in.
- Attribution: ghi nhận mã từ customer inbound nguồn thật, chống đếm lại webhook/event trùng; WON idempotent và không đếm order hai lần, xử lý đổi outcome hợp lý. Báo cáo nói rõ attribution theo mã và phần chưa gán; không tuyên bố chính xác 100% đơn thực tế.
- KB: validate nested payload + bounds trước mọi DB write, không ghi nửa batch/PII trong lỗi; giá lịch sử chuẩn VND cũng phải được loại, không chỉ dạng 12tr. Deduplicate ingest cùng source pair; retrieval chỉ dữ liệu đã duyệt, không dùng KB thay catalog truth. Giữ sparse token cosine hiện tại, ghi đúng tên trên UI/docs, không thêm embedding/pgvector dependency trong vòng này.
- Market radar: phân biệt catalog unavailable với hết hàng; matching phải xét nhu cầu/dòng máy thay vì chỉ khoảng giá khi báo thiếu hàng. Kiểm source/group ROI đúng khoảng thời gian, không dùng claims hiệu quả chưa đo.
- Kiểm lịch active hours qua nửa đêm/giờ nghỉ/config invalid; sửa tối thiểu khi có ca lỗi thật.

R4 xử lý UI sau các contract trên: loading/disable submit khi đang chạy, HTTP và domain errors rõ, nhãn tiếng Việt draft/queued/sent/uncertain, form labels/live output accessibility và nút Copy vào Inbox (nếu có) chỉ copy draft, không auto-send. R5 ghi ma trận tám tính năng: implemented + verified offline / unverified live / giới hạn; chỉnh docs19 bỏ khẳng định hoàn thành/ROI/100% sai với bằng chứng.

### Review giữa R2 — chưa nghiệm thu

- Mã hiện tại UPDATE FollowUpSchedule WHERE due_at <= aware now bị SQLAlchemy default synchronize_session evaluate so naive due_at từ SQLite với aware now: TypeError cannot compare offset-naive and offset-aware datetimes. Chạy offline fixture r1_env đã tái hiện; cần execution_options(synchronize_session=False) hoặc cơ chế DB sync phù hợp.
- Tái hiện race riêng (review session tắt evaluator chỉ để vượt lỗi trên, không sửa source): chèn observer inbound ở ngay sau db.commit claim PROCESSING. Cancellation bỏ qua PROCESSING. Processor đọc context mới sau reply rồi tạo task PENDING với expected_context_v=2 bằng context_version=2; schedule QUEUED và trả ok=True. Dispatcher không thể nhận biết đây là follow-up cần hủy vì task mang phiên context mới. Cần regression interleaving inbound sau claim, không chỉ stale session approve.
- Follow-up chỉ có side effect DB: ưu tiên claim + tạo Message/Task/Dispatch trong cùng transaction; chuẩn bị dữ liệu catalog trước locks, khóa Conversation trước FollowUpSchedule theo cùng thứ tự inbound, không commit PROCESSING riêng rồi mở khe hở hủy/để stuck sau crash. Không gọi network khi đang giữ row locks. Nếu giữ claim hai pha, phải bảo toàn cancellation PROCESSING + final CAS và context trước claim; chỉ thêm PROCESSING vào cancellable mà final ghi đè row không đủ.
- process_due_followups hiện return ok=(not catalog_stale or not blocked) sẽ báo True nếu compose/DB lỗi trong khi catalog fresh. Trả ok=False khi có processing failure và truyền lỗi qua execute_tool/HTML run-due. Cycle có decision failures cũng cần trạng thái kết quả rõ; UI không được báo thực thi thành công giả.

### Review giữa R2 — audit chu kỳ mất sau exception thật

- Đã tái hiện offline với execute_tool thật: planner giả trả analyze_catalog_and_demand rồi send_owner_briefing; notifier.send_alert thay bằng hàm thuần raise RuntimeError. run_autonomous_cycle trả decisions_count=2 nhưng DB chỉ còn 1 decision (send_owner_briefing); audit row của analyze_catalog_and_demand mất vì execute_tool rollback Session. Cycle vẫn ok=True, audit_result=PARTIAL_FAILURE.
- Cần lưu decision trước side effect và transaction của từng decision không rollback mất audit của decision trước. Có thể dùng cơ chế claim/finalize tương tự approval cho automatic execution nhưng giữ autonomy SEMI_AUTO (không ép FULL_AUTO). Exception từ execute_tool đã catch trả TOOL_EXECUTION_ERROR cũng là uncertain khi không chứng minh chưa side effect. Regression phải dùng execute_tool thật với underlying notifier/DB failure, không chỉ mock method execute_tool để raise.
- UI đang có cảnh báo file buffer cũ (Failed to save followups.py: content newer). Đọc/patch bản trên disk và giữ buffer chưa lưu; không bấm Overwrite/Save All làm mất diff khác. Codex không thao tác editor source.

### Review R2 — race tạo cadence ban đầu trên SQLite

- Đã tái hiện offline với 2 Thread/2 Session cùng tạo lịch cho một Conversation chưa có schedule. Barrier ở SELECT followup_schedules đảm bảo hai caller cùng đọc rỗng. Mỗi caller tạo 2, DB cuối có 4 row: step_numbers=[1,2,1,2]. FOR UPDATE trên Conversation bị SQLite bỏ qua.
- Cần serialize bước tạo cadence cho cả SQLite lẫn PostgreSQL. Giải pháp native nhỏ: conditional/no-op UPDATE Conversation để lấy write lock trước đọc existing_steps (giữ context_version/handoff_version không đổi), thay hoặc bổ sung SELECT FOR UPDATE hiện tại. Không sửa baseline schema, không thêm lock framework. Nếu dùng uniqueness phải có đường upgrade cho bảng đã tồn tại, create_all không thêm constraint vào bảng cũ.
- Thêm test 2 Session concurrent schedule chỉ còn đúng một step1/step2; giữ cancel bền vững. Đây là R2 concurrency đã được giao, cần sửa trước nghiệm thu.

## Codex nghiệm thu R2 — cho phép bắt đầu R3A

- Review độc lập đã yêu cầu và Antigravity đã sửa: atomic approval/reject; race PROCESSING/inbound; timezone evaluator SQLite; kết quả follow-up lỗi; audit trước bị rollback mất; cadence tạo trùng khi hai caller concurrent.
- Codex tự chạy pytest: 256 passed, 5 skipped, 1 warning in 45.27s. Ruff PASS; Mypy PASS 43 source files; JS syntax PASS; diff --check PASS. Chưa kiểm PostgreSQL/live.
- Chấp nhận phạm vi R2. UI cycle-level PARTIAL_FAILURE/PLANNER_REJECTED còn cần xử lý ở R4 (run endpoint HTML hiện còn flash ok); không nhầm audit_result của cycle với tất cả decisions đã thành công.
- Giao R3A theo mục đã nêu; chỉ R3A trước, ghi RECEIVED R3A, triển khai và READY_FOR_REVIEW R3A, chưa làm R3B/R3C trước review.

### Review giữa R3A — nguồn/tài khoản và stale Session

- Nhánh draft source DiscoveredPost kiểm source tồn tại nhưng chưa ràng buộc assigned_account_id. Caller trực tiếp có thể chọn post của account stopped rồi đổi account_id sang active. Yêu cầu chặn mismatch; post chưa assigned cần policy rõ, chỉ chọn personal active.
- Account/Conversation dùng db.get có thể đọc identity map cũ. Yêu cầu regression hai Session: A giữ account/conv cũ, B stop account hoặc HUMAN_ACTIVE rồi commit; execute_tool thật từ A phải từ chối. Reload trạng thái DB trước quyết định; giữ nguyên original thread/handoff.
- Không cho source synthetic draft_post:/proactive_ biến thành real-thread candidate. Đã gửi review trong chat Antigravity, sửa cùng R3A trước nghiệm thu.

### Chi tiết nghiệm thu R3B

- Thiếu author_id ổn định: fanout trả lỗi rõ trước gọi AI/sinh ảnh/tạo task; không fallback fb_multi_<id>. Giữ normalize_stable_author_id và nguồn author từ DiscoveredPost.
- Lịch task phải bền qua Session/restart: due_at được lưu DB cùng task trong một transaction; lease_next_task bỏ qua task chưa đến hạn, authorize_dispatch chặn cả task được lease trực tiếp/giữ lease cũ nếu chưa đến hạn. Không sleep, không sửa created_at giả làm lịch.
- Dùng bảng lịch phụ mới nếu Task chưa có cột phù hợp; không sửa migration baseline. Không tạo framework scheduler.
- Fanout lặp/concurrent không tạo nhiệm vụ trùng; giữ khóa/tính duy nhất hiện có và xử lý conflict gọn, không trả thành công giả. Không sửa UNCERTAIN để retry.
- Bỏ hậu tố hứa miễn phí nâng cấp nếu không có policy đã duyệt; giữ nội dung thương mại từ nguồn xác minh.
- Test cũ fanout authorize ngay cần đặt stagger=0 hoặc điều khiển clock đúng intent; test mới bắt buộc task thứ hai chưa được lease/authorize trước due và được sau due. Kiểm sau Session mới, STOP_ALL và account stop vẫn chặn.

## Codex nghiệm thu R3A — cho phép bắt đầu R3B

- Review source và yêu cầu bổ sung ràng buộc post/account, reload Account/Conversation khi Session stale, chặn source synthetic. Antigravity đã sửa và có regression hai Session.
- Codex tự chạy: 261 passed, 5 skipped, 1 warning in 49.27s; Ruff PASS, Mypy PASS 43 source files, JS syntax PASS, diff --check PASS.
- Chấp nhận phạm vi R3A: catalog truth Copilot/Spec-Card/outreach, trade-in thủ công, promo active có nguồn, reverse draft giữ original thread và không auto-followup synthetic thread. Chưa kiểm PostgreSQL/live.
- Giao R3B theo hai mục R3B và Chi tiết nghiệm thu R3B; ghi RECEIVED R3B, chỉ triển khai R3B, checks rồi READY_FOR_REVIEW R3B và dừng source chờ review.

## R3C chia nhỏ — chỉ giao sau nghiệm thu R3B

### R3C1 — KB, market radar, active hours

- Giữ scope R3C đã nêu; triển khai KB/radar/schedule trước, chưa automation/attribution.
- Review độc lập trên SQLite tạm: lịch làm 20h–08h, nghỉ 23h–01h nhưng 00h local vẫn ACTIVE_WORK_HOURS. timezone_offset_hours=0 bị `or 7` đổi thành +7, 09h UTC trong lịch 08h–10h lại bị chặn như 16h. Sửa nghỉ qua đêm, offset 0, quy ước start=end rõ ràng, config sai fail-closed thay crash hoặc mở lịch. Test clock-controlled cho biên đầu/cuối.
- Review hàm process_pancake_chat_export_for_kb với `Gia 12.500.000 VND` vẫn giữ nguyên giá trong cleaned turns; `12tr` bị strip đúng. Sửa full VND dạng phân tách/chữ số liền/đ/vnd/triệu; kiểm không để mảnh giá sót và không strip cấu hình RAM/SSD/thế hệ CPU. Không lưu raw PII trong lỗi.
- Validate nested KB batch và size bounds trước mọi ghi. Có thể dùng Pydantic đang cài, không thêm thư viện. Tránh exception echo input. Dedup theo source pair bền và đồng thời; không thêm cột baseline nếu bảng phụ/ID deterministic đủ dùng. Giữ retrieval approved-only và sparse token cosine.
- Radar catalog stale/unavailable phải báo trạng thái riêng, không suy ra missed inventory. Xét brand/model/use-case ngoài giá khi matching; ROI báo khoảng thời gian/source thật, chưa có monetary cost/revenue thì gọi chỉ số chuyển đổi theo nguồn, không bịa ROI tiền.
- Chạy checks, READY_FOR_REVIEW R3C1 rồi dừng. R3C2 attribution và R3C3 automation sẽ giao riêng.

### Review giữa R3B — introspection lỗi làm bỏ qua due gate

- Đã tái hiện SQLite tạm: tạo Task PENDING với TaskSchedule due_at sau 1h; thay engine.inspect bằng hàm raise RuntimeError(REVIEW_INTROSPECTION_FAILURE); lease_next_task vẫn trả task `later` ngay. `_has_task_schedules_table` catch mọi exception và trả False khiến bỏ qua chốt lịch.
- Phân biệt bảng phụ chưa có trên schema baseline với lỗi introspection thật; lỗi thật phải chặn/propagate, không fail-open. Dùng inspect(session.connection()) thay vì mở connection khác từ Engine khi transaction đang giữ locks. Task khai có lịch stagger/due nhưng thiếu bảng/row lịch cần chặn rõ, không gửi sớm.
- IntegrityError per-task không được tự gọi là skipped_existing nếu chưa xác minh idempotency row tồn tại; lỗi constraint khác phải báo thất bại.
- Regression: introspection error không lease/authorize; schema legacy không schedule vẫn chạy task thông thường đúng contract; scheduled task thiếu dữ liệu lịch fail-closed. Đã gửi review, sửa cùng R3B.

### R3C2 — attribution có bằng chứng

- Giao riêng sau R3C1. Nối nhận mã vào inbound CUSTOMER thật ở cả Chatwoot và Messenger observer; bỏ qua outgoing/echo và event trùng. Mã phải khớp token đầy đủ, không match substring; chỉ mã active có scope account/group hợp lệ, không biến lời Sale/AI tự chèn mã thành customer mention.
- Lưu bằng chứng idempotent bằng Message/event thật (bảng phụ nếu cần), không tăng counter bằng read-modify-write dễ race. Mỗi message/code chỉ tính một mention; nhiều lần webhook/backfill không đếm thêm. Không sửa baseline migrations.
- WON tính idempotent theo order_code đã xác minh khi có, fallback conversation khi chưa có; đổi WON sang LOST/QUALIFIED không để count cũ sai. Hai conversation trùng order_code không thành hai đơn. Source attribution giữ nguồn gốc Conversation, không ghi đè nguồn đã xác minh bởi mã trái scope.
- Báo cáo hiển thị số có mã, chưa gán; công khai đây là attribution theo mã, không tuyên bố bao phủ 100% hay ROI tiền. Nêu rõ window của code counters nếu lifetime.
- Test toàn entrypoints inbound/outcome, duplicate event, outgoing echo, token boundaries, inactive/wrong scope, repeated WON, WON rồi LOST, hai conversation cùng order code. Chạy checks và READY_FOR_REVIEW R3C2.

### Review R3B — task thiếu lịch làm kẹt hàng đợi

- SQLite tạm, Task priority=0 stagger_seconds=60 thiếu TaskSchedule và Task ready priority=10 cùng account: hai tick lease đều None; cả hai vẫn PENDING/error_message=None. Candidate lỗi lịch chặn mọi task tốt, worker báo IDLE_NO_TASKS giả.
- Đã yêu cầu chuyển task thiếu lịch sang CANCELLED_STALE + error_message=TASK_SCHEDULE_MISSING và persist (hoặc trạng thái chặn sẵn có tương đương); tick sau lấy được task tốt. Không tự dựng lịch hoặc retry task lỗi. Thêm regression hai task, giữ direct authorize chặn. R3B chưa nghiệm thu.

### R3C3 — automation opt-in, mặc định tắt

- Giao riêng sau R3C2. Nối Director và due follow-up vào BackgroundWorkerManager hiện có; không tạo worker/service mới, không thêm dependency, không bật tiến trình live để thử. Hai opt-in mặc định OFF; interval có bounds; cùng settings autonomy và cùng các tool/dispatch chốt an toàn hiện có.
- Claim công việc ở DB và commit trước gọi cycle/tool; chỉ một runner nhận mỗi lịch, chống concurrent ticks và restart chạy lại ngay. Không dựa chỉ threading.Lock/biến last_run_at trong process. Có thể bảng phụ keyed job name với next_due/status/run token, dùng conditional UPDATE/unique key native, không sửa baseline.
- Không giữ DB transaction/row locks qua network/LLM. Exception sau claim phải lưu lỗi/trạng thái cần đối soát; crash/RUNNING không tự replay hoặc tự giải phóng claim còn mơ hồ. Hiển thị tình trạng, đường xử lý bằng thao tác đối soát rõ; không tự retry UNCERTAIN. Không xây framework scheduler/leader election.
- STOP_ALL trước claim và tại execution, account/mode/handoff/catalog vẫn dùng gate thật. Follow-up tạo task chuẩn; scheduler không gửi bằng đường riêng. Không tự đổi SEMI_AUTO thành FULL_AUTO.
- UI/API status hiển thị enabled, interval, lần chạy gần nhất/kế tiếp và lỗi; mặc định thủ công. Không thay .env hay cấu hình đang vận hành để kích hoạt.
- Test offline với executor thuần/fake và SQLite tạm: opt-in OFF không gọi gì; chưa due không gọi; due gọi đúng một lần; hai Session/ticks concurrent chỉ một claim; Session/manager mới không lặp; STOP_ALL chặn; exception/crash claim không replay; không sleep hoặc gọi mạng. Chạy checks và READY_FOR_REVIEW R3C3.

## Codex nghiệm thu R3B — cho phép bắt đầu R3C1

- Review độc lập yêu cầu sửa fail-open khi inspect lỗi, IntegrityError báo thành công giả, và candidate thiếu lịch làm kẹt hàng đợi. Đã có regression cho các ca này.
- Codex tự chạy: 266 passed, 5 skipped, 1 warning in 51.59s; Ruff PASS, Mypy PASS 43 source files, JS syntax PASS, diff --check PASS. Baseline migrations không đổi; PostgreSQL/live chưa kiểm.
- Chấp nhận R3B: stable author bắt buộc, TaskSchedule bền được lease/authorize thực thi, missing schedule chặn có trạng thái rõ và không kẹt task sau, fanout idempotency giữ UNCERTAIN.
- Giao R3C1 theo mục R3C chia nhỏ trong tài liệu này. Chỉ KB/radar/active-hours trước; chưa R3C2 attribution hoặc R3C3 automation. Ghi RECEIVED R3C1, checks và READY_FOR_REVIEW R3C1, dừng source chờ review.

## R4 — UI bám đúng contract cuối

- Giữ SSR + JS hiện có, không đổi framework/theme/dependency. Sửa đúng hành vi và khả năng dùng.
- `/api/ai-director/run` HTML: PLANNER_REJECTED/PARTIAL_FAILURE/ok=False phải flash lỗi/cảnh báo, không kind=ok. Hiển thị summary và kết quả từng decision; EXECUTING/UNCERTAIN không có nút retry/approve lại.
- Copilot: loading, disable trong request, chống double submit, `res.ok` + domain `ok`, lỗi HTTP/422/auth/non-JSON rõ và reenable trong finally. Output role/status aria-live. Form có action/method/CSRF chuẩn cho fallback không JS nếu có thể. Không sửa công thức/phí trả góp.
- Bỏ claim 'Trả góp 0%' nếu phí cấu hình khác 0; bỏ 'chính xác 100%, không bao giờ sai số'. Trade-in UI đổi thành thu thập thông tin/định giá thủ công, không còn hứa khung giá thu/tiền bù. KB gọi đúng sparse token cosine; radar nói đúng nguồn/khoảng thời gian/coverage.
- Spec-Card: có trạng thái tải/lỗi/empty catalog; lỗi 404/409/503 không giữ ảnh cũ như đang hợp lệ hoặc link tải sai SKU. Chỉ bật download cho preview hiện tại đã thành công. Cập nhật promo thay đổi phải làm preview cũ hết hiệu lực. Không có catalog thì không request URL SKU rỗng.
- Nhãn tiếng Việt cho draft/queued/sending/sent/failed/uncertain và disabled automation; giữ code kỹ thuật ở details/title nếu cần. FollowUpSchedule hiện mã backend chỉ chuyển QUEUED, chưa reconcile khi Task gửi xong: hiển thị delivery thực từ Task/OutboundDispatch liên kết bằng idempotency_key followup:<id>, không gọi QUEUED là SENT; phân biệt trạng thái lịch và kết quả gửi, kể cả cancellation xảy ra khi task đã SENDING/UNCERTAIN. Ưu tiên derive từ dữ liệu thật thay thêm state machine.
- Nút copy chỉ ghi clipboard/điền nháp, không tự gửi/submit. Không thêm gửi mới cho source draft chưa có thread thật. Labels/focus/keyboard và aria-live đủ dùng.
- Verification offline: API flash failures và render tabs/auth/CSRF; JS check và một check hành vi runnable cho duplicate submit, HTTP/domain failure recovery, preview lỗi không còn download, copy không phát request send. Không thêm test framework. Kiểm layout desktop/mobile bằng ảnh render offline nếu browser có sẵn, không bật app/live worker.
- Chạy required checks, READY_FOR_REVIEW R4 rồi dừng source. Sau nghiệm thu mới R5 docs và bàn giao.

### Review giữa R3C1 — atomic KB và model demand

- Tái hiện SQLite tạm với event before_cursor_execute raise REVIEW_SECOND_INSERT_ERROR tại INSERT kb_examples thứ hai trong batch hai Q/A. ingest raise; caller rollback; Session mới vẫn thấy 1 KBExample. begin_nested/release savepoint đầu trong SQLite legacy autocommit đã persist hàng trước outer commit. Cần outer transaction thật bao toàn batch, giữ dedup concurrent; lỗi DB sau không để batch nửa chừng. Regression inject lỗi INSERT thứ hai, Session mới count=0.
- _item_matches_demand(Dell Latitude 5420 12tr, text='tim dell xps 12tr') trả True: requested_brands gồm dell/xps và any(dell) che mất dòng máy yêu cầu. Phân biệt manufacturer với model-family/explicit model; Dell XPS không match Latitude chỉ vì cùng Dell/giá. Giữ yêu cầu nhiều lựa chọn hợp lý; không cần taxonomy/framework mới. Regression demand model-family khác ở cùng giá.
- Đã gửi review Antigravity để sửa cùng R3C1 trước nghiệm thu.

### R3C4 — nối KB đã duyệt vào workflow AI hiện có

- Review thấy KB hiện chỉ tra cứu qua UI/API; `app/ai/client.py` chưa đọc KBExample/retrieve_similar_kb_examples. Để chức năng học kinh nghiệm có tác dụng trong workflow, nối tối đa 3 Q/A approved, đúng persona hoặc ALL vào context request selector hiện tại. Không sinh đường trả lời/gửi mới, không thay schema output/Truth Guardrail/template render.
- KB chỉ là ví dụ cách tư vấn, không phải nguồn giá/spec/tồn kho/policy mới; redaction và strip historical prices lại ở boundary đọc để dữ liệu KB cũ cũng không đưa giá lỗi vào prompt. Không đưa raw customer PII vào log/error.
- Không tạo circular import ai/client <-> semantic_memory; dùng local import tại callsite nếu đủ. Retrieval phục vụ context không tự commit transaction/audit đang mở; thay đổi tối thiểu, không thêm service hay dependency.
- Test offline capture request 9Router giả: chỉ approved đúng persona/ALL, tối đa 3, không PII/giá cũ; catalog/template guardrail vẫn quyết định giá/spec/output, KB không gọi send/tool. Dify/offline path vẫn tương thích; nêu giới hạn live chưa kiểm.
- Giao riêng sau R3C3; checks và READY_FOR_REVIEW R3C4 rồi mới R4.

## Codex nghiệm thu R3C1 — cho phép bắt đầu R3C2

- Review độc lập tái hiện và yêu cầu sửa: KB savepoint ghi nửa batch trên SQLite khi insert sau lỗi; radar cùng hãng khác dòng bị coi là đủ hàng; golden_hours ký tự ² gây ValueError. Antigravity đã sửa, có regression.
- Codex tự chạy: 270 passed, 5 skipped, 1 warning in 52.73s; Ruff PASS, Mypy PASS 43 source files, JS syntax PASS, diff --check PASS. PostgreSQL/live chưa kiểm.
- Chấp nhận R3C1: nested KB validation/bounds, native atomic dedup, price stripping dạng đã test, approved-only retrieval; radar catalog status và matching theo family/use-case, window nguồn; lịch overnight/offset0/config invalid fail-closed.
- Giao R3C2 theo mục attribution có bằng chứng. Ghi RECEIVED R3C2, chỉ attribution trước, chưa automation R3C3/KB context R3C4/UI R4. Checks và READY_FOR_REVIEW R3C2, dừng source chờ review.

### PostgreSQL kiểm thử riêng đã chuẩn bị

- Docker có sẵn image pgvector/pgvector:pg16. Codex tạo container kiểm thử riêng `citilap-codex-review-pg-20261123` (ID bắt đầu 8eef8b821e50), localhost:55439, DB `citilap_test_codex_review`, user/password test-only; không mount dữ liệu vận hành và không sửa container citilap-postgres.
- Chỉ chạy suite opt-in trên DB tên citilap_test_* sau khi Antigravity READY và source ổn định. Chưa có kết quả PostgreSQL ở thời điểm ghi mục này. Sẽ xóa container/volume kiểm thử do phiên này tạo sau bàn giao.

### Review R3C2 — counter race PostgreSQL và order summary

- Codex đã tái hiện trên PostgreSQL test riêng, schema tạm đã dọn: hai Session insert mention khác nhau cùng code, barrier trước UPDATE attribution_codes sau khi đã COUNT. Kết quả stored mentions_count=1, evidence rows=2. COUNT sang Python rồi UPDATE vẫn lost update dưới READ COMMITTED; comment no-RMW-race hiện sai. Serialize theo code (sorted order), lấy lock trước đọc/count và kiểm lại state sau lock; không giữ lock qua network. Regression concurrent thật trên PG opt-in, SQLite cũng giữ đúng. Chú ý reversal/order ownership và stale Session khi concurrent WON/LOST.
- Codex tái hiện qua entrypoint thật trên SQLite tạm: hai conversation nhắc SV-T11, cùng WON/order_code SAME-ORDER. AttributionWonOrder=1 nhưng summary attributed_won_in_window=2. Phải phân biệt số hội thoại với số order unique; attributed/unattributed orders dedup normalized order_code, fallback conv id. Một order nhắc nhiều code không được cộng associations thành tổng đơn unique. Group won_orders cũng phải giữ tên đúng nghĩa hoặc đổi nhãn rõ.
- Radar đã có evidence tables nhưng không có row cho code đang fallback ac.mentions_count/ac.won_orders_count; giá trị legacy không bằng chứng không được lộ như evidence count. Default phải 0 khi evidence table có.
- R3C2 chưa nghiệm thu. Antigravity sửa cùng vòng, thêm regression và chạy checks rồi READY lại. Không mở R3C3 trước review.

### Review R3C2 — owner đổi mã đơn làm mất bằng chứng đơn cũ

- Codex tái hiện sequential qua observer + tag_conversation_sales_outcome thật: c1 và c2 cùng WON/ORDER1, evidence do c1 sở hữu. Đổi c1 sang WON/ORDER2: DB chỉ còn order:ORDER2, mất ORDER1 dù c2 vẫn WON/ORDER1 có mention. Khi xóa stale key phải chuyển/rebuild evidence order cũ nếu còn conversation WON khác backing, giống reversal; kiểm cả đổi order và đổi outcome. Thêm regression.
- Năm tests PostgreSQL sẵn có đã chạy độc lập trên container riêng: 5 passed in 3.66s (4 concurrency + 1 migration). Chưa có nghĩa R3C2 đã pass.

### Review R3C2 lần 2 — deadlock inbound/outcome trên PostgreSQL

- Codex tái hiện bản có code FOR UPDATE mới trên schema test riêng: inbound observer giữ Conversation sau flush rồi chờ code; tag_conversation_sales_outcome giữ code rồi chờ flush/commit Conversation. Event phối hợp before code lock ở inbound, after code lock ở outcome. Kết quả INBOUND OperationalError psycopg.errors.DeadlockDetected, OUTCOME_OK. Cần cùng thứ tự Conversation trước Code; outcome reload/lock Conversation trước thay outcome và trước code lock, flush outcome trong transaction đúng thời điểm để helper thấy DB state hiện tại. Không giữ transaction qua Chatwoot labels/network.
- _lock_codes_for_update vẫn chưa có no-op UPDATE trên SQLite như đã ghi RECEIVED. FOR UPDATE SQLite bị bỏ qua; bảo đảm serialization trước đọc owner/evidence ở outcome; regression concurrent reversal hai conversation chung order.
- PG regression mới validate URL bằng substring citilap_test_ trong raw URL là chưa đủ: dùng sqlalchemy.engine.make_url và kiểm driver PostgreSQL + parsed.database.startswith('citilap_test_'), invalid opt-in phải fail rõ, giống test_postgres_concurrency hiện có. Assert threads đã dừng, dùng event tại boundary code lock thay chỉ barrier start để test bắt được race cũ một cách ổn định.
- Chưa nghiệm thu R3C2; sửa lỗi deadlock và để lại regression PG inbound-versus-outcome, rồi checks/READY lần 3.

### Review R3C2 — dùng lock không đổi khóa chính cho Conversation

- Bản outcome đã lock Conversation trước Code vẫn deadlock khi hai conversation cùng order đồng thời WON->LOST: T1 owner c1 giữ code và cần reassign evidence sang c2 (FK FOR KEY SHARE); T2 giữ c2 FOR UPDATE và chờ code. Codex tái hiện PG: ['0:OK', '1:OperationalError: psycopg.errors.DeadlockDetected']. Barrier sau lock Conversation ở cả hai, event cho owner lấy code trước.
- Không sửa khóa chính Conversation nên dùng FOR NO KEY UPDATE (SQLAlchemy with_for_update(key_share=True) trên PostgreSQL; giống engine đã xử lý lock/FK) thay FOR UPDATE, giữ serialization qua UPDATE/flush trên SQLite. Thêm ca hai conversation cùng order concurrent reversal, cả hai phải xong, final evidence/counter=0. Giữ invariant Conversation trước Code.

### Review R3C2 — xác minh bản sửa khóa

- Codex chạy lại ca hai conversation đảo LOST với barrier sau lock Conversation và event buộc owner giữ code trước: cả hai OK, AttributionWonOrder=0, stored won_orders_count=0. Schema test riêng đã xóa. Bản FOR NO KEY UPDATE giải quyết interleaving từng deadlock, không chỉ dựa barrier khởi chạy ngẫu nhiên.

## Codex nghiệm thu R3C2 — giao R3C3

- Review độc lập tái hiện và yêu cầu sửa lost-update PostgreSQL, summary đếm conversation thành order, owner đổi order làm mất evidence cũ, deadlock inbound/outcome và deadlock FK khi hai conversation đảo LOST.
- Đã kiểm lại interleaving FK deterministic bằng barrier/event: cả hai transaction xong, evidence và counter về 0. Code serialization có sorted locks, SQLite no-op UPDATE; outcome lock FOR NO KEY UPDATE + flush Conversation trước Code, network labels sau commit.
- Codex tự chạy toàn suite có PostgreSQL opt-in trên container test riêng: **283 passed, 1 warning in 71.93s**, không skipped. Ruff PASS, Mypy PASS 44 files, JS syntax PASS, diff --check PASS. Baseline migrations không đổi. Warning Starlette/httpx sẵn có; không kiểm live external services.
- Chấp nhận R3C2. Giao R3C3 theo mục automation opt-in trong tài liệu: chỉ nối BackgroundWorkerManager, hai opt-in OFF, interval bounds, DB atomic claim/next_due/status commit trước executor, không replay RUNNING/UNCERTAIN khi restart. Không bật live worker hay sửa .env.
- Regression phải kiểm đường gọi từ manager thực, không chỉ helper claim. Executor fake kiểm claim đã commit qua Session độc lập, concurrent ticks/restart/STOP_ALL/crash-no-replay; API auth/CSRF cho mọi thao tác mới. Status API/UI có enabled, interval, last/next/error, xử lý đối soát rõ cho claim mơ hồ (không tự replay).
- Ghi RECEIVED R3C3 trước sửa. Chỉ R3C3; chưa R3C4/R4. Chạy checks, PostgreSQL riêng nếu có test mới phù hợp, ghi READY_FOR_REVIEW R3C3 rồi dừng source chờ review. Không commit/push, không live sends, không Overwrite/Save All buffer cũ.

### Review giữa R3C3 — returned uncertainty đang bị tự chạy lại

- Codex tái hiện manager thật trên SQLite tạm: followup executor thuần trả {ok:False, uncertain:True, error:SIDE_EFFECT_UNKNOWN}; tick tại t và t+120s (interval60) gọi executor 2 lần, job kết thúc FAILED cả hai. Sai contract không replay uncertain: returned uncertain, decision UNCERTAIN/EXECUTING, PARTIAL_FAILURE có side effects mơ hồ, malformed output sau execution đều phải UNCERTAIN, không FAILED auto-claim. Không suy ok=True nghĩa mọi decision thành công. Thêm tests với output thật shape Director partial failure/followups errors, không chỉ exception raise.
- Cùng repro, executor thấy session.in_transaction()=True từ STOP_ALL read. Claim Session đã đóng đúng, nhưng execution STOP_ALL SELECT vẫn mở transaction. Release read transaction trước executor; với Director thật context snapshot còn read transaction qua _plan_with_9router_llm. Chốt snapshot đọc xong trước network và giữ audit persist trước side effect; không commit vô tình pending work caller khác. Regression fake planner/notifier quan sát transaction/claim đã commit, không chỉ fake cả Director.
- Reconcile hiện reset RUNNING không expected run_token/acknowledgement, UI nút một click ngay cả executor còn sống; có thể tạo lượt concurrent sau interval. Cần token fence tại reconcile + xác nhận owner đã kiểm tra tiến trình/kết quả và chặn reset khi automation còn bật/STOP_ALL chưa bật; không coi mọi RUNNING là crash. Giữ thông tin run token/error vào audit trước reset. UI giải thích đây là mở lịch mới sau đối soát, không retry mù tác vụ gửi UNCERTAIN.
- next_due hiện tính từ thời điểm claim, không completion. Với job chạy lâu hơn interval có thể tick lại ngay sau xong; đặt next_due từ completion hoặc nêu rõ cadence. Status RUNNING cần next_due/last_started rõ; sau crash vẫn không tự reset.
- Chỉ R3C3, source đang làm chưa nghiệm thu; sửa các điểm trên và chạy checks/READY.

### Review R3C3 — STOP_ALL đổi lúc planner đang chạy

- Codex tái hiện manager thật + Director thật trên SQLite tạm: planner thuần giả bật STOP_ALL=TRUE qua Session khác rồi trả send_owner_briefing. notifier fake vẫn bị gọi 1 lần, job EXECUTED, decision EXECUTED. Snapshot stop_all hiện chỉ vào prompt, không chặn tool sau planner. Cần recheck STOP_ALL tại boundary thực thi mọi tool có side effect (đặc biệt notification) sau planner và trước effect; phân biệt analytical read-only vẫn có thể chạy. Không giữ transaction qua HTTP; giữ audit intent/result đúng khi bị chặn.
- Reconcile safety fence hiện `if enabled and not stop_all` sai yêu cầu đã giao. Phải chặn nếu `enabled OR not stop_all`: đối soát chỉ được khi job opt-in OFF VÀ STOP_ALL ON, cùng expected_run_token + acknowledgement. UI mô tả đúng cả hai điều kiện; test từng ô của ma trận enabled/STOP_ALL, không chỉ cả hai cùng unsafe.
