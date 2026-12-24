import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("ndr_rescue.api")

from app.core.config import settings
from app.core.database import Base, engine, get_db
from app.core.redis_client import get_cached_metrics, invalidate_metrics_cache, set_cached_metrics
from app.models.models import (
    Conversation,
    Message,
    NDREvent,
    Shipment,
    ShipmentTimeline,
)
from app.schemas.api import (
    ConversationOut,
    DashboardMetricsOut,
    EvalCreateConversationRequest,
    OpsReplyRequest,
    SendMessageRequest,
    ShipmentOut,
    TimelineOut,
)
from app.services.ai_service import GeminiAPIExhaustedError
from app.services.ingestion import poll_open_ndrs, upsert_ndr_event
from app.services.scheduler import start_scheduler, stop_scheduler
from app.services.tms_client import TMSClient
from app.services.workflow import WorkflowOrchestrator

orchestrator = WorkflowOrchestrator()


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    if settings.enable_scheduler:
        start_scheduler()
    yield
    stop_scheduler()


app = FastAPI(title="Dellivery NDR Rescue API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(GeminiAPIExhaustedError)
async def gemini_exhausted_handler(_: Request, exc: GeminiAPIExhaustedError):
    logger.error("[AI] %s", exc)
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("[ERROR] Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal error: {str(exc)}"},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# --- Customer APIs ---
@app.get("/api/customer/conversations/{conversation_id}", response_model=ConversationOut)
def get_customer_conversation(conversation_id: uuid.UUID, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


@app.post("/api/customer/conversations/{conversation_id}/messages")
async def post_customer_message(
    conversation_id: uuid.UUID, body: SendMessageRequest, db: Session = Depends(get_db)
):
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    res = await orchestrator.process_customer_message(db, conv, body.message)
    invalidate_metrics_cache()
    return res


# --- Eval APIs (automated test hooks, gated by ENABLE_EVAL_API) ---
@app.post("/api/eval/conversations")
async def eval_create_conversation(body: dict, db: Session = Depends(get_db)):
    if not settings.enable_eval_api:
        raise HTTPException(status_code=404, detail="Eval API is disabled")
    awb = (body.get("awb") or "").strip()
    tms_api_key = (body.get("tms_api_key") or settings.tms_api_key).strip()
    if not awb:
        raise HTTPException(status_code=400, detail="awb is required")

    if tms_api_key:
        tms = TMSClient(api_key=tms_api_key)
        try:
            ndr_resp = await tms.get_ndr_by_awb(awb)
            items = ndr_resp.get("data") or []
            if items:
                upsert_ndr_event(db, items[0], tms_api_key=tms_api_key)
        except Exception as exc:
            logger.warning("[EVAL] Failed to fetch NDR for AWB=%s from TMS: %s", awb, exc)

    conv = (
        db.query(Conversation)
        .filter(Conversation.awb == awb)
        .order_by(Conversation.created_at.desc())
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail=f"No NDR found for AWB {awb}")

    if tms_api_key and conv.tms_api_key != tms_api_key:
        conv.tms_api_key = tms_api_key
        db.commit()

    invalidate_metrics_cache()
    msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.conversation_id, Message.sender == "ai")
        .order_by(Message.created_at.asc())
        .all()
    )
    return {
        "conversation_id": str(conv.conversation_id),
        "messages": [{"text": m.message_text} for m in msgs],
    }


@app.post("/api/eval/conversations/{conversation_id}/messages")
async def eval_send_message(
    conversation_id: uuid.UUID, body: dict, db: Session = Depends(get_db)
):
    if not settings.enable_eval_api:
        raise HTTPException(status_code=404, detail="Eval API is disabled")
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    text = body.get("text") if body.get("text") is not None else body.get("message", "")
    if not str(text).strip():
        raise HTTPException(status_code=400, detail="text is required")

    res = await orchestrator.process_customer_message(db, conv, str(text))
    invalidate_metrics_cache()
    reply = res.get("reply")
    return {"messages": [{"text": reply}] if reply else []}


# --- Ops Console APIs ---
@app.get("/api/ops/dashboard/metrics", response_model=DashboardMetricsOut)
def get_dashboard_metrics(db: Session = Depends(get_db)):
    cached = get_cached_metrics()
    if cached is not None:
        return cached

    total_ndrs = db.query(func.count(NDREvent.id)).scalar() or 0
    contacted = db.query(func.count(Conversation.conversation_id)).scalar() or 0
    resolved = db.query(func.count(Conversation.conversation_id)).filter(Conversation.status == "resolved").scalar() or 0
    rescued = (
        db.query(func.count(Conversation.conversation_id))
        .filter(Conversation.outcome.in_(["reattempt", "address_update", "prepaid"]))
        .scalar()
        or 0
    )
    pending_human = (
        db.query(func.count(Conversation.conversation_id))
        .filter(Conversation.status == "pending_ops")
        .scalar()
        or 0
    )
    opted_out = (
        db.query(func.count(Conversation.conversation_id))
        .filter(Conversation.status == "opted_out")
        .scalar()
        or 0
    )
    total_cost = float(db.query(func.coalesce(func.sum(Conversation.token_cost_inr), 0)).scalar() or 0)
    rescue_rate = round((rescued / contacted) * 100, 1) if contacted else 0.0
    cost_per_rescue = round(total_cost / rescued, 2) if rescued else 0.0

    resolved_rows = (
        db.query(Conversation.created_at, Conversation.resolved_at)
        .filter(Conversation.resolved_at.isnot(None))
        .all()
    )
    avg_minutes = 0.0
    if resolved_rows:
        deltas = [
            (r.resolved_at - r.created_at).total_seconds() / 60.0
            for r in resolved_rows
            if r.resolved_at and r.created_at
        ]
        avg_minutes = round(sum(deltas) / len(deltas), 1) if deltas else 0.0

    all_convs = db.query(Conversation).all()
    rescued_outcomes = {"reattempt", "address_update", "prepaid"}
    human_takeover_count = sum(1 for c in all_convs if not c.ai_enabled)
    human_takeover_rate = round((human_takeover_count / contacted) * 100, 1) if contacted else 0.0

    reason_totals: dict[str, int] = {}
    reason_rescued: dict[str, int] = {}
    rescued_awbs: list[str] = []
    for c in all_convs:
        reason = (c.workflow_state or {}).get("workflow") or "UNKNOWN"
        reason_totals[reason] = reason_totals.get(reason, 0) + 1
        if c.outcome in rescued_outcomes:
            reason_rescued[reason] = reason_rescued.get(reason, 0) + 1
            rescued_awbs.append(c.awb)

    rescue_rate_by_reason = {
        reason: round((reason_rescued.get(reason, 0) / total) * 100, 1)
        for reason, total in reason_totals.items()
    }
    cod_value_rescued = 0.0
    if rescued_awbs:
        cod_value_rescued = float(
            db.query(func.coalesce(func.sum(Shipment.cod_amount), 0))
            .filter(Shipment.awb.in_(rescued_awbs))
            .scalar()
            or 0
        )

    result = DashboardMetricsOut(
        total_ndrs=total_ndrs,
        contacted=contacted,
        resolved=resolved,
        rescued=rescued,
        rescue_rate=rescue_rate,
        pending_human_review=pending_human,
        opted_out=opted_out,
        avg_time_to_resolve_minutes=avg_minutes,
        cost_per_rescue_inr=cost_per_rescue,
        human_takeover_rate=human_takeover_rate,
        cod_value_rescued_inr=round(cod_value_rescued, 2),
        rescue_rate_by_reason=rescue_rate_by_reason,
    )
    set_cached_metrics(result.model_dump())
    return result


@app.get("/api/ops/shipments", response_model=list[ShipmentOut])
def list_shipments(limit: int = 50, db: Session = Depends(get_db)):
    return db.query(Shipment).order_by(Shipment.synced_at.desc()).limit(min(limit, 200)).all()


@app.get("/api/ops/conversations", response_model=list[ConversationOut])
def list_conversations(
    status: str | None = None,
    reason_code: str | None = None,
    human_takeover: bool | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    q = db.query(Conversation).options(selectinload(Conversation.messages))
    if status:
        q = q.filter(Conversation.status == status)
    if human_takeover is True:
        q = q.filter(Conversation.ai_enabled.is_(False))
    elif human_takeover is False:
        q = q.filter(Conversation.ai_enabled.is_(True))
    rows = q.order_by(Conversation.updated_at.desc()).limit(min(limit, 500)).all()
    if reason_code:
        rows = [r for r in rows if (r.workflow_state or {}).get("workflow") == reason_code]
    return rows


@app.get("/api/ops/conversations/{conversation_id}", response_model=ConversationOut)
def get_ops_conversation(conversation_id: uuid.UUID, db: Session = Depends(get_db)):
    conv = (
        db.query(Conversation)
        .options(selectinload(Conversation.messages))
        .filter(Conversation.conversation_id == conversation_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


@app.post("/api/ops/conversations/{conversation_id}/takeover")
def ops_takeover(conversation_id: uuid.UUID, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.ai_enabled = False
    conv.status = "pending_ops"
    db.commit()
    invalidate_metrics_cache()
    return {"status": "ok", "ai_enabled": False}


@app.post("/api/ops/conversations/{conversation_id}/resume")
def ops_resume(conversation_id: uuid.UUID, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.status == "opted_out":
        raise HTTPException(status_code=400, detail="Cannot resume an opted-out conversation")
    conv.ai_enabled = True
    conv.status = "waiting_customer"
    db.commit()
    invalidate_metrics_cache()
    return {"status": "ok", "ai_enabled": True}


@app.post("/api/ops/conversations/{conversation_id}/reply")
def ops_reply(conversation_id: uuid.UUID, body: OpsReplyRequest, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    msg = Message(
        conversation_id=conv.conversation_id,
        sender="ops",
        message_text=body.message,
        language=conv.language,
    )
    conv.updated_at = datetime.now(timezone.utc)
    db.add(msg)
    db.commit()
    return {"status": "ok", "message_id": str(msg.message_id)}


@app.get("/api/ops/shipments/{awb}/timeline", response_model=list[TimelineOut])
def get_shipment_timeline(awb: str, db: Session = Depends(get_db)):
    return (
        db.query(ShipmentTimeline)
        .filter(ShipmentTimeline.awb == awb)
        .order_by(ShipmentTimeline.occurred_at.asc())
        .all()
    )


@app.post("/api/ops/sync")
async def trigger_tms_sync(start_page: int = 1, max_pages: int | None = None, db: Session = Depends(get_db)):
    try:
        result = await poll_open_ndrs(db, start_page=start_page, max_pages=max_pages)
        invalidate_metrics_cache()
        return {"status": "ok", **result}
    except Exception as exc:
        logger.exception("[SYNC] Failed to sync TMS NDRs: %s", exc)
        raise HTTPException(status_code=502, detail=f"TMS sync failed: {exc}")


# --- Webhook API ---
@app.post("/api/webhooks/tms")
def tms_webhook(payload: dict, db: Session = Depends(get_db)):
    data = payload.get("data", payload)
    created = False
    if "awb" in data and "reason_code" in data:
        created = upsert_ndr_event(db, data)
    return {"received": True, "created": created}
