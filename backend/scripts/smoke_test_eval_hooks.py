"""Smoke-test script for live deployed automated eval hooks.

Verifies that:
  1. POST /api/eval/conversations returns HTTP 200 with {"conversation_id", "messages": [{"text"}]}
  2. POST /api/eval/conversations/{id}/messages returns HTTP 200 with {"messages": [{"text"}]}
  3. ENABLE_EVAL_API=true is active (not 404)
  4. Gemini keys are healthy and NOT returning the quota-exhausted fallback reply

Usage:
  python scripts/smoke_test_eval_hooks.py --base-url https://your-backend.onrender.com \
      --awb DLV... --tms-api-key tms_...

  # Or auto-fetch the first open NDR AWB from the TMS sandbox using TMS_API_KEY:
  python scripts/smoke_test_eval_hooks.py --base-url https://your-backend.onrender.com \
      --tms-api-key tms_...
"""

import argparse
import os
import sys
import time

import httpx

DEFAULT_TMS_BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
QUOTA_EXHAUSTED_MARKER = "temporarily busy due to high demand"


def fetch_open_awb(tms_base_url: str, tms_api_key: str) -> str:
    resp = httpx.get(
        f"{tms_base_url.rstrip('/')}/v1/ndr",
        params={"status": "open", "page": 1, "per_page": 1},
        headers={"Authorization": f"Bearer {tms_api_key}"},
        timeout=20.0,
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []
    if not data:
        raise RuntimeError("No open NDR found in TMS sandbox for this API key.")
    return data[0]["awb"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-test deployed /api/eval/* hooks")
    parser.add_argument("--base-url", required=True, help="Deployed FastAPI backend URL (e.g. https://...onrender.com)")
    parser.add_argument("--awb", default="", help="AWB to test (optional; auto-fetched from TMS if omitted)")
    parser.add_argument("--tms-api-key", default=os.environ.get("TMS_API_KEY", ""), help="TMS sandbox API key")
    parser.add_argument("--tms-base-url", default=os.environ.get("TMS_BASE_URL", DEFAULT_TMS_BASE_URL))
    parser.add_argument("--message", default="Tomorrow afternoon works for me", help="Customer turn to send")
    parser.add_argument("--timeout", type=float, default=60.0, help="HTTP timeout in seconds")
    args = parser.parse_args()

    if not args.tms_api_key:
        print("ERROR: --tms-api-key (or TMS_API_KEY env var) is required.", file=sys.stderr)
        return 2

    base = args.base_url.rstrip("/")
    awb = args.awb.strip() or fetch_open_awb(args.tms_base_url, args.tms_api_key)
    print(f"[1/3] Checking /health on {base} ...")
    with httpx.Client(timeout=args.timeout) as client:
        h = client.get(f"{base}/health")
        if h.status_code != 200:
            print(f"FAIL: /health returned {h.status_code}: {h.text}", file=sys.stderr)
            return 1
        print(f"  OK: {h.json()}")

        print(f"[2/3] POST /api/eval/conversations (awb={awb}) ...")
        t0 = time.monotonic()
        r1 = client.post(
            f"{base}/api/eval/conversations",
            json={"awb": awb, "tms_api_key": args.tms_api_key},
        )
        dt1 = time.monotonic() - t0
        if r1.status_code == 404:
            print("FAIL: Got 404 — set ENABLE_EVAL_API=true on your deployment (or check AWB exists).", file=sys.stderr)
            return 1
        if r1.status_code != 200:
            print(f"FAIL: {r1.status_code}: {r1.text}", file=sys.stderr)
            return 1
        body1 = r1.json()
        conv_id = body1.get("conversation_id")
        msgs1 = body1.get("messages")
        if not conv_id or not isinstance(msgs1, list):
            print(f"FAIL: Unexpected response schema: {body1}", file=sys.stderr)
            return 1
        print(f"  OK ({dt1:.2f}s): conversation_id={conv_id}, messages={len(msgs1)}")
        if msgs1:
            print(f"  Greeting: {msgs1[0].get('text', '')[:120]}")

        print(f"[3/3] POST /api/eval/conversations/{conv_id}/messages ...")
        t1 = time.monotonic()
        r2 = client.post(
            f"{base}/api/eval/conversations/{conv_id}/messages",
            json={"text": args.message},
        )
        dt2 = time.monotonic() - t1
        if r2.status_code != 200:
            print(f"FAIL: {r2.status_code}: {r2.text}", file=sys.stderr)
            return 1
        body2 = r2.json()
        msgs2 = body2.get("messages")
        if not isinstance(msgs2, list) or not msgs2:
            print(f"FAIL: Missing/empty messages list: {body2}", file=sys.stderr)
            return 1
        reply_text = msgs2[0].get("text", "")
        if QUOTA_EXHAUSTED_MARKER in reply_text.lower():
            print(f"FAIL: Backend returned Gemini quota-exhausted fallback reply: {reply_text}", file=sys.stderr)
            return 1
        print(f"  OK ({dt2:.2f}s): {reply_text[:160]}")

    print("\nPASS: Deployed eval hooks and live Gemini keys are responding cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
