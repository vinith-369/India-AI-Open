"""Background APScheduler jobs: single localized 3h reminder, unknown TMS op reconciliation, auto-poll, and AI retry queue."""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.pii import mask_pii_for_logs
from app.core.redis_client import dequeue_ai_retry, enqueue_ai_retry, invalidate_metrics_cache
from app.models.models import BrandConfig, Conversation, Message, ReminderJob, Shipment, ShipmentTimeline, TMSOperation
from app.services.ai_service import GeminiAPIExhaustedError
from app.services.ingestion import poll_open_ndrs
from app.services.tms_client import TMSClient, shipment_matches_write
from app.services.workflow import WorkflowOrchestrator

logger = logging.getLogger("ndr_rescue.scheduler")

REMINDER_AFTER_MINUTES = 180  # 3 hours default (configurable per brand via brand_configs.reminder_minutes)
MAX_AI_RETRIES = 4
_scheduler: AsyncIOScheduler | None = None
_retry_orchestrator = WorkflowOrchestrator()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def build_reminder_message(language: str) -> str:
    """Return a single polite follow-up reminder in the customer's language."""
    lang = language if language in {"en", "hinglish", "hi", "ta"} else "en"
    reminders = {
        "en": (
            "Friendly reminder: we're waiting for your reply to complete delivery of your order. "
            "Reply with a preferred slot, corrected address, or STOP to opt out."
        ),
        "hinglish": (
            "Friendly reminder: hum aapke order ki delivery complete karne ke liye aapke reply ka wait kar rahe hain. "
            "Kripya apna preferred slot, sahi address bhejein, ya opt-out ke liye STOP reply karein."
        ),
        "hi": (
            "अनुस्मारक: हम आपके ऑर्डर की डिलीवरी पूरी करने के लिए आपके जवाब का इंतज़ार कर रहे हैं। "
            "कृपया अपनी पसंदीदा तारीख/समय या सही पता भेजें, या ऑप्ट-आउट के लिए STOP लिखें।"
        ),
        "ta": (
            "நினைவூட்டல்: உங்கள் ஆர்டரின் டெலிவரியை முடிக்க உங்கள் பதிலுக்காக காத்திருக்கிறோம். "
            "விருப்பமான நேரம், சரியான முகவரியை அனுப்பவும் அல்லது STOP எனப் பதிலளிக்கவும்."
        ),
    }
    return reminders[lang]


def build_reconcile_confirmation(language: str, action: str) -> str:
    label = action.replace("_", " ")
    if language == "hinglish":
        return f"Update: aapki {label} request courier system se confirm ho gayi hai. Dhanyavaad!"
    if language == "hi":
        return f"अपडेट: आपका {label} अनुरोध अब कूरियर सिस्टम से कन्फर्म हो गया है। धन्यवाद!"
    if language == "ta":
        return "புதுப்பிப்பு: உங்கள் கோரிக்கை கூரியர் அமைப்பில் உறுதிப்படுத்தப்பட்டது. நன்றி!"
    return f"Update: your {label} request is now confirmed with the courier system. Thank you!"


def run_reminder_job() -> None:
    """Send at most ONE localized reminder after brand's reminder_minutes (default 180m = 3h).

    Optional: if REMINDER_AUTO_ESCALATE_MINUTES > 0, hand silent threads to pending_ops
    after that many minutes post-reminder. Default 0 keeps threads open per docs/discovery.md.
    """
    db = SessionLocal()
    try:
        brand_minutes: dict[str, int] = {
            bc.brand: int(bc.reminder_minutes or REMINDER_AFTER_MINUTES)
            for bc in db.query(BrandConfig).all()
        }
        ship_brands: dict[str, str] = {
            row[0]: row[1] for row in db.query(Shipment.awb, Shipment.brand).all()
        }
        now = _utcnow()
        changed = False

        waiting = (
            db.query(Conversation)
            .filter(
                Conversation.status == "waiting_customer",
                Conversation.ai_enabled.is_(True),
                Conversation.reminder_sent_at.is_(None),
            )
            .all()
        )
        for conv in waiting:
            brand = ship_brands.get(conv.awb, "")
            delay_min = brand_minutes.get(brand, REMINDER_AFTER_MINUTES)
            if conv.updated_at and _as_utc(conv.updated_at) > (now - timedelta(minutes=delay_min)):
                continue
            existing = (
                db.query(ReminderJob)
                .filter(
                    ReminderJob.conversation_id == conv.conversation_id,
                    ReminderJob.reminder_type.in_(["no_reply_3h", "no_reply_2h", "no_reply_30m"]),
                )
                .first()
            )
            if existing:
                continue
            db.add(
                ReminderJob(
                    conversation_id=conv.conversation_id,
                    reminder_type="no_reply_3h",
                    scheduled_at=now,
                    sent_at=now,
                    status="sent",
                )
            )
            reminder_text = build_reminder_message(conv.language)
            db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text=reminder_text, language=conv.language))
            db.add(
                ShipmentTimeline(
                    awb=conv.awb,
                    conversation_id=conv.conversation_id,
                    event_type="REMINDER_SENT",
                    description=f"Sent single localized reminder ({conv.language}) after {delay_min}m silence",
                    event_metadata={"language": conv.language, "delay_minutes": delay_min},
                )
            )
            conv.reminder_sent_at = now
            conv.updated_at = now
            changed = True
            logger.info("[SCHEDULER] Sent %dm reminder (%s) for conv=%s awb=%s", delay_min, conv.language, conv.conversation_id, conv.awb)

        # Optional post-reminder escalation to ops desk when explicitly configured
        if settings.reminder_auto_escalate_minutes > 0:
            cutoff = now - timedelta(minutes=settings.reminder_auto_escalate_minutes)
            silent_after_reminder = (
                db.query(Conversation)
                .filter(
                    Conversation.status == "waiting_customer",
                    Conversation.ai_enabled.is_(True),
                    Conversation.reminder_sent_at.is_not(None),
                    Conversation.reminder_sent_at <= cutoff,
                )
                .all()
            )
            for conv in silent_after_reminder:
                conv.status = "pending_ops"
                conv.ai_enabled = False
                conv.updated_at = now
                db.add(
                    ShipmentTimeline(
                        awb=conv.awb,
                        conversation_id=conv.conversation_id,
                        event_type="NO_REPLY_ESCALATED",
                        description=f"No reply {settings.reminder_auto_escalate_minutes}m after reminder; handed to ops desk",
                    )
                )
                changed = True

        if changed:
            db.commit()
            invalidate_metrics_cache()
    except Exception as exc:
        db.rollback()
        logger.warning("[SCHEDULER] Reminder job error: %s", mask_pii_for_logs(str(exc)))
    finally:
        db.close()


async def run_reconcile_job() -> None:
    """Reconcile 'unknown' TMS ops: read shipment first (payload-aware); if missing, safely retry with same Idempotency-Key."""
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
            payload = ((conv.workflow_state or {}).get("pending_payload") or {}) if conv else {}
            try:
                ship = await tms.get_shipment(op.awb)
                reconciled = shipment_matches_write(ship, op.action, payload)

                # If NOT applied on TMS yet, safely re-send using the exact same Idempotency-Key
                if not reconciled and conv:
                    try:
                        if op.action == "reattempt" and payload.get("date") and payload.get("slot"):
                            await tms.reattempt(
                                op.awb, payload["date"], payload["slot"], payload.get("note", "Customer requested"), op.idempotency_key
                            )
                            reconciled = True
                        elif op.action == "address_update" and payload.get("pincode") and payload.get("line1"):
                            await tms.update_address(
                                op.awb, payload["line1"], payload.get("landmark", ""), payload.get("city", ""), payload["pincode"], op.idempotency_key
                            )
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
                        op.last_error = mask_pii_for_logs(str(retry_exc))[:500]
                        op.updated_at = _utcnow()
                        changed = True
                        logger.warning("[SCHEDULER] Retry failed for op=%s awb=%s: %s", op.id, op.awb, mask_pii_for_logs(str(retry_exc))[:200])

                if reconciled:
                    op.status = "success"
                    op.completed_at = _utcnow()
                    if conv:
                        if op.action == "opt_out":
                            conv.status = "opted_out"
                            conv.ai_enabled = False
                        else:
                            conv.status = "resolved"
                        conv.outcome = op.action
                        conv.resolved_at = _utcnow()
                        conv.updated_at = _utcnow()
                        confirm_text = build_reconcile_confirmation(conv.language, op.action)
                        if op.action != "opt_out":
                            db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text=confirm_text, language=conv.language))
                        db.add(
                            ShipmentTimeline(
                                awb=op.awb,
                                conversation_id=conv.conversation_id,
                                event_type=f"TMS_{op.action.upper()}_RECONCILED",
                                description=f"Confirmed {op.action} after payload-aware reconciliation/retry",
                            )
                        )
                    changed = True
                    logger.info("[SCHEDULER] Reconciled/retried TMS op=%s awb=%s action=%s", op.id, op.awb, op.action)
            except Exception as exc:
                logger.warning("[SCHEDULER] Reconcile check failed for op=%s: %s", op.id, mask_pii_for_logs(str(exc))[:200])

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
        logger.warning("[SCHEDULER] Auto-poll error: %s", mask_pii_for_logs(str(exc))[:200])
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
        if not conv or not conv.ai_enabled or conv.status in {"closed", "opted_out", "resolved"}:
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
                logger.warning("[RETRY] Re-queued conv=%s next_attempt=%d: %s", conv_id, attempt + 1, mask_pii_for_logs(str(exc))[:200])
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
        "[SCHEDULER] Started auto-poll (%ds, incremental), AI retry (30s), reminder (1m, default %dm), and reconciliation (2m) jobs",
        max(settings.poll_interval_seconds, 30),
        REMINDER_AFTER_MINUTES,
    )


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("[SCHEDULER] Stopped background scheduler")
