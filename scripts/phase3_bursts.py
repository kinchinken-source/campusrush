import json
import os
import subprocess
import threading
import time
from collections import Counter

import psycopg

from scripts.burst_client import quantiles
from scripts.phase3_common import DSN, ROOT, cmd, inventory, reset, server_logs, start, stop_api

BASE = ROOT / os.getenv("P3_EXPERIMENT", "evidence/phase3") / "bursts"
BASE.mkdir(parents=True, exist_ok=False)
variants = [
    ("native-one", 1, True, False),
    ("container-one", 1, True, True),
    ("container-four", 4, True, True),
    ("shared-ip-audit", 4, False, True),
    ("without-limiter", 4, False, True),
]
for name, processes, enforce, container in variants:
    out = BASE / name
    out.mkdir()
    stop_api()
    reset()
    start(
        RATE_IP_ENFORCED=str(enforce).lower(),
        RATE_LIMIT_ENABLED="false" if name == "without-limiter" else "true",
        DIAGNOSTICS_ENABLED="true",
        REDIS_NAMESPACE="campusrush:p3:" + name,
    )
    done = threading.Event()
    samples = []

    def sample(done=done, samples=samples):
        with psycopg.connect(DSN, autocommit=True) as c:
            while not done.is_set():
                waits = c.execute(
                    "SELECT state,wait_event_type,wait_event,count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='campusrush-api' GROUP BY 1,2,3"
                ).fetchall()
                samples.append({"ns": time.perf_counter_ns(), "waits": waits})
                done.wait(0.05)

    monitor = threading.Thread(target=sample)
    monitor.start()
    if container:
        client = "campusrush-p3-load-" + name
        cmd(
            [
                "podman",
                "create",
                "--name",
                client,
                "--network",
                "campusrush-p3_default",
                "--cpus",
                "1",
                "--memory",
                "512m",
                "localhost/campusrush-phase3:latest",
                "python",
                "-m",
                "scripts.burst_client",
                "--data",
                "/tmp/data.json",
                "--host",
                "http://api:8000",
                "--processes",
                str(processes),
                "--output",
                "/tmp/result",
            ]
        )
        cmd(["podman", "cp", str(ROOT / "work/phase3/burst-data.json"), client + ":/tmp/data.json"])
        child = subprocess.Popen(
            ["podman", "start", "-a", client],
            stdout=(out / "client.log").open("w"),
            stderr=subprocess.STDOUT,
        )
    else:
        child = subprocess.Popen(
            [
                str(ROOT / ".venv/bin/python"),
                "-m",
                "scripts.burst_client",
                "--data",
                "work/phase3/burst-data.json",
                "--host",
                "http://127.0.0.1:30080",
                "--processes",
                str(processes),
                "--output",
                str(out / "client"),
            ],
            stdout=(out / "client.log").open("w"),
            stderr=subprocess.STDOUT,
            preexec_fn=lambda: os.sched_setaffinity(0, {max(os.sched_getaffinity(0))}),
        )
    resources = []
    while child.poll() is None:
        names = ["campusrush-p3_api_1", "campusrush-p3_db_1", "campusrush-p3_redis_1"] + (
            [client] if container else []
        )
        r = subprocess.run(
            ["podman", "stats", "--no-stream", "--format", "json", *names],
            capture_output=True,
            text=True,
        )
        resources.append({"ns": time.perf_counter_ns(), "raw": r.stdout, "exit_code": r.returncode})
        time.sleep(0.3)
    done.set()
    monitor.join()
    assert child.returncode == 0
    if container:
        cmd(["podman", "cp", client + ":/tmp/result", str(out / "client")])
    rows = [r for f in (out / "client").glob("worker-*.json") for r in json.loads(f.read_text())]
    summary = json.loads((out / "client/summary.json").read_text())
    matched = server_logs(out / "server")
    for row in rows:
        row["server_record"] = matched.get(row.get("request_id"), {})
    summary["server_completion"] = {
        str(status): quantiles(
            [
                r["server_record"]["complete_ms"]
                for r in rows
                if r["status"] == status and "complete_ms" in r["server_record"]
            ]
        )
        for status in [201, 409, 429, 503]
    }
    summary["matched_server_records"] = sum(bool(r["server_record"]) for r in rows)
    summary["rejection_dimensions"] = dict(
        Counter(",".join(r.get("dimensions", [])) for r in rows if r["status"] == 429)
    )
    summary["inventory"] = inventory()
    assert summary["inventory"]["conserved"]
    summary["client_environment"] = {
        "container": container,
        "cpu_quota": 1,
        "memory_bytes": 536870912 if container else None,
        "processes": processes,
        "server_event_loop_shared": False,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    (out / "requests.json").write_text(json.dumps(rows, indent=2))
    (out / "pg-waits.json").write_text(json.dumps(samples))
    (out / "resources.json").write_text(json.dumps(resources))
    print(
        name,
        json.dumps(
            {k: v for k, v in summary.items() if k not in ["latencies", "server_completion"]}
        ),
        flush=True,
    )
