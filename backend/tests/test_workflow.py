import asyncio
import os

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

from app.core.database import Base, SessionLocal, engine
from app.core.pii import mask_pii
from app.models.models import Conversation, Shipment
from app.services.workflow import WorkflowOrchestrator


def _make_conv(db, awb: str, reason: str) -> Conversation:
    db.add(Shipment(awb=awb, brand="Wakefit", customer_name="Test User", address={"city": "Mumbai", "pincode": "400013"}))
    db.flush()
    conv = Conversation(awb=awb, status="waiting_customer", workflow_state={"workflow": reason})
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def test_mask_pii():
    assert "[PHONE_REDACTED]" in mask_pii("Call me on 9167021521 please")
    assert "9167021521" not in mask_pii("Call me on +91 9167021521")


def test_reattempt_flow():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    orch = WorkflowOrchestrator()
    conv = _make_conv(db, "AWB-TEST-1", "CUSTOMER_NOT_REACHABLE")

    res1 = asyncio.run(orch.process_customer_message(db, conv, "Main ghar pe nahi tha, parso subah theek hai"))
    assert res1["analysis"]["language"] == "hinglish"
    assert res1["analysis"]["extracted_fields"]["slot"] == "morning"

    res2 = asyncio.run(orch.process_customer_message(db, conv, "Haan sahi hai"))
    assert res2["status"] == "resolved"
    assert res2["outcome"] == "reattempt"
    db.close()


def test_stop_opt_out():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    orch = WorkflowOrchestrator()
    conv = _make_conv(db, "AWB-TEST-2", "CUSTOMER_NOT_REACHABLE")

    res = asyncio.run(orch.process_customer_message(db, conv, "STOP"))
    assert res["status"] == "opted_out"
    assert res["outcome"] == "opt_out"
    assert conv.ai_enabled is False
    db.close()
