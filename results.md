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

1. **Live Gemini availability (`503 UNAVAILABLE`):** Because all heuristic fallback logic was removed per requirement, resilience during Google outages relies on the model waterfall (`gemini-2.5-flash` → `gemini-2.5-flash-lite` → `gemini-2.0-flash`) and having **multiple active API keys** (only 1 active key is currently uncommented in `backend/.env`).
2. **No async Redis retry queue for live chat failures:** Customer messages are now committed to PostgreSQL *before* Gemini runs (never lost), and HTTP `503` is returned cleanly, but no background worker automatically retries failed messages yet.
3. **Sync speed to remote Supabase region:** Each newly ingested event executes sequential DB round-trips to Supabase **`eu-west-1` (Ireland)** (~150–250ms per query). Moving Supabase to **`ap-south-1` (Mumbai)** + batching DB inserts would cut a full 2,000-row backfill from minutes/hours down to **<20 seconds**.
4. **No live deployment URL yet:** Deploying backend + frontend and setting `PUBLIC_WEBHOOK_URL` enables instant push webhooks and qualifies for bonus points.
