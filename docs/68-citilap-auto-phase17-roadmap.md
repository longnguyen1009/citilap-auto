# 68 — CitiLap Auto: lộ trình từ inbox đa kênh đến vận hành tại shop

Mốc đối chiếu: `a7a0f1a` (Bridge) và `5a25b6b` (Desk). Tài liệu này bổ sung [Phase 9–17](67-multi-zalo-omnichannel-pancake-architecture-and-plan.md), không thay thế checklist canary. “Đã có code”, “qua test offline”, “đã chạy bản đang phát hành” và “đã đối soát tin thật” là bốn trạng thái khác nhau.

## Đích cần đạt

Sale dùng một inbox để nhận tin, nhận khách, trả lời đúng tài khoản đã nhận và chuyển ca, không đăng xuất/đổi nick giữa hai hội thoại. Kênh nào chưa có khả năng gửi phải hiện chỉ nhận, không tạo task gửi. Chỉ nối nhiều kênh sau khi có đường kiểm chứng từ nhà cung cấp đến Inbox và ngược lại. Tồn kho và cọc là nghiệp vụ tiếp theo, không phải lý do để mở AI tự gửi ngay.

## 17A — Chặn lỗi và đo đúng trước khi mở thêm kênh

- **Mini PC:** sửa fallback đo RAM Windows; chỉ gọi số P95 là “hiển thị” khi có số đo từ màn hình khách. Tách số liệu phía server. Theo dõi cửa sổ replay so với mục tiêu; chưa tăng trần hay thay đổi prune khi chưa đo tải PG16. Mục tiêu tham khảo 8 giờ; 24 giờ ở 5 sự kiện/giây cần 432.000 hàng trước dự phòng.
- **Webhooks:** xác thực fail-closed trước khi ingest OA/TikTok. Dùng định dạng chữ ký chính thức của TikTok, kiểm tra clock; xác minh bí mật OA phía nhà cung cấp và bộ retry hợp lệ trong môi trường thử trước khi cập nhật cấu hình. Không nới xác thực hoặc kiểm soát truy cập cho toàn website để chữa lỗi webhook Meta.
- **Web Sale là cổng chặn phát hành:** Web Inbox đang có ngữ cảnh chủ shop; chưa được mở cho nhân viên bằng token quản trị chung. Xây session riêng của Sale qua cùng principal Desk, cookies an toàn/CSRF và quyền theo hành động. Bắt đầu từ danh sách, dữ liệu media, tìm kiếm, SSE và đơn nháp chỉ đọc; sau đó mới có mutation và trình gửi. Kiểm thử ma trận hai Sale/hai nick trên cả cache, SSE, thao tác hàng loạt, lưu bộ lọc, thu hồi phiên. Không chỉ che dữ liệu ở giao diện.
- **Phát hành:** build sạch từ đúng cặp commit Bridge/Desk, ghi SHA cho gói Windows, smoke test từ API đến Inbox, chuẩn bị quay về cặp đã biết. Không dùng thư mục làm việc đang chạy để thử patch.

## 17B — Nghiệm thu nội bộ có biên nhận

- Bắt đầu API-only và khóa gửi. Chỉ dùng tài khoản thử được duyệt. Canary lần lượt từng nguồn, sau đó chạy đồng thời 2 nick Zalo và 2 Desk, thêm một Fanpage để đo đa nền tảng.
- Fanpage: một tin mới có mã riêng phải xuất hiện tự động trong đúng hội thoại, đúng một message ID, không cần pull. Đối chiếu nhật ký giao webhook theo thời gian; so sánh callback app, trường đã đăng ký và nút thắt giữa đầu HTTPS và Bridge. Pull hội thoại riêng là cơ chế dự phòng, không tính là webhook đạt.
- Zalo: tin từ nick thử qua Pancake xuất hiện trong Zalo của người nhận chỉ chứng minh đường truyền nhà cung cấp. Tiếp tục xác nhận connector của đúng nick nhận và marker vào Bridge; trong Inbox trả lời thử đúng nick mà không đổi phiên. Không dùng tệp phiên của ứng dụng khác. Không ghi hay in token.
- Chỉ mở gửi thủ công trong đường thử cô lập, không phát lại các tin cũ, giữ AI nháp. Mọi tin thử có mã riêng; đối chiếu ID, nick, hướng, trạng thái nhận/gửi ở hai đầu. Thử rớt mạng và khởi động lại với đúng tài khoản đã duyệt. 72 giờ là mốc nghiệm thu riêng, không suy ra từ test offline hoặc một tin thành công.

## Sau 17A/17B — Thứ tự triển khai theo giá trị và rủi ro

| Nhóm đề xuất | Quyết định và thứ tự | Tiêu chí trước khi bật |
| --- | --- | --- |
| Web/Rust/Chatwoot | Web RBAC trước mobile; một màn hình chính Bridge, giữ ZaloNative cho tác vụ chưa có contract. Giữ Chatwoot cho tới khi đo parity và có rollback. | Hai Sale không thấy hoặc thao tác trên nick ngoài quyền; cache/ảnh/SSE bị khóa khi thu hồi. Xác nhận không mất inbound khi chuyển một kênh khỏi Chatwoot. |
| Chat–POS–cọc–ship | Serial reserve trước, sau đó tới cọc đọc/đối soát, rồi tạo vận đơn và COD. Đơn nháp cục bộ không phải đơn hay tồn thật. | Một serial chỉ một giao dịch giữ được; hết hạn/hủy giải phóng đúng. Cọc trùng/mệnh giá sai/mã thiếu đưa vào hàng chờ kế toán, không tự báo đã nhận. Không gắn nhãn khách chỉ theo SĐT hoặc một lần giao thất bại. |
| Media/capabilities | Video máy thật thử trên một transport được hỗ trợ với quyền và giới hạn file. Hiện khung phản hồi theo chính sách thực của từng kênh. Quote/reaction/thu hồi chỉ bật nơi đã chứng minh provider làm được. | Hai đầu thấy đúng nội dung và đúng tài khoản; lỗi sau khi gửi vào trạng thái cần đối soát. TikTok giữ chỉ nhận cho tới khi có quyền gửi. ZNS chỉ cho mẫu và nghiệp vụ đã được duyệt. |
| Bình luận | Làm thẻ bài gốc và câu trả lời nháp trước. Quy tắc theo bài chạy mô phỏng trước tự động hóa; chưa tự like, xóa, nhắn riêng hàng loạt. | Gắn đúng bài/đúng SKU còn hàng, một hành động mỗi sự kiện, không đưa bình luận khách ra ngoài. |
| Ads/CAPI | Hiển thị ad context đã xác minh; sau mới thử môi trường test CAPI. | Purchase lấy giao dịch thật, không dùng WON hoặc đơn nháp thay doanh thu. Chỉ gửi dữ liệu đã được duyệt theo chính sách và có event ID chống trùng. |
| Thao tác nhanh/mobile | Phím tắt và giao diện nhỏ sau Web RBAC. PWA/Push sau khi có opt-in, khả năng thu hồi và không lộ nội dung trên màn hình khóa. | Phím tắt không âm thầm gửi; không rò hội thoại khi đổi tài khoản. |
| Mini PC/scale | Hoàn tất canary và soak 72h ở mốc 2; mới xét 5 rồi 10. Giới hạn theo chính sách kênh và chỉ nhận/gửi theo quan hệ đã được phép, không tối ưu né giới hạn. | Không mất/sai nguồn/trùng tin thử, replay đủ trong tải đã đo, restore xong không phát lại tin cũ. |

Tài liệu nhà cung cấp: [TikTok webhook verification](https://developers.tiktok.com/docs/en/webhooks-verification), [Zalo OA webhook](https://stc-developers.zdn.vn/docs/v2/official-account/webhook/tin-nhan/su-kien-nguoi-dung-gui-tin-nhan?lang=vi).
