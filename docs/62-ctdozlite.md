# Chat đa kênh với ctdozlite

## Kế hoạch chuyển đổi

1. Dùng [ctdozlite v0.1.8](https://github.com/ctdoteam1110/ctdozlite/releases/tag/v0.1.8) bản Windows portable, đối chiếu SHA-256. Chạy GUI để duy trì WebSocket, xác thực REST nội bộ bằng Bearer. Mỗi tài khoản dùng riêng thư mục dữ liệu và cổng.
2. Xác minh UIN đăng nhập. Nối với tài khoản Zalo của CitiLap. Khi đổi kết nối cũ phải giữ khóa hội thoại, tin nhắn, quyền và trạng thái dừng. Chặn chạy hai bộ nhận cùng tài khoản.
3. Nhận tin theo hợp đồng `src/api_mcp.rs` và `src/store.rs`. Giữ mã tin, loại nhóm, người gửi, dấu thời gian và ảnh. Đồng bộ lịch sử không kích hoạt AI trả lời. Dùng hàng đợi CitiLap cho gửi, kiểm tra tài khoản và biên nhận trước khi ghi thành công.
4. Chuyển bố cục desktop sang web tại `/inbox`. Dùng lại bộ kết nối Messenger cá nhân, Meta Page, Pancake, Zalo OA, TikTok, website và Chatwoot. Tách quyền gửi theo từng kênh. Duy trì đường quay về giao diện cũ.
5. Kiểm tra hợp đồng REST, mất kết nối, trùng tin, sai tài khoản, khóa gửi, CSRF và thao tác Chrome trên dữ liệu giả. Khi có phiên thật, thử một tài khoản ở chế độ chỉ đọc, đối chiếu tin tới, sau đó thử gửi với người nhận đã cho phép trước khi mở rộng.


## Dùng trên Windows

1. Mở `/connections?tab=zalo`. Nếu chuyển tài khoản cũ, kiểm tra không còn tin chờ gửi hoặc chưa đối soát, rồi **Tắt** kết nối đó. Giữ nguyên bản ghi. Không bấm **Gỡ**.
2. Chọn một cổng riêng trong 17890–17909, bấm **Mở ctdozlite v0.1.8**. Trên máy chạy Bridge, đăng nhập bằng QR trong cửa sổ Rust. Chỉ dùng một tài khoản cho mỗi cổng. Tắt các chức năng gửi theo lịch, tự động trả lời, script và chuyển tiếp độc lập của ứng dụng.
3. Bấm **Liên kết chỉ đọc** với đúng cổng. Kiểm tra tên và UIN. Nếu đã tắt kết nối cũ, chỉ bấm **Bật** khi sẵn sàng cho tài khoản hoạt động lại. Bấm **Đồng bộ tin ngay**. So sánh tin cá nhân, nhóm và người gửi với Zalo. Thử nhập hai lần để xác nhận không trùng tin.
4. Chọn **Cho phép Sale gửi văn bản** cùng cổng sau khi kiểm tra. Kết nối cũ chỉ đọc vẫn giữ mức quyền đó. Mở `/inbox`, chọn Zalo và tài khoản cần trực. Kiểm tra mã tin tại kênh gốc khi thử với người nhận được phép. Nếu trạng thái là `UNCERTAIN`, đối soát trước khi làm gì tiếp theo. Không tự gửi lại.
5. Giữ ứng dụng Rust chạy. Sau khi khởi động lại máy, dùng nút **Mở ứng dụng** của kết nối. Khi ứng dụng chưa chạy hoặc sai UIN, Bridge không có dữ liệu mới và từ chối gửi.

Bản portable tải lần đầu từ GitHub hoặc dùng tệp trùng SHA-256 trong `data/connectors/ctdozlite/ctdozlite-0.1.8.exe`. Chỉ nhận SHA-256 `6bf13cab4b85e1be75e5966a5afa584b0c45d393fb9e740ae0c4f94d51c83fd6`. Dữ liệu từng cổng ở thư mục con tương ứng, gồm phiên riêng của ứng dụng Rust và token REST được mã hóa bằng khóa cơ chế kết nối CitiLap. Không chia sẻ thư mục này, `.secret_key`, tệp phiên hoặc DB. Không mở cổng REST ra ngoài máy.

## Khả năng và giới hạn

| Nguồn | Trong CitiLap |
| --- | --- |
| Zalo cá nhân qua ctdozlite | Nhận từ lịch sử cục bộ, phân biệt nhóm theo `is_group`, hiển thị ảnh có URL HTTPS hợp lệ. Sale gửi chữ qua worker. Không tự trả lời AI từ lượt nhập lịch sử. |
| Messenger cá nhân, Fanpage, Pancake | Bộ lọc và soạn tin chung trên web. Giữ luồng Playwright, Meta và Pancake đang có, không chuyển thông tin đăng nhập sang Rust. |
| Zalo OA, TikTok, Website và Chatwoot | Đọc dữ liệu đã vào Bridge. Quyền và khả năng gửi phụ thuộc bộ kết nối có sẵn. Chưa bổ sung vận chuyển tin gửi TikTok hoặc website. |

GUI Rust dùng egui và chỉ phục vụ Zalo. Giao diện web dùng bảng màu và bố cục chuyển thể, giữ CRM, bản nháp, tìm kiếm và kiểm soát gửi của CitiLap. Cuộc gọi, thu hồi, thả cảm xúc, gửi ảnh và trả lời trích dẫn gốc của GUI chưa có trên REST gửi tin v0.1.8. Các thao tác trực tiếp bên trong GUI Rust nằm ngoài STOP_ALL, khóa tài khoản và nhật ký của CitiLap. Chỉ gửi từ Inbox trong quá trình vận hành.

REST v0.1.8 trả tối đa 500 hội thoại và 500 tin mới nhất mỗi hội thoại, không có con trỏ tải sâu. Đồng bộ nền luân phiên 12 hội thoại, 50 tin mỗi hội thoại mỗi lượt. Các lượt đủ giới hạn có thể báo đọc một phần. Đồng bộ khởi động và nút đồng bộ riêng dùng cửa sổ tối đa của REST, không bảo đảm đủ 7 ngày. Tin đã nhập không được cập nhật theo chỉnh sửa hoặc thu hồi. REST kiểm tra UIN bằng yêu cầu riêng. Không chuyển tài khoản trong lúc gửi hay đồng bộ.

Nguồn phát hành theo MIT hoặc Apache-2.0, xem `bridge/THIRD_PARTY_NOTICES.md`. README của tác giả mô tả mục tiêu nghiên cứu phi thương mại và không liên kết với Zalo. Cần đánh giá điều khoản dịch vụ và rủi ro tài khoản trước khi vận hành kinh doanh.

## Quay lại

- Giao diện cũ ở `/inbox?view=classic`. Đổi giao diện không đổi kết nối.
- Muốn khôi phục bộ nhận cũ, kiểm tra hàng đợi, tắt kết nối, thoát hẳn ctdozlite cả ở khay hệ thống rồi bấm **Khôi phục kết nối cũ**. Chỉ hiện khi tài khoản từng được chuyển từ javis-zalo. Xác minh phiên cũ trước khi bật lại. Phiên Zalo cũ có thể đã hết hạn sau khi đăng nhập thiết bị khác.
- Không có migration DB. Tái sử dụng khóa kết nối và tài khoản. Hội thoại cũ chỉ gửi được qua Rust sau khi xác nhận lại mã luồng từ dữ liệu ứng dụng.

## Kiểm thử

Từ `bridge`, chạy `uv run --offline --frozen pytest -q tests/test_ctdozlite.py tests/test_inbox_disconnect_and_filters.py tests/check_inbox_mobile.py`. Kiểm thử dùng dữ liệu giả, không khởi chạy Zalo hay gửi ra ngoài.
