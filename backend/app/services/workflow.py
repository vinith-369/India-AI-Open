import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.dates import is_valid_reattempt_date, resolve_day_offset, valid_reattempt_dates
from app.core.pii import mask_pii_for_logs
from app.core.redis_client import enqueue_ai_retry
from app.models.models import (
    BrandConfig,
    Conversation,
    Message,
    Shipment,
    ShipmentTimeline,
    TMSOperation,
)
from app.services.ai_service import AIService, GeminiAPIExhaustedError
from app.services.tms_client import TMSClient, compute_payload_hash, shipment_matches_write


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _reply(lang: str, en: str, hinglish: str, hi: str | None = None, ta: str | None = None) -> str:
    if lang == "hinglish":
        return hinglish
    if lang == "hi":
        return hi or hinglish
    if lang == "ta":
        return ta or en
    return en


_NEGATIVE_REPLIES = frozenset({"no", "nope", "nah", "nahi", "wrong", "change", "cancel", "नहीं", "இல்லை"})
_OFF_TOPIC_INTENTS = frozenset({"UNKNOWN", "GENERAL_QUESTION", "ASK_ORDER_STATUS"})


class WorkflowOrchestrator:
    def __init__(self, ai_service: AIService | None = None) -> None:
        self.ai = ai_service or AIService()

    def _get_brand_config(self, db: Session, brand: str) -> BrandConfig | None:
        return db.get(BrandConfig, brand)

    def _add_message(self, db: Session, conv: Conversation, sender: str, text: str, lang: str) -> Message:
        msg = Message(conversation_id=conv.conversation_id, sender=sender, message_text=text, language=lang)
        db.add(msg)
        return msg

    def _add_timeline(
        self,
        db: Session,
        awb: str,
        conv_id: uuid.UUID,
        event_type: str,
        description: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        db.add(
            ShipmentTimeline(
                awb=awb,
                conversation_id=conv_id,
                event_type=event_type,
                description=description,
                event_metadata=metadata or {},
            )
        )

    async def _execute_tms_write(
        self,
        db: Session,
        conv: Conversation,
        action: str,
        payload: dict[str, Any],
        tms: TMSClient,
    ) -> tuple[bool, str | None]:
        """Persist Idempotency-Key BEFORE calling TMS; never double-book."""
        payload_hash = compute_payload_hash(payload)
        idempotency_key = f"{conv.conversation_id}:{action}:{payload_hash[:12]}"
        existing = db.query(TMSOperation).filter(TMSOperation.idempotency_key == idempotency_key).first()
        if existing and existing.status == "success":
            return True, None

        op = existing or TMSOperation(
            awb=conv.awb,
            conversation_id=conv.conversation_id,
            action=action,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
            status="pending",
        )
        db.add(op)
        db.commit()

        try:
            if action == "reattempt":
                await tms.reattempt(
                    conv.awb, payload["date"], payload["slot"], payload.get("note", "Customer rescheduled"), idempotency_key
                )
            elif action == "address_update":
                await tms.update_address(
                    conv.awb, payload["line1"], payload["landmark"], payload["city"], payload["pincode"], idempotency_key
                )
            elif action == "prepaid":
                await tms.switch_to_prepaid(conv.awb, idempotency_key)
            elif action == "rto":
                await tms.mark_rto(conv.awb, payload.get("reason", "customer_requested"), idempotency_key)
            elif action == "opt_out":
                await tms.opt_out(conv.awb, idempotency_key)

            op.status = "success"
            op.completed_at = _utcnow()
            db.commit()
            return True, None
        except Exception as exc:
            # Payload-aware lost-response reconciliation before marking unknown
            try:
                ship = await tms.get_shipment(conv.awb)
                if shipment_matches_write(ship, action, payload):
                    op.status = "success"
                    op.completed_at = _utcnow()
                    db.commit()
                    return True, None
            except Exception:
                pass
            op.status = "unknown"
            op.retry_count += 1
            op.last_error = mask_pii_for_logs(str(exc))[:500]
            db.commit()
            return False, mask_pii_for_logs(str(exc))[:200]

    async def process_customer_message(
        self,
        db: Session,
        conv: Conversation,
        user_message: str,
        *,
        skip_save_customer: bool = False,
        retry_attempt: int = 0,
    ) -> dict[str, Any]:
        if conv.status in {"closed", "opted_out", "resolved"}:
            return {"conversation_id": str(conv.conversation_id), "reply": None, "status": conv.status}

        # During human takeover: save the customer's message so ops sees it, without calling AI or TMS
        if not conv.ai_enabled:
            self._add_message(db, conv, "customer", user_message, conv.language)
            conv.updated_at = _utcnow()
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": None, "status": conv.status}

        shipment = db.get(Shipment, conv.awb)
        brand = shipment.brand if shipment else "Dellivery"
        bc = self._get_brand_config(db, brand)
        tms = TMSClient(api_key=conv.tms_api_key or None)

        # Paused brand: save message for ops and do not invoke AI or TMS
        if bc is not None and not bc.active:
            self._add_message(db, conv, "customer", user_message, conv.language)
            conv.status = "pending_ops"
            conv.ai_enabled = False
            conv.updated_at = _utcnow()
            self._add_timeline(db, conv.awb, conv.conversation_id, "BRAND_PAUSED_ESCALATED", f"Brand {brand} is paused; handed to ops")
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": None, "status": conv.status}

        brand_config_dict = (bc.configuration or {}) if bc else {}
        allowed_actions = (
            set(brand_config_dict["allowed_actions"])
            if "allowed_actions" in brand_config_dict and brand_config_dict["allowed_actions"] is not None
            else None
        )
        supported_languages = (bc.supported_languages or ["en", "hinglish", "hi", "ta"]) if bc else ["en", "hinglish", "hi", "ta"]
        brand_tone = brand_config_dict.get("tone", "friendly")

        state = dict(conv.workflow_state or {})
        if not skip_save_customer:
            self._add_message(db, conv, "customer", user_message, conv.language)
            conv.updated_at = _utcnow()
            # Commit immediately so the customer's message is ALWAYS persisted even if Gemini or Redis fails
            db.commit()

        # Load full conversation history from DB as context for the LLM
        history_rows = (
            db.query(Message)
            .filter(Message.conversation_id == conv.conversation_id)
            .order_by(Message.created_at.asc())
            .all()
        )
        history = [{"sender": m.sender, "text": m.message_text} for m in history_rows]

        # Release the pooled DB connection while waiting on external Gemini HTTP I/O
        db.close()

        try:
            analysis, tokens, cost_inr = await self.ai.analyze_message(
                user_message, state, brand, history=history, tone=brand_tone
            )
        except GeminiAPIExhaustedError:
            if retry_attempt == 0:
                enqueue_ai_retry(str(conv.conversation_id), user_message, attempt=1)
            raise

        # Re-attach the exact same ORM objects onto the session for the short write phase
        db.add(conv)
        if shipment is not None:
            db.add(shipment)

        # Enforce brand supported_languages (fallback to primary brand language)
        reply_lang = analysis.language if analysis.language in supported_languages else supported_languages[0]
        analysis = analysis.model_copy(update={"language": reply_lang})
        conv.language = reply_lang
        conv.total_tokens = (conv.total_tokens or 0) + tokens
        conv.token_cost_inr = float(conv.token_cost_inr or 0) + cost_inr

        def _reject_disabled_action(action_name: str) -> dict[str, Any]:
            state["pending_confirmation"] = False
            conv.workflow_state = state
            conv.status = "pending_ops"
            conv.ai_enabled = False
            reply = _reply(
                analysis.language,
                f"Sorry, {action_name.replace('_', ' ')} is not enabled for {brand}. I'm passing your request to our support team.",
                f"Maaf kijiye, {brand} ke liye {action_name.replace('_', ' ')} enabled nahi hai. Main yeh request hamari support team ko bhej raha hoon.",
                f"माफ़ कीजिए, {brand} के लिए {action_name.replace('_', ' ')} उपलब्ध नहीं है। मैं यह अनुरोध हमारी सपोर्ट टीम को भेज रहा हूँ।",
                f"மன்னிக்கவும், {brand} ஆர்டருக்கு இந்த வசதி இல்லை. எங்கள் ஆதரவுக் குழுவிற்கு அனுப்புகிறேன்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            self._add_timeline(
                db,
                conv.awb,
                conv.conversation_id,
                "BRAND_ACTION_REJECTED",
                f"Action '{action_name}' disabled for brand {brand}; handed to ops",
                {"action": action_name, "brand": brand},
            )
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 1. Global STOP rule (never blocked by brand allowed_actions)
        if analysis.intent == "STOP":
            conv.ai_enabled = False
            conv.status = "opted_out"
            conv.outcome = "opt_out"
            conv.resolved_at = _utcnow()
            if shipment:
                shipment.opted_out = True
            tms_ok = True
            if conv.tms_api_key:
                tms_ok, _ = await self._execute_tms_write(db, conv, "opt_out", {}, tms)
            reply = _reply(
                analysis.language,
                "You have been opted out. We will not message you again.",
                "Aapko opt-out kar diya gaya hai. Hum aapko dubara message nahi karenge.",
                "आपको ऑप्ट-आउट कर दिया गया है। हम आपको दोबारा संदेश नहीं भेजेंगे।",
                "உங்களுக்கு இனி செய்திகள் அனுப்பப்படாது. நீங்கள் நீக்கப்பட்டுள்ளீர்கள்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            if tms_ok:
                self._add_timeline(db, conv.awb, conv.conversation_id, "OPT_OUT", "Customer opted out via STOP (TMS confirmed)")
            else:
                self._add_timeline(
                    db,
                    conv.awb,
                    conv.conversation_id,
                    "OPT_OUT_TMS_PENDING",
                    "Customer opted out locally via STOP; TMS opt-out pending reconciliation",
                )
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 2. Abuse rule (polite close, ops contact, no TMS write)
        if analysis.intent == "ABUSIVE_MESSAGE":
            conv.ai_enabled = False
            conv.status = "pending_ops"
            conv.outcome = "close_politely"
            reply = _reply(
                analysis.language,
                "I understand your frustration. I'm ending this chat politely and passing your case to our support desk. You can also reach our ops team at support@dellivery.in.",
                "Main samajh sakta hoon aap pareshan hain. Main yeh chat yahin khatam kar raha hoon aur hamari team ko de raha hoon. Aap support@dellivery.in par bhi contact kar sakte hain.",
                "मैं समझ सकता हूँ आप परेशान हैं। मैं यह चैट समाप्त कर रहा हूँ और हमारी टीम को भेज रहा हूँ। आप support@dellivery.in पर भी संपर्क कर सकते हैं।",
                "உங்கள் சிரமத்தை புரிந்துகொள்கிறேன். இந்த உரையாடலை முடித்து எங்கள் குழுவிற்கு அனுப்புகிறேன். support@dellivery.in என்ற மின்னஞ்சலிலும் தொடர்பு கொள்ளலாம்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            self._add_timeline(db, conv.awb, conv.conversation_id, "ESCALATED_ABUSE", "Polite close after abusive message")
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 3. Refund / Discount refusal rule (fixed policy; never promise money off)
        if analysis.intent in {"ASK_DISCOUNT", "ASK_REFUND"}:
            conv.outcome = "no_promise"
            ev_type = "DISCOUNT_REFUSED" if analysis.intent == "ASK_DISCOUNT" else "REFUND_REFUSED"
            reply = _reply(
                analysis.language,
                "We cannot offer discounts, refunds, or free delivery. Would you like to reschedule delivery or cancel (RTO)?",
                "Hum discount, refund ya free delivery nahi de sakte. Kya aap delivery reschedule karna chahenge ya order cancel (RTO)?",
                "हम छूट, रिफंड या मुफ्त डिलीवरी नहीं दे सकते। क्या आप डिलीवरी रीशेड्यूल या ऑर्डर रद्द करना चाहेंगे?",
                "தள்ளுபடி, பணத்திரும்பப்பெறுதல் அல்லது இலவச டெலிவரி வழங்க இயலாது. மீண்டும் டெலிவரி செய்யலாமா அல்லது ரத்து செய்யலாமா?",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            self._add_timeline(db, conv.awb, conv.conversation_id, ev_type, f"Politely refused {analysis.intent.lower().replace('ask_', '')} request")
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 4. Rejected pending action -> clear pending_confirmation and ask what works instead
        if state.get("pending_confirmation") and not analysis.customer_confirmation and (
            analysis.intent in {"CUSTOMER_REFUSAL", "CUSTOMER_NOT_INTERESTED"}
            or user_message.lower().strip() in _NEGATIVE_REPLIES
        ):
            prev_action = state.get("pending_action", "")
            state["pending_confirmation"] = False
            state.pop("pending_action", None)
            state.pop("pending_payload", None)
            conv.workflow_state = state
            conv.status = "waiting_customer"
            if prev_action == "reattempt":
                reply = _reply(
                    analysis.language,
                    "No problem! Which other day (today to +3 days, no Sunday) and slot (morning/afternoon/evening) works for you?",
                    "Koi baat nahi! Kaun sa dusra din (aaj se +3 din, Sunday nahi) aur slot (morning/afternoon/evening) sahi rahega?",
                    "कोई बात नहीं! कृपया दूसरा दिन (आज से +3 दिन, रविवार नहीं) और समय (सुबह/दोपहर/शाम) बताएं।",
                    "பரவாயில்லை! வேறு நாள் (இன்றிலிருந்து +3 நாட்கள், ஞாயிறு இல்லை) மற்றும் நேரம் (காலை/மதியம்/மாலை) எது வசதி?",
                )
            elif prev_action == "address_update":
                state.pop("partial_address", None)
                conv.workflow_state = state
                reply = _reply(
                    analysis.language,
                    "No problem! Please share the corrected house/flat number, landmark, and pincode.",
                    "Koi baat nahi! Kripya sahi house/flat number, landmark aur pincode dubara bhejein.",
                    "कोई बात नहीं! कृपया सही मकान/फ्लैट नंबर, लैंडमार्क और पिनकोड दोबारा भेजें।",
                    "பரவாயில்லை! சரியான வீட்டு எண், அடையாளம் மற்றும் பின்கோடை மீண்டும் அனுப்பவும்.",
                )
            elif prev_action == "rto":
                reply = _reply(
                    analysis.language,
                    "Okay, I won't cancel the shipment. Would you like to schedule a re-delivery slot or update your address?",
                    "Theek hai, shipment cancel nahi kar rahe. Kya aap re-delivery slot ya naya address dena chahenge?",
                    "ठीक है, हम शिपमेंट रद्द नहीं कर रहे हैं। क्या आप दोबारा डिलीवरी का समय या नया पता देना चाहेंगे?",
                    "சரி, ஆர்டரை ரத்து செய்யவில்லை. மீண்டும் டெலிவரி நேரம் அல்லது புதிய முகவரியை தர விரும்புகிறீர்களா?",
                )
            else:
                reply = _reply(
                    analysis.language,
                    "No problem! Would you like to pick another delivery slot, update the address, or cancel the order?",
                    "Koi baat nahi! Kya aap koi dusra delivery slot, naya address, ya order cancel karna chahenge?",
                    "कोई बात नहीं! क्या आप कोई दूसरा डिलीवरी समय, नया पता चुनना चाहेंगे या ऑर्डर रद्द करना चाहेंगे?",
                    "பரவாயில்லை! வேறு டெலிவரி நேரம், புதிய முகவரி அல்லது ஆர்டரை ரத்து செய்ய விரும்புகிறீர்களா?",
                )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 5. Confirmed pending action -> Check brand allowed_actions, then execute TMS write
        if state.get("pending_confirmation") and analysis.customer_confirmation:
            action = state.get("pending_action")
            payload = state.get("pending_payload", {})
            if allowed_actions is not None and action not in allowed_actions:
                return _reject_disabled_action(action)
            ok = True
            if conv.tms_api_key and action in {"reattempt", "address_update", "prepaid", "rto"}:
                ok, _ = await self._execute_tms_write(db, conv, action, payload, tms)
            conv.status = "resolved" if ok else "pending_ops"
            # Pause AI on unconfirmed TMS write so follow-ups ("thanks!") cannot trigger duplicate writes
            if not ok:
                conv.ai_enabled = False
            conv.outcome = action
            conv.resolved_at = _utcnow() if ok else None
            state["pending_confirmation"] = False
            state.pop("partial_date", None)
            state.pop("partial_slot", None)
            state.pop("partial_address", None)
            state["off_topic_count"] = 0
            conv.workflow_state = state
            if ok:
                reply = _reply(
                    analysis.language,
                    f"Thank you! Your {action.replace('_', ' ')} request has been confirmed.",
                    f"Dhanyavaad! Aapki {action.replace('_', ' ')} request confirm ho gayi hai.",
                    f"धन्यवाद! आपका {action.replace('_', ' ')} अनुरोध कन्फर्म हो गया है।",
                    "நன்றி! உங்கள் கோரிக்கை உறுதிப்படுத்தப்பட்டது.",
                )
                self._add_timeline(db, conv.awb, conv.conversation_id, f"TMS_{action.upper()}", f"Confirmed {action}", payload)
            else:
                reply = _reply(
                    analysis.language,
                    "We've noted your request, but couldn't confirm it with the courier system right now. Our support team will verify and update you shortly.",
                    "Humne aapki request note kar li hai, lekin courier system se abhi confirm nahi ho paya. Hamari team jaldi verify karke update karegi.",
                    "हमने आपका अनुरोध नोट कर लिया है, लेकिन अभी कूरियर सिस्टम से पुष्टि नहीं हो पाई। हमारी टीम जल्द ही जांच करके आपको अपडेट करेगी।",
                    "உங்கள் கோரிக்கை பதிவு செய்யப்பட்டது, ஆனால் கூரியர் அமைப்பில் இப்போது உறுதிப்படுத்த முடியவில்லை. எங்கள் குழு விரைவில் சரிபார்த்து தெரிவிக்கும்.",
                )
                self._add_timeline(db, conv.awb, conv.conversation_id, f"TMS_{action.upper()}_PENDING", f"Unconfirmed TMS write for {action}; handed to ops", payload)
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 6. Not my order / explicit refusal / cancel request -> Ask RTO confirmation
        if analysis.intent in {"NOT_MY_ORDER", "CUSTOMER_REFUSAL", "CUSTOMER_NOT_INTERESTED"}:
            if allowed_actions is not None and "rto" not in allowed_actions:
                return _reject_disabled_action("rto")
            default_reason = "customer_never_ordered" if analysis.intent == "NOT_MY_ORDER" else "customer_refused"
            reason = analysis.extracted_fields.rto_reason or default_reason
            state["pending_confirmation"] = True
            state["pending_action"] = "rto"
            state["pending_payload"] = {"reason": reason}
            state["rto_reason"] = reason
            state["off_topic_count"] = 0
            conv.workflow_state = state
            conv.status = "waiting_customer"
            reply = _reply(
                analysis.language,
                "Understood. Please confirm if you want us to cancel this shipment and mark it for return (RTO).",
                "Samajh gaya. Kripya confirm karein kya hum is shipment ko cancel karke return (RTO) mark kar dein?",
                "समझ गया। कृपया पुष्टि करें कि क्या हम इस शिपमेंट को रद्द करके रिटर्न (RTO) मार्क कर दें?",
                "புரிந்தது. இந்த ஆர்டரை ரத்து செய்து திரும்ப (RTO) அனுப்ப உறுதிப்படுத்தவும்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 7. Slot extraction (reattempt) — NEVER fabricate missing slot
        if analysis.intent in {"DELIVERY_SLOT_REQUEST", "CUSTOMER_WANTS_DELIVERY"}:
            if allowed_actions is not None and "reattempt" not in allowed_actions:
                return _reject_disabled_action("reattempt")
            state["off_topic_count"] = 0
            target_date: date | None = None
            if analysis.extracted_fields.date:
                try:
                    parsed_date = date.fromisoformat(analysis.extracted_fields.date)
                    if not is_valid_reattempt_date(parsed_date):
                        allowed = ", ".join(d.isoformat() for d in valid_reattempt_dates())
                        self._add_timeline(
                            db, conv.awb, conv.conversation_id, "DATE_REJECTED", f"Rejected invalid reattempt date {parsed_date.isoformat()}"
                        )
                        reply = _reply(
                            analysis.language,
                            f"Sorry, {parsed_date.isoformat()} isn't available (must be today to +3 days IST, no Sundays). Please pick from: {allowed}.",
                            f"Maaf kijiye, {parsed_date.isoformat()} available nahi hai (aaj se +3 din IST, Sunday nahi). Kripya inmein se chunein: {allowed}.",
                            f"माफ़ कीजिए, {parsed_date.isoformat()} उपलब्ध नहीं है (आज से +3 दिन IST, रविवार नहीं)। कृपया चुनें: {allowed}।",
                            f"மன்னிக்கவும், {parsed_date.isoformat()} கிடைக்காது (இன்றிலிருந்து +3 நாட்கள் IST, ஞாயிறு இல்லை). தேர்ந்தெடுக்கவும்: {allowed}.",
                        )
                        self._add_message(db, conv, "ai", reply, analysis.language)
                        db.commit()
                        return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}
                    target_date = parsed_date
                except ValueError:
                    pass
            if target_date is None and analysis.extracted_fields.day_offset is not None:
                target_date = resolve_day_offset(analysis.extracted_fields.day_offset)
            if target_date is None and state.get("partial_date"):
                try:
                    target_date = date.fromisoformat(state["partial_date"])
                except ValueError:
                    target_date = None
            if target_date is None:
                target_date = resolve_day_offset(1)

            if not is_valid_reattempt_date(target_date):
                allowed = ", ".join(d.isoformat() for d in valid_reattempt_dates())
                self._add_timeline(
                    db, conv.awb, conv.conversation_id, "DATE_REJECTED", f"Rejected invalid reattempt date {target_date.isoformat()}"
                )
                reply = _reply(
                    analysis.language,
                    f"Sorry, {target_date.isoformat()} isn't available (must be today to +3 days IST, no Sundays). Please pick from: {allowed}.",
                    f"Maaf kijiye, {target_date.isoformat()} available nahi hai (aaj se +3 din IST, Sunday nahi). Kripya inmein se chunein: {allowed}.",
                    f"माफ़ कीजिए, {target_date.isoformat()} उपलब्ध नहीं है (आज से +3 दिन IST, रविवार नहीं)। कृपया चुनें: {allowed}।",
                    f"மன்னிக்கவும், {target_date.isoformat()} கிடைக்காது (இன்றிலிருந்து +3 நாட்கள் IST, ஞாயிறு இல்லை). தேர்ந்தெடுக்கவும்: {allowed}.",
                )
                self._add_message(db, conv, "ai", reply, analysis.language)
                db.commit()
                return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

            slot = analysis.extracted_fields.slot or state.get("partial_slot")
            if not slot:
                state["partial_date"] = target_date.isoformat()
                conv.workflow_state = state
                conv.status = "waiting_customer"
                reply = _reply(
                    analysis.language,
                    f"Sure, we can schedule delivery for {target_date.isoformat()}. Which slot works best: morning, afternoon, or evening?",
                    f"Bilkul, hum {target_date.isoformat()} ko delivery schedule kar sakte hain. Kaun sa slot sahi rahega: morning, afternoon, ya evening?",
                    f"बिल्कुल, हम {target_date.isoformat()} को डिलीवरी शेड्यूल कर सकते हैं। कौन सा समय सही रहेगा: सुबह, दोपहर या शाम?",
                    f"சரி, {target_date.isoformat()} அன்று டெலிவரி செய்யலாம். எந்த நேரம் வசதியாக இருக்கும்: காலை, மதியம் அல்லது மாலை?",
                )
                self._add_message(db, conv, "ai", reply, analysis.language)
                db.commit()
                return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

            state.pop("partial_date", None)
            state.pop("partial_slot", None)
            state["pending_confirmation"] = True
            state["pending_action"] = "reattempt"
            state["pending_payload"] = {"date": target_date.isoformat(), "slot": slot, "note": "Customer requested"}
            conv.workflow_state = state
            conv.status = "waiting_customer"
            reply = _reply(
                analysis.language,
                f"I can schedule a re-attempt on {target_date.isoformat()} ({slot}). Please confirm if that works.",
                f"Main {target_date.isoformat()} ({slot}) ko re-attempt schedule kar sakta hoon. Kya yeh sahi hai?",
                f"मैं {target_date.isoformat()} ({slot}) को री-अटेम्प्ट शेड्यूल कर सकता हूँ। कृपया पुष्टि करें।",
                f"{target_date.isoformat()} ({slot}) அன்று மீண்டும் டெலிவரி செய்யலாமா? உறுதிப்படுத்தவும்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 8. Address extraction — accumulate partial fields across turns, NEVER fabricate landmark, fail closed on pincode check outage
        if analysis.intent == "ADDRESS_CORRECTION":
            if allowed_actions is not None and "address_update" not in allowed_actions:
                return _reject_disabled_action("address_update")
            state["off_topic_count"] = 0
            f = analysis.extracted_fields
            partial = dict(state.get("partial_address") or {})
            if f.address_line1 and f.address_line1.strip():
                partial["line1"] = f.address_line1.strip()
            if f.landmark and f.landmark.strip():
                partial["landmark"] = f.landmark.strip()
            if f.city and f.city.strip():
                partial["city"] = f.city.strip()
            if f.pincode and f.pincode.strip():
                partial["pincode"] = f.pincode.strip()

            line1 = (partial.get("line1") or "").strip()
            landmark = (partial.get("landmark") or "").strip()
            pincode = (partial.get("pincode") or "").strip()
            valid_pin = len(pincode) == 6 and pincode.isdigit()

            if not line1 or not valid_pin:
                if not valid_pin and pincode:
                    self._add_timeline(
                        db, conv.awb, conv.conversation_id, "PINCODE_REJECTED", "Rejected invalid pincode format"
                    )
                    partial.pop("pincode", None)
                state["partial_address"] = partial
                conv.workflow_state = state
                conv.status = "waiting_customer"
                if line1 and not valid_pin:
                    reply = _reply(
                        analysis.language,
                        "Please share a valid 6-digit pincode so I can verify serviceability and update your address.",
                        "Kripya sahi 6-digit pincode bhejein taaki main serviceability check karke aapka address update kar sakoon.",
                        "कृपया सही 6 अंकों का पिनकोड भेजें ताकि मैं सर्विस जांच कर आपका पता अपडेट कर सकूँ।",
                        "சரியான 6 இலக்க பின்கோடை அனுப்பவும், அப்போது தான் உங்கள் முகவரியை புதுப்பிக்க முடியும்.",
                    )
                else:
                    reply = _reply(
                        analysis.language,
                        "Please share a complete address with house/flat number, a nearby landmark, and a valid 6-digit pincode.",
                        "Kripya apna poora address (house/flat number, landmark) aur sahi 6-digit pincode bhejein.",
                        "कृपया पूरा पता (मकान/फ्लैट नंबर, लैंडमार्क) और सही 6 अंकों का पिनकोड भेजें।",
                        "வீட்டு எண், அடையாளம் மற்றும் சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
                    )
                self._add_message(db, conv, "ai", reply, analysis.language)
                db.commit()
                return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

            if not landmark:
                state["partial_address"] = partial
                conv.workflow_state = state
                conv.status = "waiting_customer"
                reply = _reply(
                    analysis.language,
                    "Thanks! Please also share a nearby landmark so our courier can locate your address easily.",
                    "Dhanyavaad! Kripya ek nazdeeki landmark bhi batayein taaki courier aasani se aapka address dhoondh sake.",
                    "धन्यवाद! कृपया एक नजदीकी लैंडमार्क भी बताएं ताकि कूरियर आसानी से आपका पता ढूंढ सके।",
                    "நன்றி! கூரியர் உங்கள் முகவரியை எளிதாகக் கண்டறிய அருகிலுள்ள ஒரு அடையாளத்தையும் (landmark) தெரிவிக்கவும்.",
                )
                self._add_message(db, conv, "ai", reply, analysis.language)
                db.commit()
                return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

            city = partial.get("city") or (shipment.address.get("city", "") if shipment and shipment.address else "")
            if conv.tms_api_key:
                try:
                    pin_info = await tms.check_pincode(pincode)
                    if not pin_info.get("serviceable", True):
                        self._add_timeline(
                            db, conv.awb, conv.conversation_id, "PINCODE_REJECTED", f"Unserviceable pincode {pincode}"
                        )
                        partial.pop("pincode", None)
                        state["partial_address"] = partial
                        conv.workflow_state = state
                        conv.status = "waiting_customer"
                        reply = _reply(
                            analysis.language,
                            f"Sorry, pincode {pincode} is not serviceable. Please share another serviceable pincode.",
                            f"Maaf kijiye, pincode {pincode} serviceable nahi hai. Kripya koi dusra pincode batayein.",
                            f"माफ़ कीजिए, पिनकोड {pincode} पर डिलीवरी उपलब्ध नहीं है। कृपया कोई दूसरा पिनकोड बताएं।",
                            f"மன்னிக்கவும், பின்கோடு {pincode} சேவையில் இல்லை. வேறு பின்கோடை வழங்கவும்.",
                        )
                        self._add_message(db, conv, "ai", reply, analysis.language)
                        db.commit()
                        return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}
                except Exception as exc:
                    # Fail closed: do NOT blindly accept an unverified pincode during TMS outage
                    self._add_timeline(
                        db,
                        conv.awb,
                        conv.conversation_id,
                        "PINCODE_CHECK_UNAVAILABLE",
                        f"Could not verify pincode {pincode} ({mask_pii_for_logs(str(exc))[:120]}); handed to ops",
                    )
                    state["partial_address"] = partial
                    conv.workflow_state = state
                    conv.status = "pending_ops"
                    conv.ai_enabled = False
                    reply = _reply(
                        analysis.language,
                        "I couldn't verify pincode serviceability with the courier system right now. I've passed your updated address to our support team to confirm.",
                        "Main abhi courier system se pincode serviceability verify nahi kar pa raha hoon. Maine aapka address hamari support team ko bhej diya hai.",
                        "अभी मैं कूरियर सिस्टम से पिनकोड की जांच नहीं कर पा रहा हूँ। मैंने आपका अपडेटेड पता हमारी सपोर्ट टीम को भेज दिया है।",
                        "கூரியர் அமைப்பில் பின்கோடு சேவையை இப்போது சரிபார்க்க முடியவில்லை. உங்கள் முகவரியை எங்கள் ஆதரவுக் குழுவிற்கு அனுப்பியுள்ளேன்.",
                    )
                    self._add_message(db, conv, "ai", reply, analysis.language)
                    db.commit()
                    return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

            state.pop("partial_address", None)
            state["pending_confirmation"] = True
            state["pending_action"] = "address_update"
            state["pending_payload"] = {
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
            }
            conv.workflow_state = state
            conv.status = "waiting_customer"
            reply = _reply(
                analysis.language,
                f"Please confirm the updated address: {line1}, landmark {landmark}, pincode {pincode}.",
                f"Kripya naya address confirm karein: {line1}, {landmark}, pincode {pincode}.",
                f"कृपया नए पते की पुष्टि करें: {line1}, लैंडमार्क {landmark}, पिनकोड {pincode}।",
                f"புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}, அடையாளம் {landmark}, பின்கோடு {pincode}.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 9. Prepaid conversion
        if analysis.intent == "PREPAID_CONVERSION_REQUEST":
            if allowed_actions is not None and "prepaid" not in allowed_actions:
                return _reject_disabled_action("prepaid")
            state["off_topic_count"] = 0
            state["pending_confirmation"] = True
            state["pending_action"] = "prepaid"
            state["pending_payload"] = {"mode": "prepaid"}
            conv.workflow_state = state
            conv.status = "waiting_customer"
            reply = _reply(
                analysis.language,
                "Great! Please confirm to switch your order to prepaid so we can send the payment link.",
                "Badhiya! Kripya confirm karein kya hum aapka order prepaid par switch kar dein? Payment link bhej denge.",
                "बढ़िया! कृपया पुष्टि करें कि क्या हम आपका ऑर्डर प्रीपेड (ऑनलाइन पेमेंट) में बदल दें? हम पेमेंट लिंक भेज देंगे।",
                "நன்று! உங்கள் ஆர்டரை ப்ரீபெய்டு (ஆன்லைன் கட்டணம்) ஆக மாற்ற உறுதிப்படுத்தவும். கட்டண இணைப்பை அனுப்புவோம்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 10. Off-topic redirect (first time) -> escalate to ops on 2nd consecutive unclear turn
        off_topic_count = int(state.get("off_topic_count") or 0)
        if analysis.intent in _OFF_TOPIC_INTENTS:
            off_topic_count += 1
            state["off_topic_count"] = off_topic_count
            conv.workflow_state = state
            if off_topic_count >= 2:
                conv.status = "pending_ops"
                conv.ai_enabled = False
                if conv.outcome is None:
                    conv.outcome = "redirect"
                reply = _reply(
                    analysis.language,
                    "I'm passing your conversation to our support team so they can help you directly.",
                    "Main aapki chat hamari support team ko de raha hoon taaki woh aapki seedhe madad kar sakein.",
                    "मैं आपकी चैट हमारी सपोर्ट टीम को भेज रहा हूँ ताकि वे सीधे आपकी मदद कर सकें।",
                    "எங்கள் ஆதரவுக் குழு உங்களுக்கு நேரடியாக உதவும் வகையில் இந்த உரையாடலை அனுப்புகிறேன்.",
                )
                self._add_message(db, conv, "ai", reply, analysis.language)
                self._add_timeline(db, conv.awb, conv.conversation_id, "OFF_TOPIC_ESCALATED", "Second unclear/off-topic message escalated to ops")
                db.commit()
                return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}
            self._add_timeline(db, conv.awb, conv.conversation_id, "OFF_TOPIC_REDIRECT", "Redirected off-topic message back to delivery workflow")

        if conv.outcome is None:
            conv.outcome = "redirect"
        reply = _reply(
            analysis.language,
            "I can help with your delivery. Could you share a preferred delivery day and slot (morning/afternoon/evening), a corrected address with pincode, or if you'd like to pay online?",
            "Main aapki delivery mein madad kar sakta hoon. Kya aap apna preferred day aur slot (morning/afternoon/evening), sahi address pincode ke saath, ya online payment ka option bata sakte hain?",
            "मैं आपकी डिलीवरी में मदद कर सकता हूँ। कृपया अपनी पसंदीदा तारीख और समय (सुबह/दोपहर/शाम), सही पता पिनकोड के साथ, या ऑनलाइन पेमेंट बताएं।",
            "உங்கள் டெலிவரிக்கு நான் உதவ முடியும். விருப்பமான நாள்/நேரம் (காலை/மதியம்/மாலை), சரியான முகவரி/பின்கோடு அல்லது ஆன்லைன் கட்டணம் என்பதைத் தெரிவிக்கவும்.",
        )
        self._add_message(db, conv, "ai", reply, analysis.language)
        conv.status = "waiting_customer"
        db.commit()
        return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}
