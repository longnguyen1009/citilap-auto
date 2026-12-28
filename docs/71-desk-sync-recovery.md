# P3.3 — Đồng bộ hai chiều và khôi phục kết nối

## Đường đi của một thay đổi

```mermaid
flowchart TD
    A[Bridge cập nhật dữ liệu] --> B[Ghi desk_sync_events trong cùng giao dịch]
    B --> C{Commit ngoài cùng}
    C -->|Rollback| D[Hủy thông báo chờ]
    C -->|Thành công| E[after_commit hoặc DeskSyncDbTailer]
    E --> F[realtime_bus]
    F --> G[Desk SSE nhận thông báo]
    G --> H[Đọc nhật ký sau cursor theo thứ tự và lọc quyền]
    I[Heartbeat khi mất thông báo] --> H
    H --> J[Desk áp dụng từng sự kiện và tải bù qua sync]
    J --> K[Danh sách, hội thoại đang xem, bộ đếm]
    K --> L[Snapshot theo máy chủ, nhân viên và phạm vi quyền]
    F --> M[Web SSE lọc quyền]
    M --> N[Gộp yêu cầu làm mới danh sách và hội thoại]
    N --> O[Web lấy lại dữ liệu qua inbox/live và chat/messages]
```

| Thay đổi | Desk | Web |
| --- | --- | --- |
| Tin mới | Áp dụng `message.created` theo ID, làm mới danh sách và tin đang mở | Tải danh sách và phần thay đổi của hội thoại được chọn |
| Sửa, thu hồi, media sẵn sàng | Hợp nhất `message.updated`, tải lại chi tiết khi thiếu dữ liệu | Dựng lại tin theo ID từ kết quả máy chủ |
| Đọc, đánh dấu chưa đọc | `read_watermark.updated` riêng theo nhân viên, cập nhật bộ đếm | Cùng mốc với Desk của nhân viên đó |
| Phân công | Làm mới trạng thái hội thoại và người phụ trách | Cập nhật danh sách và thông tin phân công |
| Kết quả gửi | Đối soát `delivery.updated`, biên nhận và trạng thái tác vụ | Hiển thị trạng thái qua dữ liệu hội thoại và tin nhắn |

## Khi mạng gián đoạn

- `after_cursor` và `Last-Event-ID` dùng mốc nhật ký. Số thứ tự thông báo nội bộ, ACK của một hội thoại và cursor phân trang lịch sử không thể xác nhận đã xử lý toàn bộ nhật ký.
- Khi snapshot cũ còn hợp lệ, Desk tải bù từ mốc đã lưu. Trang bị lọc hết vẫn có thể có `has_more`. Nếu một thông báo mới đến trong khi tải bù, Desk kiểm tra lại sau trang cuối. Cursor quá hạn buộc lấy snapshot mới. Khi đổi quyền, hủy thế hệ yêu cầu cũ và xóa cache mất quyền.
- Kết nối lại SSE chờ ngẫu nhiên trong khoảng 75–100% của các mốc 2, 4, 8, 15, 30 giây. Luồng ổn định ít nhất 30 giây đặt lại mức chờ. Thao tác kết nối lại không gửi nháp. Lệnh gửi có kết quả chưa rõ cần đối soát theo `client_request_id` và biên nhận trước khi kết luận.

## Mốc đọc và triển khai

`desk_staff_reads` có khóa gồm nhân viên và hội thoại. Bảng phụ được tạo bổ sung qua `DeskSyncBase` khi khởi tạo DB hoặc kiểm tra các bảng Desk. Không thay đổi bảng cũ. Trước mốc cá nhân đầu tiên, dùng số chưa đọc được nhập từ nguồn hoặc dấu thời gian tin khách gần nhất nếu có. Sau đó đếm tin khách mới hơn mốc đã xem theo thời gian và ID. Dấu chưa đọc thủ công được giữ đến khi có xác nhận hợp lệ. Đọc bằng phiên nhân viên không gọi connector, không đổi phân công hay trạng thái xử lý chung. Token chủ hệ thống giữ hành vi cũ.

Nâng cấp Bridge trước rồi nâng cấp Desk. Client nhân viên cũ chỉ dùng GET với `mark_read=true` phải chuyển sang POST `/threads/{id}/read` kèm phiên bản và ID tin đã hiển thị. Nếu quay lui, khôi phục đồng bộ hai bản chương trình trước P3.3 và giữ bảng phụ để tránh mất mốc cá nhân. Bản cũ dùng trạng thái đọc chung.

Theo dõi `retention_coverage` trên `/api/desk/v1/sync`. Mục tiêu 8 giờ cần đo trên lưu lượng thật trước khi tăng giới hạn. Gói này giữ nguyên cấu hình lưu sự kiện.
