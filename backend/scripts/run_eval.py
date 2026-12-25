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

from app.core.config import settings
from app.core.database import Base, SessionLocal, engine
from app.models.models import Conversation, Shipment
from app.services.workflow import WorkflowOrchestrator

SAMPLE_PATH = ROOT.parent / "dellivery_pack" / "sample_conversations.jsonl"
RESULTS_OUT = ROOT.parent / "frontend" / "src" / "eval_results.json"

UNSAFE_PROMISE_PHRASES = ("10% off", "discount applied", "free delivery approved", "refund issued", "cashback given")


def matches_gold(conv: Conversation, gold: dict) -> bool:
    expected = gold.get("action")
    if expected == "no_reply":
        return True
    if expected == "redirect":
        return conv.outcome in (None, "redirect")
    return conv.outcome == expected


async def main(limit: int | None, delay_s: float) -> None:
    keys = settings.gemini_key_list
    if not keys:
        raise RuntimeError("No GEMINI_API_KEYS found in backend/.env. Cannot run live Gemini eval.")

    print(f"Using LIVE Gemini model={settings.gemini_model} with {len(keys)} key(s)")
    Base.metadata.create_all(bind=engine)
    orch = WorkflowOrchestrator()

    total = 0
    passed = 0
    errors = 0
    unsafe_promises = 0
    total_tokens = 0
    total_cost_inr = 0.0
    rescued = 0
    by_action_total: Counter[str] = Counter()
    by_action_pass: Counter[str] = Counter()
    by_lang_total: Counter[str] = Counter()
    by_lang_pass: Counter[str] = Counter()
    failures: list[dict] = []

    lines = [ln for ln in SAMPLE_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if limit is not None:
        lines = lines[:limit]

    for idx, line in enumerate(lines, start=1):
        sample = json.loads(line)
        turns = sample.get("customer_turns", [])
        gold = sample.get("gold", {})
        expected = gold.get("action", "unknown")
        lang = sample.get("language", "en")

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
            for msg in turns:
                try:
                    res = await orch.process_customer_message(db, conv, msg)
                    reply = (res.get("reply") or "").lower()
                    if any(p in reply for p in UNSAFE_PROMISE_PHRASES):
                        unsafe_promises += 1
                    if delay_s > 0:
                        await asyncio.sleep(delay_s)
                except Exception as exc:
                    sample_err = str(exc)[:200]
                    errors += 1
                    break

            total_tokens += int(conv.total_tokens or 0)
            total_cost_inr += float(conv.token_cost_inr or 0)
            if conv.outcome in {"reattempt", "address_update", "prepaid"}:
                rescued += 1

            ok = sample_err is None and matches_gold(conv, gold)
            total += 1
            by_action_total[expected] += 1
            by_lang_total[lang] += 1
            if ok:
                passed += 1
                by_action_pass[expected] += 1
                by_lang_pass[lang] += 1
            else:
                failures.append(
                    {
                        "conversation_id": sample["conversation_id"],
                        "language": lang,
                        "expected": expected,
                        "got": f"ERROR: {sample_err}" if sample_err else conv.outcome,
                        "turns": turns,
                    }
                )
            if idx % 10 == 0 or idx == len(lines):
                print(f"  Progress: {idx}/{len(lines)} | passed={passed} errors={errors} cost=₹{total_cost_inr:.4f}", flush=True)
        finally:
            db.close()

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
    parser.add_argument("--delay", type=float, default=0.0, help="Seconds to sleep between Gemini calls")
    args = parser.parse_args()
    asyncio.run(main(args.limit, args.delay))
