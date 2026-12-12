# CI-04D — audit task kế tiếp trong lúc Codex full validation

Chỉ bắt đầu khi docs/38 chọn sau CI08C được nghiệm thu. Audit-only: KHÔNG sửa source/tests/migrations/config trong lúc Codex kiểm full suite trên snapshot đứng yên. Chỉ ghi docs/50-next-task-after-retention.md và RECEIVED/READY_FOR_REVIEW CI04D trong docs/39.

## Mục tiêu

Chọn 1 task triển khai tiếp đem lại luồng sử dụng cụ thể, sau chuỗi sửa an toàn/retention. Tái dùng backlog docs/43 nhưng xác minh source mới, không làm lại findings đã nghiệm thu CI02A/B/C, CI05A, CI08A/B/C.

- Ưu tiên kiểm `submitExtendedHumanReply` app.js: unknown delivery_status, blocked/failed/uncertain và parse lỗi có làm mất composer/media/draft hoặc báo queued giả không; so luồng human-reply thường đã có allowedStatuses. Tận dụng Node fixture hiện có, xác định ca repro chính xác và diff dự kiến. Không viết test vào repo khi freeze; nếu cần thử, chỉ bản script ngoài workspace/TEMP dùng source đọc.
- Kiểm connector routing theo account.id prefix so với external_thread_id/connection metadata: chỉ chọn ca thực tế sai kênh, không đề xuất registry/routing architecture mới nếu vài điều kiện đủ.
- Tách các direct HTTP outbound bypass lock trong docs/43 thành 1 task nhỏ có thể giữ chức năng hiện có qua worker/dispatch guard; không đề xuất chặn toàn bộ nút gửi manual rồi gọi là tính năng hoàn tất. Chưa sửa live gửi hoặc thêm fallback.
- Chỉ tối đa 3 findings, nêu file:line, hành vi hiện có, cách tái hiện offline, acceptance, các file cần đổi và giới hạn chưa test. Chọn đúng 1 ưu tiên cuối báo cáo; bỏ vùng đã đủ, không sáng tác thiếu tính năng.

Không source/test/hash change, không dependency, DB vận hành, secrets, worker/STOP/account flags thật, live sends, restart/deploy/commit/push/subagent. Khi READY thì dừng; Codex kiểm full xong mới giao task sửa tiếp.

## Codex repro độc lập trong TEMP (source freeze giữ nguyên)

Script `%TEMP%/citilap-auto-review-20261210/extended-reply-repro.mjs` tái dùng VM fixture send-races, trích đúng submitExtendedHumanReply từ app.js hiện tại. Mock fetch trả ok=true với delivery_status lần lượt unknown_status, recorded_only, ignored. Cả 3 ca đều text="", media=[] và toast "Đã đưa tin nhắn vào hàng đợi gửi.". Không HTTP thật; không sửa source/tests. Task sửa dự kiến docs/51, chỉ giao sau full validation.
