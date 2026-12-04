"""Single Redis instance: cache leases/generations and atomic multi-dimension limits."""

import asyncio
import json
import math
import secrets
import time

from redis.asyncio import BlockingConnectionPool, Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.config import get_settings
from app.errors import DomainError
from app.observability import current, metrics

UNLOCK = "if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) else return 0 end"
PUBLISH = """
local generation = redis.call('GET',KEYS[1]) or '0'
if generation == ARGV[1] and redis.call('GET',KEYS[2]) == ARGV[2] then
 redis.call('SET',KEYS[3],ARGV[3],'PX',ARGV[4]); return 1
end
return 0
"""
LIMIT = """
local retry = 0
local mask = 0
for i,key in ipairs(KEYS) do
 if (i == 1 or ARGV[4] == '1') and tonumber(redis.call('GET',key) or '0') >= tonumber(ARGV[i]) then
  retry = math.max(retry, redis.call('PTTL',key))
  mask = mask + i
 end
end
if retry > 0 then return {0,retry,mask} end
for i,key in ipairs(KEYS) do
 local count=redis.call('INCR',key)
 if count==1 then redis.call('PEXPIRE',key,ARGV[#KEYS+1]) end
end
return {1,0,0}
"""


class RedisSupport:
    def __init__(self, settings=None):
        self.settings = settings or get_settings()
        self.client = Redis(
            connection_pool=BlockingConnectionPool.from_url(
                self.settings.redis_url,
                decode_responses=True,
                socket_timeout=self.settings.redis_operation_timeout,
                socket_connect_timeout=self.settings.redis_connect_timeout,
                max_connections=100,
                timeout=2,
                retry=Retry(NoBackoff(), 0),
            )
        )
        self.prefix = self.settings.redis_namespace

    def cache_result(self, result):
        state = current.get()
        if state is not None:
            state["cache_result"] = result

    async def count(self, field):
        metrics["cache_" + field] += 1
        await self.client.hincrby(self.prefix + ":stats", field, 1)

    async def event(self, event_id, loader):
        if not self.settings.cache_enabled:
            metrics["event_db_load"] += 1
            return await loader()
        generation_key = f"{self.prefix}:event:{event_id}:generation"
        lock = None
        token = secrets.token_hex(16)
        try:
            generation = await self.client.get(generation_key) or "0"
            key = f"{self.prefix}:event:{event_id}:v{generation}"
            lock = key + ":lease"
            deadline = time.monotonic() + self.settings.cache_wait_ms / 1000
            while True:
                raw = await self.client.get(key)
                if raw is not None:
                    try:
                        value = json.loads(raw)
                    except (ValueError, TypeError):
                        await self.client.delete(key)
                    else:
                        self.cache_result("hit")
                        await self.count("hit")
                        return value
                if await self.client.set(lock, token, nx=True, px=15000):
                    try:
                        # Double check after obtaining ownership.
                        raw = await self.client.get(key)
                        if raw is not None:
                            self.cache_result("hit")
                            await self.count("hit")
                            return json.loads(raw)
                        self.cache_result("miss")
                        await self.count("miss")
                        await self.count("db_load")
                        value = await loader()
                        ttl = self.settings.cache_ttl_ms + secrets.randbelow(
                            self.settings.cache_jitter_ms + 1
                        )
                        await self.client.eval(
                            PUBLISH,
                            3,
                            generation_key,
                            lock,
                            key,
                            generation,
                            token,
                            json.dumps(value),
                            ttl,
                        )
                        return value
                    finally:
                        await self.client.eval(UNLOCK, 1, lock, token)
                metrics["cache_wait"] += 1
                if time.monotonic() >= deadline:
                    raise DomainError(503, "CACHE_BUSY", "Cache refresh busy; retry shortly")
                await asyncio.sleep(0.01)
        except RedisError:
            self.cache_result("bypass")
            metrics["cache_redis_error"] += 1
            metrics["event_db_load"] += 1
            return await loader()

    async def invalidate(self, event_id):
        try:
            await self.client.incr(f"{self.prefix}:event:{event_id}:generation")
            await self.count("invalidations")
        except RedisError:
            # Cache is bounded-stale by TTL after a failed post-commit invalidation.
            # PostgreSQL commit is not undone and is never a cross-store transaction.
            metrics["cache_invalidation_error"] += 1

    async def limit(self, user_id, ip):
        if not self.settings.rate_limit_enabled:
            return
        try:
            accepted, retry, mask = await self.client.eval(
                LIMIT,
                2,
                f"{self.prefix}:limit:user:{user_id}",
                f"{self.prefix}:limit:ip:{ip}",
                self.settings.rate_user_limit,
                self.settings.rate_ip_limit,
                self.settings.rate_window_ms,
                int(self.settings.rate_ip_enforced),
            )
        except RedisError as exc:
            metrics["rate_unavailable"] += 1
            metrics[f"rate_error_{type(exc).__name__}"] += 1
            if "connect" in str(exc).lower():
                metrics["rate_error_connect"] += 1
            else:
                metrics["rate_error_operation_or_pool"] += 1
            raise DomainError(
                503,
                "RATE_LIMIT_UNAVAILABLE",
                "Admission control unavailable; retry with the same key",
            ) from exc
        if not accepted:
            metrics["rate_rejected"] += 1
            dimensions = []
            if mask in (1, 3):
                metrics["rate_rejected_user"] += 1
                dimensions.append("user")
            if mask in (2, 3):
                metrics["rate_rejected_ip"] += 1
                dimensions.append("ip")
            error = DomainError(
                429, "RATE_LIMITED", "Too many reservation attempts; retry with the same key"
            )
            error.dimensions = dimensions
            error.retry_after = max(1, math.ceil(retry / 1000))
            raise error
        metrics["rate_accepted"] += 1

    async def stats(self):
        try:
            return await self.client.hgetall(self.prefix + ":stats")
        except RedisError:
            return {"unavailable": True}


redis_support = RedisSupport()
