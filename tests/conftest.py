import asyncio
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.engine import make_url

load_dotenv()
test_url = os.environ.get("TEST_DATABASE_URL")
if not test_url or make_url(test_url).database != "campusrush_test":
    raise RuntimeError("Tests require the dedicated campusrush_test PostgreSQL database")
if test_url == os.environ.get("DATABASE_URL"):
    raise RuntimeError("Test and application database URLs must differ")
os.environ["DATABASE_URL"] = test_url

from app.db import engine, session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Event, EventSlot, User  # noqa: E402
from app.security import make_token, password_hasher  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrate():
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)


@pytest_asyncio.fixture(autouse=True)
async def clean_database(migrate):
    async with engine.begin() as connection:
        assert connection.dialect.name == "postgresql"
        await connection.execute(
            text("TRUNCATE idempotency_records, reservations, event_slots, events, users")
        )
    yield


@pytest_asyncio.fixture(scope="session", autouse=True)
async def dispose_engine():
    yield
    await engine.dispose()


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture(scope="session")
def hashed_password():
    return password_hasher.hash("test-password-long-enough")


@pytest_asyncio.fixture
async def setup_data(hashed_password):
    async def create(capacity=3, count=3, starts_at=None):
        async with session_factory() as session, session.begin():
            users = [
                User(
                    username=f"u_{uuid.uuid4().hex}",
                    password_hash=hashed_password,
                    role="admin" if i == 0 else "user",
                )
                for i in range(count)
            ]
            session.add_all(users)
            await session.flush()
            event = Event(title="Test Event", created_by=users[0].id)
            session.add(event)
            await session.flush()
            start = starts_at or datetime.now(UTC) + timedelta(days=1)
            slot = EventSlot(
                event_id=event.id,
                starts_at=start,
                ends_at=start + timedelta(hours=1),
                capacity=capacity,
                remaining=capacity,
            )
            session.add(slot)
            await session.flush()
        return users, event, slot

    return create


def auth(user, key="request-1"):
    return {"Authorization": f"Bearer {make_token(user.id)}", "Idempotency-Key": key}


async def book(client, user, slot, key="request-1"):
    return await client.post(
        "/api/v1/reservations", json={"slot_id": str(slot.id)}, headers=auth(user, key)
    )


async def assert_inventory(slot_id, capacity, expected_active=None):
    async with engine.connect() as connection:
        result = (
            await connection.execute(
                text("""
            SELECT s.remaining, count(r.id) FILTER (WHERE r.status = 'confirmed') AS active
            FROM event_slots s LEFT JOIN reservations r ON r.slot_id = s.id
            WHERE s.id = :id GROUP BY s.id
        """),
                {"id": slot_id},
            )
        ).one()
        duplicate = await connection.scalar(
            text("""
            SELECT count(*) FROM (
              SELECT user_id, slot_id FROM reservations WHERE status = 'confirmed'
              GROUP BY user_id, slot_id HAVING count(*) > 1
            ) d
        """)
        )
    assert 0 <= result.remaining <= capacity
    assert result.remaining + result.active == capacity
    assert duplicate == 0
    if expected_active is not None:
        assert result.active == expected_active
    return result


async def gather_limited(coroutines, limit=50):
    semaphore = asyncio.Semaphore(limit)

    async def run(coro):
        async with semaphore:
            return await coro

    return await asyncio.gather(*(run(c) for c in coroutines))
