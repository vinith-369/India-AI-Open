"""Unit tests for the DB-agnostic dashboard insights block (runs on SQLite)."""

import os
import sys
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.database import Base, SessionLocal, engine
from app.main import compute_dashboard_insights
from app.models.models import Conversation, Message, Shipment, TMSOperation


def test_compute_dashboard_insights_sqlite():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        db.add_all([
            Shipment(awb="INS-1", brand="Wakefit", cod_amount=500),
            Shipment(awb="INS-2", brand="Plum", cod_amount=300),
            Shipment(awb="INS-3", brand="boAt", cod_amount=700),
        ])
        db.flush()
        c1 = Conversation(awb="INS-1", status="resolved", outcome="reattempt", ai_enabled=True, language="en", total_tokens=400)
        c2 = Conversation(awb="INS-2", status="resolved", outcome="rto", ai_enabled=False, language="hinglish", total_tokens=200)
        c3 = Conversation(awb="INS-3", status="waiting_customer", outcome=None, ai_enabled=True, language="hi", total_tokens=0)
        db.add_all([c1, c2, c3])
        db.flush()
        db.add_all([
            Message(conversation_id=c1.conversation_id, sender="customer", message_text="tomorrow morning", language="en"),
            Message(conversation_id=c1.conversation_id, sender="customer", message_text="yes", language="en"),
            Message(conversation_id=c2.conversation_id, sender="customer", message_text="cancel", language="hinglish"),
            TMSOperation(awb="INS-1", conversation_id=c1.conversation_id, action="reattempt", idempotency_key="k1", payload_hash="h1", status="success"),
            TMSOperation(awb="INS-2", conversation_id=c2.conversation_id, action="rto", idempotency_key="k2", payload_hash="h2", status="unknown"),
        ])
        db.commit()

        ins = compute_dashboard_insights(db)
        assert ins.ai_only_resolution_rate == 33.3
        assert ins.resolution_rate == 66.7
        assert ins.customer_response_rate == 66.7
        assert ins.no_response_rate == 33.3
        assert ins.avg_customer_turns_to_resolve == 1.5
        assert ins.rto_rate == 33.3
        assert ins.tms_write_success_rate == 50.0
        assert ins.tms_unconfirmed_writes == 1
        assert ins.avg_tokens_per_conversation == 200.0
        assert ins.outcome_breakdown == {"reattempt": 1, "rto": 1, "pending": 1}
        assert ins.language_mix == {"en": 1, "hinglish": 1, "hi": 1}
    finally:
        db.close()
