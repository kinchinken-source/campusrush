"""Create only a new *_test database; never alter an existing database."""

import os

import psycopg
from dotenv import load_dotenv
from psycopg import sql
from sqlalchemy.engine import make_url

load_dotenv()
target = make_url(os.environ["TEST_DATABASE_URL"])
if not target.database or not target.database.endswith("_test"):
    raise SystemExit("TEST_DATABASE_URL database name must end with _test")
dsn = target.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
with psycopg.connect(dsn, autocommit=True) as connection:
    if not connection.execute(
        "SELECT 1 FROM pg_database WHERE datname = %s", (target.database,)
    ).fetchone():
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target.database)))
        print(f"Created {target.database}")
    else:
        print(f"Already exists: {target.database}")
