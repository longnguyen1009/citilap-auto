# CitiLap Auto · Kế hoạch cải tiến toàn hệ thống

**Ưu tiên cập nhật ngày 16/12/2026** — Ứng dụng nội bộ chấp nhận thời gian chờ DB hiện tại. Tạm gác tối ưu pool và mục tiêu 500 ms. Ưu tiên đúng người nhận, đúng quyền gửi, chống gửi trùng, phục hồi an toàn và bảo toàn nháp. Các mục tiêu tải bên dưới dùng làm mốc tham khảo.

Ngày 15/12/2026 · Windows · `main` tại `fc3d101`. Phạm vi gồm Bridge, web, desktop, extension và hạ tầng. Đây là khảo sát theo luồng nghiệp vụ, mã nguồn và thử nghiệm cục bộ. Chưa đo sản xuất, chưa thử kênh thật, chưa xác nhận sức tải PostgreSQL.

**Quyết định đề xuất** — Xử lý nguy cơ Redis và sai trạng thái vận hành trước. Sau đó giảm tải truy vấn, sửa luồng làm việc của Sale, mới mở rộng tự động hóa. Giữ FastAPI, Jinja, SQLAlchemy và cơ chế hàng đợi hiện tại trong vòng đầu. Chỉ thay kiến trúc nếu có số đo chứng minh cần thiết.

Đọc cùng [lộ trình CI-01…12](55-citilap-auto-roadmap.md), [kiểm chứng trước đây](57-upgrade-verification.md) và [AI Sale](58-ai-sale-autonomy-plan.md). Giữ các chức năng đã có như đối soát Săn khách V5.0, nháp, chuyển người thật, lịch chăm sóc, tư vấn dựa trên kho và phục hồi sau sự cố. Mỗi việc dưới đây cần nghiệm thu riêng.

## 1. Bằng chứng và thứ tự sửa

Đường dẫn `app/` và `tests/` tính từ `bridge/`. P0 chặn triển khai cấu hình bị ảnh hưởng. P1 xử lý trước đợt mở rộng. P2 cần số đo hoặc kiểm tra nghiệp vụ trước khi chọn giải pháp.

| ID | Quan sát và ảnh hưởng | Thay đổi nhỏ nhất và điều kiện đạt |
|---|---|---|
| P0-01 · Redis | `app/core/realtime_bus.py:77–115` chấp nhận `rediss://` nhưng bỏ thông tin giao thức và dùng TCP thường trước AUTH. Có nguy cơ truyền thông tin xác thực không mã hóa nếu dùng URL này. Chưa xác định môi trường nào đang dùng. | Chặn cấu hình này trước khi kết nối nếu chưa hỗ trợ TLS. Nếu cần Redis từ xa, dùng TLS có xác minh chứng chỉ và tên máy cho cả phát lẫn nhận. Test bằng socket giả, chứng chỉ lỗi phải dừng trước AUTH, không tự hạ xuống TCP, không ghi URL chứa mật khẩu. |
| P1-01 · Bộ kiểm tra Inbox | `tests/check_inbox_v46.mjs:71` báo `editReason is not defined`. Biến có trong `app.js:2836` nhưng thiếu ở ngữ cảnh VM. `tests/check_inbox_list_polling.py:50` tìm tên hàm, trong khi `app.js:6453` đăng ký hàm bọc ẩn danh. Hai lỗi xảy ra trước khi kiểm đủ hành vi. | Cấp fixture đúng cho lý do sửa, chờ request và thay đổi DOM thay vì tìm tên callback. Giữ ca A biến mất khỏi bộ lọc, nháp và ảnh vẫn thuộc A, đổi sang B không lẫn. Đưa cả 8 script vào lần kiểm tra phát hành. |
| P1-02 · Mất cập nhật | `app/web/static/app.js:6595–6713` ghi nhận chữ ký mới trước khi thay nội dung. Chrome giả lập vùng Tổng quan cho kết quả A, A, A, C khi máy chủ trả A, B lúc nhập, B sau khi rời ô, C. B bị bỏ qua. Lỗi tải HTML cũng có thể gây tình trạng tương tự. | Phân biệt bản đã nhận và bản đã hiển thị. Giữ bản mới nhất đang chờ, thử lại sau khi người dùng rời ô, đóng hộp thoại hoặc mạng hồi phục. Chỉ một yêu cầu đang chạy, bỏ phản hồi cũ. Ca A/B/B phải hiện B ở lượt thứ ba, không mất focus, nháp, bộ lọc hay vị trí cuộn. |
| P1-03 · Trạng thái dừng | `base.html:221–231,251–275` dựng nút và giá trị form theo STOP_ALL lúc tải trang. `app.js:6657` cập nhật chấm trạng thái. Trên fixture, đầu trang báo “Đang chạy” ngay khi worker ở Hệ thống báo “Đang tắt”. Dễ hiểu sai quyền gửi và hoạt động thực tế. | Tách “Cho phép gửi / Đã dừng”, “Worker chạy / tắt” và “Đồng bộ lần cuối”. Kiểm tra hai tab đổi cờ, ngắt mạng, form cũ. Khi trạng thái đổi phải đọc lại và xác nhận đúng ý định. Không tự bật lại. Backend luôn kiểm tra trước gửi. |
| P1-04 · Nhật ký | `app/api/routes_ui.py:1246` lấy toàn bộ AuditLog, tính token rồi cắt 30 hàng để hiển thị. `app/core/kpi.py:68` chỉ tổng hợp WORKFLOW_*. Chi phí tăng theo lịch sử. | Tách truy vấn 30 hàng mới nhất, sắp xếp ổn định theo thời gian và ID. Đọc riêng cột cần cho workflow theo lô. So khớp toàn bộ tổng token, cache, thiếu dữ liệu, trường hợp không tính phí với bản cũ. Chỉ thêm tổng hợp theo ngày nếu còn chậm. |
| P1-05 · Realtime | `routes_ops.py:3122–3252` tính trạng thái nhiều màn hình cùng lúc. `app.js:6713,6740` gọi mỗi 5 giây và khi có sự kiện. Chrome tab ẩn vẫn có lịch gọi ở cấp ứng dụng. | Giữ badge chung, chỉ tính chi tiết trang mở, gộp sự kiện, giảm poll khi SSE ổn, làm mới ngay lúc quay lại. Thử mất SSE, nhiều sự kiện cùng lúc và tab ẩn. Không cache quyền gửi hay dùng số liệu giao diện để cấp phép. |
| P1-06 · Extension | `app/api/routes_integrations.py:526` dùng GET có tác dụng nhận việc và cấp quyền gửi. Hàm nhận kind/platform nhưng không thu hẹp theo chúng. `extension/background.js:285` chỉ truyền tài khoản. Cần kiểm khả năng xử lý từng loại việc trước khi cho chạy chung. | Lập bảng tác vụ extension thực sự hỗ trợ. Chỉ nhận loại tương thích, xác định phiên sở hữu khóa, kiểm hai trình duyệt cùng tài khoản. Chuyển việc nhận task sang POST có xác thực ghi và CSRF cho phiên cookie, nâng extension đồng bộ, thử bản cũ không làm kẹt hàng đợi. |

## 2. Đo tải và giới hạn triển khai

**Đã đo** trên SQLite trong RAM, chạy cùng lúc với pytest. Gọi trực tiếp `global_realtime_state_endpoint` với schema trống, đếm bằng SQLAlchemy `before_cursor_execute`. Ba lần đều có 22 lệnh SQL. Với 50 tab hoạt động gọi đều mỗi 5 giây, riêng vòng này tương đương khoảng 10 request và 220 lệnh SQL mỗi giây nếu chi phí không đổi. Đây là phép tính, chưa phải thử tải 50 tab.

Thử riêng đoạn đọc AuditLog bằng ORM, sắp theo `created_at DESC`, gọi `summarize_ai_token_usage`. Dữ liệu giả chỉ có EVENT, details_json rỗng dạng đối tượng. Trung vị 3 lần, đơn vị ms.

| Số dòng | Đọc toàn bộ và tổng hợp | Đọc 30 dòng làm mốc so sánh |
|---:|---:|---:|
| 1.000 | 13,27 | 2,19 |
| 10.000 | 135,24 | 9,93 |
| 50.000 | 892,27 | 45,45 |

Cột cuối chỉ đo phần danh sách. Cắt lịch sử tính KPI còn 30 dòng sẽ làm sai số. Cần đo lại với tỷ lệ workflow thực tế, phân bố JSON lớn và kiểm tra chỉ mục bằng kế hoạch truy vấn.

### Kịch bản nghiệm thu tải đề xuất

1. Dùng PostgreSQL 16 riêng, dữ liệu tổng hợp, giả lập connector, trình duyệt Sale và AI. Chặn outbound thật. Ghi rõ CPU, RAM, số tiến trình, cấu hình pool, phiên bản và bộ dữ liệu.
2. Bắt đầu 5 Sale, 10.000 hội thoại, 100.000 tin. Tăng lần lượt 20 và 50 Sale, 100.000 hội thoại, 1 triệu tin, 1 triệu audit. Chạy 5 phút làm nóng, 30 phút ổn định, 2 phút tăng đột biến gấp ba, 10 phút hồi phục. Lặp ba lần. Tách số tab và số Chrome profile thực để đo RAM riêng.
3. Mô phỏng đọc Inbox, mở khách, webhook lặp hoặc đảo thứ tự, đổi chủ, lên lịch, lọc Group và thao tác giả lập gửi. Thử mất Redis, AI chậm, lỗi 429, hết lease và dừng tiến trình giữa SENDING. Đo p50/p95/p99, SQL/request, CPU, RAM, chờ pool, độ trễ sự kiện, tuổi việc lâu nhất theo Sale và số việc chưa rõ kết quả.
4. Mục tiêu ban đầu ở 20 Sale gồm p95 API trạng thái ≤ 250 ms, danh sách Inbox ≤ 500 ms, tin đã ghi DB đến giao diện ≤ 2 giây, lỗi 5xx dưới 0,5% khi tải ổn định. Không gửi trùng, sai chủ, vượt cờ dừng hoặc tự gửi lại UNCERTAIN. Chỉ công bố mức tải cao nhất đạt đủ tiêu chí cả ba lượt.

### Điểm nghẽn cần đo trước khi nâng tải

| Nơi kiểm tra | Phép thử và hướng xử lý |
|---|---|
| SSE · `app/api/routes_ops.py:3025,3075` | Inbox mở cả luồng chung và riêng. Mỗi luồng chờ `asyncio.to_thread(q.get, True, 15.0)`. Đo độ trễ khi 10/40/100 luồng cùng mở, đóng rồi kết nối lại. Kiểm số thread và subscriber sau khi đóng. Nếu chờ pool tăng, dùng hàng đợi bất đồng bộ có giới hạn và chuyển sự kiện từ thread an toàn. Khi tràn phải đọc lại trạng thái chuẩn. |
| Worker · `app/api/__init__.py:26–45`, `app/core/worker.py:605,2261,2344` | Lifespan khởi động đồng bộ và xử lý outbound. Không tăng số tiến trình web tùy ý. Đo hai tiến trình tranh cùng việc và bài toán một Sale chiếm hàng đợi. Tách quyền chạy nền, bảo đảm một chủ điều phối và khóa từng tài khoản. Chia lô có thứ tự ổn định, tránh bỏ đói Sale khác khi nhiều việc bị loại sau truy vấn. |
| AI và kho tri thức · `app/autosale/semantic_memory.py:304,420` | Truy vấn đọc toàn bộ mẫu phù hợp rồi chấm điểm. Đo ở 1.000/10.000/100.000 mẫu đã duyệt. Giảm cột đọc, đo lại chất lượng top 3 theo persona, độ trễ và RAM. Chỉ thử chỉ mục tìm kiếm khi vượt ngân sách. Giữ lọc PII, nguồn duyệt và ngăn giá cũ vào câu trả lời. |
| Đồng bộ và DB | Đo độ trễ khi backfill 7 ngày cùng webhook mới. Theo dõi checkpoint từng kênh, khóa và truy vấn chậm. Ưu tiên tin mới, giới hạn lô lịch sử, kiểm khử trùng theo ID ngoài và chống echo Chatwoot. Chỉ thêm index qua migration mới sau EXPLAIN. Không sửa 0001/0002. |
| Chrome, desktop và media | Đo RAM/profile, thời gian mở lại phiên, dung lượng ảnh và số tiến trình sau khi đóng Studio. Chỉ mở profile cần cho ca, giới hạn tải ảnh đồng thời. Không xóa profile, tệp còn tham chiếu hoặc ảnh phục vụ đối soát. Thử đóng cửa sổ giữa lúc gửi, mở lại phải bảo toàn UNCERTAIN. |

## 3. UI theo công việc của Sale

Chrome headless, HTML dựng qua FastAPI TestClient, SQLite tạm, catalog mẫu, CSS/JS thật, chặn yêu cầu mạng ngoài fixture. Kiểm tra 10 màn hình chính và đăng nhập tại 390×844, 1366×844. Không thấy tràn ngang toàn trang hoặc lỗi JavaScript chưa bắt lúc mở. Chưa kiểm chứng dữ liệu dài, cảm ứng thật, bàn phím ảo, quyền từng người và trạng thái mạng thật.

**P1-07 · Giữ đúng người nhận khi danh sách tự cập nhật.** Thử trong bộ nhớ, bổ sung `editReason` giả giúp kiểm tra V4.6 đạt. Khi đổi cách tìm timer sang 2.500 ms để chẩn đoán, kiểm tra polling dừng tiếp ở dòng 79. Với `has_more=false`, A đang có chữ và ảnh, phản hồi chỉ còn B khiến `app.js:6196` tự chọn B. Chọn lại A vẫn khôi phục được cả chữ và ảnh. Chưa thấy mất nháp vĩnh viễn hay bằng chứng gửi sai.

- Tách thay đổi bộ lọc do Sale chủ động khỏi poll nền. Khi A ra khỏi bộ lọc, giữ A với cảnh báo “Ngoài bộ lọc”, cập nhật danh sách độc lập. Nếu A mất quyền truy cập, khóa gửi và yêu cầu chọn lại.
- Kiểm cả trạng thái đang gõ, đính ảnh, gửi dở, có thêm trang, danh sách rỗng, phản hồi đến muộn và đổi chủ. Đối chiếu ID hội thoại, tài khoản, nội dung và ảnh tại lúc bấm gửi. Không tự đánh dấu B đã đọc.

| Màn hình | Desktop | Mobile |
|---|---|---|
| Tổng quan và khung chung | Đưa việc cần can thiệp lên đầu gồm khách chờ, phiên lỗi, việc chưa rõ kết quả. Mỗi số mở đúng bộ lọc. | Rút tiêu đề và mô tả dài, gom đồng bộ và giao diện vào menu. Luôn thấy nút dừng và trạng thái thực. |
| Inbox | Giữ danh sách, hội thoại và hồ sơ theo ngữ cảnh. Hiện chủ, kênh, quyền AI và tuổi tin chưa trả lời cạnh tên khách. | Tách danh sách và hội thoại thành hai màn, hồ sơ mở khi cần. Sửa “Chọn hội thoại bên trái” ở `inbox.html:259`. Nút quay lại giữ cuộn, bộ lọc và nháp. |
| Săn khách | Gom theo Sale, ưu tiên phản hồi mới và bình luận cần đối soát. Hiện bằng chứng, nguyên nhân bị chặn và bước hợp lệ. | Một thẻ mỗi cơ hội, tóm tắt ca và bộ lọc thu gọn. Giữ tiêu điểm khi bảng tự cập nhật. |
| Tài khoản và Kết nối | Phân biệt phiên Chrome, token kênh, quyền gửi, hạn mức giờ/ngày và lần đồng bộ cuối. Liên kết tới chỗ xử lý lỗi. | Tách tra cứu nhanh khỏi thao tác hàng loạt. Xác nhận rõ số tài khoản ảnh hưởng. |
| Đăng bài | So sánh bản xem trước từng Sale, tồn kho tại duyệt và trước đăng, lịch sử thay đổi. | Chia bước chọn máy, xem trước, duyệt. Lưu nháp khi quay lại. Nếu hết hàng phải dừng và nêu SKU. |
| AI Hub và Brain | Tập trung quyết định cần duyệt, nguồn và lý do từ chối. Xem thay đổi kiến thức trước khi duyệt. | Danh sách tìm kiếm trước, mở chi tiết theo nhu cầu. Đồ thị là tùy chọn. |
| Cài đặt, Hệ thống, đăng nhập | Tách cấu hình, chẩn đoán và hành động có tác động thật. Che khóa, chỉ rõ thay đổi chưa lưu, lần kiểm tra cuối và cách phục hồi. | Nhóm theo dịch vụ, lỗi cạnh trường, hiển thị rõ môi trường và mục đích nút thử. Hết phiên giữ đường quay lại an toàn. |

**Điều kiện đạt** — Kiểm 360/390/768/1366 px, zoom 200%, điều hướng Tab/Escape, focus sau modal và cập nhật nền. Nút chính có vùng chạm mục tiêu 44 px, trạng thái có chữ, lỗi được trình đọc màn hình thông báo. Kịch bản xuyên suốt gồm nhận khách, chuyển chủ, sửa nháp, báo giá, hẹn lại, chốt hoặc từ chối. Đo thời gian và số thao tác trước/sau trên cùng bộ dữ liệu.

## 4. Mở rộng chức năng theo giá trị kinh doanh

| Ưu tiên | Tận dụng phần đang có | Phạm vi giao và cách đo |
|---|---|---|
| F1 · Bàn giao ca | `hunting/cases.py`, `shift.py`, `autosale/response_sla.py`, Inbox | Một danh sách theo chủ gồm khách chờ quá hạn, việc chưa rõ kết quả, báo giá cần kiểm kho và lịch sắp đến. Mở được đúng nguồn. Thử hai Sale nhận cùng lúc, chỉ một chủ, lịch sử đổi chủ đầy đủ. Đo số khách không chủ và p90 thời gian trả lời đầu tiên. |
| F2 · Đối chiếu doanh thu | `pipeline.py`, `attribution.py`, `sales_report.py`, Market Radar | Ghép mã đơn và thực thu từ nguồn đơn được phép, trước tiên qua dữ liệu thử chỉ đọc. Giữ riêng báo giá, WON, đơn xác nhận và trả hàng. Đơn trùng, nhiều nguồn hoặc thiếu mã vào danh sách đối soát. Đo tỷ lệ ghép chắc chắn, không cộng trùng, thiếu mẫu số trả INCONCLUSIVE. |
| F3 · Theo dõi nhu cầu | `stock_watch.py`, `reverse_matching.py`, `followups.py`, `retention_and_qa.py` | Một lịch liên hệ chung hiển thị lý do, nguồn tồn kho và quyền liên hệ. Gợi ý cho Sale duyệt trước. Hủy khi khách từ chối, trả lời hoặc trạng thái không còn phù hợp. Tách lịch bán hàng khỏi hậu mãi. Thử hủy sát giờ, khách trùng kênh, kho đổi giá và mất phiên. |
| F4 · Kiểm soát AI | `ai_director.py`, `sales_coach.py`, `brain/`, `ai/client.py` | Hiện bằng chứng theo quyết định, chi phí và lý do chuyển người thật. Kiểm từng tool ở ADVISORY, SEMI_AUTO, FULL_AUTO kể cả lúc duyệt lại. So sánh trên hội thoại ẩn danh, đo lỗi sự thật, tỷ lệ Sale sửa, độ trễ và token trên một ca đủ điều kiện. Nội dung học phải được duyệt, có thể thu hồi. |
| F5 · Chất lượng kênh | `connectors/`, `core/sync.py`, `startup_sync.py`, `transport/` | Bảng theo kênh hiển thị lần nhận gần nhất, mốc đồng bộ, lỗi quyền, dữ liệu trùng và công việc chờ xác minh. Phục hồi chỉ đọc theo khoảng thiếu. Đối chiếu ID tin, bình luận, ảnh và trạng thái nhận. Không phát lại thao tác gửi. |

## 5. Trình tự triển khai

Ước lượng sơ bộ theo ngày công cho một lập trình viên, gồm viết test và tự kiểm, chưa gồm xin quyền, chuẩn bị dữ liệu thật, chờ nhà cung cấp hoặc triển khai. Lấy số đo sau mỗi đợt để điều chỉnh. Mỗi ID là một thay đổi có thể kiểm và hoàn tác riêng.

| Đợt | Ngày công | Thứ tự và điều kiện chuyển đợt |
|---|---:|---|
| A · An toàn | 4–7 | P0-01 trước. P1-01 và P1-07 cùng nghiệm thu để tránh sửa test che lỗi. Tiếp P1-02, P1-03. Kiểm P1-06 trước khi cho phép dùng extension chung với worker. Tám script đạt, hai tab thấy đúng trạng thái, không tự đổi người nhận. |
| B · Sức tải | 5–9 | Dựng bài đo, sửa P1-04 rồi P1-05. Đo lại trước khi chỉnh SSE, pool hoặc index. Nếu chưa đạt 20 Sale, chọn đúng điểm nghẽn lớn nhất cho đợt tiếp. |
| C · Ca bán hàng | 6–10 | Khung chung, Inbox, Săn khách, Tài khoản và F1. Đo thao tác ở hai kích thước, thử đổi ca và mất mạng. Tiếp tục các màn phụ theo mục 3. |
| D · Doanh thu và chăm sóc | 7–12 | F2 trước F3. Chỉ tích hợp nguồn đơn sau khi chốt quy tắc ghép và xử lý hoàn trả. Có thể dừng ở chế độ chỉ đọc nếu nguồn chưa đủ. |
| E · AI và vận hành | 5–10 | F4, F5, diễn tập phục hồi và đo tải bền. Chỉ tăng quyền AI sau khi có kiểm chứng từng công cụ và được cho phép. |

### Cổng nghiệm thu chung

- **Gửi** — Luôn kiểm STOP_ALL, Active Hours, ACTIVE, stop_flag, quyền hội thoại, opt-out và HUMAN_ACTIVE trước tác động. Giữ AccountLock và generation, idempotency và thứ tự khóa. Đã vào SENDING mà không có kết quả chắc chắn phải chuyển UNCERTAIN để đối soát. Kiểm cả webhook, đường HTTP trực tiếp, phê duyệt Director, lịch nền và extension.
- **Sự thật** — Mọi giá, cấu hình, pin và CON_HANG từ CatalogAdapter. Tính trả góp bằng logic xác định. Kiểm lại trước gửi, thiếu dữ liệu chuyển Sale. Không dùng kiến thức học được làm nguồn xác nhận tồn.
- **Quyền và riêng tư** — Token trống phải trả 503 cho admin, form POST kiểm CSRF, redirect đúng danh sách, webhook kiểm nguồn. Không ghi bí mật, PII hay ảnh khách vào log đo tải. Kiểm quyền thư mục dữ liệu Brain, media, backup và profile.
- **Hạ tầng** — Soát phiên bản và tương thích image ở `infra/docker-compose.yml`, cổng loopback, tuyến tunnel và healthcheck. Diễn tập `infra/backup/manage_ops.ps1` trên cụm cô lập với dữ liệu giả. Xác nhận STOP_ALL, QUARANTINED_RESTORE, không tự chạy việc cũ. Kiểm riêng phục hồi Brain, media và cấu hình ngoài PostgreSQL. Ghi thời gian phục hồi và mốc dữ liệu khôi phục được.
- **Phát hành** — Chạy Windows và Linux, SQLite offline rồi PostgreSQL thử riêng. Tách migration mới khỏi thay đổi UI. Triển khai thử chỉ khi được phép, bắt đầu SHADOW và HUMAN_ONLY. Nếu sai giá, có gửi trùng, sai chủ hoặc bỏ qua cờ dừng, dừng gửi ngay, giữ nhật ký và đối soát trước khi khôi phục. Nếu lỗi hiệu năng, quay lại phiên bản đã đo ổn định, giữ nguyên dữ liệu và hàng đợi.

## 6. Biên bản kiểm thử tại mốc khảo sát

| Kiểm tra | Kết quả |
|---|---|
| Pytest toàn bộ | 956 đạt, 28 bỏ qua, 1 cảnh báo, 21 subtest đạt, 628,60 giây. Không tính ca bỏ qua là đạt. Có ca mô phỏng 100 khách đồng thời, chưa đại diện cho tải toàn hệ thống. |
| CI-04F | Chạy riêng 12/12 đạt. Không mở lại lỗi định tuyến cũ. |
| Ruff, Mypy, Node | Ruff đạt, Mypy đạt 97 tệp nguồn. Kiểm cú pháp 4 JS web và 8 JS extension đạt. |
| Sáu script Node và hai script Chrome độc lập | 6/8 đạt trên mã gốc. Hai lỗi tại P1-01, chẩn đoán thêm tại P1-07. Không thay mã nguồn hay fixture trong repo. |

Chạy lại từ `bridge/` bằng PowerShell. Hai kiểm tra cuối dùng Chrome cục bộ với mạng bị chặn trong fixture. Đọc kết quả từng lệnh vì đây là các kiểm tra độc lập.

```powershell
uv run --offline --frozen pytest -q --tb=short --durations=5 -rs
uv run --offline --frozen pytest -q tests/test_ci04f_connector_routing.py
uv run --offline --frozen ruff check app tests
uv run --offline --frozen mypy app
Get-ChildItem app/web/static/*.js,../extension/*.js | ForEach-Object { node --check $_.FullName }
Get-ChildItem tests/check*.mjs | ForEach-Object { node $_.FullName; "$($_.Name) exit=$LASTEXITCODE" }
uv run --offline --frozen python tests/check_inbox_list_polling.py
uv run --offline --frozen python tests/check_inbox_draft_recovery.py
uv run --offline --frozen python tests/check_realtime_state.py
```

## 7. Triển khai cục bộ đợt đầu · 15/12/2026

Các số ở mục 1–3 và 6 là mốc trước sửa. Phần này ghi thay đổi trên cây làm việc sau khảo sát.

| Mục | Đã làm | Còn cần xác minh |
|---|---|---|
| P0-01 | Redis TLS dùng kho chứng chỉ mặc định của hệ điều hành, xác minh tên máy trước AUTH. Lỗi chứng chỉ đóng socket, không hạ cấp. | Đã thử socket giả. Cần thử chứng chỉ và đường truyền Redis của môi trường triển khai. |
| P1-01, P1-07 | Sửa fixture V4.6 và polling. Giữ khách đang soạn khi danh sách nền đổi, hiện “Ngoài bộ lọc”. Khi tải tin gặp 401/403/404, khóa gửi đến khi tải lại thành công. | Chrome giả lập đã thử mất quyền, phục hồi nháp và ảnh, đổi khách, phản hồi sai thứ tự. Chưa thử kênh thật. |
| P1-02, P1-03 | Chỉ ghi nhận bản đã hiển thị thành công. Tránh poll chung chồng nhau, ngừng khi ẩn tab, tải khi quay lại. Tách trạng thái gửi và worker. Kiểm phiên bản khi bật lại dưới khóa DB, giữ quyền dừng khẩn cấp. | Đã thử hai tab Chrome với TestClient và SQLite tạm. Đã kiểm hai phiên PostgreSQL khi yêu cầu dừng lặp lại làm mất hiệu lực xác nhận cũ. |
| P1-06 | Nhận việc qua POST, giới hạn bình luận và DM cá nhân đúng luồng, mỗi lượt có chủ khóa riêng. Kết quả bắt buộc mang chủ khóa và cả hai generation. | Cập nhật Bridge và extension cùng đợt. Bản cũ gọi GET sẽ nhận 405. Cần kiểm đầu cuối trên hai profile thử được phép. |
| P1-04, P1-05 | Lấy 30 dòng gần nhất, đọc workflow theo lô 500, giữ lịch sử token. API realtime chọn phạm vi theo trang. Mặc định vẫn trả đủ chữ ký. | Chưa đo tải bền hoặc giảm nhịp poll theo chất lượng SSE. |
| UI | Thu gọn thanh đầu mobile, giữ nút dừng, sửa tràn ngang thẻ tài khoản. Đã mở 11 trang ở 360/390/768/1366 px bằng Chrome fixture. | Chưa thử thiết bị thật, zoom và bàn phím ảo. |

**Phạm vi kiểm thử** — Lượt pytest toàn bộ sau sửa an toàn đạt 957 ca, 21 subtest, 28 ca PostgreSQL bỏ qua và 1 cảnh báo Starlette. Trong lúc chạy có thay đổi tiếp về truy vấn và giao diện. Đã chạy riêng 60 ca liên quan API, KPI và realtime cùng 24 ca extension, Redis và định tuyến sau sửa. Cả 9 script JS/Chrome, Ruff, Mypy và kiểm cú pháp JS đạt.

PostgreSQL 16 trong Docker tạm, cổng ngẫu nhiên trên loopback, dữ liệu thử trong RAM. Bốn tệp chứa 28 ca bị bỏ qua đã chạy đủ 39 ca đạt. Ca mới `test_pg_stale_resume_after_second_stop` chạy riêng cũng đạt. Các lượt có phần giao nhau, không cộng dồn. Chưa thử tải bền 20/50 Sale.

**Đo lại** trên SQLite trong RAM. Số lệnh SQL ở schema trống giảm từ 22 xuống 16 khi yêu cầu đầy đủ, 14 cho Tổng quan, 8 cho Đăng bài hoặc AI Hub, 6 cho Tài khoản hoặc Hệ thống, 5 khi chỉ cần huy hiệu. Không bao gồm các API riêng của từng trang.

| 50.000 dòng audit, trung vị 3 lượt cùng phiên đo | Đọc toàn bộ | Danh sách giới hạn và tổng hợp workflow |
|---|---:|---:|
| Chỉ sự kiện vận hành | 1.026,24 ms | 52,58 ms |
| 10% workflow có số liệu | 1.059,96 ms | 158,22 ms |

Ca 10% kiểm đủ 5.000 workflow, 75.000 token đầu vào, 35.000 đầu ra, 20.000 token cache ở cả hai cách. Đây là thời gian đoạn truy vấn và tính tổng, không phải thời gian tải trang hay năng lực sản xuất.

**Trước phát hành** — Chờ xử lý xong việc đang gửi, đối soát UNCERTAIN, giữ STOP_ALL khi cập nhật. Tải lại các tab quản trị và extension để nhận hợp đồng mới. Nếu phải quay lui, quay lui đồng bộ hai thành phần, không khôi phục tự động hàng đợi hoặc bật gửi. Chưa đổi schema hay triển khai dịch vụ.

## 8. Đợt B · SSE, worker và tải danh sách Inbox

- Hai luồng SSE dùng hàng đợi giới hạn 64/128 sự kiện. Luồng nhận chờ bất đồng bộ, luồng phát đánh thức khi hàng đợi chuyển từ rỗng sang có tin. Giữ API đồng bộ cho Zalo. Tràn hàng đợi phát `resync` để đọc lại dữ liệu. Ngắt kết nối hủy đăng ký. Inbox gom sự kiện trong 40 ms, kiểm lại mỗi 10 giây khi SSE hoạt động và mỗi 2,5 giây khi mất kết nối.
- Worker đọc theo lô 128 hàng, chỉ lấy trường cần dùng. Lượt `prepare_only` dừng khi đủ hội thoại hợp lệ sau lọc, không cắt trước khi loại việc trùng, sai kênh hoặc ngoài giờ. Lượt gửi đầy đủ vẫn duyệt toàn bộ việc hợp lệ. Không đổi hạn mức gửi hoặc cách xử lý UNCERTAIN.
- Trang Inbox và API danh sách đọc thời hạn AI nhường Sale bằng một truy vấn theo lô. Tổng SQL cho 60 hội thoại giảm từ 74 xuống 15. Đường kiểm tra từng hội thoại khi xử lý nghiệp vụ giữ nguyên.

**Đo cục bộ** — Với 5/20/50 tab giả lập, mỗi tab mở hai trình phát SSE trực tiếp. Trước sửa, việc kiểm tra trên executor bị chặn quá 200 ms ở 20 và 50 tab. Sau sửa, không bị chặn ở cả ba mức, số đăng ký sau đóng bằng 0. Chưa tính mạng và trình duyệt. Với SQLite tạm, 10.000 tác vụ và AI giả lập, trung vị ba lượt chuẩn bị 16 hội thoại giảm từ 537,95 xuống 144,92 ms. Đỉnh cấp phát Python đo riêng bằng tracemalloc giảm từ 28,8 xuống 0,31 MiB.

**Thử tải ngắn trên PostgreSQL 16** — Docker tạm, 10.000 hội thoại cá nhân, 100.000 tin, một tài khoản, pool 6 kết nối và tối đa 4 kết nối bổ sung. Gọi trực tiếp hàm API theo đợt đồng thời, mỗi yêu cầu có session riêng. Đơn vị ms, p95 từng lượt sau làm nóng. Không bao gồm HTTP, đăng nhập, render hoặc dịch vụ AI.

| Yêu cầu đồng thời | Danh sách trước sửa, một lượt | Danh sách sau sửa, ba lượt | Huy hiệu sau sửa, ba lượt |
|---:|---:|---:|---:|
| 5 | 192 | 178 / 171 / 145 | 58 / 30 / 30 |
| 20 | 712 | 577 / 609 / 574 | 116 / 103 / 121 |
| 50 | 1.751 | 1.393 / 1.170 / 1.161 | 252 / 260 / 280 |

**Chưa đạt mục tiêu 500 ms ở 20 yêu cầu đồng thời.** Chỉ mục thử trên bảng messages giúp một truy vấn riêng nhưng chưa cải thiện ổn định toàn danh sách. Gộp đếm và lấy tin cuối bằng hàm cửa sổ cũng chưa đạt. Không giữ hai thử nghiệm, không thêm migration. Bước tiếp theo đo riêng thời gian chờ pool và truy vấn xếp hạng theo tin mới nhất trên dữ liệu nhiều tài khoản trước khi thử tải bền.

Các kiểm tra chạy lại nằm trong `tests/test_realtime_omnichannel_and_preapproved_post.py`, `tests/test_token_optimized_parallel_architecture.py`, `tests/test_javis_inbox_integration.py`, `tests/check_inbox_list_polling.py` và `tests/check_realtime_state.py`. Chạy cùng nhóm Zalo để kiểm tra tương thích với bên đọc sự kiện đồng bộ.

## 9. Đợt B và C · Inbox nhiều tài khoản và màn hình hẹp

**Danh sách 60 hội thoại** giảm từ 15 xuống 10 câu SQL. Gộp đếm tin và lấy thời điểm tin cuối, dùng ID giảm dần khi trùng giờ. Truy vấn nhãn, trạng thái và SLA sau phân trang để khách có nhiều nhãn vẫn chiếm một vị trí. Lọc tài khoản kết nối tạm dừng ngay trong SQL. Chỉ ghi nhớ sự tồn tại của bảng trạng thái trong phiên DB.

**Đo PostgreSQL 16 cục bộ** với 20 tài khoản, 10.000 hội thoại cá nhân, 100.000 tin, pool 6 + 4. Mỗi lượt gọi đồng thời 20 lần trực tiếp hàm API, mỗi lần dùng phiên riêng. Bảng ghi p95 từng lượt sau làm nóng, đơn vị ms. Dữ liệu khác mục 8 nên chỉ so sánh trong bảng này.

| Phạm vi | Trước | Sau | Chờ kết nối sau sửa |
|---|---:|---:|---:|
| Lọc một Sale | 831 / 878 / 851 | 694 / 580 / 580 | 367 / 230 / 369 |
| Tất cả | 902 / 845 / 974 | 788 / 769 / 639 | 425 / 472 / 350 |

Chưa đạt 500 ms. Thời gian chờ kết nối nằm trong tổng thời gian, các phân vị không cộng dồn. Tiếp theo đo thời gian giữ kết nối và lượng dữ liệu tài khoản tải mỗi lần làm mới. Chưa tăng pool, chưa đo tải bền qua HTTP.

**Inbox ở chiều rộng tối đa 760 px** hiển thị riêng danh sách, chat và hồ sơ. Quay lại giữ nháp, vị trí cuộn và tiêu điểm. Liên kết có tài khoản và hội thoại mở thẳng chat. Phản hồi đến muộn khi đã quay lại danh sách không đánh dấu đã đọc.

Từ `bridge/`, chạy `uv run --offline --frozen python tests/check_inbox_mobile.py`. Chrome headless dùng HTML thật, dữ liệu thử và API giả lập ở 360, 390, 760 và 1366 px. Chưa kiểm tra bàn phím ảo trên thiết bị thật.

## 10. Nhắn riêng từ bình luận Fanpage · 16/12/2026

Một luồng bình luận có thể chứa nhiều tác giả. Trước đây, API lấy bình luận mới nhất lúc gửi, còn nháp mất chế độ riêng tư khi đổi hội thoại. Yêu cầu nhắn riêng vào sai loại hội thoại cũng có thể đi qua luồng trả lời thường.

- Inbox hiển thị trích đoạn bình luận, lưu mã tin cùng nháp và giữ chế độ khi đổi khách hoặc tải lại. Nháp Fanpage cũ thiếu chế độ cần chọn lại. Nhấn Enter, nút gửi và gửi bằng biểu mẫu đi cùng một luồng.
- API yêu cầu `private_target_id` là ID nội bộ của bình luận khách mới nhất cho `reply_mode=private_reply`. Máy khách cũ cần tải lại trang. Chặn sai hội thoại, sai tài khoản hoặc Page, ảnh đính kèm và tin quá 1.900 ký tự. Nếu bình luận mới đến, kiểm tra tác giả trước khi chọn lại.
- Khóa tài khoản theo thế hệ. Ghi tác vụ SENDING theo tài khoản và mã bình luận ngoài trước khi gọi Meta. Chỉ cho thử lại thủ công khi FAILED. Khi timeout, lỗi máy chủ hoặc thiếu mã xác nhận, kiểm tra Messenger trước khi đối soát UNCERTAIN. Không gửi lại tự động. Chống trùng áp dụng cho tác vụ từ bản sửa này, chưa đối soát hồi tố tin cũ.
- Hai phiên PostgreSQL tạm gửi đồng thời cùng bình luận, giả lập timeout. Chỉ một lần gọi connector, khóa được nhả, tác vụ UNCERTAIN, lần gửi tiếp bị chặn. Kiểm tra tại `tests/test_postgres_concurrency.py::test_pg_private_reply_single_attempt_after_timeout`. Chrome, API và Meta giả lập được kiểm tra trong `tests/check_inbox_mobile.py`, `tests/test_javis_inbox_integration.py` và `tests/test_connectors_meta_zalo.py`.

Tiếp theo kiểm tra tranh chấp giữa Sale và AI khi chuyển quyền hội thoại, cùng khả năng đối soát tin chưa rõ kết quả sau khởi động lại. Chưa thử gửi thật.

## 11. Chuyển quyền và đối soát sau sự cố · 16/12/2026

- Inbox gửi `expected_handoff_version` theo chế độ đang hiển thị. Nếu tab khác đã đổi quyền, API trả 409. Thanh chế độ tải lại dữ liệu và chờ Sale quyết định, không tự lặp thao tác. Tab mở trước bản cập nhật cần tải lại.
- Sale tiếp quản sẽ hủy tác vụ AI đang chờ hoặc đã nhận nhưng chưa gửi, đồng thời cập nhật bản ghi gửi tương ứng. Tin đã vào SENDING có thể vẫn tới khách. Inbox cảnh báo nếu còn tin đang gửi, chưa rõ kết quả hoặc bị cách ly sau khôi phục. Kiểm tra kênh gốc trước khi gửi thêm.
- Khi phục hồi, bản ghi gửi còn queued hoặc sending của tác vụ UNCERTAIN chuyển sang uncertain. Lệnh hủy thủ công chỉ có hiệu lực nếu tác vụ vẫn ở PENDING hoặc LEASED tại lúc ghi.
- Tổng quan và Hệ thống dùng chung biểu mẫu đối soát. Mở đúng hội thoại, đối chiếu kênh gốc rồi chọn kết quả. API kiểm tra `expected_status` và `expected_generation`, chặn ghi đè kết quả đã xác nhận, cập nhật tác vụ và bản ghi gửi cùng nhật ký trong một giao dịch. Không tự gửi lại.
- Kiểm tra tranh chấp trên PostgreSQL 16 tạm với hai phiên lưu kết quả trái ngược. Một phiên thành công, phiên còn lại nhận 409. Kiểm tra Chrome với dữ liệu giả, API nội bộ và JavaScript. Chưa kiểm chứng giao nhận trên kênh thật.

## 12. Độ chính xác của AI tư vấn Inbox · 16/12/2026

- Giá bán phải khớp máy còn hàng. Chặn trường hợp dùng nhãn giá bán trước số tiền lấy từ ngân sách khách, báo giá cũ hoặc khoản trả góp. Nếu khách thay đổi số tiền qua nhiều lượt, chỉ lượt gần nhất có số tiền được dùng để đối chiếu ngân sách.
- Đối chiếu thông số theo linh kiện và đơn vị của SKU. Chặn đảo RAM với SSD, đổi GB thành TB, lấy số dung lượng làm tần số màn hình, tách số khỏi tên linh kiện và mượn giá của mã khác trong danh mục AI đã xem.
- Kiểm tra cả cụm từ mô tả tồn trong câu trả lời. Khi nêu nhiều máy, cụm chỉ tồn phải nằm trong đoạn dẫn nguồn tương ứng. Nếu lỗi, AI có một lượt tự sửa. Nội dung vẫn sai sẽ bị chặn.
- Khi nhận ra yêu cầu bắt đầu lại hoặc mua cho người khác trong tin gần đây, loại lịch sử trước mốc đó, hồ sơ cũ và báo giá cũ khỏi yêu cầu AI, đồng thời tắt công cụ đọc thêm lịch sử trong lượt này. Giữ chỉ dẫn Sale, chế độ duyệt và dữ liệu gốc. Đây là giới hạn ngữ cảnh theo lượt, không thay thế tính năng đặt lại bộ nhớ lâu dài.
- Kiểm thử tại `bridge/tests/test_inbox_v52.py` bằng AI giả lập. Thay từng trường trong CSV ngay trước khi gửi, cả bốn ca đều dừng ở `BLOCKED_CATALOG_CHANGED`. Bao gồm đổi giá, đổi cấu hình, hết hàng từ CON_HANG và hết hàng từ SAP_VE. Chưa đo chất lượng hội thoại trên dịch vụ thật. Cách diễn đạt ngoài mẫu nhận diện vẫn cần Sale kiểm tra.

## 13. Ghi nhớ nhu cầu và bàn giao cho Sale · 16/12/2026

- Bổ sung tối đa 8 tin khách gần nhất, mỗi tin tối đa 400 ký tự kể cả tiêu đề. Lọc theo tài khoản, hội thoại và mốc đặt lại, ẩn thông tin riêng tư, bỏ tin đã có trong đoạn chat gần đây. Ưu tiên lời đính chính. Thẻ Sale tích lũy nhiều mục đích sử dụng và bỏ nhu cầu khách đã phủ định.
- AI tự đánh giá khách đang tham khảo, muốn mua hoặc chưa rõ. Sau khi soạn, kiểm tra một số cách hỏi lặp về ngân sách, mục đích, mẫu máy, RAM và SSD. Nếu AI đã nhận định khách đang tham khảo, chặn lời thúc chốt, đặt cọc hoặc xin số kể cả khi AI đổi nhãn trong lượt sửa.
- Nếu cần shop xác minh, AI có thể chuyển Sale ngay. Với lượt Inbox tự động hoặc tạo nháp không có chỉ dẫn riêng, khi hết lượt sửa mà vẫn sai căn cứ về máy, chuyển sang `WAITING_HUMAN`, đánh dấu chưa đọc, ghi lý do và không gửi câu sai. Lỗi nhà cung cấp hoặc câu hỏi lặp không tự kích hoạt bàn giao.
- Kiểm thử offline với AI giả lập. Bộ mở rộng đạt 326 ca. Sau khi bổ sung hai ca và giữ nhãn tham khảo qua lượt sửa, chạy lại riêng `test_inbox_v52.py` đạt 48 ca. Khả năng nhận ra ý định còn phụ thuộc mô hình và cách khách diễn đạt.
