import asyncio
import json
import time
from collections import Counter
from pathlib import Path

from app.config import get_settings
from app.errors import DomainError
from app.services.redis_support import RedisSupport


async def run(name, ips, users, enforced):
    settings = get_settings().model_copy(
        update={
            "redis_url": "redis://127.0.0.1:30379/0",
            "redis_namespace": "campusrush:p3:policy:" + name,
            "rate_limit_enabled": True,
            "rate_ip_enforced": enforced,
            "redis_connect_timeout": 2,
            "redis_operation_timeout": 2,
        }
    )
    service = RedisSupport(settings)
    sem = asyncio.Semaphore(50)
    rows = []

    async def attempt(i):
        async with sem:
            start = time.perf_counter()
            try:
                await service.limit(f"u{i % users}", f"ip{i % ips}")
                status, reason = 200, []
            except DomainError as e:
                status, reason = e.status, getattr(e, "dimensions", [])
            rows.append(
                {
                    "i": i,
                    "user": f"u{i % users}",
                    "ip": f"ip{i % ips}",
                    "status": status,
                    "dimensions": reason,
                    "elapsed_ms": (time.perf_counter() - start) * 1000,
                }
            )

    await asyncio.gather(*(attempt(i) for i in range(1000)))
    result = {
        "name": name,
        "ips": ips,
        "distinct_users": users,
        "ip_enforced": enforced,
        "counts": dict(Counter(r["status"] for r in rows)),
        "reasons": dict(Counter(",".join(r["dimensions"]) for r in rows if r["status"] == 429)),
        "rows": rows,
    }
    await service.client.aclose()
    return result


async def main():
    return [
        await run(name, ips, users, flag)
        for name, ips, users, flag in [
            ("shared-legacy", 1, 1000, True),
            ("ten-networks", 10, 1000, True),
            ("shared-audit", 1, 1000, False),
            ("single-abuser", 10, 1, False),
        ]
    ]


if __name__ == "__main__":
    result = asyncio.run(main())
    Path("evidence/phase3/policy-audit.json").write_text(json.dumps(result, indent=2))
    print(json.dumps([{k: v for k, v in r.items() if k != "rows"} for r in result], indent=2))
