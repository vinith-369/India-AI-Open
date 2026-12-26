import json
import logging
import time
from typing import Any

from app.core.config import settings
from app.core.pii import mask_pii
from app.schemas.ai import AIAnalysisResult

logger = logging.getLogger("ndr_rescue.ai")

# Rough Gemini Flash INR cost estimate per 1K tokens (label as model cost only)
INR_PER_1K_TOKENS = 0.015


class GeminiAPIExhaustedError(RuntimeError):
    """Raised when all configured Gemini models and API keys fail or hit quota/rate limits."""


class AIService:
    def __init__(self) -> None:
        self._key_index = 0
        self._cooldown_until: dict[int, float] = {}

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
            raise GeminiAPIExhaustedError(
                "No GEMINI_API_KEYS configured. Set GEMINI_API_KEYS in your environment."
            )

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

        # Model waterfall: automatically fail over to backup Gemini models on 503 capacity spikes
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
                        logger.warning(
                            "[AI] Gemini key #%d/%d failed on %s (cooldown 300s): %s",
                            idx + 1, num_keys, model_name, exc,
                        )

        raise GeminiAPIExhaustedError(
            f"All Gemini models/keys failed ({', '.join(model_waterfall)}). Last error: {last_error}"
        )
