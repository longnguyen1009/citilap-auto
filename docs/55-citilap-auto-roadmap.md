# CitiLap Auto · Kế hoạch và tiến độ hai phân hệ

**Cập nhật ngày 14/12/2026 · Nhánh [main](https://github.com/longnguyen1009/citilap-auto/tree/main)**

| Phân hệ | Mốc có mã | Tài liệu dùng tại shop |
| --- | --- | --- |
| Hộp chat | [V5.0](https://github.com/longnguyen1009/citilap-auto/commit/3d828b320331409f64b3c6551c93b40dcdf6d920) · 8 commit | [Từng đợt nâng cấp, cách duyệt và quyền AI](56-inbox-upgrade.md) |
| Săn khách | [V4.5](https://github.com/longnguyen1009/citilap-auto/commit/fda317687830bf4c3e8d8d24e015b3e685a427fd) · 5 commit | [Bàn giao Group → Inbox → CRM](hunting-v4-5.md) |
| Kiểm chứng chung | Đã xử lý 15 ca lỗi. Luồng Group đến WON đạt trên SQLite và PostgreSQL 16 với dữ liệu thử. Chưa mở rộng tự gửi. | [So sánh trước và sau, lệnh chạy, điều kiện chạy thử](57-upgrade-verification.md) |

**Hộp chat V5.2 đang dùng, V5.3–V5.5 thử cục bộ** · [AI tự quyết định từng lượt](56-inbox-upgrade.md), đối chiếu dữ kiện từng máy và tích lũy kinh nghiệm. [Kiểm chứng](57-upgrade-verification.md) trên PostgreSQL riêng và 9Router. [V5.3–V5.5](58-ai-sale-autonomy-plan.md) thêm tra cứu, quyền đọc ảnh, học sau biên nhận, đo tải và thử nháp.

Số phiên bản thuộc từng phân hệ. Ví dụ, V4.5 của Hộp chat nói về chất lượng câu trả lời, còn V4.5 của Săn khách nói về theo dõi cơ hội. “Có mã” nghĩa là tìm thấy thay đổi trên nhánh. Chưa có bằng chứng hai phiên bản này cùng chạy trên hệ thống thật của shop.

## Một ca bán hàng đi qua hệ thống thế nào?

| Tình huống | Hệ thống xử lý | Việc của sale |
| --- | --- | --- |
| Bắt đầu ca | Kiểm tra lịch, khóa và trạng thái tài khoản. Có thể mở lại Chrome đã xác thực nếu được cấu hình. | Kiểm tra đúng hồ sơ Facebook, nhóm được phép và chế độ chạy. |
| Phát hiện bài mua máy | Đọc phần mở rộng, ảnh và bình luận có thể xem, phân tích nhu cầu, lọc kho và giữ một sale cho cơ hội. | Xem lý do chấm điểm, ảnh chưa rõ và mẫu khách thực sự cần. |
| Bình luận đã gửi | Đối chiếu ID bình luận, nội dung, tài khoản và bài. Đặt lịch quay lại sau 15 phút, 2 giờ và 24 giờ khi xác minh được. | Đối soát thủ công nếu chưa rõ kết quả. Không bấm gửi lại theo suy đoán. |
| Chủ bài phản hồi | Lưu phản hồi đúng nhánh, chống trùng, đặt hạn xử lý và gợi ý câu trả lời. | Mở cửa sổ Chăm sóc, trả lời trên kênh phù hợp và ghi nhận lượt đã trả lời. |
| Khách nhắn riêng | Kiểm tra hội thoại cá nhân cùng sale, cùng định danh và có tin đến. Sau khi sale chọn tiếp quản, Inbox chuyển sang người xử lý. | Kiểm tra danh tính, tiếp quản, xem lại ngân sách và thông số. Không ghép bằng tên. |
| Báo giá, hẹn, chốt | CRM ghi lịch sử. Hộp Chăm sóc kiểm tra lại giá khi lưu bước báo giá. WON hoặc LOST dừng nhắc việc Group của bài. | Cập nhật đúng kết quả. Phân biệt khách hẹn, khách đặt cọc và đơn thực sự chốt. |

## Nhật ký Săn khách

| Mốc và mã nguồn | Phần kế hoạch đã thực hiện | Dữ liệu và tài liệu |
| --- | --- | --- |
| [V2.0–V2.5](https://github.com/longnguyen1009/citilap-auto/commit/f9f062e7a7ea47681876a8948460741a2cde8e4d) | Quản lý ca, mở Chrome có điều kiện, chia lượt với Inbox, chọn nhóm, mở rộng bài, lưu mốc và bảng ca. | [Hướng dẫn](hunting-v2-5.md) · 0013 `hunt_progress` |
| [V2.6–V2.9](https://github.com/longnguyen1009/citilap-auto/commit/846d29c6e3bccd537331d77f781466a7fbfeb4ab) | V2.6 đọc album, V2.7 OCR và Vision tùy chọn, V2.8 đọc nhánh bình luận, V2.9 tổng hợp bằng chứng và giữ bài cần kiểm tra. | [Hướng dẫn](hunting-v2-9.md) · 0014 `hunt_contexts` |
| [V3.0–V3.5](https://github.com/longnguyen1009/citilap-auto/commit/3ce3cc18724b603fcb4a4518b340683d587bc2a5) | V3.0 phân loại, V3.1 chấm điểm, V3.2 ghép máy, V3.3 soạn bình luận, V3.4 xác minh ID, V3.5 phân công một sale. | [Hướng dẫn](hunting-v3-5.md) · 0015 `hunt_cases` |
| [V3.6–V3.9](https://github.com/longnguyen1009/citilap-auto/commit/fd7cf8c76b99d341ed2a37ec4438407f959e1aa3) | V3.6 lên lịch đọc lại, V3.7 nhận diện phản hồi, V3.8 lịch sử khách, V3.9 hàng đợi chăm sóc và nhắc việc. | [Hướng dẫn](hunting-v3-9.md) · 0016 `hunt_replies` |
| [V4.0–V4.5](https://github.com/longnguyen1009/citilap-auto/commit/fda317687830bf4c3e8d8d24e015b3e685a427fd) | V4.0 hội thoại nhiều lượt, V4.1 cập nhật nhu cầu, V4.2 tư vấn theo kho, V4.3 tiếp quản Inbox, V4.4 phễu bán hàng, V4.5 theo dõi và đóng cơ hội. | [Hướng dẫn](hunting-v4-5.md) · Dùng lại schema V3.9 và CRM |
| V4.6–V4.7 | Lọc quá hạn, khóa gửi lại, đối soát bình luận trên Facebook, ưu tiên nhu cầu mua và gom bài cùng khách giữa các nhóm. | [Hướng dẫn](hunting-v4-5.md) · Đã chạy đối soát trên Chrome của Sale, chưa xác nhận được bình luận. |
| V4.8 | Đọc thêm bình luận, phân biệt chờ duyệt, chưa tải đủ và bài không truy cập được. | [Hướng dẫn](hunting-v4-5.md) · Kiểm thử Chrome ngoại tuyến và đọc Facebook thật, chưa có biên nhận khớp. |
| V4.9 | Đối soát từng lượt và theo dõi hạn mức 60 phút, ngày trên Săn khách, Tài khoản, Trang chủ. | [Hướng dẫn](hunting-v4-5.md) · Dùng lịch sử tác vụ, không cần đổi schema. |
| V5.0 | Mở danh sách cần đối soát theo Sale, giữ tiêu điểm khi cập nhật bảng ca. | [Hướng dẫn](hunting-v4-5.md) · Đã kiểm tra bốn bài và năm lượt trên Chrome. |

**Giới hạn của mục tiêu ban đầu** · Facebook có thể ẩn bài, ảnh hoặc nhánh trả lời. Mỗi lượt có giới hạn. Lịch đọc lại không phải thông báo tức thời. Hai phiên này chưa xác nhận tự viết và đăng status cá nhân, tự gửi tin riêng cho người lạ hoặc tự trả lời mọi bình luận lồng nhau. Chức năng đăng bài hiện có của dự án là luồng riêng. Chế độ AI của Inbox không tự cấp quyền đăng trên Group.

## Đối chiếu kế hoạch CI-01 đến CI-12

Bảng này nối hai phiên với [kế hoạch gốc](37-continuous-improvement-plan.md) và [nhật ký nghiệm thu](39-continuous-improvement-progress.md). Một mục có thay đổi liên quan không có nghĩa mọi tiêu chí của mục đó đã đạt.

| Mục | Đã có bằng chứng | Còn phải xác minh |
| --- | --- | --- |
| CI-01 · kiểm thử | Cách ly CSV và proxy, chạy lại 15 ca trên Windows. | Kiểm tra lại toàn bộ trên Linux. |
| CI-02 · an toàn gửi | Đã có các đợt Zalo, Director, Pancake. V3.4 xác minh bình luận, V5.0 kiểm tra lại trước gửi. | Kiểm tra các đường HTTP trực tiếp và trường hợp mất kết nối sau gửi. |
| CI-03 · schema | Săn khách thêm bốn migration 0013–0016. V4.5 không đổi schema. | Đã thử nâng, hạ và khôi phục trên PostgreSQL 16 riêng. Cần diễn tập với bản sao dữ liệu shop đã ẩn danh. |
| CI-04 · Inbox | Đã có QA gửi, nhận, nháp và thay đổi giao diện. [CI-04F](52-ci04f-connector-thread-routing.md) đã đạt sau sửa dữ liệu thử về khóa, CSRF và tin khách mới. | Kiểm tra trên kênh nội bộ được phép. |
| CI-05 · phối hợp | Một chủ cơ hội, ghi chú, chuyển sang người thật và mở đúng hội thoại. | Đã thử hai sale tranh cùng khách trên PostgreSQL. Còn ca đổi chủ và dữ liệu CRM cũ tách thành hai thẻ. |
| CI-06 · tư vấn | Xác minh model, cấu hình, giá, tồn kho, sửa nhu cầu và kiểm tra câu AI. | Kiểm tra nhà cung cấp thật khi được phép. |
| CI-07 · CRM | Gắn bài với hội thoại, ghi lại báo giá, lịch sử và kết quả. | Đối chiếu giá trị thực thu, mã đơn và quy trình sau bán. |
| CI-08 · chăm sóc | Có các đợt kiểm soát quyền, hủy việc và đối soát kết quả. Phân biệt lịch đọc Group với lịch nhắn lại Inbox và hậu mãi. | Thử khách từ chối ở từng kênh, đổi ca, mất phiên và hủy khi sát giờ gửi. |
| CI-09 · Director | Có cơ chế quyền và nhật ký từ các đợt trước. Hai phiên chưa nghiệm thu lại toàn bộ công cụ. | Rà từng công cụ có tác động ra ngoài và giới hạn tự động. |
| CI-10 · Săn khách | Có đọc nhóm, lọc khách, ghép kho, chống trùng và theo dõi phản hồi. | Đo độ phủ bài, ảnh và tỷ lệ xác minh ID trên nhóm thử. Giữ một chủ cơ hội khi nhiều sale cùng đọc bài. |
| CI-11 · báo cáo | Có báo cáo tư vấn 30 ngày, ưu tiên và cơ hội đứng lâu theo sale. | Chốt mẫu số KPI, kiểm tra thiếu dữ liệu và đối chiếu đơn thật. |
| CI-12 · trải nghiệm | Có năm thẻ Inbox, bảng ca và hộp Chăm sóc. Đã thử một luồng Chromium mô phỏng. | Chạy đủ thiết bị, bàn phím, lỗi mạng và quy trình khôi phục. |

## Tra cứu hồ sơ dự án

| Nhóm | Điểm bắt đầu và bằng chứng |
| --- | --- |
| 00–09 · yêu cầu và kiến trúc | [Tổng quan](00-overview.md) · [Luồng nghiệp vụ](02-workflows.md) · [SRS](03-srs.md) · [Kiến trúc](04-architecture.md) · [Hợp đồng dữ liệu](05-data-and-contracts.md) · [AI](06-ai-and-chat-learning.md) · [Vận hành](07-operations-and-budget.md) · [Rollout](08-validation-and-rollout.md) |
| 10–19 · đánh giá và triển khai | [Kế hoạch sau các vòng review](15-assessment-and-implementation-plan.md) · [Bằng chứng S0–S8](16-operator-runbook-and-poc-evidence.md) · [Bàn giao](18-antigravity-implementation-handoff.md) · [8 đề xuất AUTO Sale](19-auto-sale-tech-proposals-and-ideas.md) |
| 20–22 · các hướng phát triển trước | [Second Brain](20-javis-os-second-brain-integration.md) · [Kế hoạch qua đêm](20-overnight-antigravity-plan.md) · [Tiến độ](21-antigravity-progress.md) · [Việc tại thời điểm bàn giao](22-antigravity-active-task.md) |
| 23–36 · QA Hộp chat | [Nhật ký các vòng](23-inbox-live-qa.md) · [Bằng chứng runtime cũ](31-inbox-qa-live-evidence.md) · [Khách quay lại](33-inbox-qa-r9-returning-customers.md) · [Nháp](35-inbox-qa-r11-draft-recovery.md) · [Cách ly kiểm thử](36-inbox-qa-r12-offline-isolation.md) |
| 37–52 · cải tiến liên tục | [Backlog](37-continuous-improvement-plan.md) · [Việc đang theo dõi](38-antigravity-current-task.md) · [Tiến độ](39-continuous-improvement-progress.md) · [Sau đợt chăm sóc](50-next-task-after-retention.md) · [Định tuyến](52-ci04f-connector-thread-routing.md) |
| 53–54 · giao diện và trải nghiệm | [Phân tích Javis OS](53-javis-os-0712-analysis-and-upgrade.md) · [Thiết kế lại UI](54-javis-ui-analysis-and-redesign.md) |

Khi tiếp tục dự án, ưu tiên [các lỗi còn tái hiện và điều kiện thử thật](57-upgrade-verification.md). Giữ nguyên các báo cáo nghiệm thu cũ để truy vết đúng thời điểm, không dùng số liệu của một bản cũ làm kết quả cho bản hiện tại.
