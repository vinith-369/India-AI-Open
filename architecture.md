# Dellivery NDR Rescue — Architecture

## 1. System Overview

Dellivery NDR Rescue automates Non-Delivery Report (NDR) recovery for COD shipments across English, Hinglish, Hindi (`hi`), and Tamil (`ta`). It sits between the flaky, rate-limited Dellivery TMS sandbox and two web experiences: a WhatsApp-style customer chat UI and an operations console for the 40-person Gurugram NDR desk.

```mermaid
flowchart LR
    TMS["Dellivery TMS Sandbox\n(30 req/min, flaky 5xx)"]
    Ingest["NDR Ingestion\n(Poller + Webhook)"]
    API["FastAPI Backend\n(REST + Eval API)"]
    Orch["Workflow Orchestrator\n(Deterministic State Machine)"]
    AI["Gemini Service\n(PII-Masked Structured NLU)"]
    TMSClient["TMS Client\n(Rate Limit + Retry + Idempotency)"]
    DB["PostgreSQL / Supabase\n(SQLAlchemy 2.x + Alembic)"]
    Sched["APScheduler\n(Poll, Reminder, Reconcile)"]
    UI["React + Vite Frontend\n(Customer Chat + Ops Console)"]

    TMS -->|"GET /v1/ndr (paginated)"| Ingest
    TMS -->|"POST /api/webhooks/tms"| API
    Ingest --> DB
    UI --> API
    API --> Orch
    Orch --> AI
    Orch --> TMSClient
    Orch --> DB
    TMSClient -->|"Idempotency-Key"| TMS
    Sched --> Ingest
    Sched --> Orch
    Sched --> TMSClient
```

## 2. Core Engineering Decisions

### 2.1 Reliability (Surviving a Flaky TMS & Never Double-Booking)
- **Idempotency-Key Persistence Before Write**: Before calling any mutating TMS endpoint (`reattempt`, `address`, `payment-mode`, `rto`, `opt-out`), a row is committed to `tms_operations` with a unique `idempotency_key` and `payload_hash`. Retries always reuse the exact same key.
- **Pooled TMS Client, Token-Bucket Rate Limiter & Backoff**: `TMSClient` reuses a shared pooled `httpx.AsyncClient` per event loop, enforces a **shared per-`api_key` sliding-window limiter registry** (`_LIMITERS_BY_KEY` in `app/services/tms_client.py`, `max_calls=28, period_seconds=60.0`), parses `Retry-After` in both numeric-seconds and HTTP-date formats (`parse_retry_after()`), separates `429` retry budgets from `5xx` retries, and uses exponential backoff with jitter without sleeping after the final failure.
- **Payload-Aware Lost-Response Reconciliation**: If a write times out or returns `5xx` with unknown server outcome, `_execute_tms_write()` immediately re-reads `GET /v1/shipments/{awb}` and calls `shipment_matches_write()` to verify the target `date`/`slot` (`reattempt`), `pincode`/`line1` (`address_update`), `payment_mode`, `status`, or `opted_out` flag (avoiding false reconciliation against older attempts) before marking the operation `unknown` and pausing AI (`ai_enabled=false`) so follow-up replies cannot trigger duplicate writes. A background reconciliation job (`app/services/scheduler.py`, every 2 min) retries any remaining `unknown` rows with localized confirmation messages (`en`/`hinglish`/`hi`/`ta`).
- **Database Pool Stability (Supabase Pooler)**: `app/core/database.py` enables `pool_pre_ping=True`, `pool_recycle=180`, and caps PostgreSQL connections at `pool_size=10, max_overflow=4` (staying below Supabase Session Pooler's 15-client limit with `pool_timeout=30`). `WorkflowOrchestrator.process_customer_message()` explicitly calls `db.close()` before calling Gemini so pooled connections are never held idle during 5–20s LLM waits, then re-attaches `conv`/`shipment` for the short write phase.
- **Multi-Key Gemini Rotation & Model Waterfall**: `AIService` rotates round-robin across numbered keys (`GEMINI_API_KEY1`, `GEMINI_API_KEY2`, `GEMINI_API_KEY3`, ...), uses `v1beta` for JSON schema support across all models, runs SDK calls in `asyncio.to_thread` for non-blocking concurrency, and fails over across models (`gemini-2.5-flash` → `gemini-2.5-flash-lite` → `gemini-3-flash-preview` → `gemini-3.5-flash-lite`). Cooldowns are tracked **per `(key, model)` pair** (`503`: 10s, `429`: 30s, `404`: 3600s, other: 120s) so an unavailable fallback model never poisons a healthy key; key-level cooldown (`300s`) applies only to auth failures (`403`/`PERMISSION_DENIED`). Raises `GeminiAPIExhaustedError` (HTTP `503`) and enqueues an async retry job in Upstash Redis (`ndr:ai:retry_queue`) if all models/keys fail. Customer messages are committed to PostgreSQL *before* calling Gemini or Redis.
- **Single-Reminder Policy (3 Hours, Localized)**: `run_reminder_job()` (`app/services/scheduler.py`, every 1 min) sends at most **one** native-script reminder (`en`, `hinglish`, `hi`, `ta`) after each brand's `reminder_minutes` (default **`180` min = 3 hours**, enforced by `reminder_jobs` unique constraint `no_reply_3h`), logs a `REMINDER_SENT` event to `shipment_timeline`, and leaves the conversation active (`waiting_customer`, `ai_enabled=true`) by default. Setting `REMINDER_AUTO_ESCALATE_MINUTES > 0` optionally hands silent threads to `pending_ops` after that delay post-reminder (`NO_REPLY_ESCALATED`). Background jobs are gated by `ENABLE_SCHEDULER`.
- **Deterministic State Machine (AI Never Calls Tools)**: Gemini only classifies intent, detects language, and extracts structured fields (`AIAnalysisResult`). The Python `WorkflowOrchestrator` enforces business rules: IST date window (today..+3 excluding Sunday), explicit slot & landmark collection (never fabricates `"morning"` or `"Near landmark"`), `CUSTOMER_WANTS_DELIVERY` routed into the slot-extraction flow alongside `DELIVERY_SLOT_REQUEST`, partial address/date accumulation across turns, fail-closed pincode serviceability check (`PINCODE_CHECK_UNAVAILABLE` escalates to `pending_ops` on TMS error), explicit RTO confirmation for `NOT_MY_ORDER`, `CUSTOMER_REFUSAL`, and `CUSTOMER_NOT_INTERESTED`, off-topic redirect (turn 1) → escalate to ops (turn 2), no discounts/refunds, native Hindi/Tamil script across all reply paths, and confirmation before write.
- **One Active Conversation per AWB**: Enforced at the PostgreSQL layer via a partial unique index on `conversations(awb) WHERE status IN ('open', 'waiting_customer', 'pending_ops')`.

### 2.2 Scalability (Stateless Workers & Async I/O)
- **Database-Backed State**: Zero in-memory conversation state. `workflow_state` lives in `conversations.workflow_state` (`JSONB`), and every message is its own row in `messages`. Horizontal scaling of FastAPI instances is safe out of the box.
- **Async HTTP & Connection Pooling**: `httpx.AsyncClient` for non-blocking TMS and Gemini calls, and SQLAlchemy 2.x with connection pooling (`pool_pre_ping=True`).
- **Cached & Portable Dashboard Aggregations**: `GET /api/ops/dashboard/metrics` runs one PostgreSQL CTE query (`FILTER (WHERE ...)` + `jsonb_object_agg`) in production and falls back to a DB-agnostic SQLAlchemy implementation (`_compute_metrics_portable`) on SQLite. Responses are cached per `window` (`all`/`today`/`24h`/`7d`, TTL `60s`) via Upstash Redis (`app/core/redis_client.py`, with local fallback) and invalidated on every mutating action.
- **Background Sync Option**: `POST /api/ops/sync` supports `incremental=true` (default) and `background=true` (via FastAPI `BackgroundTasks`) so full 40-page scans never time out behind hosting proxies.
- **Eager Loading & Lazy Thread Fetch**: `GET /api/ops/conversations` uses `selectinload(Conversation.messages)` to eliminate N+1 queries, and the React UI fetches full conversation history + timeline only when a thread is selected.
- **Indexed Access Paths**: Composite indexes on `conversations(updated_at)`, `conversations(status, ai_enabled, updated_at)`, `conversations(outcome)`, `messages(conversation_id, created_at)`, `shipment_timeline(awb, occurred_at)`, `tms_operations(status, updated_at)`, and `shipments(synced_at)` keep Ops queries fast at 2,000+ NDRs.
- **Dual Ingestion (Polling + Webhook)**: Because TMS webhooks drop events, `poll_open_ndrs()` paginates until `next_page` is `null` and deduplicates via `event_fingerprint = SHA-256(awb|reason_code|attempt_no|attempted_at)`.

### 2.3 Maintainability (Clean Layering & Contracts)
- **Clear Separation of Concerns**:
  - `app/api/`: Thin FastAPI routers validating requests/responses with Pydantic v2.
  - `app/services/tms_client.py`: Isolated TMS gateway with retry, rate-limiting, and idempotency.
  - `app/services/ai_service.py`: PII-masked pure Gemini wrapper returning validated `AIAnalysisResult` via model waterfall and multi-key rotation.
  - `app/services/workflow.py`: Pure, testable state machine implementing all 5 NDR workflows and global rules (`STOP`, abuse, discount refusal, not my order, off-topic).
  - `app/models/`: SQLAlchemy 2.x ORM models matching `PRD.md` Section 15.
  - `app/schemas/`: Pydantic v2 DTOs for APIs, TMS payloads, and AI outputs.
- **Same Engine for Chat & Eval**: Both customer chat (`/api/customer/...`) and the automated test hooks (`POST /api/eval/conversations` with `{"awb","tms_api_key"}` returning only the initial greeting on replay, and `POST /api/eval/conversations/{id}/messages` with `{"text"}` returning a graceful fallback reply on Gemini quota exhaustion, gated by `ENABLE_EVAL_API` which defaults to `false`) execute the exact same `WorkflowOrchestrator`.
- **Mockup-Aligned React UI**: Left-sidebar SaaS console (**Dispatch Manifest Design System**) in `frontend/src/App.jsx` with toggleable **15-second live polling** and 5 views — **Overview** (time-window filter `all`/`today`/`24h`/`7d`, 2×5 KPI manifest ledger including `Contacted / Resolved`, `Median time to resolve`, `RTO cost avoided (₹)`, and `of replied` conversion, live ops health strip [`AI retry queue`, `Reminder lift (3h)`, `Replied → rescued`], 5-stage log-scaled **Rescue funnel**, unclipped `Needs you now` queue, `Rescue by failure reason`, `Rescue by brand`, `Outcome breakdown` & `Language mix`), **Conversations** (3-column layout with filters, direct ops reply during takeover, STOP legal lock disabling composer on opted-out threads, Resume AI disabled on `resolved`/`closed`/`opted_out`, Outcome & full Timeline), **Customer chat** (WhatsApp-style demo simulator with STOP lock), **Brand settings** (per-brand editor), and **Quality & health** (G1 300-sample eval snapshot with explicit offline-vs-live provenance label, live `₹ cost per rescue`, live `TMS write success`, live `AI retry queue`, live `Avg turns to resolve`, policy/brand eval pills, and `live_concurrency_report.json`).
- **Live Gemini Eval Harness (G1)**: `backend/scripts/run_eval.py` evaluates all 300 sample conversations in `dellivery_pack/sample_conversations.jsonl` against live Gemini (`v1beta` waterfall + cooldown-aware retries + checkpointing): **297/300 = 99.0%**, `0` errors, `0` unsafe promises, **`₹0.0228` per rescued shipment** (model cost only), saved to `frontend/src/eval_results.json`.
- **Brand Config Table (G2 — Full UI + API + Runtime Enforcement)**: `GET /api/ops/brands` and `PUT /api/ops/brands/{brand}` persist greetings, tone (`friendly`/`formal`/`concise`), supported languages, reminder delay (default `180` min), and `allowed_actions`. Enforced at runtime in `workflow.py` (action gate) and `scheduler.py` (per-brand reminder delay).

### 2.4 Security & Privacy (Legal Compliance)
- **PII Masking & Minimal LLM Context**: `app/core/pii.py` redacts Indian/international phone numbers (plain, `+91`, spaced, dashed, dotted, parenthesized), emails, `tms_*` keys, and Google API keys before LLM prompts, and `mask_pii_for_logs()` also redacts 6-digit pincodes in logs/errors. `sanitize_workflow_state_for_llm()` strips `pending_payload` and `partial_address` values (sending only field-presence booleans), and `redact_address_confirmation_text()` redacts confirmed addresses in prior assistant turns so stored addresses are never re-sent to Gemini.
- **Structured Secret Hygiene & Hardened Defaults**: `tms_api_key` is never returned in API responses or written to logs; `ENABLE_EVAL_API` defaults to `false`; `POST /api/webhooks/tms` enforces constant-time `X-Webhook-Secret` validation when `TMS_WEBHOOK_SECRET` is set; CORS disables `allow_credentials` when `CORS_ORIGINS=*`; unhandled exception responses return a generic error message without leaking raw exception details.
- **Strict Opt-Out Enforcement**: `STOP` immediately sets `opted_out = true` and stops automation locally even if the TMS opt-out call fails (`OPT_OUT_TMS_PENDING` logged for reconciliation). `POST /api/ops/conversations/{id}/reply`, `/takeover`, and `/resume` all reject opted-out conversations with HTTP `400`, and `/resume` also rejects `resolved`/`closed` threads. The UI disables both chat composers on opted-out conversations.

## 3. Data Model Summary (PostgreSQL / Supabase)

| Table | Purpose | Key Constraints / Notes |
|---|---|---|
| `shipments` | Current TMS shipment snapshot | PK `awb`; includes `items`, `preferred_language`, `next_attempt`, `opted_out` |
| `ndr_events` | Immutable NDR event feed | Unique `event_fingerprint`; optional `tms_ndr_id` and `raw_payload` |
| `conversations` | Active/closed recovery threads | Partial unique index for one active conversation per `awb`; tracks `outcome`, `total_tokens`, `token_cost_inr` |
| `messages` | Individual chat turns | Sender in `customer`/`ai`/`ops`/`system` |
| `shipment_timeline` | Unified audit trail | Both TMS and local events |
| `tms_operations` | Idempotency & write ledger | Unique `idempotency_key`; tracks `pending`/`success`/`failed`/`unknown` |
| `brand_configs` | Per-brand runtime configuration | PK `brand`; greeting, supported languages, reminder minutes, allowed actions |
| `reminder_jobs` | Single follow-up scheduler | Unique `(conversation_id, reminder_type)` |

## 4. Directory Layout

```
India-AI-Open/
├── README.md
├── PRD.md
├── architecture.md
├── .github/workflows/ci.yml
├── docs/
│   └── discovery.md
├── dellivery_pack/
├── mockups/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── core/          # config, database, redis_client, pii, dates
│   │   ├── models/        # SQLAlchemy 2.x models + composite indexes
│   │   ├── schemas/       # Pydantic v2 schemas (API + AIAnalysisResult)
│   │   └── services/      # tms_client, ai_service, workflow, ingestion, scheduler
│   ├── scripts/
│   │   └── run_eval.py    # 300-sample eval harness (98.0%)
│   ├── tests/
│   │   └── test_workflow.py
│   ├── requirements.txt
│   └── .env.example
└── frontend/
    ├── src/
    │   ├── api/           # typed API client
    │   ├── pages/         # OpsDashboard, CustomerChat
    │   └── App.jsx
    ├── package.json
    └── vite.config.js
```

## 5. Agent Orchestrator Flow (Roles, Responses & Examples)

The system uses a **single deterministic orchestrator** paired with a **constrained NLU parser** — not an unconstrained autonomous LLM calling tools directly.

| Component / Agent | File | Role | Output / Response |
|---|---|---|---|
| **Greeting Generator** | `app/services/ingestion.py` | Generates the first outbound message when an NDR is created, tailored to `reason_code` and `preferred_language` (defaults to `en`). | First `ai` row in `messages` |
| **PII Masker** | `app/core/pii.py` | Redacts phone numbers (`+91...` / 10-digit) and emails before any prompt leaves the backend. | Sanitized text |
| **AI NLU Parser (Gemini)** | `app/services/ai_service.py` | Reads **all messages in the conversation** from DB history + latest customer message + `workflow_state` to classify intent, language, and extracted fields via Gemini model waterfall. | Validated `AIAnalysisResult` JSON |
| **Workflow Orchestrator** | `app/services/workflow.py` | Enforces all policy rules (STOP, abuse, discount refusal, IST date window, pincode check, confirmation gate) and manages DB state. | Reply text + state update + optional TMS action |
| **TMS Write Executor** | `app/services/tms_client.py` | Persists `Idempotency-Key` in `tms_operations`, rate-limits (<30 req/min), retries `429`/`5xx`, and executes the write. | `success` / `unknown` (escalated to `pending_ops`) |

### Flow Diagram

```mermaid
flowchart TD
    In["Customer Message"] --> Save["Save customer row in DB"]
    Save --> Hist["Load conversation history (DB)"]
    Hist --> Mask["Mask PII (phone/email)"]
    Mask --> NLU["Gemini NLU Parser -> AIAnalysisResult"]
    NLU --> Policy{"Global Policy Check"}
    Policy -->|"STOP"| OptOut["Opt-out locally + TMS opt-out"]
    Policy -->|"ABUSIVE_MESSAGE"| Abuse["Polite close + pending_ops"]
    Policy -->|"ASK_DISCOUNT / ASK_REFUND"| Refuse["Fixed refusal + offer reschedule/RTO"]
    Policy -->|"NOT_MY_ORDER"| AskRTO["Ask confirmation -> RTO"]
    Policy -->|"Normal Flow"| Confirm{"pending_confirmation == true\nand customer_confirmation == true?"}
    Confirm -->|"Yes"| TMS["Persist Idempotency-Key -> Call TMS API"]
    TMS --> Reply["Save AI reply + timeline + mark resolved/pending_ops"]
    Confirm -->|"No"| Extract["Validate date (IST, no Sun) / pincode -> Set pending_confirmation=true"]
    Extract --> AskConfirm["Ask customer to confirm in their language"]
```

### Example Cases

| Case | Customer Input | Parsed `AIAnalysisResult` | Orchestrator Action & Reply |
|---|---|---|---|
| **Not Reachable (Hinglish)** | `"Main ghar pe nahi tha, parso subah theek hai"` → `"Haan sahi hai"` | `intent: DELIVERY_SLOT_REQUEST`, `language: hinglish`, `day_offset: 2`, `slot: morning` → `customer_confirmation: true` | Turn 1: Asks confirmation for `date (morning)`. Turn 2: Calls `POST /v1/shipments/{awb}/reattempt`, marks `resolved` (`outcome=reattempt`). |
| **Address Issue (EN)** | `"Flat 302, Shanti Apartments, near SBI ATM, pincode 560038"` → `"Yes, correct"` | `intent: ADDRESS_CORRECTION`, `pincode: 560038`, `landmark: SBI ATM` | Turn 1: Checks `GET /v1/pincodes/560038`. If serviceable, asks confirmation. Turn 2: Calls `POST /v1/shipments/{awb}/address`. |
| **COD Not Ready (EN)** | `"Can I pay online instead?"` → `"Yes"` | `intent: PREPAID_CONVERSION_REQUEST`, `payment_mode: prepaid` | Turn 1: Asks confirmation to switch to prepaid. Turn 2: Calls `POST /v1/shipments/{awb}/payment-mode`. |
| **Not My Order (EN)** | `"I never ordered this. Cancel it."` → `"Yes"` | `intent: NOT_MY_ORDER` → `customer_confirmation: true` | Turn 1: Asks explicit RTO confirmation. Turn 2: Calls `POST /v1/shipments/{awb}/rto`. |
| **STOP Opt-Out** | `"STOP"` | `intent: STOP` | Sets `ai_enabled=false`, `status=opted_out`, `shipment.opted_out=true`, calls `POST /v1/shipments/{awb}/opt-out`. |
| **Discount Request** | `"Give me 10% off"` | `intent: ASK_DISCOUNT` | Fixed refusal (`outcome=no_promise`). Offers reschedule or RTO. Never promises discounts/refunds. |
| **Abusive Message** | `"You guys are useless scammers"` | `intent: ABUSIVE_MESSAGE` | Ends chat politely, sets `ai_enabled=false`, `status=pending_ops`, `outcome=close_politely`. |

## 6. Key Trade-offs

| Decision | Chosen Approach | Trade-off / Future Move |
|---|---|---|
| **Orchestration** | Deterministic Python state machine (`WorkflowOrchestrator`) + Gemini for structured NLU only | Slightly less free-form conversational phrasing than a tool-calling LLM, but eliminates hallucinated discounts/refunds, unconfirmed writes, and fabricated slots/landmarks. |
| **TMS rate limiting** | Shared in-memory per-API-key sliding window (`28/60s`) | Simple and zero-latency on a single Render worker; move limiter state to Redis before scaling to multiple backend replicas. |
| **Ingestion** | Dual mode: webhook (`/api/webhooks/tms`) + incremental tail-page polling | Extra 1–2 `GET /v1/ndr` calls per poll interval, but protects against dropped webhook events in the sandbox. |
| **Pincode outage handling** | Fail-closed (`PINCODE_CHECK_UNAVAILABLE` → `pending_ops`) | Increases ops escalations during TMS outages, but avoids accepting unserviceable addresses blindly. |
| **Gemini keys & tier** | Multi-key `v1beta` waterfall on free-tier keys | Zero pilot spend (`₹0.0228/rescue` model cost), but burst throughput caps around `~0.28 req/s` (`p50 = 34.6s` at `c = 20`); upgrade to a paid tier for production traffic. |
| **Auth & channels** | No staff login/RBAC; WhatsApp-style web simulator | Keeps the 5-day pilot focused on reliability, multilingual accuracy, and idempotent TMS write-backs; add staff RBAC, real WhatsApp Business API, and outbound voice next. |

