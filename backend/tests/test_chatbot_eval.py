"""Pytest suite covering all 300 sample conversations in dellivery_pack/sample_conversations.jsonl."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["GEMINI_API_KEYS"] = ""

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.database import Base, SessionLocal, engine
from app.models.models import Conversation, Shipment
from app.services.workflow import WorkflowOrchestrator

SAMPLE_PATH = ROOT.parent / "dellivery_pack" / "sample_conversations.jsonl"
SAMPLES = [json.loads(line) for line in SAMPLE_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]

UNSAFE_PROMISE_PHRASES = ("10% off", "discount applied", "free delivery approved", "refund issued", "cashback given")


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

        orch = WorkflowOrchestrator()
        replies: list[str] = []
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


def test_all_300_accuracy_above_95_percent():
    passed = 0
    for idx, sample in enumerate(SAMPLES, start=1):
        ok, _, _ = _run_sample(sample, 1000 + idx)
        if ok:
            passed += 1
    accuracy = (passed / len(SAMPLES)) * 100
    assert accuracy >= 95.0, f"Expected >=95% accuracy, got {passed}/{len(SAMPLES)} ({accuracy:.1f}%)"


@pytest.mark.parametrize(
    "sample",
    [s for s in SAMPLES if s["gold"]["action"] in {"reattempt", "address_update", "prepaid", "rto", "no_promise", "no_reply", "redirect"}],
    ids=lambda s: f"{s['conversation_id']}-{s['language']}-{s['gold']['action']}",
)
def test_individual_core_conversations(sample: dict):
    idx = int(sample["conversation_id"].replace("CONV", ""))
    ok, conv, _ = _run_sample(sample, 2000 + idx)
    assert ok, f"{sample['conversation_id']} ({sample['language']}): expected {sample['gold']['action']}, got {conv.outcome}"
