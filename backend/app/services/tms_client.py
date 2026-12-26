import asyncio
import hashlib
import json
import random
import time
from typing import Any

import httpx

from app.core.config import settings


def compute_payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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


def get_rate_limiter(api_key: str, max_calls: int = 28, period_seconds: float = 60.0) -> AsyncRateLimiter:
    """Return a shared per-API-key limiter so concurrent TMSClient instances stay under 30 req/min."""
    key = api_key or "__default__"
    limiter = _LIMITERS_BY_KEY.get(key)
    if limiter is None:
        limiter = AsyncRateLimiter(max_calls=max_calls, period_seconds=period_seconds)
        _LIMITERS_BY_KEY[key] = limiter
    return limiter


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
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None
        async with httpx.AsyncClient(timeout=20.0) as client:
            for attempt in range(max_retries):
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
                        retry_after = float(resp.headers.get("Retry-After", 2.0))
                        await asyncio.sleep(min(retry_after, 15.0))
                        continue
                    if 500 <= resp.status_code < 600:
                        await asyncio.sleep((0.5 * (2**attempt)) + random.uniform(0, 0.3))
                        last_exc = RuntimeError(f"TMS {resp.status_code}: {resp.text[:200]}")
                        continue
                    resp.raise_for_status()
                    return resp.json() if resp.content else {}
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_exc = exc
                    await asyncio.sleep((0.5 * (2**attempt)) + random.uniform(0, 0.3))
        raise RuntimeError(f"TMS request failed after {max_retries} retries: {last_exc}")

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
