"""Controlled resource/data matrix; touches only containers labelled campusrush-p2."""

import asyncio
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import psycopg
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
config = dotenv_values(ROOT / ".env")
url = make_url(config["DATABASE_URL"]).set(port=29432)
os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
from app.db import engine
from scripts.workload_data import provision

COMPOSE = [str(ROOT / ".venv/bin/podman-compose"), "-f", "compose.yaml", "-p", "campusrush-p2"]
ENV = {
    **os.environ,
    "DB_PORT": "29432",
    "API_PORT": "29080",
    "REDIS_PORT": "29379",
    "REDIS_NAMESPACE": "campusrush:matrix",
    "RATE_USER_LIMIT": "20",
    "RATE_IP_LIMIT": "200",
    "RATE_WINDOW_MS": "10000",
}
DSN = url.set(drivername="postgresql").render_as_string(hide_password=False)
DIRECTORY = ROOT / os.getenv("MATRIX_OUTPUT", "evidence/phase2/matrix")
VARIANTS = {
    "baseline": ("false", "false", "false"),
    "cache": ("true", "false", "false"),
    "cache_limit": ("true", "true", "false"),
    "targeted": ("true", "true", "true"),
}


def command(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs)


def reset(data):
    # Guard: only this new project container and its explicit mapped port/database.
    assert url.port == 29432 and url.database == "campusrush"
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("TRUNCATE idempotency_records,reservations,event_slots,events,users")
    fixture = (ROOT / "work/phase2/fixture.sql").read_text()
    command(
        [
            "podman",
            "exec",
            "-i",
            "campusrush-p2_db_1",
            "psql",
            "-U",
            config["POSTGRES_USER"],
            "-d",
            config["POSTGRES_DB"],
        ],
        input=fixture,
    )
    command(
        [
            "podman",
            "exec",
            "campusrush-p2_redis_1",
            "redis-cli",
            "--scan",
            "--pattern",
            "campusrush:matrix*",
        ]
    )
    # Redis is a dedicated benchmark container, but still delete only our namespace.
    import redis

    r = redis.Redis(port=29379)
    keys = list(r.scan_iter("campusrush:matrix*"))
    if keys:
        r.delete(*keys)


def snapshot():
    with psycopg.connect(DSN, autocommit=True) as c:
        stats = dict(
            zip(
                [
                    "xact_commit",
                    "xact_rollback",
                    "tup_returned",
                    "tup_fetched",
                    "tup_inserted",
                    "tup_updated",
                    "deadlocks",
                ],
                c.execute(
                    "SELECT xact_commit,xact_rollback,tup_returned,tup_fetched,tup_inserted,tup_updated,deadlocks FROM pg_stat_database WHERE datname=current_database()"
                ).fetchone(),
                strict=True,
            )
        )
    return stats


def metrics(data):
    # Local SQL counters are collected per worker; stop traffic first, take PID-wise samples.
    found = {}
    with httpx.Client(base_url="http://127.0.0.1:29080", trust_env=False, timeout=5) as c:
        for _ in range(250):
            r = c.get(
                "/api/v1/ops/metrics",
                headers={
                    "Authorization": f"Bearer {data['users'][0]['token']}",
                    "Connection": "close",
                },
            )
            r.raise_for_status()
            b = r.json()
            found[str(b["pid"])] = b
            if len(found) == 2:
                break
            time.sleep(0.05)
    assert len(found) == 2, "Need counters from both workers"
    return found


def scenario(data, variant, scenario, round_number):
    path = DIRECTORY / f"r{round_number}" / variant / scenario
    path.mkdir(parents=True, exist_ok=False)
    flags = VARIANTS[variant]
    env = {
        **ENV,
        "CACHE_ENABLED": flags[0],
        "RATE_LIMIT_ENABLED": flags[1],
        "OPTIMIZED_HTTP": flags[2],
    }
    command(COMPOSE + ["stop", "api"], env=env)
    reset(data)
    command(COMPOSE + ["up", "-d", "--no-deps", "--force-recreate", "api"], env=env)
    with httpx.Client(base_url="http://127.0.0.1:29080", trust_env=False, timeout=5) as c:
        for _ in range(100):
            try:
                if c.get("/api/v1/health/ready").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("API not ready")
        # Same read-only prewarm in every configuration; no stock is consumed.
        for _ in range(20):
            c.get(f"/api/v1/events/{data['event_id']}").raise_for_status()
            c.get(f"/api/v1/events/{data['event_id']}/slots").raise_for_status()
    private = ROOT / "work/phase2/load-data.json"
    private.write_text(json.dumps(data))
    private.chmod(0o600)
    before_metrics = metrics(data)
    time.sleep(2)
    before = snapshot()
    load_env = {
        **os.environ,
        "CAMPUSRUSH_LOAD_DATA": str(private),
        "CAMPUSRUSH_LOAD_EVIDENCE": str(path),
        "CAMPUSRUSH_ALLOW_RATE_LIMIT": "true",
    }
    args = [
        sys.executable,
        "-m",
        "locust",
        "-f",
        "loadtests/locustfile.py",
        scenario,
        "--headless",
        "--host",
        "http://127.0.0.1:29080",
        "--users",
        "50",
        "--spawn-rate",
        "50",
        "--run-time",
        "20s",
        "--stop-timeout",
        "10",
        "--csv",
        str(path / "raw"),
        "--csv-full-history",
        "--html",
        str(path / "report.html"),
        "--exit-code-on-error",
        "1",
    ]
    samples = []
    with (path / "console.log").open("w") as log:
        child = subprocess.Popen(
            args,
            env=load_env,
            stdout=log,
            stderr=subprocess.STDOUT,
            preexec_fn=lambda: os.sched_setaffinity(0, {max(os.sched_getaffinity(0))}),
        )
        load = psutil.Process(child.pid)
        load.cpu_percent()
        while child.poll() is None:
            stats = command(
                [
                    "podman",
                    "stats",
                    "--no-stream",
                    "--format",
                    "json",
                    "campusrush-p2_api_1",
                    "campusrush-p2_db_1",
                    "campusrush-p2_redis_1",
                ]
            ).stdout
            with psycopg.connect(DSN, autocommit=True) as c:
                waits = c.execute(
                    "SELECT state,wait_event_type,wait_event,count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='campusrush-api' GROUP BY 1,2,3"
                ).fetchall()
            try:
                cpu, rss = load.cpu_percent(), load.memory_info().rss
            except psutil.NoSuchProcess:
                cpu, rss = 0, 0
            samples.append(
                {
                    "at": time.time(),
                    "containers": json.loads(stats),
                    "waits": waits,
                    "loadgen_cpu": cpu,
                    "loadgen_rss": rss,
                }
            )
            time.sleep(0.5)
    time.sleep(2)
    after = snapshot()
    after_metrics = metrics(data)
    final = json.loads((path / "final-stats.json").read_text())
    outcomes = json.loads((path / "business-statuses.json").read_text())
    with psycopg.connect(DSN) as c:
        inventory = c.execute(
            "SELECT s.id,s.capacity,s.remaining,count(r.id) FILTER (WHERE r.status='confirmed') FROM event_slots s LEFT JOIN reservations r ON r.slot_id=s.id GROUP BY s.id ORDER BY s.id"
        ).fetchall()
        duplicates = c.execute(
            "SELECT count(*) FROM (SELECT user_id,slot_id FROM reservations WHERE status='confirmed' GROUP BY user_id,slot_id HAVING count(*)>1)d"
        ).fetchone()[0]
    local_delta = {
        k: sum(
            v["local"].get(k, 0) - before_metrics.get(pid, {}).get("local", {}).get(k, 0)
            for pid, v in after_metrics.items()
        )
        for k in [
            "sql_count",
            "event_db_load",
            "cache_db_load",
            "cache_hit",
            "rate_rejected",
            "rate_unavailable",
        ]
    }
    summary = {
        "variant": variant,
        "scenario": scenario,
        "round": round_number,
        "flags": flags,
        "command": args,
        "virtual_users": 50,
        "duration_s": 20,
        "resources": {
            "api_cpu": 1,
            "api_memory_bytes": 536870912,
            "workers": 2,
            "pg_cpu": 1,
            "pg_memory_bytes": 536870912,
            "redis_cpu": 0.5,
            "redis_memory_bytes": 201326592,
            "pool_size_per_worker": 20,
            "overflow_per_worker": 10,
        },
        "final": final,
        "outcomes": outcomes,
        "database_delta": {k: after[k] - before[k] for k in before},
        "worker_counter_delta": local_delta,
        "worker_pids": list(after_metrics),
        "inventory": [
            {"id": str(r[0]), "capacity": r[1], "remaining": r[2], "active": r[3]}
            for r in inventory
        ],
        "duplicates": duplicates,
        "system_exit_code": child.returncode,
        "passed": child.returncode == 0
        and final["failures"] == 0
        and duplicates == 0
        and all(r[2] >= 0 and r[2] + r[3] == r[1] for r in inventory),
    }
    (path / "summary.json").write_text(json.dumps(summary, indent=2))
    (path / "resources.json").write_text(json.dumps(samples, indent=2))
    with (path / "resources.csv").open("w") as f:
        writer = csv.DictWriter(
            f, fieldnames=["at", "loadgen_cpu", "loadgen_rss", "containers", "waits"]
        )
        writer.writeheader()
        for sample in samples:
            writer.writerow(
                {
                    **sample,
                    "containers": json.dumps(sample["containers"]),
                    "waits": json.dumps(sample["waits"]),
                }
            )
    print(
        variant,
        scenario,
        final["requests"],
        final["requests_per_second"],
        final["p95_ms"],
        outcomes,
        "PASS",
        summary["passed"],
        flush=True,
    )
    return summary


async def prepare():
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("TRUNCATE idempotency_records,reservations,event_slots,events,users")
    data = await provision(users=1000, capacity=100, slots=10, label="controlled-phase2")
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("UPDATE users SET role='admin' WHERE id=%s", (data["users"][0]["id"],))
    dump = command(
        [
            "podman",
            "exec",
            "campusrush-p2_db_1",
            "pg_dump",
            "-U",
            config["POSTGRES_USER"],
            "-d",
            config["POSTGRES_DB"],
            "--data-only",
            "--inserts",
            "-t",
            "users",
            "-t",
            "events",
            "-t",
            "event_slots",
        ]
    ).stdout
    (ROOT / "work/phase2/fixture.sql").write_text(dump)
    await engine.dispose()
    return data


if __name__ == "__main__":
    DIRECTORY.mkdir(parents=True, exist_ok=False)
    data = asyncio.run(prepare())
    summaries = []
    for round_number in [1, 2]:
        order = list(VARIANTS) if round_number == 1 else list(reversed(VARIANTS))
        for variant in order:
            for kind in ["ReadHeavy", "Hotspot", "Mixed"]:
                summaries.append(scenario(data, variant, kind, round_number))
    (DIRECTORY / "index.json").write_text(
        json.dumps(
            [
                {
                    "variant": s["variant"],
                    "scenario": s["scenario"],
                    "round": s["round"],
                    "passed": s["passed"],
                }
                for s in summaries
            ],
            indent=2,
        )
    )
    if not all(s["passed"] for s in summaries):
        raise SystemExit(1)
