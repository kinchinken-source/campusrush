"""Create distinct benchmark data, without deleting or resetting existing data."""

import uuid
from datetime import UTC, datetime, timedelta

from app.db import session_factory
from app.models import Event, EventSlot, User
from app.security import make_token, password_hasher


async def provision(users=1000, capacity=100, slots=1, label="benchmark"):
    run = uuid.uuid4().hex
    password_hash = password_hasher.hash(uuid.uuid4().hex)
    async with session_factory() as session, session.begin():
        accounts = [
            User(username=f"bench_{run}_{i}", password_hash=password_hash) for i in range(users)
        ]
        session.add_all(accounts)
        await session.flush()
        # Provision through a local administrative script, outside timed HTTP work.
        event = Event(title=f"{label} {run}", created_by=accounts[0].id)
        session.add(event)
        await session.flush()
        start = datetime.now(UTC) + timedelta(days=7)
        event_slots = [
            EventSlot(
                event_id=event.id,
                starts_at=start + timedelta(hours=i * 2),
                ends_at=start + timedelta(hours=i * 2 + 1),
                capacity=capacity,
                remaining=capacity,
            )
            for i in range(slots)
        ]
        session.add_all(event_slots)
        await session.flush()
    return {
        "run_id": run,
        "event_id": str(event.id),
        "slot_ids": [str(s.id) for s in event_slots],
        "capacity_per_slot": capacity,
        "users": [{"id": str(u.id), "token": make_token(u.id)} for u in accounts],
    }
