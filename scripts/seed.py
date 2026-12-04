"""Idempotently bootstrap an admin and one demo event; never change stock on rerun."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import select

from app.db import engine, session_factory
from app.models import Event, EventSlot, User
from app.security import password_hasher


async def main():
    load_dotenv()
    async with session_factory() as session, session.begin():
        username = os.environ.get("ADMIN_USERNAME", "admin")
        password = os.environ.get("ADMIN_PASSWORD")
        if not password or len(password) < 12:
            raise SystemExit("Set ADMIN_PASSWORD with at least 12 characters")
        admin = await session.scalar(select(User).where(User.username == username))
        if admin is None:
            admin = User(
                username=username, role="admin", password_hash=password_hasher.hash(password)
            )
            session.add(admin)
            await session.flush()
        elif admin.role != "admin":
            raise SystemExit("ADMIN_USERNAME exists as a regular user; refusing to elevate")
        event = await session.scalar(select(Event).where(Event.title == "CampusRush Demo"))
        if event is None:
            event = Event(
                title="CampusRush Demo",
                description="One place: demonstrate success and SLOT_FULL",
                created_by=admin.id,
            )
            session.add(event)
            await session.flush()
            start = datetime.now(UTC) + timedelta(days=7)
            session.add(
                EventSlot(
                    event_id=event.id,
                    capacity=1,
                    remaining=1,
                    starts_at=start,
                    ends_at=start + timedelta(hours=1),
                )
            )
            await session.flush()
        slot = await session.scalar(select(EventSlot).where(EventSlot.event_id == event.id))
        result = {
            "event_id": str(event.id),
            "slot_id": str(slot.id),
            "capacity": slot.capacity,
            "remaining": slot.remaining,
        }
    print(json.dumps(result))
    await engine.dispose()
    return result


if __name__ == "__main__":
    result = asyncio.run(main())
    Path("work").mkdir(exist_ok=True)
    Path("work/demo.json").write_text(json.dumps(result, indent=2))
