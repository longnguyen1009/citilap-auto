# Codex review vòng 5 — CitiLap Auto

- Ngày: 2026-11-21.
- Phạm vi: kiểm delta R4-01…R4-03 ở file 01/03/05/06/08/09, đối chiếu workflow và kiến trúc hiện hành.
- **Kết luận: đóng cả 3 mục R4 ở mức thiết kế. Chấp nhận bộ đặc tả làm baseline cho bước PoC. Không còn mục P0/P1 mở trong danh sách review hợp nhất.**
- Chưa chạy PoC, cài dịch vụ, viết mã sản phẩm hoặc thao tác Facebook thật. Chấp nhận thiết kế không phải nghiệm thu hệ thống hoạt động.

## 1. Kết quả kiểm lại

| ID | Trạng thái | Căn cứ |
|---|---|---|
| R4-01 | Resolved (design) | File 06 §1–2 dùng template ID đã duyệt theo persona, Bridge render toàn bộ nội dung và biến có nguồn; free text ngoài hợp đồng bị chặn. Có 8 ca, gồm claim không số, bảo hành không được cấp, giá sai ngoài block và ngân sách khách hợp lệ. Áp dụng Group/Page Phase 1 và chat AI Phase 2. |
| R4-02 | Resolved (design) | File 05 §1.2–1.3 có mapping Chatwoot, outbound_dispatches, system_flags, publish_plans, expected versions, EXPIRED và chuyển trạng thái tối thiểu. File 06 khôi phục request/output và fail-closed; file 01/03 kiểm đúng kết quả decision table thay vì chặn cả ca hợp lệ. Chấp nhận hợp đồng ở mức đặc tả; kiểu/schema thực thi và migration phải được kiểm khi viết mã. |
| R4-03 | Resolved (design) | File 05 §2.3/3.3 yêu cầu sync_state READY trước authorize, đặt BACKFILLING từ reconnect, giữ anchor và chặn AI tới khi history hoàn tất. File 08 có PoC-8a/b/c theo mốc và T-01 yêu cầu 0 AI dispatch trong lúc backfill, vẫn cho người xem/trả lời. |

R3-02/03/04 và các phần R2 chuyển tiếp tương ứng được đóng ở mức thiết kế theo kết quả trên; R3-01/05/06 giữ kết luận vòng 4. Các bảng vòng trước là lịch sử, không phải danh sách lỗi hiện hành.

## 2. Đồng bộ nhỏ đã hoàn tất trong lượt review

- File 02: ví dụ xuyên suốt dùng template ID, bỏ output intro_text/outro_text cũ.
- File 03: FR-06 dẫn sync_state READY/BACKFILLING/SYNC_GAP và 0 AI dispatch khi backfill.
- File 01: xác định PoC-8 là nhóm 8a/8b/8c, dẫn cổng theo file 08; yêu cầu hồ sơ bằng chứng riêng.
- File 08: làm rõ “Đã đạt” là điều kiện kế thừa trong kế hoạch; chưa có kết quả PoC thật.
- Metadata trạng thái file 00–09 dẫn kết luận vòng 5; giữ lịch sử review và quyết định.

Không đổi stack hoặc thêm module. Template auto giới hạn cách diễn đạt vào tập mẫu đã duyệt; chủ shop có thể bổ sung mẫu theo 5 persona qua quy trình duyệt. Học từ lịch sử chat không tự cho phép phát hành mọi câu AI sinh ra.

## 3. Điều kiện kiểm chứng sau chốt thiết kế

| Mốc | Bằng chứng cần có trước mở mốc |
|---|---|
| PoC kỹ thuật | Khóa tag/cấu hình tương thích; kế hoạch test, fixture khử PII, tiêu chí pass/fail và nơi lưu log. Xác minh route webhook, quyền Meta, mạng 9Router và retention Dify theo tag được chọn. |
| Pilot Phase 1, 1–2 TK | Các cổng Phase 1 ở file 08 đạt: Group auto, Page, catalog/template, inbox cá nhân hai chiều HUMAN_ONLY, tích hợp và T-01/02/03/05. Test lỗi dùng Fake Transport. Thử Facebook thật theo tài khoản/Group/kế hoạch chủ shop chốt. |
| Mở 5 TK | Chất lượng/KPI pilot đạt, PoC-8b đo tải thật 5 profile đạt; không suy ra ổn định từ việc máy đủ RAM danh nghĩa. |
| AI Messenger Phase 2 | PoC-8c/T-04, kiểm lại ngữ cảnh chat/guardrail/sync và eval Messenger đạt; chủ shop duyệt bật AI riêng. |

**Needs-validation còn lại:** đọc/gửi Group và Messenger cá nhân qua trình duyệt, E2EE/ID/cursor/echo, quyền Meta và ingress, tải PC, chi phí thực, retention/xóa dữ liệu theo tag. Không hứa tránh checkpoint hay hiệu quả bằng 3–4 sale khi chưa đo baseline/KPI. PoC không đạt phải ghi fail/inconclusive và trình lựa chọn phạm vi; không tự coi fallback thủ công là đã đạt chức năng auto.

**Needs-owner còn lại:** kế hoạch/tài khoản/Group cho PoC thật; thời hạn lưu dữ liệu và trần/ngưỡng cảnh báo chi phí theo file 00/07. Không hỏi lại stack, phân kỳ hoặc nguồn catalog đã chốt.

## 4. Bàn giao Antigravity

Không cần thêm vòng sửa kiến trúc hiện tại. Giữ baseline thiết kế đã review; bước tiếp theo là lập kế hoạch PoC có thứ tự, đầu vào, tag, bằng chứng và tiêu chí dừng theo file 01/08. Tách kiểm logic bằng dữ liệu giả khỏi thử Facebook thật. Chưa triển khai sản phẩm hoặc thao tác tài khoản thật chỉ dựa trên kết luận review này.

Nếu PoC buộc thay đổi transport, phạm vi hoặc hợp đồng quan trọng, ghi decision/delta để review phần thay đổi; không mở lại toàn bộ các vòng đã đóng.
