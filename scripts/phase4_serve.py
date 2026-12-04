"""Bind the API port only after the mounted image's migration heads are present."""

import os
import sys
import time

import psycopg
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

from app.config import get_settings


def wait_for_schema():
    expected = set(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())
    url = make_url(get_settings().database_url).set(drivername="postgresql")
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(
                url.render_as_string(hide_password=False),
                autocommit=True,
                connect_timeout=3,
                options="-c default_transaction_read_only=on -c statement_timeout=3000",
            ) as db:
                current = {row[0] for row in db.execute("SELECT version_num FROM alembic_version")}
            if current == expected:
                print("Database schema ready: " + ", ".join(sorted(current)), flush=True)
                return
        except (
            psycopg.OperationalError,
            psycopg.errors.UndefinedTable,
            psycopg.errors.QueryCanceled,
        ):
            pass
        time.sleep(0.5)
    raise SystemExit("Database did not reach the migration revision expected by this image")


if __name__ == "__main__":
    wait_for_schema()
    os.execv(sys.executable, [sys.executable, "-m", "uvicorn", *sys.argv[1:]])
