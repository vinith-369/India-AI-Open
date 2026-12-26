import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Shipment(Base):
    __tablename__ = "shipments"

    awb: Mapped[str] = mapped_column(String(64), primary_key=True, index=True)
    brand: Mapped[str] = mapped_column(String(128), index=True)
    payment_mode: Mapped[str] = mapped_column(String(32), default="COD")
    cod_amount: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    customer_name: Mapped[str] = mapped_column(String(255), default="")
    customer_phone: Mapped[str] = mapped_column(String(32), default="")
    preferred_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    address: Mapped[dict] = mapped_column(JSON, default=dict)
    items: Mapped[list] = mapped_column(JSON, default=list)
    shipment_status: Mapped[str] = mapped_column(String(64), default="NDR")
    next_attempt: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False)
    tms_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    ndr_events: Mapped[list["NDREvent"]] = relationship(back_populates="shipment")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="shipment")


class NDREvent(Base):
    __tablename__ = "ndr_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    awb: Mapped[str] = mapped_column(ForeignKey("shipments.awb"), index=True)
    tms_ndr_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    courier_remark: Mapped[str] = mapped_column(Text, default="")
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="open", index=True)
    event_fingerprint: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    raw_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    shipment: Mapped[Shipment] = relationship(back_populates="ndr_events")


class Conversation(Base):
    __tablename__ = "conversations"

    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    awb: Mapped[str] = mapped_column(ForeignKey("shipments.awb"), index=True)
    tms_api_key: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="open", index=True)
    outcome: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    language: Mapped[str] = mapped_column(String(16), default="en")
    workflow_state: Mapped[dict] = mapped_column(JSON, default=dict)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    token_cost_inr: Mapped[float] = mapped_column(Numeric(10, 4), default=0)
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    shipment: Mapped[Shipment] = relationship(back_populates="conversations")
    messages: Mapped[list["Message"]] = relationship(back_populates="conversation", order_by="Message.created_at")


class Message(Base):
    __tablename__ = "messages"

    message_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.conversation_id"), index=True)
    sender: Mapped[str] = mapped_column(String(32))  # customer/ai/ops/system
    message_text: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(16), default="en")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class ShipmentTimeline(Base):
    __tablename__ = "shipment_timeline"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    awb: Mapped[str] = mapped_column(ForeignKey("shipments.awb"), index=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=True)
    event_type: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text)
    event_metadata: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class TMSOperation(Base):
    __tablename__ = "tms_operations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    awb: Mapped[str] = mapped_column(ForeignKey("shipments.awb"), index=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=True)
    action: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    payload_hash: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BrandConfig(Base):
    __tablename__ = "brand_configs"

    brand: Mapped[str] = mapped_column(String(128), primary_key=True)
    greeting: Mapped[str] = mapped_column(Text, default="Hi {customer_name}, we tried delivering your {brand} order ({awb}). Please share a preferred slot, corrected address, or pay online.")
    supported_languages: Mapped[list] = mapped_column(JSON, default=lambda: ["en", "hinglish", "hi", "ta"])
    reminder_minutes: Mapped[int] = mapped_column(Integer, default=180)
    configuration: Mapped[dict] = mapped_column(JSON, default=lambda: {"tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto", "opt_out"]})
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ReminderJob(Base):
    __tablename__ = "reminder_jobs"
    __table_args__ = (
        UniqueConstraint("conversation_id", "reminder_type", name="uq_reminder_conversation_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.conversation_id"), index=True)
    reminder_type: Mapped[str] = mapped_column(String(32), default="no_reply_30m")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


Index("ix_conversations_awb_status", Conversation.awb, Conversation.status)
Index("ix_conversations_updated_at", Conversation.updated_at)
Index("ix_conversations_status_ai_updated", Conversation.status, Conversation.ai_enabled, Conversation.updated_at)
Index("ix_conversations_outcome", Conversation.outcome)
Index("ix_messages_conv_created", Message.conversation_id, Message.created_at)
Index("ix_timeline_awb_occurred", ShipmentTimeline.awb, ShipmentTimeline.occurred_at)
Index("ix_tms_ops_status_updated", TMSOperation.status, TMSOperation.updated_at)
Index("ix_shipments_synced_at", Shipment.synced_at)
