#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube catalogue writer for pod rows.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from typing import Any
from unittest.mock import patch
from uuid import UUID

from redis.asyncio import Redis

from byotubesvr.catalogue.identity import pod_source_key
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.queries import due_pod_rows_query
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.writer import CatalogueWriter
from byotubesvr.catalogue.writer import REFRESH_INTERVAL_MS
from byotubesvr.catalogue.writer import detail_cache_key

from tests.lib.dragonfly_server import dragonfly_cache_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.manticore_server import manticore_url

MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
ASSET_A: UUID = UUID('22222222-2222-2222-2222-222222222222')
ASSET_B: UUID = UUID('33333333-3333-3333-3333-333333333333')
COLLISION_BASE: int = 9_000_000_000_000_000_000


def fake_pod_doc_id(
    member_id: UUID, asset_id: UUID, probe: int = 0
) -> int:
    return COLLISION_BASE + probe


def make_asset(index: int) -> UUID:
    return UUID(f'00000000-0000-0000-0000-{index:012d}')


def make_pod_row(
    member_id: UUID = MEMBER_ID,
    asset_id: UUID = ASSET_A,
    version_ts: int = 100,
    title: str = 'a title',
    **overrides: Any,
) -> IndexRow:
    fields: dict[str, Any] = {
        'doc_id': 0,
        'title': title,
        'channel_name': 'a channel',
        'source_table': SourceTable.POD.value,
        'source_key': pod_source_key(member_id, asset_id),
        'asset_id': str(asset_id),
        'origin': str(member_id),
        'publisher_asset_id': '',
        'channel_id': str(asset_id),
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


class ByotubeWriterPodTest(unittest.IsolatedAsyncioTestCase):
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
        self.now: int = 1_000_000
        self.writer: CatalogueWriter = CatalogueWriter(
            self.client, self.cache, clock=lambda: self.now
        )

    async def asyncTearDown(self) -> None:
        await self.cache.aclose()
        await self.client.close()

    async def pod_id(
        self, member_id: UUID, asset_id: UUID
    ) -> int:
        doc_id, _ = await self.writer._find_pod_doc(
            member_id, asset_id
        )
        return doc_id

    async def get_pod(
        self, member_id: UUID, asset_id: UUID
    ) -> IndexRow:
        doc_id: int = await self.pod_id(member_id, asset_id)
        stored: dict[int, IndexRow] = await self.client.get(
            SourceTable.POD, [doc_id]
        )
        return stored[doc_id]

    async def test_pod_unavailable_tombstone_blocks_older(self) -> None:
        await self.writer.upsert_pod(
            make_pod_row(version_ts=5, title='old')
        )
        await self.writer.pod_unavailable(MEMBER_ID, ASSET_A, 10)

        stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(stored.deleted)
        self.assertFalse(stored.listable())
        self.assertEqual(stored.version_ts, 10)
        self.assertEqual(stored.title, '')

        await self.writer.upsert_pod(
            make_pod_row(version_ts=5, title='older')
        )
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(stored.deleted)
        self.assertFalse(stored.listable())
        self.assertEqual(stored.version_ts, 10)
        self.assertEqual(stored.title, '')

        await self.writer.upsert_pod(
            make_pod_row(version_ts=20, title='revived')
        )
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(stored.deleted)
        self.assertTrue(stored.listable())
        self.assertEqual(stored.version_ts, 20)
        self.assertEqual(stored.title, 'revived')

    async def test_older_unavailable_ignored(self) -> None:
        await self.writer.upsert_pod(
            make_pod_row(
                version_ts=20,
                title='alive',
                publisher_asset_id='yt-video',
            )
        )
        await self.writer.pod_unavailable(MEMBER_ID, ASSET_A, 10)

        stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(stored.deleted)
        self.assertTrue(stored.listable())
        self.assertEqual(stored.version_ts, 20)
        self.assertEqual(stored.title, 'alive')

    async def test_pod_tombstone_invalidates_cache(self) -> None:
        key: str = detail_cache_key(ASSET_A)
        await self.writer.upsert_pod(make_pod_row(version_ts=10))
        await self.cache.set(key, 'cached')
        self.assertEqual(await self.cache.get(key), 'cached')

        await self.writer.pod_removed(MEMBER_ID, ASSET_A)

        self.assertIsNone(await self.cache.get(key))
        stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.version_ts, 11)

        await self.writer.upsert_pod(
            make_pod_row(version_ts=20, title='alive again')
        )
        await self.cache.set(key, 'cached again')
        self.assertEqual(await self.cache.get(key), 'cached again')

        await self.writer.pod_unavailable(MEMBER_ID, ASSET_A, 25)

        self.assertIsNone(await self.cache.get(key))
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.version_ts, 25)

    async def test_pod_removed_blocks_resync(self) -> None:
        row: IndexRow = make_pod_row(version_ts=10, title='sync')
        await self.writer.upsert_pod(row)
        await self.writer.pod_removed(MEMBER_ID, ASSET_A)

        stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.version_ts, 11)
        self.assertEqual(stored.title, '')

        await self.writer.upsert_pod(row)

        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(stored.deleted)
        self.assertFalse(stored.listable())
        self.assertEqual(stored.version_ts, 11)
        self.assertEqual(stored.title, '')

    async def test_ingested_ts_kept_on_update(self) -> None:
        await self.writer.upsert_pod(
            make_pod_row(version_ts=100, ingested_ts=1_000)
        )
        await self.writer.upsert_pod(
            make_pod_row(version_ts=200, title='v2', ingested_ts=9_000)
        )
        stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertEqual(stored.title, 'v2')
        self.assertEqual(stored.ingested_ts, 1_000)

        await self.writer.pod_refresh_ok(
            MEMBER_ID,
            ASSET_A,
            make_pod_row(version_ts=300, title='v3', ingested_ts=9_500),
            3_600_000,
        )
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertEqual(stored.title, 'v3')
        self.assertEqual(stored.ingested_ts, 1_000)

    async def test_refresh_same_version_updates_bookkeeping(
        self,
    ) -> None:
        await self.writer.upsert_pod(
            make_pod_row(version_ts=100, title='v1')
        )
        stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        before_next: int = stored.next_refresh_ts
        self.assertEqual(
            before_next, self.now + REFRESH_INTERVAL_MS
        )

        await self.writer.pod_refresh_failed(
            MEMBER_ID, ASSET_A, max_failures=5, backoff_ms=500
        )
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertEqual(stored.refresh_failures, 1)

        self.now = 5_000_000
        await self.writer.pod_refresh_ok(
            MEMBER_ID,
            ASSET_A,
            make_pod_row(version_ts=100, title='changed'),
            3_600_000,
        )

        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertEqual(stored.title, 'v1')
        self.assertEqual(stored.version_ts, 100)
        self.assertEqual(stored.last_verified_ts, 5_000_000)
        self.assertEqual(
            stored.next_refresh_ts, 5_000_000 + 3_600_000
        )
        self.assertGreater(stored.next_refresh_ts, before_next)
        self.assertEqual(stored.refresh_failures, 0)
        self.assertFalse(stored.unhealthy)

    async def test_refresh_failures_mark_unhealthy(self) -> None:
        await self.writer.upsert_pod(
            make_pod_row(version_ts=100, title='ok')
        )
        interval_ms: int = 3_600_000
        for attempt in range(1, 3):
            await self.writer.pod_refresh_failed(
                MEMBER_ID, ASSET_A, max_failures=3,
                backoff_ms=1_000
            )
            stored: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
            self.assertEqual(stored.refresh_failures, attempt)
            self.assertFalse(stored.unhealthy)

        await self.writer.pod_refresh_failed(
            MEMBER_ID, ASSET_A, max_failures=3, backoff_ms=1_000
        )
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertEqual(stored.refresh_failures, 3)
        self.assertTrue(stored.unhealthy)
        self.assertFalse(stored.listable())
        self.assertEqual(
            stored.next_refresh_ts, self.now + 1_000
        )

        self.now = 2_000_000
        await self.writer.pod_refresh_ok(
            MEMBER_ID, ASSET_A, None, interval_ms
        )
        stored = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(stored.unhealthy)
        self.assertTrue(stored.listable())
        self.assertEqual(stored.refresh_failures, 0)
        self.assertEqual(stored.last_verified_ts, 2_000_000)
        self.assertEqual(
            stored.next_refresh_ts, 2_000_000 + interval_ms
        )
        self.assertEqual(stored.title, 'ok')

    async def test_unhealthy_and_dedup_rows_still_due(self) -> None:
        hidden: UUID = make_asset(1)
        unhealthy: UUID = make_asset(2)
        deleted: UUID = make_asset(3)
        future: UUID = make_asset(4)
        for index, asset in enumerate(
            (hidden, unhealthy, deleted, future), start=1
        ):
            await self.writer.upsert_pod(
                make_pod_row(
                    asset_id=asset,
                    version_ts=1,
                    title=f'row{index}',
                )
            )

        hidden_id: int = await self.pod_id(MEMBER_ID, hidden)
        unhealthy_id: int = await self.pod_id(
            MEMBER_ID, unhealthy
        )
        deleted_id: int = await self.pod_id(MEMBER_ID, deleted)
        future_id: int = await self.pod_id(MEMBER_ID, future)

        await self.client.update_flags(
            SourceTable.POD, hidden_id,
            hidden_dedup=1, next_refresh_ts=4_000
        )
        await self.client.update_flags(
            SourceTable.POD, unhealthy_id,
            unhealthy=1, next_refresh_ts=5_000
        )
        await self.client.update_flags(
            SourceTable.POD, deleted_id,
            deleted=1, next_refresh_ts=3_000
        )
        await self.client.update_flags(
            SourceTable.POD, future_id,
            next_refresh_ts=20_000
        )

        due: list[IndexRow] = await due_pod_rows_query(
            self.client, 10_000, 10
        )
        self.assertEqual(
            [row.doc_id for row in due],
            [hidden_id, unhealthy_id],
        )

    async def test_pod_hash_collision_probes(self) -> None:
        with patch(
            'byotubesvr.catalogue.writer.pod_doc_id',
            new=fake_pod_doc_id,
        ):
            await self.writer.upsert_pod(
                make_pod_row(
                    asset_id=ASSET_A,
                    version_ts=10,
                    title='A',
                )
            )
            await self.writer.upsert_pod(
                make_pod_row(
                    asset_id=ASSET_B,
                    version_ts=10,
                    title='B',
                )
            )

            stored: dict[int, IndexRow] = await self.client.get(
                SourceTable.POD,
                [COLLISION_BASE, COLLISION_BASE + 1],
            )
            self.assertEqual(len(stored), 2)
            row_a: IndexRow = stored[COLLISION_BASE]
            row_b: IndexRow = stored[COLLISION_BASE + 1]
            self.assertEqual(
                row_a.source_key,
                pod_source_key(MEMBER_ID, ASSET_A),
            )
            self.assertEqual(
                row_b.source_key,
                pod_source_key(MEMBER_ID, ASSET_B),
            )
            self.assertEqual(row_a.asset_id, str(ASSET_A))
            self.assertEqual(row_b.asset_id, str(ASSET_B))
            self.assertEqual(row_a.title, 'A')
            self.assertEqual(row_b.title, 'B')

    async def test_collided_row_lifecycle(self) -> None:
        with patch(
            'byotubesvr.catalogue.writer.pod_doc_id',
            new=fake_pod_doc_id,
        ):
            await self.writer.upsert_pod(
                make_pod_row(
                    asset_id=ASSET_A,
                    version_ts=10,
                    title='A',
                )
            )
            await self.writer.upsert_pod(
                make_pod_row(
                    asset_id=ASSET_B,
                    version_ts=10,
                    title='B',
                )
            )
            first_before: IndexRow = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE]
                )
            )[COLLISION_BASE]
            snapshot: dict[str, Any] = first_before.model_dump()

            self.now = 5_000_000
            await self.writer.pod_refresh_ok(
                MEMBER_ID,
                ASSET_B,
                make_pod_row(
                    asset_id=ASSET_B,
                    version_ts=30,
                    title='B2',
                ),
                3_600_000,
            )
            second: IndexRow = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE + 1]
                )
            )[COLLISION_BASE + 1]
            self.assertEqual(second.title, 'B2')
            self.assertEqual(second.version_ts, 30)
            self.assertEqual(second.last_verified_ts, 5_000_000)
            first: IndexRow = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE]
                )
            )[COLLISION_BASE]
            self.assertEqual(first.model_dump(), snapshot)

            await self.writer.pod_refresh_failed(
                MEMBER_ID, ASSET_B,
                max_failures=2, backoff_ms=500
            )
            second = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE + 1]
                )
            )[COLLISION_BASE + 1]
            self.assertEqual(second.refresh_failures, 1)
            self.assertFalse(second.unhealthy)
            first = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE]
                )
            )[COLLISION_BASE]
            self.assertEqual(first.model_dump(), snapshot)

            await self.writer.pod_refresh_failed(
                MEMBER_ID, ASSET_B,
                max_failures=2, backoff_ms=500
            )
            second = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE + 1]
                )
            )[COLLISION_BASE + 1]
            self.assertEqual(second.refresh_failures, 2)
            self.assertTrue(second.unhealthy)
            first = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE]
                )
            )[COLLISION_BASE]
            self.assertEqual(first.model_dump(), snapshot)

            await self.writer.pod_removed(MEMBER_ID, ASSET_B)
            second = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE + 1]
                )
            )[COLLISION_BASE + 1]
            self.assertTrue(second.deleted)
            self.assertEqual(second.version_ts, 31)
            self.assertEqual(
                second.source_key,
                pod_source_key(MEMBER_ID, ASSET_B),
            )
            first = (
                await self.client.get(
                    SourceTable.POD, [COLLISION_BASE]
                )
            )[COLLISION_BASE]
            self.assertEqual(first.model_dump(), snapshot)
            self.assertEqual(
                first.source_key,
                pod_source_key(MEMBER_ID, ASSET_A),
            )


if __name__ == '__main__':
    unittest.main()
