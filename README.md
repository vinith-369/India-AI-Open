# Dellivery NDR Rescue

AI-powered WhatsApp-style NDR recovery agent and Operations Console built for Dellivery's 5-day FDE pilot.

Recovers failed COD deliveries across **English, Hinglish, Hindi (Devanagari), and Tamil script**, enforces strict legal/brand guardrails, validates IST slots and pincodes, and writes confirmed outcomes back to the flaky, rate-limited TMS sandbox with idempotency guarantees.

## Architecture

```text
TMS Sandbox (30 req/min, flaky 5xx)
  -> Poller (tail-page incremental + full paginated) + Webhook (/api/webhooks/tms)
  -> FastAPI Orchestrator (deterministic Python state machine)
     -> PII Masking (phones/emails/secrets/stored addresses redacted)
     -> Gemini NLU Parser (v1beta, multi-key rotation + model waterfall)
     -> TMS Client (shared 28/60s limiter, Retry-After, backoff, Idempotency-Key + payload-aware reconcile)
  -> PostgreSQL / Supabase (+ Upstash Redis metrics cache & AI retry queue)
  -> React + Vite Ops Console & Customer Chat Simulator
```

Key design docs:
- [docs/discovery.md](docs/discovery.md) — M1 discovery note (users, workflow, metrics, scope/non-scope, risks, week-1 plan)
- [PRD.md](PRD.md) — product requirements and locked decisions
- [architecture.md](architecture.md) — technical architecture and reliability design
- [results.md](results.md) — benchmark logs and honest limitations

## Features

- **M2 Reliable TMS client:** shared per-API-key sliding-window rate limiter (`28/60s`), pooled `httpx.AsyncClient`, safe `Retry-After` parsing (seconds + HTTP-date), exponential backoff with jitter, full pagination + tail-page incremental sync, persisted `Idempotency-Key` before every write, and payload-aware lost-response reconciliation.
- **M3 Multilingual workflow agent:** all 5 NDR workflows (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `FUTURE_DELIVERY_REQUESTED`, `CUSTOMER_REFUSED`, `COD_NOT_READY`) with explicit confirmation before writes, IST date validation (today..+3d, no Sunday), partial address/slot accumulation across turns (never invents `"morning"` or `"Near landmark"`), `CUSTOMER_REFUSAL` → RTO confirmation, 1 localized reminder (default 3h, configurable per brand), polite close on abuse, and native Hindi/Tamil script replies.
- **M4 Write-back & full timeline:** `reattempt`, `address_update`, `prepaid`, `rto`, `opt_out` write-backs plus per-shipment audit timeline covering NDR ingestion, reminders, ops takeover/resume/reply, policy refusals, pincode/date rejections, brand action gates, and TMS confirmations/reconciliations.
- **M5 Ops console:** live auto-refresh (15s toggle), filters, 3-column conversation view, human takeover/resume, STOP lock, brand settings editor (G2), Quality & Health dashboard (G1), and metrics (`contacted`, `resolved`, `rescued %`, `median time to resolve`, `cost per rescue`, `RTO cost avoided`).
- **M6 Safety & legal compliance:** phone (all formats), email, API/TMS key masking; stored addresses stripped from LLM `workflow_state` and prior turns; fixed discount/refund/free-delivery refusals; `STOP` blocks both AI *and* manual ops replies (`400`) and persists opt-out locally even during TMS failures; optional `TMS_WEBHOOK_SECRET` verification; `ENABLE_EVAL_API` defaults to `false`.
- **G1/G2 & Bonus:** per-brand runtime config (`tone`, `greeting`, `supported_languages`, `reminder_minutes`, `allowed_actions`, `active`), fail-closed pincode serviceability check, and native Hindi/Tamil script replies.

## Automated Eval Hooks

Enabled by setting `ENABLE_EVAL_API=true`:

- `POST /api/eval/conversations` with `{"awb", "tms_api_key"}` → fetches the NDR from the TMS sandbox and returns `{"conversation_id", "messages": [{"text"}]}` (initial greeting only on replay).
- `POST /api/eval/conversations/{id}/messages` with `{"text"}` → processes one customer turn (including any TMS write-back) and returns `{"messages": [{"text"}]}` (graceful fallback message if Gemini quota is exhausted).

> **Deployment Warning (Check Before Evaluation):**
> Make sure your Render environment has `ENABLE_EVAL_API=true` **and** at least 2–3 healthy `GEMINI_API_KEY1..3` values. Free-tier Gemini keys cap throughput at `~0.28 req/s` (`p50 = 34.6s` at `c = 20` concurrent requests in our benchmark; see [results.md](results.md)). If a key hits `429` or all keys exhaust quota, `/api/eval/conversations/{id}/messages` returns the safe fallback reply (*"temporarily busy due to high demand"*) instead of crashing — verify with the smoke test below before handing off your URL.

```bash
# Smoke-test your live deployed eval hooks & Gemini key health
cd backend && python scripts/smoke_test_eval_hooks.py \
  --base-url https://your-backend.onrender.com \
  --tms-api-key tms_your_sandbox_key
```

## Local Setup

### Backend
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # fill DATABASE_URL, TMS_API_KEY, GEMINI_API_KEY1..3
uvicorn app.main:app --reload --port 8000
```

### Frontend
```bash
cd frontend
npm install
npm run dev
```

## Testing & Evaluation

```bash
# Deterministic offline test suite (isolated from .env & live Gemini quota)
cd backend && pytest -v

# Frontend production build
cd frontend && npm run build

# Live Gemini evaluation on dellivery_pack/sample_conversations.jsonl (requires Gemini keys)
cd backend && python scripts/run_eval.py --limit 50
```

## Deployment

- **Backend (Render):** configured via [render.yaml](render.yaml). Set `DATABASE_URL`, `TMS_API_KEY`, `GEMINI_API_KEY1..3`, `TMS_WEBHOOK_SECRET`, `CORS_ORIGINS`, `PUBLIC_WEBHOOK_URL`, and `ENABLE_EVAL_API=true`.
- **Frontend (Vercel):** configured via [frontend/vercel.json](frontend/vercel.json). Set `VITE_API_BASE_URL` to your Render backend URL.

## Honest Notes & Known Limitations

- The snapshot bundled in `frontend/src/eval_results.json` is a **live Gemini (`gemini-2.5-flash` waterfall) evaluation over all 300 samples**: **297/300 (99.0%)**, `0` errors, `0` unsafe promises, `275,453` tokens, **`₹4.1308` total (`₹0.0228` per rescued shipment, model cost only)**.
- Outbound voice calling for non-responders is not implemented in this 5-day pilot.
- Live cost-per-rescue tracks Gemini model tokens only (excludes WhatsApp Business API session charges and courier re-attempt costs).
- **Gemini free-tier throughput ceiling:** Under burst load (`c = 20` concurrent turns), free-tier Gemini keys hit `p50 = 34.6s` (`~0.28 req/s` total; see [results.md](results.md)). Replace any `429`-exhausted key (e.g. `GEMINI_API_KEY2`) or upgrade to a paid tier before running high-concurrency automated evaluations.
- `REMINDER_AUTO_ESCALATE_MINUTES` defaults to `0` (keeps reminded threads open for customer replies per `docs/discovery.md`); set a positive value (e.g. `180`) to auto-escalate silent threads to `pending_ops`.
