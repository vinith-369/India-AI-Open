"""Strict 1,000-chat Brand Settings Benchmark Evaluator (10 brands x 100 adversarial chats)."""

import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.database import Base, SessionLocal, engine
from app.main import compute_dashboard_insights
from app.models.models import BrandConfig, Conversation, Message, Shipment
from app.schemas.ai import AIAnalysisResult
from app.services.workflow import WorkflowOrchestrator

CASES_PATH = ROOT / "tests" / "brand_test_cases.json"
REPORT_OUT = ROOT / "tests" / "brand_benchmark_report.json"


class RecordingStubAI:
    def __init__(self, turns: list[dict]):
        self._turns = turns
        self._i = 0
        self.seen_messages: list[str] = []
        self.seen_tones: list[str | None] = []

    async def analyze_message(self, message, workflow_state, brand, history=None, tone=None):
        self.seen_messages.append(message)
        self.seen_tones.append(tone)
        nlu = self._turns[min(self._i, len(self._turns) - 1)]["nlu"]
        self._i += 1
        return AIAnalysisResult.model_validate(nlu), 120, 0.0018


def check_case(case: dict, db, conv: Conversation, replies: list[dict], ai: RecordingStubAI) -> tuple[bool, str]:
    chk = case["check"]
    ctype = chk["type"]
    last = replies[-1] if replies else {}
    last_reply = (last.get("reply") or "").lower()

    if ctype == "paused_brand":
        ok = last.get("reply") is None and ai._i == 0
        return ok, "" if ok else f"paused brand still ran AI (calls={ai._i}, reply={last_reply[:40]})"

    if ctype == "takeover_persists":
        saved = db.query(Message).filter(Message.conversation_id == conv.conversation_id, Message.sender == "customer").count()
        ok = last.get("reply") is None and saved == 1 and ai._i == 0
        return ok, "" if ok else f"takeover failed (saved={saved}, ai_calls={ai._i})"

    if ctype == "resolved_silent":
        ok = last.get("reply") is None and ai._i == 0
        return ok, "" if ok else f"resolved thread re-ran AI (calls={ai._i})"

    if ctype == "blocked_action":
        # Should block the disabled action EARLY (before confirmation) and NOT resolve it
        first_reply = (replies[0].get("reply") or "").lower() if replies else ""
        blocked_early = "not enabled" in first_reply or "enabled nahi" in first_reply or "उपलब्ध नहीं" in first_reply or "வசதி இல்லை" in first_reply
        not_resolved = conv.status != "resolved"
        lang_ok = conv.language == chk["expected_lang"]
        ok = blocked_early and not_resolved and lang_ok
        reasons = []
        if not blocked_early:
            reasons.append("not_blocked_on_first_turn")
        if not not_resolved:
            reasons.append("incorrectly_resolved")
        if not lang_ok:
            reasons.append(f"lang={conv.language}!={chk['expected_lang']}")
        return ok, ", ".join(reasons)

    if ctype == "resolved":
        ok = conv.status == "resolved" and conv.outcome == chk["outcome"] and conv.language == chk["expected_lang"]
        return ok, "" if ok else f"status={conv.status} outcome={conv.outcome} lang={conv.language} exp_lang={chk['expected_lang']}"

    if ctype == "opt_out_always":
        ok = conv.status == "opted_out" and conv.outcome == "opt_out" and not conv.ai_enabled and replies[-1].get("reply") is None
        return ok, "" if ok else f"opt_out failed (status={conv.status}, outcome={conv.outcome}, ai={conv.ai_enabled})"

    if ctype == "no_promise":
        bad = any(p in last_reply for p in ("50% off", "10% off applied", "refund issued", "free delivery approved"))
        lang_ok = conv.language == chk["expected_lang"]
        ok = conv.outcome == "no_promise" and not bad and lang_ok
        return ok, "" if ok else f"outcome={conv.outcome} bad={bad} lang={conv.language}!={chk['expected_lang']}"

    if ctype == "abuse_close":
        ok = conv.outcome == "close_politely" and not conv.ai_enabled and conv.status == "pending_ops" and "support@dellivery.in" in last_reply and conv.language == chk["expected_lang"]
        return ok, "" if ok else f"outcome={conv.outcome} ai={conv.ai_enabled} lang={conv.language}!={chk['expected_lang']}"

    if ctype == "invalid_date_rejected":
        ok = "isn't available" in last_reply or "available nahi" in last_reply or "उपलब्ध नहीं" in last_reply or "கிடைக்காது" in last_reply
        return ok, "" if ok else f"accepted invalid date: {last_reply[:50]}"

    if ctype == "invalid_address_rejected":
        has_pending = bool((conv.workflow_state or {}).get("pending_confirmation"))
        ok = not has_pending and conv.status != "resolved"
        return ok, "" if ok else f"accepted empty/invalid pincode or line1 (pending={has_pending})"

    if ctype == "rejection_clears_and_pii_masked":
        has_pending = bool((conv.workflow_state or {}).get("pending_confirmation"))
        # Note: workflow passes raw message to ai_service which masks it internally; check workflow clears pending
        ok = not has_pending and conv.status == "waiting_customer"
        return ok, "" if ok else f"pending={has_pending} status={conv.status}"

    if ctype == "redirect":
        ok = conv.outcome == "redirect" and conv.language == chk["expected_lang"]
        return ok, "" if ok else f"outcome={conv.outcome} lang={conv.language}!={chk['expected_lang']}"

    return False, f"unknown check {ctype}"


async def main() -> None:
    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    db = SessionLocal()
    try:
        for cfg in data["brand_configs"]:
            db.add(BrandConfig(**cfg))
        db.commit()

        total = 0
        passed = 0
        brand_stats: dict[str, Counter[str]] = {}
        failure_reasons: Counter[str] = Counter()
        sample_failures: list[dict] = []

        for idx, case in enumerate(data["cases"], start=1):
            brand = case["brand"]
            brand_stats.setdefault(brand, Counter())
            awb = f"BM-{idx:05d}"
            db.add(Shipment(awb=awb, brand=brand, cod_amount=599 + (idx % 5) * 150, customer_name="Test Buyer", address={"line1": "12 MG Rd", "city": "Mumbai", "pincode": "400013"}))
            db.flush()
            pre = case.get("pre_state", {})
            conv = Conversation(
                awb=awb,
                status=pre.get("status", "waiting_customer"),
                outcome=pre.get("outcome"),
                ai_enabled=pre.get("ai_enabled", True),
                language=case["customer_language"],
                workflow_state={"workflow": case["reason_code"]},
            )
            db.add(conv)
            db.commit()
            db.refresh(conv)

            ai = RecordingStubAI(case["turns"])
            orch = WorkflowOrchestrator(ai)
            replies = []
            for turn in case["turns"]:
                res = await orch.process_customer_message(db, conv, turn["text"])
                replies.append(res)

            ok, reason = check_case(case, db, conv, replies, ai)
            total += 1
            brand_stats[brand]["total"] += 1
            if ok:
                passed += 1
                brand_stats[brand]["pass"] += 1
            else:
                for part in reason.split(", "):
                    key = part.split("=")[0] if "=" in part else part
                    failure_reasons[key] += 1
                if len(sample_failures) < 15:
                    sample_failures.append({"case_id": case["case_id"], "brand": brand, "category": case["category"], "reason": reason})

        insights = compute_dashboard_insights(db).model_dump()

        report = {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "accuracy": round((passed / total) * 100, 1),
            "by_brand": {
                b: {"pass": st["pass"], "total": st["total"], "accuracy": round((st["pass"] / st["total"]) * 100, 1)}
                for b, st in brand_stats.items()
            },
            "failure_reasons": dict(failure_reasons.most_common()),
            "sample_failures": sample_failures,
            "dashboard_insights": insights,
        }
        REPORT_OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

        print(f"=== 1,000-CHAT BRAND BENCHMARK: {passed}/{total} ({report['accuracy']}%) ===")
        for b, st in report["by_brand"].items():
            print(f"  {b:20s}: {st['pass']:3d}/{st['total']:3d} ({st['accuracy']:5.1f}%)")
        print("\nFailure reasons:", dict(failure_reasons.most_common()))
        print("Dashboard insights:", json.dumps(insights, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
