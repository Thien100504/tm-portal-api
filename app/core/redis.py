"""Shared Redis client for the API.

Every request used to open its own Redis connection (aioredis.from_url per
call, sometimes never closed). redis_client() returns a client on one
connection pool per event loop: in production that is one pool per process,
reused by every request; tests, which run each test in a new loop, get a fresh
pool instead of connections bound to a closed loop.

Callers may still `await client.aclose()`: a client built on a shared pool
does not close the pool.
"""

import asyncio
import weakref

import redis.asyncio as aioredis

from app.config import get_settings

MAX_CONNECTIONS = 50
_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[bool, aioredis.ConnectionPool]]" = weakref.WeakKeyDictionary()


def _pool(decode: bool) -> aioredis.ConnectionPool:
    loop = asyncio.get_running_loop()
    pools = _pools.setdefault(loop, {})
    if decode not in pools:
        pools[decode] = aioredis.ConnectionPool.from_url(
            get_settings().REDIS_URL,
            decode_responses=decode,
            max_connections=MAX_CONNECTIONS,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
    return pools[decode]


def redis_client(decode: bool = False) -> aioredis.Redis:
    """A client on this loop's shared pool (decode=True returns str, not bytes)."""
    return aioredis.Redis(connection_pool=_pool(decode))
