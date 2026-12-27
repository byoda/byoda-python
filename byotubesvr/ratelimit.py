'''
Rate limits for the BYO.Tube API, kept in dragonfly-cache so that every
API worker counts against the same limits.

fastapi-limiter 0.2 checks requests against a pyrate-limiter Limiter. A
Limiter built from plain rates puts every caller in one bucket, so each
limit here uses a factory that gives each rate key (client address, path,
route and dependency) its own Redis sorted set. The pyrate-limiter Redis
script never expires those sets, so after each request the bucket drops
entries older than its window and sets the key to expire after it.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from time import time_ns

from fastapi import Depends
from fastapi_limiter.depends import RateLimiter
from pyrate_limiter import BucketFactory
from pyrate_limiter import Limiter
from pyrate_limiter import Rate
from pyrate_limiter import RateItem
from pyrate_limiter.buckets.redis_bucket import LuaScript
from pyrate_limiter.buckets.redis_bucket import RedisBucket
from redis.asyncio import Redis
from redis.exceptions import NoScriptError

RATE_LIMIT_PREFIX: str = 'ratelimits'


class RedisRateLimitFactory(BucketFactory):
    '''
    Hands out one Redis bucket per rate key, all with the same rates.
    '''

    def __init__(self, rates: list[Rate],
                 prefix: str = RATE_LIMIT_PREFIX) -> None:
        self.rates: list[Rate] = rates
        self.prefix: str = prefix
        self.window_ms: int = max(rate.interval for rate in rates)
        self.redis: Redis | None = None
        self.script_hash: str | None = None

    async def bind(self, redis: Redis) -> None:
        '''
        Use this connection from now on and load the bucket script.
        '''

        self.redis = redis
        await self.load_script()

    async def load_script(self) -> None:
        self.script_hash = await self.redis.script_load(LuaScript.PUT_ITEM)

    def wrap_item(self, name: str, weight: int = 1) -> RateItem:
        return RateItem(name, time_ns() // 1_000_000, weight=weight)

    def get(self, item: RateItem) -> 'ExpiringRedisBucket':
        if self.redis is None:
            raise RuntimeError('Rate limits used before setup_rate_limits()')

        return ExpiringRedisBucket(self, f'{self.prefix}:{item.name}')


class ExpiringRedisBucket(RedisBucket):
    '''
    A pyrate-limiter Redis bucket whose key cleans up after itself.
    '''

    def __init__(self, factory: RedisRateLimitFactory,
                 bucket_key: str) -> None:
        super().__init__(
            factory.rates, factory.redis, bucket_key, factory.script_hash
        )
        self.factory: RedisRateLimitFactory = factory

    async def put(self, item: RateItem) -> bool:
        try:
            admitted: bool = await super().put(item)
        except NoScriptError:
            # dragonfly-cache restarted and lost its script cache
            await self.factory.load_script()
            self.script_hash = self.factory.script_hash
            admitted = await super().put(item)

        window_ms: int = self.factory.window_ms
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.zremrangebyscore(
                self.bucket_key, 0, item.timestamp - window_ms
            )
            pipe.pexpire(self.bucket_key, window_ms)
            await pipe.execute()

        return admitted


_FACTORIES: list[RedisRateLimitFactory] = []


def rate_limit(times: int, seconds: int) -> Depends:
    '''
    A route dependency that allows a client `times` requests per
    `seconds`, answering 429 Too Many Requests above that.
    '''

    factory: RedisRateLimitFactory = RedisRateLimitFactory(
        [Rate(times, seconds * 1000)]
    )
    _FACTORIES.append(factory)

    return Depends(RateLimiter(limiter=Limiter(factory)))


async def setup_rate_limits(redis: Redis) -> None:
    '''
    Bind every rate limit to the dragonfly-cache connection. Call once at
    startup, before the API serves requests.
    '''

    for factory in _FACTORIES:
        await factory.bind(redis)
