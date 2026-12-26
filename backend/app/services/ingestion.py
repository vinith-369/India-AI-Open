import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import BrandConfig, Conversation, Message, NDREvent, Shipment, ShipmentTimeline
from app.services.tms_client import TMSClient

logger = logging.getLogger("ndr_rescue.ingestion")


def make_event_fingerprint(awb: str, reason_code: str, attempt_no: int, attempted_at: str) -> str:
    raw = f"{awb}|{reason_code}|{attempt_no}|{attempted_at}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_initial_greeting(
    customer_name: str,
    brand: str,
    awb: str,
    reason_code: str,
    language: str,
    custom_template: str | None = None,
) -> str:
    """Generate the first outbound message using brand greeting template (when customized) or localized reason template."""
    name = customer_name or "there"
    lang = language if language in {"en", "hi", "ta", "hinglish"} else "en"
    if custom_template and custom_template.strip() and not custom_template.startswith("Hi {customer_name}, we tried delivering your {brand} order"):
        try:
            return custom_template.format(customer_name=name, brand=brand, awb=awb)
        except Exception:
            pass

    templates: dict[str, dict[str, str]] = {
        "CUSTOMER_NOT_REACHABLE": {
            "en": f"Hi {name}, we tried delivering your {brand} order ({awb}) but couldn't reach you. Please share a preferred day (today to +3 days, no Sunday) and slot (morning/afternoon/evening) for re-delivery.",
            "hi": f"नमस्ते {name}, हम आपका {brand} ऑर्डर ({awb}) डिलीवर करने आए थे लेकिन आपसे संपर्क नहीं हो पाया। कृपया दोबारा डिलीवरी के लिए अपनी पसंदीदा तारीख और समय (सुबह/दोपहर/शाम) बताएं।",
            "ta": f"வணக்கம் {name}, உங்கள் {brand} ஆர்டரை ({awb}) டெலிவரி செய்ய முயன்றோம், ஆனால் உங்களை தொடர்பு கொள்ள முடியவில்லை. மீண்டும் டெலிவரி செய்ய உங்களுக்கு விருப்பமான நாள் மற்றும் நேரத்தை (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
            "hinglish": f"Hi {name}, hum aapka {brand} order ({awb}) deliver karne aaye the par aapse contact nahi ho paya. Kripya re-delivery ke liye apna preferred din aur slot (morning/afternoon/evening) batayein.",
        },
        "ADDRESS_ISSUE": {
            "en": f"Hi {name}, our courier couldn't locate your address for your {brand} order ({awb}). Please share your complete house/flat number, a nearby landmark, and pincode.",
            "hi": f"नमस्ते {name}, हमारे कूरियर को आपके {brand} ऑर्डर ({awb}) के लिए आपका पता नहीं मिला। कृपया अपना पूरा मकान/फ्लैट नंबर, नजदीकी लैंडमार्क और पिनकोड भेजें।",
            "ta": f"வணக்கம் {name}, உங்கள் {brand} ஆர்டருக்கு ({awb}) முகவரியை கண்டறிய முடியவில்லை. உங்கள் முழு வீட்டு எண், அருகிலுள்ள அடையாளம் மற்றும் பின்கோடை அனுப்பவும்.",
            "hinglish": f"Hi {name}, hamare courier ko aapke {brand} order ({awb}) ka address nahi mila. Kripya apna poora house/flat number, landmark aur pincode bhejein.",
        },
        "FUTURE_DELIVERY_REQUESTED": {
            "en": f"Hi {name}, you requested a later delivery for your {brand} order ({awb}). Which day (today to +3 days, no Sunday) and slot (morning/afternoon/evening) works best?",
            "hi": f"नमस्ते {name}, आपने अपने {brand} ऑर्डर ({awb}) की डिलीवरी बाद में कराने का अनुरोध किया था। कृपया बताएं कौन सा दिन और समय (सुबह/दोपहर/शाम) सही रहेगा?",
            "ta": f"வணக்கம் {name}, உங்கள் {brand} ஆர்டரை ({awb}) பின்னர் டெலிவரி செய்ய கேட்டிருந்தீர்கள். எந்த நாள் மற்றும் நேரம் (காலை/மதியம்/மாலை) வசதியாக இருக்கும்?",
            "hinglish": f"Hi {name}, aapne apne {brand} order ({awb}) ki delivery baad mein mangi thi. Kaun sa din aur slot (morning/afternoon/evening) best rahega?",
        },
        "CUSTOMER_REFUSED": {
            "en": f"Hi {name}, our courier noted that your {brand} order ({awb}) was refused. Did you want us to re-attempt delivery or cancel it and mark it for return (RTO)?",
            "hi": f"नमस्ते {name}, हमारे कूरियर ने बताया कि आपने {brand} ऑर्डर ({awb}) लेने से मना किया। क्या आप दोबारा डिलीवरी चाहते हैं या इसे रद्द (RTO) कर दें?",
            "ta": f"வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({awb}) நிராகரிக்கப்பட்டதாக பதிவாகியுள்ளது. மீண்டும் டெலிவரி செய்யலாமா அல்லது ரத்து (RTO) செய்யலாமா?",
            "hinglish": f"Hi {name}, hamare courier ke hisaab se aapne {brand} order ({awb}) refuse kiya tha. Kya hum re-attempt karein ya cancel (RTO) mark kar dein?",
        },
        "COD_NOT_READY": {
            "en": f"Hi {name}, we couldn't complete your COD {brand} order ({awb}) as cash wasn't ready. Would you like to switch to prepaid (we'll send a payment link) or schedule another delivery slot?",
            "hi": f"नमस्ते {name}, कैश तैयार न होने के कारण आपका {brand} COD ऑर्डर ({awb}) डिलीवर नहीं हो सका। क्या आप ऑनलाइन पेमेंट (prepaid) करना चाहेंगे या कोई दूसरा समय चुनना चाहेंगे?",
            "ta": f"வணக்கம் {name}, பணம் தயாராக இல்லாததால் உங்கள் {brand} COD ஆர்டர் ({awb}) டெலிவரி செய்யப்படவில்லை. ஆன்லைனில் (prepaid) செலுத்த விரும்புகிறீர்களா அல்லது வேறு நேரத்தை தேர்ந்தெடுக்கிறீர்களா?",
            "hinglish": f"Hi {name}, cash ready na hone ki wajah se aapka {brand} COD order ({awb}) deliver nahi ho paya. Kya aap online (prepaid) pay karna chahenge ya naya delivery slot dena chahenge?",
        },
    }

    default_msg = (
        f"Hi {name}, we tried delivering your {brand} order ({awb}) "
        f"but couldn't complete it ({reason_code.replace('_', ' ').lower()}). How would you like to proceed?"
    )
    return templates.get(reason_code, {}).get(lang, default_msg)


def upsert_ndr_event(db: Session, item: dict[str, Any], tms_api_key: str = "") -> bool:
    """Idempotently ingest a single NDR event. Returns True if newly created."""
    awb = item["awb"]
    reason_code = item["reason_code"]
    attempt_no = int(item.get("attempt_no", 1))
    attempted_at_str = item.get("attempted_at", datetime.now(timezone.utc).isoformat())
    fp = make_event_fingerprint(awb, reason_code, attempt_no, attempted_at_str)

    if db.query(NDREvent).filter(NDREvent.event_fingerprint == fp).first():
        return False

    customer = item.get("customer") or {}
    address = item.get("address") or {}
    items = item.get("items") or []
    attempted_at = datetime.fromisoformat(attempted_at_str.replace("Z", "+00:00"))

    shipment = db.get(Shipment, awb)
    if not shipment:
        shipment = Shipment(
            awb=awb,
            brand=item.get("brand", "Unknown"),
            payment_mode=item.get("payment_mode", "COD"),
            cod_amount=item.get("cod_amount", 0),
            customer_name=customer.get("name", ""),
            customer_phone=customer.get("phone", ""),
            preferred_language=customer.get("preferred_language"),
            address=address,
            items=items,
            shipment_status="NDR",
        )
        db.add(shipment)
    else:
        shipment.synced_at = datetime.now(timezone.utc)

    event = NDREvent(
        awb=awb,
        tms_ndr_id=item.get("ndr_id"),
        reason_code=reason_code,
        courier_remark=item.get("courier_remark", ""),
        attempt_no=attempt_no,
        attempted_at=attempted_at,
        status="open",
        event_fingerprint=fp,
        raw_payload=item,
    )
    db.add(event)

    brand = item.get("brand", "Unknown")
    bc = db.get(BrandConfig, brand)
    if not bc:
        bc = BrandConfig(brand=brand)
        db.add(bc)
        db.flush()

    active_conv = (
        db.query(Conversation)
        .filter(Conversation.awb == awb, Conversation.status.in_(["open", "waiting_customer", "pending_ops"]))
        .first()
    )
    if not active_conv:
        raw_lang = customer.get("preferred_language") or "en"
        supported = bc.supported_languages or ["en", "hinglish", "hi", "ta"]
        lang = raw_lang if raw_lang in supported else supported[0]
        if not bc.active:
            conv = Conversation(
                awb=awb,
                tms_api_key=tms_api_key or settings.tms_api_key,
                status="pending_ops",
                ai_enabled=False,
                language=lang,
                workflow_state={"workflow": reason_code, "current_step": "PAUSED_BRAND", "pending_confirmation": False},
            )
            db.add(conv)
            db.flush()
            db.add(
                ShipmentTimeline(
                    awb=awb,
                    conversation_id=conv.conversation_id,
                    event_type="NDR_CREATED_BRAND_PAUSED",
                    description=f"Brand {brand} is paused; AI outreach skipped",
                )
            )
        else:
            conv = Conversation(
                awb=awb,
                tms_api_key=tms_api_key or settings.tms_api_key,
                status="waiting_customer",
                ai_enabled=True,
                language=lang,
                workflow_state={"workflow": reason_code, "current_step": "START", "pending_confirmation": False},
            )
            db.add(conv)
            db.flush()
            greeting = build_initial_greeting(
                customer_name=customer.get("name", "there"),
                brand=brand,
                awb=awb,
                reason_code=reason_code,
                language=lang,
                custom_template=bc.greeting,
            )
            db.add(Message(conversation_id=conv.conversation_id, sender="ai", message_text=greeting, language=lang))
            db.add(
                ShipmentTimeline(
                    awb=awb,
                    conversation_id=conv.conversation_id,
                    event_type="NDR_CREATED",
                    description=f"NDR attempt #{attempt_no}: {reason_code}",
                    event_metadata={"courier_remark": item.get("courier_remark", "")},
                )
            )
            logger.info("[INGEST] Created conversation %s for AWB=%s reason=%s lang=%s", conv.conversation_id, awb, reason_code, lang)

    db.commit()
    return True


async def poll_open_ndrs(
    db: Session,
    start_page: int = 1,
    max_pages: int | None = None,
    incremental: bool = False,
) -> dict[str, int]:
    """Poll open NDRs from TMS.

    - incremental=False: full scan from start_page until next_page is null.
    - incremental=True (background scheduler): reads page 1 for total count, then jumps
      directly to the LAST page (and previous page if needed) so newly created NDRs
      appended at the end are always picked up in 1–2 API calls without getting stuck on page 1.
    """
    import math

    tms = TMSClient()
    created = 0
    seen = 0
    pages_fetched = 0

    def _ingest_batch(batch: list[dict[str, Any]]) -> int:
        nonlocal seen, created
        page_created = 0
        for item in batch:
            seen += 1
            if upsert_ndr_event(db, item, tms_api_key=tms.api_key):
                created += 1
                page_created += 1
        return page_created

    if incremental:
        logger.info("[SYNC] Starting incremental TMS NDR sync (checking tail pages)")
        first = await tms.list_ndr(status="open", page=1, per_page=50)
        pages_fetched += 1
        total = int(first.get("total") or 0)
        per_page = int(first.get("per_page") or 50)
        last_page = max(1, math.ceil(total / per_page))

        first_created = _ingest_batch(first.get("data", []))
        logger.info("[SYNC] Page 1 checked (total=%d, last_page=%d, new=%d)", total, last_page, first_created)

        if last_page > 1:
            tail = await tms.list_ndr(status="open", page=last_page, per_page=per_page)
            pages_fetched += 1
            tail_created = _ingest_batch(tail.get("data", []))
            logger.info("[SYNC] Tail page %d checked (%d items, %d new)", last_page, len(tail.get("data", [])), tail_created)
            # If the entire last page was new, also step back one page to avoid missing any spillover
            if tail_created > 0 and tail_created == len(tail.get("data", [])) and last_page - 1 > 1:
                prev = await tms.list_ndr(status="open", page=last_page - 1, per_page=per_page)
                pages_fetched += 1
                prev_created = _ingest_batch(prev.get("data", []))
                logger.info("[SYNC] Previous tail page %d checked (%d items, %d new)", last_page - 1, len(prev.get("data", [])), prev_created)

        logger.info("[SYNC] Incremental finished: pages=%d seen=%d created=%d", pages_fetched, seen, created)
        return {"pages_fetched": pages_fetched, "total_seen": seen, "new_ndr_events": created}

    page = start_page
    logger.info("[SYNC] Starting full TMS NDR sync from page=%d until next_page is null", start_page)
    while max_pages is None or pages_fetched < max_pages:
        resp = await tms.list_ndr(status="open", page=page, per_page=50)
        batch = resp.get("data", [])
        pages_fetched += 1
        page_created = _ingest_batch(batch)
        logger.info(
            "[SYNC] Page %d fetched (%d items, %d new, next_page=%s)",
            page, len(batch), page_created, resp.get("next_page"),
        )
        if resp.get("next_page") is None:
            break
        page = resp["next_page"]

    logger.info("[SYNC] Finished: pages=%d seen=%d created=%d", pages_fetched, seen, created)
    return {"pages_fetched": pages_fetched, "total_seen": seen, "new_ndr_events": created}
