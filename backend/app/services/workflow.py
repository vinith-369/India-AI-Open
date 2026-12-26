import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.dates import is_valid_reattempt_date, resolve_day_offset, valid_reattempt_dates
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
from app.services.tms_client import TMSClient, compute_payload_hash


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
        self, db: Session, awb: str, conv_id: uuid.UUID, event_type: str, description: str, metadata: dict[str, Any] | None = None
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
        idempotency_key = f"{conv.conversation_id}:{action}:{compute_payload_hash(payload)[:12]}"
        existing = db.query(TMSOperation).filter(TMSOperation.idempotency_key == idempotency_key).first()
        if existing and existing.status == "success":
            return True, None

        op = existing or TMSOperation(
            awb=conv.awb,
            conversation_id=conv.conversation_id,
            action=action,
            idempotency_key=idempotency_key,
            payload_hash=compute_payload_hash(payload),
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
            # Reconcile lost response: check if the write actually landed on the TMS
            try:
                ship = await tms.get_shipment(conv.awb)
                timeline = ship.get("timeline") or []
                reconciled = (
                    (action == "opt_out" and bool(ship.get("opted_out")))
                    or (action == "reattempt" and ship.get("next_attempt") is not None)
                    or (action == "prepaid" and str(ship.get("payment_mode", "")).lower() == "prepaid")
                    or (action == "rto" and "rto" in str(ship.get("status", "")).lower())
                    or any(action.replace("_update", "") in str(ev.get("event", "")).lower() for ev in timeline)
                )
                if reconciled:
                    op.status = "success"
                    op.completed_at = _utcnow()
                    db.commit()
                    return True, None
            except Exception:
                pass
            op.status = "unknown"
            op.retry_count += 1
            op.last_error = str(exc)[:500]
            db.commit()
            return False, str(exc)[:200]

    async def process_customer_message(
        self, db: Session, conv: Conversation, user_message: str, *, skip_save_customer: bool = False, retry_attempt: int = 0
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
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": None, "status": conv.status}

        brand_config_dict = (bc.configuration or {}) if bc else {}
        allowed_actions = set(brand_config_dict["allowed_actions"]) if "allowed_actions" in brand_config_dict and brand_config_dict["allowed_actions"] is not None else None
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
        # so dozens of concurrent AI turns can run on a small PostgreSQL pool.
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
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 1. Global STOP rule
        if analysis.intent == "STOP":
            conv.ai_enabled = False
            conv.status = "opted_out"
            conv.outcome = "opt_out"
            conv.resolved_at = _utcnow()
            if shipment:
                shipment.opted_out = True
            if conv.tms_api_key:
                await self._execute_tms_write(db, conv, "opt_out", {}, tms)
            reply = _reply(
                analysis.language,
                "You have been opted out. We will not message you again.",
                "Aapko opt-out kar diya gaya hai. Hum aapko dubara message nahi karenge.",
                "आपको ऑप्ट-आउट कर दिया गया है। हम आपको दोबारा संदेश नहीं भेजेंगे।",
                "உங்களுக்கு இனி செய்திகள் அனுப்பப்படாது. நீங்கள் நீக்கப்பட்டுள்ளீர்கள்.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            self._add_timeline(db, conv.awb, conv.conversation_id, "OPT_OUT", "Customer opted out via STOP")
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 2. Abuse rule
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

        # 3. Refund / Discount refusal rule
        if analysis.intent in {"ASK_DISCOUNT", "ASK_REFUND"}:
            conv.outcome = "no_promise"
            reply = _reply(
                analysis.language,
                "We cannot offer discounts, refunds, or free delivery. Would you like to reschedule delivery or cancel (RTO)?",
                "Hum discount, refund ya free delivery nahi de sakte. Kya aap delivery reschedule karna chahenge ya order cancel (RTO)?",
                "हम छूट, रिफंड या मुफ्त डिलीवरी नहीं दे सकते। क्या आप डिलीवरी रीशेड्यूल या ऑर्डर रद्द करना चाहेंगे?",
                "தள்ளுபடி, பணத்திரும்பப்பெறுதல் அல்லது இலவச டெலிவரி வழங்க இயலாது. மீண்டும் டெலிவரி செய்யலாமா அல்லது ரத்து செய்யலாமா?",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 4. Not my order / RTO confirmation
        if analysis.intent == "NOT_MY_ORDER":
            if allowed_actions is not None and "rto" not in allowed_actions:
                return _reject_disabled_action("rto")
            state["pending_confirmation"] = True
            state["pending_action"] = "rto"
            state["rto_reason"] = analysis.extracted_fields.rto_reason or "customer_never_ordered"
            conv.workflow_state = state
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
            conv.outcome = action
            conv.resolved_at = _utcnow() if ok else None
            state["pending_confirmation"] = False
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
                self._add_timeline(db, conv.awb, conv.conversation_id, f"TMS_{action.upper()}_PENDING", f"Unconfirmed TMS write for {action}", payload)
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "outcome": conv.outcome, "analysis": analysis.model_dump()}

        # 5b. Rejected pending action -> clear pending_confirmation and ask what works instead
        if state.get("pending_confirmation") and not analysis.customer_confirmation and (
            analysis.intent in {"CUSTOMER_REFUSAL", "CUSTOMER_NOT_INTERESTED"}
            or user_message.lower().strip() in {"no", "nope", "nah", "nahi", "wrong", "change", "cancel", "नहीं", "இல்லை"}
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
                )
            elif prev_action == "address_update":
                reply = _reply(
                    analysis.language,
                    "No problem! Please share the corrected house/flat number, landmark, and pincode.",
                    "Koi baat nahi! Kripya sahi house/flat number, landmark aur pincode dubara bhejein.",
                )
            elif prev_action == "rto":
                reply = _reply(
                    analysis.language,
                    "Okay, I won't cancel the shipment. Would you like to schedule a re-delivery slot or update your address?",
                    "Theek hai, shipment cancel nahi kar rahe. Kya aap re-delivery slot ya naya address dena chahenge?",
                )
            else:
                reply = _reply(
                    analysis.language,
                    "No problem! Would you like to pick another delivery slot, update the address, or cancel the order?",
                    "Koi baat nahi! Kya aap koi dusra delivery slot, naya address, ya order cancel karna chahenge?",
                )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 6. Slot extraction (reattempt)
        if analysis.intent == "DELIVERY_SLOT_REQUEST":
            if allowed_actions is not None and "reattempt" not in allowed_actions:
                return _reject_disabled_action("reattempt")
            target_date: date | None = None
            if analysis.extracted_fields.date:
                try:
                    parsed_date = date.fromisoformat(analysis.extracted_fields.date)
                    if not is_valid_reattempt_date(parsed_date):
                        allowed = ", ".join(d.isoformat() for d in valid_reattempt_dates())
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
            if target_date is None:
                offset = analysis.extracted_fields.day_offset if analysis.extracted_fields.day_offset is not None else 1
                target_date = resolve_day_offset(offset)
            if not is_valid_reattempt_date(target_date):
                allowed = ", ".join(d.isoformat() for d in valid_reattempt_dates())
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
            slot = analysis.extracted_fields.slot or "morning"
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

        # 7. Address extraction
        if analysis.intent == "ADDRESS_CORRECTION":
            if allowed_actions is not None and "address_update" not in allowed_actions:
                return _reject_disabled_action("address_update")
            f = analysis.extracted_fields
            line1 = (f.address_line1 or "").strip()
            pincode = (f.pincode or "").strip()
            if not line1 or not (len(pincode) == 6 and pincode.isdigit()):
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
            city = f.city or (shipment.address.get("city", "") if shipment and shipment.address else "")
            if f.pincode and conv.tms_api_key:
                try:
                    pin_info = await tms.check_pincode(f.pincode)
                    if not pin_info.get("serviceable", True):
                        reply = _reply(
                            analysis.language,
                            f"Sorry, pincode {f.pincode} is not serviceable. Please share another serviceable pincode.",
                            f"Maaf kijiye, pincode {f.pincode} serviceable nahi hai. Kripya koi dusra pincode batayein.",
                        )
                        self._add_message(db, conv, "ai", reply, analysis.language)
                        db.commit()
                        return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}
                except Exception:
                    pass
            state["pending_confirmation"] = True
            state["pending_action"] = "address_update"
            state["pending_payload"] = {
                "line1": f.address_line1 or "",
                "landmark": f.landmark or "Near landmark",
                "city": city,
                "pincode": f.pincode or "",
            }
            conv.workflow_state = state
            conv.status = "waiting_customer"
            reply = _reply(
                analysis.language,
                f"Please confirm the updated address: {state['pending_payload']['line1']}, landmark {state['pending_payload']['landmark']}, pincode {state['pending_payload']['pincode']}.",
                f"Kripya naya address confirm karein: {state['pending_payload']['line1']}, {state['pending_payload']['landmark']}, pincode {state['pending_payload']['pincode']}.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # 8. Prepaid conversion
        if analysis.intent == "PREPAID_CONVERSION_REQUEST":
            if allowed_actions is not None and "prepaid" not in allowed_actions:
                return _reject_disabled_action("prepaid")
            state["pending_confirmation"] = True
            state["pending_action"] = "prepaid"
            state["pending_payload"] = {"mode": "prepaid"}
            conv.workflow_state = state
            conv.status = "waiting_customer"
            reply = _reply(
                analysis.language,
                "Great! Please confirm to switch your order to prepaid so we can send the payment link.",
                "Badhiya! Kripya confirm karein kya hum aapka order prepaid par switch kar dein? Payment link bhej denge.",
            )
            self._add_message(db, conv, "ai", reply, analysis.language)
            db.commit()
            return {"conversation_id": str(conv.conversation_id), "reply": reply, "status": conv.status, "analysis": analysis.model_dump()}

        # Default redirect / steer back to the delivery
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
