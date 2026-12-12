# INBOX-QA-R7 — unread bị xóa trước khi đọc được tin

ĐÃ GIAO sau Codex nghiệm thu R6: 19 pytest polling/attachments/echo/standalone/realtime PASS, Ruff/Mypy file đổi PASS. Chỉ sửa R7 bên dưới.

Codex thêm ca actual-handler trong `tests/check_inbox_state_races.mjs`: `Failed conversation load preserves unread without sending mark-read`. FAIL: chọn B unread, API history trả503, rowB đã mất is-unread và request mark-read được gửi mặc dù chưa render tin.

Source `activateConvItem` hiện xóa unread và POST mark-read ngay lúc click trước load. Nếu mạng lỗi, Sale bỏ sót khách. Ngoài ra API mark-read không có watermark/version nên response GET cũ và POST trễ có thể đánh đã đọc cả tin đến sau mà Sale chưa thấy.

Yêu cầu cho vòng sau: chỉ tự đánh đã đọc sau load/render thành công cho đúng khách còn được chọn; lỗi GET/JSON/mark-read không xóa badge giả. Giữ chế độ autoMarkRead=false và manual unread. Kiểm tra watermark/context_version để request đánh đọc trễ không xóa tin mới chưa thấy; không thay schema baseline, dùng version/message ID có sẵn. Tương thích client cũ nếu thêm form field tùy chọn.

Test cần: GET lỗi giữ unread; successful render rồi POST success mới clear UI; POST lỗi giữ unread; switch A->B response A không clear B; tin mới đến giữa GET và POST vẫn unread. SQLite/Node offline, không DB vận hành/live gửi/restart.

Ghi RECEIVED rồi READY_FOR_REVIEW INBOX-QA-R7 vào docs/23, chạy Node send/state/R7 + pytest unread/status/inbox liên quan và lint/type/syntax file đổi; dừng source để Codex review. Giữ repro mới, sửa fixture nếu cần nhưng không làm yếu assert. Không thay .env/secrets/STOP/account/migration/dependency/commit/push/subagent. Restart Bridge đã bị tool reject; không được tìm cách thực hiện thay.
