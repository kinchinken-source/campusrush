"""Run native PostgreSQL binaries from the local extra, confined to work/.

This is a development fallback, never used by the Docker deployment.
"""

import argparse
import importlib.util
import os
import socket
import subprocess
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "work"
DATA = WORK / "pgdata"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop", "status"])
    args = parser.parse_args()
    spec = importlib.util.find_spec("embedded_postgres")
    if not spec:
        raise SystemExit("Install the local extra: pip install -e '.[local]'")
    binary = Path(spec.origin).parent / "pginstall" / "bin"
    values = dotenv_values(ROOT / ".env")
    WORK.mkdir(exist_ok=True)
    if args.action in {"stop", "status"}:
        subprocess.run([str(binary / "pg_ctl"), "-D", str(DATA), args.action], check=True)
        return
    if (DATA / "postmaster.pid").exists():
        subprocess.run([str(binary / "pg_ctl"), "-D", str(DATA), "status"], check=True)
        print("Project PostgreSQL is already running")
        return
    port = int(values.get("DB_PORT", "28432"))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    if not (DATA / "PG_VERSION").exists():
        password_file = WORK / "initdb-password"
        password_file.write_text(values["POSTGRES_PASSWORD"])
        password_file.chmod(0o600)
        try:
            subprocess.run(
                [
                    str(binary / "initdb"),
                    "-D",
                    str(DATA),
                    "--encoding=UTF8",
                    "--locale=C.UTF-8",
                    "--auth-host=scram-sha-256",
                    "--auth-local=scram-sha-256",
                    "-U",
                    values["POSTGRES_USER"],
                    "--pwfile",
                    str(password_file),
                ],
                check=True,
            )
        finally:
            password_file.unlink(missing_ok=True)
        with (DATA / "postgresql.conf").open("a") as config:
            config.write(
                f"\nlisten_addresses = '127.0.0.1'\nport = {port}\nunix_socket_directories = ''\n"
                "max_connections = 100\nshared_buffers = '128MB'\n"
            )
    subprocess.run(
        [str(binary / "pg_ctl"), "-D", str(DATA), "-l", str(WORK / "postgres.log"), "-w", "start"],
        check=True,
    )
    with psycopg.connect(
        host="127.0.0.1",
        port=port,
        user=values["POSTGRES_USER"],
        password=values["POSTGRES_PASSWORD"],
        dbname="postgres",
        autocommit=True,
    ) as connection:
        for database in [values["POSTGRES_DB"], "campusrush_test"]:
            if not connection.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
            ).fetchone():
                connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        print(connection.execute("SELECT version()").fetchone()[0])
    (WORK / "postgres.pid").write_text((DATA / "postmaster.pid").read_text().splitlines()[0])


if __name__ == "__main__":
    if os.geteuid() == 0:
        raise SystemExit("Run as an ordinary user")
    main()
