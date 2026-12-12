# INBOX-QA-R11 — refresh loses unsent text and media

Independent real Chrome repro (all network mocked): `cd bridge; uv run python tests/check_inbox_draft_recovery.py` FAIL, `Refreshing Inbox lost unsent reply`.
Drafts are kept only in an in-memory Map, so ordinary reload/navigation loses work. R1 preserved drafts during switches, not reloads.

Add minimal per-conversation draft recovery within same browser tab using native sessionStorage, preserving existing in-memory fallback when storage unavailable. Persist text and minimal attachment metadata/IDs (no file bytes/token/config). Restore same customer on initial load, do not auto-send or switch recipient. Keep per-customer isolation on switches and out-of-order send completion; successful acknowledged send must prune persistent draft too, failed/unconfirmed send keeps it. Clearing text/removing attachments removes empty draft. Validate stored JSON/shape and bound stored drafts; corrupt/quota-denied/unavailable storage must not break composer. No backend table or dependency. SessionStorage scope avoids cross-tab interference and indefinite browser-wide storage.

Retain original repro, add same-tab reload text/media restoration, no cross-customer bleed, cleared/sent drafts not resurrected, corrupt/unavailable storage fallback. Run R8 browser regression and Node send/state/modal suites. Only start after R10 review. Write RECEIVED/READY_FOR_REVIEW INBOX-QA-R11 in docs/23, stop for independent review.

Preserve all prior dirty work/invariants; no operational DB writes/live sends/restart, no .env/secrets/STOP/account/baseline/dependency changes, commit/push or agents.
