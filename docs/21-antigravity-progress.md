# Tiến độ Antigravity — CitiLap Auto

## RECEIVED R1

- **Thời gian nhận:** 2026-11-23 05:51:11 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (theo ủy quyền Owner trong `docs/20-overnight-antigravity-plan.md`)
- **Mốc nền:** `c78cfaa`
- **Phạm vi R1 (P0):**
  - **A. AI Director trust boundary** (`bridge/app/autosale/ai_director.py`, `bridge/app/autosale/spec_card.py`, API liên quan nếu cần trả lỗi đúng):
    - Kiểm kiểu toàn bộ envelope/choices/message/tool_calls/function/arguments trong `_plan_with_9router_llm`; chỉ nhận object arguments, tool allowlist, kiểu/phạm vi tham số; không để malformed JSON/list/null/bool/unknown tool crash hoặc fallback `{}` thành mutation mặc định.
    - Từ chối unknown autonomy level, không tự nâng sang `SEMI_AUTO`.
    - Áp dụng cùng validation (Pydantic) tại `execute_tool` cho cả planner, gọi trực tiếp, API và approve.
    - Spec-card SKU không tồn tại, không `CON_HANG`, hoặc catalog stale phải báo lỗi rõ, không tự đổi sang SKU đầu tiên; kiểm persona/path input ở hàm dùng chung `spec_card.py`.
    - Exceptions/catalog không hợp lệ trả kết quả và audit lỗi rõ ràng, không side effect từ input bị từ chối, không mở rộng tool registry.
  - **B. Follow-up lifecycle** (`bridge/app/autosale/followups.py`, `bridge/app/core/sync.py`, API hủy schedule nếu cần):
    - Chặn xếp outbound khi Account không `ACTIVE`, `stop_flag`, `STOP_ALL`, `HUMAN_ACTIVE`, hoặc mode/sync không phù hợp; giữ recheck ở dispatcher.
    - Idempotent: cadence/step đã queued hoặc hoàn tất không được tạo lại mỗi chu kỳ.
    - Hủy follow-up khi khách trả lời (nối thực tế vào inbound `core/sync.py` / observer) và khi `WON`/`LOST`; xử lý hủy task đã queued an toàn (giữ nguyên contract `SENDING`/`UNCERTAIN`).
    - Task commercial gắn `catalog_snapshot_json` đúng contract dispatcher; chặn tạo outbound giá cũ khi catalog stale.
    - Không gắn `SENT` khi task mới `PENDING`; dùng `QUEUED` phù hợp với UI/cancel logic.
    - Không bịa tồn kho `1 cây`, lịch `cuối tuần`, hay `hôm qua em có gửi`; dùng dữ liệu `CatalogAdapter` và `brand_policy` hiện có.
  - **Nghiệm thu & Ràng buộc:**
    - Thêm regression tests offline cho toàn bộ ca R0-02..08 và các tiêu chí R1, không làm yếu test cũ.
    - Chạy `uv run pytest -q`, `uv run ruff check app tests`, `uv run mypy app`, `node --check app/web/static/app.js` từ `bridge/`.
    - Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không live sends, không bật worker/`FULL_AUTO`, không commit/push.
    - Khi hoàn tất, cập nhật `READY_FOR_REVIEW R1` và dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R1

- **Thời gian hoàn tất:** 2026-11-23 06:00:00 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R1` — đã dừng sửa source, chờ Codex review & nghiệm thu.

### File thay đổi

1. `bridge/app/autosale/ai_director.py`
   - Khớp 1-1 allowlist tool với `AISalesDirector.TOOL_SCHEMAS` (gỡ 3 nhánh tool không quảng bá `copilot_compare`, `copilot_installment`, `search_pancake_memory` khỏi `execute_tool` và gỡ `search_pancake_memory` khỏi `safe_auto_tools`).
   - Thêm validator Pydantic strict dùng chung (`validate_tool_invocation`, `TOOL_ARG_MODELS`, `normalize_autonomy_level`) áp dụng tại cả `_plan_with_9router_llm`, `execute_tool`, `run_autonomous_cycle`, và `approve_and_execute_decision`.
   - Từ chối unknown `autonomy_level` (không tự nâng lên `SEMI_AUTO`), không phát sinh side effect khi input/autonomy bị từ chối.
   - `_plan_with_9router_llm` kiểm kiểu toàn bộ envelope (`data`, `choices`, `message`, `tool_calls`, `function`, `arguments`), chỉ chấp nhận JSON object arguments hợp lệ, và phân biệt rõ:
     - LLM tắt / lỗi mạng / HTTP != 200 → trả `None` (được phép fallback deterministic planner).
     - HTTP 200 nhưng envelope/tool_calls lỗi hoặc bị từ chối hết → trả `[]` (`run_autonomous_cycle` kiểm tra `llm_plan is not None`, không fallback chạy mutation mặc định).
   - `generate_spec_card` kiểm tra `prepare_snapshot()` + `is_stale()`, báo lỗi rõ `CATALOG_STALE` / `SKU_NOT_FOUND:<sku>` / `SKU_NOT_SELLABLE:<sku>:<status>`, không tự đổi sang SKU đầu tiên.
   - `execute_tool` bắt exception thành `{"ok": False, "error": "TOOL_EXECUTION_ERROR:..."}` và `run_autonomous_cycle` / `approve_and_execute_decision` chỉ coi `res.get("ok") is True` là thành công.
2. `bridge/app/autosale/spec_card.py`
   - Thêm `validate_persona_id` dùng chung (`^[A-Za-z0-9_-]{1,32}$`) và kiểm tra đường dẫn đầu ra nằm trong `out_root` để chặn path traversal.
3. `bridge/app/autosale/followups.py`
   - Chặn xếp outbound trong `process_due_followups` khi `STOP_ALL=TRUE`, Account không `ACTIVE`, `stop_flag=True`, `messenger_mode != AI_AUTO`, `conv.sync_state != READY`, hoặc `conv.handoff_state != AI_AUTO` (`HUMAN_ACTIVE`/`WAITING_HUMAN`/`AI_DRAFT`).
   - Kiểm tra catalog stale trước khi soạn/xếp outbound (`BLOCKED_CATALOG_STALE`, giữ `SCHEDULED`, không tạo task/giá cũ).
   - Gắn đầy đủ `referenced_skus_json`, `catalog_snapshot_json` (commercial fingerprint) và `expected_policy_v` đúng contract `CatalogAdapter.make_task_validator()` / `authorize_dispatch`.
   - Đổi trạng thái schedule khi tạo `Task(PENDING)` từ `SENT` sang `QUEUED`.
   - Idempotent trong `schedule_followups_for_conversation`: khóa `Conversation` (`with_for_update`) và không tạo lại bước đã ở `SCHEDULED` / `DRAFT_CREATED` / `QUEUED` / `SENT`.
   - Cập nhật `cancel_followups_for_conversation` và thêm `cancel_followup_schedule` để hủy cả trạng thái `QUEUED` và chuyển `Task(PENDING|LEASED)` liên quan sang `CANCELLED_STALE` (dispatch `queued` → `cancelled`), giữ nguyên `SENDING`/`UNCERTAIN`/`SUCCEEDED` và không ghi đè schedule đã `SENT`.
   - Sửa câu mẫu `_compose_followup_message`: bỏ chi tiết bịa (`1 cây`, `cuối tuần`, `hôm qua em có gửi`), dùng dữ liệu `CatalogAdapter` và `CITILAP_BRAND`.
4. `bridge/app/core/sync.py`
   - Nối `cancel_followups_for_conversation(..., reason="CUSTOMER_REPLIED", commit=False)` vào cả khách nhắn inbound qua `handle_chatwoot_message_webhook` và `observe_personal_messenger_event` trong cùng transaction nguyên tử.
5. `bridge/app/api/routes_autosale.py`
   - Từ chối `autonomy_level` không hợp lệ ở `POST /api/ai-director/run` (HTTP 400 / flash danger, không ghi đè `settings.ai_autonomy_level`).
   - Bắt `ValueError` từ `generate_spec_card_png` ở `GET /api/autosale/spec-card/{sku}` thành HTTP 400.
   - Chuyển `POST /api/autosale/followups/{followup_id}/cancel` sang dùng `cancel_followup_schedule`.
6. `bridge/app/web/templates/ai_hub.html`
   - Hiển thị badge `QUEUED` tách biệt `SENT` và cho phép nút Hủy trên trạng thái `QUEUED`.
7. `bridge/tests/test_r1_director_and_followups_trust_boundary.py` (mới)
   - 17 ca regression tests offline bao phủ R0-02..R0-08, review giữa vòng (`run_autonomous_cycle` với HTTP 200 rejected tool_calls vs HTTP 503 fallback), persona path traversal, safety gates follow-up, catalog fingerprint qua `authorize_dispatch`, stale catalog, idempotency, và hủy khi khách reply / WON / manual trong khi giữ nguyên `UNCERTAIN`.

### Checks thực chạy (từ `bridge/`, 100% offline)

- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
- `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
- `node --check app/web/static/app.js`: **PASS** (exit 0)
- `uv run pytest -q`: **PASS** (`237 passed, 5 skipped, 1 warning in 46.19s`, exit 0)

### Giới hạn & lưu ý

- 5 bài kiểm thử PostgreSQL (`skipped`) chưa chạy vì yêu cầu opt-in PostgreSQL live; toàn bộ kiểm thử chạy trên SQLite offline theo `tests/conftest.py`.
- Cảnh báo `StarletteDeprecationWarning` của `fastapi.testclient` là cảnh báo sẵn có từ mốc nền `c78cfaa`, không thay đổi dependency.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không thực hiện live send, không bật worker/`FULL_AUTO`, không commit/push.
- Các hạng mục ngoài phạm vi R1 (R0-01 `compare_skus`, atomic approval/reject `R2`, `multi_sale`/attribution/copilot/worker scheduler `R3`, UI error handling `R4`) giữ nguyên cho các vòng sau theo kế hoạch.


### Cập nhật sau Review R1 — READY_FOR_REVIEW R1 (lần 2)

- **Thời gian cập nhật:** 2026-11-23 06:02:00 +07:00
- **Đã sửa P0 (hủy follow-up bền vững):**
  - `bridge/app/autosale/followups.py`: trong `schedule_followups_for_conversation`, coi mọi `step_number` từng tồn tại cho `conversation_id` (bao gồm `SCHEDULED`, `DRAFT_CREATED`, `QUEUED`, `SENT`, `CANCELLED_CUSTOMER_REPLIED`, `CANCELLED_OUTCOME`, `CANCELLED_MANUAL`) là đã có cho cadence của hội thoại, không tự tạo lại ở các lần gọi `schedule` hoặc chu kỳ AI Director tiếp theo.
  - `bridge/tests/test_r1_director_and_followups_trust_boundary.py`: thêm `test_followup_cancellation_is_durable_across_reschedule_and_director_cycle` kiểm tra đầy đủ `schedule -> inbound reply / manual cancel -> schedule_followups_for_conversation -> execute_tool(schedule_or_run_followups) / run_autonomous_cycle` không tạo bước mới.
- **Checks chạy lại (từ `bridge/`, 100% offline):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q`: **PASS** (`238 passed, 5 skipped, 1 warning in 42.14s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R1` — dừng sửa source chờ Codex nghiệm thu R1 (chưa nhận R2).


---

## RECEIVED R2

- **Thời gian nhận:** 2026-11-23 06:04:03 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R1 đã nghiệm thu: 238 passed, 5 skipped, Ruff/Mypy/JS/diff PASS)
- **Phạm vi R2 (P0):**
  1. **Approval & Reject atomic transitions** (`bridge/app/autosale/ai_director.py`):
     - Conditional atomic `UPDATE` ở DB từ `PROPOSED -> EXECUTING` trước khi gọi tool (hai Session giữ stale `PROPOSED` chỉ thực thi đúng 1 lần; không giữ row lock qua HTTP).
     - Từ chối approve lại `FAILED` / `EXECUTING` / `APPROVED` / `EXECUTED` / `UNCERTAIN` / `REJECTED`. Exception sau claim chuyển `UNCERTAIN` (không replay được).
     - `reject_decision` dùng conditional `UPDATE` chỉ từ `PROPOSED -> REJECTED`, không ghi đè quyết định đã thực thi.
  2. **Transaction & Planner Audit** (`bridge/app/autosale/ai_director.py`):
     - Đảm bảo lỗi DB không làm poisoned Session trước khi ghi audit; rollback không làm mất claim đã commit; kết quả thiếu `ok=True` không báo thành công.
     - Phân biệt rõ trạng thái planner trong kết quả và `AuditLog`: `UNAVAILABLE` (fallback deterministic) vs `NO_ACTION` (HTTP 200 hợp lệ không có tool_calls) vs `REJECTED_MALFORMED` (HTTP 200 malformed/từ chối hết → `ok=False`, audit `PLANNER_REJECTED`, không báo `SUCCEEDED` giả).
  3. **Follow-up concurrency & conditional cancel** (`bridge/app/autosale/followups.py`):
     - `process_due_followups` claim từng `SCHEDULED` bằng conditional `UPDATE` (`SCHEDULED -> PROCESSING`) trước khi tạo `Message`/`Task`/`OutboundDispatch` để chống hai phiên chạy trùng trên stale snapshot.
     - Cancellation task dùng conditional `UPDATE` chỉ `PENDING`/`LEASED` tại thời điểm ghi DB, không ghi đè `SENDING`/`UNCERTAIN`/`SUCCEEDED`; giữ nguyên lock order với inbound/dispatcher.
  4. **UI error reporting cho approve/reject** (`bridge/app/api/routes_autosale.py`):
     - Không redirect flash `kind="ok"` khi `approve_and_execute_decision` hoặc `reject_decision` trả `ok=False`.
  5. **Regression tests offline & checks**:
     - Thêm regression tests offline cho toàn bộ ca R2, chạy `ruff`, `mypy`, `node --check`, `pytest`, ghi `READY_FOR_REVIEW R2` và dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R2

- **Thời gian hoàn tất:** 2026-11-23 06:12:40 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R2` — đã dừng sửa source, chờ Codex review & nghiệm thu (chưa nhận R3).

### File thay đổi trong R2

1. `bridge/app/autosale/ai_director.py`
   - `approve_and_execute_decision`: thực hiện conditional atomic `UPDATE AIAgentDecision SET status='EXECUTING' WHERE id=? AND status='PROPOSED'` (với `synchronize_session=False`) và `db.commit()` ngay trước khi gọi tool (không giữ row lock qua HTTP, hai Session giữ stale `PROPOSED` chỉ thực thi đúng 1 lần).
   - Từ chối approve lại mọi trạng thái không phải `PROPOSED` (`FAILED`, `EXECUTING`, `APPROVED`, `EXECUTED`, `UNCERTAIN`, `REJECTED`).
   - Bắt exception sau claim → `db.rollback()` (không mất claim `EXECUTING` đã commit, không để Session poisoned) và kết thúc sang `UNCERTAIN` để owner đối soát, không thể replay; kết quả thiếu `ok=True` hoặc không phải dict đều ghi `FAILED`.
   - `reject_decision`: dùng conditional atomic `UPDATE ... WHERE id=? AND status='PROPOSED'` → `REJECTED`, không bao giờ ghi đè quyết định đã `APPROVED`/`EXECUTED`/`EXECUTING`/`FAILED`/`UNCERTAIN`.
   - `execute_tool`: `db.rollback()` trong `except` để lỗi DB không làm poisoned Session của caller.
   - Planner audit (`_plan_with_9router_llm` & `run_autonomous_cycle`): phân biệt rõ `UNAVAILABLE` (fallback deterministic), `NO_ACTION` (HTTP 200 hợp lệ với 0 tool_calls → `ok=True`, audit `NO_ACTION`), `VALID_PLAN`, và `REJECTED_MALFORMED` (HTTP 200 malformed hoặc từ chối hết tool_calls → `ok=False`, audit `PLANNER_REJECTED`, 0 mutation, không báo `SUCCEEDED` giả).
2. `bridge/app/autosale/followups.py`
   - `process_due_followups`: chuẩn bị catalog snapshot & `sellable_items` trước khi khóa DB; với mỗi lịch đến hạn, chạy **1 transaction nguyên tử duy nhất**: khóa `Conversation` (`with_for_update()`) trước khi conditional claim `FollowUpSchedule` (`WHERE id=? AND status='SCHEDULED' AND due_at<=?`, `synchronize_session=False`) và tạo `Task`/`OutboundDispatch`/`Message` trong cùng transaction (không commit trạng thái `PROCESSING` trung gian, khớp lock order với `sync.py` inbound & `engine.py` dispatcher).
   - Khi compose/DB lỗi dù catalog fresh: rollback sạch (không tạo task/message, không kẹt `PROCESSING`), trả `ok=False` cùng `error_count`.
   - `_cancel_queued_task_for_followup`, `cancel_followup_schedule`, `cancel_followups_for_conversation`: dùng conditional SQL `UPDATE` (`synchronize_session=False`) kiểm tra trạng thái trực tiếp tại DB (`PENDING`/`LEASED` cho `Task`; `SCHEDULED`/`DRAFT_CREATED`/`QUEUED` cho `FollowUpSchedule`), không bao giờ ghi đè `SENDING`/`UNCERTAIN`/`SUCCEEDED` từ stale ORM snapshot.
3. `bridge/app/api/routes_autosale.py`
   - `approve_ai_decision_endpoint`: flash `kind="danger"` khi `res.get("ok")` là `False`.
   - `reject_ai_decision_endpoint`: flash `kind="warn"` khi `res.get("ok")` là `False`.
   - `run_due_followups_endpoint`: flash `kind="danger"` khi `res.get("ok")` là `False`.
4. `bridge/tests/test_r1_director_and_followups_trust_boundary.py`
   - Cập nhật assertion `cyc_rejected` khớp audit R2 (`ok is False`, `planner_status == "REJECTED_MALFORMED"`, `audit_result == "PLANNER_REJECTED"`).
5. `bridge/tests/test_r2_approval_audit_and_concurrency.py` (mới)
   - 16 ca regression offline bao phủ: 2 stale Sessions approve cùng `PROPOSED` chỉ gọi pure executor 1 lần; từ chối retry `FAILED`/`EXECUTING`/`APPROVED`/`EXECUTED`/`UNCERTAIN`/`REJECTED`; exception sau claim thành `UNCERTAIN` không replay; conditional reject không ghi đè quyết định đã thực thi; malformed persisted payload không gọi executor; phân biệt planner `REJECTED_MALFORMED` vs `NO_ACTION` vs `UNAVAILABLE` trong kết quả và `AuditLog`; 2 stale Sessions chạy `process_due_followups` không tạo trùng; single-tx không commit `PROCESSING` trung gian + inbound race trước claim + lỗi compose trả `ok=False`; conditional cancel không ghi đè `SENDING`/`UNCERTAIN` từ stale Session; và UI flash `danger`/`warn` cho approve/reject/run-due thất bại.

### Checks thực chạy (từ `bridge/`, 100% offline)

- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
- `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
- `node --check app/web/static/app.js`: **PASS** (exit 0)
- `uv run pytest -q`: **PASS** (`254 passed, 5 skipped, 1 warning in 49.91s`, exit 0)

### Giới hạn & lưu ý

- 5 bài kiểm thử PostgreSQL (`skipped`) chưa chạy (chỉ kiểm chứng trên SQLite offline theo `conftest.py`); cảnh báo `StarletteDeprecationWarning` là cảnh báo sẵn có từ mốc nền `c78cfaa`.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không live sends, không bật worker/`FULL_AUTO`, không commit/push.


### Cập nhật sau Review R2 — READY_FOR_REVIEW R2 (lần 2)

- **Thời gian cập nhật:** 2026-11-23 06:14:55 +07:00
- **Đã sửa lỗi audit rollback & `UNCERTAIN` với `execute_tool` thật:**
  - `bridge/app/autosale/ai_director.py`:
    - Trong `run_autonomous_cycle`, persist từng `AIAgentDecision` (`status="EXECUTING"`, giữ đúng `execution_mode=level` như `SEMI_AUTO`) và `db.commit()` **trước** khi gọi `execute_tool`, sau đó cập nhật kết quả (`EXECUTED` / `UNCERTAIN` / `FAILED`) qua conditional `UPDATE` và `db.commit()`. Rollback trong tool sau không bao giờ làm mất bản ghi audit của decision trước.
    - Trong `execute_tool`, mọi exception bắt được sau validation đều trả `{"ok": False, "uncertain": True, "error": "TOOL_EXECUTION_ERROR:..."}`; cả `run_autonomous_cycle` và `approve_and_execute_decision` đều chuyển trạng thái `UNCERTAIN` (chặn replay).
  - `bridge/tests/test_r2_approval_audit_and_concurrency.py`:
    - Thêm `test_real_execute_tool_notifier_exception_preserves_prior_audit_and_marks_uncertain` sử dụng `execute_tool` thật với `notifier.send_alert` raise `RuntimeError` trong cả `run_autonomous_cycle(SEMI_AUTO)` (kiểm tra đủ 2 decision trong DB: step 1 `EXECUTED`, step 2 `UNCERTAIN`) và `approve_and_execute_decision` (kiểm tra `UNCERTAIN` và chặn replay).
- **Checks chạy lại (từ `bridge/`, 100% offline):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q`: **PASS** (`255 passed, 5 skipped, 1 warning in 60.08s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R2` — dừng sửa source chờ Codex review & nghiệm thu (chưa nhận R3).


### Cập nhật sau Review R2 — READY_FOR_REVIEW R2 (lần 3)

- **Thời gian cập nhật:** 2026-11-23 06:16:50 +07:00
- **Đã sửa race tạo cadence ban đầu trên SQLite/PG:**
  - `bridge/app/autosale/followups.py`: trong `schedule_followups_for_conversation`, thực thi native no-op `UPDATE conversations SET id = id WHERE id = ?` (`synchronize_session=False`) làm câu lệnh đầu tiên để lấy write lock ngay trên cả SQLite và PostgreSQL trước khi đọc `existing_steps`, giữ nguyên `context_version`/`handoff_version`, không sửa baseline schema.
  - `bridge/tests/test_r2_approval_audit_and_concurrency.py`: thêm `test_concurrent_schedule_followups_two_threads_creates_exactly_two_steps` (2 thread + 2 Session + `Barrier(2)` gọi đồng thời → tổng chỉ tạo đúng 2 bước `[1, 2]`, `sorted(counts) == [0, 2]`, `handoff_version`/`context_version` giữ nguyên).
- **Checks chạy lại (từ `bridge/`, 100% offline):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q`: **PASS** (`256 passed, 5 skipped, 1 warning in 48.53s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R2` — dừng sửa source chờ Codex nghiệm thu R2 (chưa nhận R3).


---

## RECEIVED R3A

- **Thời gian nhận:** 2026-11-23 06:18:55 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R2 đã nghiệm thu: 256 passed, 5 skipped, Ruff/Mypy/JS/diff PASS)
- **Phạm vi R3A (P1 — chỉ R3A, chưa làm R3B/R3C):**
  1. **Catalog truth qua Copilot** (`bridge/app/autosale/copilot.py`):
     - `compare_skus`, `calculate_installment`, `estimate_tradein` (khi có `target_sku`): dùng `prepare_snapshot()` + từ chối catalog stale/missing và SKU không tồn tại hoặc không `CON_HANG` trước khi báo giá/so sánh.
     - Không khẳng định đã test pin khi `battery_test` trống.
     - `estimate_tradein`: xóa bảng giá thu hardcode không có nguồn duyệt; trả trạng thái cần Sale định giá thủ công (`manual_valuation_required=True`), `estimated_min_vnd=None`, `estimated_max_vnd=None`, `topup_min_vnd=None`, `topup_max_vnd=None`, kèm hướng dẫn thu thập thông tin máy. Không đổi công thức lãi/phí trả góp.
  2. **Catalog truth & promo qua Spec-Card** (`bridge/app/autosale/spec_card.py`, `bridge/app/api/routes_autosale.py`, `bridge/app/autosale/multi_sale.py` nếu truyền perk đã duyệt):
     - Endpoint `GET /api/autosale/spec-card/{sku}` kiểm tra `prepare_snapshot()` + từ chối stale/missing/non-`CON_HANG`.
     - `generate_spec_card_png` từ chối `item.status != CON_HANG`; không khẳng định đã test pin khi `battery_test` trống; ưu tiên `item.warranty_note` từ catalog nếu có; không tự phát minh lời hứa quà tặng cho `promo_code` tùy ý — chỉ hiển thị perk khi có `AttributionCode` đang `is_active=True` được lookup từ DB (truyền qua `promo_perk`).
  3. **Reverse Matching & Proactive Outreach** (`bridge/app/autosale/reverse_matching.py`, `bridge/app/autosale/ai_director.py`, `bridge/app/api/routes_autosale.py`):
     - `find_reverse_demand_matches`: loại hội thoại `WON`/`LOST`/`HUMAN_ACTIVE` và account không `ACTIVE` hoặc `stop_flag=True`; không khẳng định đã test pin khi `battery_test` trống.
     - `draft_proactive_outreach` (cả direct `execute_tool`, planner, API):
       - Kiểm tra catalog fresh + SKU tồn tại & `CON_HANG`; kiểm tra `account_id` tồn tại, `ACTIVE`, không `stop_flag`; validate `source_id` tồn tại (`Conversation` hoặc `DiscoveredPost`).
       - Nếu nguồn là `Conversation`: từ chối nếu `WON`/`LOST`/`HUMAN_ACTIVE`; ghi nháp trực tiếp vào **original thread**, giữ nguyên `handoff_state` (không dựng `proactive_<conv_id>` để lách `HUMAN_ACTIVE`).
       - Nếu nguồn là `DiscoveredPost` (chưa có Messenger thread thật): chỉ tạo bản nháp gắn nguồn xác minh (`AI_DRAFT`, không bao giờ `AI_AUTO`, đánh dấu rõ chưa có thread thật để không đưa vào auto-followup).
       - Chống append trùng mỗi cycle (idempotent theo `(conversation/source, sku)`).
       - Nội dung thương mại render từ `CatalogItem` + template đã xác minh, không lưu giá/spec bịa từ `message_text` LLM như nội dung đã xác minh.
  4. **Tests & Checks**:
     - Cập nhật assertion trade-in cũ trong `test_autosale_v2_and_ai_director.py` theo contract định giá thủ công (bỏ giá thu bịa).
     - Thêm regression tests offline đầy đủ cho service & API R3A; chạy `ruff`, `mypy`, `node --check`, `pytest`; ghi `READY_FOR_REVIEW R3A` và dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R3A

- **Thời gian hoàn tất:** 2026-11-23 06:26:10 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R3A` — đã dừng sửa source, chờ Codex review & nghiệm thu (chưa nhận R3B/R3C).

### File thay đổi trong R3A

1. `bridge/app/autosale/copilot.py`
   - Thêm `_get_verified_sellable_item`: gọi `prepare_snapshot()`, từ chối `CATALOG_STALE`, `SKU_NOT_FOUND`, và `SKU_NOT_SELLABLE` (non-`CON_HANG`, xử lý dứt điểm R0-01) cho cả `compare_skus`, `calculate_installment`, và `estimate_tradein` (khi có `target_sku`).
   - Bỏ khẳng định bịa `"Đã test kỹ tại shop"` khi `battery_test` trống.
   - `estimate_tradein`: xóa hoàn toàn bảng giá thu hardcode `base_map`/`cond_mult`; trả `manual_valuation_required=True`, `estimated_min_vnd=None`, `estimated_max_vnd=None`, `topup_min_vnd=None`, `topup_max_vnd=None` cùng hướng dẫn thu thập thông tin máy cho Sale định giá thủ công. Không thay đổi công thức/phí trả góp.
2. `bridge/app/autosale/spec_card.py`, `bridge/app/api/routes_autosale.py`, `bridge/app/autosale/multi_sale.py`
   - `generate_spec_card_png`: từ chối `item.status != CON_HANG`; không khẳng định đã test pin khi `battery_test` trống; ưu tiên `item.warranty_note` từ catalog trước fallback policy shop; không tự phát minh quà tặng cho `promo_code` tùy ý — chỉ hiển thị ưu đãi khi nhận `promo_perk` đã duyệt từ `AttributionCode` đang `is_active=True`.
   - `GET /api/autosale/spec-card/{sku}`: gọi `prepare_snapshot()` (503 nếu stale, 404 nếu thiếu, 409 nếu non-`CON_HANG`) và lookup `AttributionCode` active trong DB trước khi truyền `promo_perk`.
   - `multi_sale.py`: lookup `AttributionCode` active trước khi truyền `promo_code`/`promo_perk` vào `generate_spec_card_png`.
3. `bridge/app/autosale/reverse_matching.py`
   - `find_reverse_demand_matches`: kiểm `prepare_snapshot()` + `is_stale()`; loại hội thoại `WON`/`LOST`/`HUMAN_ACTIVE`, thread nháp giả (`proactive_%`, `draft_post:%`), và tài khoản không `ACTIVE` / `stop_flag=True` (nguồn Post chỉ gán tài khoản `PERSONAL` đang `ACTIVE`); không khẳng định đã test pin khi `battery_test` trống.
4. `bridge/app/autosale/ai_director.py` & `bridge/app/autosale/followups.py`
   - `draft_proactive_outreach` (cả direct `execute_tool`, planner, API):
     - Kiểm tra catalog fresh + SKU `CON_HANG`; reload tươi từ DB (`populate_existing=True`) cho `Account`, `Conversation`, `DiscoveredPost` (không tin stale identity map).
     - Chặn `SYNTHETIC_DRAFT_SOURCE_NOT_ALLOWED` nếu gọi outreach bằng thread nháp giả (`draft_post:*`, `proactive_*`).
     - Nguồn `Conversation`: chặn `WON`/`LOST`/`HUMAN_ACTIVE`/`ACCOUNT_MISMATCH`; ghi nháp trực tiếp vào **original thread**, giữ nguyên `handoff_state`, không dựng `proactive_<id>`.
     - Nguồn `DiscoveredPost`: kiểm `acc.channel_type == PERSONAL` và chặn `POST_ACCOUNT_MISMATCH` nếu `assigned_account_id` khác `account_id`; chỉ tạo nháp (`AI_DRAFT`, `SYNC_GAP`, `can_auto_send=False`), tuyệt đối không tạo synthetic `AI_AUTO` và bị chặn trong `schedule_followups_for_conversation`.
     - Chống append trùng mỗi cycle theo `source_id` idempotent `br:ai_outreach:<source>:<sku>`.
     - Render nội dung thương mại hoàn toàn từ `CatalogItem` đã xác minh, không lưu giá/spec bịa từ `message_text` LLM.
5. Tests
   - `bridge/tests/test_autosale_v2_and_ai_director.py`: cập nhật assertion `copilot/tradein` khớp contract định giá thủ công (bỏ giá thu bịa).
   - `bridge/tests/test_r3a_catalog_truth_and_outreach.py` (mới): 5 bộ regression offline bao phủ Copilot (`compare`/`installment`/`tradein` với `DAT_COC`, SKU thiếu, stale, pin trống, định giá thủ công), Spec-Card service + HTTP API (404/409/503, promo unknown/inactive vs active), reverse matching loại `LOST`/`HUMAN_ACTIVE`/paused, outreach giữ original thread/chống trùng/chặn giá bịa/Post draft-only không vào auto-followup/chặn `POST_ACCOUNT_MISMATCH`/chặn synthetic source, và 2-Session stale identity map reload (`HUMAN_ACTIVE` & `stop_flag`).

### Checks thực chạy (từ `bridge/`, 100% offline)

- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
- `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
- `node --check app/web/static/app.js`: **PASS** (exit 0)
- `uv run pytest -q`: **PASS** (`261 passed, 5 skipped, 1 warning in 59.69s`, exit 0)

### Giới hạn & lưu ý

- 5 bài test PostgreSQL (`skipped`) chưa chạy (chỉ kiểm chứng trên SQLite offline theo `conftest.py`); cảnh báo `StarletteDeprecationWarning` là cảnh báo sẵn có từ mốc nền `c78cfaa`.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không live sends, không bật worker/`FULL_AUTO`, không commit/push; chưa chạm phạm vi R3B/R3C.


---

## RECEIVED R3B

- **Thời gian nhận:** 2026-11-23 06:28:07 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R3A đã nghiệm thu: 261 passed, 5 skipped, Ruff/Mypy/JS/diff PASS)
- **Phạm vi R3B (P1 — chỉ R3B, chưa làm R3C):**
  1. **Không bịa stable author ID** (`bridge/app/autosale/multi_sale.py`):
     - Kiểm tra `normalize_stable_author_id(post.author_id)` ngay đầu `fan_out_post_to_multiple_sales` — nếu thiếu/không hợp lệ, từ chối rõ (`POST_MISSING_VERIFIED_AUTHOR_ID`) **trước** khi gọi AI, sinh ảnh Spec-Card, hoặc tạo Task; bỏ hoàn toàn fallback giả `fb_multi_{post.id}`.
  2. **Bảng lịch phụ `TaskSchedule` & thực thi stagger thật ở dispatcher/lease** (`bridge/app/core/models.py`, `bridge/app/core/engine.py`, `bridge/app/autosale/multi_sale.py`):
     - Thêm bảng ORM phụ `task_schedules` (`TaskSchedule(task_id PK FK tasks.id ON DELETE CASCADE, due_at DateTime(tz=True), created_at)`), không sửa baseline tables/migrations `0001`/`0002`, không sửa `Task.created_at`, không dùng `sleep`.
     - `fan_out_post_to_multiple_sales` ghi `Task` + `TaskSchedule(task_id, due_at=now + timedelta(seconds=delay))` trong **cùng một transaction** (khi `delay > 0`).
     - `lease_next_task`: bỏ qua task có `TaskSchedule.due_at > now` (hỗ trợ tham số tùy chọn `now: datetime | None = None` cho clock-controlled test, mặc định `utcnow()`).
     - `authorize_dispatch`: kiểm tra `TaskSchedule` (trong cùng locked transaction) và chặn rõ `TASK_NOT_DUE_YET` nếu `due_at > now_locked` — chặn cả task được lease trực tiếp / giữ lease cũ chưa đến hạn (hỗ trợ `now: datetime | None = None` tùy chọn cho clock-controlled test, giữ mặc định `utcnow()`).
  3. **Idempotency & conflict handling, bỏ hậu tố chưa duyệt** (`bridge/app/autosale/multi_sale.py`):
     - Fanout lặp/concurrent giữ `Task.idempotency_key` unique, bắt `IntegrityError` gọn per-account bằng nested savepoint (`begin_nested()`), không tạo nhiệm vụ trùng, không ghi đè/retry `UNCERTAIN`, không báo thành công giả nếu mọi account đều lỗi.
     - Bỏ hậu tố hứa `"miễn phí nâng cấp/cài đặt"` khỏi mảng đa dạng câu văn; chỉ giữ nội dung đã xác minh từ `brand_policy`/catalog.
  4. **Tests & Checks**:
     - Cập nhật test fanout cũ trong `test_autosale_v2_and_ai_director.py` (đặt `multi_sale_stagger_seconds=0` đúng intent authorize ngay của test cũ).
     - Thêm regression tests offline clock-controlled (không `sleep`) cho: thiếu author bị chặn trước AI/card/task, task thứ hai bị bỏ qua bởi `lease_next_task` & bị chặn bởi `authorize_dispatch` trước due và chạy được sau due qua Session mới/restart, `STOP_ALL` & `account.stop_flag` vẫn chặn sau due, fanout lặp/concurrent không tạo trùng và giữ `UNCERTAIN`.
     - Chạy `ruff`, `mypy`, `node --check`, `pytest`; ghi `READY_FOR_REVIEW R3B` và dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R3B

- **Thời gian hoàn tất:** 2026-11-23 06:34:45 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R3B` — đã dừng sửa source, chờ Codex review & nghiệm thu (chưa nhận R3C).

### File thay đổi trong R3B

1. `bridge/app/core/models.py`
   - Thêm bảng phụ `task_schedules` (`TaskSchedule(task_id PK FK tasks.id ON DELETE CASCADE, due_at DateTime(tz=True) indexed, created_at)`) để lưu lịch thực thi bền qua Session/restart mà không sửa baseline tables/migrations `0001`/`0002` và không làm giả `Task.created_at`.
2. `bridge/app/core/engine.py`
   - `_has_task_schedules_table(session)` dùng `inspect(session.connection()).has_table("task_schedules")` trên đúng connection/transaction đang giữ lock, **không nuốt exception** (lỗi introspection thật fail-closed/propagate, không fail-open).
   - Thêm `_task_declares_delayed_schedule(task)` phát hiện task khai báo `stagger_seconds > 0` hoặc `due_at` trong `payload_json`.
   - `lease_next_task` (hỗ trợ `now: datetime | None = None`): bỏ qua task có `TaskSchedule.due_at > now`, và fail-closed (`None`) nếu task khai báo delayed schedule nhưng thiếu bảng `task_schedules` hoặc thiếu row `TaskSchedule`. Task thường trên legacy baseline schema không bị ảnh hưởng.
   - `authorize_dispatch` (hỗ trợ `now: datetime | None = None`): kiểm tra `TaskSchedule` trong cùng locked transaction; trả `(False, "TASK_NOT_DUE_YET")` nếu `due_at > now_locked` (chặn cả direct/pre-leased bypass) và `(False, "TASK_SCHEDULE_MISSING")` nếu task khai báo delayed schedule nhưng thiếu bảng/row lịch. Giữ nguyên `STOP_ALL`, `Account.stop_flag`, `AccountLock`, fencing, quota.
3. `bridge/app/autosale/multi_sale.py`
   - Kiểm tra `normalize_stable_author_id(post.author_id)` ngay đầu `fan_out_post_to_multiple_sales` — từ chối rõ `POST_MISSING_VERIFIED_AUTHOR_ID` **trước** gọi AI, sinh Spec-Card, hoặc tạo Task; bỏ hoàn toàn fallback giả `fb_multi_{post.id}`.
   - Ghi `Task` + `TaskSchedule(task_id, due_at)` trong cùng transaction (savepoint per-account `begin_nested()`).
   - `IntegrityError` per-account chỉ cộng `skipped_existing_count` sau khi xác minh row `Task.idempotency_key` thực sự tồn tại trong DB; constraint error khác ghi `failed_accounts` và trả `ok=False`. Không ghi đè/retry `UNCERTAIN`.
   - Bỏ hậu tố hứa `"miễn phí nâng cấp/cài đặt"` chưa duyệt, thay bằng thông tin chính sách đã xác minh.
4. Tests
   - `bridge/tests/test_autosale_v2_and_ai_director.py`: đặt `multi_sale_stagger_seconds=0` trước test fan-out authorize ngay đúng intent cũ.
   - `bridge/tests/test_r3b_multi_sale_and_task_schedule.py` (mới): 4 bộ regression offline clock-controlled (không `sleep`) bao phủ: từ chối thiếu author trước AI/card/task; stagger `due_at` chặn cả `lease_next_task` lẫn direct `authorize_dispatch` trước due qua Session mới/restart và cho chạy sau due trong khi `STOP_ALL`/`account.stop_flag` vẫn chặn; fanout concurrent 2 thread & lặp giữ idempotency + `UNCERTAIN` + không có hậu tố hứa nâng cấp; và fail-closed khi `inspect` raise `RuntimeError`, chặn `TASK_SCHEDULE_MISSING` khi thiếu metadata lịch, trong khi task thường trên legacy schema không có `task_schedules` vẫn chạy đúng.

### Checks thực chạy (từ `bridge/`, 100% offline)

- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
- `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
- `node --check app/web/static/app.js`: **PASS** (exit 0)
- `uv run pytest -q`: **PASS** (`265 passed, 5 skipped, 1 warning in 53.62s`, exit 0)

### Giới hạn & lưu ý

- 5 bài test PostgreSQL (`skipped`) chưa chạy (chỉ kiểm chứng trên SQLite offline theo `conftest.py`); cảnh báo `StarletteDeprecationWarning` là cảnh báo sẵn có từ mốc nền `c78cfaa`.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không live sends, không bật worker/`FULL_AUTO`, không commit/push; chưa chạm phạm vi R3C.


### Cập nhật sau Review R3B — READY_FOR_REVIEW R3B (lần 2)

- **Thời gian cập nhật:** 2026-11-23 06:37:40 +07:00
- **Đã sửa lỗi head-of-line blocking khi task lịch thiếu metadata:**
  - `bridge/app/core/engine.py`: trong `lease_next_task`, khi candidate khai báo `stagger_seconds > 0` / `due_at` nhưng thiếu bảng `task_schedules` hoặc thiếu row `TaskSchedule`, chuyển ngay `task.status = CANCELLED_STALE`, `task.error_message = "TASK_SCHEDULE_MISSING"` và `session.commit()` (trả `None`, không tự tạo lịch/retry), để tick kế tiếp lease được các task sẵn sàng khác trên cùng account. Giữ nguyên direct `authorize_dispatch` trả `(False, "TASK_SCHEDULE_MISSING")`.
  - `bridge/tests/test_r3b_multi_sale_and_task_schedule.py`: thêm `test_corrupted_scheduled_task_does_not_head_of_line_block_ready_task` (task `priority=0` thiếu `TaskSchedule` bị chuyển `CANCELLED_STALE` + `TASK_SCHEDULE_MISSING` ở tick 1; task ready `priority=10` cùng account được lease ở tick 2).
- **Checks chạy lại (từ `bridge/`, 100% offline):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q`: **PASS** (`266 passed, 5 skipped, 1 warning in 55.81s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R3B` — dừng sửa source chờ Codex nghiệm thu R3B (chưa nhận R3C).


---

## RECEIVED R3C1

- **Thời gian nhận:** 2026-11-23 06:40:02 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R3B đã nghiệm thu: 266 passed, 5 skipped, Ruff/Mypy/JS/diff PASS)
- **Phạm vi R3C1 (P1 — chỉ KB, Market Radar, Active Hours; chưa R3C2 Attribution hay R3C3 Automation):**
  1. **Pancake Semantic KB** (`bridge/app/ai/client.py`, `bridge/app/autosale/semantic_memory.py`, `bridge/app/api/routes_autosale.py`):
     - Sửa strip giá lịch sử trong `process_pancake_chat_export_for_kb` (và `semantic_memory.py`): loại bỏ cả định dạng VND đầy đủ (`12.500.000 VND`, `12,500,000đ`, `12500000 VNĐ`, `12.5tr`, `12 triệu`, v.v.) mà không để sót mảnh giá và không strip RAM/SSD/CPU (`16GB`, `512GB`, `i5-1145G7`, `Gen 12`, `RTX 3060`).
     - Validate nested payload + size bounds (Pydantic) trước mọi ghi DB; không partial batch; lỗi không echo raw PII; dedup theo source pair bền và đồng thời bằng deterministic ID (`kb_<sha256>`) + savepoint xử lý trùng; giữ retrieval approved-only và sparse token cosine (không thêm dependency/embedding).
  2. **Market Radar** (`bridge/app/autosale/market_radar.py`):
     - Phân biệt `catalog_status` (`FRESH` vs `STALE_OR_UNAVAILABLE`) với hết hàng (`OUT_OF_STOCK`): khi catalog stale/unavailable không suy ra `missed_demand`.
     - Demand matching xét cả brand/model/use-case ngoài tầm giá khi phát hiện missed inventory.
     - Lọc `won_by_group` đúng cửa sổ thời gian `days` và `source_tag` thật (`src:group:<group_id>`), gắn rõ metadata `metric_basis` (chỉ số chuyển đổi theo nguồn, chưa có monetary cost/revenue — không bịa ROI tiền).
  3. **Active Working Hours Schedule** (`bridge/app/autosale/schedule.py`):
     - Sửa `timezone_offset_hours = 0` không bị `or 7` đổi thành `+7` (dùng `if sched.timezone_offset_hours is None else int(...)`).
     - Hỗ trợ cửa sổ nghỉ qua đêm (`brk_s > brk_e`, ví dụ `23h–01h` chặn `00h`!).
     - Quy ước `start == end` rõ ràng (coi `work_start_hour == work_end_hour` là cấu hình không hợp lệ/đóng hoặc rõ ràng theo contract; `brk_s == brk_e` = không có giờ nghỉ).
     - Config không hợp lệ (hour ngoài `[0, 23]`, timezone ngoài `[-12, 14]`, `work_start_hour == work_end_hour`, `golden_hours_csv` chứa token sai kiểu/ngoài biên) fail-closed `(False, False, "INVALID_SCHEDULE_CONFIG:...")` thay vì crash hay mở lịch.
  4. **Tests & Checks**:
     - Thêm regression tests offline cho service & API R3C1 (clock-controlled biên đầu/cuối cho lịch, full VND price stripping, nested KB validation không echo PII + dedup bền/concurrent, radar stale vs out-of-stock + brand/use-case + time-window).
     - Chạy `ruff`, `mypy`, `node --check`, `pytest`; ghi `READY_FOR_REVIEW R3C1` và dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R3C1

- **Thời gian hoàn tất:** 2026-11-23 06:48:15 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R3C1` — đã dừng sửa source, chờ Codex review & nghiệm thu (chưa nhận R3C2/R3C3).

### File thay đổi trong R3C1

1. `bridge/app/ai/client.py`
   - Thêm `strip_historical_prices` dùng trong `process_pancake_chat_export_for_kb` để loại bỏ giá lịch sử đầy đủ: VND có dấu phân cách (`12.500.000 VND`, `12,500,000đ`), VND chữ số liền (`12500000 VNĐ`), triệu/tr/củ (`12.5tr`, `12tr5`, `12 triệu`, `10 củ`), và mức trăm nghìn (`500k`) mà không để sót mảnh giá và không strip thông số phần cứng (`16GB`, `512GB`, `i5-1145G7`, `Gen 12`, `RTX 3060`, `2K`, `4K`).
2. `bridge/app/autosale/semantic_memory.py` & `bridge/app/api/routes_autosale.py`
   - Thêm validation nested payload + size bounds (`_KBMessageInput`, `_KBConversationInput`, `MAX_KB_CONVERSATIONS_PER_BATCH=200`, `MAX_KB_MESSAGES_PER_CONVERSATION=200`, `MAX_KB_MESSAGE_LENGTH=4000`) chạy trước mọi ghi DB; lỗi validation trả `INVALID_KB_PAYLOAD:<loc>:<type>` không bao giờ echo raw input/PII.
   - Đảm bảo batch all-or-nothing và dedup bền/concurrent bằng deterministic `kb_<sha256>` + native `INSERT ... ON CONFLICT (id) DO NOTHING` (`sqlite_insert` / `pg_insert`) trong **1 outer transaction duy nhất** (không dùng `begin_nested()`/savepoint; lỗi ở insert thứ 2 rollback sạch, Session mới thấy `count == 0`).
   - Giữ retrieval approved-only (`is_approved=True`) và sparse token cosine, không thêm dependency/embedding.
   - `POST /api/autosale/kb/ingest` bắt lỗi trả HTTP 400 / flash danger đã làm sạch (không lộ PII).
3. `bridge/app/autosale/market_radar.py`
   - Phân biệt `catalog_status`: `"STALE_OR_UNAVAILABLE"` (không suy ra `missed_demand`, `missed_demand_evaluated=False`) vs `"OUT_OF_STOCK"` vs `"FRESH"`.
   - `_item_matches_demand`: tách `MODEL_FAMILY_TOKENS` và `MANUFACTURER_TOKENS` (`"tìm dell xps 12tr"` không match `"Dell Latitude 5420"` dù cùng Dell/giá; giữ hỗ trợ multi-choice như `"ThinkPad hoặc Latitude"`) và xét use-case `gaming`/`graphics`.
   - Lọc `Conversation` theo đúng cửa sổ `days` và gắn rõ `metric_basis="source_conversion_counts_only"`, `has_monetary_roi=False` (không bịa ROI tiền).
4. `bridge/app/autosale/schedule.py`
   - Sửa `timezone_offset_hours = 0` không bị `or 7` đổi thành `+7`.
   - Hỗ trợ cửa sổ nghỉ qua đêm (`brk_s > brk_e`, ví dụ `23h–01h` chặn `00h`).
   - Quy ước `start == end` rõ ràng (`work_start_hour == work_end_hour` fail-closed; `break_start_hour == break_end_hour` = không có giờ nghỉ).
   - Mọi config sai (hour ngoài `[0,23]`, offset ngoài `[-12,14]`, `golden_hours_csv` chứa token sai hoặc ký tự số Unicode như `"²"` `U+00B2`) fail-closed `(False, False, "INVALID_SCHEDULE_CONFIG:...")`.
5. `bridge/tests/test_r3c1_kb_radar_and_schedule.py` (mới)
   - Regression tests offline đầy đủ cho: full VND price stripping & bảo toàn phần cứng; nested KB validation/bounds không echo PII + rollback toàn batch khi lỗi insert thứ 2 qua Session mới + dedup 2-thread concurrent + API 400 + approved-only retrieval; Market Radar stale vs out-of-stock + `Dell XPS` vs `Dell Latitude` + gaming/use-case + cửa sổ thời gian; Active Hours nghỉ qua đêm `23h–01h` (chặn `00h`), offset 0, biên đầu/cuối, `start==end`, và fail-closed kể cả `"²"`.

### Checks thực chạy (từ `bridge/`, 100% offline)

- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
- `uv run mypy app`: **PASS** (`Success: no issues found in 43 source files`, exit 0)
- `node --check app/web/static/app.js`: **PASS** (exit 0)
- `uv run pytest -q`: **PASS** (`270 passed, 5 skipped, 1 warning in 55.13s`, exit 0)

### Giới hạn & lưu ý

- 5 bài test PostgreSQL (`skipped`) chưa chạy (chỉ kiểm chứng trên SQLite offline theo `conftest.py`); cảnh báo `StarletteDeprecationWarning` là cảnh báo sẵn có từ mốc nền `c78cfaa`.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không live sends, không bật worker/`FULL_AUTO`, không commit/push; chưa chạm phạm vi R3C2 (attribution) hay R3C3 (automation).


---

## RECEIVED R3C2

- **Thời gian nhận:** 2026-11-23 06:50:32 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R3C1 đã nghiệm thu: 270 passed, 5 skipped, Ruff/Mypy/JS/diff PASS)
- **Phạm vi R3C2 (P1 — chỉ Attribution có bằng chứng; chưa R3C3 automation hay UI R4):**
  1. **Bảng bằng chứng idempotent** (`bridge/app/core/models.py`, không sửa baseline migrations `0001`/`0002`):
     - `AttributionMention` (`attribution_mentions`): bằng chứng khách hàng nhắc mã trên `Message` thật (`id` deterministic `am_<sha256(code|channel_type|account_id|external_msg_id)>` → native `INSERT ... ON CONFLICT (id) DO NOTHING`), lưu `code`, `conversation_id`, `message_id`, `account_id`, `created_at`.
     - `AttributionWonOrder` (`attribution_won_orders`): bằng chứng đơn WON gắn mã (`id` deterministic `aw_<sha256(code|order_key)>` với `order_key = order:<normalized_order_code>` nếu có `order_code`, fallback `conv:<conversation_id>` → native `INSERT ... ON CONFLICT (id) DO NOTHING`), giúp repeated WON và 2 conversation cùng `order_code` không bao giờ đếm thành 2 đơn; khi đổi outcome từ `WON` sang `LOST`/`QUALIFIED`, dọn đúng bằng chứng thuộc conversation đó nếu không còn conversation `WON` nào khác cùng `order_code`.
  2. **Module Attribution** (`bridge/app/autosale/attribution.py`):
     - Khớp mã active theo **token đầy đủ** (word/non-alnum boundary, không match substring như `SV-T11` trong `ASV-T119`), kiểm tra đúng scope `account_id` và `group_id` (nếu `conv.source_tag` đã xác minh `src:group:<gid>`).
     - Không read-modify-write counter dễ race: `mentions_count` và `won_orders_count` được đồng bộ chính xác từ `COUNT(*)` trên bảng bằng chứng (`attribution_mentions` / `attribution_won_orders`).
     - Không ghi đè `conv.source_tag` đã xác minh (đặc biệt bởi mã trái scope).
  3. **Nối vào inbound & outcome thực tế** (`bridge/app/core/sync.py`, `bridge/app/core/kpi.py`, `bridge/app/autosale/market_radar.py`):
     - `handle_chatwoot_message_webhook` (nhánh `incoming` CUSTOMER thật) và `observe_personal_messenger_event` (nhánh `is_outgoing_on_dom=False` CUSTOMER thật): gọi `record_customer_attribution_mentions(..., commit=False)` trong cùng transaction; bỏ qua hoàn toàn outgoing/echo/private/duplicate.
     - `tag_conversation_sales_outcome` (`kpi.py`): gọi `sync_conversation_won_attribution(...)` trong cùng transaction khi outcome là `WON`, `LOST`, hoặc `QUALIFIED`.
     - `compute_market_demand_report` (`market_radar.py`): trả thêm phần tóm tắt `attribution_summary` (số đơn WON có mã, số đơn WON chưa gán mã, `coverage_scope="attributed_code_mentions_only"`, `counters_window="lifetime"`, `window_days`, không tuyên bố bao phủ 100% hay ROI tiền) cùng `mentions_count`/`won_orders_count` tính từ bằng chứng thật.
  4. **Tests & Checks**:
     - Regression tests offline toàn entrypoints inbound (Chatwoot + Messenger observer) & outcome (`tag_conversation_sales_outcome`), duplicate event, outgoing echo, token boundary, inactive/wrong scope, repeated WON, WON→LOST/QUALIFIED, hai conversation cùng `order_code`, giữ `source_tag` gốc.
     - Chạy `ruff`, `mypy`, `node --check`, `pytest`; ghi `READY_FOR_REVIEW R3C2` và dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R3C2

- **Thời gian hoàn tất:** 2026-11-23 06:55:40 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R3C2` — đã dừng sửa source, chờ Codex review & nghiệm thu (chưa nhận R3C3/R4).

### File thay đổi trong R3C2

1. `bridge/app/core/models.py`
   - Thêm 2 bảng phụ không chạm baseline migrations `0001`/`0002`:
     - `AttributionMention` (`attribution_mentions`): bằng chứng idempotent theo message inbound thật (`id = am_<sha256(code|channel_type|account_id|external_msg_id)>`).
     - `AttributionWonOrder` (`attribution_won_orders`): bằng chứng idempotent đơn WON theo `order_key` (`order:<ORDER_CODE>` khi có `order_code`, fallback `conv:<conversation_id>`).
2. `bridge/app/autosale/attribution.py` (mới)
   - `_matches_full_token`: khớp token đầy đủ không phân biệt hoa thường với boundary `(?<![A-Za-z0-9_-])...(?![A-Za-z0-9_-])` (không match substring).
   - `_is_code_in_scope`: kiểm `is_active=True`, đúng `account_id` scope nếu có, và đúng `group_id` scope nếu `conv.source_tag` đã xác minh `src:group:<gid>`.
   - `record_customer_attribution_mentions`: ghi bằng chứng bằng native `INSERT ... ON CONFLICT (id) DO NOTHING`, cập nhật `mentions_count` trực tiếp bằng `COUNT(*)` từ bảng bằng chứng (không read-modify-write race), và tuyệt đối không ghi đè `conv.source_tag` đã xác minh.
   - `sync_conversation_won_attribution`: ghi/gỡ bằng chứng WON idempotent (repeated WON và 2 conversation chung `order_code` chỉ đếm 1 đơn; đổi `WON -> LOST/QUALIFIED` chỉ gỡ khi không còn conversation WON nào khác cùng `order_code`; nâng từ fallback `conv:` lên `order:` không đếm lặp), cập nhật `won_orders_count` từ `COUNT(*)`.
3. `bridge/app/core/sync.py`
   - Nối `record_customer_attribution_mentions(..., commit=False)` vào cả `handle_chatwoot_message_webhook` (nhánh `incoming` CUSTOMER thật) và `observe_personal_messenger_event` (nhánh `is_outgoing_on_dom=False` CUSTOMER thật) trong cùng transaction nguyên tử; bỏ qua hoàn toàn outgoing/echo/private/duplicate.
4. `bridge/app/core/kpi.py`
   - Nối `sync_conversation_won_attribution(..., commit=False)` vào `tag_conversation_sales_outcome` trong cùng transaction trước `session.commit()`.
5. `bridge/app/autosale/market_radar.py`
   - Bổ sung `attribution_summary` (hiển thị rõ `won_conversations_in_window`, `attributed_won_in_window`, `unattributed_won_in_window`, `code_counters_window="lifetime"`, `coverage_scope="code_mention_evidence_only"`, `has_monetary_roi=False`, và `coverage_note` trung thực không tuyên bố 100% hay ROI tiền) cùng `mentions_count`/`won_orders_count` lấy trực tiếp từ bảng bằng chứng.
6. `bridge/tests/test_r3c2_attribution_evidence.py` (mới)
   - 3 bộ regression offline bao phủ toàn entrypoints inbound (Chatwoot + Messenger observer) và outcome (`tag_conversation_sales_outcome`), duplicate webhook, outgoing/AI echo/private note, token boundaries (chặn substring), inactive & wrong account/group scope, bảo toàn `source_tag`, repeated WON, 2 conversation cùng `order_code`, `WON -> LOST/QUALIFIED`, nâng từ fallback sang `order_code`, và báo cáo Market Radar trung thực.

### Checks thực chạy (từ `bridge/`, 100% offline)

- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
- `uv run mypy app`: **PASS** (`Success: no issues found in 44 source files`, exit 0)
- `node --check app/web/static/app.js`: **PASS** (exit 0)
- `uv run pytest -q`: **PASS** (`273 passed, 5 skipped, 1 warning in 67.41s`, exit 0)

### Giới hạn & lưu ý

- 5 bài test PostgreSQL (`skipped`) chưa chạy (chỉ kiểm chứng trên SQLite offline theo `conftest.py`); cảnh báo `StarletteDeprecationWarning` là cảnh báo sẵn có từ mốc nền `c78cfaa`.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không live sends, không bật worker/`FULL_AUTO`, không commit/push; chưa chạm phạm vi R3C3 (automation) hay R4 (UI).


### RECEIVED Review R3C2

- **Thời gian nhận:** 2026-11-23 06:57:10 +07:00
- **Phạm vi sửa R3C2 (lần 2):**
  1. Serialize cập nhật `AttributionCode` counters bằng row lock theo thứ tự `sorted(codes)` (`SELECT ... FROM attribution_codes WHERE code IN (...) ORDER BY code FOR UPDATE` + no-op write lock trên SQLite) TRƯỚC khi `COUNT(*)` và `UPDATE` để chống race PG 2-session `COUNT -> UPDATE`.
  2. Thống kê `attribution_summary` và `group_roi.won_orders` đếm theo **unique order** (`order:<ORDER_CODE>` fallback `conv:<id>`), không đếm 2 conversation cùng `order_code` thành 2 đơn; phân biệt rõ `code_order_associations` (multi-code) với `unique_attributed_won_orders`; fallback khi có bảng bằng chứng nhưng code chưa có bằng chứng phải là `0` (không đọc stored counter cũ).
  3. Thêm regression offline + chạy thử PG test opt-in trên DB test `citilap_test_codex_review` (`127.0.0.1:55439`) mà không sửa `.env`.


### Cập nhật sau Review R3C2 — READY_FOR_REVIEW R3C2 (lần 2)

- **Thời gian cập nhật:** 2026-11-23 07:01:05 +07:00
- **Đã sửa toàn bộ các điểm review R3C2:**
  - `bridge/app/autosale/attribution.py`:
    - Thêm `_lock_codes_for_update(session, codes)` thực thi `SELECT ... FROM attribution_codes WHERE code IN (...) ORDER BY code FOR UPDATE` trước khi ghi bằng chứng và chạy `COUNT(*) -> UPDATE` trong cả `record_customer_attribution_mentions` và `sync_conversation_won_attribution` (chống lost update dưới PostgreSQL `READ COMMITTED`, tránh deadlock đa mã).
    - Tách `_release_or_reassign_won_row` dùng chung cho cả nhánh đổi `WON/ORDER1 -> WON/ORDER2` và nhánh đổi `WON -> LOST/QUALIFIED`, bảo toàn/reassign bằng chứng `ORDER1` sang conversation khác còn `WON` cùng `ORDER1`.
  - `bridge/app/autosale/market_radar.py`:
    - Deduplicate `group_roi.won_orders` và `attribution_summary` theo unique order (`order:<ORDER_CODE>` fallback `conv:<id>`), tách rõ `won_conversations_in_window` vs `unique_won_orders_in_window`, `lifetime_code_won_associations` vs `lifetime_unique_attributed_won_orders`.
    - Khi có bảng bằng chứng nhưng code chưa có bằng chứng, trả `0` (không fallback về stored legacy counter).
  - `bridge/tests/test_r3c2_attribution_evidence.py`:
    - Thêm `test_unique_order_summary_multi_code_associations_group_dedup_and_zero_legacy_fallback` (gồm cả case owner đổi `WON/SAME-ORDER -> WON/ORDER-2`) và `test_postgres_concurrent_attribution_mentions_no_lost_update` (opt-in PG 2-connection concurrent mention).
- **Checks thực chạy (từ `bridge/`, không sửa `.env`):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 44 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q` (offline): **PASS** (`274 passed, 6 skipped, 1 warning in 67.60s`, exit 0)
  - `CITILAP_RUN_POSTGRES_TESTS=1` trên `127.0.0.1:55439/citilap_test_codex_review` (`tests/test_r3c2_attribution_evidence.py -k postgres`): **PASS** (`1 passed, 4 deselected in 0.94s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R3C2` — dừng sửa source chờ Codex nghiệm thu R3C2 (chưa nhận R3C3/R3C4/R4).


### Cập nhật sau Review R3C2 lần 2 — READY_FOR_REVIEW R3C2 (lần 3)

- **Thời gian cập nhật:** 2026-11-23 07:04:05 +07:00
- **Đã sửa deadlock PostgreSQL (`Conversation -> AttributionCode`), SQLite write serialization, và PG test guard:**
  - `bridge/app/core/kpi.py`: trong `tag_conversation_sales_outcome`, khóa `Conversation` (`SELECT ... FOR UPDATE`, `populate_existing=True`), cập nhật `lead_outcome`/`order_code` và `session.flush()` **trước** khi gọi `sync_conversation_won_attribution` (thống nhất thứ tự lock `Conversation -> AttributionCode` với `sync.py` inbound, `session.commit()` xong trước khi gọi `chatwoot_client.add_conversation_labels`).
  - `bridge/app/autosale/attribution.py`: trong `_lock_codes_for_update`, bổ sung native no-op `UPDATE attribution_codes SET code = code WHERE code IN (...)` trên SQLite để lấy write lock trước khi đọc owner/count.
  - `bridge/tests/test_r3c2_attribution_evidence.py`: chuẩn hóa `_get_verified_pg_test_url()` bằng `sqlalchemy.engine.make_url` (`drivername.startswith("postgresql")` và `database.startswith("citilap_test_")`), assert `not t1.is_alive() and not t2.is_alive()`, và thêm `test_postgres_inbound_vs_outcome_same_conversation_no_deadlock`.
- **Checks thực chạy (từ `bridge/`, không sửa `.env`):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 44 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q` (offline): **PASS** (`274 passed, 7 skipped, 1 warning in 68.07s`, exit 0)
  - `CITILAP_RUN_POSTGRES_TESTS=1` trên `127.0.0.1:55439/citilap_test_codex_review` (`tests/test_r3c2_attribution_evidence.py -k postgres`): **PASS** (`2 passed, 4 deselected in 1.54s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R3C2` — dừng sửa source chờ Codex nghiệm thu R3C2 (chưa nhận R3C3/R3C4/R4).


### Cập nhật sau Review R3C2 bổ sung — READY_FOR_REVIEW R3C2 (lần 4)

- **Thời gian cập nhật:** 2026-11-23 07:06:10 +07:00
- **Đã sửa deadlock FK `FOR KEY SHARE` khi 2 conversation cùng `WON/ORDER` đồng thời đảo `LOST`:**
  - `bridge/app/core/kpi.py`: đổi khóa `Conversation` trong `tag_conversation_sales_outcome` sang `with_for_update(read=False, key_share=True)` (`FOR NO KEY UPDATE` — tương thích FK `FOR KEY SHARE` khi reassign `AttributionWonOrder.conversation_id`, giữ nguyên thứ tự `Conversation -> AttributionCode` và `session.flush()` trước helper).
  - `bridge/tests/test_r3c2_attribution_evidence.py`: thêm `test_concurrent_two_conversations_same_order_reversal_sqlite` và `test_postgres_concurrent_two_conversations_same_order_reversal_no_deadlock` (cả 2 conversation cùng `WON/ORDER` đồng thời chuyển `LOST` → không deadlock, evidence cuối = 0, `won_orders_count = 0`).
- **Checks thực chạy (từ `bridge/`, không sửa `.env`):**
  - `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit 0)
  - `uv run mypy app`: **PASS** (`Success: no issues found in 44 source files`, exit 0)
  - `node --check app/web/static/app.js`: **PASS** (exit 0)
  - `uv run pytest -q` (offline): **PASS** (`275 passed, 8 skipped, 1 warning in 68.22s`, exit 0)
  - `CITILAP_RUN_POSTGRES_TESTS=1` trên `127.0.0.1:55439/citilap_test_codex_review` (`tests/test_r3c2_attribution_evidence.py -k postgres`): **PASS** (`3 passed, 5 deselected in 2.17s`, exit 0)
- **Trạng thái:** `READY_FOR_REVIEW R3C2` — dừng sửa source chờ Codex nghiệm thu R3C2 (chưa nhận R3C3/R3C4/R4).


---

## RECEIVED R3C3

- **Thời gian nhận:** 2026-11-23 07:08:36 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R3C2 đã nghiệm thu: 283 passed, 0 skipped có PG; Ruff/Mypy44/JS/diff PASS)
- **Phạm vi R3C3 (P1 — chỉ Automation opt-in mặc định OFF; chưa R3C4 KB context hay UI R4):**
  1. **Opt-in config mặc định OFF + bounds** (`bridge/app/config.py`):
     - `auto_followup_scheduler_enabled: bool = False`, `auto_followup_interval_seconds: int = 300` (bounded e.g. `[60, 86400]`).
     - `auto_director_scheduler_enabled: bool = False`, `auto_director_interval_seconds: int = 1800` (bounded e.g. `[300, 86400]`).
     - Không sửa `.env`, không bật live worker, không tự nâng `SEMI_AUTO -> FULL_AUTO`.
  2. **Bảng trạng thái & claim nguyên tử `AutomationJobState`** (`bridge/app/core/models.py`, không sửa baseline migrations `0001`/`0002`):
     - `automation_job_states(job_name PK, status, run_token, last_started_at, last_finished_at, next_due_at, last_error, updated_at)`.
     - Trạng thái: `IDLE` | `RUNNING` | `FAILED` | `UNCERTAIN`.
     - Claim nguyên tử ở DB (native `INSERT ... ON CONFLICT DO NOTHING` bootstrap + conditional `UPDATE ... WHERE job_name=? AND status IN ('IDLE', 'FAILED') AND (next_due_at IS NULL OR next_due_at <= now)` + `commit()` **trước** khi gọi executor).
     - Không giữ DB transaction/row lock qua network/LLM; chống concurrent ticks và restart chạy lại ngay.
     - `RUNNING` / `UNCERTAIN` **không** tự replay hoặc tự giải phóng; exception sau claim lưu `UNCERTAIN` + `last_error` để owner đối soát rõ.
  3. **Nối vào `BackgroundWorkerManager` hiện có** (`bridge/app/core/worker.py`):
     - Kiểm tra `STOP_ALL` trước claim và tại execution; giữ nguyên `Account`/`mode`/`handoff`/`catalog`/`autonomy` và đường dispatch chuẩn.
     - Thêm `run_automation_tick(now=None)` vào `BackgroundWorkerManager` (và gọi từ `_loop` khi worker chạy, dùng executor thật `process_due_followups` & `AISalesDirector.run_autonomous_cycle` với khả năng inject fake executor thuần trong test).
  4. **Status API/UI & thao tác đối soát rõ** (`bridge/app/api/routes_autosale.py`, `bridge/app/web/templates/ai_hub.html`):
     - `GET /api/autosale/automation/status` (yêu cầu auth): trả enabled, interval, status, `last_started_at`, `last_finished_at`, `next_due_at`, `last_error` cho cả 2 job.
     - `POST /api/autosale/automation/{job_name}/reconcile` (yêu cầu auth + CSRF): thao tác đối soát rõ của owner để đưa job `RUNNING`/`UNCERTAIN`/`FAILED` về `IDLE` (đặt `next_due_at` theo interval hoặc `now`), không tự replay.
     - Hiển thị trạng thái opt-in/mặc định thủ công + lỗi/nút đối soát trên `/ai-hub?tab=director`.
  5. **Tests & Checks**:
     - Regression offline với `BackgroundWorkerManager` thực + fake pure executors trên SQLite tạm (và PG opt-in nếu hợp lý): opt-in OFF không gọi gì, chưa due không gọi, due gọi đúng 1 lần, Session khác thấy `RUNNING` đã commit, 2 Session/ticks concurrent chỉ 1 claim, Session/manager mới (restart) không lặp, `STOP_ALL` chặn, exception/crash sau claim thành `UNCERTAIN` và không tự replay cho tới khi owner reconcile, auth/CSRF bảo vệ endpoints.
     - Chạy `ruff`, `mypy`, `node --check`, `pytest`; ghi `READY_FOR_REVIEW R3C3` và dừng sửa source chờ Codex review.

---

## READY_FOR_REVIEW R3C3 — 2026-11-23T07:18:35+07:00

### Scope Completed (R3C3 + Review giữa R3C3)
1. **Opt-in Automation Config (`bridge/app/config.py`):**
   - Added `auto_followup_scheduler_enabled` (default `False`), `auto_followup_interval_seconds` (default `300`, bounds `60..86400`), `auto_director_scheduler_enabled` (default `False`), `auto_director_interval_seconds` (default `1800`, bounds `300..86400`).
2. **DB-Persisted Job Claim & State (`bridge/app/core/models.py`, `bridge/app/core/worker.py`):**
   - Added auxiliary table `automation_job_states` (`AutomationJobState`) — baseline migrations `0001`/`0002` untouched.
   - Wired `BackgroundWorkerManager.run_automation_tick(...)` into `BackgroundWorkerManager.run_single_cycle(...)` and exposed opt-in status in `BackgroundWorkerManager.status()`.
   - **Phase 1 (Atomic Claim):** Upserts row (`ON CONFLICT DO NOTHING`) and atomically claims `status IN ('IDLE','FAILED') AND (next_due_at IS NULL OR next_due_at <= claim_ts)` -> `status='RUNNING'`, `run_token=<uuid>`, `last_started_at=claim_ts`, `next_due_at=None`, committed BEFORE any executor runs. `RUNNING` and `UNCERTAIN` never auto-replay across ticks or restarts.
   - **Phase 2 (Clean Execution Boundary):** `STOP_ALL` pre-check runs in its own short-lived Session so `exec_session.in_transaction()` is `False` on executor entry; no DB lock/transaction is held across executor/network/LLM.
   - **Real Director Read-Tx Release (`bridge/app/autosale/ai_director.py`):** `run_autonomous_cycle` releases its read-only snapshot transaction (`db.rollback()` only when caller had no prior tx and no pending writes) BEFORE `_plan_with_9router_llm(...)`; `approve_and_execute_decision` also releases its read transaction before `execute_tool(...)`; per-decision `EXECUTING` audit still commits BEFORE side effects.
   - **Strict Uncertainty Classification (`_classify_automation_result`):** Returned `uncertain=True`, `TOOL_EXECUTION_ERROR:*`, Director `PARTIAL_FAILURE` / any decision `UNCERTAIN` or `EXECUTING`, followup `error_count > 0` / partial progress failure, malformed/non-dict/missing-bool-`ok` output, or raised exception all finalize to `UNCERTAIN` with `next_due_at=None` (never auto-reclaimed as `FAILED` and never silently `IDLE`).
   - **Completion-Based Cadence:** `next_due_at` is computed from completion time (`done_ts + interval_s`) rather than claim time, preventing immediate re-ticks after slow runs.
3. **Fenced Owner Reconciliation & Status API/UI (`bridge/app/core/worker.py`, `bridge/app/api/routes_autosale.py`, `bridge/app/web/templates/ai_hub.html`):**
   - Added `GET /api/autosale/automation/status` (admin auth) and `POST /api/autosale/automation/{job_name}/reconcile` (admin auth + CSRF).
   - `reconcile_automation_job` requires `owner_acknowledged=True`, `expected_run_token` fence matching persisted `run_token`, and blocks reconciliation while the job is enabled AND `STOP_ALL` is NOT active. Logs previous `status`, `run_token`, `last_error`, timestamps into `AuditLog` before resetting to `IDLE` with future `next_due_at`.
   - `/ai-hub?tab=director` displays mode, interval, status, `run_token`, `last_started_at`, `last_finished_at`, `next_due_at`, `last_error`, and an explicit acknowledgement reconciliation form explaining it only opens the next schedule window and does NOT blindly retry `UNCERTAIN` sends.
4. **Offline Regression Tests (`bridge/tests/test_r3c3_automation_opt_in.py`):**
   - 14 tests covering default OFF, committed `RUNNING` claim visible from independent Session + `in_transaction() == False`, restart/not-due no-replay, completion-based `next_due_at` for slow jobs, 7 parametrized returned-uncertainty / Director `PARTIAL_FAILURE` / `UNCERTAIN` / `EXECUTING` / followup error / malformed output shapes, real `BackgroundWorkerManager -> AISalesDirector.run_autonomous_cycle` with fake planner & notifier verifying tx & committed audit boundaries, concurrent 2-thread ticks + `STOP_ALL`, crash & stuck `RUNNING` no-replay + all reconcile fences & `AuditLog`, and API auth/CSRF/ack/token checks.

### Changed Files
- `bridge/app/config.py`
- `bridge/app/core/models.py`
- `bridge/app/core/worker.py`
- `bridge/app/autosale/ai_director.py`
- `bridge/app/api/routes_autosale.py`
- `bridge/app/web/templates/ai_hub.html`
- `bridge/tests/test_r3c3_automation_opt_in.py`
- `docs/21-antigravity-progress.md`

### Verification Results (from `bridge/`)
- `uv run ruff check app tests`: **PASS** (`All checks passed!`, exit `0`)
- `uv run mypy app`: **PASS** (`Success: no issues found in 44 source files`, exit `0`)
- `node --check app/web/static/app.js`: **PASS** (exit `0`)
- `uv run pytest -q tests/test_r3c3_automation_opt_in.py`: **14 passed, 1 warning in 5.23s**
- `uv run pytest -q`: **289 passed, 8 skipped, 1 warning in 74.38s** (8 skipped = opt-in PostgreSQL tests; 1 existing Starlette/httpx deprecation warning)

### Limits & Notes
- 100% offline SQLite verification; no live background worker started, `.env` untouched, no live external sends, baseline migrations `0001`/`0002` untouched.
- Stopping source edits now and awaiting Codex review/acceptance before starting R3C4.

---

## COMPLETED R3C3 (final review fixes) + R3C4 + R4 + R5 — 2026-11-23T10:21:00+07:00

### 1. R3C3 Final Review Fixes
- `bridge/app/autosale/ai_director.py`: Re-check `is_stop_all_enabled(db)` at the execution boundary of side-effect/outbound tools (`send_owner_briefing`, `optimize_group_roi`, `fan_out_multi_sale_post`) after planner HTTP while releasing read-only tx before HTTP; analytical read-only tools remain allowed; `audit_result="BLOCKED_STOP_ALL"` classified by worker as `FAILED` / `STOP_ALL_ACTIVE`.
- `bridge/app/core/worker.py` & `bridge/app/web/templates/ai_hub.html`: Tightened `reconcile_automation_job` safety fence from `if enabled and not stop_all:` to `if enabled or not stop_all:` (requires job opt-in OFF **AND** `STOP_ALL` ON, plus `expected_run_token` and `owner_acknowledged=True`).
- `bridge/tests/test_r3c3_automation_opt_in.py`: Added deterministic test for `STOP_ALL` toggled during planner HTTP + full 2×2 `(enabled, STOP_ALL)` reconcile matrix.

### 2. R3C4 — Approved KB Context Wired into AI Selector
- `bridge/app/autosale/semantic_memory.py`: Added `persona_id`, `record_usage=False` (pure read-only, never commits open tx), `has_table` legacy safety, and read-boundary re-sanitization (`redact_pii` + `strip_historical_prices`).
- `bridge/app/ai/client.py`: Local-imported `retrieve_similar_kb_examples(..., top_k=3, record_usage=False)` in `execute_stateless_workflow`, passed `kb_style_examples_json` into `build_workflow_request`, added explicit prompt rule forbidding KB as price/spec/stock source.
- `bridge/tests/test_r3c4_kb_context_selector.py`: Verified <=3 approved `persona_id`/`ALL` examples, PII/price stripping at read boundary, no commit on open tx, Truth Guardrail unchanged, and Dify/offline/legacy compatibility.

### 3. R4 — UI Contract, Honest Status Labels, Loading States & Accessibility
- `bridge/app/api/routes_autosale.py`: Fixed `POST /api/ai-director/run` HTML redirect flashes to reflect `PLANNER_REJECTED` (`danger`), `PARTIAL_FAILURE` (`warn`), `BLOCKED_STOP_ALL` (`warn`), and `SUCCEEDED` (`ok`).
- `bridge/app/web/templates/ai_hub.html` & `bridge/app/web/static/app.js`: Added Vietnamese status labels for decisions/followups/automation jobs, `CATALOG_STALE` banner on Radar, honest labels for Trade-in (manual valuation), KB (Sparse Token Cosine), and Group Conversion/Attribution, `aria-live="polite"` live regions, Spec-Card `onerror` feedback, loading/disable-on-submit for POST & Copilot forms, HTTP+domain error parsing in Copilot `fetch`, and Copy-Draft-Only buttons (never auto-send).
- `bridge/tests/test_r4_ui_contract_and_errors.py`: Regression tests for cycle flash kinds, accessibility attributes, copy-draft buttons, and honest UI copy.

### 4. R5 — Honest Verification Matrix & Final Checks
- Updated `docs/19-auto-sale-tech-proposals-and-ideas.md` with honest status header and full 8-feature + AI Director verification matrix (verified offline vs unverified live vs limits).


---

## RECEIVED R7

- **Thời gian nhận:** 2026-11-24 01:26:00 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (theo `docs/22-antigravity-active-task.md`)
- **Kiểm tra hiện trạng trước sửa:**
  - `bridge/app/web/templates/inbox.html` đã có sẵn khối `#copilot-root` (từ R6), nhưng chưa hiển thị rõ trạng thái kho cũ (`CATALOG_STALE`) hoặc kho rỗng (`0` SKU `CON_HANG`) và chưa disable/chặn trạng thái copy/submit phù hợp khi kho rỗng/cũ; ngoài ra cần kiểm tra đủ tham số form trade-in/installment và trạng thái copy-only.
  - `bridge/app/web/static/app.js`:
    - `copyDraftToClipboard` hiện vẫn `showToast("Đã sao chép bản nháp...")` kể cả khi `navigator.clipboard` không tồn tại (`if (navigator.clipboard && ...) { await ... } showToast(...)`), và nút `[data-copy-target]` cho phép copy cả placeholder/loading/error text từ `<pre>`.
    - Modal hội thoại (`#conv-messages-dialog`) hiện chưa có `AbortController` hoặc generation guard: response chậm của khách A có thể ghi đè tiêu đề/meta/tin nhắn của khách B, `action` form gửi được set ngay trước khi load xong (không khóa nút gửi khi đang tải/lỗi), và cần bảo vệ không đổi người nhận / không xóa nháp đang nhập do response trễ.
- **Phạm vi R7 (chỉ R7, không nhận R8):**
  1. Hoàn thiện Sale Copilot trong `/inbox` (`routes_ui.py`, `inbox.html`, và đồng bộ `ai_hub.html` nếu dùng chung `app.js` copy state) với trạng thái kho cũ (`CATALOG_STALE`) / kho rỗng (`CON_HANG` = 0) rõ ràng từ `CatalogAdapter`, chọn SKU từ `CatalogAdapter`, nháp chỉ copy không tự gửi, giữ tính toán giá/spec đúng `CatalogAdapter` và trade-in định giá thủ công.
  2. Sửa `copyDraftToClipboard` và `[data-copy-target]` / `wireCopilot` trong `bridge/app/web/static/app.js`: chỉ báo thành công sau `navigator.clipboard.writeText` thành công; thiếu API hoặc bị từ chối hướng dẫn copy thủ công; không sao chép placeholder/loading/error thành bản tư vấn (chỉ copy kết quả thành công, đồng thời giữ `wireCopilot` chống race nếu gửi lại).
  3. Sửa modal hội thoại `#conv-messages-dialog` trong `inbox.html` & `app.js`: dùng `AbortController` + generation counter tối thiểu để response chậm của khách A không ghi đè khách B, không đổi người nhận hay xóa nháp người dùng đang nhập; hiển thị lỗi HTTP/JSON rõ ràng; nút gửi chỉ sẵn sàng khi đúng hội thoại đã tải thành công.
  4. Bổ sung kiểm tra offline: test UI/API offline (pytest) và check JS ngắn chạy bằng Node stdlib tập trung race modal, clipboard unavailable/rejected, không copy error/loading/placeholder.
  5. Chạy `uv run pytest -q`, `uv run ruff check app tests`, `uv run mypy app`, `node --check app/web/static/app.js` và check JS mới; ghi `READY_FOR_REVIEW R7` rồi dừng sửa source chờ Codex review.


---

## READY_FOR_REVIEW R7

- **Thời gian hoàn tất:** 2026-11-24 01:39:30 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R7` — đã dừng sửa source, chờ Codex review & chạy toàn suite (chưa nhận R8 hay task migration sau R7).

### File thay đổi / bổ sung trong R7

1. `bridge/app/api/routes_ui.py`
   - Route `GET /inbox` truyền đầy đủ `sellable_items`, `catalog_stale`, và `catalog_error` từ `CatalogAdapter` vào `inbox.html`.
2. `bridge/app/web/templates/inbox.html`
   - Tái sử dụng khối Sale Copilot drawer & `#copilot-root` có sẵn trong `/inbox` (không dựng lại/không thêm framework).
   - Thêm `#inbox-copilot-catalog-status` phân biệt rõ 3 trạng thái từ `CatalogAdapter`: kho tươi (liệt kê đúng SKU `CON_HANG`, loại `DAT_COC`/`HET_HANG`), kho rỗng (`CON_HANG = 0`), và kho cũ/lỗi tải (`CATALOG_STALE`).
   - Tự khóa select/submit của `/compare` và `/installment` khi kho cũ hoặc rỗng; vẫn cho tiếp nhận `/tradein` định giá thủ công (không `target_sku`) và không tự bịa giá thu.
   - Đặt `data-draft-state="idle"` trên các `<pre>` đầu ra và `disabled` mặc định trên nút `[data-copy-target]` (nhãn rõ "Không tự gửi").
   - Đặt `#conv-modal-submit-btn` mặc định `disabled`, `action=""`, và `aria-live="polite"` trên `#conv-modal-messages`.
3. `bridge/app/web/templates/ai_hub.html`
   - Đồng bộ `data-draft-state="idle"` và `disabled` mặc định trên 3 nút `[data-copy-target]` của tab Copilot để nhất quán với logic copy dùng chung trong `app.js`.
4. `bridge/app/web/static/app.js`
   - `copyDraftToClipboard`: kiểm tra `navigator.clipboard` và `typeof navigator.clipboard.writeText === "function"`, chỉ báo toast thành công sau khi `await writeText(clean)` resolve thành công; khi thiếu API hoặc bị từ chối trả `false` và hướng dẫn sao chép thủ công (`Ctrl+C`), không báo thành công giả.
   - `syncCopyButtonsForTarget`, `[data-copy-target]`, `wireCopilot`: quản lý `data-draft-state` (`idle` / `loading` / `ready` / `error`), lưu `data-draft-text` chỉ khi phản hồi thành công, giữ `copilotReqGen` chống race khi gửi lại; nút copy bị vô hiệu hóa và từ chối copy mọi trạng thái placeholder/loading/error.
   - Modal hội thoại `#conv-messages-dialog`: bổ sung `AbortController` + bộ đếm `convRequestGen` + `activeConvId`/`lastOpenedConvId` + `setConvReplyReady(convId)` — chuyển nhanh A → B hủy request A và bỏ qua mọi response trễ của A (không ghi đè tiêu đề/meta/tin nhắn B, không đổi `action` người nhận, không xóa nháp Sale đang gõ cho B); đóng modal cũng abort request đang chạy và khóa nút gửi; lỗi HTTP/JSON hiển thị rõ và giữ nút gửi bị khóa + chặn submit.
5. `bridge/tests/test_r7_inbox_copilot_and_modal.py` (mới)
   - 3 ca regression offline: kiểm tra `/inbox` Copilot ở cả 3 trạng thái kho tươi / rỗng (`CON_HANG = 0`) / cũ (`CATALOG_STALE`) kèm API `/compare`, `/installment`, `/tradein` (định giá thủ công, từ chối `DAT_COC` và `CATALOG_STALE`); kiểm tra `GET /api/chat/{conv_id}/messages` (200 & 404); và chạy `node tests/check_r7_inbox_js.mjs`.
6. `bridge/tests/check_r7_inbox_js.mjs` (mới)
   - Script kiểm hành vi JS chạy thuần bằng Node stdlib (`vm`, `assert`): không copy placeholder/loading/HTTP error/domain error, xử lý `navigator.clipboard` thiếu/reject/pending, không tự gọi `/human-reply`, race modal A chậm vs B nhanh bảo toàn người nhận & nháp B, lỗi HTTP 500, lỗi JSON không hợp lệ, và đóng dialog trước khi response về.

### Phân biệt kết quả kiểm thử

- **Checks đã chạy độc lập bởi Codex (ghi nhận từ phiên điều phối R7):**
  - `tests/test_r7_inbox_copilot_and_modal.py`: **3 passed** (`PASS`).
  - `node tests/check_r7_inbox_js.mjs`: **PASS**.
  - `uv run ruff check app tests`: **PASS**.
  - `uv run mypy app`: **PASS** (47 source files).
  - Chrome QA 9 trang (DB tạm, chặn HTTP ra ngoài): **HTTP 200**, `page_errors=[]`.
- **Checks tự chạy bởi Antigravity ở lượt bàn giao này:**
  - **Không chạy lại lệnh terminal** theo chỉ dẫn (tránh lặp/treo terminal); đã rà soát trực tiếp source và tests R7 (`routes_ui.py`, `inbox.html`, `ai_hub.html`, `app.js`, `test_r7_inbox_copilot_and_modal.py`, `check_r7_inbox_js.mjs`) xác nhận hoàn tất đúng phạm vi.
  - **Full `uv run pytest -q`:** chưa chạy ở phía Antigravity — bàn giao để Codex chạy toàn suite kiểm chứng độc lập.

### Giới hạn & lưu ý

- Toàn bộ kiểm chứng hiện tại là offline trên SQLite tạm (chặn HTTP ra ngoài); chưa kiểm chứng live Facebook / Chatwoot / Google Sheets / 9Router và chưa chạy opt-in PostgreSQL trong lượt R7 này.
- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`; không cài dependency mới, không bật worker, không gửi tin nhắn thật, không commit/push; không nhận R8 hoặc task migration ngoài phạm vi R7.


---

## RECEIVED R8

- **Thời gian nhận:** 2026-11-24 01:44:30 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R7 đã nghiệm thu: 321 passed, 0 skipped có PostgreSQL test riêng; Ruff/Mypy47/JS/Node check PASS)
- **Phạm vi R8 (chỉ R8 — không migration/Smart Delay/CRM, không nhận R9, không gọi terminal/run_command):**
  1. `bridge/app/web/templates/inbox.html`: bỏ `<iframe>` Chatwoot tự tải và khung trống 560px (do Chatwoot trả `X-Frame-Options: SAMEORIGIN`); thay bằng liên kết mở Chatwoot ở tab riêng (`target="_blank"`, `rel="noopener noreferrer"`) gọn trên desktop/mobile; giữ nguyên xem tin nhắn Bridge, Sale tiếp quản, gửi người thật, và Sale Copilot.
  2. Trạng thái kết nối Chatwoot trung thực trên `/inbox`: thiếu API token hiển thị rõ "Chưa cấu hình Chatwoot" kèm hướng dẫn cấu hình tại `/settings`; có token chỉ nói "Đã cấu hình" (không suy ra đã kết nối/xác minh); sửa copy/nhãn bản đồ kênh không suy 5 account seed/ID `#101–#105` hoặc `#100` đồng nghĩa đã kết nối thật; không tự gọi network trong `GET /inbox`, giữ nút kiểm tra kết nối thủ công của người dùng.
  3. Bổ sung regression render offline vào `bridge/tests/test_r7_inbox_copilot_and_modal.py` kiểm tra không còn iframe Chatwoot, link mở tab mới có `target="_blank"` + `rel="noopener noreferrer"`, trạng thái chưa cấu hình vs đã cấu hình không tuyên bố đã xác minh, và giữ nguyên Copilot + modal Bridge.
  4. Ghi `READY_FOR_REVIEW R8` vào `docs/21-antigravity-progress.md` (nêu rõ checks NOT RUN phía Antigravity để Codex chạy độc lập), dừng sửa source chờ Codex review.


## READY_FOR_REVIEW R8

- **Thời gian hoàn tất:** 2026-11-24 01:47:00 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R8` — đã dừng sửa source, chờ Codex chạy checks & review (chưa nhận R9 hay task migration/Smart Delay/CRM).

### File thay đổi trong R8

1. `bridge/app/web/templates/inbox.html`
   - **Bỏ iframe Chatwoot & khung trống 560px:** xóa hoàn toàn khối `#embedded-chat-workspace` và `<iframe>` tự tải `chatwoot_base_url` (bị chặn bởi `X-Frame-Options: SAMEORIGIN` từ Chatwoot). Thay nút nhảy xuống iframe bằng liên kết mở tab riêng `#open-chatwoot-link` với `target="_blank"` và `rel="noopener noreferrer"` (fallback sang `/settings` nếu chưa đặt URL).
   - **Trạng thái kết nối Chatwoot trung thực (không gọi network trong `GET /inbox`):**
     - Khi thiếu `CHATWOOT_API_ACCESS_TOKEN`: hiển thị rõ banner & badge `Chưa cấu hình Chatwoot` kèm hướng dẫn cấu hình tại `/settings` và giữ nguyên nút thủ công `POST /api/inbox/test-chatwoot`.
     - Khi có token: chỉ hiển thị `Đã cấu hình` và ghi rõ `chưa xác minh tự động khi tải trang`, không tuyên bố `Đã kết nối` hay đã xác minh.
   - **Sửa nhãn bản đồ kênh tĩnh:** gỡ class `done` / badge `badge-ok` cứng và đổi nhãn `#101–#105` / `#100` / kênh mở rộng thành ánh xạ cục bộ trong Bridge (`ID mẫu #101–#105 (chưa xác minh)`, `ID mẫu #100 (chưa xác minh)`, `ánh xạ đã lưu (chưa xác minh)`), không suy 5 account seed đồng nghĩa 5 inbox thật đã kết nối.
   - **Giữ nguyên tính năng & bảo mật:** giữ nguyên Sale Copilot drawer (`#copilot-root`), danh sách hội thoại, Handoff Sale/AI, trả lời thủ công, modal `#conv-messages-dialog`, auth/cookies/CSRF/CSP/`X-Frame-Options` và cấu hình Chatwoot.
2. `bridge/tests/test_r7_inbox_copilot_and_modal.py`
   - Thêm `test_r8_inbox_no_chatwoot_iframe_external_link_and_honest_status` kiểm tra cả 2 trạng thái chưa cấu hình và đã cấu hình token trên `/inbox`: không còn `<iframe>` hay `#embedded-chat-workspace`, có `#open-chatwoot-link` với `target="_blank"` + `rel="noopener noreferrer"`, trạng thái chưa cấu hình dẫn về `/settings`, trạng thái đã cấu hình chỉ nói `Đã cấu hình` + `chưa xác minh tự động` (không nói `Đã kết nối`, không gọi HTTP ra ngoài), nhãn seed không đánh `step-card done` / `5 Inbox (#101`, và vẫn giữ nguyên `#copilot-root` cùng `#conv-messages-dialog`.

### Trạng thái kiểm thử

- **Checks phía Antigravity:** **NOT RUN** (không gọi công cụ terminal/`run_command` trong lượt R8 theo yêu cầu điều phối để tránh kẹt CLI). Đã đọc đối chiếu trực tiếp `inbox.html` và `test_r7_inbox_copilot_and_modal.py`.
- **Chờ Codex chạy độc lập:** `uv run pytest -q`, `uv run ruff check app tests`, `uv run mypy app`, `node --check app/web/static/app.js`, và `node tests/check_r7_inbox_js.mjs` (và Chrome QA nếu cần).

### Giới hạn & lưu ý

- Không sửa `.env`, secrets, DB vận hành, migrations `0001`/`0002`, auth/cookies/CSP/`X-Frame-Options`/proxy hay cấu hình Chatwoot; không cài dependency mới, không bật worker, không gửi mạng xã hội thật, không commit/push; chưa chạm R9 hay task migration sau R7.


### Cập nhật sau Review R8 — READY_FOR_REVIEW R8 (lần 2 — copy polish)

- **Thời gian cập nhật:** 2026-11-24 01:49:25 +07:00
- **Đã chỉnh duy nhất 1 đoạn copy trong `bridge/app/web/templates/inbox.html`:** thay đoạn mô tả đầu thẻ Chatwoot (bỏ chi tiết `X-Frame-Options: SAMEORIGIN` / `iframe`) thành: *"Mở Chatwoot ở tab riêng để trực chat. CitiLap Bridge giữ lịch sử đã đồng bộ, quyền Sale/AI, trả lời thủ công và Sale Copilot ngay bên dưới."* (URL Chatwoot vẫn hiển thị riêng tại thẻ `Địa chỉ Chatwoot`). Không thay logic, test hay headers.
- **Kiểm thử:**
  - **Codex đã chạy trước copy polish:** 12 passed / 1 skipped (PG opt-in) cho tests R4/R6/R7/R8, Ruff và Node behavior PASS.
  - **Antigravity lượt này:** **NOT RUN** (không gọi terminal theo chỉ dẫn).
- **Trạng thái:** `READY_FOR_REVIEW R8` (lần 2 — copy polish) — dừng sửa source chờ Codex nghiệm thu (không nhận R9).


---

## RECEIVED R9

- **Thời gian nhận:** 2026-11-24 01:51:30 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (R8 đã nghiệm thu: 12 tests liên quan PASS / 1 PG opt-in skipped, Ruff/Node PASS, Chrome layout 1440/390 không overflow và không iframe)
- **Phạm vi R9 (chỉ R9 — formal migration `0004` cho 5 bảng thiếu, không CLI doctor/Smart Delay/CRM logic, không nhận R10, không gọi terminal/run_command):**
  1. Tạo revision `0004_chatbotx_enhancements_tables` sau `0003_autosale_auxiliary_tables` với schema tĩnh hoàn toàn độc lập `Base`/models cho đúng 5 bảng thiếu (`inbound_message_batches`, `automation_circuit_windows`, `conversation_sla_states`, `deal_pipeline_items`, `deal_pipeline_activities`) khớp cột/type/nullability/FK/index/unique của `bridge/app/core/models.py`; không sửa `0001`/`0002`/`0003`.
  2. Upgrade idempotent với DB đã chạy `init_db`/`create_all` trước đó (kiểm tra bảng/index hiện hữu trước khi tạo); fresh `upgrade head` đủ 100% bảng của `Base.metadata`; downgrade chỉ drop đúng 5 bảng của `0004` theo thứ tự ngược FK (`deal_pipeline_activities` trước `deal_pipeline_items`), giữ nguyên baseline/0003 và dữ liệu bảng khác.
  3. Cập nhật assertion version `head` trong test migration hiện có (`bridge/tests/test_migrations.py` và test R6 nếu có) + bổ sung regression offline cho: fresh `0002 -> head` khớp toàn bộ `Base.metadata.tables`, `create_all` rồi `upgrade head` idempotent, `downgrade 0004 -> 0003` giữ baseline/0003 + `re-upgrade head`, kiểm FK/index/unique quan trọng của 5 bảng, và opt-in PostgreSQL schema test.
  4. Ghi `READY_FOR_REVIEW R9` vào `docs/21-antigravity-progress.md` (ghi rõ checks NOT RUN phía Antigravity để Codex chạy độc lập), dừng sửa source và trả báo cáo.

## CODEX — BLOCKED R9: Antigravity credit exhausted

- Thời gian xác nhận: 2026-11-24 01:56:51 +07:00.
- CLI Antigravity kết thúc exit 1: `Your AI credits balance is too low to continue`, `RESOURCE_EXHAUSTED`, HTTP 429.
- Antigravity đã ghi RECEIVED R9 nhưng chưa tạo migration 0004 hay regression R9; chưa có READY_FOR_REVIEW R9. Codex không nghiệm thu R9 và không giao task kế tiếp.
- R7 và R8 đã được Codex nghiệm thu theo docs/22. Giữ source đã kiểm; không thay .env, credentials, DB vận hành, không bật worker hoặc gửi thật.
- Các findings Smart Delay/circuit breaker, CLI diagnostics ghi DB, CRM outcome lifecycle đã tái hiện trên dữ liệu tạm; chi tiết và thứ tự tiếp tục nằm trong docs/22-antigravity-active-task.md. Đây là việc chưa hoàn tất, không phải tính năng đã được nghiệm thu.

## CODEX — kiểm chứng cuối R7/R8, 2026-11-24 02:07 +07:00

- Đã đọc báo cáo R7 và hai báo cáo R8, review source, chạy regression và browser QA trước khi giao R9.
- Full suite sau R8 phát hiện duy nhất assertion tiêu đề cũ trong `test_ui_and_playwright_login.py`; Codex cập nhật đúng tiêu đề mới, giữ nguyên auth/session/CSRF/CRUD assertions. Regression liên quan: 5 passed.
- Chạy lại toàn suite với PostgreSQL test riêng: **322 passed, 0 skipped, 1 warning in 234.32s**.
- Ruff PASS, Mypy PASS (47 files), JS syntax PASS, Node R7 behavior PASS, diff --check PASS. Browser QA 9 trang HTTP 200, không pageerror; Inbox 1440/390 không tràn ngang, không iframe.
- Chấp nhận R7/R8. R9 vẫn BLOCKED do Antigravity credit exhausted HTTP 429, chưa có migration 0004, chưa giao task sau.
- Container PostgreSQL test riêng đã dọn. Không thay runtime config/credentials/DB vận hành, không bật worker/live sends/restart server/commit/push. Backend mới kiểm qua server tạm; chưa triển khai vào phiên server đang chạy.
- Bàn giao đầy đủ và findings còn lại: `docs/22-antigravity-active-task.md`.


---

## RECEIVED R9 (Tiếp tục sau khi khôi phục credit)

- **Thời gian tiếp tục:** 2026-11-24 09:16:30 +07:00
- **Người thực hiện:** Antigravity
- **Quản lý & Review:** Codex (theo `docs/22-antigravity-active-task.md`)
- **Phạm vi R9 (chỉ R9 — formal migration `0004_chatbotx_tables` cho 5 bảng thiếu, không CLI doctor/Smart Delay/CRM logic, không nhận R10, không chạy pytest/checks qua terminal để Codex kiểm thử độc lập):**
  1. Tạo revision `0004_chatbotx_tables` (dài 20 ký tự ≤ 32 ký tự chuẩn `alembic_version.version_num` PostgreSQL) nối sau `0003_autosale_auxiliary_tables` với schema tĩnh hoàn toàn độc lập `Base`/models cho đúng 5 bảng thiếu:
     - `inbound_message_batches`
     - `automation_circuit_windows`
     - `conversation_sla_states`
     - `deal_pipeline_items`
     - `deal_pipeline_activities`
     khớp cột, kiểu dữ liệu, nullability, `server_default`, PK, FK (`ondelete="CASCADE"` / `"SET NULL"`), index (`ix_*`) và `UniqueConstraint("idempotency_key")` của `bridge/app/core/models.py`; không sửa migrations `0001`/`0002`/`0003`.
  2. `upgrade()` idempotent với DB đã chạy `init_db()` / `create_all` trước migration (kiểm tra bảng hiện hữu qua `_existing_tables()` và index hiện hữu qua `_ensure_index()` trước khi tạo, đồng thời tương thích chế độ `--sql` offline compile). Fresh `upgrade head` đủ 100% bảng trong `Base.metadata.tables`. `downgrade()` chỉ drop đúng 5 bảng của `0004` theo thứ tự ngược FK (`deal_pipeline_activities` trước `deal_pipeline_items`), giữ nguyên baseline/0003 và dữ liệu các bảng khác.
  3. Cập nhật assertion version `head` sang `"0004_chatbotx_tables"` trong `bridge/tests/test_migrations.py` và `bridge/tests/test_r6_migrations_cli_and_inbox_copilot.py` (không hạ bất kỳ contract test cũ nào), đồng thời bổ sung regression:
     - `test_r9_alembic_0004_full_metadata_parity_fks_indexes_unique_and_downgrade_0003` trong `bridge/tests/test_r6_migrations_cli_and_inbox_copilot.py` (kiểm tra fresh SQLite `0002 -> head` đủ 100% `Base.metadata.tables`, kiểm tra đủ FK `ondelete`, 12 index `ix_*`, unique constraint `idempotency_key` + `IntegrityError` runtime, `downgrade 0004 -> 0003` giữ nguyên dữ liệu baseline/0003, `re-upgrade head`, và không leak bảng `Base.metadata` tương lai).
     - Mở rộng `test_migrations.py` (`test_alembic_sqlite_upgrade_data_preservation_nullability_and_roundtrip`, `test_postgres_schema_bridge_native_compile_and_engine_options`, `test_pg_migrations_isolated_schema_opt_in`) kiểm tra đủ 5 bảng trong SQLite, PostgreSQL `--sql` compile, và PostgreSQL isolated schema opt-in (`head == Base.metadata.tables` + `downgrade 0004 -> 0003 -> head`).


## READY_FOR_REVIEW R9

- **Thời gian hoàn tất:** 2026-11-24 09:20:30 +07:00
- **Trạng thái:** `READY_FOR_REVIEW R9` — đã dừng sửa source, chờ Codex chạy kiểm thử & review (chưa nhận R10 hay các mục Smart Delay / CLI doctor / CRM lifecycle).

### File thay đổi / bổ sung trong R9

1. `bridge/migrations/versions/0004_chatbotx_tables.py` (mới)
   - Revision `0004_chatbotx_tables` (`down_revision = "0003_autosale_auxiliary_tables"`), không import `Base` hay ORM models.
   - Tạo tĩnh và idempotent 5 bảng thiếu (`inbound_message_batches`, `automation_circuit_windows`, `conversation_sla_states`, `deal_pipeline_items`, `deal_pipeline_activities`) cùng toàn bộ FK (`ondelete="CASCADE"` / `"SET NULL"`), `UniqueConstraint("idempotency_key")`, và 12 index `ix_*`.
   - `downgrade()` chỉ drop đúng 5 bảng của `0004` theo thứ tự ngược FK (`deal_pipeline_activities` trước `deal_pipeline_items`).
2. `bridge/tests/test_migrations.py`
   - Cập nhật assertion version `head` sang `"0004_chatbotx_tables"`, kiểm tra `set(Base.metadata.tables.keys()).issubset(set(insp_head.get_table_names()))` trên SQLite, kiểm tra lệnh `CREATE TABLE` của 5 bảng trong PostgreSQL native `--sql` compile, và bổ sung kiểm tra parity `Base.metadata.tables` + roundtrip `downgrade 0003 -> upgrade head` trong `test_pg_migrations_isolated_schema_opt_in`.
3. `bridge/tests/test_r6_migrations_cli_and_inbox_copilot.py`
   - Cập nhật assertion version `head` trong `test_alembic_0003_idempotent_on_preexisting_create_all_tables_and_roundtrip` sang `"0004_chatbotx_tables"` (giữ nguyên toàn bộ kiểm tra idempotency `init_db` trước `upgrade head` và roundtrip `0002`).
   - Thêm `test_r9_alembic_0004_full_metadata_parity_fks_indexes_unique_and_downgrade_0003` kiểm tra fresh `0002 -> head` khớp 100% `Base.metadata.tables`, kiểm tra FK `ondelete`, 12 index, unique constraint `idempotency_key` (cả introspection và runtime `IntegrityError`), `downgrade 0004 -> 0003` bảo toàn bảng/dữ liệu baseline & `0003`, `re-upgrade head`, và không phụ thuộc `Base.metadata` động.
4. `docs/21-antigravity-progress.md`
   - Ghi nhận `RECEIVED R9 (Tiếp tục sau khi khôi phục credit)` và `READY_FOR_REVIEW R9`.

### Trạng thái kiểm thử

- **Checks phía Antigravity:** **NOT RUN** (theo chỉ dẫn điều phối R9 không chạy pytest/ruff/mypy qua terminal để Codex chạy kiểm thử độc lập).
- **Chờ Codex chạy độc lập:** `uv run pytest -q`, opt-in PostgreSQL migration tests, `uv run ruff check app tests`, `uv run mypy app`, `node --check app/web/static/app.js`, `git diff --check`.

### Giới hạn & lưu ý

- Không sửa migrations `0001`, `0002`, `0003`; không chạy upgrade/downgrade trên DB vận hành; không sửa `.env`, secrets, credentials; không bật worker hay gửi mạng xã hội thật; không cài dependency mới; không commit/push.
- Chưa chạm sang các findings chờ giao sau R9 (Smart Delay/circuit breaker, CLI doctor/automation-status read-only, CRM outcome lifecycle).
