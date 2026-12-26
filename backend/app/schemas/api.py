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


class BrandRescueStatOut(BaseModel):
    brand: str
    total: int
    rescued: int
    rescue_rate: float
    active: bool = True


class DashboardInsightsOut(BaseModel):
    window: str = "all"
    ai_only_resolution_rate: float = 0.0
    resolution_rate: float = 0.0
    customer_response_rate: float = 0.0
    no_response_rate: float = 0.0
    replied_count: int = 0
    rescue_rate_of_replied: float = 0.0
    rto_cost_avoided_inr: float = 0.0
    avg_customer_turns_to_resolve: float = 0.0
    rto_rate: float = 0.0
    tms_write_success_rate: float = 0.0
    tms_unconfirmed_writes: int = 0
    avg_tokens_per_conversation: float = 0.0
    ai_retry_queue_depth: int = 0
    reminded_count: int = 0
    replied_after_reminder: int = 0
    reminder_lift_rate: float = 0.0
    escalation_breakdown: dict[str, int] = Field(default_factory=dict)
    rescue_by_brand: list[BrandRescueStatOut] = Field(default_factory=list)
    outcome_breakdown: dict[str, int] = Field(default_factory=dict)
    language_mix: dict[str, int] = Field(default_factory=dict)


class DashboardMetricsOut(BaseModel):
    total_ndrs: int
    contacted: int
    resolved: int
    rescued: int
    rescue_rate: float
    pending_human_review: int
    opted_out: int
    avg_time_to_resolve_minutes: float
    median_time_to_resolve_minutes: float = 0.0
    cost_per_rescue_inr: float
    human_takeover_rate: float
    cod_value_rescued_inr: float
    rescue_rate_by_reason: dict[str, float]
    insights: DashboardInsightsOut = Field(default_factory=DashboardInsightsOut)


class BrandConfigOut(BaseModel):
    brand: str
    greeting: str
    supported_languages: list[str]
    reminder_minutes: int
    configuration: dict[str, Any]
    active: bool

    model_config = {"from_attributes": True}


class BrandConfigUpdate(BaseModel):
    greeting: str | None = None
    supported_languages: list[str] | None = None
    reminder_minutes: int | None = Field(default=None, ge=5, le=1440)
    configuration: dict[str, Any] | None = None
    active: bool | None = None
