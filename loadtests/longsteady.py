"""50-user sustained workload. Fault 503s remain failures, never relabelled as success."""

import itertools
import json
import os
import random
import time
import uuid
from collections import Counter
from pathlib import Path

from locust import HttpUser, between, events, task

DATA = json.loads(Path(os.environ["P3_DATA"]).read_text())
OUT = Path(os.environ["P3_OUT"])
accounts = itertools.cycle(DATA["users"])
rows = open(OUT / "requests.jsonl", "w")
counts = Counter()
start = 0


@events.test_start.add_listener
def started(environment, **kwargs):
    global start
    start = time.time()
    (OUT / "started.json").write_text(json.dumps({"epoch": start}))


@events.request.add_listener
def record(request_type, name, response_time, response_length, response=None, **kwargs):
    status = response.status_code if response is not None else 0
    counts[str(status)] += 1
    body = {}
    if response is not None:
        try:
            body = response.json()
        except ValueError:
            pass
    row = {
        "t": time.time() - start,
        "status": status,
        "name": name,
        "client_ms": response_time,
        "code": body.get("error", {}).get("code") if isinstance(body, dict) else None,
        "request_id": response.headers.get("x-request-id") if response is not None else None,
        "cache": response.headers.get("x-cache-result") if response is not None else None,
    }
    if name == "metadata" and isinstance(body, dict):
        row["title"] = body.get("title")
    if response is not None:
        row["server_timing"] = response.headers.get("server-timing")
    rows.write(json.dumps(row) + "\n")


@events.test_stop.add_listener
def stopped(environment, **kwargs):
    rows.close()
    s = environment.stats.total
    (OUT / "final.json").write_text(
        json.dumps(
            {
                "requests": s.num_requests,
                "failures": s.num_failures,
                "rps": s.total_rps,
                "p50": s.get_response_time_percentile(0.5),
                "p95": s.get_response_time_percentile(0.95),
                "p99": s.get_response_time_percentile(0.99),
                "statuses": dict(counts),
            },
            indent=2,
        )
    )


class Sustained(HttpUser):
    wait_time = between(0.02, 0.05)

    def on_start(self):
        self.user = next(accounts)

    @task(4)
    def metadata(self):
        self.client.get(f"/api/v1/events/{DATA['event_id']}", name="metadata", timeout=20)

    @task(4)
    def slots(self):
        self.client.get(f"/api/v1/events/{DATA['event_id']}/slots", name="slots", timeout=20)

    @task(2)
    def write(self):
        h = {"Authorization": f"Bearer {self.user['token']}", "Idempotency-Key": str(uuid.uuid4())}
        with self.client.post(
            "/api/v1/reservations",
            json={"slot_id": random.choice(DATA["slot_ids"])},
            headers=h,
            name="reserve",
            timeout=20,
            catch_response=True,
        ) as r:
            try:
                body = r.json()
            except ValueError:
                r.failure("non-JSON")
                return
            if r.status_code == 429 and body.get("error", {}).get("code") == "RATE_LIMITED":
                r.success()
                return
            if r.status_code == 409 and body.get("error", {}).get("code") in [
                "SLOT_FULL",
                "DUPLICATE_RESERVATION",
            ]:
                r.success()
                return
            if r.status_code != 201:
                return
            reservation = body["id"]
        self.client.post(
            f"/api/v1/reservations/{reservation}/cancel",
            headers={**h, "Idempotency-Key": str(uuid.uuid4())},
            name="cancel",
            timeout=20,
        )
