# INBOX-QA-R12 — API test lifespan can use configured operational DB

Critical test-infrastructure defect discovered by Codex while final backend suite ran. Suite was interrupted immediately. Shared R1 fixture overrides request get_db but app lifespan still calls init_db(), SessionLocal(), crash recovery and seeds against module-default engine. Global offline conftest blocks HTTP but does not isolate default database. Many other API fixtures do patch SessionLocal correctly; global fallback still must be safe.

Independent safe repro added: `tests/test_offline_database_isolation.py`. It spawns child with DATABASE_URL pointing to a TEMP sentinel SQLite file, loads conftest, runs real app lifespan, and checks sentinel bytes unchanged. No operational DB reproduction. Child uses heuristic_fallback and temp profiles. Run this only with process-local DATABASE_URL set to another TEMP SQLite file until fixed. Do not touch .env.

Minimal preferred fix: guarantee a fresh temporary default SQLite DATABASE_URL before app/config/db imports in test conftest, even when host has configured DATABASE_URL; retain explicit protected CITILAP_TEST_POSTGRES_URL opt-in and tests that override settings. Native stdlib/temp directory/session lifecycle; no production app changes or no-op global lifespan. Preserve genuine startup behavior inside isolated DB. Ensure cleanup doesn't close user DB/kill server. Guard future fixtures that forget SessionLocal override.

Retain sentinel regression. Focused tests for migrations, API startup, QA fixtures and whole suite with safe process env. No network/live sends/restart/secrets/account/STOP/baseline/dependency/commit/push/agents changes.

Read-only operational audit by Codex:0 Tasks with exact startup-crash error all-time;0 app_startup STALE_IDLE_LOCK_CLEARED audit events since2026-11-29 00:00UTC. This finds no such effects, but does NOT prove every prior API test avoided DB access. Correct earlier blanket no-operational-DB claims in docs23 accordingly; never mutate operational data to repair an unproven effect.

Start only after R11 review. Log RECEIVED/READY_FOR_REVIEW R12 and stop for independent review.
