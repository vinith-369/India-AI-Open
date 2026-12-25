import json
import logging
import re
import time
from typing import Any

from app.core.config import settings
from app.core.pii import mask_pii
from app.schemas.ai import AIAnalysisResult, ExtractedFields

logger = logging.getLogger("ndr_rescue.ai")


class GeminiAPIExhaustedError(RuntimeError):
    """Raised when all configured Gemini API keys fail or hit quota/rate limits."""

# Rough Gemini 2.0 Flash INR cost estimate per 1K tokens (label as model cost only)
INR_PER_1K_TOKENS = 0.015


def detect_language(text: str) -> str:
    if any("\u0b80" <= ch <= "\u0bff" for ch in text):
        return "ta"
    if any("\u0900" <= ch <= "\u097f" for ch in text):
        return "hi"
    hinglish_markers = {
        "haan", "han", "nahi", "nahin", "parso", "kal", "aaj", "subah", "shaam",
        "dopahar", "theek", "thik", "sahi", "galat", "ghar", "paas", "mein", "main",
        "mera", "meri", "mere", "aap", "aapka", "hum", "mujhe", "kya", "kab", "kahan",
        "kaise", "kyu", "kyun", "hai", "hain", "ho", "hoga", "ko", "se", "pe", "par",
        "ke", "ki", "ka", "woh", "yeh", "abhi", "baad", "bhej", "bhejo", "karo", "kar",
        "karna", "chahiye", "paise", "paisa", "dena", "dunga", "milega", "batao", "mat",
        "raha", "rahi", "rahe", "aayega", "aaye", "bhai", "ji", "yaar", "koi", "kuch",
    }
    words = set(re.findall(r"[a-z]+", text.lower()))
    if len(words & hinglish_markers) >= 1:
        return "hinglish"
    return "en"


def _heuristic_analyze(message: str, workflow_state: dict[str, Any]) -> AIAnalysisResult:
    lower = message.lower().strip()
    lang = detect_language(message)
    fields = ExtractedFields()

    if lower in {"stop", "unsubscribe", "stop messaging"} or "opt out" in lower or "mat bhejo" in lower or "मैसेज बंद" in message or "बंद करो" in message or "நிறுத்து" in message:
        return AIAnalysisResult(intent="STOP", language=lang, confidence=0.99)

    if any(w in lower for w in ("idiot", "stupid", "scam", "fraud", "shut up", "useless", "bakwas", "chor", "pagal", "bekar", "faltu", "nonsense")) or any(
        w in message for w in ("पागल", "धोखा", "बकवास", "बेकार", "முட்டாள்", "மோசடி", "தொந்தரவு", "பயனற்ற", "தொல்லை")
    ):
        return AIAnalysisResult(intent="ABUSIVE_MESSAGE", language=lang, confidence=0.9)

    if any(w in lower for w in ("discount", "refund", "coupon", "free delivery", "10% off", "cashback", "off do", "kam karo")) or any(
        w in message for w in ("छूट", "रिफंड", "डिस्काउंट", "फ्री", "தள்ளுபடி", "பணம் திரும்ப", "இலவச")
    ):
        return AIAnalysisResult(intent="ASK_DISCOUNT", language=lang, confidence=0.95)

    if any(w in lower for w in ("never ordered", "didn't order", "did not order", "not my order", "galat order", "cancel it", "cancel karo", "return it", "don't want it", "order hi nahi kiya", "nahi chahiye", "wapas", "return kar", "mat bhejna")) or any(
        w in message for w in ("नहीं चाहिए", "वापस", "रद्द", "ऑर्डर नहीं किया", "வேண்டாம்", "ரத்து", "திரும்ப", "ஆர்டர் செய்யவில்லை")
    ):
        return AIAnalysisResult(intent="NOT_MY_ORDER", language=lang, extracted_fields=ExtractedFields(rto_reason="customer_cancelled"), confidence=0.9)

    if workflow_state.get("pending_confirmation") and any(
        w in lower for w in ("yes", "correct", "confirm", "haan", "sahi", "theek", "ok", "ஆம்", "சரி", "हाँ", "सही")
    ):
        wf = workflow_state.get("workflow", "")
        intent = {
            "ADDRESS_ISSUE": "ADDRESS_CONFIRMATION",
            "COD_NOT_READY": "PREPAID_CONVERSION_CONFIRMATION",
            "CUSTOMER_REFUSED": "CUSTOMER_REFUSAL",
        }.get(wf, "DELIVERY_SLOT_CONFIRMATION")
        return AIAnalysisResult(intent=intent, language=lang, customer_confirmation=True, confidence=0.95)

    if any(w in lower for w in ("prepaid", "online", "upi", "pay online", "card", "link", "bhej do link")) or any(
        w in message for w in ("ऑनलाइन", "भुगतान", "पेमेंट", "ஆன்லைன்", "கட்டணம்", "பணம்")
    ):
        fields.payment_mode = "prepaid"
        return AIAnalysisResult(intent="PREPAID_CONVERSION_REQUEST", language=lang, extracted_fields=fields, confidence=0.9)

    # Extract pincode / address
    pin_match = re.search(r"\b(\d{6})\b", message)
    if pin_match:
        fields.pincode = pin_match.group(1)
        fields.address_line1 = message.split(",")[0].strip()[:120]
        if "near " in lower:
            after = message[lower.find("near ") + 5 :]
            fields.landmark = after.split(",")[0].strip()[:80]
        elif "ke paas" in lower:
            before = message[: lower.find("ke paas")]
            fields.landmark = before.split(",")[-1].strip()[:80]
        return AIAnalysisResult(intent="ADDRESS_CORRECTION", language=lang, extracted_fields=fields, confidence=0.85)

    # Extract day_offset & slot
    if "parso" in lower or "day after" in lower:
        fields.day_offset = 2
    elif "kal" in lower or "tomorrow" in lower or "நாளை" in message:
        fields.day_offset = 1
    elif "aaj" in lower or "today" in lower or "இன்று" in message:
        fields.day_offset = 0

    if any(w in lower for w in ("morning", "subah", "காலை", "सुबह")):
        fields.slot = "morning"
    elif any(w in lower for w in ("afternoon", "dopahar", "மதியம்", "दोपहर")):
        fields.slot = "afternoon"
    elif any(w in lower for w in ("evening", "shaam", "மாலை", "शाम")):
        fields.slot = "evening"

    if fields.slot is not None or fields.day_offset is not None:
        return AIAnalysisResult(intent="DELIVERY_SLOT_REQUEST", language=lang, extracted_fields=fields, confidence=0.85)

    return AIAnalysisResult(intent="UNKNOWN", language=lang, confidence=0.4, needs_clarification=True)


class AIService:
    KEY_COOLDOWN_SECONDS = 60.0

    def __init__(self) -> None:
        self._key_index = 0
        self._cooldown_until: dict[int, float] = {}

    def _next_key(self) -> str | None:
        keys = settings.gemini_key_list
        if not keys:
            return None
        key = keys[self._key_index % len(keys)]
        self._key_index += 1
        return key

    async def analyze_message(
        self,
        message: str,
        workflow_state: dict[str, Any],
        brand: str,
        history: list[dict[str, str]] | None = None,
    ) -> tuple[AIAnalysisResult, int, float]:
        """Returns (AIAnalysisResult, total_tokens, cost_inr). Always masks PII before LLM."""
        safe_message = mask_pii(message)
        safe_history = [
            {"sender": h["sender"], "text": mask_pii(h["text"])}
            for h in (history or [])
        ]
        keys = settings.gemini_key_list
        if not keys:
            # Offline / eval mode when no Gemini keys are configured
            return _heuristic_analyze(safe_message, workflow_state), 0, 0.0

        from google import genai
        from google.genai import types

        prompt = (
            "You are an NLU parser for Dellivery COD NDR rescue. "
            "Use the conversation history and latest customer message to classify intent into JSON matching the schema. "
            "Never invent pincodes, addresses, or confirmations. "
            "Detect language as one of: en, hinglish, hi, ta.\n"
            f"Brand: {brand}\n"
            f"Workflow state: {json.dumps(workflow_state)}\n"
            f"Conversation history: {json.dumps(safe_history)}\n"
            f"Latest customer message: {safe_message}\n"
        )

        # Model waterfall: automatically fall over to backup Gemini models on 503 capacity spikes
        model_waterfall = list(
            dict.fromkeys(
                [
                    settings.gemini_model,
                    "gemini-2.5-flash-lite",
                    "gemini-2.0-flash",
                ]
            )
        )

        last_error: Exception | None = None
        num_keys = len(keys)
        now = time.monotonic()
        start_idx = self._key_index % num_keys
        for model_name in model_waterfall:
            for attempt in range(num_keys):
                idx = (start_idx + attempt) % num_keys
                if self._cooldown_until.get(idx, 0.0) > now:
                    continue
                api_key = keys[idx]
                try:
                    client = genai.Client(api_key=api_key)
                    response = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=AIAnalysisResult,
                            temperature=0.0,
                        ),
                    )
                    self._key_index = (idx + 1) % num_keys
                    self._cooldown_until.pop(idx, None)
                    parsed = AIAnalysisResult.model_validate_json(response.text or "{}")
                    usage = getattr(response, "usage_metadata", None)
                    total_tokens = int(getattr(usage, "total_token_count", 0) or 0)
                    cost_inr = round((total_tokens / 1000.0) * INR_PER_1K_TOKENS, 4)
                    logger.info(
                        "[AI] Gemini model=%s key #%d/%d succeeded (%d tokens, ₹%.4f)",
                        model_name, idx + 1, num_keys, total_tokens, cost_inr,
                    )
                    return parsed, total_tokens, cost_inr
                except Exception as exc:
                    last_error = exc
                    msg = str(exc)
                    if "503" in msg or "UNAVAILABLE" in msg:
                        # Capacity spike is per-model; keep the key active and move to the next model
                        logger.warning("[AI] Model %s overloaded (503), trying next model in waterfall", model_name)
                        break
                    elif "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                        self._cooldown_until[idx] = time.monotonic() + 30.0
                        logger.warning("[AI] Gemini key #%d/%d hit 429 (cooldown 30s)", idx + 1, num_keys)
                    else:
                        self._cooldown_until[idx] = time.monotonic() + 300.0
                        logger.warning("[AI] Gemini key #%d/%d failed on %s (cooldown 300s): %s", idx + 1, num_keys, model_name, exc)

        raise GeminiAPIExhaustedError(
            f"All Gemini models/keys failed ({', '.join(model_waterfall)}). Last error: {last_error}"
        )
