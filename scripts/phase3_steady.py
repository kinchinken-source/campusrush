import asyncio
import json
import os
import subprocess
import threading
import time
from collections import Counter

import httpx
import psycopg
import redis

from scripts.phase3_common import (
    BASE,
    COMPOSE,
    DSN,
    ROOT,
    cmd,
    inventory,
    reset,
    server_logs,
    start,
    stop_api,
)

BASE_OUT = ROOT / os.getenv("P3_EXPERIMENT", "evidence/phase3") / "steady"
BASE_OUT.mkdir(parents=True, exist_ok=False)
data = json.loads((ROOT / "work/phase3/fixture.json").read_text())


async def burst(path):
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:30080", trust_env=False, timeout=20
    ) as c:
        replies = await asyncio.gather(*(c.get(path) for _ in range(50)))
    return {
        "statuses": dict(Counter(r.status_code for r in replies)),
        "cache": dict(Counter(r.headers.get("x-cache-result") for r in replies)),
    }


for budget in [0.5, 2]:
    out = BASE_OUT / str(budget)
    out.mkdir()
    stop_api()
    cmd(COMPOSE + ["up", "-d", "--no-deps", "--force-recreate", "redis"], env=BASE)
    r = redis.Redis(port=30379, decode_responses=True)
    for _ in range(50):
        try:
            r.ping()
            break
        except redis.RedisError:
            time.sleep(0.1)
    reset()
    start(
        REDIS_CONNECT_TIMEOUT=budget,
        REDIS_OPERATION_TIMEOUT=budget,
        DIAGNOSTICS_ENABLED="true",
        REDIS_NAMESPACE="campusrush:p3:steady",
    )
    path = f"/api/v1/events/{data['event_id']}"
    cold = asyncio.run(burst(path))
    stats_cold = r.hgetall("campusrush:p3:steady:stats")
    hot = asyncio.run(burst(path))
    ttl = r.pttl(f"campusrush:p3:steady:event:{data['event_id']}:v0")
    time.sleep(ttl / 1000 + 0.2)
    expired = asyncio.run(burst(path))
    stats_expired = r.hgetall("campusrush:p3:steady:stats")
    (out / "cache-bursts.json").write_text(
        json.dumps(
            {
                "cold": cold,
                "hot": hot,
                "observed_ttl_ms": ttl,
                "expired": expired,
                "stats_cold": stats_cold,
                "stats_after_expiry": stats_expired,
            },
            indent=2,
        )
    )
    env = {**os.environ, "P3_DATA": str(ROOT / "work/phase3/fixture.json"), "P3_OUT": str(out)}
    args = [
        str(ROOT / ".venv/bin/python"),
        "-m",
        "locust",
        "-f",
        "loadtests/longsteady.py",
        "Sustained",
        "--headless",
        "--host",
        "http://127.0.0.1:30080",
        "--users",
        "50",
        "--spawn-rate",
        "50",
        "--run-time",
        "240s",
        "--stop-timeout",
        "20",
        "--csv",
        str(out / "raw"),
        "--csv-full-history",
        "--html",
        str(out / "report.html"),
    ]
    child = subprocess.Popen(
        args,
        env=env,
        stdout=(out / "console.log").open("w"),
        stderr=subprocess.STDOUT,
        preexec_fn=lambda: os.sched_setaffinity(0, {max(os.sched_getaffinity(0))}),
    )
    while not (out / "started.json").exists():
        if child.poll() is not None:
            raise RuntimeError("Locust exited early")
        time.sleep(0.1)
    epoch = json.loads((out / "started.json").read_text())["epoch"]
    events = []
    samples = []
    done = threading.Event()

    def monitor(done=done, samples=samples, epoch=epoch):
        with psycopg.connect(DSN, autocommit=True) as c:
            while not done.is_set():
                waits = c.execute(
                    "SELECT state,wait_event_type,wait_event,count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='campusrush-api' GROUP BY 1,2,3"
                ).fetchall()
                samples.append({"t": time.time() - epoch, "waits": waits})
                done.wait(0.2)

    thread = threading.Thread(target=monitor)
    thread.start()
    completed = set()
    resources = []
    schedule = [
        (80, "update-healthy"),
        (100, "restart"),
        (120, "pause"),
        (130, "update-paused"),
        (140, "unpause"),
        (150, "stop"),
        (195, "recover"),
    ]
    try:
        with httpx.Client(base_url="http://127.0.0.1:30080", trust_env=False, timeout=20) as c:
            while child.poll() is None:
                elapsed = time.time() - epoch
                for at, action in schedule:
                    if elapsed >= at and action not in completed:
                        begin = time.time()
                        event = {"scheduled_s": at, "start_s": begin - epoch, "action": action}
                        if action.startswith("update"):
                            response = c.patch(
                                path,
                                json={"title": action},
                                headers={"Authorization": f"Bearer {data['users'][0]['token']}"},
                            )
                            event.update(status=response.status_code, body=response.json())
                        elif action == "restart":
                            cmd(["podman", "restart", "campusrush-p3_redis_1"])
                        elif action == "pause":
                            cmd(["podman", "pause", "campusrush-p3_redis_1"])
                        elif action == "unpause":
                            cmd(["podman", "unpause", "campusrush-p3_redis_1"])
                        elif action == "stop":
                            cmd(["podman", "stop", "-t", "1", "campusrush-p3_redis_1"])
                        elif action == "recover":
                            cmd(["podman", "start", "campusrush-p3_redis_1"])
                        event["end_s"] = time.time() - epoch
                        events.append(event)
                        completed.add(action)
                        print(budget, event, flush=True)
                sample = subprocess.run(
                    [
                        "podman",
                        "stats",
                        "--no-stream",
                        "--format",
                        "json",
                        "campusrush-p3_api_1",
                        "campusrush-p3_db_1",
                        "campusrush-p3_redis_1",
                    ],
                    capture_output=True,
                    text=True,
                )
                resources.append(
                    {"t": time.time() - epoch, "raw": sample.stdout, "exit_code": sample.returncode}
                )
                time.sleep(0.3)
    finally:
        done.set()
        thread.join()
        subprocess.run(["podman", "unpause", "campusrush-p3_redis_1"], capture_output=True)
        subprocess.run(["podman", "start", "campusrush-p3_redis_1"], capture_output=True)
    (out / "timeline.json").write_text(json.dumps(events, indent=2))
    (out / "pg-waits.json").write_text(json.dumps(samples))
    (out / "resources.json").write_text(json.dumps(resources))
    server_logs(out / "server")
    result = {
        "budget": budget,
        "duration_s": 240,
        "users": 50,
        "command": args,
        "exit_code": child.returncode,
        "inventory": inventory(),
        "redis_config_save": r.config_get("save"),
        "final": json.loads((out / "final.json").read_text()),
    }
    assert result["inventory"]["conserved"]
    (out / "summary.json").write_text(json.dumps(result, indent=2))
    print(budget, result["final"], flush=True)
