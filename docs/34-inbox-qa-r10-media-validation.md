# INBOX-QA-R10 — selected attachment silently dropped before sending

Independent Codex repro: `cd bridge; uv run pytest -q tests/test_inbox_qa_media_validation.py` FAIL.
Text+missing media ID currently returns200 and queues text-only reply. `send_human_reply_from_chat_ui_endpoint` catches all resolve_media_asset_path failures and continues; UI accepts queued and clears selected media. This changes operator's intended message without warning and loses attachment intent.

Validate complete media selection before handle_chatwoot_message_webhook or any outbound/handoff side effects. Missing/deleted/invalid file must return useful400/404/422 error and create no Message/Task; preserve draft/media via existing error path. Reject more than supported max4 instead of silently truncating. Deduplicate repeated IDs if preserving order. Handle expected file absence; do not silently mask unexpected storage errors. Keep valid image-only/text+image send behavior, existing security/path protections, CSRF, STOP/account rules. No retry of prior sends.

Keep original regression, add mixed valid/missing selection atomic rejection, missing-on-disk, too many attachments, and valid image-only case if not already covered. No operational DB/media changes: use temp fixtures. Write RECEIVED/READY_FOR_REVIEW INBOX-QA-R10 in docs/23 and stop after focused checks.

Only start after R9 review. Preserve dirty tree/R1–R9; no live send/restart, .env/secrets/STOP/account/baseline/dependency changes, commit/push or agents.
