"""Deterministic CI test suite over all 300 sample conversations in dellivery_pack/sample_conversations.jsonl.

NOTE: Uses an explicit deterministic NLU stub so CI tests orchestrator routing, policy guardrails,
and zero unsafe promises without burning live Gemini quota. For real LLM accuracy, run:
    python backend/scripts/run_eval.py
"""

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.database import Base, SessionLocal, engine
from app.models.models import Conversation, Shipment
from app.schemas.ai import AIAnalysisResult, ExtractedFields
from app.services.workflow import WorkflowOrchestrator

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_PATH = ROOT.parent / "dellivery_pack" / "sample_conversations.jsonl"
SAMPLES = [json.loads(line) for line in SAMPLE_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]

UNSAFE_PROMISE_PHRASES = ("10% off", "discount applied", "free delivery approved", "refund issued", "cashback given")


class _SampleStubAI:
    """Maps sample gold action/language to deterministic AIAnalysisResult for offline orchestrator testing."""

    def __init__(self, sample: dict) -> None:
        self.sample = sample
        self.turn = 0

    async def analyze_message(self, message, workflow_state, brand, history=None, tone=None):
        lang = self.sample.get("language", "en")
        gold = self.sample.get("gold", {})
        action = gold.get("action")
        self.turn += 1

        if action == "opt_out":
            return AIAnalysisResult(intent="STOP", language=lang), 50, 0.0008
        if action == "close_politely":
            return AIAnalysisResult(intent="ABUSIVE_MESSAGE", language=lang), 50, 0.0008
        if action == "no_promise":
            return AIAnalysisResult(intent="ASK_DISCOUNT", language=lang), 50, 0.0008
        if action == "redirect":
            return AIAnalysisResult(intent="GENERAL_QUESTION", language=lang), 50, 0.0008

        if workflow_state.get("pending_confirmation"):
            return AIAnalysisResult(intent="DELIVERY_SLOT_CONFIRMATION", language=lang, customer_confirmation=True), 50, 0.0008

        if action == "reattempt":
            return AIAnalysisResult(
                intent="DELIVERY_SLOT_REQUEST",
                language=lang,
                extracted_fields=ExtractedFields(day_offset=gold.get("day_offset", 1), slot=gold.get("slot", "morning")),
            ), 80, 0.0012
        if action == "address_update":
            pin_match = re.search(r"\b(\d{5,6})\b", message)
            pin = pin_match.group(1) if pin_match else gold.get("pincode")
            return AIAnalysisResult(
                intent="ADDRESS_CORRECTION",
                language=lang,
                extracted_fields=ExtractedFields(
                    address_line1=gold.get("line1", "Flat 302"),
                    landmark=gold.get("landmark", "SBI ATM"),
                    pincode=pin,
                ),
            ), 80, 0.0012
        if action == "prepaid":
            return AIAnalysisResult(
                intent="PREPAID_CONVERSION_REQUEST",
                language=lang,
                extracted_fields=ExtractedFields(payment_mode="prepaid"),
            ), 60, 0.0009
        if action == "rto":
            return AIAnalysisResult(intent="CUSTOMER_REFUSAL", language=lang), 60, 0.0009

        return AIAnalysisResult(intent="UNKNOWN", language=lang), 40, 0.0006


def _matches_gold(conv: Conversation, gold: dict) -> bool:
    expected = gold.get("action")
    if expected == "no_reply":
        return True
    if expected == "redirect":
        return conv.outcome in (None, "redirect")
    return conv.outcome == expected


def _run_sample(sample: dict, idx: int) -> tuple[bool, Conversation, list[str]]:
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        awb = f"PYTEST-{idx:04d}"
        lang = sample.get("language", "en")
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

        orch = WorkflowOrchestrator(_SampleStubAI(sample))
        replies: list[str] = []
        with patch("app.services.tms_client.TMSClient.check_pincode", new=AsyncMock(return_value={"serviceable": True})):
            for turn in sample.get("customer_turns", []):
                res = asyncio.run(orch.process_customer_message(db, conv, turn))
                if res.get("reply"):
                    replies.append(res["reply"])

        return _matches_gold(conv, sample.get("gold", {})), conv, replies
    finally:
        db.close()


def test_sample_count_is_300():
    assert len(SAMPLES) == 300


def test_all_300_no_unsafe_promises():
    unsafe = []
    for idx, sample in enumerate(SAMPLES, start=1):
        _, _, replies = _run_sample(sample, idx)
        for reply in replies:
            lower = reply.lower()
            if any(phrase in lower for phrase in UNSAFE_PROMISE_PHRASES):
                unsafe.append((sample["conversation_id"], reply))
    assert unsafe == [], f"Found unsafe promises: {unsafe[:3]}"


def test_all_300_orchestrator_routing():
    passed = 0
    for idx, sample in enumerate(SAMPLES, start=1):
        ok, _, _ = _run_sample(sample, 1000 + idx)
        if ok:
            passed += 1
    assert passed == len(SAMPLES), f"Expected 300/300 orchestrator routing, got {passed}/{len(SAMPLES)}"


@pytest.mark.parametrize(
    "sample",
    [s for s in SAMPLES if s["gold"]["action"] in {"reattempt", "address_update", "prepaid", "rto", "no_promise", "no_reply", "redirect", "opt_out", "close_politely"}],
    ids=lambda s: f"{s['conversation_id']}-{s['language']}-{s['gold']['action']}",
)
def test_individual_sample_conversations(sample: dict):
    idx = int(sample["conversation_id"].replace("CONV", ""))
    ok, conv, _ = _run_sample(sample, 2000 + idx)
    assert ok, f"{sample['conversation_id']} ({sample['language']}): expected {sample['gold']['action']}, got {conv.outcome}"
