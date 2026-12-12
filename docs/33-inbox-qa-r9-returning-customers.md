# INBOX-QA-R9 — returning customers disappear behind conversation creation window

Independent Codex repro: `cd bridge; uv run pytest -q tests/test_inbox_qa_list_window.py`.
Both live API and SSR FAIL: create one old conversation and105 newer conversations, then add fresh unread inbound message to old customer. Old customer absent from list, despite newest activity and unread priority.

Root: both routes select latest100 by Conversation.created_at before sorting only that subset by unread/activity and limiting60. A customer returning after many newer customers will never reappear without manual search. Fix selection order before applying list limit. Prefer SQL aggregate/subquery/outerjoin over loading all conversations/messages. Keep existing unread-first, latest message time (conversation created_at fallback), filters, UTC and deterministic tie-break semantics in SSR/live. Share only minimal necessary helper; no broad refactor. Do not merely increase limit or remove all limits.

Retain original tests and expand no-unread recent inbound, filters and deterministic ordering cases as needed. No migration/dependency. Work after R8 review only; write RECEIVED/READY_FOR_REVIEW INBOX-QA-R9 to docs/23, run targeted pytest+Ruff/Mypy, stop for independent review.

Same constraints: preserve dirty tree and R1–R8; offline tests only; no operational DB writes/live sends/restart, no secrets/.env/STOP/account/baseline changes, commit/push or agents.
