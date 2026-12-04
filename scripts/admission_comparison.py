"""One identical burst fixture, explicit Redis timeout tradeoff, no global services."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

root = Path(__file__).resolve().parents[1]
cfg = dotenv_values(".env")
url = make_url(cfg["DATABASE_URL"]).set(port=29432)
os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
from app.db import engine
from scripts.workload_data import provision


def restore(sql):
    with psycopg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True
    ) as c:
        c.execute("TRUNCATE idempotency_records,reservations,event_slots,events,users")
    subprocess.run(
        [
            "podman",
            "exec",
            "-i",
            "campusrush-p2_db_1",
            "psql",
            "-U",
            cfg["POSTGRES_USER"],
            "-d",
            cfg["POSTGRES_DB"],
        ],
        input=sql,
        text=True,
        stdout=subprocess.DEVNULL,
        check=True,
    )


async def prepare():
    restore((root / "work/phase2/fixture.sql").read_text())
    data = await provision(users=1000, capacity=100, label="admission-compare")
    await engine.dispose()
    return data


subprocess.run(
    [str(root / ".venv/bin/podman-compose"), "-p", "campusrush-p2", "stop", "api"], check=True
)
data = asyncio.run(prepare())
private = root / "work/phase2/admission-data.json"
private.write_text(json.dumps(data))
private.chmod(0o600)
fixture = subprocess.check_output(
    [
        "podman",
        "exec",
        "campusrush-p2_db_1",
        "pg_dump",
        "-U",
        cfg["POSTGRES_USER"],
        "-d",
        cfg["POSTGRES_DB"],
        "--data-only",
        "--inserts",
        "-t",
        "users",
        "-t",
        "events",
        "-t",
        "event_slots",
    ],
    text=True,
)
(root / "evidence/phase2/admission-fixture.sql").write_text(fixture)
for timeout, label in [("0.5", "05"), ("2", "2")]:
    subprocess.run(
        [str(root / ".venv/bin/podman-compose"), "-p", "campusrush-p2", "stop", "api"], check=True
    )
    restore(fixture)
    env = {
        **os.environ,
        "ADMISSION_DIAG": "1",
        "REDIS_OPERATION_TIMEOUT": timeout,
        "DIAG_LOAD_DATA": str(private),
        "REDIS_NAMESPACE": "campusrush:burst:" + label,
        "DIAG_OUTPUT": f"evidence/phase2/diagnostic-admission-{label}.json",
    }
    subprocess.run([sys.executable, "-m", "scripts.diagnose_container"], env=env, check=True)
print("Identical fixture SHA256", hashlib.sha256(fixture.encode()).hexdigest(), flush=True)
