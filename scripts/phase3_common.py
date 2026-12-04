"""Isolated third-stage helpers. Never address phase1/phase2 containers."""

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
CFG = dotenv_values(ROOT / ".env")
URL = make_url(CFG["DATABASE_URL"]).set(port=30432)
DSN = URL.set(drivername="postgresql").render_as_string(hide_password=False)
COMPOSE = [
    str(ROOT / ".venv/bin/podman-compose"),
    "-f",
    "compose.phase3.yaml",
    "-p",
    "campusrush-p3",
]
BASE = {**os.environ, **dotenv_values(ROOT / "config/standard.env")}


def cmd(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs)


def start(**flags):
    env = {**BASE, **{k: str(v) for k, v in flags.items()}}
    cmd(COMPOSE + ["up", "-d", "--no-deps", "--force-recreate", "api"], env=env)
    info = json.loads(cmd(["podman", "inspect", "campusrush-p3_api_1"]).stdout)[0]
    actual = dict(v.split("=", 1) for v in info["Config"]["Env"])
    for key in ["CACHE_ENABLED", "RATE_LIMIT_ENABLED", "RATE_IP_ENFORCED", "DIAGNOSTICS_ENABLED"]:
        assert actual[key] == env[key], f"Container config drift for {key}"
    for _ in range(200):
        try:
            urllib.request.urlopen("http://127.0.0.1:30080/api/v1/health/ready", timeout=1)
            time.sleep(1)
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("P3 API not ready")


def stop_api():
    cmd(COMPOSE + ["stop", "api"], env=BASE)


def reset():
    assert URL.port == 30432 and URL.database == "campusrush"
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("TRUNCATE idempotency_records,reservations,event_slots,events,users")
    cmd(
        [
            "podman",
            "exec",
            "-i",
            "campusrush-p3_db_1",
            "psql",
            "-U",
            CFG["POSTGRES_USER"],
            "-d",
            CFG["POSTGRES_DB"],
        ],
        input=(ROOT / "work/phase3/fixture.sql").read_text(),
    )
    import redis

    r = redis.Redis(port=30379)
    keys = list(r.scan_iter("campusrush:p3*"))
    if keys:
        r.delete(*keys)


def inventory():
    with psycopg.connect(DSN) as c:
        rows = c.execute(
            "SELECT s.id,s.capacity,s.remaining,count(r.id) FILTER(WHERE r.status='confirmed') FROM event_slots s LEFT JOIN reservations r ON r.slot_id=s.id GROUP BY s.id ORDER BY s.id"
        ).fetchall()
        duplicates = c.execute(
            "SELECT count(*) FROM(SELECT user_id,slot_id FROM reservations WHERE status='confirmed' GROUP BY user_id,slot_id HAVING count(*)>1)d"
        ).fetchone()[0]
    return {
        "slots": [
            {"id": str(r[0]), "capacity": r[1], "remaining": r[2], "active": r[3]} for r in rows
        ],
        "duplicates": duplicates,
        "conserved": duplicates == 0 and all(r[2] >= 0 and r[2] + r[3] == r[1] for r in rows),
    }


def server_logs(destination):
    cmd(
        [
            "podman",
            "cp",
            "campusrush-p3_api_1:/srv/campusrush/work/phase3/requests",
            str(destination),
        ]
    )
    rows = {}
    for p in destination.glob("*.jsonl"):
        for line in p.read_text().splitlines():
            r = json.loads(line)
            rows[r["request_id"]] = r
    return rows
