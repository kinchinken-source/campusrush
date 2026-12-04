"""Demonstrate success, rejection, replay and cancellation through live HTTP."""

import argparse
import asyncio
import json
import os
import secrets
from datetime import UTC, datetime, timedelta

import httpx
from dotenv import load_dotenv


async def run(host):
    load_dotenv()
    result = []
    async with httpx.AsyncClient(base_url=host, trust_env=False) as client:
        admin = await client.post(
            "/api/v1/auth/token",
            json={
                "username": os.environ["ADMIN_USERNAME"],
                "password": os.environ["ADMIN_PASSWORD"],
            },
        )
        admin.raise_for_status()
        headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
        start = datetime.now(UTC) + timedelta(days=7)
        event = await client.post(
            "/api/v1/events",
            headers=headers,
            json={
                "title": f"Demo {secrets.token_hex(4)}",
                "slots": [
                    {
                        "starts_at": start.isoformat(),
                        "ends_at": (start + timedelta(hours=1)).isoformat(),
                        "capacity": 1,
                    }
                ],
            },
        )
        event.raise_for_status()
        slot = (await client.get(f"/api/v1/events/{event.json()['id']}/slots")).json()[0]
        tokens = []
        for _ in range(2):
            account = {
                "username": f"demo_{secrets.token_hex(6)}",
                "password": secrets.token_urlsafe(24),
            }
            (await client.post("/api/v1/auth/register", json=account)).raise_for_status()
            token = await client.post("/api/v1/auth/token", json=account)
            token.raise_for_status()
            tokens.append(
                {
                    "Authorization": f"Bearer {token.json()['access_token']}",
                    "Idempotency-Key": "demo-book",
                }
            )
        first = await client.post(
            "/api/v1/reservations", headers=tokens[0], json={"slot_id": slot["id"]}
        )
        replay = await client.post(
            "/api/v1/reservations", headers=tokens[0], json={"slot_id": slot["id"]}
        )
        full = await client.post(
            "/api/v1/reservations", headers=tokens[1], json={"slot_id": slot["id"]}
        )
        cancel_headers = {**tokens[0], "Idempotency-Key": "demo-cancel"}
        path = f"/api/v1/reservations/{first.json()['id']}/cancel"
        cancelled = await client.post(path, headers=cancel_headers)
        cancel_again = await client.post(
            path, headers={**cancel_headers, "Idempotency-Key": "demo-cancel-again"}
        )
        final = (await client.get(f"/api/v1/events/{event.json()['id']}/slots")).json()[0]
        for label, response in [
            ("book", first),
            ("replay", replay),
            ("full", full),
            ("cancel", cancelled),
            ("cancel_again", cancel_again),
        ]:
            result.append({"step": label, "status": response.status_code, "body": response.json()})
        assert first.status_code == replay.status_code == 201 and first.json() == replay.json()
        assert full.status_code == 409 and full.json()["error"]["code"] == "SLOT_FULL"
        assert cancelled.status_code == cancel_again.status_code == 200
        assert final["remaining"] == final["capacity"] == 1
    return {"steps": result, "final_inventory": final, "passed": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:28080")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.host)), indent=2))
