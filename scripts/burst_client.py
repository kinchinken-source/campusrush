"""Standalone HTTP load generator. No imports from the API or its event loop."""

import argparse
import asyncio
import json
import math
import multiprocessing as mp
import os
import time
from collections import Counter
from pathlib import Path

import httpx


def quantiles(values):
    s = sorted(values)
    return {
        f"p{p}": s[max(0, math.ceil(len(s) * p / 100) - 1)] if s else None for p in [50, 95, 99]
    }


def worker(index, users, host, slot, event, release, ready, output):
    async def run():
        gate = asyncio.Event()
        rows = []
        async with httpx.AsyncClient(
            base_url=host,
            timeout=60,
            trust_env=False,
            limits=httpx.Limits(max_connections=len(users), max_keepalive_connections=len(users)),
        ) as c:

            async def attempt(user):
                await gate.wait()
                begin = time.perf_counter_ns()
                trace = {}

                async def traced(name, info):
                    trace[name] = time.perf_counter_ns()

                row = {"user_id": user["id"], "client_pid": os.getpid(), "begin_ns": begin}
                try:
                    response = await c.post(
                        "/api/v1/reservations",
                        json={"slot_id": slot},
                        headers={
                            "Authorization": f"Bearer {user['token']}",
                            "Idempotency-Key": f"p3-{user['id']}",
                        },
                        extensions={"trace": traced},
                    )
                    body = response.json()
                    row.update(
                        status=response.status_code,
                        code=body.get("error", {}).get("code"),
                        instance=response.headers.get("x-test-instance"),
                        dimensions=body.get("error", {}).get("dimensions", []),
                        request_id=response.headers.get("x-request-id"),
                        server_start_ns=response.headers.get("x-server-start-ns"),
                        timings={
                            v.split(";")[0]: float(v.split("=")[1])
                            for v in response.headers.get("server-timing", "").split(", ")
                            if ";dur=" in v
                        },
                    )
                except Exception as exc:
                    row.update(status=0, exception=type(exc).__name__)
                end = time.perf_counter_ns()
                row.update(
                    end_ns=end,
                    client_ms=(end - begin) / 1e6,
                    scheduling_ms=(begin - release.value) / 1e6,
                    trace=trace,
                )
                for key, a, b in [
                    ("tcp_ms", "connection.connect_tcp.started", "connection.connect_tcp.complete"),
                    (
                        "response_close_ms",
                        "http11.response_closed.started",
                        "http11.response_closed.complete",
                    ),
                    (
                        "send_ms",
                        "http11.send_request_headers.started",
                        "http11.send_request_body.complete",
                    ),
                ]:
                    row[key] = (trace[b] - trace[a]) / 1e6 if a in trace and b in trace else 0
                if row.get("server_start_ns"):
                    row["pre_asgi_ms"] = (int(row["server_start_ns"]) - begin) / 1e6
                first = trace.get(
                    "connection.connect_tcp.started",
                    trace.get("http11.send_request_headers.started", begin),
                )
                row["pre_transport_ms"] = (first - begin) / 1e6
                rows.append(row)

            tasks = [asyncio.create_task(attempt(u)) for u in users]
            await asyncio.sleep(0)
            ready.put(index)
            await asyncio.to_thread(event.wait)
            gate.set()
            await asyncio.gather(*tasks)
        await asyncio.to_thread(Path(output).write_text, json.dumps(rows))

    asyncio.run(run())


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--data", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--processes", type=int, default=1)
    p.add_argument("--output", required=True)
    args = p.parse_args()
    data = json.loads(Path(args.data).read_text())
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=False)
    ctx = mp.get_context("spawn")
    gate = ctx.Event()
    release = ctx.Value("Q", 0)
    ready = ctx.Queue()
    workers = []
    for i in range(args.processes):
        child = ctx.Process(
            target=worker,
            args=(
                i,
                data["users"][i :: args.processes],
                args.host,
                data["slot_ids"][0],
                gate,
                release,
                ready,
                str(out / f"worker-{i}.json"),
            ),
        )
        child.start()
        workers.append(child)
    for _ in workers:
        ready.get(timeout=60)
    release.value = time.perf_counter_ns()
    gate.set()
    for child in workers:
        child.join(90)
        if child.is_alive():
            child.terminate()
            raise RuntimeError("Load worker timed out")
        assert child.exitcode == 0
    rows = [r for f in out.glob("worker-*.json") for r in json.loads(f.read_text())]
    counts = Counter(r["status"] for r in rows)
    report = {
        "processes": args.processes,
        "requests": len(rows),
        "status_counts": dict(counts),
        "release_ns": release.value,
        "elapsed_s": (max(r["end_ns"] for r in rows) - release.value) / 1e9,
        "client_pid_count": len({r["client_pid"] for r in rows}),
        "latencies": {},
    }
    for status in [201, 409, 429, 503, 0]:
        group = [r for r in rows if r["status"] == status]
        report["latencies"][str(status)] = {
            "count": len(group),
            **{
                k: quantiles([r.get(k, 0) for r in group])
                for k in [
                    "client_ms",
                    "scheduling_ms",
                    "pre_transport_ms",
                    "tcp_ms",
                    "send_ms",
                    "pre_asgi_ms",
                    "response_close_ms",
                ]
            },
            "server": {
                k: quantiles([r.get("timings", {}).get(k, 0) for r in group])
                for k in [
                    "server_ms",
                    "pool_get_ms",
                    "sql_ms",
                    "inventory_sql_ms",
                    "auth_ms",
                    "command_ms",
                ]
            },
        }
    (out / "summary.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report), flush=True)
