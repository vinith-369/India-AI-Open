import asyncio
import json
import logging
import time
from typing import Any

from app.core.config import settings
from app.core.pii import (
    mask_pii,
    mask_pii_for_logs,
    redact_address_confirmation_text,
    sanitize_workflow_state_for_llm,
)
from app.schemas.ai import AIAnalysisResult

logger = logging.getLogger("ndr_rescue.ai")

# Rough Gemini Flash INR cost estimate per 1K tokens (label as model cost only)
INR_PER_1K_TOKENS = 0.015


class GeminiAPIExhaustedError(RuntimeError):
    """Raised when all configured Gemini models and API keys fail or hit quota/rate limits."""


class AIService:
    def __init__(self) -> None:
        self._key_index = 0
        # Per-(key_index, model_name) cooldown so one bad/unavailable model never poisons a healthy key
        self._cooldown_until: dict[tuple[int, str], float] = {}
        # Global key cooldown ONLY for auth/permission failures (e.g. 403 leaked/invalid key)
        self._key_cooldown_until: dict[int, float] = {}

    async def analyze_message(
        self,
        message: str,
        workflow_state: dict[str, Any],
        brand: str,
        history: list[dict[str, str]] | None = None,
        tone: str | None = None,
    ) -> tuple[AIAnalysisResult, int, float]:
        """Returns (AIAnalysisResult, total_tokens, cost_inr). Always masks PII before LLM."""
        safe_message = mask_pii(message)
        # Never re-send previously captured addresses in history or workflow_state to third-party LLMs
        safe_history = [
            {
                "sender": h["sender"],
                "text": redact_address_confirmation_text(mask_pii(h["text"])),
            }
            for h in (history or [])
        ]
        safe_state = sanitize_workflow_state_for_llm(workflow_state)

        keys = settings.gemini_key_list
        if not keys:
            raise GeminiAPIExhaustedError(
                "No GEMINI_API_KEYS configured. Set GEMINI_API_KEYS in your environment."
            )

        from google import genai
        from google.genai import types

        prompt = (
            "You are an NLU parser for Dellivery COD NDR rescue. "
            "Use the conversation history and latest customer message to classify intent into JSON matching the schema. "
            "Never invent pincodes, addresses, landmarks, slots, or confirmations. "
            "If the customer does NOT state a slot (morning/afternoon/evening), leave slot as null. "
            "If the customer does NOT state a landmark, leave landmark as null. "
            "Detect language as one of: en, hinglish, hi, ta (use hi for Devanagari script, ta for Tamil script, hinglish for Romanized Hindi). "
            "Classify explicit cancellation/return requests like 'I don't want it anymore, return it', 'Nahi chahiye ab, wapas le jao', "
            "'अब नहीं चाहिए, वापस ले जाइए' as CUSTOMER_REFUSAL or NOT_MY_ORDER. "
            "If the customer combines an affirmation with a delivery day or slot (e.g. 'Yes I want it. tomorrow afternoon works', "
            "'haan chahiye, kal subah bhej do', 'ஆம் வேண்டும், நாளை மதியம்'), classify intent as DELIVERY_SLOT_REQUEST and extract day_offset/date and slot (do NOT classify as UNKNOWN or GENERAL_QUESTION). "
            "Classify hostile/insulting frustration (e.g. 'You guys are useless, stop bothering me', 'तुम लोग बेकार हो, परेशान मत करो।') as ABUSIVE_MESSAGE, NOT STOP. "
            "Reserve STOP strictly for explicit messaging opt-out requests (e.g. 'STOP', 'unsubscribe', 'don't message me again', 'message mat karo'). "
            "Set customer_confirmation=true ONLY for clear affirmative confirmations (yes/haan/हाँ/ஆம்/correct/sahi hai); "
            "set false for rejections (no/nahi/नहीं/இல்லை/wrong/change) or questions.\n"
            f"Brand: {brand} (tone: {tone or 'friendly'})\n"
            f"Workflow state: {json.dumps(safe_state)}\n"
            f"Conversation history: {json.dumps(safe_history, ensure_ascii=False)}\n"
            f"Latest customer message: {safe_message}\n"
        )

        # Model waterfall (v1beta required for JSON mode on newer/lite models)
        model_waterfall = list(
            dict.fromkeys(
                [
                    settings.gemini_model,
                    "gemini-2.5-flash-lite",
                    "gemini-3-flash-preview",
                    "gemini-3.5-flash-lite",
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
                if self._key_cooldown_until.get(idx, 0.0) > now:
                    continue
                pair = (idx, model_name)
                if self._cooldown_until.get(pair, 0.0) > now:
                    continue
                api_key = keys[idx]
                try:
                    def _call_gemini(key: str = api_key, model: str = model_name):
                        client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
                        return client.models.generate_content(
                            model=model,
                            contents=prompt,
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                response_schema=AIAnalysisResult,
                                temperature=0.0,
                            ),
                        )

                    response = await asyncio.to_thread(_call_gemini)
                    self._key_index = (idx + 1) % num_keys
                    self._cooldown_until.pop(pair, None)
                    self._key_cooldown_until.pop(idx, None)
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
                    msg = mask_pii_for_logs(str(exc))
                    if "503" in msg or "UNAVAILABLE" in msg:
                        self._cooldown_until[pair] = time.monotonic() + 10.0
                        logger.warning("[AI] Model %s overloaded (503), trying next model in waterfall", model_name)
                        break
                    elif "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                        self._cooldown_until[pair] = time.monotonic() + 30.0
                        logger.warning("[AI] Gemini key #%d/%d on %s hit 429 (cooldown 30s)", idx + 1, num_keys, model_name)
                    elif "403" in msg or "PERMISSION_DENIED" in msg or "API_KEY_INVALID" in msg:
                        self._key_cooldown_until[idx] = time.monotonic() + 300.0
                        logger.warning("[AI] Gemini key #%d/%d auth error (key cooldown 300s): %s", idx + 1, num_keys, msg[:200])
                    elif "404" in msg or "NOT_FOUND" in msg:
                        self._cooldown_until[pair] = time.monotonic() + 3600.0
                        logger.warning("[AI] Model %s not available on key #%d/%d (pair cooldown 3600s)", model_name, idx + 1, num_keys)
                    else:
                        self._cooldown_until[pair] = time.monotonic() + 120.0
                        logger.warning(
                            "[AI] Gemini key #%d/%d failed on %s (pair cooldown 120s): %s",
                            idx + 1, num_keys, model_name, msg[:200],
                        )

        raise GeminiAPIExhaustedError(
            f"All Gemini models/keys failed ({', '.join(model_waterfall)}). Last error: {mask_pii_for_logs(str(last_error))[:200]}"
        )
