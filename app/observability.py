"""Request-local wall timings. SQL time includes driver/network/event-loop scheduling."""

import json
import os
import time
import uuid
from collections import Counter
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.pool import AsyncAdaptedQueuePool

current: ContextVar[dict | None] = ContextVar("observations", default=None)
metrics = Counter()


def add(name, value=1):
    state = current.get()
    if state is not None:
        state[name] = state.get(name, 0) + value


class ObservedPool(AsyncAdaptedQueuePool):
    def _do_get(self):
        start = time.perf_counter()
        try:
            return super()._do_get()
        finally:
            add("pool_get_ms", (time.perf_counter() - start) * 1000)
            add("pool_acquisitions")


def observe_engine(engine):
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def before(conn, cursor, statement, parameters, context, executemany):
        context.observation_start = time.perf_counter()

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def after(conn, cursor, statement, parameters, context, executemany):
        elapsed = (time.perf_counter() - context.observation_start) * 1000
        add("sql_ms", elapsed)
        add("sql_count")
        if statement.startswith("UPDATE event_slots"):
            add("inventory_sql_ms", elapsed)
        if "idempotency_records" in statement:
            add("idempotency_sql_ms", elapsed)
        metrics["sql_count"] += 1


class TimingMiddleware:
    def __init__(self, app, enabled=False, log_dir="work/phase2/requests"):
        self.app, self.enabled, self.log_dir = app, enabled, log_dir
        self.test_instance = os.getenv("P4_TEST_INSTANCE", "")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id
        state = {"request_id": request_id, "pid": os.getpid(), "path": scope["path"]}
        token = current.set(state)
        start = time.perf_counter()

        async def observed_send(message):
            if message["type"] == "http.response.start":
                state["server_ms"] = (time.perf_counter() - start) * 1000
                state["status"] = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode()))
                if self.test_instance:
                    headers.append((b"x-test-instance", self.test_instance.encode("ascii")))
                    client = scope.get("client") or ("unknown",)
                    headers.append((b"x-test-client-ip", client[0].encode("ascii")))
                if self.enabled:
                    timings = ", ".join(
                        f"{key};dur={state.get(key, 0):.3f}"
                        for key in [
                            "server_ms",
                            "pool_get_ms",
                            "sql_ms",
                            "inventory_sql_ms",
                            "idempotency_sql_ms",
                            "auth_ms",
                            "command_ms",
                        ]
                    )
                    headers.append((b"server-timing", timings.encode()))
                    if "cache_result" in state:
                        headers.append((b"x-cache-result", state["cache_result"].encode()))
                    headers.append((b"x-server-start-ns", str(int(start * 1e9)).encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, observed_send)
        finally:
            state["complete_ms"] = (time.perf_counter() - start) * 1000
            if self.enabled:
                # One bounded line per request; no tokens, body, query parameters or SQL values.
                path = Path(self.log_dir)
                path.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - opt-in diagnostic sink
                with (path / f"{os.getpid()}.jsonl").open("a") as output:
                    output.write(json.dumps(state) + "\n")
            current.reset(token)


def measure(name):
    def decorate(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            start = time.perf_counter()
            try:
                return await fn(*args, **kwargs)
            finally:
                add(name, (time.perf_counter() - start) * 1000)

        return wrapped

    return decorate
