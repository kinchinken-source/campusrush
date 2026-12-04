"""Real HTTP, Compose and PostgreSQL acceptance in the disposable Phase 4 stack."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from scripts.phase4_tools import ROOT, Stack, metrics, save, wait_for

READY = "/api/v1/health/ready"
BOOK = "/api/v1/reservations"


def smoke(stack, out):
    data = stack.provision(2, 5)
    user = data["users"][0]
    slot = data["slot_ids"][0]
    observations = []
    auth = {"Authorization": "Bearer " + user["token"]}
    keep = {"Idempotency-Key": "phase4-deployment-same-key", **auth}

    def record(r):
        row = {
            "status": r.status_code,
            "instance": r.headers.get("x-test-instance"),
            "client_ip": r.headers.get("x-test-client-ip"),
            "request_id": r.headers.get("x-request-id"),
            "replayed": r.headers.get("idempotency-replayed"),
            "retry_after": r.headers.get("retry-after"),
        }
        observations.append(row)
        return row

    with httpx.Client(base_url=stack.url, timeout=8, trust_env=False) as client:
        who = [client.get("/api/v1/users/me", headers=auth) for _ in range(10)]
        assert all(r.status_code == 200 and r.json()["id"] == user["id"] for r in who)
        assert {record(r)["instance"] for r in who} == {"api1", "api2"}
        ips = [
            record(client.get(READY, headers={"X-Forwarded-For": ip}))["client_ip"]
            for ip in ("198.51.100.11", "203.0.113.47")
        ]
        assert ips[0] == ips[1] and ips[0] not in (None, "198.51.100.11", "203.0.113.47")
        direct = stack.exec(
            "api2",
            "python",
            "-c",
            "import httpx; r=httpx.get('http://api1:8000/api/v1/health/ready', "
            "headers={'X-Forwarded-For':'198.51.100.11'}, trust_env=False); print(r.headers['x-test-client-ip'])",
        ).strip()
        assert direct != "198.51.100.11" and direct
        bridged_ips = [
            stack.exec(
                source,
                "python",
                "-c",
                "import httpx; r=httpx.get('http://nginx:8080/api/v1/health/ready', "
                "headers={'X-Forwarded-For':'198.51.100.11'}, trust_env=False); "
                "print(r.headers['x-test-client-ip'])",
            ).strip()
            for source in ("api1", "api2")
        ]
        assert len(set(bridged_ips)) == 2 and "198.51.100.11" not in bridged_ips
        attempts = [client.post(BOOK, json={"slot_id": slot}, headers=keep) for _ in range(21)]
        assert Counter(r.status_code for r in attempts) == {201: 20, 429: 1}
        first = attempts[0].json()["id"]
        assert {r.json()["id"] for r in attempts[:20]} == {first}
        assert sum(r.headers.get("idempotency-replayed") == "false" for r in attempts) == 1
        assert {record(r)["instance"] for r in attempts} == {"api1", "api2"}
        assert attempts[-1].json()["error"]["dimensions"] == ["user"]
        stock = stack.inventory(slot)
        assert stock == {
            "capacity": 5,
            "remaining": 4,
            "active": 1,
            "duplicates": 0,
            "conserved": True,
        }

    events = []

    def probe():
        with httpx.Client(base_url=stack.url, timeout=4, trust_env=False) as client:
            while not done.is_set():
                tick = time.monotonic()
                try:
                    r = client.get(READY)
                    events.append([tick, r.status_code, r.headers.get("x-test-instance")])
                except httpx.HTTPError as exc:
                    events.append([tick, 0, type(exc).__name__])
                done.wait(0.08)

    done = threading.Event()
    old_id = stack.container("api1")
    with ThreadPoolExecutor(max_workers=1) as ex:
        future = ex.submit(probe)
        try:
            stopped_at = time.monotonic()
            stack.run("stop", "-t", "1", old_id)
            wait_for(
                lambda: sum(r[1:] == [200, "api2"] for r in events if r[0] >= stopped_at) >= 10
            )
            recovered_at = time.monotonic()
            stack.run("start", old_id)
            wait_for(lambda: any(r[0] >= recovered_at and r[1:] == [200, "api1"] for r in events))
        finally:
            done.set()
            future.result(timeout=8)
            save(
                out / "failover.json",
                {
                    "stop_started": stopped_at,
                    "start_invoked": locals().get("recovered_at"),
                    "probes": events,
                },
            )

    stack.compose("up", "-d", "--no-deps", "--force-recreate", "api1")
    new_id = stack.container("api1")
    assert new_id != old_id

    def survived():
        try:
            r = httpx.get(
                stack.url + "/api/v1/reservations", headers=auth, timeout=3, trust_env=False
            )
            return (
                r.status_code == 200
                and r.headers.get("x-test-instance") == "api1"
                and any(row["id"] == first for row in r.json())
            )
        except httpx.HTTPError:
            return False

    assert wait_for(survived) and stack.inventory(slot) == stock
    save(
        out / "smoke.json",
        {
            "jwt_instances": ["api1", "api2"],
            "spoof_test_ip": ips,
            "direct_client_ip": direct,
            "bridged_client_ips": bridged_ips,
            "observations": observations,
            "record": first,
            "inventory": stock,
            "old_api1_container": old_id,
            "new_api1_container": new_id,
            "rebuild_persisted": True,
        },
    )


def burst(stack, out):
    data = stack.provision(1000, 100, slots=10)
    resources = []
    stopped = threading.Event()

    def sample_pg():
        while not stopped.is_set():
            resources.append({"monotonic_s": time.monotonic(), "pg": stack.pg_sample()})
            stopped.wait(0.15)

    def sample_cpu():
        while not stopped.is_set():
            resources.append(
                {
                    "monotonic_s": time.monotonic(),
                    "stats": stack.stats(["api1", "api2", "nginx", "db", "redis"]),
                }
            )
            stopped.wait(0.4)

    (ROOT / "work").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "work") as tmp, ThreadPoolExecutor(2) as ex:
        fixture = Path(tmp) / "data.json"
        fixture.write_text(json.dumps(data))
        pg, cpu = ex.submit(sample_pg), ex.submit(sample_cpu)
        try:
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.burst_client",
                    "--host",
                    stack.url,
                    "--data",
                    str(fixture),
                    "--processes",
                    "4",
                    "--output",
                    str(out / "client"),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                timeout=110,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            (out / "client.log").write_text(r.stdout + r.stderr)
            r.check_returncode()
        finally:
            stopped.set()
            pg.result()
            cpu.result()
            save(out / "resources.json", resources)
    rows = [r for f in (out / "client").glob("worker-*.json") for r in json.loads(f.read_text())]
    raw = json.loads((out / "client/summary.json").read_text())
    result = metrics(rows, raw["elapsed_s"])
    result["inventory"] = stack.inventory(data["slot_ids"][0])
    result["observed_pg_client_connections_peak"] = max(
        sum(x["count"] for x in s["pg"]) for s in resources if "pg" in s
    )
    result["observed_api_pg_connections_peak"] = max(
        sum(x["count"] for x in s["pg"] if x["application_name"] == "campusrush-api")
        for s in resources
        if "pg" in s
    )
    result["policy"] = {"ip_enforced": False, "users": 1000, "slot_capacity": 100}
    save(out / "burst.json", result)
    assert result["status"]["201"] == 100 and len({r["user_id"] for r in rows}) == 1000
    assert result["inventory"] == {
        "capacity": 100,
        "remaining": 0,
        "active": 100,
        "duplicates": 0,
        "conserved": True,
    }
    assert {"api1", "api2"} <= result["instances"].keys()
    assert result["status"].get("429", 0) == 0
    assert result["observed_api_pg_connections_peak"] <= 60


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("a", "b"), default="a")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    stack = Stack(args.mode)
    try:
        smoke(stack, out)
        if not args.smoke_only:
            burst(stack, out)
    finally:
        for service in ("nginx", "api1", "api2", "migrate"):
            r = stack.run("logs", stack.container(service), check=False)
            (out / (service + ".log")).write_text(r.stdout + r.stderr)


if __name__ == "__main__":
    main()
