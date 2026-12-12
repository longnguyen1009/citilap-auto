# CI-04A — chọn việc hoàn thiện tiếp theo từ tính năng đang có

Chỉ bắt đầu khi docs/38 chỉ định CI-04A. Đợt này audit-only trong lúc Codex chạy full suite source đã chốt; không sửa source/tests để giữ kết quả kiểm thử có giá trị.

1. Đọc backlog docs/37 và code/test hiện tại; tập trung Inbox, phối hợp Sale, CRM/pipeline, follow-up và dashboard. Không đọc .env/credentials/DB vận hành, không gọi mạng thật hoặc dùng browser khách.
2. Chọn tối đa 5 việc kế tiếp có giá trị sử dụng rõ, xếp ưu tiên. Mỗi việc cần: người dùng gặp gì, entrypoint/file/hàm, bằng chứng source hoặc repro offline, phần đã có cần tái dùng, phạm vi diff nhỏ, tiêu chí nghiệm thu, giới hạn chưa live. Không gọi tính năng đã đủ là còn thiếu; không bịa bug từ suy đoán.
3. Lỗi an toàn/chống mất dữ liệu thực sự, kể cả outbound API ngoài Director chưa qua lock/fencing, luôn ưu tiên trước UX/tính năng mới. CI-02A/CI-02B chỉ là các scope đã sửa, chưa chứng minh mọi outbound đều an toàn. Không tự bật worker hoặc gửi thử.
4. Có thể chạy check offline nhỏ qua mocks/fixtures TEMP hiện có để xác nhận, nhưng không full suite/dependency mới và không tạo test đỏ trong source ở lượt audit; ghi repro đề xuất để Codex thêm trước task sửa. Không đoán live readiness từ source.
5. Ghi RECEIVED CI-04A, kết quả audit gọn vào `docs/43-next-feature-audit.md`, READY_FOR_REVIEW CI-04A trong docs/39, rồi dừng. Codex chọn và giao riêng đúng một việc tiếp, không tự nhận triển khai.

Giữ dirty work, không source/test/config/secrets/runtime DB/worker/STOP/account flags/live sends/restart/deploy/commit/push/migration/subagent. Bằng chứng read-only/offline phải nói đúng mức xác minh.
