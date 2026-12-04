"""Helpers for disposable Phase 4 container experiments."""

import json
import os
import subprocess
import time
from collections import Counter
from pathlib import Path

from scripts.burst_client import quantiles

ROOT = Path(__file__).resolve().parents[1]


class Stack:
    def __init__(self, mode):
        if mode not in ("a", "b"):
            raise ValueError(mode)
        self.mode = mode
        self.project = "campusrush-p4" + mode
        self.engine = os.getenv("P4_ENGINE", "docker")
        self.url = "http://127.0.0.1:" + os.getenv("P4_PORT", "31080" if mode == "a" else "32080")

    def run(self, *args, check=True):
        return subprocess.run(
            [self.engine, *args], capture_output=True, text=True, check=check, timeout=120
        )

    def compose(self, *args):
        return subprocess.run(
            [str(ROOT / "scripts/phase4ctl"), self.mode, *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=240,
        )

    def container(self, service):
        rows = self.run(
            "ps",
            "-a",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={self.project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ).stdout.split()
        if len(rows) != 1:
            raise RuntimeError(f"Expected one {self.project}/{service} container, got {len(rows)}")
        return rows[0]

    def exec(self, service, *args):
        return self.run("exec", self.container(service), *args).stdout

    def sql(self, query):
        return self.exec(
            "db",
            "sh",
            "-ec",
            'exec psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
            "psql",
            query,
        ).strip()

    def provision(self, users, capacity, slots=1):
        # Fixture JWTs reside in memory and in private work files only.
        return json.loads(
            self.exec(
                "api1",
                "python",
                "-c",
                "import asyncio,json; from scripts.workload_data import provision; "
                f"print(json.dumps(asyncio.run(provision({users}, {capacity}, {slots}, 'phase4'))))",
            )
        )

    def inventory(self, slot):
        stock = json.loads(
            self.sql(f"""
            SELECT json_build_object('capacity', s.capacity, 'remaining', s.remaining,
              'active', count(r.id) FILTER (WHERE r.status='confirmed'))
            FROM event_slots s LEFT JOIN reservations r ON r.slot_id=s.id
            WHERE s.id='{slot}' GROUP BY s.id
        """)
        )
        stock["duplicates"] = int(
            self.sql(f"""
            SELECT count(*) FROM (
              SELECT user_id FROM reservations WHERE slot_id='{slot}' AND status='confirmed'
              GROUP BY user_id HAVING count(*) > 1
            ) AS duplicates
        """)
        )
        stock["conserved"] = stock["remaining"] + stock["active"] == stock["capacity"]
        return stock

    def pg_sample(self):
        return json.loads(
            self.sql("""
          SELECT coalesce(json_agg(t),'[]'::json) FROM (
            SELECT application_name, state, wait_event_type, wait_event, count(*) AS count
            FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid()
            GROUP BY 1,2,3,4
          ) t
        """)
        )

    def stats(self, services):
        containers = [self.container(s) for s in services]
        options = ["--format", "json"] if self.engine == "podman" else ["--format", "{{json .}}"]
        r = self.run("stats", "--no-stream", *options, *containers, check=False)
        result = {"exit": r.returncode, "stderr": r.stderr}
        if r.returncode == 0:
            result["containers"] = (
                json.loads(r.stdout)
                if self.engine == "podman"
                else [json.loads(line) for line in r.stdout.splitlines()]
            )
        return result


def wait_for(fn, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(0.2)
    raise TimeoutError(f"Condition timed out: {fn.__name__}")


def save(path, data):
    Path(path).write_text(json.dumps(data, indent=2) + "\n")


def metrics(rows, elapsed):
    counts = Counter(str(r["status"]) for r in rows)
    return {
        "elapsed_s": elapsed,
        "attempts": len(rows),
        "status": dict(counts),
        "codes": dict(Counter(r["code"] for r in rows if r.get("code"))),
        "timeouts": sum("Timeout" in r.get("exception", "") for r in rows),
        "new_reservations_per_second": counts["201"] / elapsed,
        "client_ms": quantiles([r["client_ms"] for r in rows]),
        "by_status_ms": {
            code: quantiles([r["client_ms"] for r in rows if str(r["status"]) == code])
            for code in sorted(set(counts) | {"201", "409", "429", "503", "0"})
        },
        "instances": dict(Counter(r.get("instance") or "none" for r in rows)),
    }
