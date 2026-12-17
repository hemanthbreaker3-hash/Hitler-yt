"""Bounded rate limiter with Redis support and memory-safe in-memory fallback."""
import time
from collections import OrderedDict
from app.cache.redis_client import redis_client

# Bounded memory fallback when Redis is unavailable (prevents unbounded RAM growth)
_MAX_MEMORY_KEYS = 10000
memory_cache: OrderedDict[str, list[float]] = OrderedDict()


async def check_rate_limit(user_id: int, limit: int = 5, period: int = 60) -> bool:
    """
    Check if a user has exceeded the rate limit.
    limit: number of requests
    period: time window in seconds
    """
    key = f"rate_limit:{user_id}"
    now = time.monotonic()

    try:
        current_count = await redis_client.get(key)
        if current_count and int(current_count) >= limit:
            return False

        async with redis_client.pipeline(transaction=True) as pipe:
            await pipe.incr(key)
            await pipe.expire(key, period)
            await pipe.execute()
        return True
    except Exception:
        cache_key = str(user_id)
        cutoff = now - period
        timestamps = memory_cache.get(cache_key)
        if timestamps is None:
            if len(memory_cache) >= _MAX_MEMORY_KEYS:
                for _ in range(max(1, _MAX_MEMORY_KEYS // 20)):
                    memory_cache.popitem(last=False)
            memory_cache[cache_key] = [now]
            return True

        memory_cache.move_to_end(cache_key)
        fresh = [t for t in timestamps if t > cutoff]
        if len(fresh) >= limit:
            memory_cache[cache_key] = fresh
            return False

        fresh.append(now)
        memory_cache[cache_key] = fresh
        return True
