# 06 - Kiến trúc AI, Hợp đồng Dify Workflow & Guardrail sự thật

- **Phiên bản:** v0.6 (Vòng 5 — Khóa template đã duyệt cho `AI_AUTO` theo R4-01; khôi phục bảng Request/Output Schema theo R4-02)
- **Trạng thái:** Reviewed (design) — Codex vòng 5; baseline cho PoC, chưa kiểm chứng vận hành. Kết luận hiện hành: [14-codex-review-round-5.md](14-codex-review-round-5.md).
- **Ngày cập nhật:** 2026-11-21

---

## 1. Hợp đồng Dify Workflow API — Stateless (Giải quyết R4-02 & R3-05)

### 1.1. Hợp đồng Request (`POST /v1/workflows/run`)
| Trường | Bắt buộc | Mô tả & Quy tắc |
|---|---|---|
| `response_mode` | Có | `"blocking"` (timeout 25s) |
| `user` | Có | Namespace `"citilap:{account_id}:{entity_id}"` |
| `inputs.task_type` | Có | Enum: `"classify"` \| `"comment"` \| `"post"` \| `"chat"` |
| `inputs.persona_id` | Có | ID phong cách (`sale_1`…`sale_5`) |
| `inputs.policy_version` | Có | Phiên bản chính sách hiện hành (vd: `"policy_v1.0"`) |
| `inputs.allowed_template_ids` | Có | Danh sách ID mẫu `intro`/`outro` đã được chủ shop duyệt cho persona này |
| `inputs.post_or_messages_json` | Có | Nội dung bài viết hoặc tối đa 10 tin gần nhất (**đã khử PII**) |
| `inputs.catalog_snapshot_json` | Có | Top 5–8 máy `CON_HANG` từ `CatalogAdapter` (kèm `sku`, `specs`, `price_vnd`, `warranty_note`, `battery_test`) |
| `inputs.customer_memory_json` | Có | Bộ nhớ khách đã xác nhận do Bridge quản lý (`{}` nếu bài Group mới) |

### 1.2. Hợp đồng Output bên trong `data.outputs.result_json` (Fail-closed)
- **Các trường bắt buộc:** `intent` (enum), `lead_score` (0–100), `recommended_skus` (mảng SKU tồn tại trong snapshot), `intro_template_id` (thuộc `allowed_template_ids`), `outro_template_id` (thuộc `allowed_template_ids`), `customer_budget_vnd` (integer nullable — chỉ điền nếu trích được từ tin khách), `need_handoff` (bool), `handoff_reason` (string nullable).
- **Xử lý lỗi (Fail-closed):** Nếu HTTP ≠ 200, hoặc `data.status != "succeeded"`, hoặc thiếu trường, sai enum, SKU không có trong snapshot, hoặc `template_id` không thuộc `allowed_template_ids` → **hủy tự gửi**, ghi `workflow_run_id` vào `audit_logs`, chuyển nháp/người xử lý.

### 1.3. Ví dụ Response Envelope (Thành công vs Lỗi HTTP 200)

**Thành công (`data.status == "succeeded"`):**
```json
{
  "workflow_run_id": "wfr_9a8b7c",
  "task_id": "dify_task_123",
  "data": {
    "status": "succeeded",
    "error": null,
    "outputs": {
      "result_json": "{\"intent\":\"BUY_LAPTOP\",\"lead_score\":88,\"recommended_skus\":[\"CL-DL-5420-01\"],\"intro_template_id\":\"s1_intro_budget_match\",\"outro_template_id\":\"s1_outro_battery_untested\",\"customer_budget_vnd\":12000000,\"need_handoff\":false,\"handoff_reason\":null}"
    }
  }
}
```

**Lỗi (`data.status == "failed"` dù HTTP 200 — Fail-closed):**
```json
{
  "workflow_run_id": "wfr_9a8b7d",
  "task_id": "dify_task_124",
  "data": {
    "status": "failed",
    "error": "9Router upstream timeout after 25s",
    "outputs": {}
  }
}
```

---

## 2. Guardrail toàn bộ nội dung `AI_AUTO` bằng Template đã duyệt (Giải quyết R4-01)

Áp dụng thống nhất cho **Comment Group, Bài Group, Bài Page (Phase 1) và Chat AI (Phase 2)**:
- **Cấm nối free text chưa xác minh vào nội dung tự gửi (`AI_AUTO`):** AI chỉ chọn `intro_template_id` và `outro_template_id` từ tập mẫu đã duyệt theo persona.
- **Bridge tự render toàn bộ văn bản cuối:** Bridge ghép `intro_template` (chỉ điền biến có nguồn như `customer_budget_vnd` đã đối chiếu với tin khách) + **block sản phẩm** (`model_name`, `specs_summary`, `price_vnd`, `warranty_note` từ `CatalogAdapter`) + `outro_template` (chọn mẫu `battery_untested` khi `battery_test == null`).
- Nếu Dify cố trả về free text ngoài hợp đồng → **Fail-closed**, chuyển nháp/người xử lý, không tự gửi.

### Decision Table kiểm chứng 8 ca (Điều kiện đóng R4-01 & R4-02)

| # | Ca kiểm thử | Cơ chế xử lý | Kết quả mong đợi |
|---|---|---|---|
| 1 | `battery_test = null`, AI cố sinh *"pin dùng được sáu tiếng"* | Không dùng free text; chỉ chấp nhận `outro_template_id` hợp lệ (`battery_untested`) | **CHẶN** (Fail-closed) |
| 2 | `battery_test = null`, AI cố sinh *"Pin dùng cả ngày, mua về khỏi lo"* (không có số) | Không có trong `allowed_template_ids` | **CHẶN** (Fail-closed) |
| 3 | AI cố sinh *"Bên mình bao đổi trả vô điều kiện"* (policy không cấp) | Không có trong `allowed_template_ids` | **CHẶN** (Fail-closed) |
| 4 | Intro gán giá SKU A cho SKU B dù block dưới đúng | `intro_template_id` không chứa giá tự do; giá chỉ render trong block SKU từ `CatalogAdapter` | **CHẶN / Không thể xảy ra** |
| 5 | 2 SKU giá `10,5tr` và `12tr`, AI đổi giá cho nhau | Bridge render giá trực tiếp theo từng `sku` từ `CatalogAdapter` | **CHẶN / Không thể xảy ra** |
| 6 | Khách nhắn ngân sách `12tr`, máy `10,5tr`: *"Ngân sách bạn 12tr, chiếc này 10,5tr"* | Biến `customer_budget_vnd=12000000` có nguồn từ tin khách; giá máy render từ `CatalogAdapter` | **CHO QUA** (Hợp lệ) |
| 7 | Máy đổi từ `CON_HANG` sang `DAT_COC` hoặc `SAP_VE` trước lúc gửi | Pre-send Catalog Check yêu cầu `status == CON_HANG` | **CHẶN (`BLOCKED_CATALOG_CHANGED`)** |
| 8 | `warranty_note` đổi nhưng giá & `status` không đổi | Pre-send Catalog Check kiểm `(price_vnd, status, warranty_note, specs_summary, policy_version)` | **CHẶN (`BLOCKED_CATALOG_CHANGED`)** |

---

## 3. Pipeline học từ lịch sử chat Pancake → Dify KB

1. **Nguồn dữ liệu:** Export/API Pancake (hoặc file text do chủ shop cung cấp) → chuẩn hóa → khử PII (`[PHONE]`, `[ADDRESS]`, `[BANK]`) → lọc nhiễu → chia **70/30 theo `conversation_id`** (tránh rò rỉ dữ liệu eval).
2. **Tách bạch tri thức:** Chỉ giữ lại **mẫu giao tiếp & cách xử lý phản đối**; **xóa sạch giá cũ và ưu đãi cũ** trước khi chủ shop duyệt và đồng bộ vào Dify KB (`kb_version`).
3. **Rollback:** Khi đổi chính sách, xóa tài liệu `kb_version` cũ khỏi Dify KB, cập nhật `policy_version` mới và chạy lại 30 câu Eval Set.
