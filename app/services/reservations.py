import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import DomainError
from app.models import EventSlot, IdempotencyRecord, Reservation
from app.observability import measure
from app.schemas import ReservationOut
from app.services.notifications import enqueue_reservation_event


@measure("command_ms")
async def idempotent_command(
    session: AsyncSession,
    user_id: uuid.UUID,
    key: str,
    command: dict,
    action: Callable[[], Awaitable[tuple[int, dict]]],
) -> tuple[int, dict, bool]:
    fingerprint = hashlib.sha256(
        json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    # A competing INSERT waits on the unique key. Once it returns, the next
    # READ COMMITTED statement sees that transaction's complete response.
    async with session.begin():
        record_id = await session.scalar(
            insert(IdempotencyRecord)
            .values(user_id=user_id, key=key, fingerprint=fingerprint)
            .on_conflict_do_nothing(constraint="uq_idempotency_user_key")
            .returning(IdempotencyRecord.id)
        )
        if record_id is None:
            previous = (
                await session.scalars(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.user_id == user_id, IdempotencyRecord.key == key
                    )
                )
            ).one()
            if previous.fingerprint != fingerprint:
                raise DomainError(
                    409, "IDEMPOTENCY_CONFLICT", "This key belongs to a different request"
                )
            if previous.status_code is None or previous.response_body is None:
                raise RuntimeError("Incomplete committed idempotency record")
            return previous.status_code, previous.response_body, True

        try:
            # Domain rejections roll back all business writes, then persist the
            # rejection in the outer transaction, making retry outcomes stable.
            async with session.begin_nested():
                status, body = await action()
        except DomainError as exc:
            status, body = exc.status, exc.body()
        await session.execute(
            update(IdempotencyRecord)
            .where(IdempotencyRecord.id == record_id)
            .values(status_code=status, response_body=body)
        )
    # __aexit__ COMMIT has completed. Never expose success before this point.
    return status, body, False


async def reserve(
    session: AsyncSession, user_id: uuid.UUID, slot_id: uuid.UUID
) -> tuple[int, dict]:
    existing = await session.scalar(
        select(Reservation.id).where(
            Reservation.user_id == user_id,
            Reservation.slot_id == slot_id,
            Reservation.status == "confirmed",
        )
    )
    if existing:
        raise DomainError(409, "DUPLICATE_RESERVATION", "You already hold a place in this slot")

    taken = await session.scalar(
        update(EventSlot)
        .where(
            EventSlot.id == slot_id,
            EventSlot.remaining > 0,
            EventSlot.starts_at > func.now(),
        )
        .values(remaining=EventSlot.remaining - 1)
        .returning(EventSlot.id)
    )
    if taken is None:
        slot = await session.get(EventSlot, slot_id)
        if slot is None:
            raise DomainError(404, "SLOT_NOT_FOUND", "Slot does not exist")
        if slot.starts_at <= datetime.now(UTC):
            raise DomainError(409, "SLOT_CLOSED", "Reservations close when the slot starts")
        raise DomainError(409, "SLOT_FULL", "No places remain")

    reservation = Reservation(user_id=user_id, slot_id=slot_id)
    session.add(reservation)
    try:
        await session.flush()
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "uq_active_user_slot"
        ):
            # The enclosing savepoint rolls back the preceding decrement too.
            raise DomainError(
                409, "DUPLICATE_RESERVATION", "You already hold a place in this slot"
            ) from exc
        raise
    if get_settings().outbox_enabled:
        enqueue_reservation_event(session, reservation)
    return 201, ReservationOut.model_validate(reservation).model_dump(mode="json")


async def cancel(
    session: AsyncSession, user_id: uuid.UUID, reservation_id: uuid.UUID
) -> tuple[int, dict]:
    slot_id = await session.scalar(
        select(Reservation.slot_id).where(
            Reservation.id == reservation_id,
            Reservation.user_id == user_id,
        )
    )
    if slot_id is None:
        raise DomainError(404, "RESERVATION_NOT_FOUND", "Reservation does not exist")
    # Global lock order: slot, then reservation, consistent with booking.
    await session.scalar(select(EventSlot.id).where(EventSlot.id == slot_id).with_for_update())
    reservation = (
        await session.scalars(
            select(Reservation)
            .where(
                Reservation.id == reservation_id,
                Reservation.user_id == user_id,
            )
            .with_for_update()
        )
    ).one()
    if reservation.status == "confirmed":
        reservation.status = "cancelled"
        reservation.cancelled_at = datetime.now(UTC)
        await session.execute(
            update(EventSlot)
            .where(EventSlot.id == slot_id)
            .values(remaining=EventSlot.remaining + 1)
        )
        await session.flush()
    return 200, ReservationOut.model_validate(reservation).model_dump(mode="json")
