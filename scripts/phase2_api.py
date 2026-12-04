"""Start a separate benchmark API; never stop the first-phase service."""

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import psutil
import psycopg
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
config = dotenv_values(ROOT / ".env")
url = make_url(config["DATABASE_URL"])
bench = url.set(database="campusrush_phase2").render_as_string(hide_password=False)
command = sys.argv[1] if len(sys.argv) > 1 else "start"
state = ROOT / "work/phase2/api.json"
if command == "init":
    with psycopg.connect(
        url.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False),
        autocommit=True,
    ) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname='campusrush_phase2'").fetchone():
            c.execute("CREATE DATABASE campusrush_phase2")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": bench},
        check=True,
    )
    sys.exit()
if command == "stop":
    if state.exists():
        meta = json.loads(state.read_text())
        try:
            p = psutil.Process(meta["pid"])
            assert p.create_time() == meta["create_time"] and Path(p.cwd()) == ROOT
            p.terminate()
            p.wait(15)
        except psutil.NoSuchProcess:
            pass
        state.unlink()
    sys.exit()
if state.exists():
    raise SystemExit("Stop the benchmark API first")
# Stop only an earlier diagnostic launcher at the exact project directory/port.
for p in psutil.process_iter(["cmdline", "cwd"]):
    try:
        cmd = p.info["cmdline"] or []
        if p.info["cwd"] == str(ROOT) and "app.main:app" in cmd and "28081" in cmd:
            p.terminate()
            p.wait(15)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
log = open(ROOT / "work/phase2/api.log", "a")
child = subprocess.Popen(
    [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        "28081",
        "--workers",
        "2",
        "--no-access-log",
    ],
    env={**os.environ, "DATABASE_URL": bench},
    stdout=log,
    stderr=subprocess.STDOUT,
    start_new_session=True,
    cwd=ROOT,
)
state.write_text(
    json.dumps(
        {
            "pid": child.pid,
            "create_time": psutil.Process(child.pid).create_time(),
            "workers": 2,
            "port": 28081,
        }
    )
)
for _ in range(200):
    try:
        urllib.request.urlopen("http://127.0.0.1:28081/api/v1/health/ready", timeout=1)
        print("Benchmark API ready")
        break
    except OSError:
        time.sleep(0.1)
else:
    raise SystemExit("See work/phase2/api.log")
