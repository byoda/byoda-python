#!/usr/bin/env python3
'''
Unit tests for BYO.Tube catalogue deduplication and sweep.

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

from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import encode_video_id
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.writer import CatalogueWriter

from tests.lib.dragonfly_server import dragonfly_cache_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.manticore_server import manticore_url
from tests.unit.byotube_writer_pod_test import ASSET_A
from tests.unit.byotube_writer_pod_test import MEMBER_ID
from tests.unit.byotube_writer_pod_test import make_asset
from tests.unit.byotube_writer_pod_test import make_pod_row
from tests.unit.byotube_writer_scrape_test import make_row

VIDEO_ID: str = 'dQw4w9WgXcQ'


def pod_for(
    video_id: str,
    asset_id: UUID = ASSET_A,
    version_ts: int = 10,
    **overrides: Any,
) -> IndexRow:
    return make_pod_row(
        asset_id=asset_id,
        version_ts=version_ts,
        publisher_asset_id=video_id,
        **overrides,
    )


class ByotubeWriterDedupTest(unittest.IsolatedAsyncioTestCase):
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

    async def get_scrape(self, video_id: str) -> IndexRow | None:
        doc_id: int = decode_video_id(video_id)
        stored: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE, [doc_id]
        )
        return stored.get(doc_id)

    async def test_pod_first_then_scrape_hides_pod(self) -> None:
        await self.writer.upsert_pod(
            pod_for(VIDEO_ID, version_ts=10, title='pod')
        )
        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(pod.hidden_dedup)
        self.assertTrue(pod.listable())

        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        pod = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(pod.hidden_dedup)
        self.assertFalse(pod.listable())
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.listable())

    async def test_scrape_first_then_pod_hidden(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.listable())

        await self.writer.upsert_pod(
            pod_for(VIDEO_ID, version_ts=10, title='pod')
        )
        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(pod.hidden_dedup)
        self.assertFalse(pod.listable())
        scrape = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.listable())

    async def test_scrape_tombstone_unhides_healthy_pod(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        await self.writer.upsert_pod(
            pod_for(VIDEO_ID, version_ts=10, title='pod')
        )

        await self.writer.delete_scrape(VIDEO_ID, 100)

        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(pod.hidden_dedup)
        self.assertFalse(pod.unhealthy)
        self.assertTrue(pod.listable())
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.deleted)
        self.assertFalse(scrape.listable())

    async def test_scrape_tombstone_keeps_unhealthy_pod_hidden(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        await self.writer.upsert_pod(
            pod_for(VIDEO_ID, version_ts=10, title='pod')
        )
        await self.writer.pod_refresh_failed(
            MEMBER_ID, ASSET_A, max_failures=1, backoff_ms=1_000
        )

        await self.writer.delete_scrape(VIDEO_ID, 100)

        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(pod.hidden_dedup)
        self.assertTrue(pod.unhealthy)
        self.assertFalse(pod.listable())
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertFalse(scrape.listable())

    async def test_lazy_delete_unhides_pod(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        await self.writer.upsert_pod(
            pod_for(VIDEO_ID, version_ts=10, title='pod')
        )

        await self.writer.lazy_delete_scrape(VIDEO_ID)

        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(pod.hidden_dedup)
        self.assertTrue(pod.listable())
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.lazy_deleted)
        self.assertFalse(scrape.listable())

    async def test_concurrent_pod_and_scrape_writes(self) -> None:
        rng: random.Random = random.Random(123)
        pairs: list[tuple[str, UUID]] = [
            (encode_video_id(10_000 + i), make_asset(10 + i))
            for i in range(100)
        ]
        for index, (video_id, asset_id) in enumerate(pairs):
            tasks = [
                self.writer.upsert_pod(
                    pod_for(
                        video_id,
                        asset_id=asset_id,
                        version_ts=10,
                        title=f'pod{index}',
                    )
                ),
                self.writer.upsert_scrape(
                    [
                        make_row(
                            video_id,
                            version_ts=10,
                            title=f'scrape{index}',
                        )
                    ]
                ),
            ]
            if rng.random() < 0.5:
                tasks.reverse()
            await asyncio.gather(*tasks)

        for video_id, asset_id in pairs:
            pod: IndexRow = await self.get_pod(
                MEMBER_ID, asset_id
            )
            self.assertTrue(pod.hidden_dedup)
            self.assertFalse(pod.listable())
            scrape: IndexRow | None = await self.get_scrape(video_id)
            self.assertIsNotNone(scrape)
            assert scrape is not None
            self.assertTrue(scrape.listable())

    async def test_sweep_repairs_flag(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        await self.writer.upsert_pod(
            pod_for(VIDEO_ID, version_ts=10, title='pod')
        )
        doc_id: int = await self.pod_id(MEMBER_ID, ASSET_A)
        await self.client.update_flags(
            SourceTable.POD, doc_id, hidden_dedup=0
        )

        changed: int = await self.writer.sweep_dedup()

        self.assertEqual(changed, 1)
        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(pod.hidden_dedup)
        self.assertFalse(pod.listable())
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.listable())

    async def test_sweep_clears_flag(self) -> None:
        tombstoned_video: str = encode_video_id(20_001)
        missing_video: str = encode_video_id(20_002)
        asset_a: UUID = make_asset(1)
        asset_b: UUID = make_asset(2)
        await self.writer.delete_scrape(tombstoned_video, 100)
        await self.writer.upsert_pod(
            pod_for(tombstoned_video, asset_id=asset_a, version_ts=10)
        )
        await self.writer.upsert_pod(
            pod_for(missing_video, asset_id=asset_b, version_ts=10)
        )
        id_a: int = await self.pod_id(MEMBER_ID, asset_a)
        id_b: int = await self.pod_id(MEMBER_ID, asset_b)
        await self.client.update_flags(
            SourceTable.POD, id_a, hidden_dedup=1
        )
        await self.client.update_flags(
            SourceTable.POD, id_b, hidden_dedup=1
        )

        changed: int = await self.writer.sweep_dedup()

        self.assertEqual(changed, 2)
        pod_a: IndexRow = await self.get_pod(MEMBER_ID, asset_a)
        self.assertFalse(pod_a.hidden_dedup)
        self.assertTrue(pod_a.listable())
        pod_b: IndexRow = await self.get_pod(MEMBER_ID, asset_b)
        self.assertFalse(pod_b.hidden_dedup)
        self.assertTrue(pod_b.listable())
        scrape: IndexRow | None = await self.get_scrape(tombstoned_video)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.deleted)
        self.assertFalse(scrape.listable())
        self.assertIsNone(await self.get_scrape(missing_video))

    async def test_sweep_ignores_unclaimed(self) -> None:
        await self.writer.upsert_pod(
            make_pod_row(
                member_id=MEMBER_ID,
                asset_id=ASSET_A,
                version_ts=10,
                title='pod',
                publisher_asset_id='',
            )
        )
        doc_id: int = await self.pod_id(MEMBER_ID, ASSET_A)
        await self.client.update_flags(
            SourceTable.POD, doc_id, hidden_dedup=1
        )

        changed: int = await self.writer.sweep_dedup()

        self.assertEqual(changed, 0)
        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertTrue(pod.hidden_dedup)
        self.assertFalse(pod.listable())

    async def test_pod_without_youtube_id_never_hidden(self) -> None:
        await self.writer.upsert_scrape(
            [make_row(VIDEO_ID, version_ts=10, title='scrape')]
        )
        await self.writer.upsert_pod(
            make_pod_row(
                member_id=MEMBER_ID,
                asset_id=ASSET_A,
                version_ts=10,
                title='pod',
                publisher_asset_id='',
            )
        )

        self.assertEqual(await self.writer.sweep_dedup(), 0)
        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(pod.hidden_dedup)
        self.assertTrue(pod.listable())
        scrape: IndexRow | None = await self.get_scrape(VIDEO_ID)
        self.assertIsNotNone(scrape)
        assert scrape is not None
        self.assertTrue(scrape.listable())

    async def test_invalid_video_id_no_scrape_row(self) -> None:
        invalid_video: str = 'not-a-valid-id'
        await self.writer.upsert_pod(
            pod_for(invalid_video, version_ts=10, title='pod')
        )
        doc_id: int = await self.pod_id(MEMBER_ID, ASSET_A)
        await self.client.update_flags(
            SourceTable.POD, doc_id, hidden_dedup=1
        )

        changed: int = await self.writer.sweep_dedup()

        self.assertEqual(changed, 1)
        pod: IndexRow = await self.get_pod(MEMBER_ID, ASSET_A)
        self.assertFalse(pod.hidden_dedup)
        self.assertTrue(pod.listable())
        scrapes: list[IndexRow] = (
            await self.client.find_by_publisher_asset_id(
                SourceTable.SCRAPE, invalid_video
            )
        )
        self.assertEqual(scrapes, [])


if __name__ == '__main__':
    unittest.main()
