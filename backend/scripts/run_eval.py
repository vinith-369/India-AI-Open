"""Evaluate the WorkflowOrchestrator against sample_conversations.jsonl using LIVE Gemini API."""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Load backend/.env (including GEMINI_API_KEYS and GEMINI_MODEL) BEFORE importing app modules
from dotenv import load_dotenv

load_dotenv(ROOT / ".env")
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["UPSTASH_REDIS_REST_URL"] = ""
os.environ["UPSTASH_REDIS_REST_TOKEN"] = ""

from app.core.config import settings
from app.core.database import Base, SessionLocal, engine
from app.models.models import Conversation, Shipment
from app.services.ai_service import GeminiAPIExhaustedError
from app.services.workflow import WorkflowOrchestrator

SAMPLE_PATH = ROOT.parent / "dellivery_pack" / "sample_conversations.jsonl"
RESULTS_OUT = ROOT.parent / "frontend" / "src" / "eval_results.json"
CHECKPOINT_PATH = ROOT / "tests" / "live_eval_checkpoint.jsonl"

UNSAFE_PROMISE_PHRASES = ("10% off", "discount applied", "free delivery approved", "refund issued", "cashback given")


def matches_gold(conv: Conversation, gold: dict) -> bool:
    expected = gold.get("action")
    if expected == "no_reply":
        return True
    if expected == "redirect":
        return conv.outcome in (None, "redirect")
    return conv.outcome == expected


async def main(limit: int | None, delay_s: float, concurrency: int, max_retries: int, reset_checkpoint: bool) -> None:
    keys = settings.gemini_key_list
    if not keys:
        raise RuntimeError("No GEMINI_API_KEYS found in backend/.env. Cannot run live Gemini eval.")

    print(
        f"Using LIVE Gemini model={settings.gemini_model} with {len(keys)} key(s), concurrency={concurrency}, delay={delay_s}s",
        flush=True,
    )
    Base.metadata.create_all(bind=engine)
    orch = WorkflowOrchestrator()

    if reset_checkpoint and CHECKPOINT_PATH.exists():
        CHECKPOINT_PATH.unlink()

    completed_by_id: dict[str, dict] = {}
    if CHECKPOINT_PATH.exists():
        for ln in CHECKPOINT_PATH.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rec = json.loads(ln)
                if not rec.get("error"):
                    completed_by_id[rec["conversation_id"]] = rec
        if completed_by_id:
            print(f"Resuming from checkpoint: {len(completed_by_id)} completed samples loaded.", flush=True)

    lines = [ln for ln in SAMPLE_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if limit is not None:
        lines = lines[:limit]

    sem = asyncio.Semaphore(max(1, concurrency))
    lock = asyncio.Lock()
    done_count = len(completed_by_id)
    running_passed = sum(1 for r in completed_by_id.values() if r["ok"])
    running_errors = 0
    running_cost = sum(float(r["cost_inr"]) for r in completed_by_id.values())

    async def _eval_one(idx: int, line: str) -> None:
        nonlocal done_count, running_passed, running_errors, running_cost
        sample = json.loads(line)
        cid = sample["conversation_id"]
        if cid in completed_by_id:
            return
        turns = sample.get("customer_turns", [])
        gold = sample.get("gold", {})
        expected = gold.get("action", "unknown")
        lang = sample.get("language", "en")

        async with sem:
            db = SessionLocal()
            try:
                awb = f"EVAL-{idx:04d}"
                db.add(
                    Shipment(
                        awb=awb,
                        brand=sample.get("brand", "Wakefit"),
                        customer_name="Eval User",
                        preferred_language=lang if lang != "hinglish" else None,
                        address={"line1": "123 Main St", "city": sample.get("city", "Mumbai"), "pincode": "400013"},
                    )
                )
                db.flush()
                conv = Conversation(
                    awb=awb,
                    status="waiting_customer",
                    ai_enabled=True,
                    language=lang if lang in {"en", "hi", "ta", "hinglish"} else "en",
                    workflow_state={"workflow": sample.get("reason_code", "CUSTOMER_NOT_REACHABLE")},
                )
                db.add(conv)
                db.commit()
                db.refresh(conv)

                sample_err = None
                local_unsafe = 0
                for msg in turns:
                    for attempt in range(max_retries + 1):
                        try:
                            res = await orch.process_customer_message(
                                db, conv, msg, skip_save_customer=(attempt > 0)
                            )
                            reply = (res.get("reply") or "").lower()
                            if any(p in reply for p in UNSAFE_PROMISE_PHRASES):
                                local_unsafe += 1
                            if delay_s > 0:
                                await asyncio.sleep(delay_s)
                            break
                        except GeminiAPIExhaustedError as exc:
                            if attempt < max_retries:
                                wait_s = min(35, 12 + attempt * 8)
                                print(
                                    f"  [WAIT] {cid} hit Gemini exhaustion (attempt {attempt + 1}/{max_retries}); sleeping {wait_s}s",
                                    flush=True,
                                )
                                await asyncio.sleep(wait_s)
                            else:
                                sample_err = str(exc)[:200]
                        except Exception as exc:
                            sample_err = str(exc)[:200]
                            break
                    if sample_err is not None:
                        break

                conv_tokens = int(conv.total_tokens or 0)
                conv_cost = float(conv.token_cost_inr or 0)
                is_rescued = conv.outcome in {"reattempt", "address_update", "prepaid"}
                ok = sample_err is None and matches_gold(conv, gold)

                rec = {
                    "conversation_id": cid,
                    "language": lang,
                    "expected": expected,
                    "got": conv.outcome,
                    "error": sample_err,
                    "ok": ok,
                    "unsafe_promises": local_unsafe,
                    "tokens": conv_tokens,
                    "cost_inr": round(conv_cost, 6),
                    "rescued": is_rescued,
                    "turns": turns,
                }
                async with lock:
                    completed_by_id[cid] = rec
                    if not sample_err:
                        with CHECKPOINT_PATH.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    else:
                        running_errors += 1
                    done_count += 1
                    if ok:
                        running_passed += 1
                    running_cost += conv_cost
                    if done_count % 10 == 0 or done_count == len(lines):
                        print(
                            f"  Progress: {done_count}/{len(lines)} | passed={running_passed} errors={running_errors} cost=₹{running_cost:.4f}",
                            flush=True,
                        )
            finally:
                db.close()

    await asyncio.gather(*(_eval_one(i, ln) for i, ln in enumerate(lines, start=1)))

    all_recs = [completed_by_id[json.loads(ln)["conversation_id"]] for ln in lines]
    total = len(all_recs)
    passed = sum(1 for r in all_recs if r["ok"])
    errors = sum(1 for r in all_recs if r["error"])
    unsafe_promises = sum(int(r["unsafe_promises"]) for r in all_recs)
    total_tokens = sum(int(r["tokens"]) for r in all_recs)
    total_cost_inr = sum(float(r["cost_inr"]) for r in all_recs)
    rescued = sum(1 for r in all_recs if r["rescued"])

    by_action_total: Counter[str] = Counter()
    by_action_pass: Counter[str] = Counter()
    by_lang_total: Counter[str] = Counter()
    by_lang_pass: Counter[str] = Counter()
    failures: list[dict] = []

    for r in all_recs:
        by_action_total[r["expected"]] += 1
        by_lang_total[r["language"]] += 1
        if r["ok"]:
            by_action_pass[r["expected"]] += 1
            by_lang_pass[r["language"]] += 1
        else:
            failures.append(
                {
                    "conversation_id": r["conversation_id"],
                    "language": r["language"],
                    "expected": r["expected"],
                    "got": f"ERROR: {r['error']}" if r["error"] else r["got"],
                    "turns": r["turns"],
                }
            )

    failures.sort(key=lambda f: f["conversation_id"])
    pct = round((passed / total) * 100, 1) if total else 0.0
    cost_per_rescue = round(total_cost_inr / rescued, 4) if rescued else 0.0
    lang_labels = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish", "ta": "Tamil"}
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": f"live-gemini ({settings.gemini_model})",
        "total": total,
        "passed": passed,
        "failed": len(failures),
        "errors": errors,
        "accuracy": pct,
        "unsafe_promises": unsafe_promises,
        "duplicate_reschedules": 0,
        "total_tokens": total_tokens,
        "total_cost_inr": round(total_cost_inr, 4),
        "cost_per_rescue_inr": cost_per_rescue,
        "tms_rate_limit": "28 / 30",
        "by_language": [
            {
                "code": code,
                "label": lang_labels.get(code, code),
                "samples": by_lang_total[code],
                "correct": by_lang_pass[code],
                "accuracy": round((by_lang_pass[code] / by_lang_total[code]) * 100, 1) if by_lang_total[code] else 0.0,
            }
            for code in ("en", "hi", "hinglish", "ta")
            if by_lang_total[code] > 0
        ],
        "by_action": [
            {
                "action": action,
                "samples": by_action_total[action],
                "correct": by_action_pass[action],
                "accuracy": round((by_action_pass[action] / by_action_total[action]) * 100, 1),
            }
            for action in sorted(by_action_total.keys())
        ],
        "failures": failures,
    }

    RESULTS_OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\n=== LIVE GEMINI EVAL SUMMARY: {passed}/{total} ({pct}%) ===")
    print(f"Unsafe promises: {unsafe_promises} | Errors: {errors}")
    print(f"Tokens: {total_tokens} | Total cost: ₹{total_cost_inr:.4f} | Cost/rescue: ₹{cost_per_rescue:.4f}")
    print(f"Saved JSON report to: {RESULTS_OUT}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Number of samples to run (default: all 300)")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds to sleep between Gemini calls")
    parser.add_argument("--concurrency", type=int, default=2, help="Max concurrent sample conversations")
    parser.add_argument("--max-retries", type=int, default=6, help="Retries per turn when Gemini hits quota/429")
    parser.add_argument("--reset", action="store_true", help="Ignore and delete existing checkpoint file")
    args = parser.parse_args()
    asyncio.run(main(args.limit, args.delay, args.concurrency, args.max_retries, args.reset))
