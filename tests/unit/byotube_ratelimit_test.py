#!/usr/bin/env python3

'''
Tests for the Dragonfly-backed API rate limits

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import unittest

from fastapi import FastAPI
from httpx import ASGITransport
from httpx import AsyncClient
from redis.asyncio import Redis

from byotubesvr.ratelimit import RATE_LIMIT_PREFIX
from byotubesvr.ratelimit import rate_limit
from byotubesvr.ratelimit import setup_rate_limits

from tests.lib.dragonfly_server import dragonfly_cache_url
from tests.lib.dragonfly_server import flush_dragonfly

CLIENT_A: dict[str, str] = {'X-Forwarded-For': '192.0.2.1'}
CLIENT_B: dict[str, str] = {'X-Forwarded-For': '192.0.2.2'}


def _app() -> FastAPI:
    app: FastAPI = FastAPI()

    @app.get('/two', dependencies=[rate_limit(times=2, seconds=5)])
    async def two() -> dict[str, str]:
        return {'status': 'ok'}

    @app.get('/one', dependencies=[rate_limit(times=1, seconds=1)])
    async def one() -> dict[str, str]:
        return {'status': 'ok'}

    @app.get('/stacked', dependencies=[
        rate_limit(times=3, seconds=5),
        rate_limit(times=1, seconds=5),
    ])
    async def stacked() -> dict[str, str]:
        return {'status': 'ok'}

    return app


class ByotubeRateLimitTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        flush_dragonfly()
        self.redis: Redis = Redis.from_url(dragonfly_cache_url())
        self.app: FastAPI = _app()
        await setup_rate_limits(self.redis)
        self.client: AsyncClient = AsyncClient(
            transport=ASGITransport(app=self.app), base_url='http://test'
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await self.redis.aclose()

    async def _keys(self) -> list[bytes]:
        return await self.redis.keys(f'{RATE_LIMIT_PREFIX}:*')

    async def test_limit_is_per_client(self) -> None:
        codes: list[int] = [
            (await self.client.get('/two', headers=CLIENT_A)).status_code
            for _ in range(3)
        ]
        self.assertEqual(codes, [200, 200, 429])

        resp = await self.client.get('/two', headers=CLIENT_B)
        self.assertEqual(resp.status_code, 200)

    async def test_key_expires_after_window(self) -> None:
        await self.client.get('/two', headers=CLIENT_A)

        keys: list[bytes] = await self._keys()
        self.assertEqual(len(keys), 1)
        ttl_ms: int = await self.redis.pttl(keys[0])
        self.assertGreater(ttl_ms, 0)
        self.assertLessEqual(ttl_ms, 5000)

    async def test_window_passes_and_old_entries_are_trimmed(self) -> None:
        resp = await self.client.get('/one', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get('/one', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 429)

        await asyncio.sleep(1.1)
        resp = await self.client.get('/one', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 200)

        keys: list[bytes] = await self._keys()
        self.assertEqual(len(keys), 1)
        self.assertEqual(await self.redis.zcard(keys[0]), 1)

    async def test_stacked_limits_apply_separately(self) -> None:
        resp = await self.client.get('/stacked', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get('/stacked', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 429)

        self.assertEqual(len(await self._keys()), 2)

    async def test_script_is_reloaded_after_cache_loses_it(self) -> None:
        resp = await self.client.get('/two', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 200)

        await self.redis.script_flush()

        resp = await self.client.get('/two', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get('/two', headers=CLIENT_A)
        self.assertEqual(resp.status_code, 429)


if __name__ == '__main__':
    unittest.main()
