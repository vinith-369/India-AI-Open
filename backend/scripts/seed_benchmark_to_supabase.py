"""Run the 1,000-chat Brand Settings benchmark and bulk-seed the resulting brand configs,
shipments, conversations, and messages into the LIVE Supabase PostgreSQL database.
"""

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, engine as live_engine
from app.core.redis_client import invalidate_metrics_cache
from app.models.models import BrandConfig, Conversation, Message, NDREvent, Shipment, ShipmentTimeline
from app.schemas.ai import AIAnalysisResult
from app.services.ingestion import make_event_fingerprint
from app.services.workflow import WorkflowOrchestrator

CASES_PATH = ROOT / "tests" / "brand_test_cases.json"


class RecordingStubAI:
    def __init__(self, turns: list[dict]):
        self._turns = turns
        self._i = 0

    async def analyze_message(self, message, workflow_state, brand, history=None, tone=None):
        nlu = self._turns[min(self._i, len(self._turns) - 1)]["nlu"]
        self._i += 1
        return AIAnalysisResult.model_validate(nlu), 120, 0.0018


def _now():
    return datetime.now(timezone.utc)


async def generate_rows_in_memory() -> dict[str, list[dict]]:
    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    mem_engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(bind=mem_engine)
    MemSession = sessionmaker(bind=mem_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    db = MemSession()

    now = _now()
    brand_rows = []
    shipment_rows = []
    ndr_rows = []
    conv_rows = []
    msg_rows = []
    timeline_rows = []

    try:
        for cfg in data["brand_configs"]:
            db.add(BrandConfig(**cfg))
            brand_rows.append(cfg)
        db.commit()

        for idx, case in enumerate(data["cases"], start=1):
            brand = case["brand"]
            awb = f"BM-{idx:05d}"
            cod = 599 + (idx % 5) * 150
            ship = Shipment(
                awb=awb,
                brand=brand,
                payment_mode="COD",
                cod_amount=cod,
                customer_name=f"Buyer {idx}",
                preferred_language=case["customer_language"],
                address={"line1": "12 MG Rd", "city": "Mumbai", "pincode": "400013"},
                items=[{"sku": f"SKU{idx:04d}", "name": "Demo Item", "qty": 1}],
                shipment_status="NDR",
                opted_out=False,
                synced_at=now,
            )
            db.add(ship)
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
            for turn in case["turns"]:
                await orch.process_customer_message(db, conv, turn["text"])

            db.refresh(ship)
            db.refresh(conv)

            shipment_rows.append(
                {
                    "awb": ship.awb,
                    "brand": ship.brand,
                    "payment_mode": ship.payment_mode,
                    "cod_amount": float(ship.cod_amount or 0),
                    "customer_name": ship.customer_name,
                    "customer_phone": "",
                    "preferred_language": ship.preferred_language,
                    "address": ship.address,
                    "items": ship.items,
                    "shipment_status": ship.shipment_status,
                    "next_attempt": ship.next_attempt,
                    "opted_out": bool(ship.opted_out),
                    "synced_at": now,
                }
            )
            fp = make_event_fingerprint(awb, case["reason_code"], 1, now.isoformat())
            ndr_rows.append(
                {
                    "id": uuid.uuid4(),
                    "awb": awb,
                    "tms_ndr_id": f"NDRBM{idx:05d}",
                    "reason_code": case["reason_code"],
                    "courier_remark": f"Benchmark case {case['category']}",
                    "attempt_no": 1,
                    "attempted_at": now,
                    "status": "closed" if conv.status == "resolved" else "open",
                    "event_fingerprint": fp,
                    "raw_payload": {"awb": awb, "brand": brand, "category": case["category"]},
                    "created_at": now,
                }
            )
            conv_rows.append(
                {
                    "conversation_id": conv.conversation_id,
                    "awb": conv.awb,
                    "tms_api_key": "",
                    "status": conv.status,
                    "outcome": conv.outcome,
                    "ai_enabled": bool(conv.ai_enabled),
                    "language": conv.language,
                    "workflow_state": conv.workflow_state,
                    "total_tokens": int(conv.total_tokens or 0),
                    "token_cost_inr": float(conv.token_cost_inr or 0),
                    "reminder_sent_at": conv.reminder_sent_at,
                    "created_at": conv.created_at or now,
                    "updated_at": conv.updated_at or now,
                    "resolved_at": conv.resolved_at,
                }
            )
            for m in db.query(Message).filter(Message.conversation_id == conv.conversation_id).all():
                msg_rows.append(
                    {
                        "message_id": m.message_id,
                        "conversation_id": m.conversation_id,
                        "sender": m.sender,
                        "message_text": m.message_text,
                        "language": m.language,
                        "created_at": m.created_at or now,
                    }
                )
            for tl in db.query(ShipmentTimeline).filter(ShipmentTimeline.awb == awb).all():
                timeline_rows.append(
                    {
                        "id": tl.id,
                        "awb": tl.awb,
                        "conversation_id": tl.conversation_id,
                        "event_type": tl.event_type,
                        "description": tl.description,
                        "event_metadata": tl.event_metadata or {},
                        "occurred_at": tl.occurred_at or now,
                    }
                )
    finally:
        db.close()

    return {
        "brands": brand_rows,
        "shipments": shipment_rows,
        "ndr_events": ndr_rows,
        "conversations": conv_rows,
        "messages": msg_rows,
        "timeline": timeline_rows,
    }


def seed_live_supabase(payload: dict[str, list[dict]]) -> None:
    LiveSession = sessionmaker(bind=live_engine, autoflush=False, autocommit=False)
    db = LiveSession()
    try:
        # Remove any previous BM- benchmark rows so this script is safely re-runnable
        print("Cleaning previous BM- benchmark rows (keeping real TMS data intact)...")
        db.execute(text("DELETE FROM shipment_timeline WHERE awb LIKE 'BM-%'"))
        db.execute(text("DELETE FROM messages WHERE conversation_id IN (SELECT conversation_id FROM conversations WHERE awb LIKE 'BM-%')"))
        db.execute(text("DELETE FROM conversations WHERE awb LIKE 'BM-%'"))
        db.execute(text("DELETE FROM ndr_events WHERE awb LIKE 'BM-%'"))
        db.execute(text("DELETE FROM shipments WHERE awb LIKE 'BM-%'"))
        db.commit()

        # Upsert the 10 distinct brand configs
        print("Updating 10 brand_configs...")
        for cfg in payload["brands"]:
            existing = db.get(BrandConfig, cfg["brand"])
            if existing:
                existing.active = cfg["active"]
                existing.reminder_minutes = cfg["reminder_minutes"]
                existing.supported_languages = cfg["supported_languages"]
                existing.greeting = cfg["greeting"]
                existing.configuration = cfg["configuration"]
            else:
                db.add(BrandConfig(**cfg))
        db.commit()

        # Fast bulk inserts
        print(f"Bulk inserting {len(payload['shipments'])} shipments...")
        db.bulk_insert_mappings(Shipment, payload["shipments"])
        db.commit()

        print(f"Bulk inserting {len(payload['ndr_events'])} ndr_events...")
        db.bulk_insert_mappings(NDREvent, payload["ndr_events"])
        db.commit()

        print(f"Bulk inserting {len(payload['conversations'])} conversations...")
        db.bulk_insert_mappings(Conversation, payload["conversations"])
        db.commit()

        print(f"Bulk inserting {len(payload['messages'])} messages...")
        db.bulk_insert_mappings(Message, payload["messages"])
        db.commit()

        if payload["timeline"]:
            print(f"Bulk inserting {len(payload['timeline'])} timeline rows...")
            db.bulk_insert_mappings(ShipmentTimeline, payload["timeline"])
            db.commit()

        invalidate_metrics_cache()
        print("SEEDED LIVE SUPABASE SUCCESSFULLY!")
    finally:
        db.close()


async def main() -> None:
    print("Running 1,000-chat benchmark locally in memory...")
    payload = await generate_rows_in_memory()
    seed_live_supabase(payload)


if __name__ == "__main__":
    asyncio.run(main())
