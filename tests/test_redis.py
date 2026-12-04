import asyncio
import uuid

import pytest_asyncio
from sqlalchemy import select

from app.api import routes
from app.config import get_settings
from app.db import session_factory
from app.errors import DomainError
from app.models import Reservation
from app.services.redis_support import RedisSupport
from tests.conftest import auth


@pytest_asyncio.fixture
async def redis_service(monkeypatch):
    settings = get_settings().model_copy(
        update={
            "cache_enabled": True,
            "rate_limit_enabled": False,
            "redis_namespace": "campusrush:test:" + uuid.uuid4().hex,
            "cache_ttl_ms": 1000,
            "cache_jitter_ms": 300,
        }
    )
    service = RedisSupport(settings)
    await service.client.ping()
    monkeypatch.setattr(routes, "redis_support", service)
    yield service
    keys = [key async for key in service.client.scan_iter(service.prefix + "*")]
    if keys:
        await service.client.delete(*keys)
    await service.client.aclose()


async def test_cache_hit_and_update_invalidation(client, setup_data, redis_service):
    users, event, _ = await setup_data()
    path = f"/api/v1/events/{event.id}"
    first = await client.get(path)
    again = await client.get(path)
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    stats = await redis_service.stats()
    assert stats["db_load"] == "1" and stats["hit"] == "1"
    update = await client.patch(path, json={"title": "Updated title"}, headers=auth(users[0]))
    assert update.status_code == 200
    assert (await client.get(path)).json()["title"] == "Updated title"
    assert (await redis_service.stats())["db_load"] == "2"


async def test_concurrent_cache_miss_has_single_database_loader(client, setup_data, redis_service):
    _, event, _ = await setup_data()
    responses = await asyncio.gather(*(client.get(f"/api/v1/events/{event.id}") for _ in range(50)))
    assert {r.status_code for r in responses} == {200}
    stats = await redis_service.stats()
    assert stats["db_load"] == "1" and int(stats["hit"]) == 49


async def test_ttl_and_expiry(client, setup_data, redis_service):
    _, event, _ = await setup_data()
    path = f"/api/v1/events/{event.id}"
    await client.get(path)
    ttl = await redis_service.client.pttl(f"{redis_service.prefix}:event:{event.id}:v0")
    assert 850 <= ttl <= 1300
    await asyncio.sleep(1.4)
    await client.get(path)
    assert (await redis_service.stats())["db_load"] == "2"


async def test_invalidation_fences_stale_inflight_fill(redis_service):
    started = asyncio.Event()
    resume = asyncio.Event()

    async def old_loader():
        started.set()
        await resume.wait()
        return {"title": "old"}

    task = asyncio.create_task(redis_service.event("race", old_loader))
    await started.wait()
    await redis_service.invalidate("race")
    resume.set()
    assert (await task)["title"] == "old"
    assert await redis_service.client.get(f"{redis_service.prefix}:event:race:v0") is None

    async def new_loader():
        return {"title": "new"}

    assert (await redis_service.event("race", new_loader))["title"] == "new"


async def test_lease_owner_cannot_delete_another_lease(redis_service):
    from app.services.redis_support import UNLOCK

    key = redis_service.prefix + ":lease"
    await redis_service.client.set(key, "new-owner", px=1000)
    assert await redis_service.client.eval(UNLOCK, 1, key, "old-owner") == 0
    assert await redis_service.client.get(key) == "new-owner"


async def test_atomic_user_limit_boundary(redis_service):
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_user_limit = 3
    redis_service.settings.rate_ip_limit = 100

    async def attempt():
        try:
            await redis_service.limit("one-user", "127.0.0.1")
            return 200
        except DomainError as exc:
            return exc.status

    results = await asyncio.gather(*(attempt() for _ in range(30)))
    assert results.count(200) == 3 and results.count(429) == 27


async def test_ip_limit_across_users_and_expiration(redis_service):
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_ip_limit = 2
    redis_service.settings.rate_window_ms = 150
    await redis_service.limit("a", "same-ip")
    await redis_service.limit("b", "same-ip")
    try:
        await redis_service.limit("c", "same-ip")
    except DomainError as exc:
        assert exc.status == 429 and exc.retry_after >= 1
    else:
        raise AssertionError("IP limit bypassed")
    assert await redis_service.client.get(redis_service.prefix + ":limit:user:c") is None
    await asyncio.sleep(0.2)
    await redis_service.limit("c", "same-ip")


async def test_http_429_does_not_write_and_retry_key_remains_usable(
    client, setup_data, redis_service
):
    users, _, slot = await setup_data()
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_user_limit = 1
    redis_service.settings.rate_window_ms = 150
    h = auth(users[1], "limited")
    await redis_service.limit(users[1].id, "127.0.0.1")
    response = await client.post("/api/v1/reservations", json={"slot_id": str(slot.id)}, headers=h)
    assert response.status_code == 429 and int(response.headers["Retry-After"]) >= 1
    async with session_factory() as session:
        assert (await session.scalars(select(Reservation))).all() == []
    await asyncio.sleep(0.2)
    assert (
        await client.post("/api/v1/reservations", json={"slot_id": str(slot.id)}, headers=h)
    ).status_code == 201


async def test_cache_unavailable_falls_back_to_postgres(
    client, setup_data, redis_service, monkeypatch
):
    _, event, _ = await setup_data()
    failed = RedisSupport(
        redis_service.settings.model_copy(update={"redis_url": "redis://127.0.0.1:1/0"})
    )
    monkeypatch.setattr(routes, "redis_support", failed)
    try:
        assert (await client.get(f"/api/v1/events/{event.id}")).status_code == 200
    finally:
        await failed.client.aclose()


async def test_rate_redis_unavailable_fails_closed(client, setup_data, redis_service, monkeypatch):
    users, _, slot = await setup_data()
    failed = RedisSupport(
        redis_service.settings.model_copy(
            update={"redis_url": "redis://127.0.0.1:1/0", "rate_limit_enabled": True}
        )
    )
    monkeypatch.setattr(routes, "redis_support", failed)
    try:
        response = await client.post(
            "/api/v1/reservations", json={"slot_id": str(slot.id)}, headers=auth(users[1])
        )
        assert (
            response.status_code == 503
            and response.json()["error"]["code"] == "RATE_LIMIT_UNAVAILABLE"
        )
        async with session_factory() as session:
            assert (await session.scalars(select(Reservation))).all() == []
    finally:
        await failed.client.aclose()


async def test_rate_rejection_avoids_database_checkout(client, setup_data, redis_service):
    from app.observability import metrics

    users, _, slot = await setup_data()
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_user_limit = 1
    await redis_service.limit(users[1].id, "127.0.0.1")
    before = metrics["sql_count"]
    response = await client.post(
        "/api/v1/reservations", json={"slot_id": str(slot.id)}, headers=auth(users[1])
    )
    assert response.status_code == 429
    assert metrics["sql_count"] == before
