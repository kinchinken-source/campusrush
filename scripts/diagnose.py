"""Cold/warm HTTP traces with real SQL/pool wall timings and PG wait samples."""

import asyncio
import json
import math
import os
import time
from collections import Counter
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine import make_url

config = dotenv_values(".env")
os.environ["DATABASE_URL"] = os.getenv("DIAG_DATABASE_URL") or (
    make_url(config["DATABASE_URL"])
    .set(database="campusrush_phase2")
    .render_as_string(hide_password=False)
)
import httpx
import psutil
import psycopg

from app.db import engine
from scripts.workload_data import provision


def percentiles(v):
    s = sorted(v)
    return {
        f"p{n}": s[max(0, math.ceil(len(s) * n / 100) - 1)] if s else None for n in [50, 95, 99]
    }


async def run():
    data = (
        json.loads(Path(os.environ["DIAG_LOAD_DATA"]).read_text())
        if os.getenv("DIAG_LOAD_DATA")
        else await provision(users=1000, capacity=100, label="diagnosis")
    )
    dsn = (
        make_url(os.environ["DATABASE_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    results = {}
    for variant, max_connections, warm in [
        ("cold1000", 1000, False),
        ("warm1000", 1000, True),
        ("bounded100", 100, False),
    ]:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(
                "DELETE FROM idempotency_records WHERE user_id=ANY(%s::uuid[])",
                ([u["id"] for u in data["users"]],),
            )
            c.execute("DELETE FROM reservations WHERE slot_id=%s", (data["slot_ids"][0],))
            c.execute(
                "UPDATE event_slots SET remaining=capacity WHERE id=%s", (data["slot_ids"][0],)
            )
        if os.getenv("DIAG_COLD_ONLY") and variant != "cold1000":
            continue
        rows = []
        samples = []
        done = asyncio.Event()
        gate = asyncio.Event()

        api_root = psutil.Process(int(os.getenv("DIAG_API_PID", str(os.getpid()))))
        tracked = {p.pid: p for p in [api_root, *api_root.children(recursive=True)]}
        for p in tracked.values():
            p.cpu_percent()

        async def sample():
            async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as c:
                while not done.is_set():
                    r = await (
                        await c.execute(
                            "SELECT state,wait_event_type,wait_event,count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='campusrush-api' GROUP BY 1,2,3"
                        )
                    ).fetchall()
                    samples.append(
                        {
                            "t": time.perf_counter(),
                            "waits": r,
                            "api_tree_cpu_percent": sum(
                                p.cpu_percent() for p in tracked.values() if p.is_running()
                            ),
                            "api_tree_rss_bytes": sum(
                                p.memory_info().rss for p in tracked.values() if p.is_running()
                            ),
                        }
                    )
                    await asyncio.sleep(0.05)

        async with httpx.AsyncClient(
            base_url=os.getenv("DIAG_HOST", "http://127.0.0.1:28081"),
            timeout=60,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=max_connections, max_keepalive_connections=max_connections
            ),
        ) as client:
            if warm:
                await asyncio.gather(
                    *(client.get("/api/v1/health/live") for _ in range(max_connections))
                )

            async def attempt(i, user):
                trace = {}

                async def traced(name, info):
                    trace[name] = time.perf_counter_ns()

                await gate.wait()
                start = time.perf_counter_ns()
                try:
                    response = await client.post(
                        "/api/v1/reservations",
                        json={"slot_id": data["slot_ids"][0]},
                        headers={
                            "Authorization": f"Bearer {user['token']}",
                            "Idempotency-Key": f"{variant}-{i}",
                        },
                        extensions={"trace": traced},
                    )
                    timing = {
                        kv.split(";")[0]: float(kv.split("=")[1])
                        for kv in response.headers.get("server-timing", "").split(", ")
                        if ";dur=" in kv
                    }
                    rows.append(
                        {
                            "i": i,
                            "status": response.status_code,
                            "code": response.json().get("error", {}).get("code"),
                            "request_id": response.headers.get("x-request-id"),
                            "client_ms": (time.perf_counter_ns() - start) / 1e6,
                            "server_start_ns": response.headers.get("x-server-start-ns"),
                            "client_start_ns": start,
                            "timings": timing,
                            "trace": trace,
                        }
                    )
                except Exception as e:
                    rows.append({"i": i, "exception": type(e).__name__, "status": 0})

            monitor = asyncio.create_task(sample())
            tasks = [asyncio.create_task(attempt(i, u)) for i, u in enumerate(data["users"])]
            await asyncio.sleep(0)
            start = time.perf_counter()
            gate.set()
            await asyncio.gather(*tasks)
            elapsed = time.perf_counter() - start
            done.set()
            await monitor
        server_rows = {}
        for p in Path("work/phase2/diagnostic-requests").glob("*.jsonl"):
            for line in p.read_text().splitlines():
                row = json.loads(line)
                server_rows[row["request_id"]] = row
        for row in rows:
            row["server"] = server_rows.get(row.get("request_id"), row.get("timings", {}))
            if row.get("server_start_ns"):
                row["pre_asgi_ms"] = (int(row["server_start_ns"]) - row["client_start_ns"]) / 1e6
        summary = {"elapsed_s": elapsed, "status_counts": dict(Counter(r["status"] for r in rows))}
        for status in [201, 409, 429, 503]:
            subset = [r for r in rows if r["status"] == status]
            summary[str(status)] = {
                k: percentiles(
                    [
                        r["server"].get(k, 0)
                        if k not in ["client_ms", "pre_asgi_ms"]
                        else r.get(k, 0)
                        for r in subset
                    ]
                )
                for k in [
                    "client_ms",
                    "pre_asgi_ms",
                    "server_ms",
                    "pool_get_ms",
                    "sql_ms",
                    "inventory_sql_ms",
                    "idempotency_sql_ms",
                    "auth_ms",
                    "command_ms",
                ]
            }
        with psycopg.connect(dsn) as c:
            remaining, capacity, confirmed = c.execute(
                "SELECT s.remaining,s.capacity,count(r.id) FILTER (WHERE r.status='confirmed') FROM event_slots s LEFT JOIN reservations r ON r.slot_id=s.id WHERE s.id=%s GROUP BY s.id",
                (data["slot_ids"][0],),
            ).fetchone()
            duplicate_pairs = c.execute(
                "SELECT count(*) FROM (SELECT user_id FROM reservations WHERE slot_id=%s AND status='confirmed' GROUP BY user_id HAVING count(*)>1)d",
                (data["slot_ids"][0],),
            ).fetchone()[0]
        summary["inventory"] = {
            "remaining": remaining,
            "capacity": capacity,
            "confirmed": confirmed,
            "duplicate_active_pairs": duplicate_pairs,
        }
        assert remaining >= 0 and remaining + confirmed == capacity and duplicate_pairs == 0
        results[variant] = {"summary": summary, "rows": rows, "pg_wait_samples": samples}
        print(variant, json.dumps(summary), flush=True)
    Path(os.getenv("DIAG_OUTPUT", "evidence/phase2/diagnostic.json")).write_text(
        json.dumps(results, indent=2)
    )
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
