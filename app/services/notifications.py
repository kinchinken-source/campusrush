import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification, OutboxEvent, Reservation

RESERVATION_CONFIRMED = "reservation.confirmed.v1"


def enqueue_reservation_event(session: AsyncSession, reservation: Reservation):
    session.add(
        OutboxEvent(
            event_type=RESERVATION_CONFIRMED,
            reservation_id=reservation.id,
            payload={"user_id": str(reservation.user_id)},
        )
    )


async def generate_notification(session: AsyncSession, event_id: uuid.UUID) -> bool:
    async with session.begin():
        event = await session.get(OutboxEvent, event_id)
        if event is None or event.event_type != RESERVATION_CONFIRMED:
            raise ValueError("Unsupported or missing reservation event")
        result = await session.scalar(
            insert(Notification)
            .values(
                event_id=event.event_id,
                user_id=uuid.UUID(event.payload["user_id"]),
                reservation_id=event.reservation_id,
                event_type=event.event_type,
                event_created_at=event.created_at,
            )
            .on_conflict_do_nothing(index_elements=[Notification.event_id])
            .returning(Notification.event_id)
        )
    return result is not None
