from typing import Literal

from pydantic import BaseModel, Field

IntentType = Literal[
    "DELIVERY_SLOT_REQUEST",
    "DELIVERY_SLOT_CONFIRMATION",
    "ADDRESS_CORRECTION",
    "ADDRESS_CONFIRMATION",
    "PREPAID_CONVERSION_REQUEST",
    "PREPAID_CONVERSION_CONFIRMATION",
    "CUSTOMER_WANTS_DELIVERY",
    "CUSTOMER_REFUSAL",
    "CUSTOMER_NOT_INTERESTED",
    "STOP",
    "NOT_MY_ORDER",
    "ASK_ORDER_STATUS",
    "ASK_REFUND",
    "ASK_DISCOUNT",
    "GENERAL_QUESTION",
    "ABUSIVE_MESSAGE",
    "UNKNOWN",
]

LanguageType = Literal["en", "hinglish", "hi", "ta"]
SlotType = Literal["morning", "afternoon", "evening"]


class ExtractedFields(BaseModel):
    date: str | None = Field(default=None, description="YYYY-MM-DD in IST if provided")
    day_offset: int | None = Field(default=None, description="0=today, 1=tomorrow, 2=day after, 3=+3 days")
    slot: SlotType | None = None
    address_line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None
    payment_mode: Literal["prepaid"] | None = None
    rto_reason: str | None = None


class AIAnalysisResult(BaseModel):
    intent: IntentType = "UNKNOWN"
    language: LanguageType = "en"
    extracted_fields: ExtractedFields = Field(default_factory=ExtractedFields)
    customer_confirmation: bool = False
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    needs_clarification: bool = False
    clarification_reason: str | None = None
