"""Start/stop only this project's local API, preserving PID creation time."""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "work" / "api-process.json"


def owned_process():
    if not STATE.exists():
        return None
    metadata = json.loads(STATE.read_text())
    try:
        process = psutil.Process(metadata["pid"])
        if process.create_time() != metadata["create_time"] or Path(process.cwd()) != ROOT:
            raise SystemExit("PID identity changed; refusing to signal")
        if "app.main:app" not in process.cmdline():
            raise SystemExit("Unexpected process command; refusing to signal")
        return process
    except psutil.NoSuchProcess:
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop", "status"])
    parser.add_argument("--port", default=28080, type=int)
    parser.add_argument("--workers", default=2, type=int)
    args = parser.parse_args()
    process = owned_process()
    if args.action == "status":
        print({"running": process is not None, "pid": process.pid if process else None})
        return
    if args.action == "stop":
        if process:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=15)
        STATE.unlink(missing_ok=True)
        print("Project API stopped")
        return
    if process:
        print(f"Project API already running pid={process.pid}")
        return
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", args.port))
    (ROOT / "work").mkdir(exist_ok=True)
    with (ROOT / "work" / "api.log").open("a") as output:
        child = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--workers",
                str(args.workers),
                "--no-proxy-headers",
                "--no-access-log",
            ],
            cwd=ROOT,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    metadata = {
        "pid": child.pid,
        "create_time": psutil.Process(child.pid).create_time(),
        "workers": args.workers,
        "port": args.port,
    }
    STATE.write_text(json.dumps(metadata, indent=2))
    for _ in range(100):
        if child.poll() is not None:
            raise SystemExit("API exited; see work/api.log")
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{args.port}/api/v1/health/ready", timeout=1
            ) as response:
                if response.status == 200:
                    print(
                        f"API ready at http://127.0.0.1:{args.port}/docs (workers={args.workers}, pid={child.pid})"
                    )
                    return
        except OSError:
            time.sleep(0.1)
    raise SystemExit("API readiness timed out; see work/api.log")


if __name__ == "__main__":
    main()
