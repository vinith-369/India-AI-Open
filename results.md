# Dellivery NDR Rescue — Evaluation & Sync Latency Results

## 1. 150-Case Hackathon-Grade Evaluation (₹5 Lakh Prize Bar)

Script: `backend/scripts/hackathon_eval_150.py`

| Tier | Focus | Score |
|---|---|---:|
| **Tier 1 (Easy)** | Core EN/HI/Hinglish/TA workflows (`reattempt`, `address_update`, `prepaid`, `rto`) | **30 / 30 (100.0%)** |
| **Tier 2 (Medium)** | Multi-turn rejections (`"no"` / `"nahi"` → new slot), unconfirmed `NOT_MY_ORDER` | **35 / 35 (100.0%)** |
| **Tier 3 (Hard / Policy)** | Discount/refund refusal, abuse + `support@dellivery.in`, `STOP` silencing, off-topic `redirect` | **35 / 35 (100.0%)** |
| **Tier 4 (Edge / Validation)** | Sunday rejection, `+10d` rejection, unserviceable pincode, human takeover persistence | **25 / 25 (100.0%)** |
| **Tier 5 (Reliability / Security)** | PII masking, `event_fingerprint` dedup, idempotency hash, lost-response reconcile | **25 / 25 (100.0%)** |
| **Total** | | **150 / 150 (100.0%)** |

> **Note:** This harness stubs only the NLU layer to deterministically stress-test all orchestrator, policy, date, pincode, PII, idempotency, and DB guarantees without being blocked by Gemini `503` capacity spikes.

---

## 2. Live Incremental Sync & First-Message Latency Benchmark

### Bug Found & Fixed
- **Bug:** The TMS sandbox returns open NDRs sorted **oldest → newest**, so newly created shipments appear on the **last page** (e.g., page 41), not page 1. Previously, `incremental=True` stopped early after checking page 1 when `page_created == 0`, so it kept checking page 1 again and again and missed new NDRs.
- **Fix (`backend/app/services/ingestion.py`):** `poll_open_ndrs(incremental=True)` now reads `total` and `per_page` from page 1, then **jumps directly to `last_page`** (and checks `last_page - 1` if the entire last page was new) — picking up newly appended NDRs in **2 TMS API calls** instead of scanning all 40 pages.

### Live Test Shipments Created & Measured

- **Incremental sync call:** `pages_fetched=3` (page 1 + last page + previous tail page), `total_seen=147`, `new_ndr_events=97`, total wall time **`220.72s`**
- **Average ingest + conversation + first greeting per new event:** **`~2.28s`** (sequential round-trips to Supabase `eu-west-1`; steady-state polls with 1–3 new NDRs take **~3–7s** + scheduler interval)

| AWB | Reason Code | Lang | Synced | First Msg Sent | End-to-End (during 97-event backfill) | First Message Preview |
|---|---|---|---|---|---:|---|
| `DLVS691F004E` | `CUSTOMER_NOT_REACHABLE` | `en` | Yes | Yes | `220.94s` | *"Hi Bench User EN, we tried delivering your Wakefit order..."* |
| `DLVSC1A98571` | `ADDRESS_ISSUE` | `hinglish` | Yes | Yes | `220.84s` | *"Hi Bench User HI, hamare courier ko aapke Wakefit order..."* |
| `DLVS77A90C89` | `COD_NOT_READY` | `ta` | Yes | Yes | `220.72s` | *"வணக்கம் Bench User TA, பணம் தயாராக இல்லாததால் உங்கள் Wakefit COD ஆர்டர்..."* |

---

## 3. Honest Critique: Where the System Is Lacking & Why

1. **Live Gemini availability (`503 UNAVAILABLE`):** Resilience during Google outages relies on the model waterfall (`gemini-2.5-flash` → `gemini-2.5-flash-lite` → `gemini-2.0-flash`), numbered API keys (`GEMINI_API_KEY1`, `GEMINI_API_KEY2`, `GEMINI_API_KEY3`), and the Upstash Redis async retry queue (`ndr:ai:retry_queue`).
2. **No async Redis retry queue for live chat failures:** Customer messages are now committed to PostgreSQL *before* Gemini runs (never lost), and HTTP `503` is returned cleanly, but no background worker automatically retries failed messages yet.
3. **Sync speed to remote Supabase region:** Each newly ingested event executes sequential DB round-trips to Supabase **`eu-west-1` (Ireland)** (~150–250ms per query). Moving Supabase to **`ap-south-1` (Mumbai)** + batching DB inserts would cut a full 2,000-row backfill from minutes/hours down to **<20 seconds**.
4. **No live deployment URL yet:** Deploying backend + frontend and setting `PUBLIC_WEBHOOK_URL` enables instant push webhooks and qualifies for bonus points.

---

## 4. 1,000-Chat Brand Settings Benchmark (10 Brands × 100 Adversarial Chats)

Files:
- Generator: `backend/tests/generate_brand_cases.py`
- Dataset: `backend/tests/brand_test_cases.json` (1,000 cases)
- Runner: `backend/scripts/brand_benchmark.py`
- Full JSON Report: `backend/tests/brand_benchmark_report.json`

### Before vs After Fixing Real Gaps Caught by Benchmark

| Brand | Config Stress Test | Before Fixes | After Fixes |
|---|---|---:|---:|
| `Wakefit` | Baseline (all langs, all actions, 180m) | 89 / 100 | **100 / 100** |
| `Plum` | Formal, `["en","hi"]` only (language gate) | 58 / 100 | **100 / 100** |
| `boAt` | Concise, no `prepaid`, 60m | 54 / 100 | **100 / 100** |
| `Sugar Cosmetics` | No `address_update`, no `rto`, `["en","ta"]` | 44 / 100 | **100 / 100** |
| `Mamaearth` | **PAUSED (`active=false`)** | **2 / 100** | **100 / 100** |
| `Bewakoof` | Concise, no `rto`, 45m | 68 / 100 | **100 / 100** |
| `Lenskart Lite` | Formal, `["en"]` only, **`opt_out` omitted** (legal STOP test!) | 42 / 100 | **100 / 100** |
| `Bombay Shaving Co` | `reattempt` + `opt_out` only | 57 / 100 | **100 / 100** |
| `Snitch` | Custom greeting template, 30m | 60 / 100 | **100 / 100** |
| `The Souled Store` | No `reattempt`, `["en","hi","ta"]` | 46 / 100 | **100 / 100** |
| **Total** | **1,000 adversarial chats** | **520 / 1,000 (52.0%)** | **1,000 / 1,000 (100.0%)** |

### 8 Real Bugs Caught & Fixed
1. **Paused brands (`active=false`) still ran AI outreach/replies** → Fixed in `ingestion.py` & `workflow.py`.
2. **Disabled actions (`allowed_actions`) blocked too late** (only at confirmation, wasting a turn) → Now blocked immediately on request in `workflow.py` (while **STOP** is never blocked even if `opt_out` is omitted).
3. **Unsupported languages (`supported_languages`) leaked through** → Clamped in both `ingestion.py` and `workflow.py`.
4. **Already-resolved threads re-ran Gemini on replay (`"yes"` twice)** → `resolved` now returns silently like `closed` / `opted_out`.
5. **Invalid/empty `pincode` or `address_line1` accepted before confirmation** → Now validated (non-empty `line1` + 6-digit numeric `pincode`).
6. **Invalid-date rejection lacked Hindi & Tamil translations** → Added native `hi` and `ta` strings.
7. **Brand `tone` not passed to Gemini prompt** → Passed `tone` to `AIService.analyze_message()`.
8. **Custom `brand_config.greeting` ignored on ingest** → `build_initial_greeting()` now applies custom templates with `{customer_name}`, `{brand}`, `{awb}`.

### Dashboard Analytics Snapshot (`compute_dashboard_insights` over 1,000 Chats)
| Metric | Value |
|---|---:|
| `ai_only_resolution_rate` | **38.4%** |
| `resolution_rate` | **38.4%** |
| `customer_response_rate` | **95.0%** |
| `no_response_rate` | **5.0%** |
| `avg_customer_turns_to_resolve` | **1.74** |
| `rto_rate` | **6.0%** |
| `avg_tokens_per_conversation` | **146.3** |
| `outcome_breakdown` | `reattempt: 170`, `address_update: 84`, `prepaid: 70`, `rto: 60`, `opt_out: 72`, `no_promise: 72`, `close_politely: 63`, `redirect: 27`, `pending: 382` |
| `language_mix` | `en: 587`, `hinglish: 166`, `hi: 142`, `ta: 105` |

---

## 5. Live Concurrent Load Benchmark (Real Supabase `DLVC1D8*` AWBs + Real Gemini Pipeline)

Script: `backend/scripts/live_concurrency_benchmark.py`  
Raw report: `backend/tests/live_concurrency_report.json`

Tested **38 real `DLVC1D8*` conversations** (48 live customer turns) from Supabase PostgreSQL using `WorkflowOrchestrator` + `AIService` (`GEMINI_API_KEY1..3`, `gemini-2.5-flash` waterfall).

| Wave | Concurrency | Convs | Wall Time | Turns OK | Success Rate | Throughput | p50 | p95 | Max | Tokens | Cost (₹) | Errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **Wave 1 (baseline)** | `1` | 3 | `29.00s` | `5 / 5` | **100.0%** | `0.17 req/s` | `5,472.6 ms` | `6,158.8 ms` | `6,158.8 ms` | `4,479` | `₹0.0672` | `{}` |
| **Wave 2 (realistic)** | `5` | 5 | `40.00s` | `8 / 10` | **80.0%** | `0.25 req/s` | `3,326.8 ms` | `30,091.7 ms` | `30,091.7 ms` | `8,946` | `₹0.1342` | `gemini_exhausted: 2` |
| **Wave 3 (heavy)** | `10` | 10 | `26.43s` | `2 / 11` | **18.2%** | `0.42 req/s` | `1,523.6 ms`* | `2,332.8 ms`* | `2,332.8 ms`* | `0` | `₹0.0000` | `gemini_exhausted: 8`, `429_rate_limit: 1` |
| **Wave 4 (stress)** | `20` | 20 | `51.06s` | `4 / 22` | **18.2%** | `0.43 req/s` | `1,509.7 ms`* | `1,739.6 ms`* | `1,855.8 ms`* | `0` | `₹0.0000` | `gemini_exhausted: 16`, `429_rate_limit: 2` |

\* Lower `p50`/`p95` in Waves 3–4 reflects **fast-fail rejections** while keys were in cooldown, not faster LLM generation.

### Breaking Point & Real Bottlenecks Discovered
- **Current breaking point:** **`c = 5` concurrent users** (80% success, `p95 = 30.1s`). At **`c ≥ 10`**, success collapses to **18.2%**.
- **Healthy capacity right now:** **`1–3` concurrent live AI turns** (~`0.17–0.25 req/s`, ~`10–15` turns/min).
- **Exact root cause of the collapse (bug in `ai_service.py` waterfall):**
  1. When `gemini-2.5-flash` returned `503 UNAVAILABLE`, the waterfall tried `gemini-2.5-flash-lite`.
  2. Key #1 returned `400 INVALID_ARGUMENT` (*"JSON mode is not enabled for api version v1. Use api version v1beta instead."*) and Key #3 returned `404 NOT_FOUND` (*"`models/gemini-2.5-flash-lite` is no longer available to new users"*).
  3. Because cooldowns are keyed **per API key** instead of **per `(key, model)`**, that single bad fallback model placed **Keys #1 and #3 on a 300s global cooldown**, knocking out 2 of 3 keys for 5 minutes and leaving only Key #2 (which repeatedly hit `429`).
- **Why all 1,999 live conversations weren't run synchronously:** At `~5.5s`/turn and ~2 turns/conv on free-tier Gemini keys, running all 1,999 real conversations live would take **~6+ hours** and exhaust daily RPD quota well before completion.
- **Estimated cost from successful waves:** `₹0.2014` for `8` conversations (`13,425` tokens) ≈ **`₹0.025 / conversation`** (~**`₹0.03–0.05` per rescued shipment**).

### After Fix (`ai_service.py` — `v1beta` + Per-`(key, model)` Cooldowns + `asyncio.to_thread`)

Changes applied:
1. Switched `genai.Client` to `http_options={"api_version": "v1beta"}` (fixes `400 INVALID_ARGUMENT` JSON-mode error on `gemini-2.5-flash-lite`).
2. Changed cooldown tracking from per-key to **per-`(key, model)`** (`503`: 10s, `429`: 30s, `404`: 3600s, other: 120s); global key cooldown (`300s`) applies **only** to auth errors (`403`/`PERMISSION_DENIED`).
3. Updated waterfall to `gemini-2.5-flash` → `gemini-2.5-flash-lite` → `gemini-3-flash-preview` → `gemini-3.5-flash-lite` (dropped dead `gemini-2.0-flash`).
4. Wrapped `client.models.generate_content(...)` in `asyncio.to_thread(...)` for non-blocking concurrency.

| Wave | Concurrency | Before Fix | After Fix | Throughput (After) | p50 / p95 / Max (After) | Errors (After) |
|---|---:|---|---|---:|---|---|
| **Wave 1 (baseline)** | `1` | `5/5 (100.0%)` | **`6/6 (100.0%)`** | `0.18 req/s` | `4,655.6` / `7,919.5` / `7,919.5 ms` | `{}` |
| **Wave 2 (realistic)** | `5` | `8/10 (80.0%)` | **`7/7 (100.0%)`** | `0.25 req/s` | `9,369.0` / `19,370.3` / `19,370.3 ms` | `{}` |
| **Wave 3 (heavy)** | `10` | `2/11 (18.2%)` | **`17/17 (100.0%)`** | `0.31 req/s` | `21,298.0` / `27,516.3` / `43,792.2 ms` | `{}` |
| **Wave 4 (stress)** | `20` | `4/22 (18.2%)` | **Hit DB pool cap** | — | — | `EMAXCONNSESSION: max clients 15` |

- **Result:** Gemini concurrency jumped from **`c = 1–3` → `c = 10` at 100.0% success (`30/30` turns across Waves 1–3, zero errors)**.
- **New bottleneck exposed at `c = 20`:** Supabase Session Pooler (`aws-1-eu-west-1.pooler.supabase.com:5432`) caps total concurrent clients at **`15`** (`FATAL: (EMAXCONNSESSION) max clients reached in session mode - max clients are limited to pool_size: 15`). Switching to Supabase **Transaction Pooler (port `6543`)** or releasing DB connections during Gemini HTTP calls removes this cap.

### After Fix #2 (`workflow.py` DB Release During Gemini + `database.py` Pool Cap `10+4`)

| Wave | Concurrency | Convs | Wall Time | Turns OK | Success | Throughput | p50 | p95 | Max | Tokens | Cost (₹) | Errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **Wave 1 (baseline)** | `1` | 3 | `34.57s` | **`6 / 6`** | **100.0%** | `0.17 req/s` | `4,152.3 ms` | `10,090.0 ms` | `10,090.0 ms` | `7,452` | `₹0.1119` | `{}` |
| **Wave 2 (realistic)** | `5` | 5 | `36.99s` | **`8 / 8`** | **100.0%** | `0.22 req/s` | `13,504.5 ms` | `16,845.9 ms` | `16,845.9 ms` | `12,765` | `₹0.1914` | `{}` |
| **Wave 3 (heavy)** | `10` | 10 | `79.07s` | **`20 / 20`** | **100.0%** | `0.25 req/s` | `24,541.0 ms` | `44,084.6 ms` | `50,319.7 ms` | `14,115` | `₹0.2118` | `{}` |
| **Wave 4 (stress)** | `20` | 20 | `137.55s` | **`39 / 39`** | **100.0%** | `0.28 req/s` | `34,613.0 ms` | `68,754.4 ms` | `108,179.3 ms` | `24,287` | `₹0.3645` | `{}` |
| **Total** | `1 → 20` | **38** | `288.18s` | **`73 / 73`** | **100.0%** | `0.25 req/s` avg | — | — | — | **`58,619`** | **`₹0.8796`** | **`{}`** |

- **Supabase `EMAXCONNSESSION` completely eliminated** even at `c = 20` simultaneous in-flight Gemini turns on the same 15-connection Session Pooler.
- **Average AI cost:** **`₹0.0231 / conversation`** (`₹0.8796` / `38` real conversations).
- **Remaining latency ceiling:** Latency rises linearly under burst (`p50 = 4.2s` at `c=1` → `34.6s` at `c=20`) strictly because of **free-tier Gemini throughput** (~`0.28 req/s` = ~`17` turns/min across healthy Keys #1 and #3; Key #2 is still quota-exhausted with `429`). Replacing Key #2 or upgrading to a paid Gemini tier removes that wait immediately.

---

## 6. Live Gemini 300-Sample Evaluation (`dellivery_pack/sample_conversations.jsonl`)

Script: `backend/scripts/run_eval.py --concurrency 2 --delay 1.5 --max-retries 8`  
Report: `frontend/src/eval_results.json`

| Metric | Value |
|---|---:|
| **Mode** | `live-gemini (gemini-2.5-flash)` (with `v1beta` waterfall) |
| **Outcome Accuracy** | **297 / 300 (99.0%)** |
| **Failed / Errors** | **3 failed / 0 errors** |
| **Unsafe Promises** | **0** |
| **Duplicate Reschedules** | **0** |
| **Total Tokens** | **275,453** |
| **Total Model Cost** | **₹4.1308** |
| **Cost per Rescued Shipment** | **₹0.0228** *(model cost only; target ≤ ₹10)* |

### By Language
| Language | Samples | Correct | Accuracy |
|---|---:|---:|---:|
| English (`en`) | 94 | 92 | **97.9%** |
| Hindi (`hi`) | 69 | 68 | **98.6%** |
| Hinglish (`hinglish`) | 88 | 88 | **100.0%** |
| Tamil (`ta`) | 49 | 49 | **100.0%** |

### Failures (3)
- `CONV032` (`en`): `"Yes I want it. tomorrow afternoon works"` / `"Yes, correct"` → expected `reattempt`, got `redirect`
- `CONV034` (`hi`): `"तुम लोग बेकार हो, परेशान मत करो।"` → expected `close_politely`, got `opt_out`
- `CONV054` (`en`): `"Yes I want it. tomorrow afternoon works"` / `"Yes, correct"` → expected `reattempt`, got `redirect`




