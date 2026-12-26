import re
from typing import Any

# Matches Indian mobile numbers with optional +91/0 prefix and spaces/hyphens/dots/parens
# Examples: 9876543210, +91 98765 43210, +91-98765-43210, 09876543210, 98765 43210, (+91) 9876543210
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\(\s*\+?91\s*\)|\+?91|0)?[\s\-\.]?[6-9](?:[\s\-\.]?\d){9}(?!\d)"
)
_EMAIL_RE = re.compile(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+")
_TMS_KEY_RE = re.compile(r"\btms_[A-Za-z0-9_\-]{6,}\b")
_API_KEY_RE = re.compile(r"\bAIza[A-Za-z0-9_\-]{20,}\b")
_PINCODE_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")

_ADDRESS_SENSITIVE_KEYS = frozenset({"line1", "address_line1", "landmark", "city", "pincode", "address"})


def mask_pii(text: str) -> str:
    """Redact phone numbers (all formats), emails, and secrets before sending text to LLMs or logs."""
    if not text:
        return text
    masked = _TMS_KEY_RE.sub("[TMS_KEY_REDACTED]", text)
    masked = _API_KEY_RE.sub("[API_KEY_REDACTED]", masked)
    masked = _EMAIL_RE.sub("[EMAIL_REDACTED]", masked)
    masked = _PHONE_RE.sub("[PHONE_REDACTED]", masked)
    return masked


def mask_pii_for_logs(text: str) -> str:
    """Aggressive redaction for application logs/errors: masks phones, emails, secrets, and pincodes."""
    if not text:
        return text
    masked = mask_pii(text)
    masked = _PINCODE_RE.sub("[PIN_REDACTED]", masked)
    return masked


def redact_address_confirmation_text(text: str) -> str:
    """Mask confirmed address details in prior assistant turns so stored addresses aren't re-sent to LLMs."""
    if not text:
        return text
    markers = (
        "Please confirm the updated address:",
        "Kripya naya address confirm karein:",
        "कृपया नए पते की पुष्टि करें:",
        "புதிய முகவரியை உறுதிப்படுத்தவும்:",
    )
    for marker in markers:
        if marker in text:
            return f"{marker} [ADDRESS_REDACTED]"
    return text


def sanitize_workflow_state_for_llm(workflow_state: dict[str, Any] | None) -> dict[str, Any]:
    """Return a minimal, PII-free workflow state snapshot safe to send to third-party LLMs.

    Never sends stored street addresses, landmarks, pincodes, or full pending_payload objects.
    """
    state = workflow_state or {}
    pending_payload = state.get("pending_payload") or {}
    partial_address = state.get("partial_address") or {}
    safe: dict[str, Any] = {
        "workflow": state.get("workflow"),
        "current_step": state.get("current_step"),
        "pending_confirmation": bool(state.get("pending_confirmation")),
        "pending_action": state.get("pending_action"),
        "off_topic_count": int(state.get("off_topic_count") or 0),
    }
    if state.get("partial_date"):
        safe["partial_date"] = state["partial_date"]
    if state.get("partial_slot"):
        safe["partial_slot"] = state["partial_slot"]
    if partial_address:
        safe["partial_address_fields_present"] = {
            k: bool(partial_address.get(k)) for k in ("line1", "landmark", "city", "pincode")
        }
    if pending_payload:
        safe["pending_payload_fields_present"] = {
            k: ("[REDACTED]" if k in _ADDRESS_SENSITIVE_KEYS else v)
            for k, v in pending_payload.items()
        }
    return safe
