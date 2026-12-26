import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func, text
from sqlalchemy.orm import Session, selectinload

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("ndr_rescue.api")

from app.core.config import settings
from app.core.database import Base, engine, get_db
from app.core.redis_client import (
    get_ai_retry_queue_depth,
    get_cached_metrics,
    invalidate_metrics_cache,
    set_cached_metrics,
)
from app.models.models import (
    BrandConfig,
    Conversation,
    Message,
    NDREvent,
    ReminderJob,
    Shipment,
    ShipmentTimeline,
    TMSOperation,
)
from app.schemas.api import (
    BrandConfigOut,
    BrandConfigUpdate,
    BrandRescueStatOut,
    ConversationOut,
    DashboardInsightsOut,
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
    if settings.public_webhook_url and settings.tms_api_key:
        try:
            await TMSClient().register_webhook(settings.public_webhook_url)
            logger.info("[WEBHOOK] Registered TMS webhook at %s", settings.public_webhook_url)
        except Exception as exc:
            logger.warning("[WEBHOOK] Failed to register TMS webhook: %s", exc)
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


RTO_COST_MIDPOINT_INR = 175.0


def _window_cutoff(window: str) -> datetime | None:
    now = datetime.now(timezone.utc)
    if window == "today":
        # IST midnight (UTC+05:30)
        ist_now = now + timedelta(hours=5, minutes=30)
        ist_midnight = ist_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return ist_midnight - timedelta(hours=5, minutes=30)
    if window == "24h":
        return now - timedelta(hours=24)
    if window == "7d":
        return now - timedelta(days=7)
    return None


def compute_dashboard_insights(db: Session, window: str = "all") -> DashboardInsightsOut:
    """DB-agnostic operational insights (runs on both PostgreSQL and SQLite)."""
    cutoff = _window_cutoff(window)
    conv_q = db.query(
        Conversation.conversation_id,
        Conversation.awb,
        Conversation.status,
        Conversation.outcome,
        Conversation.ai_enabled,
        Conversation.language,
        Conversation.total_tokens,
        Conversation.workflow_state,
    )
    if cutoff is not None:
        conv_q = conv_q.filter(Conversation.created_at >= cutoff)
    convs = conv_q.all()
    conv_ids = {c.conversation_id for c in convs}
    contacted = len(convs)
    resolved_ids = {c.conversation_id for c in convs if c.status == "resolved"}
    resolved_count = len(resolved_ids)
    ai_only_resolved = sum(1 for c in convs if c.status == "resolved" and c.ai_enabled)
    rescued_count = sum(1 for c in convs if c.outcome in {"reattempt", "address_update", "prepaid"})
    rto_count = sum(1 for c in convs if c.outcome == "rto")
    total_tokens = sum(int(c.total_tokens or 0) for c in convs)

    outcome_breakdown: dict[str, int] = {}
    language_mix: dict[str, int] = {}
    escalation_breakdown: dict[str, int] = {}
    for c in convs:
        out_key = c.outcome or "pending"
        outcome_breakdown[out_key] = outcome_breakdown.get(out_key, 0) + 1
        lang_key = c.language or "unknown"
        language_mix[lang_key] = language_mix.get(lang_key, 0) + 1
        if c.status == "pending_ops" or not c.ai_enabled:
            wf_step = (c.workflow_state or {}).get("current_step")
            if c.outcome == "close_politely":
                esc = "abuse"
            elif c.outcome == "ai_retry_exhausted":
                esc = "ai_retry_exhausted"
            elif c.outcome in {"reattempt", "address_update", "prepaid", "rto"} and c.status == "pending_ops":
                esc = "tms_unconfirmed"
            elif wf_step == "PAUSED_BRAND":
                esc = "paused_brand"
            else:
                esc = "human_takeover"
            escalation_breakdown[esc] = escalation_breakdown.get(esc, 0) + 1

    # Count customer messages per conversation (scoped to window's conversations)
    cust_msg_q = db.query(Message.conversation_id, func.count(Message.message_id), func.max(Message.created_at)).filter(
        Message.sender == "customer"
    )
    if cutoff is not None and conv_ids:
        cust_msg_q = cust_msg_q.filter(Message.conversation_id.in_(conv_ids))
    cust_msg_rows = cust_msg_q.group_by(Message.conversation_id).all() if (cutoff is None or conv_ids) else []
    cust_turns_by_conv = {row[0]: int(row[1]) for row in cust_msg_rows}
    last_cust_by_conv = {row[0]: row[2] for row in cust_msg_rows}
    responded_count = len(cust_turns_by_conv)
    resolved_turns = [cust_turns_by_conv.get(cid, 0) for cid in resolved_ids]
    avg_turns = round(sum(resolved_turns) / len(resolved_turns), 2) if resolved_turns else 0.0

    # Reminder lift (customers who replied after their 3h reminder was sent)
    rem_q = db.query(ReminderJob.conversation_id, ReminderJob.sent_at).filter(ReminderJob.sent_at.is_not(None))
    if cutoff is not None and conv_ids:
        rem_q = rem_q.filter(ReminderJob.conversation_id.in_(conv_ids))
    rem_rows = rem_q.all() if (cutoff is None or conv_ids) else []
    reminded_count = len(rem_rows)
    replied_after_reminder = 0
    for cid, sent_at in rem_rows:
        last_ct = last_cust_by_conv.get(cid)
        if last_ct is not None and sent_at is not None and last_ct > sent_at:
            replied_after_reminder += 1

    # TMS write success & unconfirmed count
    op_q = db.query(TMSOperation.status, func.count(TMSOperation.id))
    if cutoff is not None and conv_ids:
        op_q = op_q.filter(TMSOperation.conversation_id.in_(conv_ids))
    op_rows = op_q.group_by(TMSOperation.status).all() if (cutoff is None or conv_ids) else []
    op_counts = {row[0]: int(row[1]) for row in op_rows}
    total_ops = sum(op_counts.values())
    success_ops = op_counts.get("success", 0)
    unknown_ops = op_counts.get("unknown", 0)

    # Rescue by brand (joined with brand_configs active flag)
    awb_list = {c.awb for c in convs}
    ship_rows = (
        db.query(Shipment.awb, Shipment.brand).filter(Shipment.awb.in_(awb_list)).all() if awb_list else []
    )
    brand_by_awb = {r[0]: r[1] for r in ship_rows}
    active_by_brand = {bc.brand: bool(bc.active) for bc in db.query(BrandConfig.brand, BrandConfig.active).all()}
    brand_totals: dict[str, dict[str, int]] = {}
    for c in convs:
        b = brand_by_awb.get(c.awb, "Unknown")
        entry = brand_totals.setdefault(b, {"total": 0, "rescued": 0})
        entry["total"] += 1
        if c.outcome in {"reattempt", "address_update", "prepaid"}:
            entry["rescued"] += 1
    rescue_by_brand = [
        BrandRescueStatOut(
            brand=b,
            total=stats["total"],
            rescued=stats["rescued"],
            rescue_rate=round((stats["rescued"] / stats["total"]) * 100, 1) if stats["total"] else 0.0,
            active=active_by_brand.get(b, True),
        )
        for b, stats in sorted(brand_totals.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    ]

    customer_response_rate = round((responded_count / contacted) * 100, 1) if contacted else 0.0
    return DashboardInsightsOut(
        window=window,
        ai_only_resolution_rate=round((ai_only_resolved / contacted) * 100, 1) if contacted else 0.0,
        resolution_rate=round((resolved_count / contacted) * 100, 1) if contacted else 0.0,
        customer_response_rate=customer_response_rate,
        no_response_rate=round(100.0 - customer_response_rate, 1) if contacted else 0.0,
        replied_count=responded_count,
        rescue_rate_of_replied=round((rescued_count / responded_count) * 100, 1) if responded_count else 0.0,
        rto_cost_avoided_inr=round(rescued_count * RTO_COST_MIDPOINT_INR, 2),
        avg_customer_turns_to_resolve=avg_turns,
        rto_rate=round((rto_count / contacted) * 100, 1) if contacted else 0.0,
        tms_write_success_rate=round((success_ops / total_ops) * 100, 1) if total_ops else 0.0,
        tms_unconfirmed_writes=unknown_ops,
        avg_tokens_per_conversation=round(total_tokens / contacted, 1) if contacted else 0.0,
        ai_retry_queue_depth=get_ai_retry_queue_depth(),
        reminded_count=reminded_count,
        replied_after_reminder=replied_after_reminder,
        reminder_lift_rate=round((replied_after_reminder / reminded_count) * 100, 1) if reminded_count else 0.0,
        escalation_breakdown=escalation_breakdown,
        rescue_by_brand=rescue_by_brand,
        outcome_breakdown=outcome_breakdown,
        language_mix=language_mix,
    )


# --- Ops Console APIs ---
@app.get("/api/ops/dashboard/metrics", response_model=DashboardMetricsOut)
def get_dashboard_metrics(window: str = "all", db: Session = Depends(get_db)):
    if window not in {"all", "today", "24h", "7d"}:
        window = "all"
    cutoff = _window_cutoff(window)
    # Single PostgreSQL query computes all dashboard KPIs inside the DB and returns 1 summary row
    sql = text(
        """
        WITH conv_stats AS (
            SELECT
                COUNT(*)::int AS contacted,
                COUNT(*) FILTER (WHERE status = 'resolved')::int AS resolved,
                COUNT(*) FILTER (WHERE outcome IN ('reattempt', 'address_update', 'prepaid'))::int AS rescued,
                COUNT(*) FILTER (WHERE status = 'pending_ops')::int AS pending_human,
                COUNT(*) FILTER (WHERE status = 'opted_out')::int AS opted_out,
                COUNT(*) FILTER (WHERE ai_enabled = FALSE)::int AS human_takeover_count,
                COALESCE(SUM(token_cost_inr), 0)::float AS total_cost,
                COALESCE(
                    AVG(EXTRACT(EPOCH FROM (resolved_at - created_at)) / 60.0)
                    FILTER (WHERE resolved_at IS NOT NULL AND created_at IS NOT NULL),
                    0
                )::float AS avg_minutes
            FROM conversations
            WHERE (CAST(:cutoff AS timestamptz) IS NULL OR created_at >= CAST(:cutoff AS timestamptz))
        ),
        ndr_stats AS (
            SELECT COUNT(*)::int AS total_ndrs
            FROM ndr_events
            WHERE (CAST(:cutoff AS timestamptz) IS NULL OR attempted_at >= CAST(:cutoff AS timestamptz))
        ),
        cod_stats AS (
            SELECT COALESCE(SUM(s.cod_amount), 0)::float AS cod_value_rescued
            FROM shipments s
            WHERE EXISTS (
                SELECT 1 FROM conversations c
                WHERE c.awb = s.awb
                  AND c.outcome IN ('reattempt', 'address_update', 'prepaid')
                  AND (CAST(:cutoff AS timestamptz) IS NULL OR c.created_at >= CAST(:cutoff AS timestamptz))
            )
        ),
        reason_stats AS (
            SELECT
                COALESCE(workflow_state->>'workflow', 'UNKNOWN') AS reason,
                COUNT(*)::int AS total,
                COUNT(*) FILTER (WHERE outcome IN ('reattempt', 'address_update', 'prepaid'))::int AS rescued
            FROM conversations
            WHERE (CAST(:cutoff AS timestamptz) IS NULL OR created_at >= CAST(:cutoff AS timestamptz))
            GROUP BY 1
        )
        SELECT
            n.total_ndrs,
            c.contacted,
            c.resolved,
            c.rescued,
            c.pending_human,
            c.opted_out,
            c.human_takeover_count,
            c.total_cost,
            c.avg_minutes,
            cs.cod_value_rescued,
            COALESCE(
                (SELECT jsonb_object_agg(
                    reason,
                    CASE WHEN total > 0 THEN ROUND((rescued::numeric / total) * 100, 1) ELSE 0 END
                ) FROM reason_stats),
                '{}'::jsonb
            ) AS rescue_rate_by_reason
        FROM conv_stats c
        CROSS JOIN ndr_stats n
        CROSS JOIN cod_stats cs
        """
    )
    row = db.execute(sql, {"cutoff": cutoff}).mappings().one()

    contacted = row["contacted"]
    rescued = row["rescued"]
    total_cost = float(row["total_cost"] or 0)
    rescue_rate_by_reason = {
        k: float(v) for k, v in (row["rescue_rate_by_reason"] or {}).items()
    }

    return DashboardMetricsOut(
        total_ndrs=row["total_ndrs"],
        contacted=contacted,
        resolved=row["resolved"],
        rescued=rescued,
        rescue_rate=round((rescued / contacted) * 100, 1) if contacted else 0.0,
        pending_human_review=row["pending_human"],
        opted_out=row["opted_out"],
        avg_time_to_resolve_minutes=round(float(row["avg_minutes"] or 0), 1),
        cost_per_rescue_inr=round(total_cost / rescued, 2) if rescued else 0.0,
        human_takeover_rate=round((row["human_takeover_count"] / contacted) * 100, 1) if contacted else 0.0,
        cod_value_rescued_inr=round(float(row["cod_value_rescued"] or 0), 2),
        rescue_rate_by_reason=rescue_rate_by_reason,
        insights=compute_dashboard_insights(db, window=window),
    )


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


@app.get("/api/ops/brands", response_model=list[BrandConfigOut])
def list_brand_configs(db: Session = Depends(get_db)):
    return db.query(BrandConfig).order_by(BrandConfig.brand.asc()).all()


@app.put("/api/ops/brands/{brand}", response_model=BrandConfigOut)
def update_brand_config(brand: str, body: BrandConfigUpdate, db: Session = Depends(get_db)):
    bc = db.get(BrandConfig, brand)
    if not bc:
        raise HTTPException(status_code=404, detail=f"Brand config not found for {brand}")
    if body.greeting is not None:
        bc.greeting = body.greeting
    if body.supported_languages is not None:
        bc.supported_languages = body.supported_languages
    if body.reminder_minutes is not None:
        bc.reminder_minutes = body.reminder_minutes
    if body.configuration is not None:
        bc.configuration = body.configuration
    if body.active is not None:
        bc.active = body.active
    db.commit()
    db.refresh(bc)
    return bc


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
