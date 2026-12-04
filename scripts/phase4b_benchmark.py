"""Paired fixed-work benchmark on the isolated Phase 4B stack."""

import argparse
import concurrent.futures
import json
import os
import threading
import time
from pathlib import Path

import httpx

from scripts.burst_client import quantiles
from scripts.phase4_tools import Stack, metrics, save, wait_for

COUNT = 200
CONCURRENCY = 16


def switch(stack, enabled):
    desired = str(enabled).lower()
    os.environ["P4_OUTBOX_ENABLED"] = desired
    if any(
        stack.exec(s, "printenv", "OUTBOX_ENABLED").strip() != desired for s in ("api1", "api2")
    ):
        stack.compose("up", "-d", "--no-deps", "api1", "api2")

    def healthy(service):
        try:
            return (
                stack.run(
                    "inspect", "--format", "{{.State.Health.Status}}", stack.container(service)
                ).stdout.strip()
                == "healthy"
            )
        except RuntimeError:
            return False

    wait_for(lambda: all(healthy(service) for service in ("api1", "api2")))
    # Podman may recreate a dependent proxy when replacing upstream containers.
    # Start it only once both replacement APIs are ready.
    if not healthy("nginx"):
        stack.compose("up", "-d", "--no-deps", "nginx")
    wait_for(lambda: healthy("nginx"))
    for service in ("api1", "api2"):
        assert stack.exec(service, "printenv", "OUTBOX_ENABLED").strip() == desired

    def ready():
        try:
            with httpx.Client(base_url=stack.url, trust_env=False, timeout=3) as c:
                replies = [c.get("/api/v1/health/ready") for _ in range(6)]
            return all(r.status_code == 200 for r in replies) and {
                r.headers.get("x-test-instance") for r in replies
            } == {"api1", "api2"}
        except httpx.HTTPError:
            return False

    wait_for(ready)


def event_count(stack, slot):
    return json.loads(
        stack.sql(f"""
        SELECT json_build_object(
            'outbox', count(o.event_id), 'notifications', count(n.event_id),
            'pending', count(o.event_id) FILTER (WHERE o.published_at IS NULL),
            'oldest_pending_s', max(extract(epoch FROM clock_timestamp()-o.created_at))
                FILTER (WHERE o.published_at IS NULL)
        )
        FROM reservations r LEFT JOIN outbox_events o ON o.reservation_id=r.id
            LEFT JOIN notifications n ON n.event_id=o.event_id WHERE r.slot_id='{slot}'
    """)
    )


def run(stack, data, out, round_number, enabled):
    path = out / f"{round_number}-{'on' if enabled else 'off'}"
    path.mkdir()
    switch(stack, enabled)
    slot = data["slot_ids"][round_number - 1]
    rows = []
    samples = []
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            samples.append(
                {
                    "monotonic_s": time.monotonic(),
                    **event_count(stack, slot),
                    "pg": stack.pg_sample(),
                    "resources": stack.stats(
                        ["api1", "api2", "db", "nginx", "relay", "broker", "worker"]
                    ),
                }
            )
            stop.wait(0.25)

    with (
        httpx.Client(
            base_url=stack.url,
            trust_env=False,
            timeout=60,
            limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
        ) as client,
        concurrent.futures.ThreadPoolExecutor(CONCURRENCY + 1) as pool,
    ):
        for user in data["users"][:32]:
            response = client.get(
                "/api/v1/users/me",
                headers={"Authorization": "Bearer " + user["token"]},
            )
            assert response.status_code == 200

        def attempt(user):
            start = time.perf_counter()
            try:
                response = client.post(
                    "/api/v1/reservations",
                    json={"slot_id": slot},
                    headers={
                        "Authorization": "Bearer " + user["token"],
                        "Idempotency-Key": f"p4-compare-{slot}-{user['id']}",
                    },
                )
                return {
                    "status": response.status_code,
                    "code": response.json().get("error", {}).get("code"),
                    "instance": response.headers.get("x-test-instance"),
                    "request_id": response.headers.get("x-request-id"),
                    "client_ms": (time.perf_counter() - start) * 1000,
                    "server_timing": response.headers.get("server-timing"),
                }
            except (httpx.HTTPError, ValueError) as exc:
                return {
                    "status": 0,
                    "exception": type(exc).__name__,
                    "client_ms": (time.perf_counter() - start) * 1000,
                }

        sample_future = pool.submit(sample)
        try:
            start = time.perf_counter()
            rows = list(pool.map(attempt, data["users"]))
            elapsed = time.perf_counter() - start
            save(path / "requests.json", rows)
            if enabled:
                wait_for(lambda: event_count(stack, slot)["notifications"] == COUNT, timeout=60)
        finally:
            stop.set()
            sample_future.result()
            save(path / "samples.json", samples)

    result = metrics(rows, elapsed)
    timings = json.loads(
        stack.sql(f"""
       SELECT coalesce(json_agg(json_build_object(
           'event', n.event_id,
           'reservation_commit', pg_xact_commit_timestamp(r.xmin),
           'notification_commit', pg_xact_commit_timestamp(n.xmin),
           'latency_ms', extract(epoch FROM
               pg_xact_commit_timestamp(n.xmin)-pg_xact_commit_timestamp(r.xmin))*1000
       )), '[]') FROM notifications n JOIN reservations r ON r.id=n.reservation_id
       WHERE r.slot_id='{slot}'
    """)
    )
    save(path / "commit-times.json", timings)
    result.update(
        enabled=enabled,
        concurrency=CONCURRENCY,
        inventory=stack.inventory(slot),
        final=event_count(stack, slot),
        sample_pending_peak=max(s["pending"] for s in samples),
        sample_oldest_pending_s=max(s["oldest_pending_s"] or 0 for s in samples),
        commit_to_notification_ms=quantiles([x["latency_ms"] for x in timings]),
    )
    save(path / "summary.json", result)
    assert result["status"] == {"201": COUNT} and result["inventory"]["conserved"]
    assert (
        result["final"]["outbox"] == result["final"]["notifications"] == (COUNT if enabled else 0)
    )
    assert len(timings) == (COUNT if enabled else 0)
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    stack = Stack("b")
    data = stack.provision(COUNT, COUNT, slots=4)
    try:
        results = [
            run(stack, data, args.out, i, enabled)
            for i, enabled in enumerate((False, True, True, False), 1)
        ]
        save(args.out / "comparison.json", results)
    finally:
        switch(stack, True)


if __name__ == "__main__":
    main()
