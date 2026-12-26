import asyncio
import hashlib
import json
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.core.config import settings
from app.core.pii import mask_pii_for_logs


def compute_payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_retry_after(header_value: str | None, default: float = 2.0, cap: float = 15.0) -> float:
    """Safely parse Retry-After header supporting both seconds and HTTP-date formats."""
    if not header_value:
        return default
    raw = header_value.strip()
    try:
        return max(0.5, min(float(raw), cap))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.5, min(delta, cap))
    except (TypeError, ValueError):
        return default


def shipment_matches_write(ship: dict[str, Any], action: str, payload: dict[str, Any] | None = None) -> bool:
    """Payload-aware check whether a mutating TMS write has already landed on the shipment.

    Prevents false reconciliation against an earlier attempt on the same shipment.
    """
    payload = payload or {}
    timeline = ship.get("timeline") or []

    if action == "opt_out":
        return bool(ship.get("opted_out"))

    if action == "prepaid":
        return str(ship.get("payment_mode", "")).lower() == "prepaid"

    if action == "rto":
        return "rto" in str(ship.get("status", "")).lower()

    if action == "reattempt":
        next_att = ship.get("next_attempt")
        target_date = str(payload.get("date") or "").strip()
        target_slot = str(payload.get("slot") or "").strip().lower()
        if isinstance(next_att, dict):
            actual_date = str(next_att.get("date") or "").strip()
            actual_slot = str(next_att.get("slot") or "").strip().lower()
            if target_date and actual_date:
                date_ok = actual_date == target_date
                slot_ok = (not target_slot) or (not actual_slot) or (actual_slot == target_slot)
                return date_ok and slot_ok
            if not target_date:
                return True
        # Fall back to timeline only when payload matches the event text/details
        for ev in timeline:
            ev_name = str(ev.get("event", "")).lower()
            if "reattempt" in ev_name or "reschedul" in ev_name:
                if not target_date:
                    return True
                blob = json.dumps(ev, default=str).lower()
                if target_date.lower() in blob and (not target_slot or target_slot in blob):
                    return True
        return False

    if action == "address_update":
        addr = ship.get("address") or {}
        target_pin = str(payload.get("pincode") or "").strip()
        target_line1 = str(payload.get("line1") or "").strip().lower()
        actual_pin = str(addr.get("pincode") or "").strip()
        actual_line1 = str(addr.get("line1") or "").strip().lower()
        if target_pin and actual_pin == target_pin:
            if not target_line1 or (actual_line1 and target_line1 in actual_line1) or (actual_line1 and actual_line1 in target_line1):
                return True
        for ev in timeline:
            ev_name = str(ev.get("event", "")).lower()
            if "address" in ev_name:
                if not target_pin:
                    return True
                if target_pin in json.dumps(ev, default=str):
                    return True
        return False

    return False


class AsyncRateLimiter:
    """Simple sliding-window limiter keeping requests under 30/min per key."""

    def __init__(self, max_calls: int = 28, period_seconds: float = 60.0) -> None:
        self.max_calls = max_calls
        self.period_seconds = period_seconds
        self._timestamps: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                cutoff = now - self.period_seconds
                self._timestamps = [t for t in self._timestamps if t > cutoff]
                if len(self._timestamps) < self.max_calls:
                    self._timestamps.append(now)
                    return
                sleep_for = max(0.05, self._timestamps[0] + self.period_seconds - now)
            await asyncio.sleep(sleep_for)


_LIMITERS_BY_KEY: dict[str, AsyncRateLimiter] = {}
_SHARED_CLIENTS: dict[int, httpx.AsyncClient] = {}


def get_rate_limiter(api_key: str, max_calls: int = 28, period_seconds: float = 60.0) -> AsyncRateLimiter:
    """Return a shared per-API-key limiter so concurrent TMSClient instances stay under 30 req/min."""
    key = api_key or "__default__"
    limiter = _LIMITERS_BY_KEY.get(key)
    if limiter is None:
        limiter = AsyncRateLimiter(max_calls=max_calls, period_seconds=period_seconds)
        _LIMITERS_BY_KEY[key] = limiter
    return limiter


def _get_shared_http_client() -> httpx.AsyncClient:
    """Reuse one pooled httpx.AsyncClient per running event loop for TLS/TCP keep-alive."""
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    client = _SHARED_CLIENTS.get(loop_id)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=20.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        _SHARED_CLIENTS[loop_id] = client
    return client


async def close_shared_http_clients() -> None:
    for loop_id, client in list(_SHARED_CLIENTS.items()):
        if not client.is_closed:
            await client.aclose()
        _SHARED_CLIENTS.pop(loop_id, None)


class TMSClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        self.base_url = (base_url or settings.tms_base_url).rstrip("/")
        self.api_key = api_key or settings.tms_api_key
        self._limiter = get_rate_limiter(self.api_key, max_calls=28, period_seconds=60.0)

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_retries: int = 4,
        max_rate_limit_retries: int = 3,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None
        client = _get_shared_http_client()
        attempts = 0
        rate_limit_hits = 0

        while attempts < max_retries:
            await self._limiter.acquire()
            try:
                resp = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=self._headers(idempotency_key),
                )
                if resp.status_code == 429:
                    rate_limit_hits += 1
                    last_exc = RuntimeError("TMS 429: rate limited")
                    if rate_limit_hits > max_rate_limit_retries:
                        break
                    await asyncio.sleep(parse_retry_after(resp.headers.get("Retry-After")))
                    continue
                if 500 <= resp.status_code < 600:
                    attempts += 1
                    last_exc = RuntimeError(f"TMS {resp.status_code}: {mask_pii_for_logs(resp.text[:200])}")
                    if attempts < max_retries:
                        await asyncio.sleep((0.5 * (2 ** (attempts - 1))) + random.uniform(0, 0.3))
                    continue
                resp.raise_for_status()
                return resp.json() if resp.content else {}
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                attempts += 1
                last_exc = exc
                if attempts < max_retries:
                    await asyncio.sleep((0.5 * (2 ** (attempts - 1))) + random.uniform(0, 0.3))
        raise RuntimeError(f"TMS request failed after {attempts} attempts ({rate_limit_hits} rate limits): {last_exc}")

    async def list_ndr(self, status: str = "open", page: int = 1, per_page: int = 50) -> dict[str, Any]:
        return await self._request("GET", "/v1/ndr", params={"status": status, "page": page, "per_page": per_page})

    async def get_ndr_by_awb(self, awb: str) -> dict[str, Any]:
        return await self._request("GET", "/v1/ndr", params={"awb": awb})

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/shipments/{awb}")

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/pincodes/{pincode}")

    async def reattempt(
        self, awb: str, date_str: str, slot: str, note: str, idempotency_key: str
    ) -> dict[str, Any]:
        payload = {"date": date_str, "slot": slot, "note": note}
        return await self._request(
            "POST", f"/v1/shipments/{awb}/reattempt", json_body=payload, idempotency_key=idempotency_key
        )

    async def update_address(
        self, awb: str, line1: str, landmark: str, city: str, pincode: str, idempotency_key: str
    ) -> dict[str, Any]:
        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return await self._request(
            "POST", f"/v1/shipments/{awb}/address", json_body=payload, idempotency_key=idempotency_key
        )

    async def switch_to_prepaid(self, awb: str, idempotency_key: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/payment-mode",
            json_body={"mode": "prepaid"},
            idempotency_key=idempotency_key,
        )

    async def mark_rto(self, awb: str, reason: str, idempotency_key: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/v1/shipments/{awb}/rto", json_body={"reason": reason}, idempotency_key=idempotency_key
        )

    async def opt_out(self, awb: str, idempotency_key: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/v1/shipments/{awb}/opt-out", json_body={}, idempotency_key=idempotency_key
        )

    async def register_webhook(self, url: str) -> dict[str, Any]:
        return await self._request("POST", "/v1/webhooks", json_body={"url": url})
