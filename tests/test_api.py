import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db import engine, session_factory
from app.models import EventSlot, IdempotencyRecord, Reservation
from tests.conftest import assert_inventory, auth, book, gather_limited


async def test_register_login_and_permissions(client, setup_data):
    credentials = {"username": "student1", "password": "long-test-password"}
    response = await client.post("/api/v1/auth/register", json=credentials)
    assert response.status_code == 201
    assert response.json()["role"] == "user"
    assert "password" not in response.text
    assert (await client.post("/api/v1/auth/register", json=credentials)).status_code == 409
    token = await client.post("/api/v1/auth/token", json=credentials)
    assert token.status_code == 200
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
    assert (await client.get("/api/v1/users/me", headers=headers)).status_code == 200
    assert (await client.get("/api/v1/users/me")).status_code == 401
    start = datetime.now(UTC) + timedelta(days=1)
    body = {
        "title": "New",
        "slots": [
            {
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "capacity": 2,
            }
        ],
    }
    assert (await client.post("/api/v1/events", json=body, headers=headers)).status_code == 403
    users, _, _ = await setup_data()
    created = await client.post("/api/v1/events", json=body, headers=auth(users[0]))
    assert created.status_code == 201
    event_id = created.json()["id"]
    slots = await client.get(f"/api/v1/events/{event_id}/slots")
    assert slots.status_code == 200 and slots.json()[0]["remaining"] == 2
    assert (await client.get(f"/api/v1/events/{event_id}")).status_code == 200


@pytest.mark.parametrize("username", ["unknown", "student1"])
async def test_invalid_login(client, username):
    await client.post(
        "/api/v1/auth/register", json={"username": "student1", "password": "long-test-password"}
    )
    response = await client.post(
        "/api/v1/auth/token", json={"username": username, "password": "wrong-password-long"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"


@pytest.mark.parametrize("claims", [{"exp": 1}, {"exp": 9999999999, "aud": "other"}])
async def test_invalid_tokens(client, setup_data, claims):
    users, _, _ = await setup_data()
    payload = {
        "sub": str(users[1].id),
        "iat": 1,
        "iss": "campusrush",
        "aud": "campusrush-api",
        **claims,
    }
    token = jwt.encode(payload, get_settings().jwt_secret, algorithm="HS256")
    assert (
        await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {token}"})
    ).status_code == 401


async def test_normal_full_duplicate_and_list(client, setup_data):
    users, _, slot = await setup_data(capacity=1)
    response = await book(client, users[1], slot)
    assert response.status_code == 201
    assert response.json()["status"] == "confirmed"
    duplicate = await book(client, users[1], slot, "new-key")
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "DUPLICATE_RESERVATION"
    full = await book(client, users[2], slot)
    assert full.status_code == 409 and full.json()["error"]["code"] == "SLOT_FULL"
    mine = await client.get("/api/v1/reservations", headers=auth(users[1]))
    assert len(mine.json()) == 1
    assert (await client.get("/api/v1/reservations", headers=auth(users[2]))).json() == []
    await assert_inventory(slot.id, 1, 1)


async def test_idempotency_replay_and_parameter_conflict(client, setup_data):
    users, _, slot = await setup_data()
    first = await book(client, users[1], slot)
    replay = await book(client, users[1], slot)
    assert first.status_code == replay.status_code == 201
    assert first.json() == replay.json()
    assert replay.headers["Idempotency-Replayed"] == "true"
    conflict = await client.post(
        "/api/v1/reservations", json={"slot_id": str(uuid.uuid4())}, headers=auth(users[1])
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    await assert_inventory(slot.id, 3, 1)


async def test_key_scope_is_per_user_and_across_operations(client, setup_data):
    users, _, slot = await setup_data()
    first = await book(client, users[1], slot, "same-key")
    assert (await book(client, users[2], slot, "same-key")).status_code == 201
    response = await client.post(
        f"/api/v1/reservations/{first.json()['id']}/cancel", headers=auth(users[1], "same-key")
    )
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    )


async def test_cancel_replay_repeated_cancel_and_rebook(client, setup_data):
    users, _, slot = await setup_data(capacity=1)
    first = await book(client, users[1], slot)
    path = f"/api/v1/reservations/{first.json()['id']}/cancel"
    cancelled = await client.post(path, headers=auth(users[1], "cancel-1"))
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert (await client.post(path, headers=auth(users[1], "cancel-1"))).json() == cancelled.json()
    assert (await client.post(path, headers=auth(users[1], "cancel-2"))).json() == cancelled.json()
    await assert_inventory(slot.id, 1, 0)
    # Original reservation response is immutable even after cancellation.
    assert (await book(client, users[1], slot)).json() == first.json()
    rebooked = await book(client, users[1], slot, "rebook")
    assert rebooked.status_code == 201 and rebooked.json()["id"] != first.json()["id"]
    await assert_inventory(slot.id, 1, 1)


async def test_ownership(client, setup_data):
    users, _, slot = await setup_data()
    first = await book(client, users[1], slot)
    response = await client.post(
        f"/api/v1/reservations/{first.json()['id']}/cancel", headers=auth(users[2], "cancel")
    )
    assert response.status_code == 404
    await assert_inventory(slot.id, 3, 1)


async def test_persisted_business_rejection(client, setup_data):
    users, _, slot = await setup_data(capacity=1)
    first = await book(client, users[1], slot)
    rejected = await book(client, users[2], slot, "full")
    await client.post(
        f"/api/v1/reservations/{first.json()['id']}/cancel", headers=auth(users[1], "cancel")
    )
    replay = await book(client, users[2], slot, "full")
    assert replay.status_code == rejected.status_code == 409
    assert replay.json() == rejected.json()
    assert (await book(client, users[2], slot, "new-attempt")).status_code == 201
    await assert_inventory(slot.id, 1, 1)


async def test_missing_and_closed_slots(client, setup_data):
    users, _, slot = await setup_data(starts_at=datetime.now(UTC) - timedelta(hours=2))
    assert (await book(client, users[1], slot)).json()["error"]["code"] == "SLOT_CLOSED"
    response = await client.post(
        "/api/v1/reservations",
        json={"slot_id": str(uuid.uuid4())},
        headers=auth(users[1], "missing"),
    )
    assert response.status_code == 404
    assert (await client.get(f"/api/v1/events/{uuid.uuid4()}/slots")).status_code == 404


@pytest.mark.parametrize("key", [None, "bad key", "a" * 129])
async def test_idempotency_header_required(client, setup_data, key):
    users, _, slot = await setup_data()
    headers = auth(users[1])
    headers.pop("Idempotency-Key")
    if key is not None:
        headers["Idempotency-Key"] = key
    response = await client.post(
        "/api/v1/reservations", json={"slot_id": str(slot.id)}, headers=headers
    )
    assert response.status_code == 422
    await assert_inventory(slot.id, 3, 0)


async def test_validation_does_not_reflect_password(client):
    password = "do-not-return-this-password"
    response = await client.post(
        "/api/v1/auth/register", json={"username": "BAD", "password": password, "role": "admin"}
    )
    assert response.status_code == 422
    assert password not in response.text


async def test_inventory_constraint_is_in_database(setup_data):
    _, _, slot = await setup_data()
    with pytest.raises(IntegrityError):
        async with session_factory() as session, session.begin():
            await session.execute(
                update(EventSlot).where(EventSlot.id == slot.id).values(remaining=-1)
            )
    await assert_inventory(slot.id, 3, 0)


async def test_commit_failure_rolls_back_stock_reservation_and_key(client, setup_data):
    users, _, slot = await setup_data(capacity=1)
    # A real PostgreSQL DEFERRED constraint trigger fails at COMMIT, after flush
    # and after the response payload has been constructed. No app test hooks.
    async with engine.begin() as connection:
        await connection.execute(
            text("""CREATE FUNCTION campusrush_test_fail_commit() RETURNS trigger LANGUAGE plpgsql AS $$
          BEGIN RAISE EXCEPTION 'test commit failure' USING ERRCODE = '40001'; END; $$""")
        )
        await connection.execute(
            text("""CREATE CONSTRAINT TRIGGER test_fail_commit AFTER INSERT ON reservations
          DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION campusrush_test_fail_commit()""")
        )
    try:
        failed = await book(client, users[1], slot)
        assert failed.status_code == 503
        assert failed.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
        await assert_inventory(slot.id, 1, 0)
        async with session_factory() as session:
            assert (await session.scalars(select(Reservation))).all() == []
            assert (await session.scalars(select(IdempotencyRecord))).all() == []
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DROP TRIGGER test_fail_commit ON reservations"))
            await connection.execute(text("DROP FUNCTION campusrush_test_fail_commit()"))
    assert (await book(client, users[1], slot)).status_code == 201
    await assert_inventory(slot.id, 1, 1)


async def test_concurrent_same_key(client, setup_data):
    users, _, slot = await setup_data()
    responses = await gather_limited([book(client, users[1], slot) for _ in range(30)])
    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.headers["Idempotency-Replayed"] == "false" for r in responses) == 1
    await assert_inventory(slot.id, 3, 1)


async def test_concurrent_different_keys_same_user(client, setup_data):
    users, _, slot = await setup_data(capacity=10)
    responses = await gather_limited(
        [book(client, users[1], slot, f"unique-{i}") for i in range(30)]
    )
    assert sum(r.status_code == 201 for r in responses) == 1
    assert sum(r.status_code == 409 for r in responses) == 29
    await assert_inventory(slot.id, 10, 1)


async def test_concurrent_cancellations_return_inventory_once(client, setup_data):
    users, _, slot = await setup_data(capacity=1)
    first = await book(client, users[1], slot)
    path = f"/api/v1/reservations/{first.json()['id']}/cancel"
    responses = await gather_limited(
        [client.post(path, headers=auth(users[1], f"cancel-{i}")) for i in range(30)]
    )
    assert {r.status_code for r in responses} == {200}
    await assert_inventory(slot.id, 1, 0)


async def test_postgres_hotspot_100_users_10_places(client, setup_data):
    users, _, slot = await setup_data(capacity=10, count=100)
    responses = await gather_limited(
        [book(client, user, slot, f"hot-{i}") for i, user in enumerate(users)]
    )
    assert sum(r.status_code == 201 for r in responses) == 10
    assert sum(r.status_code == 409 for r in responses) == 90
    await assert_inventory(slot.id, 10, 10)
