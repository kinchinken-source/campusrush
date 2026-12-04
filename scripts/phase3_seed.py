import asyncio
import hashlib
import json
import os

from scripts.phase3_common import CFG, DSN, ROOT, URL, cmd

os.environ["DATABASE_URL"] = URL.render_as_string(hide_password=False)
import psycopg

from app.db import engine
from scripts.workload_data import provision


async def main():
    out = ROOT / os.getenv("P3_EXPERIMENT", "evidence/phase3")
    if (out / "fixture-manifest.json").exists():
        raise SystemExit("Evidence exists; choose a fresh P3_EXPERIMENT before resetting any data")
    out.mkdir(parents=True, exist_ok=True)
    (ROOT / "work/phase3").mkdir(parents=True, exist_ok=True)
    import sys

    with psycopg.connect(DSN, autocommit=True) as c:
        existing = c.execute("SELECT count(*) FROM users").fetchone()[0]
        if existing and "--reset-benchmark" not in sys.argv:
            raise SystemExit(
                "P3 has data; use --reset-benchmark only for this disposable benchmark"
            )
        if existing:
            assert URL.port == 30432
            c.execute("TRUNCATE idempotency_records,reservations,event_slots,events,users")
    data = await provision(users=1000, capacity=100, slots=10, label="phase3-fixed-fixture")
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("UPDATE users SET role='admin' WHERE id=%s", (data["users"][0]["id"],))
    for file, body in [
        ("fixture.json", data),
        ("burst-data.json", {**data, "slot_ids": data["slot_ids"][:1]}),
    ]:
        p = ROOT / "work/phase3" / file
        p.write_text(json.dumps(body))
        p.chmod(0o600)
    sql = cmd(
        [
            "podman",
            "exec",
            "campusrush-p3_db_1",
            "pg_dump",
            "-U",
            CFG["POSTGRES_USER"],
            "-d",
            CFG["POSTGRES_DB"],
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
    (ROOT / "work/phase3/fixture.sql").write_text(sql)
    (ROOT / os.getenv("P3_EXPERIMENT", "evidence/phase3") / "fixture-manifest.json").write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(sql.encode()).hexdigest(),
                "users": 1000,
                "events": 1,
                "slots": 10,
                "capacity_per_slot": 100,
            },
            indent=2,
        )
    )
    await engine.dispose()


asyncio.run(main())
