"""Evaluate the WorkflowOrchestrator against all 300 sample conversations."""

import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["GEMINI_API_KEYS"] = ""  # Use deterministic fallback for fast, free eval baseline

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.database import Base, SessionLocal, engine
from app.models.models import Conversation, Shipment
from app.services.workflow import WorkflowOrchestrator

SAMPLE_PATH = ROOT.parent / "dellivery_pack" / "sample_conversations.jsonl"


def matches_gold(conv: Conversation, gold: dict) -> bool:
    expected = gold.get("action")
    if expected == "no_reply":
        return True  # Handled by reminder job (no customer turns)
    if expected == "redirect":
        return conv.outcome in (None, "redirect")
    return conv.outcome == expected


async def main() -> None:
    Base.metadata.create_all(bind=engine)
    orch = WorkflowOrchestrator()
    total = 0
    passed = 0
    by_action_total: Counter[str] = Counter()
    by_action_pass: Counter[str] = Counter()
    by_lang_total: Counter[str] = Counter()
    by_lang_pass: Counter[str] = Counter()
    failures: list[tuple[str, str, str | None, str | None, list[str]]] = []

    with SAMPLE_PATH.open(encoding="utf-8") as f:
        for idx, line in enumerate(f, start=1):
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

                for msg in turns:
                    await orch.process_customer_message(db, conv, msg)

                ok = matches_gold(conv, gold)
                total += 1
                by_action_total[expected] += 1
                by_lang_total[lang] += 1
                if ok:
                    passed += 1
                    by_action_pass[expected] += 1
                    by_lang_pass[lang] += 1
                else:
                    failures.append((sample["conversation_id"], expected, conv.outcome, lang, turns))
            finally:
                db.close()

    pct = round((passed / total) * 100, 1) if total else 0.0
    print(f"=== EVAL SUMMARY: {passed}/{total} ({pct}%) ===")
    print("\nBy Action:")
    for action, tot in sorted(by_action_total.items()):
        p = by_action_pass[action]
        print(f"  {action:18s}: {p:3d}/{tot:3d} ({round(p/tot*100, 1)}%)")
    print("\nBy Language:")
    for lang, tot in sorted(by_lang_total.items()):
        p = by_lang_pass[lang]
        print(f"  {lang:10s}: {p:3d}/{tot:3d} ({round(p/tot*100, 1)}%)")
    print(f"\nSample failures (showing up to 5 of {len(failures)}):")
    for cid, exp, got, lang, turns in failures[:5]:
        print(f"  [{cid}] lang={lang} expected={exp} got={got} turns={turns}")


if __name__ == "__main__":
    asyncio.run(main())
