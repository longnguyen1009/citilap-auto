# 65 — Mini PC LAN Sync, Security, Backup & Desk-Bridge Protocol Contract

> **Scope:** Phase 1B backend & operations guide for deploying **CitiLap Bridge** on a dedicated local mini PC server serving multiple **CitiLap Desk** clients on the office LAN.
> **Baseline migrations:** `0001_baseline_schema.py` and `0002_ai_usage_nullable.py` remain frozen; the durable sync event table (`desk_sync_events`) uses an isolated `DeskSyncBase` metadata registry auto-created by `init_db()`.

---

## 1. Mini PC LAN Server Setup

### 1.1 Recommended Topology

```text
[Desk Client 1 (Sale 1)] ─┐
[Desk Client 2 (Sale 2)] ─┼── HTTPS (LAN / Tailscale) ──► [CitiLap Mini PC Server]
[Desk Client 3 (Admin) ] ─┘                                  ├─ Reverse Proxy / Tailscale Serve (443 → 127.0.0.1:8080)
                                                             ├─ CitiLap Bridge (FastAPI + Worker, 127.0.0.1:8080)
                                                             ├─ DB: PostgreSQL 16 (bridge schema, 127.0.0.1:5432) or SQLite WAL
                                                             ├─ Redis 7 (optional Pub/Sub, 127.0.0.1:6379)
                                                             └─ Durable Media Dir (MEDIA_LIBRARY_DIR, atomic SHA-256 blobs)
```

### 1.2 Binding, TLS & Firewall

- **Preferred (TLS without managing certs):** Keep Bridge bound to `127.0.0.1:8080` and terminate TLS with **Tailscale Serve** (`tailscale serve https / http://127.0.0.1:8080`) or a local **Caddy / Nginx** reverse proxy listening on the mini PC's LAN IP (`443`).
  - Reverse proxy MUST disable buffering on SSE endpoints (`X-Accel-Buffering: no`, `proxy_buffering off`, read timeout >= 120s).
- **Direct LAN fallback (trusted isolated office VLAN only):** Bind with `uv run python -m app.cli serve --host <MINI_PC_LAN_IP> --port 8080` (do **not** expose `0.0.0.0:8080` to guest Wi-Fi or the public Internet).
- **Windows Firewall rules on the mini PC:**
  - **Allow LAN subnet only** inbound TCP `443` (or `8080` on isolated VLAN).
  - **Keep localhost-only (block external inbound):** PostgreSQL (`5432`), Redis (`6379`), 9Router (`20128`), Dify (`5001`), Chatwoot (`3000`), and `ctdozlite` native REST ports (`17890–17909`).
  - Helper script for 9Router firewall rule: `.\infra\backup\manage_ops.ps1 -Action firewall-9router`.

### 1.3 Environment Variables (`.env`)

| Variable | Example (Mini PC) | Purpose |
| --- | --- | --- |
| `ADMIN_USERNAME` | `admin` | Basic-auth / UI login username |
| `ADMIN_API_TOKEN` | `<32+ byte random hex/urlsafe secret>` | **Required.** Bridge fails closed (`503`) if empty |
| `DATABASE_URL` | `postgresql+psycopg://br:<pw>@127.0.0.1:5432/bridge` *(or `sqlite:///./data/citilap_bridge.db`)* | Primary durable store for messages, watermarks, tasks, and `desk_sync_events` |
| `MEDIA_LIBRARY_DIR` | `D:/citilap-data/media_library` *(or `./data/media_library`)* | Durable on-disk root for uploaded images/files and `inbound_cache/` |
| `MEDIA_CACHE_DIR` | `D:/citilap-data/media_cache` | Validated catalog SKU image cache |
| `SPEC_CARDS_DIR` | `D:/citilap-data/spec_cards` | Generated Pillow Spec-Card PNG directory |
| `DESK_SYNC_EVENT_RETENTION` | `5000` *(range `10..100000`)* | Number of recent durable sync events retained before pruning advances `DESK_SYNC_PRUNED_CURSOR` |
| `REDIS_URL` | `redis://:<pw>@127.0.0.1:6379/2` *(optional)* | Multi-worker SSE fan-out; Bridge still serves durable DB catch-up without Redis |

### 1.4 Desk Client LAN Configuration

- Point each CitiLap Desk client to the mini PC HTTPS base URL (e.g., `https://citilap-minipc.local` or `https://<tailnet-host>`).
- Supply the operator token via `Authorization: Bearer <ADMIN_API_TOKEN>` (preferred) or `X-Admin-Token: <ADMIN_API_TOKEN>`.
- Never embed `ADMIN_API_TOKEN` inside source code, git commits, or shared screenshots.

---

## 2. Security Model

### 2.1 Fail-Closed Authentication & CSRF

- Every `/api/desk/v1/*`, `/api/desk/*`, and `/api/media/*` endpoint fails closed:
  - **`503 ADMIN_AUTH_NOT_CONFIGURED`** when `ADMIN_API_TOKEN` is empty.
  - **`401 ADMIN_AUTH_REQUIRED`** when Bearer / `X-Admin-Token` / Basic / signed `bridge_session` cookie is missing or invalid (verified with `hmac.compare_digest`).
- Cookie/Basic JSON mutations also enforce `verify_same_origin` and `verify_admin_form_csrf`.
- **Token rotation:** Generate a new secret (`python -c "import secrets; print(secrets.token_urlsafe(32))"`), update `.env`, restart Bridge, and update each Desk client's local secret store. Old tokens are invalidated immediately upon restart.

### 2.2 Durable Media Storage & Fetch Defenses

- **Authenticated serving only:** Media bytes are returned only through authenticated endpoints (`/api/desk/v1/media/{asset_id}/bytes`, `/api/desk/v1/media/inbound/{file_name}`, and legacy `/api/media/files/{asset_id}`).
- **Response hardening:** Desk byte endpoints send `X-Content-Type-Options: nosniff`, `Cache-Control: private, max-age=3600`, `ETag: "<sha256>"`, and `Content-Disposition: inline` (images only) or `attachment` (non-images).
- **Content-addressed atomic writes:** Uploads via `/api/desk/v1/media/upload-file` are limited to **25 MB**, hashed with SHA-256 (`sha256_<32hex><ext>`), deduplicated in DB/disk, and committed via sibling `.tmp` + `os.replace`.
- **Magic-byte MIME verification:** Client-declared `Content-Type` is ignored. Allowed formats are strictly verified by magic bytes/Pillow: `PNG`, `JPEG`, `WEBP`, `GIF`, `PDF`, `ZIP`/`DOCX`/`XLSX`/`PPTX`, `MP3`, `OGG`, `WAV`, `M4A`, `MP4`, `WEBM`, and UTF-8 `TXT`/`CSV` (blocking HTML/SVG/XML/JS/executables/DB files/secrets).
- **Path-traversal & symlink blocking:** Strict ID/filename regexes (`^[A-Za-z0-9_-]{1,64}$`, `^inb_[0-9a-f]{16}\.(jpg|png|gif|webp)$`), `.resolve()` parent checks, and explicit symlink rejection.
- **SSRF protection:** `cache_inbound_remote_image` enforces strict HTTPS, rejects localhost/private/link-local/metadata/non-standard IPs, checks DNS resolution (`resolve_and_validate_host_ips`), disables env proxies (`trust_env=False`), and re-validates every redirect hop (`follow_redirects=False`).

### 2.3 Outbound Safety & Concurrency Invariants

- All outbound Desk sends enforce: `is_stop_all_enabled(db)` (`423`), `Account.stop_flag == False` and `Account.status == ACTIVE` (`403`), channel capability flags (`403`/`422`), `AccountLock` fencing, and `HUMAN_ACTIVE` protection against AI draft approvals (`409`).
- **Idempotency & `UNCERTAIN` guard:** `POST /send` keys tasks by `desk:{conversation_id}:{client_request_id}` with SHA-256 payload digest. Same ID + same digest replays the existing task without re-sending; different digest returns `409`. Tasks in `SENDING`/`UNCERTAIN`/`QUARANTINED_RESTORE` block new sends (`409`) and are **never** blindly retried.
- **No live secrets in repo/logs:** Store credentials only in `.env` or encrypted `external_connections.credentials_encrypted` (never commit `.env`, `.secret_key`, DB dumps, or `data/profiles`).

---

## 3. Backup & Restore Runbook

### 3.1 Synchronized Backup (DB + Media Directory)

Back up **both** the database and `MEDIA_LIBRARY_DIR` together (plus `MEDIA_CACHE_DIR` and `SPEC_CARDS_DIR` if desired).

**Option A — PostgreSQL (recommended production mini PC):**
```powershell
# 1. Atomic verified PostgreSQL dump
.\infra\backup\manage_ops.ps1 -Action backup -BackupDir "D:\citilap-backups"

# 2. Mirror durable media blobs alongside the dump timestamp
$ts = Get-Date -Format "yyyyMMdd_HHmmss"
robocopy "D:\citilap-data\media_library" "D:\citilap-backups\media_$ts" /MIR /R:2 /W:2
```

**Option B — SQLite (WAL-safe online backup):**
```powershell
$ts = Get-Date -Format "yyyyMMdd_HHmmss"
New-Item -ItemType Directory -Force -Path "D:\citilap-backups" | Out-Null
python -c "import sqlite3; src=sqlite3.connect(r'D:\citilap-data\citilap_bridge.db'); dst=sqlite3.connect(rf'D:\citilap-backups\bridge_{$ts}.sqlite'); src.backup(dst); dst.close(); src.close()"
robocopy "D:\citilap-data\media_library" "D:\citilap-backups\media_$ts" /MIR /R:2 /W:2
```

- **Off-box encrypted copy:** Periodically archive backups with `7z a -p -mhe=on` or `age` / `restic` / BitLocker-protected external drive / encrypted cloud storage, and test-restore on a separate temporary DB monthly.

### 3.2 Fail-Closed Restore Procedure

1. **Stop Bridge server and outbound workers** (prevent concurrent writes or sends).
2. Restore the database (`manage_ops.ps1 -Action restore` for PostgreSQL, or replace SQLite file and remove stale `-wal`/`-shm` files) and restore the matching `MEDIA_LIBRARY_DIR` snapshot.
3. **MANDATORY post-restore quarantine before starting any worker or disabling `STOP_ALL`:**
   ```powershell
   cd C:\Users\Admin\Desktop\citilap-auto\bridge
   uv run python -m app.cli post-restore-quarantine --set-stop-all --database-url "<TARGET_DATABASE_URL>"
   ```
   This enforces `STOP_ALL=TRUE`, moves all pre-restore `PENDING`/`LEASED`/`SENDING` tasks to `QUARANTINED_RESTORE`, resets `discovery_after`, and emits durable `delivery.updated` (`blocked`) + `system.updated` sync events.
4. **Verify restored state:**
   - Run `uv run python -m app.cli doctor --database-url "<TARGET_DATABASE_URL>"` and confirm `stop_all: true` and `missing_auxiliary_tables: []`.
   - Confirm sample `MediaAsset` rows resolve on disk under `MEDIA_LIBRARY_DIR`.
5. **Client resync after restore:** Restart Bridge with `STOP_ALL=TRUE`. Any Desk client holding a cursor higher than the restored DB's `latest_cursor` receives `resync_required: true` (`resync_reason: "CURSOR_AHEAD_OF_SERVER"`) and should perform a fresh `/threads` + `/messages` reload.
6. Only disable `STOP_ALL` after reconciling any `UNCERTAIN` / `QUARANTINED_RESTORE` tasks.

---

## 4. Desk-Bridge Sync Protocol Contract (Phase 2 Rust Client Handoff)

All Desk endpoints require `Authorization: Bearer <token>` or `X-Admin-Token: <token>`. Fail-closed responses: `503` (token unconfigured), `401` (unauthorized).

### 4.1 Endpoints Overview

| Method | Path (canonical / alias) | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/desk/v1/bootstrap` | Read | Read-only config, accounts, connections, tags, quick replies, cursor bounds, `media_endpoints` |
| `GET` | `/api/desk/v1/sync` *(alias: `/api/desk/v1/events`, `/api/desk/sync`, `/api/desk/events`)* | Read | Incremental durable event delta fetch |
| `GET` | `/api/desk/v1/stream` *(alias: `/api/desk/stream`)* | Read | Realtime SSE stream with durable cursor replay & live push |
| `GET` | `/api/desk/v1/threads` | Read | Paginated unified thread list (cursor-seek, capabilities, unread state, unresolved send state) |
| `GET` | `/api/desk/v1/threads/{conversation_id}/messages` | Read | Paginated thread messages, `sync_cursor`, `capabilities`, `attachments`, `call_metadata`, `request_receipt` |
| `POST` | `/api/desk/v1/threads/{conversation_id}/send` | Mutation | Idempotent outbound send (text / image / file) with safety guards |
| `POST` | `/api/desk/v1/threads/{conversation_id}/read` | Mutation | Optimistic-concurrency mark-read emitting `read_watermark.updated` |
| `POST` | `/api/desk/v1/threads/{conversation_id}/unread` | Mutation | Manual mark-unread emitting `read_watermark.updated` |
| `POST` | `/api/desk/v1/media/upload` | Mutation | Raw image upload (PNG/JPEG/WEBP, <=20 MB) returning `id`, `url`, `desk_url`, `mime_type`, `sha256`, `kind`, `width`, `height` |
| `POST` | `/api/desk/v1/media/upload-file` | Mutation | Raw validated file/media upload (<=25 MB, content-addressed dedup). Query or headers: `filename` / `X-File-Name`, `title` / `X-File-Title`, `folder_id`, `sku` |
| `GET` | `/api/desk/v1/media/{asset_id}/bytes` | Read | Authenticated durable media/file byte download (`nosniff`, `ETag`, `Cache-Control: private`) |
| `GET` | `/api/desk/v1/media/inbound/{file_name}` | Read | Authenticated cached inbound chat media byte download |

### 4.2 Incremental Sync (`GET /api/desk/v1/sync`)

**Query params:**
- `after_cursor` (`int >= 0`, default `0`)
- `limit` (`1..500`, default `200`)
- `conversation_id` (optional filter)
- `account_id` (optional filter)
- `event_types` (optional CSV filter, e.g., `message.created,delivery.updated,read_watermark.updated`)

**Response JSON:**
```json
{
  "ok": true,
  "after_cursor": 40,
  "next_cursor": 42,
  "latest_cursor": 42,
  "min_available_cursor": 1,
  "pruned_through_cursor": 0,
  "retention_limit": 5000,
  "has_more": false,
  "resync_required": false,
  "resync_reason": null,
  "events": [
    {
      "cursor": 41,
      "event_type": "message.created",
      "conversation_id": "conv_123",
      "account_id": "acc_1",
      "entity_id": "msg_abc",
      "source": "chatwoot",
      "created_at": "2026-12-23T05:30:00+00:00",
      "created_at_ms": 1797978600000,
      "data": { "message_id": "msg_abc", "sender_origin": "HUMAN_CHATWOOT", "delivery_status": "queued" }
    }
  ]
}
```

**Event types:** `message.created`, `message.updated`, `delivery.updated`, `read_watermark.updated`, `thread.updated`, `system.updated`.

**`resync_required: true` reasons:**
- `CURSOR_PRUNED_BEHIND_RETENTION` — client's `after_cursor < pruned_through_cursor`.
- `CURSOR_GAP_DETECTED` — client's `after_cursor + 1 < min_available_cursor`.
- `CURSOR_AHEAD_OF_SERVER` — client's `after_cursor > latest_cursor` (e.g., server DB restored from older backup).

On `resync_required: true`, Desk must reload `/api/desk/v1/threads` and open thread messages, then reset its persisted cursor to `latest_cursor`.

### 4.3 SSE Stream (`GET /api/desk/v1/stream`)

- **Reconnect cursor input:** Pass `?after_cursor=<N>` or HTTP header `Last-Event-ID: <N>` (`after_cursor` takes precedence if both are sent).
- **Optional test flag:** `?once=true` emits initial frame (+ missed replay events) and closes.
- **Initial frame:**
  - Healthy connect/replay: `id: <latest_cursor>` with `{"type": "connected", "cursor": N, "latest_cursor": N, "seq": N, "resync_required": false, "replay_count": K, "has_more": bool, "source": "desk_sse_init"}`, followed by missed events in ascending cursor order as `id: <cursor>` with `"type": "sync_event"`.
  - Gap/ahead/pruned: `id: <latest_cursor>` with `{"type": "resync", "cursor": N, "latest_cursor": N, "resync_required": true, "resync_reason": "..."}`.
  - Live events committed after subscribe are emitted deduplicated (`evt.cursor > max_seen_cursor`).

### 4.4 Capability Flags & Media Fields

Each thread in `/threads` and `conversation` in `/threads/{id}/messages` includes:
- `capabilities.send_text` (`bool`)
- `capabilities.send_media` (`bool` — backwards-compatible alias for image sends)
- `capabilities.send_image` (`bool`)
- `capabilities.send_file` (`bool` — `true` only when active & `zalo_ctdozlite` v2 supports file dispatch)
- `capabilities.spec_card`, `private_reply`, `approve_draft`, `quote`, `read_receipt`, `reaction`, `call`

Each message in `/threads/{id}/messages` includes:
- `attachments`: enriched descriptors (`url`, `desk_url`, `asset_id`, `kind`, `mime_type`, `file_name`, `title`, `size_bytes`, `sha256`, `width`, `height`) when stored via durable upload/enrichment, or legacy `[{"url", "kind"}]` for simple URL rows.
- `call_metadata`: `null` or `{"status", "duration_seconds", "direction", "call_type", "call_id", "started_at_ms", "ended_at_ms"}`.
- `delivery_status` / `delivery_error` (plus `client_request_id` on `/send` responses).

### 4.5 Offline Verified vs Live Unverified Gaps

- **Offline verified:** Durable `desk_sync_events` persistence across in-memory bus reset, cursor-gap `resync_required` handling, content-addressed SHA-256 media upload/dedup/byte serving, fail-closed `503`/`401` auth, path-traversal/symlink/MIME/SSRF guards, capability gating (`send_image`, `send_file`), outbound idempotency replay & digest conflict & `UNCERTAIN` block, and monotonic late-update convergence (delivery/attachment/call/read watermark) on SQLite via pytest.
- **Live unverified (requires mini PC / owner environment):**
  - Multi-client concurrent PostgreSQL 16 load test (row locks & `desk_sync_events` `BIGSERIAL` contention under real traffic).
  - TLS reverse-proxy / Tailscale Serve SSE buffering behavior on the target mini PC LAN.
  - Real `ctdozlite` v2 live file dispatch, live Meta/Zalo inbound image downloads, and real backup/restore drill against production DB + `MEDIA_LIBRARY_DIR`.
  - Phase 2 Rust client integration against the new `/sync`, `/stream?after_cursor=...`, `/media/upload-file`, `/media/{id}/bytes`, `/unread`, and `send_image`/`send_file` capabilities.
