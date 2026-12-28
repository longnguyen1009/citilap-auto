# AGENTS.md — CitiLap Auto Developer & AI Agent Guide

Welcome! This file is the single source of truth for any AI coding agent (Antigravity, Codex, Claude Code, Cursor, etc.) or engineer joining **CitiLap Auto**. Read this first before making any changes.

## Coordination

ChatGPT Astra 6.3 Medium (`codex`, `gpt-6.3-astra`, `medium`) coordinates, implements, debugs and runs offline tests. Use Orca's `orchestration` skill for independent read-only review and retesting by Gemini Neon Medium. Write a detailed review brief with scope, allowed files, invariants, acceptance checks and required evidence. Track results and report verification gaps. Preserve unrelated edits.

If ChatGPT quota is exhausted, the user authorizes Gemini Neon Medium (`antigravity`, `gemini-4-neon`, `medium`) to take over coordination and implementation in a coordinator session. Resume the current package from the latest verified checkpoint, checking both working trees, outstanding reviews and test results first. Keep one active implementer. A separate Gemini Neon Medium session must independently review and retest all fixes before advancing. Existing read-only reviewers retain their original scope. Preserve the Long Citilap Zalo session and data, and never send real customer messages during verification.

Use `orca orchestration worker-start --environment local --worktree current --agent antigravity --model gemini-4-neon-medium --effort medium --spec-file <brief>` for each new assignment. Check `agy models` for the exact Gemini Neon (Medium) ID if Orca's catalog and Antigravity disagree. Once implementation settles, dispatch a **different** Gemini Neon Medium to review read-only and rerun relevant tests. Return findings to the implementer and request independent retesting before advancing. Report unavailable models or quota limits without silently substituting another model.

Workers receiving Task and Dispatch IDs work only on their brief, report files, commands, outcomes and blockers through Orca and do not delegate.

---

## 1. Project Overview

**CitiLap Auto** is an autonomous Facebook Group lead-hunting, multi-account Sale orchestration, unified Chatwoot Omnichannel inbox, and AI-directed AUTO Sale platform for a laptop retail business (**CitiLap**).

- **Stack:** Python 3.12+ (`uv`), FastAPI, SQLAlchemy 2.0, Alembic, Jinja2 SSR + Progressive Enhancement JS (`app.js`), Playwright (isolated persistent Chrome profiles per Sale account), Pillow (PNG Spec-Card generation), 9Router OpenAI-compatible AI gateway (plus Dify & offline heuristic fallback), Chatwoot (Omnichannel Inbox), PostgreSQL 16 (`pgvector`) / SQLite (local/test).
- **Primary workspace:** `bridge/` (Python backend + Web UI), `extension/` (legacy/optional Chrome MV3 extension), `infra/` (Docker Compose for Postgres/Redis/Chatwoot/Cloudflared), `docs/` (full design specs `00..19`).

---

## 2. Hard Safety & Architectural Invariants (DO NOT VIOLATE)

1. **Truth Guardrail (Zero Hallucinated Prices/Specs):**
   - Laptop prices, specs, battery tests, and availability (`CON_HANG`) MUST come strictly from `CatalogAdapter` (`bridge/app/catalog/adapter.py` reading Google Sheets or local CSV).
   - Never let an LLM invent laptop prices or do installment arithmetic — use `app/content/guardrail.py` and `app/autosale/copilot.py`.
2. **Global `STOP_ALL` & Per-Account Safety:**
   - All outbound actions (Group comments, posts, Messenger sends, autonomous follow-ups) MUST honor `is_stop_all_enabled(db)`, `Account.stop_flag`, and `Account.status == ACTIVE`.
   - Never override a `HUMAN_ACTIVE` conversation with AI auto-replies.
3. **Concurrency, Locks & Anti-Duplicate Execution:**
   - Every browser/dispatch action on an account must acquire `AccountLock` with fencing generation (`app/core/engine.py`).
   - Tasks entering `SENDING` that crash or time out transition to `UNCERTAIN` — NEVER blindly retry `UNCERTAIN` tasks.
4. **Fail-Closed Auth & CSRF:**
   - Admin UI/API fails closed (`503`) if `ADMIN_API_TOKEN` is empty.
   - All HTML form POST routes MUST verify `verify_admin_form_csrf(request, csrf_token)`.
   - Any new UI route that accepts `redirect_to` MUST be added to `allowed_prefixes` in `bridge/app/api/auth.py` (`safe_redirect_path`).
5. **Frozen Baseline Migrations (`0001` & `0002`):**
   - **DO NOT** modify `bridge/migrations/versions/0001_baseline_schema.py` or `0002_ai_usage_nullable.py`, and do NOT add non-nullable columns to baseline tables without preserving migration test compatibility (`tests/test_migrations.py` & `tests/test_migration_review_contract.py`).
   - Prefer adding **new ORM tables** in `bridge/app/core/models.py` (which `init_db` creates via `Base.metadata.create_all`) when extending features, or coordinate a formal Alembic revision if altering baseline tables.
6. **Offline Test Isolation:**
   - `tests/conftest.py` enforces strict offline execution (blocks outbound HTTP sockets, sets `heuristic_fallback`, clears upstream tokens). All tests must pass 100% offline without live external services.

---

## 3. Codebase Map (`bridge/app/`)

```text
bridge/app/
├── config.py                     # Pydantic Settings (.env)
├── db.py                         # SQLAlchemy Engine/Session (PG schema "bridge" / SQLite)
├── cli.py                        # CLI: serve, worker, canary, poc-check, kpi-report, stop-all, post-restore-quarantine
├── core/
│   ├── models.py                 # All ORM models (Baseline + AUTO Sale v2.0 tables)
│   ├── engine.py                 # AccountLock fencing, task leasing, authorize_dispatch, F1/F2/F4
│   ├── sync.py                   # Chatwoot 2-way webhook sync, echo prevention (br:...), backfill
│   ├── kpi.py                    # Business KPI calculator (INCONCLUSIVE rule) & MessengerAIConsultant
│   └── worker.py                 # AccountWorkerOrchestrator & BackgroundWorkerManager (with Active Hours)
├── ai/client.py                  # Hard Eligibility Filter, PII redaction, 9Router/Dify stateless client
├── catalog/                      # CatalogAdapter (Google Sheets / CSV) & SSRF-hardened MediaCacheManager
├── content/guardrail.py          # Truth Guardrail (8-case decision table) & template renderer
├── autosale/                     # AUTO Sale v2.0 & AI Autonomous Sales Director
│   ├── ai_director.py            # AISalesDirector: 10-Tool Registry, 9Router tool-calling, ADVISORY/SEMI_AUTO/FULL_AUTO
│   ├── brand_policy.py           # Canonical CitiLap brand profile, showrooms, warranty, shipping & logo (synced from citilap-web2-production / citilap.vn)
│   ├── multi_sale.py             # Multi-Sale Concurrent Post Fan-Out: distinct persona texts + unique Spec-Card PNGs per Sale on the same post
│   ├── reverse_matching.py       # Feature #1: Match CON_HANG stock back to past Group/Inbox leads
│   ├── spec_card.py              # Feature #2: Pillow 1080x720 PNG Spec-Card generator (unique per-Sale hash)
│   ├── followups.py              # Feature #3: 24h/72h Follow-up drip + auto-cancel on reply/WON/LOST
│   ├── market_radar.py           # Feature #4 & #8: Market demand, Missed-Inventory alerts, Group ROI, Attribution codes
│   ├── copilot.py                # Feature #5: Deterministic /compare, /installment, /tradein
│   ├── semantic_memory.py        # Feature #6: Pancake PII-redacted Semantic Vector KB + cosine retrieval
│   └── schedule.py               # Feature #7: Per-Sale active working hours & golden-hour rhythm (UTC+7)
├── api/
│   ├── __init__.py               # FastAPI app assembly + lifespan
│   ├── auth.py                   # Session cookie, Basic/Bearer/Header token, CSRF, safe_redirect_path
│   ├── routes_ui.py              # Main HTML pages: /, /login, /accounts, /leads, /inbox, /publish, /settings, /system
│   ├── routes_ops.py             # Operational CRUD, browser control, CSV export, test-ai/telegram, canary
│   ├── routes_autosale.py        # /ai-hub & all /api/ai-director/* + /api/autosale/* endpoints
│   ├── routes_integrations.py    # /api/webhooks/chatwoot & backwards-compatible Extension APIs
│   └── templating.py             # Jinja2 env, shared nav badges, Vietnamese labels
└── web/
    ├── templates/                # base, login, overview, accounts, leads, inbox, publish, ai_hub, settings, system
    └── static/                   # app.css (Dark Studio theme) & app.js (live polling, modals, Copilot, Spec-Card)
```

---

## 4. Extending the AI Autonomous Sales Director (`app/autosale/ai_director.py`)

The shop owner explicitly wants AI to take an increasingly autonomous role in analyzing inventory, proactively following up with customers, optimizing groups, and operating tools.

To add a new AI-controlled tool:
1. Add its OpenAI-compatible JSON schema to `AISalesDirector.TOOL_SCHEMAS`.
2. Implement execution in `AISalesDirector.execute_tool(...)` ensuring it respects `STOP_ALL`, `CatalogAdapter` truth, and `HUMAN_ACTIVE` locks.
3. Classify whether the tool is safe for `SEMI_AUTO` (`safe_auto_tools`) or requires `FULL_AUTO` / owner approval (`PROPOSED` → `POST /api/ai-director/decisions/{id}/approve`).
4. Every invocation is automatically persisted in `ai_agent_decisions` and visible in `/ai-hub?tab=director`.

---

## 5. Development & Verification Commands

Run all commands from `c:\Users\Admin\Desktop\citilap-auto\bridge`:

```powershell
# Run full automated test suite (SQLite offline)
uv run pytest -q

# Lint (Ruff)
uv run ruff check app tests

# Type check (Mypy)
uv run mypy app

# Validate frontend JS syntax
node --check app/web/static/app.js

# Start local Web UI server
uv run python -m app.cli serve --host 127.0.0.1 --port 8080
```

---

## 6. Key Reference Documents (`docs/`)

- `docs/00-overview.md` … `docs/08-validation-and-rollout.md`: Full SRS, architecture, data contracts, AI learning, budget & rollout specs.
- `docs/16-operator-runbook-and-poc-evidence.md`: Honest PoC status & operator runbook.
- `docs/19-auto-sale-tech-proposals-and-ideas.md`: AUTO Sale v2.0 strategic blueprint (all 8 features + AI Director).
