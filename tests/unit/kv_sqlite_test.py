'''
Test cases for Key/Value class using SQLite backend

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import asyncio
import os
import time
import sys
import shutil

from logging import Logger

import unittest
from unittest.mock import patch

import aiosqlite

from byoda.datacache.counter_cache import COUNTER_EXPIRATION, CounterCache

from byoda.datatypes import CacheType
from byoda.datatypes import CacheTech

from byoda.datacache.kv_cache import KVCache
from byoda.util.logger import Logger as ByodaLogger

from byoda.config import DEFAULT_NETWORK

TEST_DIR = '/tmp/byoda-tests/kv_sqlite'


class TestAccountManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            shutil.rmtree(TEST_DIR)
        except FileNotFoundError:
            pass

        os.makedirs(TEST_DIR)

    @classmethod
    async def asyncTearDown(self) -> None:
        pass

    async def counter_backend(self):
        cache = await KVCache.create(
            f'{TEST_DIR}/counter.db', cache_tech=CacheTech.SQLITE,
            cache_type=CacheType.COUNTER,
        )
        self.addAsyncCleanup(cache.close)
        return cache

    async def test_incr_existing_atomic(self):
        cache = await self.counter_backend()
        await cache.set_if_missing('votes', 0, 3600)
        values = await asyncio.gather(*(
            cache.incr_existing('votes', 1) for _ in range(50)
        ))
        self.assertCountEqual(values, range(1, 51))
        self.assertEqual(await cache.get('votes'), 50)
        self.assertEqual(await cache.incr_existing('votes', -51), 0)

    async def test_incr_existing_missing_returns_none(self):
        cache = await self.counter_backend()
        self.assertIsNone(await cache.incr_existing('votes', 1))
        self.assertFalse(await cache.exists('votes'))

    async def test_set_if_missing(self):
        cache = await self.counter_backend()
        with patch.object(time, 'time', return_value=100):
            self.assertTrue(await cache.set_if_missing('votes', 1, 10))
            self.assertFalse(await cache.set_if_missing('votes', 2, 10))
            self.assertEqual(await cache.get('votes'), 1)
        with patch.object(time, 'time', return_value=109):
            self.assertEqual(await cache.incr_existing('votes', 1), 2)
        with patch.object(time, 'time', return_value=110):
            self.assertIsNone(await cache.incr_existing('votes', 1))
            self.assertTrue(await cache.set_if_missing('votes', 2, 10))
            self.assertEqual(await cache.get('votes'), 2)

    async def test_kv_sqlite_get_respects_expiry(self):
        cache = await self.counter_backend()
        with patch.object(time, 'time', return_value=100):
            await cache.set_if_missing('votes', 1, 10)
        with patch.object(time, 'time', return_value=110):
            self.assertIsNone(await cache.get('votes'))
            async with aiosqlite.connect(cache.cache_file) as conn:
                rows = await conn.execute_fetchall(
                    'SELECT key FROM BYODA_counter WHERE key = ?', ('votes',)
                )
            self.assertEqual(rows, [('votes',)])

    async def test_drift_heals_after_expiry(self):
        class Votes:
            rows = 0

            async def count(self, counter_filter):
                return self.rows

        backend = await self.counter_backend()
        cache = CounterCache.__new__(CounterCache)
        cache.backend = backend
        for key, write_before_count in (
            ('missed_delta', False), ('double_counted_delta', True),
        ):
            with self.subTest(write_before_count=write_before_count):
                table = Votes()
                with patch.object(time, 'time', return_value=100):
                    if write_before_count:
                        table.rows += 1
                    count = await table.count(None)
                    if write_before_count:
                        await backend.set_if_missing(
                            key, count, COUNTER_EXPIRATION,
                        )
                        await backend.incr_existing(key, 1)
                    else:
                        table.rows += 1
                        await backend.incr_existing(key, 1)
                        await backend.set_if_missing(
                            key, count, COUNTER_EXPIRATION,
                        )
                    self.assertEqual(await cache.get(key, table=table),
                                     2 if write_before_count else 0)

                with patch.object(
                    time, 'time', return_value=100 + COUNTER_EXPIRATION,
                ):
                    self.assertEqual(await cache.get(key, table=table), 1)
                    self.assertEqual(await backend.get(key), 1)

    async def test_cache(self) -> None:
        cache: KVCache = await KVCache.create(
            f'{TEST_DIR}/test.db',  DEFAULT_NETWORK,
            cache_tech=CacheTech.SQLITE,
            cache_type=CacheType.DATA
        )
        self.assertFalse(await cache.exists('blah'))
        self.assertIsNone(await cache.get('blah'))
        self.assertFalse(await cache.delete('blah'))

        self.assertTrue(await cache.set('blah', 'foo'))
        self.assertFalse(await cache.set('blah', 'foo'))
        self.assertTrue(await cache.exists('blah'))
        self.assertEqual(await cache.get('blah'), 'foo')

        self.assertTrue(await cache.delete('blah'))

        self.assertFalse(await cache.exists('blah'))
        self.assertIsNone(await cache.get('blah'))
        self.assertFalse(await cache.delete('blah'))

        await cache.close()


if __name__ == '__main__':
    _LOGGER: Logger = ByodaLogger.getLogger(
        sys.argv[0], debug=True, json_out=False
    )

    unittest.main()
