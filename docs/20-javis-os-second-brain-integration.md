# Phân tích, Bóc tách & Tích hợp Javis OS Second Brain vào CitiLap Auto

> **Nguồn tham khảo & Giấy phép:** [blogminhquy/javis-os](https://github.com/blogminhquy/javis-os) — **MIT License** (`Copyright (c) 2026 Nguyễn Minh Quý`). Ghi nhận đầy đủ bản quyền tại `bridge/THIRD_PARTY_NOTICES.md`.

---

## 1. Bóc tách Kiến trúc Javis OS & Mức độ Phù hợp với CitiLap Auto

| Phân hệ trong Javis OS | Bản chất kỹ thuật | Áp dụng vào CitiLap Auto |
| --- | --- | --- |
| **Second Brain Vault** (`memory/`, `sources/`, `wiki/`, `skills/`, `agents/`) | Kho Markdown phẳng tương thích Obsidian, đa bộ não (`brains/`), nén `MEMORY.md` theo trần ký tự | **Đã copy & tích hợp hoàn chỉnh** (`app/brain/vault.py`), khởi tạo sẵn bộ chính sách & kịch bản bán laptop CitiLap |
| **Knowledge Graph** (`graph_builder.py` + `graph.js` + `force-graph`) | Quét `[[wikilink]]` (lọc bỏ code block), cache mtime+size + ETag 304, 2D Canvas offline có hover synapse & Timelapse | **Đã copy & tích hợp hoàn chỉnh** (`app/brain/graph_builder.py`, `static/vendor/force-graph-1.51.4.min.js`, `static/brain_graph.js`) |
| **Git Safety Net & 1-Tap Undo** (`git_brain.py`) | `BrainLock` đa nền tảng (`msvcrt`/`fcntl`), `.gitignore` allowlist chỉ commit text, `commit_paths` chọn lọc, `revert_last_learn` 1 chạm | **Đã copy & tích hợp hoàn chỉnh** (`app/brain/git_brain.py`) |
| **Safe Self-Learning + Curator Wiki LINT + INGEST + Golden Sale Miner** (`learner.py`) | Extractor chỉ-đọc → Python tin cậy ghi file, quét secret, chặn prompt-injection, chống self-poisoning (`assistant`-only → `_open-questions.md`), Curator chỉ đề xuất | **Đã nâng cấp chuyên sâu cho CitiLap** (`app/brain/learner.py`): tích hợp **Truth Guardrail** (`redact_pii` + `strip_historical_prices`), bộ **Golden Human-Sale Miner** (`mine_golden_sales_exemplars`) tự động khai thác các cặp hỏi-đáp thực chiến của Sale thật (ưu tiên đơn `WON`) nạp vào `kb_examples` + `wiki/Tinh-hoa-Sale-Thuc-chien.md`, và `BrainLock` bảo vệ `revert_last_learn` |
| **Skills Router & Persona Playbooks** (`skills.py`, `vault.py`) | `skills/<slug>/SKILL.md` + `agents/sale_1..5.md`, bật/tắt qua `.disabled/`, trần mô tả 150 ký tự, bộ nhớ đệm mtime + lọc bỏ fact `superseded_by` | **Đã nối toàn diện vào cả `AISalesDirector`, `StatelessAIOrchestrator` và `MessengerAIConsultant`**: định tuyến tự động `match_relevant_skills`, nạp giọng văn từng chuyên viên Sale (`sale_1..5`) và tách riêng kho mẫu `task_type="chat"` tự nhiên cho Messenger Inbox |
| **Customer Profile Memory** (`customer_profiles.py`) | Tóm tắt hồ sơ khách dài hạn từ hội thoại, chống injection bằng tag rào, bảo toàn `[Ghi chú Chủ shop]` không bị ghi đè khi auto-refresh | **Đã nối trực tiếp vào `MessengerAIConsultant` & luồng gửi Messenger**: tự động nhận diện giai đoạn tư vấn (Sales Stage), các mã SKU đã chào và giữ nguyên ghi chú tay của chủ shop |
| **AI Tool-Use Integration** | MCP Hub gọi tool Second Brain | **Đã tích hợp trực tiếp vào `AISalesDirector`** (`search_second_brain`, `remember_to_second_brain`, `run_brain_learning_or_curator`) + bơm `MEMORY.md` vào prompt |
| **Meta Fanpage, Messenger & Ads** (`messenger_oauth`, `messenger_setup`, `meta-pages-graph`, `meta-ads-graph`) | OAuth 1-click, đổi Page token vĩnh viễn, kiểm tra/sửa Webhook, nhận Messenger + Bình luận Fanpage, đọc Meta Ads chỉ đọc | **Đã copy & tích hợp hoàn chỉnh** (`app/connectors/meta_graph.py`, `routes_connections.py`, `/connections?tab=meta|ads`, `/api/webhooks/meta`) + 4 tool mới cho `AISalesDirector` |
| **Zalo Agent MCP (`javis-zalo`)** (`zalo_login`, `zalo_cli`, `winproc`, `secrets_store`) | Quét QR nhiều nick Zalo cô lập từng thư mục `HOME`, chống quét trùng `ownId`, chạy thẳng `node npx-cli.js` an toàn Windows, nhập tin về Hộp chat | **Đã copy & tích hợp hoàn chỉnh** (`app/connectors/zalo_mcp.py`, `/connections?tab=zalo`) + 2 tool mới cho `AISalesDirector`, tôn trọng `STOP_ALL` |
| **Các phần KHÔNG copy vì không hợp domain** | Subscription CLI wrapper (`claude`/`codex` cá nhân), Voice Call TTS, Terminal PTY | Giữ nguyên kiến trúc **9Router + Playwright Multi-Sale + Chatwoot + Truth Guardrail** chuyên biệt cho bán lẻ laptop CitiLap để tránh rủi ro khóa tài khoản subscription và bảo vệ chốt `STOP_ALL` |

---

## 2. Sơ đồ Luồng Hoạt động Second Brain trong CitiLap Auto

```text
Tài liệu SOP / Hội thoại Inbox / Bài Group CitiLap
        │
        ▼ (1) Lọc an toàn: secret_hits + sanitize_source + redact_pii + strip_historical_prices
   [Extractor Chỉ-đọc (9Router LLM / Offline Heuristic)]
        │  trả JSON Manifest
        ▼ (2) Trusted Python Promoter (dưới BrainLock)
   ┌──────────────────────────────────────────────────────┐
   │  data/brains/<Brain Name>/                           │
   │  ├── memory/MEMORY.md + memory/facts/*.md            │
   │  ├── sources/*.md           (INGEST gốc)             │
   │  ├── wiki/*.md + index.md + _open-questions.md       │
   │  ├── skills/<slug>/SKILL.md (+ .disabled/)           │
   │  ├── agents/<slug>.md                                │
   │  └── Javis/learn-log/YYYY-MM-DD.md                   │
   └──────────────────────────────────────────────────────┘
        │  (3) Git commit chọn lọc (`learn:` / `curator:`) → Undo 1 chạm
        ├──► Web UI `/brain` (Đồ thị tri thức Force-Graph, Trình soạn, Tự học, Curator, Skills, Hồ sơ khách)
        └──► `AISalesDirector` (tự tra cứu, ghi nhớ và kích hoạt Curator)
```

---

## 3. Hướng dẫn Vận hành Nhanh

1. Mở Web UI CitiLap Auto và chọn mục **Bộ não** (`/brain`) trên thanh điều hướng bên trái.
2. **Tab Đồ thị tri thức**: Rê chuột vào node để rọi sáng mạng `[[wikilink]]`, bấm **Timelapse** để xem quá trình phát triển bộ não, bấm trực tiếp vào bất kỳ node nào để mở trình soạn Markdown tại chỗ.
3. **Tab Tệp tin & INGEST**: Duyệt cây thư mục Vault, sửa file `.md` hoặc dán tài liệu SOP/kinh nghiệm vào khung **INGEST** để hệ thống tự lọc PII/giá cũ, lưu `sources/` và chưng cất sang `wiki/`.
4. **Tab Tự học & Curator**: Chọn chế độ `dry-run` / `suggest` / `auto`, gõ *"Ghi nhớ: ..."* hoặc bấm **▶ Học ngay** để chưng cất từ hội thoại CitiLap, bấm **Curator & Soát lỗi Wiki LINT** để kiểm tra link gãy/mồ côi/mâu thuẫn, hoặc bấm **↶ Hoàn tác lần học gần nhất** để `git revert` tức thì.
5. **Tab Kỹ năng & Hồ sơ khách hàng**: Bật/tắt các playbook `SKILL.md` và cập nhật hồ sơ tóm tắt từng khách hàng từ lịch sử Messenger/Inbox.

## 5. Trang Kết nối Đa Kênh (`/connections`): Meta, Zalo Agent MCP & Pancake Hội thoại

Kế thừa kiến trúc Connector Hub + phân quyền cứng từ Javis OS (MIT):

1. **Meta Fanpage & Messenger (`app/connectors/meta_graph.py`)**: OAuth 1-chạm hoặc dán token (tự nâng lên Page Token vĩnh viễn), kiểm tra sức khỏe 5 mục + Sửa tự động, Webhook `/api/webhooks/meta` (xác thực HMAC-SHA256, `is_echo` khóa `HUMAN_ACTIVE`), và 4 tool cho AI Giám đốc.
2. **Meta Ads — Chỉ đọc**: Đọc chi tiêu, CTR, CPC, CPM & chiến dịch (chỉ GET, không tiêu tiền).
3. **Zalo Agent MCP (`app/connectors/zalo_mcp.py`)**: Quét QR đa tài khoản Sale với `HOME` cô lập, chống quét trùng `ownId`, đồng bộ tin về Hộp chat và gửi tin tuân thủ `STOP_ALL`.
4. **Pancake Hội thoại (`app/connectors/pancake_chat.py`)**: Kết nối `pages.fm` Public API v1/v2 (dán `Page Access Token` hoặc quét danh sách Trang từ `User Access Token`), lưu mã hóa Fernet, mặc định mức **Chỉ đọc**, đồng bộ 1 chạm về **Hộp chat CitiLap** + **Hồ sơ khách Second Brain** + tự động nạp **Pancake KB** (lọc PII & giá lịch sử), nhận Webhook `/api/webhooks/pancake` (fail-closed) và cấp 4 tool cho **AI Giám đốc** (`pancake_list_conversations`, `pancake_read_messages`, `pancake_sync_inbox_and_kb`, `pancake_reply_safe`).
