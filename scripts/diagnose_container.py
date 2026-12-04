import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine import make_url

root = Path(__file__).resolve().parents[1]
cfg = dotenv_values(root / ".env")
env = {
    **os.environ,
    "DB_PORT": "29432",
    "API_PORT": "29080",
    "REDIS_PORT": "29379",
    "DIAGNOSTICS_ENABLED": "true",
    "CACHE_ENABLED": "false",
    "RATE_LIMIT_ENABLED": "false",
    "OPTIMIZED_HTTP": "false",
}
if os.getenv("ADMISSION_DIAG"):
    env.update({"CACHE_ENABLED": "true", "RATE_LIMIT_ENABLED": "true", "OPTIMIZED_HTTP": "true"})
subprocess.run(
    [
        str(root / ".venv/bin/podman-compose"),
        "-p",
        "campusrush-p2",
        "up",
        "-d",
        "--no-deps",
        "--force-recreate",
        "api",
    ],
    env=env,
    check=True,
)
for _ in range(200):
    try:
        urllib.request.urlopen("http://127.0.0.1:29080/api/v1/health/ready", timeout=1)
        break
    except OSError:
        time.sleep(0.1)
else:
    raise RuntimeError("API startup failed")
pid = subprocess.check_output(
    ["podman", "inspect", "--format", "{{.State.Pid}}", "campusrush-p2_api_1"], text=True
).strip()
env.update(
    {
        "DIAG_API_PID": pid,
        "DIAG_DATABASE_URL": make_url(cfg["DATABASE_URL"])
        .set(port=29432)
        .render_as_string(hide_password=False),
        "DIAG_HOST": "http://127.0.0.1:29080",
        "DIAG_COLD_ONLY": "true",
        "DIAG_OUTPUT": os.getenv("DIAG_OUTPUT", "evidence/phase2/diagnostic-isolated.json"),
    }
)
subprocess.run([sys.executable, "-m", "scripts.diagnose"], env=env, check=True)
