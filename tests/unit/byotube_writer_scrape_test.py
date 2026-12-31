#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube catalogue writer for scrape.exchange rows.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import random
import unittest

from typing import Any
from uuid import UUID

from redis.asyncio import Redis

from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import encode_video_id
from byotubesvr.catalogue.identity import scrape_source_key
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.writer import CatalogueWriter
from byotubesvr.catalogue.writer import WriteStats
from byotubesvr.catalogue.writer import detail_cache_key

from tests.lib.dragonfly_server import dragonfly_cache_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.manticore_server import manticore_url

HIGH_ID_VIDEO: str = 'jNQXAC9IVRw'
LOW_ID_VIDEO: str = 'dQw4w9WgXcQ'


def make_row(
    video_id: str = LOW_ID_VIDEO,
    version_ts: int = 100,
    title: str = 'a title',
    **overrides: Any,
) -> IndexRow:
    fields: dict[str, Any] = {
        'doc_id': decode_video_id(video_id),
        'title': title,
        'channel_name': 'a channel',
        'source_table': SourceTable.SCRAPE.value,
        'source_key': scrape_source_key(video_id),
        'asset_id': str(video_asset_id(video_id)),
        'origin': str(ORIGIN_SCRAPE_EXCHANGE),
        'publisher_asset_id': video_id,
        'channel_id': 'channel-uuid',
        'publisher_channel_id': 'UC123',
        'published_ts': 1_000_000,
        'ingested_ts': 1_000_000,
        'version_ts': version_ts,
        'view_count': 42,
        'like_count': 7,
        'category_ids': [3, 7],
    }
    fields.update(overrides)
    return IndexRow(**fields)


class SqlSpy(ManticoreClient):
    '''
    Records the SQL strings issued through a real ManticoreClient.
    '''

    def __init__(self, inner: ManticoreClient) -> None:
        super().__init__(inner._url, inner._client)
        self.queries: list[str] = []

    async def sql(self, query: str) -> list[dict[str, Any]]:
        self.queries.append(query)
        return await super().sql(query)


class ByotubeWriterScrapeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client: ManticoreClient = await ManticoreClient.setup(
            manticore_url()
        )
        for statement in (
            'DROP TABLE IF EXISTS videos',
            'DROP TABLE IF EXISTS scrape_videos',
            'DROP TABLE IF EXISTS pod_videos',
        ):
            await self.client.sql(statement)
        await self.client.ensure_tables()
        flush_dragonfly()
        self.cache: Redis = Redis.from_url(
            dragonfly_cache_url(), decode_responses=True
        )
        self.writer: CatalogueWriter = CatalogueWriter(
            self.client, self.cache
        )

    async def asyncTearDown(self) -> None:
        await self.cache.aclose()
        await self.client.close()

    async def test_insert_new(self) -> None:
        rows: list[IndexRow] = [
            make_row(LOW_ID_VIDEO, version_ts=100, title='low'),
            make_row(HIGH_ID_VIDEO, version_ts=100, title='high'),
        ]
        stats: WriteStats = await self.writer.upsert_scrape(rows)

        self.assertEqual(stats.written, 2)
        self.assertEqual(stats.stale, 0)
        self.assertEqual(stats.revived, 0)
        stored: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE, [row.doc_id for row in rows]
        )
        self.assertEqual(len(stored), 2)
        for row in rows:
            self.assertIn(row.doc_id, stored)
            fetched: IndexRow = stored[row.doc_id]
            self.assertEqual(fetched.title, row.title)
            self.assertTrue(fetched.listable())

    async def test_ingested_ts_kept_on_update(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(version_ts=100, ingested_ts=1_000)]
        )
        await self.writer.upsert_scrape(
            [make_row(version_ts=200, title='new', ingested_ts=9_000)]
        )
        doc_id: int = decode_video_id(LOW_ID_VIDEO)
        stored: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE, [doc_id]
        )
        self.assertEqual(stored[doc_id].title, 'new')
        self.assertEqual(stored[doc_id].ingested_ts, 1_000)

    async def test_keyed_locks_released(self) -> None:
        video_ids: list[str] = [encode_video_id(100 + i) for i in range(10)]
        tasks = [
            self.writer.upsert_scrape(
                [make_row(video_ids[i % 10], version_ts=i + 1)]
            )
            for i in range(100)
        ]
        await asyncio.gather(*tasks)

        self.assertEqual(len(self.writer._locks), 0)

    async def test_unclaimed_video_no_pod_query(self) -> None:
        spy: SqlSpy = SqlSpy(self.client)
        writer: CatalogueWriter = CatalogueWriter(spy, self.cache)
        self.assertEqual(writer._pod_claimed, set())

        rows: list[IndexRow] = [
            make_row(encode_video_id(200 + i), version_ts=10)
            for i in range(10)
        ]
        stats: WriteStats = await writer.upsert_scrape(rows)

        self.assertEqual(stats.written, 10)
        self.assertTrue(spy.queries)
        for query in spy.queries:
            self.assertNotIn('pod_videos', query)

    async def test_older_version_rejected(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(version_ts=200, title='v2')]
        )
        stats: WriteStats = await self.writer.upsert_scrape(
            [make_row(version_ts=100, title='v1')]
        )

        self.assertEqual(stats.written, 0)
        self.assertEqual(stats.stale, 1)
        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
            )
        )[decode_video_id(LOW_ID_VIDEO)]
        self.assertEqual(stored.title, 'v2')
        self.assertEqual(stored.version_ts, 200)

    async def test_equal_version_rejected(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(version_ts=150, title='first')]
        )
        stats: WriteStats = await self.writer.upsert_scrape(
            [make_row(version_ts=150, title='second')]
        )

        self.assertEqual(stats.written, 0)
        self.assertEqual(stats.stale, 1)
        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
            )
        )[decode_video_id(LOW_ID_VIDEO)]
        self.assertEqual(stored.title, 'first')

    async def test_delete_tombstone_keeps_identity(self) -> None:
        row: IndexRow = make_row(version_ts=50, title='to delete')
        await self.writer.upsert_scrape([row])

        await self.writer.delete_scrape(LOW_ID_VIDEO, 100)

        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [row.doc_id]
            )
        )[row.doc_id]
        self.assertEqual(stored.doc_id, row.doc_id)
        self.assertEqual(stored.source_table, 'scrape')
        self.assertEqual(stored.source_key, row.source_key)
        self.assertEqual(stored.asset_id, row.asset_id)
        self.assertEqual(stored.origin, row.origin)
        self.assertEqual(
            stored.publisher_asset_id, row.publisher_asset_id
        )
        self.assertEqual(stored.version_ts, 100)
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.title, '')
        self.assertEqual(stored.channel_name, '')
        self.assertEqual(stored.published_ts, 0)
        self.assertEqual(stored.category_ids, [])
        self.assertFalse(stored.listable())

    async def test_delete_invalidates_detail_cache(self) -> None:
        row: IndexRow = make_row(version_ts=50)
        await self.writer.upsert_scrape([row])
        key: str = detail_cache_key(UUID(row.asset_id))
        await self.cache.set(key, 'cached')
        self.assertEqual(await self.cache.get(key), 'cached')

        await self.writer.delete_scrape(LOW_ID_VIDEO, 100)

        self.assertIsNone(await self.cache.get(key))

    async def test_newer_upsert_invalidates_detail_cache(self) -> None:
        row: IndexRow = make_row(version_ts=50, title='old')
        await self.writer.upsert_scrape([row])
        key: str = detail_cache_key(UUID(row.asset_id))
        await self.cache.set(key, 'cached')

        # An older version is rejected and leaves the cache alone
        await self.writer.upsert_scrape([make_row(version_ts=40)])
        self.assertEqual(await self.cache.get(key), 'cached')

        await self.writer.upsert_scrape(
            [make_row(version_ts=60, title='new')]
        )
        self.assertIsNone(await self.cache.get(key))

    async def test_backfill_cannot_resurrect(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(version_ts=10, title='old')]
        )
        await self.writer.delete_scrape(LOW_ID_VIDEO, 100)
        stats: WriteStats = await self.writer.upsert_scrape(
            [make_row(version_ts=50, title='backfill')]
        )

        self.assertEqual(stats.written, 0)
        self.assertEqual(stats.stale, 1)
        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
            )
        )[decode_video_id(LOW_ID_VIDEO)]
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.title, '')
        self.assertFalse(stored.listable())

    async def test_delete_without_row_writes_tombstone(self) -> None:
        await self.writer.delete_scrape(HIGH_ID_VIDEO, 100)

        doc_id: int = decode_video_id(HIGH_ID_VIDEO)
        stored: IndexRow = (
            await self.client.get(SourceTable.SCRAPE, [doc_id])
        )[doc_id]
        self.assertEqual(stored.doc_id, doc_id)
        self.assertEqual(stored.source_table, 'scrape')
        self.assertEqual(
            stored.source_key, scrape_source_key(HIGH_ID_VIDEO)
        )
        self.assertEqual(
            stored.asset_id, str(video_asset_id(HIGH_ID_VIDEO))
        )
        self.assertEqual(stored.origin, str(ORIGIN_SCRAPE_EXCHANGE))
        self.assertEqual(stored.publisher_asset_id, HIGH_ID_VIDEO)
        self.assertEqual(stored.version_ts, 100)
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.title, '')
        self.assertFalse(stored.listable())

    async def test_lazy_delete_uses_stored_version(self) -> None:
        row: IndexRow = make_row(version_ts=100, title='v100')
        await self.writer.upsert_scrape([row])

        await self.writer.lazy_delete_scrape(LOW_ID_VIDEO)
        stored: IndexRow = (
            await self.client.get(SourceTable.SCRAPE, [row.doc_id])
        )[row.doc_id]
        self.assertEqual(stored.version_ts, 101)
        self.assertTrue(stored.lazy_deleted)
        self.assertFalse(stored.deleted)
        self.assertFalse(stored.listable())

        stale: WriteStats = await self.writer.upsert_scrape(
            [make_row(version_ts=100, title='v100 again')]
        )
        self.assertEqual(stale.written, 0)
        self.assertEqual(stale.stale, 1)
        stored = (
            await self.client.get(SourceTable.SCRAPE, [row.doc_id])
        )[row.doc_id]
        self.assertTrue(stored.lazy_deleted)
        self.assertEqual(stored.version_ts, 101)

        revived: WriteStats = await self.writer.upsert_scrape(
            [make_row(version_ts=150, title='v150')]
        )
        self.assertEqual(revived.written, 1)
        self.assertEqual(revived.revived, 1)
        stored = (
            await self.client.get(SourceTable.SCRAPE, [row.doc_id])
        )[row.doc_id]
        self.assertFalse(stored.lazy_deleted)
        self.assertEqual(stored.version_ts, 150)
        self.assertEqual(stored.title, 'v150')
        self.assertTrue(stored.listable())

    async def test_lazy_delete_unknown_id_noop(self) -> None:
        await self.writer.lazy_delete_scrape(LOW_ID_VIDEO)

        stored: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
        )
        self.assertEqual(stored, {})

    async def test_concurrent_versions_converge(self) -> None:
        versions: list[int] = list(range(1, 21))
        random.Random(7).shuffle(versions)
        await asyncio.gather(
            *[
                self.writer.upsert_scrape(
                    [make_row(version_ts=v, title=f'v{v}')]
                )
                for v in versions
            ]
        )

        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
            )
        )[decode_video_id(LOW_ID_VIDEO)]
        self.assertEqual(stored.version_ts, max(versions))
        self.assertEqual(stored.title, f'v{max(versions)}')

    async def test_batch_keeps_highest_version_per_id(self) -> None:
        stats: WriteStats = await self.writer.upsert_scrape(
            [
                make_row(version_ts=300, title='high'),
                make_row(version_ts=100, title='low'),
                make_row(version_ts=200, title='mid'),
            ]
        )

        self.assertEqual(stats.written, 1)
        self.assertEqual(stats.stale, 0)
        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
            )
        )[decode_video_id(LOW_ID_VIDEO)]
        self.assertEqual(stored.version_ts, 300)
        self.assertEqual(stored.title, 'high')

    async def test_revived_counts(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(version_ts=100, title='old')]
        )
        await self.writer.delete_scrape(LOW_ID_VIDEO, 100)
        stats: WriteStats = await self.writer.upsert_scrape(
            [make_row(version_ts=150, title='new')]
        )

        self.assertEqual(stats.written, 1)
        self.assertEqual(stats.revived, 1)
        stored: IndexRow = (
            await self.client.get(
                SourceTable.SCRAPE, [decode_video_id(LOW_ID_VIDEO)]
            )
        )[decode_video_id(LOW_ID_VIDEO)]
        self.assertFalse(stored.deleted)
        self.assertFalse(stored.lazy_deleted)
        self.assertEqual(stored.title, 'new')
        self.assertTrue(stored.listable())


if __name__ == '__main__':
    unittest.main()
