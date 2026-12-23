#!/usr/bin/env python3
'''
Unit tests for the Parquet backfill and weekly gap fill.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import json
import unittest

from datetime import datetime
from datetime import timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from redis.asyncio import Redis

from byotubesvr.catalogue.backfill import backfill
from byotubesvr.catalogue.backfill import cli_main
from byotubesvr.catalogue.backfill import done_key
from byotubesvr.catalogue.backfill import new_weekly_archives
from byotubesvr.catalogue.backfill import progress_key
from byotubesvr.catalogue.backfill import weekly_gap_fill
from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import encode_video_id
from byotubesvr.catalogue.identity import scrape_source_key
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.write_queue import BackfillSpec
from byotubesvr.catalogue.write_queue import WriteOp
from byotubesvr.catalogue.write_queue import WriteRequest
from byotubesvr.catalogue.writer import CatalogueWriter

from tests.lib.dragonfly_server import dragonfly_cache_url
from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.manticore_server import manticore_url


def _ms(year: int, month: int, day: int) -> int:
    return int(
        datetime(year, month, day, tzinfo=timezone.utc).timestamp() * 1000
    )


def archive_record(
    video_id: str,
    title: str,
    created_ms: int,
    published_ms: int | None,
) -> dict[str, Any]:
    return {
        'video_id': video_id,
        'title': title,
        'created_timestamp': created_ms,
        'published_timestamp': published_ms,
        'channel_id': 'UC22BdTgxefuvUivrjesETjg',
        'channel_name': 'Test Channel',
        'channel_handle': 'testchannel',
        'view_count': 100,
        'like_count': 10,
        'duration': 60.0,
        'categories': ['Music'],
        'category': 'Music',
        'thumbnails': json.dumps({
            'high': {
                'url': 'https://img.example/video.jpg',
                'width': 480,
                'height': 360,
            },
        }),
        'channel_thumbnail': None,
        'aspect_ratio': 1.777,
        'locale': 'en-US',
        'is_family_safe': True,
        'age_restricted': False,
        'url': f'https://www.youtube.com/watch?v={video_id}',
        'embed_url': f'https://www.youtube.com/embed/{video_id}',
    }


def write_parquet(
    directory: str,
    name: str,
    records: list[dict[str, Any]],
    row_group_size: int | None = None,
) -> str:
    table = pa.Table.from_pylist(records)
    path: Path = Path(directory) / name
    pq.write_table(table, path, row_group_size=row_group_size)
    return name


def make_stream_row(
    video_id: str,
    version_ts: int,
    title: str,
) -> IndexRow:
    return IndexRow(
        doc_id=decode_video_id(video_id),
        title=title,
        channel_name='a channel',
        source_table=SourceTable.SCRAPE.value,
        source_key=scrape_source_key(video_id),
        asset_id=str(video_asset_id(video_id)),
        origin=str(ORIGIN_SCRAPE_EXCHANGE),
        publisher_asset_id=video_id,
        channel_id='channel-uuid',
        publisher_channel_id='UC123',
        published_ts=1_000_000,
        ingested_ts=1_000_000,
        version_ts=version_ts,
        view_count=42,
        like_count=7,
        category_ids=[3],
    )


class FailingWriter:
    '''
    Delegates to a real writer, raising when a listed video id is seen
    or when the configured call number is reached.
    '''

    def __init__(
        self,
        inner: CatalogueWriter,
        fail_ids: set[str] | None = None,
        fail_on_call: int | None = None,
    ) -> None:
        self._inner: CatalogueWriter = inner
        self._fail_ids: set[str] = fail_ids or set()
        self._fail_on_call: int | None = fail_on_call
        self.calls: int = 0

    async def upsert_scrape(self, rows: list[IndexRow]) -> Any:
        self.calls += 1
        if self._fail_on_call is not None and self.calls >= self._fail_on_call:
            raise RuntimeError('injected writer failure')
        if any(row.publisher_asset_id in self._fail_ids for row in rows):
            raise RuntimeError('injected writer failure')
        return await self._inner.upsert_scrape(rows)


class ByotubeNewWeeklyArchivesTest(unittest.TestCase):
    def test_new_weekly_archives_skips_done(self) -> None:
        with TemporaryDirectory() as directory:
            for name in (
                '2026-10-25-0001.parquet',
                '2026-11-01-0001.parquet',
                '2026-11-08-0001.parquet',
                'undated.parquet',
                '2026-11-15-0001.txt',
            ):
                (Path(directory) / name).write_bytes(b'')

            result: list[str] = new_weekly_archives(
                directory, {'2026-11-01-0001.parquet'}
            )

        self.assertEqual(
            result,
            ['2026-10-25-0001.parquet', '2026-11-08-0001.parquet'],
        )


class ByotubeBackfillTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client: ManticoreClient = await ManticoreClient.setup(
            manticore_url()
        )
        await self._reset_tables()
        flush_dragonfly()
        self.cache: Redis = Redis.from_url(
            dragonfly_cache_url(), decode_responses=True
        )
        self.store: Redis = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        self.categories: CategoryDictionary = (
            await CategoryDictionary.setup(dragonfly_store_url())
        )
        self.writer: CatalogueWriter = CatalogueWriter(
            self.client, self.cache
        )
        self.tmp: TemporaryDirectory = TemporaryDirectory()
        self.archive_dir: str = self.tmp.name

    async def asyncTearDown(self) -> None:
        await self.categories.close()
        await self.store.aclose()
        await self.cache.aclose()
        await self.client.close()
        self.tmp.cleanup()

    async def _reset_tables(self) -> None:
        for statement in (
            'DROP TABLE IF EXISTS videos',
            'DROP TABLE IF EXISTS scrape_videos',
            'DROP TABLE IF EXISTS pod_videos',
        ):
            await self.client.sql(statement)
        await self.client.ensure_tables()

    async def _stored(
        self, video_ids: list[str]
    ) -> dict[str, IndexRow]:
        rows: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE,
            [decode_video_id(video_id) for video_id in video_ids],
        )
        return {
            row.publisher_asset_id: row
            for row in rows.values()
        }

    async def test_date_filter(self) -> None:
        ids: list[str] = [
            encode_video_id(1000 + index) for index in range(7)
        ]
        created: int = 1_700_000_000_000
        write_parquet(self.archive_dir, '2026-10-25-0001.parquet', [
            archive_record(ids[0], 'a2026', created, _ms(2026, 6, 1)),
            archive_record(ids[1], 'a2015', created, _ms(2015, 1, 1)),
            archive_record(ids[2], 'anull', created, None),
        ])
        write_parquet(self.archive_dir, '2026-11-01-0001.parquet', [
            archive_record(ids[3], 'b2025', created, _ms(2025, 12, 31)),
            archive_record(ids[4], 'b2026', created, _ms(2026, 1, 1)),
        ])
        write_parquet(self.archive_dir, '2026-11-08-0001.parquet', [
            archive_record(ids[5], 'c2026', created, _ms(2026, 12, 31)),
            archive_record(ids[6], 'c2027', created, _ms(2027, 1, 1)),
        ])

        stats = await backfill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
            run_name='2026',
            published_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
            published_to=datetime(2027, 1, 1, tzinfo=timezone.utc),
        )

        self.assertEqual(stats.files_done, 3)
        self.assertEqual(stats.rows_read, 7)
        self.assertEqual(stats.rows_filtered, 4)
        self.assertEqual(stats.rows_written, 3)
        self.assertEqual(stats.rows_stale, 0)
        self.assertEqual(stats.rejected, {})

        stored = await self._stored(ids)
        self.assertEqual(
            set(stored), {ids[0], ids[4], ids[5]}
        )

    async def test_restart_same_catalogue(self) -> None:
        ids: list[str] = [
            encode_video_id(2000 + index) for index in range(3)
        ]
        created: int = 200_000_000_000
        published: int = _ms(2026, 6, 1)
        files: list[str] = [
            write_parquet(
                self.archive_dir, '2026-10-25-0001.parquet',
                [archive_record(ids[0], 'one', created, published)],
            ),
            write_parquet(
                self.archive_dir, '2026-11-01-0001.parquet',
                [archive_record(ids[1], 'two', created, published)],
            ),
            write_parquet(
                self.archive_dir, '2026-11-08-0001.parquet',
                [archive_record(ids[2], 'three', created, published)],
            ),
        ]

        failing = FailingWriter(self.writer, fail_ids={ids[1]})
        with self.assertRaises(RuntimeError):
            await backfill(
                self.archive_dir,
                failing,
                self.categories,
                self.store,
                run_name='restart',
                published_from=None,
                published_to=None,
            )

        done: set[str] = await self.store.smembers(done_key('restart'))
        self.assertEqual(done, {files[0]})
        progress: dict[str, str] = await self.store.hgetall(
            progress_key('restart')
        )
        self.assertNotIn(files[0], progress)

        stats = await backfill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
            run_name='restart',
            published_from=None,
            published_to=None,
        )
        self.assertEqual(stats.files_done, 2)
        resumed = await self._stored(ids)

        await self._reset_tables()
        await self.store.delete(done_key('uninterrupted'))
        await self.store.delete(progress_key('uninterrupted'))
        await backfill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
            run_name='uninterrupted',
            published_from=None,
            published_to=None,
        )
        uninterrupted = await self._stored(ids)

        self.assertEqual(
            {
                video_id: (row.title, row.version_ts)
                for video_id, row in resumed.items()
            },
            {
                video_id: (row.title, row.version_ts)
                for video_id, row in uninterrupted.items()
            },
        )
        self.assertEqual(set(resumed), set(ids))

    async def test_gap_fill_ignores_publish_date(self) -> None:
        ids: list[str] = [
            encode_video_id(3000), encode_video_id(3001)
        ]
        created: int = 1_700_000_000_000
        write_parquet(self.archive_dir, '2026-10-25-0001.parquet', [
            archive_record(ids[0], 'old', created, _ms(2015, 5, 1)),
            archive_record(ids[1], 'new', created, _ms(2026, 5, 1)),
        ])

        stats = await backfill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
            run_name='gap',
            published_from=None,
            published_to=None,
        )

        self.assertEqual(stats.rows_filtered, 0)
        self.assertEqual(stats.rows_written, 2)
        stored = await self._stored(ids)
        self.assertEqual(set(stored), set(ids))
        self.assertEqual(stored[ids[0]].published_ts, _ms(2015, 5, 1))

    async def test_older_archive_does_not_overwrite_stream(self) -> None:
        video_id: str = encode_video_id(4000)
        stream_version: int = 200_000_000_000
        archive_version: int = 100_000_000_000
        await self.writer.upsert_scrape([
            make_stream_row(video_id, stream_version, 'stream')
        ])
        write_parquet(self.archive_dir, '2026-10-25-0001.parquet', [
            archive_record(
                video_id, 'archive', archive_version, _ms(2026, 5, 1)
            ),
        ])

        stats = await backfill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
            run_name='older',
            published_from=None,
            published_to=None,
        )

        self.assertEqual(stats.rows_written, 0)
        self.assertEqual(stats.rows_stale, 1)
        stored = await self._stored([video_id])
        self.assertEqual(stored[video_id].title, 'stream')
        self.assertEqual(stored[video_id].version_ts, stream_version)

    async def test_backfill_and_stream_serialized(self) -> None:
        ids: list[str] = [
            encode_video_id(5000 + index) for index in range(10)
        ]
        archive_version: int = 150_000_000_000
        write_parquet(self.archive_dir, '2026-10-25-0001.parquet', [
            archive_record(
                video_id, 'archive', archive_version, _ms(2026, 5, 1)
            )
            for video_id in ids
        ])

        stream_versions: dict[str, list[int]] = {
            video_id: [] for video_id in ids
        }
        calls: list[Any] = []
        for index in range(200):
            video_id = ids[index % len(ids)]
            version: int = archive_version + (index - 100) * 10
            stream_versions[video_id].append(version)
            calls.append(self.writer.upsert_scrape([
                make_stream_row(
                    video_id, version, f'stream-{version}'
                )
            ]))

        await asyncio.gather(
            backfill(
                self.archive_dir,
                self.writer,
                self.categories,
                self.store,
                run_name='serialized',
                published_from=None,
                published_to=None,
            ),
            *calls,
        )

        stored = await self._stored(ids)
        for video_id in ids:
            highest = max(
                [archive_version, *stream_versions[video_id]]
            )
            self.assertEqual(stored[video_id].version_ts, highest)
            if highest == archive_version:
                self.assertEqual(stored[video_id].title, 'archive')
            else:
                self.assertEqual(
                    stored[video_id].title, f'stream-{highest}'
                )

    async def test_cli_enqueues_only(self) -> None:
        with patch.object(
            ManticoreClient,
            'setup',
            side_effect=AssertionError('Manticore must not be opened'),
        ), patch.object(
            CatalogueWriter,
            '__init__',
            side_effect=AssertionError('Writer must not be created'),
        ):
            entry_id: str = await cli_main([
                '--run', '2026',
                '--from', '2026-01-01',
                '--to', '2027-01-01',
                '--files', '2026-10-25-0001.parquet',
                '--store-url', dragonfly_store_url(),
            ])

        self.assertTrue(entry_id)
        entries: list[Any] = await self.store.xrange(
            'index-writes', '-', '+'
        )
        self.assertEqual(len(entries), 1)
        stored_id, fields = entries[0]
        self.assertEqual(stored_id, entry_id)
        req: WriteRequest = WriteRequest.model_validate_json(fields['req'])
        self.assertEqual(req.op, WriteOp.BACKFILL_START)
        self.assertIsInstance(req.backfill, BackfillSpec)
        self.assertEqual(req.backfill.run_name, '2026')
        self.assertEqual(
            req.backfill.published_from,
            datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(
            req.backfill.published_to,
            datetime(2027, 1, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(
            req.backfill.files, ['2026-10-25-0001.parquet']
        )

    async def test_weekly_checkpoint_keys(self) -> None:
        ids: list[str] = [
            encode_video_id(6000), encode_video_id(6001),
            encode_video_id(6002),
        ]
        created: int = 1_700_000_000_000
        published: int = _ms(2026, 5, 1)
        names: list[str] = [
            '2026-10-25-0001.parquet',
            '2026-11-01-0001.parquet',
            '2026-11-08-0001.parquet',
        ]
        for index, name in enumerate(names):
            write_parquet(self.archive_dir, name, [
                archive_record(
                    ids[index], f'weekly-{index}', created, published
                ),
            ])

        stats = await weekly_gap_fill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
        )
        self.assertEqual(stats.files_done, 3)
        self.assertEqual(
            await self.store.smembers(done_key('weekly')),
            set(names),
        )
        self.assertEqual(
            await self.store.hgetall(progress_key('weekly')), {}
        )

        new_name: str = '2026-11-15-0001.parquet'
        write_parquet(self.archive_dir, new_name, [
            archive_record(
                encode_video_id(6003),
                'weekly-new',
                created,
                published,
            ),
            archive_record(
                encode_video_id(6004), 'weekly-new-2', created, published
            ),
        ])
        stats = await weekly_gap_fill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
        )
        self.assertEqual(stats.files_done, 1)
        self.assertEqual(stats.rows_read, 2)
        self.assertEqual(
            await self.store.smembers(done_key('weekly')),
            set(names) | {new_name},
        )

    async def test_resumes_from_progress_row_group(self) -> None:
        ids: list[str] = [
            encode_video_id(7000 + index) for index in range(4)
        ]
        created: int = 1_700_000_000_000
        published: int = _ms(2026, 5, 1)
        name: str = '2026-10-25-0001.parquet'
        write_parquet(
            self.archive_dir,
            name,
            [
                archive_record(
                    video_id, f'rg-{video_id}', created, published
                )
                for video_id in ids
            ],
            row_group_size=2,
        )

        failing = FailingWriter(self.writer, fail_on_call=2)
        with self.assertRaises(RuntimeError):
            await backfill(
                self.archive_dir,
                failing,
                self.categories,
                self.store,
                run_name='midfile',
                published_from=None,
                published_to=None,
                files=[name],
                batch_size=2,
            )

        progress: dict[str, str] = await self.store.hgetall(
            progress_key('midfile')
        )
        self.assertEqual(progress, {name: '1'})
        self.assertEqual(
            await self.store.smembers(done_key('midfile')), set()
        )

        stats = await backfill(
            self.archive_dir,
            self.writer,
            self.categories,
            self.store,
            run_name='midfile',
            published_from=None,
            published_to=None,
            files=[name],
            batch_size=2,
        )
        self.assertEqual(stats.files_done, 1)
        self.assertEqual(stats.rows_read, 2)
        stored = await self._stored(ids)
        self.assertEqual(set(stored), set(ids))


if __name__ == '__main__':
    unittest.main()
