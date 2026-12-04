"""Run a named class: ReadHeavy, Hotspot or Mixed. Expected 409s are business outcomes."""

import itertools
import json
import math
import os
import random
import uuid
from collections import Counter
from pathlib import Path

from locust import HttpUser, between, events, task

DATA = json.loads(Path(os.environ["CAMPUSRUSH_LOAD_DATA"]).read_text())
accounts = itertools.cycle(DATA["users"])
status_counts = Counter()
business_codes = Counter()
latency_groups = {}


@events.request.add_listener
def record(request_type, name, response_time, response_length, response=None, **kwargs):
    if response is not None:
        status_counts[str(response.status_code)] += 1
        latency_groups.setdefault(str(response.status_code), []).append(response_time)
        if response.status_code >= 400:
            try:
                business_codes[response.json().get("error", {}).get("code", "UNKNOWN")] += 1
            except ValueError:
                business_codes["NON_JSON_RESPONSE"] += 1
    else:
        status_counts["transport_error"] += 1


@events.test_stop.add_listener
def persist(environment, **kwargs):
    Path(os.environ["CAMPUSRUSH_LOAD_EVIDENCE"], "business-statuses.json").write_text(
        json.dumps(
            {"status_counts": dict(status_counts), "error_codes": dict(business_codes)}, indent=2
        )
    )
    if os.getenv("CAMPUSRUSH_ALLOW_RATE_LIMIT") == "true":
        groups = {}
        for status, values in latency_groups.items():
            ordered = sorted(values)
            groups[status] = {
                "count": len(values),
                **{
                    f"p{q}_ms": ordered[max(0, math.ceil(len(ordered) * q / 100) - 1)]
                    for q in [50, 95, 99]
                },
                "raw_ms": values,
            }
        Path(os.environ["CAMPUSRUSH_LOAD_EVIDENCE"], "latency-by-status.json").write_text(
            json.dumps(groups)
        )
    total = environment.stats.total
    final = {
        "requests": total.num_requests,
        "failures": total.num_failures,
        "failure_rate": total.fail_ratio,
        "requests_per_second": total.total_rps,
        "p50_ms": total.get_response_time_percentile(0.50),
        "p95_ms": total.get_response_time_percentile(0.95),
        "p99_ms": total.get_response_time_percentile(0.99),
        "start_time": environment.stats.start_time,
        "last_request_timestamp": total.last_request_timestamp,
        "histogram": total.serialize(),
        "endpoints": [entry.serialize() for entry in environment.stats.entries.values()],
    }
    Path(os.environ["CAMPUSRUSH_LOAD_EVIDENCE"], "final-stats.json").write_text(
        json.dumps(final, indent=2)
    )


class BaseUser(HttpUser):
    abstract = True
    wait_time = between(0.02, 0.05)

    def on_start(self):
        self.account = next(accounts)

    def read(self):
        suffix = "/slots" if random.random() < 0.5 else ""
        self.client.get(
            f"/api/v1/events/{DATA['event_id']}{suffix}", name=f"GET /events/:id{suffix}"
        )

    def reserve(self, hotspot=False):
        account = next(accounts) if hotspot else self.account
        slot = DATA["slot_ids"][0] if hotspot else random.choice(DATA["slot_ids"])
        headers = {
            "Authorization": f"Bearer {account['token']}",
            "Idempotency-Key": str(uuid.uuid4()),
        }
        with self.client.post(
            "/api/v1/reservations",
            json={"slot_id": slot},
            headers=headers,
            name="POST /reservations",
            catch_response=True,
        ) as response:
            try:
                body = response.json()
            except ValueError:
                response.failure("Non-JSON booking response")
                return
            if (
                response.status_code == 429
                and os.getenv("CAMPUSRUSH_ALLOW_RATE_LIMIT") == "true"
                and body.get("error", {}).get("code") == "RATE_LIMITED"
            ):
                response.success()
                return
            if response.status_code == 409 and body.get("error", {}).get("code") in {
                "SLOT_FULL",
                "DUPLICATE_RESERVATION",
            }:
                response.success()
                return
            if response.status_code != 201 or not body.get("id"):
                response.failure(f"Unexpected booking response {response.status_code}")
                return
        if not hotspot:
            self.client.post(
                f"/api/v1/reservations/{body['id']}/cancel",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                name="POST /reservations/:id/cancel",
            )


class ReadHeavy(BaseUser):
    @task(19)
    def read_event(self):
        self.read()

    @task(1)
    def write(self):
        self.reserve()


class Hotspot(BaseUser):
    @task
    def contend(self):
        self.reserve(hotspot=True)


class Mixed(BaseUser):
    @task(7)
    def read_event(self):
        self.read()

    @task(3)
    def write(self):
        self.reserve()
