"""Real concurrent load & performance benchmark against live Supabase AWBs + real Gemini pipeline."""

import asyncio
import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))

from app.core.database import SessionLocal
from app.models.models import Conversation, Shipment
from app.services.workflow import WorkflowOrchestrator

REPORT_OUT = ROOT / "tests" / "live_concurrency_report.json"

REASON_REPLIES = {
    "CUSTOMER_NOT_REACHABLE": [
        ("tomorrow morning works", "yes"),
        ("kal subah bhej do", "haan"),
    ],
    "FUTURE_DELIVERY_REQUESTED": [
        ("tomorrow evening please", "yes confirm"),
    ],
    "ADDRESS_ISSUE": [
        ("Flat 302, Shanti Apartments, near SBI ATM, pincode 560038", "yes correct"),
    ],
    "COD_NOT_READY": [
        ("can I pay online?", "yes"),
    ],
    "CUSTOMER_REFUSED": [
        ("give me 10% discount",),
    ],
}


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


async def run_one_conversation(conv_id, awb: str, reason: str, orch: WorkflowOrchestrator) -> dict:
    db = SessionLocal()
    latencies: list[float] = []
    errors: list[str] = []
    tokens = 0
    cost_inr = 0.0
    turns_ok = 0
    try:
        conv = db.get(Conversation, conv_id)
        if not conv or not conv.ai_enabled or conv.status in {"closed", "opted_out", "resolved"}:
            return {"awb": awb, "skipped": True, "latencies": [], "errors": [], "turns_ok": 0, "tokens": 0, "cost_inr": 0.0}
        reply_set = REASON_REPLIES.get(reason, [("tomorrow morning", "yes")])[0]
        for msg in reply_set:
            t0 = time.perf_counter()
            try:
                await orch.process_customer_message(db, conv, msg)
                latencies.append((time.perf_counter() - t0) * 1000.0)
                turns_ok += 1
            except Exception as exc:
                latencies.append((time.perf_counter() - t0) * 1000.0)
                err_s = str(exc)
                if "503" in err_s or "UNAVAILABLE" in err_s:
                    errors.append("503_gemini_overloaded")
                elif "429" in err_s or "RESOURCE_EXHAUSTED" in err_s:
                    errors.append("429_rate_limit")
                elif "All Gemini" in err_s:
                    errors.append("gemini_exhausted")
                else:
                    errors.append(type(exc).__name__)
                break
        db.refresh(conv)
        tokens = int(conv.total_tokens or 0)
        cost_inr = float(conv.token_cost_inr or 0)
        return {
            "awb": awb,
            "reason": reason,
            "status": conv.status,
            "outcome": conv.outcome,
            "skipped": False,
            "latencies": latencies,
            "errors": errors,
            "turns_ok": turns_ok,
            "tokens": tokens,
            "cost_inr": cost_inr,
        }
    finally:
        db.close()


async def main() -> None:
    db = SessionLocal()
    try:
        rows = (
            db.query(Conversation.conversation_id, Conversation.awb, Conversation.workflow_state)
            .filter(
                Conversation.awb.like("DLVC1D8%"),
                Conversation.status == "waiting_customer",
                Conversation.ai_enabled.is_(True),
            )
            .order_by(Conversation.updated_at.asc())
            .limit(45)
            .all()
        )
    finally:
        db.close()

    pool = [(r[0], r[1], (r[2] or {}).get("workflow", "CUSTOMER_NOT_REACHABLE")) for r in rows]
    print(f"Selected {len(pool)} real DLVC1D8* conversations from Supabase")

    waves = [
        ("Wave 1 (c=1 baseline)", 1, 3),
        ("Wave 2 (c=5 realistic)", 5, 5),
        ("Wave 3 (c=10 heavy)", 10, 10),
        ("Wave 4 (c=20 stress)", 20, 20),
    ]

    orch = WorkflowOrchestrator()
    offset = 0
    wave_reports = []

    for label, concurrency, count in waves:
        batch = pool[offset : offset + count]
        offset += count
        if not batch:
            break

        sem = asyncio.Semaphore(concurrency)

        async def _guarded(item):
            async with sem:
                return await run_one_conversation(item[0], item[1], item[2], orch)

        t_wave_start = time.perf_counter()
        results = await asyncio.gather(*[_guarded(x) for x in batch])
        wall_s = time.perf_counter() - t_wave_start

        all_lat = [lat for r in results for lat in r["latencies"]]
        err_counter = Counter(e for r in results for e in r["errors"])
        turns_ok = sum(r["turns_ok"] for r in results)
        total_attempts = turns_ok + sum(err_counter.values())
        tokens = sum(r["tokens"] for r in results)
        cost = sum(r["cost_inr"] for r in results)

        wr = {
            "wave": label,
            "concurrency": concurrency,
            "conversations": len(batch),
            "wall_time_s": round(wall_s, 2),
            "turns_ok": turns_ok,
            "turns_total": total_attempts,
            "success_rate_pct": round((turns_ok / total_attempts) * 100, 1) if total_attempts else 0.0,
            "throughput_rps": round(total_attempts / wall_s, 2) if wall_s else 0.0,
            "p50_ms": pct(all_lat, 50),
            "p95_ms": pct(all_lat, 95),
            "max_ms": round(max(all_lat), 1) if all_lat else 0.0,
            "tokens": tokens,
            "cost_inr": round(cost, 4),
            "errors": dict(err_counter),
        }
        wave_reports.append(wr)
        print(
            f"{label:24s} | ok={turns_ok}/{total_attempts} ({wr['success_rate_pct']}%) | "
            f"rps={wr['throughput_rps']} | p50={wr['p50_ms']}ms p95={wr['p95_ms']}ms max={wr['max_ms']}ms | "
            f"errors={dict(err_counter)}",
            flush=True,
        )

    REPORT_OUT.write_text(json.dumps({"waves": wave_reports}, indent=2), encoding="utf-8")
    print(f"\nSaved live concurrency report -> {REPORT_OUT}")


if __name__ == "__main__":
    asyncio.run(main())
