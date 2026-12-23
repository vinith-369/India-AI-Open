from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class SendMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class OpsReplyRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class EvalCreateConversationRequest(BaseModel):
    awb: str | None = None
    brand: str = "Wakefit"
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: str | None = None
    customer_name: str = "Customer"
    city: str = "Mumbai"
    pincode: str = "400013"
    address_line1: str = "108, Civil Lines"
    cod_amount: float = 599
    tms_api_key: str | None = None


class MessageOut(BaseModel):
    message_id: UUID
    sender: str
    message_text: str
    language: str
    created_at: datetime

    model_config = {"from_attributes": True}


class ConversationOut(BaseModel):
    conversation_id: UUID
    awb: str
    status: str
    outcome: str | None
    ai_enabled: bool
    language: str
    workflow_state: dict[str, Any]
    total_tokens: int
    token_cost_inr: float
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    messages: list[MessageOut] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class ShipmentOut(BaseModel):
    awb: str
    brand: str
    payment_mode: str
    cod_amount: float
    customer_name: str
    preferred_language: str | None
    address: dict[str, Any]
    items: list[dict[str, Any]]
    shipment_status: str
    next_attempt: dict[str, Any] | None
    opted_out: bool
    synced_at: datetime

    model_config = {"from_attributes": True}


class TimelineOut(BaseModel):
    id: UUID
    awb: str
    conversation_id: UUID | None
    event_type: str
    description: str
    event_metadata: dict[str, Any]
    occurred_at: datetime

    model_config = {"from_attributes": True}


class DashboardMetricsOut(BaseModel):
    total_ndrs: int
    contacted: int
    resolved: int
    rescued: int
    rescue_rate: float
    pending_human_review: int
    opted_out: int
    avg_time_to_resolve_minutes: float
    cost_per_rescue_inr: float
    human_takeover_rate: float
    cod_value_rescued_inr: float
    rescue_rate_by_reason: dict[str, float]
