"""Leave the tested balanced profile running, with diagnostics disabled."""

import os
import subprocess
import time
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parents[1]
env = {
    **os.environ,
    "DB_PORT": "29432",
    "API_PORT": "29080",
    "REDIS_PORT": "29379",
    "CACHE_ENABLED": "true",
    "RATE_LIMIT_ENABLED": "true",
    "OPTIMIZED_HTTP": "false",
    "REDIS_CONNECT_TIMEOUT": "2",
    "REDIS_OPERATION_TIMEOUT": "2",
    "DIAGNOSTICS_ENABLED": "false",
    "REDIS_NAMESPACE": "campusrush:demo",
}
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
    raise RuntimeError("API not ready")
subprocess.run(
    ["podman", "exec", "campusrush-p2_api_1", "python", "-m", "scripts.seed"], check=True
)
with (root / "evidence/phase2/container-demo-balanced.json").open("w") as f:
    subprocess.run(
        [
            "podman",
            "exec",
            "campusrush-p2_api_1",
            "python",
            "-m",
            "scripts.demo",
            "--host",
            "http://127.0.0.1:8000",
        ],
        stdout=f,
        stderr=subprocess.STDOUT,
        check=True,
    )
(root / "docs/openapi-phase2.json").write_bytes(
    urllib.request.urlopen("http://127.0.0.1:29080/openapi.json").read()
)
