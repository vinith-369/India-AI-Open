"""Background APScheduler jobs: 30-min single reminder and unknown TMS op reconciliation."""

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.database import SessionLocal
from app.core.redis_client import invalidate_metrics_cache
from app.models.models import Conversation, Message, ReminderJob, ShipmentTimeline, TMSOperation
from app.services.tms_client import TMSClient

logger = logging.getLogger("ndr_rescue.scheduler")

REMINDER_AFTER_MINUTES = 30
_scheduler: AsyncIOScheduler | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def run_reminder_job() -> None:
    """Send at most ONE reminder after 30 min of silence; escalate to pending_ops if still silent."""
    db = SessionLocal()
    try:
        cutoff = _utcnow() - timedelta(minutes=REMINDER_AFTER_MINUTES)
        waiting = (
            db.query(Conversation)
            .filter(
                Conversation.status == "waiting_customer",
                Conversation.ai_enabled.is_(True),
                Conversation.updated_at <= cutoff,
            )
            .all()
        )
        changed = False
        for conv in waiting:
            if conv.reminder_sent_at is None:
                existing = (
                    db.query(ReminderJob)
                    .filter(
                        ReminderJob.conversation_id == conv.conversation_id,
                        ReminderJob.reminder_type == "no_reply_30m",
                    )
                    .first()
                )
                if existing:
                    continue
                db.add(
                    ReminderJob(
                        conversation_id=conv.conversation_id,
                        reminder_type="no_reply_30m",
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
                logger.info("[SCHEDULER] Sent 30m reminder for conv=%s awb=%s", conv.conversation_id, conv.awb)
            elif conv.reminder_sent_at <= cutoff:
                # Already reminded once and still silent -> hand to ops, never spam
                conv.ai_enabled = False
                conv.status = "pending_ops"
                conv.outcome = "no_reply"
                conv.updated_at = _utcnow()
                db.add(
                    ShipmentTimeline(
                        awb=conv.awb,
                        conversation_id=conv.conversation_id,
                        event_type="ESCALATED_NO_REPLY",
                        description="No customer reply after 1 reminder; handed to ops desk",
                    )
                )
                changed = True
                logger.info("[SCHEDULER] Escalated silent conv=%s awb=%s to pending_ops", conv.conversation_id, conv.awb)

        if changed:
            db.commit()
            invalidate_metrics_cache()
    except Exception as exc:
        db.rollback()
        logger.warning("[SCHEDULER] Reminder job error: %s", exc)
    finally:
        db.close()


async def run_reconcile_job() -> None:
    """Re-check TMS shipment state for any tms_operations stuck in status='unknown'."""
    db = SessionLocal()
    try:
        unknown_ops = db.query(TMSOperation).filter(TMSOperation.status == "unknown").limit(20).all()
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
                if reconciled:
                    op.status = "success"
                    op.completed_at = _utcnow()
                    if conv:
                        conv.status = "resolved"
                        conv.outcome = op.action
                        conv.resolved_at = _utcnow()
                    changed = True
                    logger.info("[SCHEDULER] Reconciled TMS op=%s awb=%s action=%s", op.id, op.awb, op.action)
            except Exception as exc:
                logger.warning("[SCHEDULER] Reconcile check failed for op=%s: %s", op.id, exc)

        if changed:
            db.commit()
            invalidate_metrics_cache()
    finally:
        db.close()


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(run_reminder_job, "interval", minutes=1, id="ndr_reminder_job", replace_existing=True)
    _scheduler.add_job(run_reconcile_job, "interval", minutes=2, id="ndr_reconcile_job", replace_existing=True)
    _scheduler.start()
    logger.info("[SCHEDULER] Started reminder (1m check) and reconciliation (2m check) jobs")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("[SCHEDULER] Stopped background scheduler")
