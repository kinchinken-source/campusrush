"""1000 distinct users release together against a real HTTP server and PostgreSQL."""

import argparse
import asyncio
import json
import math
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy import text

from app.db import engine
from scripts.workload_data import provision


def percentile(values, percent):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * percent / 100) - 1)] if ordered else None


async def run(args):
    data = await provision(users=args.users, capacity=args.capacity, label="hotspot")
    release = asyncio.Event()
    rows = []
    active = 0
    peak = 0
    async with httpx.AsyncClient(
        base_url=args.host,
        timeout=30,
        trust_env=False,
        limits=httpx.Limits(max_connections=args.users, max_keepalive_connections=args.users),
    ) as client:
        assert (await client.get("/api/v1/health/ready")).status_code == 200

        async def attempt(index, user):
            nonlocal active, peak
            await release.wait()
            active += 1
            peak = max(peak, active)
            start = time.perf_counter()
            try:
                response = await client.post(
                    "/api/v1/reservations",
                    json={"slot_id": data["slot_ids"][0]},
                    headers={
                        "Authorization": f"Bearer {user['token']}",
                        "Idempotency-Key": f"hot-{data['run_id']}-{index}",
                    },
                )
                body = response.json()
                row = {
                    "user_id": user["id"],
                    "status": response.status_code,
                    "error_code": body.get("error", {}).get("code"),
                    "reservation_id": body.get("id"),
                    "request_id": response.headers.get("X-Request-ID"),
                }
            except Exception as exc:
                row = {
                    "user_id": user["id"],
                    "status": None,
                    "exception": type(exc).__name__,
                    "timeout": isinstance(exc, httpx.TimeoutException),
                }
            finally:
                active -= 1
            row["elapsed_ms"] = (time.perf_counter() - start) * 1000
            rows.append(row)

        tasks = [asyncio.create_task(attempt(i, user)) for i, user in enumerate(data["users"])]
        await asyncio.sleep(0)
        start = time.perf_counter()
        release.set()
        await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - start

    async with engine.connect() as connection:
        inventory = (
            (
                await connection.execute(
                    text("""
          SELECT s.capacity, s.remaining, count(r.id) FILTER (WHERE r.status = 'confirmed') AS active
          FROM event_slots s LEFT JOIN reservations r ON r.slot_id = s.id
          WHERE s.id = :slot GROUP BY s.id
        """),
                    {"slot": data["slot_ids"][0]},
                )
            )
            .mappings()
            .one()
        )
        duplicates = await connection.scalar(
            text("""
          SELECT count(*) FROM (SELECT user_id FROM reservations WHERE slot_id=:slot AND status='confirmed'
          GROUP BY user_id HAVING count(*) > 1) d
        """),
            {"slot": data["slot_ids"][0]},
        )
        version = await connection.scalar(text("SELECT version()"))
    counts = Counter(row["status"] for row in rows)
    errors = [
        r
        for r in rows
        if r["status"] not in (201, 409)
        or (r["status"] == 409 and r.get("error_code") != "SLOT_FULL")
    ]
    report = {
        "recorded_at": datetime.now(UTC).isoformat(),
        "transport": "real TCP HTTP",
        "postgresql": version,
        "users": args.users,
        "requests": len(rows),
        "peak_client_requests_in_flight": peak,
        "capacity": args.capacity,
        "elapsed_seconds": elapsed,
        "requests_per_second": len(rows) / elapsed,
        "status_counts": dict(counts),
        "server_5xx": sum(1 for r in rows if (r["status"] or 0) >= 500),
        "timeouts": sum(r.get("timeout", False) for r in rows),
        "unexpected_errors": errors,
        "p50_ms": percentile([r["elapsed_ms"] for r in rows], 50),
        "p95_ms": percentile([r["elapsed_ms"] for r in rows], 95),
        "p99_ms": percentile([r["elapsed_ms"] for r in rows], 99),
        "inventory": dict(inventory),
        "duplicate_active_pairs": duplicates,
        "run_id": data["run_id"],
        "slot_id": data["slot_ids"][0],
        "responses": rows,
    }
    report["passed"] = (
        counts[201] == min(args.capacity, args.users)
        and not errors
        and duplicates == 0
        and inventory["remaining"] >= 0
        and inventory["remaining"] + inventory["active"] == inventory["capacity"]
    )
    await engine.dispose()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:28080")
    parser.add_argument("--users", type=int, default=1000)
    parser.add_argument("--capacity", type=int, default=100)
    parser.add_argument("--output", help="New JSON output file; existing evidence is preserved")
    args = parser.parse_args()
    args.output = (
        args.output or f"evidence/hotspot-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}.json"
    )
    if Path(args.output).exists():
        raise SystemExit("Output already exists; choose a new --output")
    report = asyncio.run(run(args))
    Path(args.output).write_text(json.dumps(report, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != "responses"}, indent=2))
    raise SystemExit(0 if report["passed"] else 1)
