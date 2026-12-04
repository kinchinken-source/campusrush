"""Start only CampusRush P3, using the reviewed standard profile."""

import subprocess
import time
import urllib.request

from scripts.phase3_common import BASE, COMPOSE

subprocess.run(COMPOSE + ["up", "--build", "-d"], env=BASE, check=True)
for _ in range(200):
    try:
        urllib.request.urlopen("http://127.0.0.1:30080/api/v1/health/ready", timeout=1)
        break
    except OSError:
        time.sleep(0.1)
else:
    raise SystemExit("P3 API not ready; inspect this project logs")
subprocess.run(
    ["podman", "exec", "campusrush-p3_api_1", "python", "-m", "scripts.seed"], check=True
)
print("CampusRush P3: http://127.0.0.1:30080/docs")
