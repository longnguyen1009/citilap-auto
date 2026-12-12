# INBOX-QA-R8 — filtered list retains conversations that no longer match

Codex reproduced with real app.js in isolated headless Chrome, all network mocked/aborted:
`cd bridge; uv run python tests/check_inbox_list_polling.py`

FAIL: initial filtered WAITING_HUMAN list A/B; live endpoint returns only B after A is taken over. Actual DOM still contains A/B. Current polling only updates/inserts/reorders rows and skips the list entirely on empty results. Thus operators see resolved conversations in a queue, and a completely empty queue still displays old customers.

Fix snapshot reconciliation for successful valid live responses: remove rows absent from current filtered snapshot, handle empty state and recovery, maintain correct ordering/count semantics. Preserve active conversation/drafts/media; removing a filtered row must never silently switch recipient or lose a draft. Ignore malformed/error responses, preserve existing list on network failure. Consider overlapping polls: an older response must not overwrite a newer snapshot. Do not introduce framework or dependency.

Keep original runnable regression, expand for empty then recovery and error/malformed response. Use existing Node race suites too. Work only on R8. Write RECEIVED and READY_FOR_REVIEW INBOX-QA-R8 in docs/23 with exact files/results; stop for independent review.

Do not restart operational Bridge (previous automatic tool review rejected it), alter operational DB, send live messages, modify secrets/.env, STOP/account flags, baseline migrations, dependencies, commit/push, or spawn agents. Preserve all existing dirty-tree changes R1–R7 and AGENTS invariants.
