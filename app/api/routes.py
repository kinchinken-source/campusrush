import uuid
from datetime import UTC, datetime
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.deps import admin_user, bearer, current_user
from app.db import get_session
from app.errors import DomainError
from app.models import Event, EventSlot, IdempotencyRecord, Notification, Reservation, User
from app.observability import metrics
from app.schemas import (
    Credentials,
    EventCreate,
    EventOut,
    EventUpdate,
    NotificationOut,
    ReservationCreate,
    ReservationOut,
    SlotOut,
    UserOut,
)
from app.security import decode_token, dummy_hash, make_token, password_hasher
from app.services.redis_support import redis_support
from app.services.reservations import cancel, idempotent_command, reserve

router = APIRouter(prefix="/api/v1")
Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[UserOut, Depends(current_user)]
Admin = Annotated[UserOut, Depends(admin_user)]
Key = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
]


@router.get("/health/live", tags=["health"])
async def live():
    return {"status": "ok"}


@router.get("/health/ready", tags=["health"])
async def ready(session: Session):
    await session.execute(text("SELECT 1"))
    return {"status": "ready", "database": "postgresql"}


@router.post("/auth/register", response_model=UserOut, status_code=201, tags=["auth"])
async def register(body: Credentials, session: Session):
    hashed = await run_in_threadpool(password_hasher.hash, body.password)
    user = User(username=body.username, password_hash=hashed, role="user")
    try:
        async with session.begin():
            session.add(user)
            await session.flush()
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "users_username_key"
        ):
            raise DomainError(409, "USERNAME_TAKEN", "Username already exists") from exc
        raise
    return user


@router.post("/auth/token", tags=["auth"])
async def login(body: Credentials, session: Session):
    user = await session.scalar(select(User).where(User.username == body.username))
    valid = await run_in_threadpool(
        password_hasher.verify, body.password, user.password_hash if user else dummy_hash
    )
    if not user or not valid:
        raise DomainError(401, "INVALID_CREDENTIALS", "Incorrect username or password")
    return {"access_token": make_token(user.id), "token_type": "bearer"}


@router.get("/users/me", response_model=UserOut, tags=["auth"])
async def me(user: CurrentUser):
    return user


@router.post("/events", response_model=EventOut, status_code=201, tags=["events"])
async def create_event(body: EventCreate, session: Session, admin: Admin):
    if any(slot.starts_at <= datetime.now(UTC) for slot in body.slots):
        raise DomainError(422, "INVALID_SLOT_TIME", "New slots must start in the future")
    async with session.begin():
        event = Event(title=body.title, description=body.description, created_by=admin.id)
        session.add(event)
        await session.flush()
        session.add_all(
            [
                EventSlot(
                    event_id=event.id,
                    starts_at=s.starts_at,
                    ends_at=s.ends_at,
                    capacity=s.capacity,
                    remaining=s.capacity,
                )
                for s in body.slots
            ]
        )
    return event


@router.get("/events", response_model=list[EventOut], tags=["events"])
async def list_events(
    session: Session, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=10000)
):
    return (
        await session.scalars(
            select(Event).order_by(Event.created_at.desc(), Event.id).limit(limit).offset(offset)
        )
    ).all()


@router.get("/events/{event_id}", response_model=EventOut, tags=["events"])
async def event_detail(event_id: uuid.UUID, session: Session):
    async def load():
        event = await session.get(Event, event_id)
        if event is None:
            raise DomainError(404, "EVENT_NOT_FOUND", "Event does not exist")
        return EventOut.model_validate(event).model_dump(mode="json")

    return await redis_support.event(event_id, load)


@router.get("/events/{event_id}/slots", response_model=list[SlotOut], tags=["events"])
async def slots(event_id: uuid.UUID, session: Session):
    if await session.get(Event, event_id) is None:
        raise DomainError(404, "EVENT_NOT_FOUND", "Event does not exist")
    return (
        await session.scalars(
            select(EventSlot)
            .where(EventSlot.event_id == event_id)
            .order_by(EventSlot.starts_at, EventSlot.id)
        )
    ).all()


async def admitted_user(request: Request, credentials=Depends(bearer)):
    # Verify the signature before admission; reject bursts before taking a PG connection.
    if redis_support.settings.rate_limit_enabled:
        if credentials is None:
            raise DomainError(401, "UNAUTHENTICATED", "Bearer token required")
        try:
            user_id = decode_token(credentials.credentials)
        except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
            raise DomainError(401, "UNAUTHENTICATED", "Invalid or expired token") from exc
        await redis_support.limit(user_id, request.client.host if request.client else "unknown")
    return await current_user(credentials)


AdmissionUser = Annotated[UserOut, Depends(admitted_user)]


@router.post(
    "/reservations",
    status_code=201,
    response_model=ReservationOut,
    tags=["reservations"],
    responses={409: {"description": "Full slot, active duplicate, or conflicting idempotency key"}},
)
async def book(
    body: ReservationCreate, session: Session, user: AdmissionUser, key: Key, request: Request
):

    status, response, replayed = await idempotent_command(
        session,
        user.id,
        key,
        {"action": "reserve", "slot_id": str(body.slot_id)},
        lambda: reserve(session, user.id, body.slot_id),
    )
    return JSONResponse(
        response, status_code=status, headers={"Idempotency-Replayed": str(replayed).lower()}
    )


@router.get("/reservations", response_model=list[ReservationOut], tags=["reservations"])
async def mine(
    session: Session,
    user: CurrentUser,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000),
):
    return (
        await session.scalars(
            select(Reservation)
            .where(Reservation.user_id == user.id)
            .order_by(Reservation.created_at.desc(), Reservation.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()


@router.post(
    "/reservations/{reservation_id}/cancel", response_model=ReservationOut, tags=["reservations"]
)
async def cancel_reservation(
    reservation_id: uuid.UUID, session: Session, user: CurrentUser, key: Key
):
    status, response, replayed = await idempotent_command(
        session,
        user.id,
        key,
        {"action": "cancel", "reservation_id": str(reservation_id)},
        lambda: cancel(session, user.id, reservation_id),
    )
    return JSONResponse(
        response, status_code=status, headers={"Idempotency-Replayed": str(replayed).lower()}
    )


@router.patch("/events/{event_id}", response_model=EventOut, tags=["events"])
async def update_event(event_id: uuid.UUID, body: EventUpdate, session: Session, admin: Admin):
    async with session.begin():
        event = await session.get(Event, event_id, with_for_update=True)
        if event is None:
            raise DomainError(404, "EVENT_NOT_FOUND", "Event does not exist")
        for key, value in body.model_dump(exclude_unset=True).items():
            setattr(event, key, value)
        await session.flush()
    await redis_support.invalidate(event_id)
    return event


@router.get("/ops/metrics", tags=["operations"])
async def operation_metrics(admin: Admin):
    import os

    from app.db import engine

    return {
        "pid": os.getpid(),
        "local": dict(metrics),
        "pool": engine.pool.status(),
        "cache": await redis_support.stats(),
    }


@router.get("/reservation-requests/{key}", tags=["reservations"])
async def lookup_request(key: str, session: Session, user: CurrentUser):
    if not 1 <= len(key) <= 128:
        raise DomainError(422, "VALIDATION_ERROR", "Invalid key length")
    record = await session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.user_id == user.id, IdempotencyRecord.key == key
        )
    )
    if record is None or record.status_code is None:
        raise DomainError(404, "REQUEST_NOT_FOUND", "No committed result for this key")
    return {"status_code": record.status_code, "response_body": record.response_body}


@router.get("/notifications", response_model=list[NotificationOut], tags=["notifications"])
async def list_notifications(
    session: Session,
    user: CurrentUser,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000),
):
    return (
        await session.scalars(
            select(Notification)
            .where(Notification.user_id == user.id)
            .order_by(Notification.created_at.desc(), Notification.event_id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
