# 90 — P0.2 · Chuẩn bị tách dịch vụ, chung lịch sử và khóa relay

**Trạng thái: ứng viên nhánh thử, không phải nghiệm thu P0.2.** Ngày 28/12/2026, Long cho tiếp tục trên cloud khi chưa có máy thật. Chuẩn xuyên suốt vẫn là 86–88. P0.1 draft riêng chưa qua cổng DPI/IME trên máy thật và Gemini độc lập. Không merge hai nhánh, triển khai, thay thế Desk, hoặc bật connector thật trước khi đủ cổng.

## Gói P0.2a — Bridge (nhánh độc lập từ main 8189612)

- Tách `fetch_message_history`, cursor, projection trạng thái gửi và sanitize lỗi từ routes_ops sang core `message_history.py`. API Web, Desk GET và Desk ensure-thread cùng gọi service. Không đổi path, response hay cấu trúc cursor. Service chỉ đọc, yêu cầu principal có view, phạm vi account và account khớp Conversation; overlap và limit có giới hạn. Khoanh lịch sử theo cả conversation_id và account_id để bản ghi nhập lỗi không lộ nội dung nick khác. Không tự đánh dấu đã đọc. Serializer hiện hữu vẫn chịu trách nhiệm ACL từng trường (phone, attachment, AI).
- Dùng đúng hàm tra conversation và capability của desk_collab trong cả hai route; ensure-thread yêu cầu view trước khi ghi/import vì trả về lịch sử. Không nâng quyền Sale thành Owner.
- Siết đường cấp lease relay cũ: chỉ mode relay được xác nhận boolean true mới nhận việc. Worker Bridge hiện đã bỏ qua relay accounts; không mở đường gửi mới. Mỗi lần lease có owner riêng gắn principal (session thiết bị, UIN) và nonce; hai request từ cùng thiết bị không được tái sử dụng generation. Không khẳng định đã fence remote nếu không có chứng cứ: từ chối reclaim owner cũ, kể cả đã hết hạn. ACK phải khớp account, connection, conversation đích hiện hành, session, task lease generation và AccountLock generation. Receipt sai không giải phóng lock, không đổi SENDING. Giữ nguyên kết quả UNCERTAIN không retry; completion thực chỉ qua engine.
- Master legacy vẫn có identity chung vì không có session thiết bị; đích P0.2 là credential riêng của dịch vụ, chưa triển khai ở gói này. Worker-id cũ không tương thích với receipt mới đang chạy: **bắt buộc quiesce, đối soát SENDING/UNCERTAIN và xác minh chủ phiên trước rollout**. Không tự dọn lock có owner không rõ, không tự bật lại đường gửi. Nếu quyền/session bị thu hồi khi đang SENDING, yêu cầu đối soát có kiểm soát; không giả nhận ACK.

## Kiểm kê source pinned Desk 2fbeaf4 — không sao chép phiên

- `desk/src/main.rs` đã có managed headless `--api-only` yêu cầu data-dir tường minh, port 17890–17909, CTDOZLITE_MANAGED_UIN; kiểm tra phiên đã lưu, spawn `background_accounts::run_managed_inbound`, gọi HTTP API managed trước nhánh GUI. Đây là điểm tái sử dụng thay vì viết lại giao thức. Chưa chứng minh hoạt động thật với máy/phiên thử.
- `desk/src/gui/worker.rs` spawn_session_worker và các tác vụ vẫn phụ thuộc egui::Context/GuiTx. Cần inventory từng lệnh, tách command/event typed và hàng đợi khỏi vòng GUI; không chuyển những lệnh device-specific như chụp màn hình xuống server. Dùng lại headless inbound có sẵn; kiểm tra đồng bộ bù, lease/ACK và QR quản trị độc lập.
- `bridge/app/connectors/ctdozlite_supervisor.py` có enrollment managed, kiểm tra home, lock, port, UIN, API token và loại trừ relay. Giữ cơ chế profile hiện có; không copy session/token. `infra/minipc/start_minipc_stack.ps1` đã chạy API và worker riêng, chưa thêm tiến trình connector trong gói này. Trước mở rộng phải xác định supervisor hiện tại do tiến trình nào sở hữu và đảm bảo chỉ một supervisor/phiên.
- `engine.py` kiểm tra STOP_ALL, AccountLock generation, Task lease generation và HUMAN_ACTIVE. Gói này không sửa engine, migrations, crypto, nguồn Rust hoặc API live. Bridge quản quyền; native connector không được tự cấp quyền.

## Cổng tiếp theo (chỉ dữ liệu giả)

1. CI Ubuntu/Windows: quyền Web cookie và Desk bearer cùng Sale trên hai nick trùng ID nguồn, cursor chéo, thu hồi scope, dữ liệu nhập sai account, không đẩy watermark; hồi quy delivery/permissions/SSE/relay. Test relay mode false, hai poll cùng/khác session, receipt sai task/session/đích/generation, thu hồi quyền, owner hết hạn, UNCERTAIN không retry.
2. P0.2b: hợp đồng typed command/receipt và fake connector chạy riêng tiến trình; readiness/health/per-account single-owner proof, stop/restart và backfill, test bridge ACK mất. Tích hợp lặp lại trên fixture trước khi thêm đường Rust thật; không giả lập gate là live.
3. P0.2c: chạy headless trên máy thử với profile riêng đã được phép, đóng cửa sổ Desk nhưng vẫn đồng bộ. Kiểm thử PostgreSQL concurrency, lease cũ, failure recovery và duplicate guard. Gemini Neon Medium reviewer độc lập đọc diff/rerun toàn bộ và không tự sửa. P0.1 phải được nghiệm thu thật trước khi chốt P0.2; P0.3 không bắt đầu trên kết quả mô phỏng.

## Quay lui

Mọi thay đổi đang ở nhánh thử; không migration hay thay schema storage. Không chuyển bản đang chạy. Nếu phát hiện lịch sử cũ có sai account, chỉ thống kê bằng dữ liệu đã che và sửa qua kế hoạch nhập bù có checkpoint, không nới ACL để hiển thị. Nếu nguồn không chứng minh được fence sau crash, giữ trạng thái UNCERTAIN và dừng cấp lệnh để đối soát.

**Baseline local cloud Linux:** 12 bộ, 95 đạt, 1 bỏ qua đúng ca Windows Desk launcher, 1 cảnh báo Starlette. Ruff trên tệp sửa đạt. CI hai OS đang chờ chạy. Không suy ra nghiệm thu PostgreSQL/tài khoản thật từ SQLite offline.

## P0.2b — Hợp đồng typed và connector fixture chạy tiến trình riêng

**P0.2a CI [52271664616](https://github.com/longnguyen1009/citilap-auto/actions/runs/52271664616) đã đạt:** 95 Linux + 1 skip Windows launcher; 96/96 Windows, Ruff đạt. Checkout lần đầu lỗi cleanup gitlink đã có sẵn (không sửa repo data); CI chạy lại với checkout read-only chuẩn.

- `app/core/connector_contract.py`: DTO RelayLeaseCommand và RelayReceipt dùng cùng shape v1, generation là số nguyên dương nghiêm ngặt, worker ID hash phiên/UIN + nonce, đích và payload không rỗng. Bridge tạo typed command trước khi trả, fail-before-send nếu không hợp lệ; receipt vẫn do engine kiểm tra và chốt. Account có nhiều connector bật hoặc sai liên kết UIN từ chối cấp lease. Không đổi giao thức kênh hay tạo đường gửi song song.
- `tests/fixtures/p02_connector_process.py` là **fixture-only** không có network, API token, session.json hoặc thao tác kênh; chạy subprocess riêng bằng JSON stdin/stdout và SQLite journal trong tmpdir. Khóa owner một nick, persist inbound trước ACK, replay cùng ID không ghi trùng (payload khác bị từ chối), persist receipt mô phỏng trước trả ra. Không tự tái thực thi task ID khi generation khác. Process chết giữ owner marker đến khi coordinator test xác minh đúng PID đã dừng; không dùng logic marker này để dọn phiên thật.
- `tests/test_unified_inbox_p02_connector.py`: đóng/mở UI placeholder riêng vẫn có connector PID đang nhận dữ liệu; gọi API Bridge thật ở TestClient với SQLite synthetic, mất ACK inbound rồi backfill không trùng, cùng history ID/cursor Web/Desk; test command sai nick/session/đích/generation, receipt thành công đúng task, ACK mất => dùng chính engine recovery `mark_crashed_sending_tasks_uncertain`, biên nhận muộn không đổi trạng thái, không cấp thêm lease chưa rõ owner, journal còn nguyên sau restart. Test subprocess bị kill thực, từ chối chủ phiên thứ hai và khôi phục unacked sau xác minh PID. **Không phải kiểm thử đóng cửa sổ Desk native, reboot Bridge thật hoặc Zalo thật.**
- Supervisor có sẵn trong `BackgroundWorkerManager` (worker.py:2747), `ctdozlite_supervisor.py` và Mini PC split stack. Chạy 10 ca supervisor có sẵn về enrollment explicit, local-vs-relay, port/instance lock, no credentials leakage, revoke và backoff; sửa riêng test global platform mock gây WindowsPath trên Linux, không sửa launcher. Không chạy thêm một coordinator giữ cùng phiên.
- Bổ sung CI **PostgreSQL 16** ephemeral service với DB `citilap_test_inbox_p02` và schema test tạm, chỉ dữ liệu giả. Chạy test row lock single owner, takeover/STOP_ALL, deadlock sync, port registry, SSE commit inversion/rollback hole và stale unread. CI yêu cầu không skip, không kết nối DB thật. Kết quả job sẽ ghi vào PR sau khi chạy xanh.

Các hạng mục chưa đạt: phối hợp thực Rust/native managed và Bridge URI/credentials dịch vụ tối thiểu, tiến trình nền trên Mini PC với tài khoản được phép, reboot/health thực, kiểm tra P0.1 thiết bị và Gemini độc lập. Không bắt đầu P0.3/merge trước khi nghiệm thu.

**Local P0.2b:** 14 bộ, 107 đạt, 1 skip Windows-only, 1 cảnh báo Starlette; Ruff và diff check đạt.

### Bằng chứng P0.2b và P0.2c (17:18 ICT)

Run [52273386653](https://github.com/longnguyen1009/citilap-auto/actions/runs/52273386653), head 0f770dd: **108/108 Windows, 107 Linux + 1 skip Windows-only, 7/7 PostgreSQL 16 thật** trong service container, không skip. PG job đã chạy opt-in, kiểm tra XML, không dùng SQLite fallback. Không suy ra kết nối Zalo thật.

Tiếp theo dùng **nguyên Desk pinned 2fbeaf4**: CI Windows chạy sáu nhóm Rust managed_headless, durable Zalo push queue, storage isolation, single instance, REST/MCP scoped auth và Host/Client separation. Các test chạy với dữ liệu tạm và kênh giả. Build executable thực, smoke `--mode host --api-only` chỉ trên profile runner hoàn toàn rỗng với UIN/token giả tạo riêng; trạng thái cần QR, không listener/kết nối Zalo; kiểm tra 401 thiếu/sai token, 403 truy cập lịch sử chưa đăng nhập, khóa data-dir chặn tiến trình thứ hai trên cổng **khác**, stop/restart đúng PID. Không chạy lệnh QR hay login/send; không đọc folder/phiên thật. Đây là bằng chứng vỏ tiến trình native chạy độc lập, không phải nghiệm thu profile thử đã đăng nhập/đồng bộ thật trên Mini PC.

Chưa triển khai production, vẫn cần nghiệm thu trên máy thật, credential service tối thiểu và Gemini độc lập; không thay gitlink hoặc nguồn giao thức Rust.
