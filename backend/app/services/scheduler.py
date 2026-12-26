"""Background APScheduler jobs: 30-min single reminder and unknown TMS op reconciliation."""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.redis_client import dequeue_ai_retry, enqueue_ai_retry, invalidate_metrics_cache
from app.models.models import Conversation, Message, ReminderJob, ShipmentTimeline, TMSOperation
from app.services.ai_service import GeminiAPIExhaustedError
from app.services.ingestion import poll_open_ndrs
from app.services.tms_client import TMSClient
from app.services.workflow import WorkflowOrchestrator

logger = logging.getLogger("ndr_rescue.scheduler")

REMINDER_AFTER_MINUTES = 120  # 2 hours
MAX_AI_RETRIES = 4
_scheduler: AsyncIOScheduler | None = None
_retry_orchestrator = WorkflowOrchestrator()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def run_reminder_job() -> None:
    """Send at most ONE reminder after 2 hours of silence; leave conversation waiting (no human takeover)."""
    db = SessionLocal()
    try:
        cutoff = _utcnow() - timedelta(minutes=REMINDER_AFTER_MINUTES)
        waiting = (
            db.query(Conversation)
            .filter(
                Conversation.status == "waiting_customer",
                Conversation.ai_enabled.is_(True),
                Conversation.reminder_sent_at.is_(None),
                Conversation.updated_at <= cutoff,
            )
            .all()
        )
        changed = False
        for conv in waiting:
            existing = (
                db.query(ReminderJob)
                .filter(
                    ReminderJob.conversation_id == conv.conversation_id,
                    ReminderJob.reminder_type == "no_reply_2h",
                )
                .first()
            )
            if existing:
                continue
            db.add(
                ReminderJob(
                    conversation_id=conv.conversation_id,
                    reminder_type="no_reply_2h",
                    scheduled_at=_utcnow(),
                    sent_at=_utcnow(),
                    status="sent",
                )
            )
            reminder_text = (
                "Friendly reminder: we're waiting for your reply to complete delivery of your order. "
                "Reply with a preferred slot, corrected address, or STOP to opt out."
            )
            db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text=reminder_text, language=conv.language))
            conv.reminder_sent_at = _utcnow()
            conv.updated_at = _utcnow()
            changed = True
            logger.info("[SCHEDULER] Sent 2h reminder for conv=%s awb=%s", conv.conversation_id, conv.awb)

        if changed:
            db.commit()
            invalidate_metrics_cache()
    except Exception as exc:
        db.rollback()
        logger.warning("[SCHEDULER] Reminder job error: %s", exc)
    finally:
        db.close()


async def run_reconcile_job() -> None:
    """Reconcile 'unknown' TMS ops: read shipment first; if missing, safely retry with same Idempotency-Key."""
    db = SessionLocal()
    try:
        unknown_ops = (
            db.query(TMSOperation)
            .filter(TMSOperation.status == "unknown", TMSOperation.retry_count < 6)
            .limit(20)
            .all()
        )
        changed = False
        for op in unknown_ops:
            conv = db.get(Conversation, op.conversation_id) if op.conversation_id else None
            tms_key = conv.tms_api_key if conv and conv.tms_api_key else None
            if not tms_key:
                continue
            tms = TMSClient(api_key=tms_key)
            try:
                ship = await tms.get_shipment(op.awb)
                timeline = ship.get("timeline") or []
                reconciled = (
                    (op.action == "opt_out" and bool(ship.get("opted_out")))
                    or (op.action == "reattempt" and ship.get("next_attempt") is not None)
                    or (op.action == "prepaid" and str(ship.get("payment_mode", "")).lower() == "prepaid")
                    or (op.action == "rto" and "rto" in str(ship.get("status", "")).lower())
                    or any(op.action.replace("_update", "") in str(ev.get("event", "")).lower() for ev in timeline)
                )

                # If NOT applied on TMS yet, safely re-send using the exact same Idempotency-Key
                if not reconciled and conv:
                    payload = (conv.workflow_state or {}).get("pending_payload") or {}
                    try:
                        if op.action == "reattempt" and payload.get("date"):
                            await tms.reattempt(op.awb, payload["date"], payload.get("slot", "morning"), payload.get("note", "Customer requested"), op.idempotency_key)
                            reconciled = True
                        elif op.action == "address_update" and payload.get("pincode"):
                            await tms.update_address(op.awb, payload.get("line1", ""), payload.get("landmark", ""), payload.get("city", ""), payload["pincode"], op.idempotency_key)
                            reconciled = True
                        elif op.action == "prepaid":
                            await tms.switch_to_prepaid(op.awb, op.idempotency_key)
                            reconciled = True
                        elif op.action == "rto":
                            await tms.mark_rto(op.awb, payload.get("reason", "customer_requested"), op.idempotency_key)
                            reconciled = True
                        elif op.action == "opt_out":
                            await tms.opt_out(op.awb, op.idempotency_key)
                            reconciled = True
                    except Exception as retry_exc:
                        op.retry_count += 1
                        op.last_error = str(retry_exc)[:500]
                        op.updated_at = _utcnow()
                        changed = True
                        logger.warning("[SCHEDULER] Retry failed for op=%s awb=%s: %s", op.id, op.awb, retry_exc)

                if reconciled:
                    op.status = "success"
                    op.completed_at = _utcnow()
                    if conv:
                        conv.status = "resolved"
                        conv.outcome = op.action
                        conv.resolved_at = _utcnow()
                        conv.updated_at = _utcnow()
                        confirm_text = f"Update: your {op.action.replace('_', ' ')} request is now confirmed with the courier system. Thank you!"
                        db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text=confirm_text, language=conv.language))
                        db.add(
                            ShipmentTimeline(
                                awb=op.awb,
                                conversation_id=conv.conversation_id,
                                event_type=f"TMS_{op.action.upper()}_RECONCILED",
                                description=f"Confirmed {op.action} after reconciliation/retry",
                            )
                        )
                    changed = True
                    logger.info("[SCHEDULER] Reconciled/retried TMS op=%s awb=%s action=%s", op.id, op.awb, op.action)
            except Exception as exc:
                logger.warning("[SCHEDULER] Reconcile check failed for op=%s: %s", op.id, exc)

        if changed:
            db.commit()
            invalidate_metrics_cache()
    finally:
        db.close()


async def run_poll_job() -> None:
    """Incrementally poll open NDRs from TMS so newly created shipments appear automatically."""
    if not settings.tms_api_key:
        return
    db = SessionLocal()
    try:
        result = await poll_open_ndrs(db, start_page=1, max_pages=None, incremental=True)
        if result["new_ndr_events"] > 0:
            invalidate_metrics_cache()
            logger.info("[SCHEDULER] Auto-synced %d new NDR event(s)", result["new_ndr_events"])
    except Exception as exc:
        logger.warning("[SCHEDULER] Auto-poll error: %s", exc)
    finally:
        db.close()


async def run_ai_retry_job() -> None:
    """Drain failed AI turns from Redis retry queue; escalate to pending_ops after MAX_AI_RETRIES."""
    job = dequeue_ai_retry()
    if not job:
        return
    conv_id = job.get("conversation_id")
    message_text = job.get("message_text", "")
    attempt = int(job.get("attempt", 1))

    db = SessionLocal()
    try:
        conv = db.get(Conversation, uuid.UUID(str(conv_id)))
        if not conv or not conv.ai_enabled or conv.status in {"closed", "opted_out"}:
            return
        try:
            await _retry_orchestrator.process_customer_message(
                db, conv, message_text, skip_save_customer=True, retry_attempt=attempt
            )
            invalidate_metrics_cache()
            logger.info("[RETRY] Succeeded AI retry conv=%s attempt=%d", conv_id, attempt)
        except GeminiAPIExhaustedError as exc:
            if attempt < MAX_AI_RETRIES:
                enqueue_ai_retry(str(conv_id), message_text, attempt=attempt + 1)
                logger.warning("[RETRY] Re-queued conv=%s next_attempt=%d: %s", conv_id, attempt + 1, exc)
            else:
                conv.ai_enabled = False
                conv.status = "pending_ops"
                conv.outcome = "ai_retry_exhausted"
                conv.updated_at = _utcnow()
                db.add(
                    ShipmentTimeline(
                        awb=conv.awb,
                        conversation_id=conv.conversation_id,
                        event_type="ESCALATED_AI_RETRY_EXHAUSTED",
                        description=f"AI unavailable after {MAX_AI_RETRIES} retries; handed to ops desk",
                    )
                )
                db.commit()
                invalidate_metrics_cache()
                logger.error("[RETRY] Exhausted retries for conv=%s; escalated to pending_ops", conv_id)
    finally:
        db.close()


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(
        run_poll_job,
        "interval",
        seconds=max(settings.poll_interval_seconds, 30),
        id="ndr_auto_poll_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(run_ai_retry_job, "interval", seconds=30, id="ndr_ai_retry_job", replace_existing=True, max_instances=1)
    _scheduler.add_job(run_reminder_job, "interval", minutes=1, id="ndr_reminder_job", replace_existing=True)
    _scheduler.add_job(run_reconcile_job, "interval", minutes=2, id="ndr_reconcile_job", replace_existing=True)
    _scheduler.start()
    logger.info(
        "[SCHEDULER] Started auto-poll (%ds, incremental), AI retry (30s), reminder (1m), and reconciliation (2m) jobs",
        max(settings.poll_interval_seconds, 30),
    )


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("[SCHEDULER] Stopped background scheduler")
