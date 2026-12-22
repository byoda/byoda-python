#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube catalogue category dictionary.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import unittest

from unittest.mock import AsyncMock
from unittest.mock import Mock

from redis.asyncio import Redis

from byotubesvr.catalogue.categories import CategoryDictionary

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import flush_dragonfly


class ByotubeCategoriesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        flush_dragonfly()
        self.categories: CategoryDictionary = (
            await CategoryDictionary.setup(dragonfly_store_url())
        )

    async def asyncTearDown(self) -> None:
        await self.categories.close()

    async def test_missing_reverse_entry_repaired(self) -> None:
        cat_id: int = (await self.categories.ids_for(['Comedy']))[0]
        raw: Redis = Redis.from_url(dragonfly_store_url())
        try:
            await raw.hdel('catdict:by_id', str(cat_id))
        finally:
            await raw.aclose()

        other: CategoryDictionary = await CategoryDictionary.setup(
            dragonfly_store_url()
        )
        try:
            self.assertEqual(await other.ids_for(['comedy']), [cat_id])
            self.assertEqual(await other.names_for([cat_id]), ['comedy'])
        finally:
            await other.close()

    async def test_cached_ids_need_no_round_trip(self) -> None:
        cat_id: int = (await self.categories.ids_for(['Sports']))[0]
        self.assertEqual(await self.categories.names_for([cat_id]),
                         ['Sports'])
        real_client: Redis = self.categories.client
        self.categories.client = Mock(
            side_effect=AssertionError('unexpected round trip')
        )
        self.categories.client.hget = AsyncMock(
            side_effect=AssertionError('unexpected round trip')
        )
        self.categories.client.hmget = AsyncMock(
            side_effect=AssertionError('unexpected round trip')
        )
        try:
            self.assertEqual(
                await self.categories.ids_for(['sports']), [cat_id]
            )
            self.assertEqual(await self.categories.id_for('SPORTS'), cat_id)
            self.assertEqual(
                await self.categories.names_for([cat_id]), ['Sports']
            )
        finally:
            self.categories.client = real_client

    async def test_normalized_same_id(self) -> None:
        ids: list[int] = await self.categories.ids_for([' Music', 'music'])
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], ids[1])

    async def test_ids_stable_across_instances(self) -> None:
        first_ids: list[int] = await self.categories.ids_for(['Gaming'])
        other: CategoryDictionary = await CategoryDictionary.setup(
            dragonfly_store_url()
        )
        second_ids: list[int] = await other.ids_for([' gaming '])
        self.assertEqual(first_ids, second_ids)

    async def test_names_round_trip(self) -> None:
        ids: list[int] = await self.categories.ids_for(['News & Politics'])
        names: list[str] = await self.categories.names_for(
            [*ids, 999999]
        )
        self.assertEqual(names, ['News & Politics'])
        self.assertEqual(
            await self.categories.id_for(' news & politics '), ids[0]
        )

    async def test_unknown_name_lookup_none(self) -> None:
        self.assertIsNone(await self.categories.id_for('nope'))

        client: Redis = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        try:
            self.assertEqual(await client.exists('catdict:next'), 0)
            self.assertEqual(await client.exists('catdict:by_name'), 0)
        finally:
            await client.aclose()

    async def test_concurrent_allocation_unique(self) -> None:
        names: list[str] = [
            f'Category {index}' for index in range(50)
        ]
        results: list[list[int]] = await asyncio.gather(
            *(self.categories.ids_for([name]) for name in names)
        )
        ids: list[int] = [result[0] for result in results]
        self.assertEqual(len(set(ids)), 50)
        self.assertTrue(all(ids))

    async def test_blank_names_skipped(self) -> None:
        ids: list[int] = await self.categories.ids_for(
            ['', '   ', '\tMusic ', '\n']
        )
        self.assertEqual(len(ids), 1)
        self.assertEqual(
            await self.categories.names_for(ids), ['Music']
        )
        self.assertEqual(await self.categories.ids_for(['', '  ']), [])
        self.assertIsNone(await self.categories.id_for('   '))


if __name__ == '__main__':
    unittest.main()
