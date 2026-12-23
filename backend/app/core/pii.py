import re

_PHONE_RE = re.compile(r"(?:\+?91[\s\-]?)?[6-9]\d{9}")
_EMAIL_RE = re.compile(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+")


def mask_pii(text: str) -> str:
    """Redact phone numbers and emails before sending text to third-party LLMs or logs."""
    if not text:
        return text
    masked = _PHONE_RE.sub("[PHONE_REDACTED]", text)
    masked = _EMAIL_RE.sub("[EMAIL_REDACTED]", masked)
    return masked
