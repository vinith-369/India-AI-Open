"""Comprehensive unit & API tests for PII safety, orchestrator logic, TMS reliability, timeline, and Hindi/Tamil replies."""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import Base, SessionLocal, engine
from app.core.dates import today_ist
from app.core.pii import (
    mask_pii,
    mask_pii_for_logs,
    redact_address_confirmation_text,
    sanitize_workflow_state_for_llm,
)
from app.core.redis_client import get_cached_metrics, invalidate_metrics_cache
from app.main import app, orchestrator
from app.models.models import (
    BrandConfig,
    Conversation,
    Message,
    NDREvent,
    Shipment,
    ShipmentTimeline,
    TMSOperation,
)
from app.schemas.ai import AIAnalysisResult, ExtractedFields
from app.services.ai_service import GeminiAPIExhaustedError
from app.services.scheduler import build_reconcile_confirmation, run_reminder_job
from app.services.tms_client import parse_retry_after, shipment_matches_write
from app.services.workflow import WorkflowOrchestrator

_HAS_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_HAS_TAMIL = re.compile(r"[\u0B80-\u0BFF]")


class StubAI:
    def __init__(self, responses: list[AIAnalysisResult]):
        self._responses = list(responses)
        self._i = 0

    async def analyze_message(self, message, workflow_state, brand, history=None, tone=None):
        res = self._responses[min(self._i, len(self._responses) - 1)]
        self._i += 1
        return res, 120, 0.0018


def _reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _make_conv(db, awb: str, reason: str, lang: str = "en", tms_api_key: str = "") -> Conversation:
    db.add(
        Shipment(
            awb=awb,
            brand="Wakefit",
            cod_amount=799,
            customer_name="Test User",
            preferred_language=lang,
            address={"line1": "12 MG Road", "city": "Mumbai", "pincode": "400013"},
        )
    )
    db.flush()
    conv = Conversation(
        awb=awb,
        status="waiting_customer",
        ai_enabled=True,
        language=lang,
        tms_api_key=tms_api_key,
        workflow_state={"workflow": reason, "current_step": "START", "pending_confirmation": False},
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def test_mask_pii_all_formats():
    samples = [
        "Call me on 9167021521 please",
        "Call me on +91 9167021521",
        "Number is +91 98765 43210",
        "Reach 98765-43210 or 09876543210",
        "(+91) 98765.43210",
    ]
    for s in samples:
        out = mask_pii(s)
        assert "[PHONE_REDACTED]" in out, f"Failed to mask phone in: {s} -> {out}"
        assert "98765" not in out and "91670" not in out

    assert "[EMAIL_REDACTED]" in mask_pii("Email me at user.test@example.com")
    assert "[TMS_KEY_REDACTED]" in mask_pii("Bearer tms_secret123456789")
    assert "[PIN_REDACTED]" in mask_pii_for_logs("Delivery to pincode 560038 failed")


def test_sanitize_workflow_state_and_history_strips_address():
    state = {
        "workflow": "ADDRESS_ISSUE",
        "current_step": "START",
        "pending_confirmation": True,
        "pending_action": "address_update",
        "pending_payload": {
            "line1": "Flat 302, Shanti Apartments",
            "landmark": "Near SBI ATM",
            "city": "Bengaluru",
            "pincode": "560038",
        },
        "partial_address": {
            "line1": "Flat 302",
            "landmark": "SBI ATM",
        },
    }
    safe = sanitize_workflow_state_for_llm(state)
    blob = str(safe)
    assert "Shanti Apartments" not in blob
    assert "560038" not in blob
    assert "SBI ATM" not in blob
    assert safe["partial_address_fields_present"]["line1"] is True
    assert safe["partial_address_fields_present"]["pincode"] is False

    redacted = redact_address_confirmation_text(
        "Please confirm the updated address: Flat 302, Shanti Apartments, landmark SBI ATM, pincode 560038."
    )
    assert "Shanti Apartments" not in redacted
    assert "[ADDRESS_REDACTED]" in redacted


def test_reattempt_asks_for_missing_slot_instead_of_defaulting_morning():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-SLOT-1", "CUSTOMER_NOT_REACHABLE", "en")
        orch = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(intent="DELIVERY_SLOT_REQUEST", language="en", extracted_fields=ExtractedFields(day_offset=1, slot=None)),
                AIAnalysisResult(intent="DELIVERY_SLOT_REQUEST", language="en", extracted_fields=ExtractedFields(day_offset=None, slot="evening")),
                AIAnalysisResult(intent="DELIVERY_SLOT_CONFIRMATION", language="en", customer_confirmation=True),
            ])
        )
        r1 = asyncio.run(orch.process_customer_message(db, conv, "deliver tomorrow"))
        assert "morning, afternoon, or evening" in r1["reply"].lower()
        assert not conv.workflow_state.get("pending_confirmation")
        assert conv.workflow_state.get("partial_date") is not None

        r2 = asyncio.run(orch.process_customer_message(db, conv, "evening"))
        assert "evening" in r2["reply"].lower()
        assert conv.workflow_state.get("pending_confirmation") is True

        r3 = asyncio.run(orch.process_customer_message(db, conv, "yes"))
        assert r3["status"] == "resolved"
        assert r3["outcome"] == "reattempt"
    finally:
        db.close()


def test_address_partial_accumulation_and_no_fake_landmark():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-ADDR-1", "ADDRESS_ISSUE", "hinglish", tms_api_key="tms_fake_key")
        orch = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(
                    intent="ADDRESS_CORRECTION",
                    language="hinglish",
                    extracted_fields=ExtractedFields(address_line1="Flat 302, Shanti Apts", landmark="SBI ATM", pincode="41102"),
                ),
                AIAnalysisResult(
                    intent="ADDRESS_CORRECTION",
                    language="hinglish",
                    extracted_fields=ExtractedFields(pincode="411021"),
                ),
                AIAnalysisResult(intent="ADDRESS_CONFIRMATION", language="hinglish", customer_confirmation=True),
            ])
        )
        with patch("app.services.tms_client.TMSClient.check_pincode", new=AsyncMock(return_value={"serviceable": True})), \
             patch("app.services.tms_client.TMSClient.update_address", new=AsyncMock(return_value={"ok": True})):
            r1 = asyncio.run(orch.process_customer_message(db, conv, "Flat 302, Shanti Apts, SBI ATM ke paas, pincode 41102"))
            assert "6-digit" in r1["reply"]
            assert conv.workflow_state["partial_address"]["line1"] == "Flat 302, Shanti Apts"

            r2 = asyncio.run(orch.process_customer_message(db, conv, "Sorry, 411021 hai"))
            assert "411021" in r2["reply"]
            assert "SBI ATM" in r2["reply"]
            assert conv.workflow_state["pending_confirmation"] is True

            r3 = asyncio.run(orch.process_customer_message(db, conv, "Haan sahi hai"))
            assert r3["status"] == "resolved"
            assert r3["outcome"] == "address_update"

        # Verify missing landmark prompts instead of inserting "Near landmark"
        conv2 = _make_conv(db, "AWB-ADDR-2", "ADDRESS_ISSUE", "hi")
        orch2 = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(
                    intent="ADDRESS_CORRECTION",
                    language="hi",
                    extracted_fields=ExtractedFields(address_line1="Flat 10", landmark=None, pincode="560038"),
                )
            ])
        )
        r_lm = asyncio.run(orch2.process_customer_message(db, conv2, "फ्लैट 10, 560038"))
        assert _HAS_DEVANAGARI.search(r_lm["reply"])
        assert "Near landmark" not in str(conv2.workflow_state)
        assert not conv2.workflow_state.get("pending_confirmation")
    finally:
        db.close()


def test_pincode_check_failure_fails_closed():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-PIN-FAIL", "ADDRESS_ISSUE", "ta", tms_api_key="tms_fake_key")
        orch = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(
                    intent="ADDRESS_CORRECTION",
                    language="ta",
                    extracted_fields=ExtractedFields(address_line1="12 Anna Salai", landmark="Bus stand", pincode="600001"),
                )
            ])
        )
        with patch("app.services.tms_client.TMSClient.check_pincode", new=AsyncMock(side_effect=RuntimeError("TMS 500"))):
            r = asyncio.run(orch.process_customer_message(db, conv, "12 Anna Salai, Bus stand, 600001"))
        assert conv.status == "pending_ops"
        assert conv.ai_enabled is False
        assert _HAS_TAMIL.search(r["reply"])
        events = [e.event_type for e in db.query(ShipmentTimeline).filter(ShipmentTimeline.awb == "AWB-PIN-FAIL").all()]
        assert "PINCODE_CHECK_UNAVAILABLE" in events
    finally:
        db.close()


def test_customer_refusal_triggers_rto_confirmation():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-REF-1", "CUSTOMER_REFUSED", "hi")
        orch = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(intent="CUSTOMER_REFUSAL", language="hi"),
                AIAnalysisResult(intent="CUSTOMER_REFUSAL", language="hi", customer_confirmation=True),
            ])
        )
        r1 = asyncio.run(orch.process_customer_message(db, conv, "अब नहीं चाहिए, वापस ले जाइए।"))
        assert conv.workflow_state.get("pending_action") == "rto"
        assert _HAS_DEVANAGARI.search(r1["reply"])
        r2 = asyncio.run(orch.process_customer_message(db, conv, "हाँ, सही है"))
        assert r2["status"] == "resolved"
        assert r2["outcome"] == "rto"
    finally:
        db.close()


def test_unconfirmed_tms_write_pauses_ai_and_logs_pending():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-TMS-FAIL", "CUSTOMER_NOT_REACHABLE", "en", tms_api_key="tms_fake_key")
        orch = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(intent="DELIVERY_SLOT_REQUEST", language="en", extracted_fields=ExtractedFields(day_offset=1, slot="afternoon")),
                AIAnalysisResult(intent="DELIVERY_SLOT_CONFIRMATION", language="en", customer_confirmation=True),
            ])
        )
        asyncio.run(orch.process_customer_message(db, conv, "tomorrow afternoon"))
        with patch("app.services.tms_client.TMSClient.reattempt", new=AsyncMock(side_effect=RuntimeError("timeout"))), \
             patch("app.services.tms_client.TMSClient.get_shipment", new=AsyncMock(return_value={"status": "NDR", "next_attempt": None})):
            r = asyncio.run(orch.process_customer_message(db, conv, "yes"))
        assert r["status"] == "pending_ops"
        assert conv.ai_enabled is False
        events = [e.event_type for e in db.query(ShipmentTimeline).filter(ShipmentTimeline.awb == "AWB-TMS-FAIL").all()]
        assert "TMS_REATTEMPT_PENDING" in events
    finally:
        db.close()


def test_native_script_hindi_and_tamil_all_branches():
    _reset_db()
    db = SessionLocal()
    try:
        for lang, rx in [("hi", _HAS_DEVANAGARI), ("ta", _HAS_TAMIL)]:
            conv = _make_conv(db, f"AWB-LANG-{lang}", "ADDRESS_ISSUE", lang)
            orch = WorkflowOrchestrator(
                StubAI([
                    AIAnalysisResult(
                        intent="ADDRESS_CORRECTION",
                        language=lang,
                        extracted_fields=ExtractedFields(address_line1="12 Main Rd", landmark="Temple", pincode="560038"),
                    ),
                    AIAnalysisResult(intent="UNKNOWN", language=lang, customer_confirmation=False),
                    AIAnalysisResult(intent="PREPAID_CONVERSION_REQUEST", language=lang),
                ])
            )
            r_addr = asyncio.run(orch.process_customer_message(db, conv, "12 Main Rd, Temple, 560038"))
            assert rx.search(r_addr["reply"]), f"Missing native script in address confirm for {lang}: {r_addr['reply']}"
            r_rej = asyncio.run(orch.process_customer_message(db, conv, "no"))
            assert rx.search(r_rej["reply"]), f"Missing native script in rejection for {lang}: {r_rej['reply']}"
            r_prep = asyncio.run(orch.process_customer_message(db, conv, "prepaid"))
            assert rx.search(r_prep["reply"]), f"Missing native script in prepaid confirm for {lang}: {r_prep['reply']}"
            assert rx.search(build_reconcile_confirmation(lang, "reattempt"))
    finally:
        db.close()


def test_off_topic_redirect_then_escalate():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-OFFTOPIC", "CUSTOMER_NOT_REACHABLE", "en")
        orch = WorkflowOrchestrator(
            StubAI([
                AIAnalysisResult(intent="GENERAL_QUESTION", language="en"),
                AIAnalysisResult(intent="GENERAL_QUESTION", language="en"),
            ])
        )
        r1 = asyncio.run(orch.process_customer_message(db, conv, "who won the cricket match?"))
        assert r1["status"] == "waiting_customer"
        r2 = asyncio.run(orch.process_customer_message(db, conv, "tell me a joke"))
        assert r2["status"] == "pending_ops"
        assert conv.ai_enabled is False
        events = [e.event_type for e in db.query(ShipmentTimeline).filter(ShipmentTimeline.awb == "AWB-OFFTOPIC").all()]
        assert "OFF_TOPIC_REDIRECT" in events
        assert "OFF_TOPIC_ESCALATED" in events
    finally:
        db.close()


def test_shipment_matches_write_is_payload_aware():
    older_attempt = {
        "status": "NDR",
        "next_attempt": {"date": "2026-12-20", "slot": "morning"},
        "timeline": [{"event": "reattempt_scheduled", "date": "2026-12-20", "slot": "morning"}],
    }
    assert shipment_matches_write(older_attempt, "reattempt", {"date": "2026-12-28", "slot": "evening"}) is False
    assert shipment_matches_write(older_attempt, "reattempt", {"date": "2026-12-20", "slot": "morning"}) is True

    addr_ship = {"address": {"line1": "12 MG Rd", "pincode": "400013"}, "timeline": []}
    assert shipment_matches_write(addr_ship, "address_update", {"line1": "Flat 302", "pincode": "560038"}) is False
    assert shipment_matches_write(addr_ship, "address_update", {"line1": "12 MG Rd", "pincode": "400013"}) is True


def test_parse_retry_after_numeric_and_http_date():
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("999", cap=15.0) == 15.0
    future_http = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=6))
    val = parse_retry_after(future_http, cap=15.0)
    assert 3.0 <= val <= 8.0
    assert parse_retry_after("garbage", default=2.5) == 2.5


def test_stop_blocks_ops_reply_and_resume_and_timeline_logged():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-STOP-API", "CUSTOMER_NOT_REACHABLE", "en")
        conv_id = str(conv.conversation_id)
        conv2 = _make_conv(db, "AWB-OPS-API", "CUSTOMER_NOT_REACHABLE", "en")
        conv2_id = str(conv2.conversation_id)
        conv3 = _make_conv(db, "AWB-RES-API", "CUSTOMER_NOT_REACHABLE", "en")
        conv3.status = "resolved"
        conv3.outcome = "reattempt"
        conv3.resolved_at = datetime.now(timezone.utc)
        db.commit()
        conv3_id = str(conv3.conversation_id)

        client = TestClient(app)
        with patch.object(orchestrator, "ai", StubAI([AIAnalysisResult(intent="STOP", language="en")])):
            r = client.post(f"/api/customer/conversations/{conv_id}/messages", json={"message": "STOP"})
            assert r.status_code == 200
            assert r.json()["status"] == "opted_out"

        assert client.post(f"/api/ops/conversations/{conv_id}/reply", json={"message": "hi"}).status_code == 400
        assert client.post(f"/api/ops/conversations/{conv_id}/resume").status_code == 400
        assert client.post(f"/api/ops/conversations/{conv_id}/takeover").status_code == 400
        assert client.post(f"/api/ops/conversations/{conv3_id}/resume").status_code == 400

        assert client.post(f"/api/ops/conversations/{conv2_id}/takeover").status_code == 200
        assert client.post(f"/api/ops/conversations/{conv2_id}/reply", json={"message": "Calling you now"}).status_code == 200
        assert client.post(f"/api/ops/conversations/{conv2_id}/resume").status_code == 200
        tl = client.get("/api/ops/shipments/AWB-OPS-API/timeline").json()
        ev_types = [e["event_type"] for e in tl]
        assert "OPS_TAKEOVER" in ev_types
        assert "OPS_REPLY" in ev_types
        assert "OPS_RESUME" in ev_types
    finally:
        db.close()


def test_metrics_endpoint_sqlite_and_cache_and_reminder_timeline():
    _reset_db()
    db = SessionLocal()
    try:
        db.add(NDREvent(
            awb="AWB-MET-1",
            reason_code="CUSTOMER_NOT_REACHABLE",
            attempt_no=1,
            attempted_at=datetime.now(timezone.utc) - timedelta(hours=5),
            event_fingerprint="fp-met-1",
        ))
        conv = _make_conv(db, "AWB-MET-1", "CUSTOMER_NOT_REACHABLE", "hi")
        conv.updated_at = datetime.now(timezone.utc) - timedelta(hours=4)
        # Seed three skewed resolved threads (10m, 20m, 600m) -> median 20.0m, mean 210.0m
        base_time = datetime.now(timezone.utc) - timedelta(hours=12)
        for i, mins in enumerate((10, 20, 600), start=1):
            c = _make_conv(db, f"AWB-MED-{i}", "CUSTOMER_NOT_REACHABLE", "en")
            c.status = "resolved"
            c.outcome = "reattempt"
            c.created_at = base_time
            c.resolved_at = base_time + timedelta(minutes=mins)
        db.commit()

        run_reminder_job()
        tl_events = [e.event_type for e in db.query(ShipmentTimeline).filter(ShipmentTimeline.awb == "AWB-MET-1").all()]
        assert "REMINDER_SENT" in tl_events

        invalidate_metrics_cache()
        client = TestClient(app)
        resp = client.get("/api/ops/dashboard/metrics?window=all")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_ndrs"] == 1
        assert data["contacted"] == 4
        assert data["median_time_to_resolve_minutes"] == 20.0
        assert data["avg_time_to_resolve_minutes"] == 210.0
        assert get_cached_metrics("all") is not None
    finally:
        db.close()


def test_eval_api_flag_replay_and_webhook_secret():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-EVAL-1", "CUSTOMER_NOT_REACHABLE", "en")
        db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text="Greeting 1", language="en"))
        db.add(Message(conversation_id=conv.conversation_id, sender="customer", message_text="hi", language="en"))
        db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text="Followup 2", language="en"))
        db.commit()

        client = TestClient(app)
        with patch.object(settings, "enable_eval_api", False):
            assert client.post("/api/eval/conversations", json={"awb": "AWB-EVAL-1"}).status_code == 404

        with patch.object(settings, "enable_eval_api", True):
            r = client.post("/api/eval/conversations", json={"awb": "AWB-EVAL-1", "tms_api_key": ""})
            assert r.status_code == 200
            # Returns ONLY the initial greeting on replay
            assert len(r.json()["messages"]) == 1
            assert r.json()["messages"][0]["text"] == "Greeting 1"

            # Graceful fallback instead of 503 when Gemini quota exhausted
            with patch.object(orchestrator.ai, "analyze_message", new=AsyncMock(side_effect=GeminiAPIExhaustedError("quota"))):
                r2 = client.post(f"/api/eval/conversations/{conv.conversation_id}/messages", json={"text": "tomorrow morning"})
                assert r2.status_code == 200
                assert len(r2.json()["messages"]) == 1
                assert "temporarily busy" in r2.json()["messages"][0]["text"].lower()

        with patch.object(settings, "tms_webhook_secret", "super-secret"):
            assert client.post("/api/webhooks/tms", json={"awb": "X", "reason_code": "ADDRESS_ISSUE"}).status_code == 401
            ok = client.post(
                "/api/webhooks/tms",
                headers={"X-Webhook-Secret": "super-secret"},
                json={"awb": "AWB-WH-1", "reason_code": "ADDRESS_ISSUE"},
            )
            assert ok.status_code == 200
            assert ok.json()["created"] is True
    finally:
        db.close()


def test_customer_wants_delivery_with_slot_resolves_reattempt():
    _reset_db()
    db = SessionLocal()
    try:
        conv = _make_conv(db, "AWB-CONV032", "CUSTOMER_NOT_REACHABLE", "en")
        orch = WorkflowOrchestrator(
            ai_service=StubAI(
                [
                    AIAnalysisResult(
                        intent="CUSTOMER_WANTS_DELIVERY",
                        language="en",
                        extracted_fields=ExtractedFields(day_offset=1, slot="afternoon"),
                        customer_confirmation=False,
                    ),
                    AIAnalysisResult(
                        intent="DELIVERY_SLOT_CONFIRMATION",
                        language="en",
                        customer_confirmation=True,
                    ),
                ]
            )
        )
        r1 = asyncio.run(orch.process_customer_message(db, conv, "Yes I want it. tomorrow afternoon works"))
        assert "afternoon" in r1["reply"].lower()
        assert conv.workflow_state["pending_confirmation"] is True
        assert conv.workflow_state["pending_action"] == "reattempt"

        r2 = asyncio.run(orch.process_customer_message(db, conv, "Yes, correct"))
        assert r2["outcome"] == "reattempt"
        assert conv.status == "resolved"
    finally:
        db.close()
