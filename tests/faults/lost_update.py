"""Deliberately broken code, isolated to throwaway tables in campusrush_test.

Never imported by the application. A barrier makes the stale reads reproducible.
Both variants use the same users, capacity and concurrent database connections.
"""

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg import sql
from sqlalchemy.engine import make_url


async def experiment(dsn, safe, users=20, capacity=1):
    schema = f"race_{uuid.uuid4().hex}"
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as connection:
        await connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        await connection.execute(
            sql.SQL(
                "CREATE TABLE {}.stock (id int primary key, remaining int check(remaining >= 0))"
            ).format(sql.Identifier(schema))
        )
        await connection.execute(
            sql.SQL("CREATE TABLE {}.bookings (user_id int primary key)").format(
                sql.Identifier(schema)
            )
        )
        await connection.execute(
            sql.SQL("INSERT INTO {}.stock VALUES (1, %s)").format(sql.Identifier(schema)),
            (capacity,),
        )
    barrier = asyncio.Barrier(users)

    async def attempt(user):
        async with await psycopg.AsyncConnection.connect(dsn) as connection:
            await connection.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
            )
            if safe:
                await barrier.wait()
                result = await connection.execute(
                    "UPDATE stock SET remaining = remaining - 1 WHERE id = 1 AND remaining > 0 RETURNING id"
                )
                accepted = await result.fetchone() is not None
            else:
                result = await connection.execute("SELECT remaining FROM stock WHERE id = 1")
                old = (await result.fetchone())[0]
                await barrier.wait()
                accepted = old > 0
                if accepted:
                    # WRONG: all transactions overwrite the same old value.
                    await connection.execute(
                        "UPDATE stock SET remaining = %s WHERE id = 1", (old - 1,)
                    )
            if accepted:
                await connection.execute("INSERT INTO bookings VALUES (%s)", (user,))
            return accepted

    start = time.perf_counter()
    try:
        results = await asyncio.gather(*(attempt(i) for i in range(users)))
        async with await psycopg.AsyncConnection.connect(dsn) as connection:
            remaining = (
                await (
                    await connection.execute(
                        sql.SQL("SELECT remaining FROM {}.stock").format(sql.Identifier(schema))
                    )
                ).fetchone()
            )[0]
            active = (
                await (
                    await connection.execute(
                        sql.SQL("SELECT count(*) FROM {}.bookings").format(sql.Identifier(schema))
                    )
                ).fetchone()
            )[0]
        return {
            "implementation": "conditional_update" if safe else "unsafe_read_modify_write",
            "users": users,
            "capacity": capacity,
            "accepted": sum(results),
            "rejected": users - sum(results),
            "remaining": remaining,
            "active": active,
            "conserved": remaining + active == capacity,
            "elapsed_seconds": time.perf_counter() - start,
        }
    finally:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as connection:
            await connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


async def main():
    load_dotenv()
    url = make_url(os.environ["TEST_DATABASE_URL"])
    if url.database != "campusrush_test":
        raise SystemExit("Fault demo only runs in campusrush_test")
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    results = [await experiment(dsn, False), await experiment(dsn, True)]
    assert results[0]["accepted"] == 20 and not results[0]["conserved"]
    assert results[1]["accepted"] == 1 and results[1]["conserved"]
    return {"recorded_at": datetime.now(UTC).isoformat(), "results": results}


if __name__ == "__main__":
    result = asyncio.run(main())
    Path("evidence/race-comparison.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
