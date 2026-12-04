import asyncio

from app.services.redis_support import RedisSupport
from tests.conftest import assert_inventory, auth, book
from tests.test_redis import redis_service as _redis_service

redis_service = _redis_service


async def test_shared_ip_audit_mode_keeps_legitimate_users(redis_service):
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_ip_enforced = False
    redis_service.settings.rate_ip_limit = 2
    await asyncio.gather(*(redis_service.limit(f"user-{i}", "shared") for i in range(100)))
    assert int(await redis_service.client.get(redis_service.prefix + ":limit:ip:shared")) == 100


async def test_legacy_rejection_reports_ip_dimension(client, setup_data, redis_service):
    users, _, slot = await setup_data()
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_ip_limit = 1
    await redis_service.limit("another-user", "127.0.0.1")
    response = await book(client, users[1], slot)
    assert response.status_code == 429
    assert response.json()["error"]["dimensions"] == ["ip"]
    await assert_inventory(slot.id, 3, 0)


async def test_committed_result_status_and_cancel_available_when_limited(
    client, setup_data, redis_service
):
    users, _, slot = await setup_data()
    redis_service.settings.rate_limit_enabled = True
    redis_service.settings.rate_user_limit = 1
    first = await book(client, users[1], slot, "lost-response")
    assert first.status_code == 201
    assert (await book(client, users[1], slot, "lost-response")).status_code == 429
    result = await client.get("/api/v1/reservation-requests/lost-response", headers=auth(users[1]))
    assert result.status_code == 200 and result.json() == {
        "status_code": 201,
        "response_body": first.json(),
    }
    assert (
        await client.get("/api/v1/reservation-requests/lost-response", headers=auth(users[2]))
    ).status_code == 404
    assert (await client.get("/api/v1/reservations", headers=auth(users[1]))).json()[0][
        "status"
    ] == "confirmed"
    path = f"/api/v1/reservations/{first.json()['id']}/cancel"
    assert (await client.post(path, headers=auth(users[1], "cancel"))).status_code == 200
    assert (await client.post(path, headers=auth(users[1], "cancel"))).status_code == 200
    await assert_inventory(slot.id, 3, 0)


async def test_committed_result_and_cancel_available_during_redis_outage(
    client, setup_data, redis_service, monkeypatch
):
    from app.api import routes

    users, _, slot = await setup_data()
    first = await book(client, users[1], slot, "recovery")
    failed = RedisSupport(
        redis_service.settings.model_copy(
            update={"redis_url": "redis://127.0.0.1:1/0", "rate_limit_enabled": True}
        )
    )
    monkeypatch.setattr(routes, "redis_support", failed)
    try:
        assert (await book(client, users[1], slot, "recovery")).status_code == 503
        result = await client.get("/api/v1/reservation-requests/recovery", headers=auth(users[1]))
        assert result.status_code == 200 and result.json()["response_body"] == first.json()
        path = f"/api/v1/reservations/{first.json()['id']}/cancel"
        assert (await client.post(path, headers=auth(users[1], "cancel"))).status_code == 200
        await assert_inventory(slot.id, 3, 0)
    finally:
        await failed.client.aclose()
