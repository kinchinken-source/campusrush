"""Sequential baseline scenarios plus raw API/PostgreSQL resource samples."""

import argparse
import asyncio
import csv
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import psutil
import psycopg
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

from app.db import engine
from scripts.workload_data import provision


def process_samples(root_pid, tracked):
    try:
        parent = psutil.Process(root_pid)
        processes = [parent, *parent.children(recursive=True)]
    except psutil.NoSuchProcess:
        return {"cpu_percent": None, "rss_bytes": None, "processes": 0}
    cpu, rss = 0, 0
    for process in processes:
        try:
            key = (process.pid, process.create_time())
            if key not in tracked:
                tracked[key] = process
                tracked[key].cpu_percent()
            cpu += tracked[key].cpu_percent()
            rss += process.memory_info().rss
        except psutil.NoSuchProcess:
            continue
    return {"cpu_percent": cpu, "rss_bytes": rss, "processes": len(processes)}


def run_scenario(args, scenario, data):
    directory = Path("evidence/locust") / args.label / scenario
    directory.mkdir(parents=True, exist_ok=False)
    private = Path("work/loadtests")
    private.mkdir(parents=True, exist_ok=True)
    data_path = private / f"{scenario}.json"
    data_path.write_text(json.dumps(data))
    data_path.chmod(0o600)
    command = [
        sys.executable,
        "-m",
        "locust",
        "-f",
        "loadtests/locustfile.py",
        scenario,
        "--headless",
        "--host",
        args.host,
        "--users",
        str(args.users),
        "--spawn-rate",
        str(args.users),
        "--run-time",
        f"{args.seconds}s",
        "--stop-timeout",
        "10",
        "--csv",
        str(directory / "raw"),
        "--csv-full-history",
        "--html",
        str(directory / "report.html"),
        "--exit-code-on-error",
        "1",
    ]
    api = json.loads(Path("work/api-process.json").read_text())
    pg_pid = int(Path("work/postgres.pid").read_text())
    metadata = {
        "recorded_at": datetime.now(UTC).isoformat(),
        "command": command,
        "virtual_users": args.users,
        "configured_seconds_including_ramp": args.seconds,
        "users_in_dataset": len(data["users"]),
        "slots": len(data["slot_ids"]),
        "capacity_per_slot": data["capacity_per_slot"],
        "event_id": data["event_id"],
        "api_workers": api["workers"],
        "resources": "native processes, no CPU/RAM cgroup limits; shared host",
        "cpu_unit": "100 percent equals one logical CPU; process tree sum",
        "memory_unit": "RSS bytes summed across process tree; shared pages may be counted repeatedly",
        "sampling_interval_seconds": 0.5,
        "first_cpu_sample_is_warmup": True,
    }
    env = {
        **os.environ,
        "CAMPUSRUSH_LOAD_DATA": str(data_path.resolve()),
        "CAMPUSRUSH_LOAD_EVIDENCE": str(directory.resolve()),
    }
    dsn = (
        make_url(os.environ["DATABASE_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    rows, tracked = [], {}
    start = time.perf_counter()
    with (
        (directory / "console.log").open("w") as log,
        psycopg.connect(dsn, autocommit=True, application_name="campusrush-monitor") as connection,
    ):
        process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT)
        while process.poll() is None:
            counts = connection.execute("""SELECT count(*), count(*) FILTER (WHERE state='active'),
                count(*) FILTER (WHERE application_name='campusrush-api'),
                count(*) FILTER (WHERE application_name='campusrush-api' AND wait_event_type='Lock')
                FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()""").fetchone()
            row = {
                "elapsed_seconds": time.perf_counter() - start,
                "database_connections": counts[0],
                "active_database_connections": counts[1],
                "api_database_connections": counts[2],
                "api_lock_waits": counts[3],
            }
            for label, pid in [("api", api["pid"]), ("postgres", pg_pid), ("loadgen", process.pid)]:
                row.update({f"{label}_{k}": v for k, v in process_samples(pid, tracked).items()})
            rows.append(row)
            time.sleep(0.5)
    metadata["exit_code"] = process.returncode
    metadata["observed_seconds_with_startup_and_shutdown"] = time.perf_counter() - start
    with (directory / "resources.csv").open("w") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    with (directory / "raw_stats.csv").open() as file:
        aggregate = next(row for row in csv.DictReader(file) if row["Name"] == "Aggregated")
    metadata["periodic_csv_aggregate"] = aggregate
    metadata["final_stats"] = json.loads((directory / "final-stats.json").read_text())
    metadata["resource_peaks"] = {
        key: max(row[key] or 0 for row in rows[1:]) for key in rows[0] if key != "elapsed_seconds"
    }
    metadata["business_outcomes"] = json.loads((directory / "business-statuses.json").read_text())
    with psycopg.connect(dsn, autocommit=True) as connection:
        inventory = connection.execute(
            """SELECT s.id, s.capacity, s.remaining,
            count(r.id) FILTER (WHERE r.status='confirmed') AS active
            FROM event_slots s LEFT JOIN reservations r ON r.slot_id=s.id
            WHERE s.event_id=%s GROUP BY s.id ORDER BY s.id""",
            (data["event_id"],),
        ).fetchall()
        duplicate_pairs = connection.execute(
            """SELECT count(*) FROM (
            SELECT r.user_id, r.slot_id FROM reservations r JOIN event_slots s ON s.id=r.slot_id
            WHERE s.event_id=%s AND r.status='confirmed' GROUP BY r.user_id,r.slot_id HAVING count(*)>1
            ) d""",
            (data["event_id"],),
        ).fetchone()[0]
    metadata["inventory"] = [
        {"slot_id": str(row[0]), "capacity": row[1], "remaining": row[2], "active": row[3]}
        for row in inventory
    ]
    metadata["duplicate_active_pairs"] = duplicate_pairs
    metadata["request_counts_reconciled"] = (
        sum(metadata["business_outcomes"]["status_counts"].values())
        == metadata["final_stats"]["requests"]
    )
    metadata["passed"] = (
        process.returncode == 0
        and metadata["final_stats"]["failures"] == 0
        and metadata["request_counts_reconciled"]
        and duplicate_pairs == 0
        and all(row[2] >= 0 and row[2] + row[3] == row[1] for row in inventory)
    )
    (directory / "summary.json").write_text(json.dumps(metadata, indent=2))
    print(
        json.dumps(
            {
                "scenario": scenario,
                "passed": metadata["passed"],
                "final_stats": {
                    k: v
                    for k, v in metadata["final_stats"].items()
                    if k not in {"histogram", "endpoints"}
                },
            }
        ),
        flush=True,
    )
    return 0 if metadata["passed"] else 1


async def prepare():
    result = await provision(users=1000, capacity=100, slots=10, label="locust-baseline")
    await engine.dispose()
    return result


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:28080")
    parser.add_argument("--users", default=50, type=int)
    parser.add_argument("--seconds", default=30, type=int)
    parser.add_argument("--label", help="New result label; existing evidence is never overwritten")
    parser.add_argument("--scenario", choices=["ReadHeavy", "Hotspot", "Mixed"])
    args = parser.parse_args()
    args.label = args.label or datetime.now(UTC).strftime("baseline-%Y%m%dT%H%M%S%fZ")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.label):
        raise SystemExit("Use a label with 1-64 letters, digits, underscores or hyphens")
    if Path("evidence/locust", args.label).exists():
        raise SystemExit("Evidence label already exists; choose a new --label")
    failures = 0
    for scenario in [args.scenario] if args.scenario else ["ReadHeavy", "Hotspot", "Mixed"]:
        data = asyncio.run(prepare())
        failures += bool(run_scenario(args, scenario, data))
    raise SystemExit(1 if failures else 0)
