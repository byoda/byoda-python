#!/usr/bin/env python3
'''
Unit tests for BYO.Tube catalogue queries and cursors.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import base64
import unittest

from typing import Any
from uuid import UUID

from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import encode_video_id
from byotubesvr.catalogue.identity import scrape_source_key
from byotubesvr.catalogue.identity import to_unsigned
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.queries import InvalidCursor
from byotubesvr.catalogue.queries import ListSelector
from byotubesvr.catalogue.queries import ListSort
from byotubesvr.catalogue.queries import alternative_sources
from byotubesvr.catalogue.queries import decode_cursor
from byotubesvr.catalogue.queries import detail_row
from byotubesvr.catalogue.queries import encode_cursor
from byotubesvr.catalogue.queries import list_videos
from byotubesvr.catalogue.queries import search_videos
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.schema import LISTABLE_SQL

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.manticore_server import manticore_url

SECRET: bytes = b'test-secret'
OTHER_SECRET: bytes = b'other-secret'
MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
CHANNEL_ID: UUID = UUID('44444444-4444-4444-4444-444444444444')


class FakeManticore:
    '''
    Records queries and returns a fixed result set.
    '''

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.queries: list[str] = []
        self.rows: list[dict[str, Any]] = rows or []

    async def sql(self, query: str) -> list[dict[str, Any]]:
        self.queries.append(query)
        return [{'data': self.rows}]


def make_row(
    doc_id: int,
    table: SourceTable = SourceTable.SCRAPE,
    title: str = 'a title',
    published_ts: int = 1_000_000,
    view_count: int = 0,
    **overrides: Any,
) -> IndexRow:
    fields: dict[str, Any] = {
        'doc_id': doc_id,
        'title': title,
        'channel_name': 'a channel',
        'source_table': table.value,
        'source_key': f'{table.value}:{doc_id}',
        'asset_id': '',
        'origin': (
            str(ORIGIN_SCRAPE_EXCHANGE)
            if table == SourceTable.SCRAPE
            else str(MEMBER_ID)
        ),
        'publisher_asset_id': '',
        'channel_id': '',
        'publisher_channel_id': '',
        'published_ts': published_ts,
        'ingested_ts': published_ts,
        'version_ts': 10,
        'view_count': view_count,
        'like_count': 0,
        'category_ids': [],
    }
    fields.update(overrides)
    return IndexRow(**fields)


class ByotubeCursorTest(unittest.TestCase):
    def test_cursor_round_trip(self) -> None:
        cursor: str = encode_cursor(
            SECRET, ListSort.RECENT, 1_000, SourceTable.SCRAPE, -5
        )
        self.assertEqual(
            decode_cursor(SECRET, cursor, ListSort.RECENT),
            (1_000, 'scrape', -5),
        )

    def test_cursor_round_trip_any_tag_bytes(self) -> None:
        # About 12% of HMAC tags contain a newline byte; every cursor must
        # still decode
        for sql_id in range(-1000, 1000):
            cursor: str = encode_cursor(
                SECRET, ListSort.RECENT, 5, SourceTable.SCRAPE, sql_id
            )
            self.assertEqual(
                decode_cursor(SECRET, cursor, ListSort.RECENT),
                (5, SourceTable.SCRAPE.value, sql_id),
            )

    def test_invalid_cursor_rejected(self) -> None:
        cursor: str = encode_cursor(
            SECRET, ListSort.RECENT, 100, SourceTable.POD, -7
        )
        raw: bytearray = bytearray(
            base64.urlsafe_b64decode(cursor)
        )
        raw[-1] ^= 0x01
        tampered: str = base64.urlsafe_b64encode(
            bytes(raw)
        ).decode('ascii')

        with self.assertRaises(InvalidCursor):
            decode_cursor(SECRET, tampered, ListSort.RECENT)
        with self.assertRaises(InvalidCursor):
            decode_cursor(SECRET, cursor, ListSort.VIEWS)

        other: str = encode_cursor(
            OTHER_SECRET, ListSort.RECENT, 100,
            SourceTable.POD, -7,
        )
        with self.assertRaises(InvalidCursor):
            decode_cursor(SECRET, other, ListSort.RECENT)
        with self.assertRaises(InvalidCursor):
            decode_cursor(SECRET, 'garbage', ListSort.RECENT)


class ByotubeSearchWindowTest(unittest.IsolatedAsyncioTestCase):
    async def test_search_window_cap(self) -> None:
        mc = FakeManticore()
        rows = await search_videos(mc, 'a', 990, 10)
        self.assertEqual(rows, [])
        self.assertEqual(len(mc.queries), 1)

        with self.assertRaises(ValueError):
            await search_videos(mc, 'a', 990, 20)
        self.assertEqual(len(mc.queries), 1)


class ByotubeQueriesTest(unittest.IsolatedAsyncioTestCase):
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
        self.cats: CategoryDictionary = await CategoryDictionary.setup(
            dragonfly_store_url()
        )

    async def asyncTearDown(self) -> None:
        await self.cats.close()
        await self.client.close()

    async def seed(
        self, scrape_rows: list[IndexRow], pod_rows: list[IndexRow]
    ) -> None:
        if scrape_rows:
            await self.client.replace(SourceTable.SCRAPE, scrape_rows)
        if pod_rows:
            await self.client.replace(SourceTable.POD, pod_rows)

    async def page_all(
        self, sel: ListSelector, first: int
    ) -> list[tuple[IndexRow, str]]:
        rows: list[tuple[IndexRow, str]] = []
        after: str | None = None
        while True:
            page, has_next = await list_videos(
                self.client, self.cats, SECRET, sel, first, after
            )
            rows.extend(page)
            if not has_next:
                break
            after = page[-1][1]
        return rows

    async def seed_filter_rows(self) -> None:
        music_id, news_id = await self.cats.ids_for(['Music', 'News'])
        scrape_rows: list[IndexRow] = []
        pod_rows: list[IndexRow] = []
        for index in range(1, 31):
            if index <= 10:
                category_ids: list[int] = [music_id]
            elif index <= 20:
                category_ids = [news_id]
            else:
                category_ids = []

            if index <= 20:
                target = scrape_rows
                overrides: dict[str, Any] = {
                    'origin': str(ORIGIN_SCRAPE_EXCHANGE),
                    'publisher_channel_id': 'UCa' if index <= 10 else '',
                    'channel_id': '',
                }
            else:
                target = pod_rows
                overrides = {
                    'origin': str(MEMBER_ID),
                    'publisher_channel_id': '',
                    'channel_id': str(CHANNEL_ID),
                }

            target.append(
                make_row(
                    index,
                    SourceTable.SCRAPE
                    if index <= 20
                    else SourceTable.POD,
                    title=f'video {index}',
                    published_ts=1_000,
                    view_count=index,
                    is_short=index <= 15,
                    category_ids=category_ids,
                    **overrides,
                )
            )
        await self.seed(scrape_rows, pod_rows)

    async def test_equal_timestamps_no_dupes_or_gaps(self) -> None:
        timestamps = (1_000, 2_000, 3_000)
        scrape_rows: list[IndexRow] = []
        pod_rows: list[IndexRow] = []
        for index in range(30):
            timestamp = timestamps[index % 3]
            scrape_rows.append(
                make_row(index + 1, published_ts=timestamp)
            )
            pod_rows.append(
                make_row(
                    1_000 + index,
                    SourceTable.POD,
                    published_ts=timestamp,
                )
            )
        await self.seed(scrape_rows, pod_rows)

        rows = await self.page_all(
            ListSelector(sort=ListSort.RECENT), 7
        )
        ids: list[int] = [row.doc_id for row, _ in rows]
        self.assertEqual(len(ids), 60)
        self.assertEqual(len(set(ids)), 60)

        expected: list[int] = [
            row.doc_id
            for row in sorted(
                scrape_rows + pod_rows,
                key=lambda row: (
                    row.published_ts, row.source_table, row.sql_id
                ),
                reverse=True,
            )
        ]
        self.assertEqual(ids, expected)

    async def test_high_ids_paginate(self) -> None:
        low_ids: list[str] = []
        high_ids: list[str] = []
        candidate: int = 1
        while len(low_ids) < 20:
            video_id: str = encode_video_id(candidate)
            if decode_video_id(video_id) < 2**63:
                low_ids.append(video_id)
            candidate += 1
        # Manticore 32.1.3 leaves id -2**63 (unsigned 2**63) out of
        # distributed-table results, so the high ids start just above it
        candidate = 2**63 + 1
        while len(high_ids) < 20:
            video_id = encode_video_id(candidate)
            if decode_video_id(video_id) >= 2**63:
                high_ids.append(video_id)
            candidate += 1
        self.assertTrue(
            all(decode_video_id(video_id) < 2**63 for video_id in low_ids)
        )
        self.assertTrue(
            all(
                decode_video_id(video_id) >= 2**63
                for video_id in high_ids
            )
        )

        published_ts: int = 5_000
        rows: list[IndexRow] = []
        for video_id in low_ids + high_ids:
            rows.append(
                make_row(
                    decode_video_id(video_id),
                    title=f'video {video_id}',
                    published_ts=published_ts,
                    source_key=scrape_source_key(video_id),
                    publisher_asset_id=video_id,
                )
            )
        await self.seed(rows, [])

        paged = await self.page_all(
            ListSelector(sort=ListSort.RECENT), 3
        )
        ids: list[int] = [row.doc_id for row, _ in paged]
        self.assertEqual(len(ids), 40)
        self.assertEqual(len(set(ids)), 40)

        results = await self.client.sql(
            'SELECT id FROM videos '
            f'WHERE {LISTABLE_SQL} AND published_ts = {published_ts} '
            'ORDER BY id DESC LIMIT 100 OPTION max_matches=100'
        )
        expected: list[int] = [
            to_unsigned(int(doc['id']))
            for doc in results[0].get('data', [])
        ]
        self.assertEqual(ids, expected)

    async def test_deep_page(self) -> None:
        rows: list[IndexRow] = [
            make_row(
                index + 1,
                title=f'video {index}',
                published_ts=index + 1,
            )
            for index in range(5_000)
        ]
        await self.seed(rows, [])

        page: list[tuple[IndexRow, str]] = []
        after: str | None = None
        sel = ListSelector(sort=ListSort.RECENT)
        for _ in range(100):
            page, has_next = await list_videos(
                self.client, self.cats, SECRET, sel, 20, after
            )
            self.assertTrue(has_next)
            after = page[-1][1]

        page_ids: list[int] = [row.doc_id for row, _ in page]
        results = await self.client.sql(
            'SELECT id FROM videos '
            f'WHERE {LISTABLE_SQL} '
            'ORDER BY published_ts DESC, source_table DESC, id DESC '
            'LIMIT 5000 OPTION max_matches=5000'
        )
        full: list[int] = [
            to_unsigned(int(doc['id']))
            for doc in results[0].get('data', [])
        ]
        self.assertEqual(page_ids, full[99 * 20: 100 * 20])

    async def test_category_filter(self) -> None:
        await self.seed_filter_rows()
        rows, has_next = await list_videos(
            self.client, self.cats, SECRET,
            ListSelector(category='Music'), 100, None,
        )
        self.assertEqual(
            sorted(row.doc_id for row, _ in rows),
            list(range(1, 11)),
        )
        self.assertFalse(has_next)

        rows, has_next = await list_videos(
            self.client, self.cats, SECRET,
            ListSelector(category='Unknown Category'), 100, None,
        )
        self.assertEqual(rows, [])
        self.assertFalse(has_next)

    async def test_short_filter(self) -> None:
        await self.seed_filter_rows()
        short_rows, _ = await list_videos(
            self.client, self.cats, SECRET,
            ListSelector(short=True), 100, None,
        )
        self.assertEqual(
            sorted(row.doc_id for row, _ in short_rows),
            list(range(1, 16)),
        )

        normal_rows, _ = await list_videos(
            self.client, self.cats, SECRET,
            ListSelector(short=False), 100, None,
        )
        self.assertEqual(
            sorted(row.doc_id for row, _ in normal_rows),
            list(range(16, 31)),
        )

    async def test_scrape_channel_filter(self) -> None:
        await self.seed_filter_rows()
        rows, _ = await list_videos(
            self.client, self.cats, SECRET,
            ListSelector(publisher_channel_id='UCa'), 100, None,
        )
        self.assertEqual(
            sorted(row.doc_id for row, _ in rows),
            list(range(1, 11)),
        )

    async def test_pod_channel_filter(self) -> None:
        await self.seed_filter_rows()
        rows, _ = await list_videos(
            self.client, self.cats, SECRET,
            ListSelector(member_id=MEMBER_ID, channel_id=CHANNEL_ID),
            100, None,
        )
        self.assertEqual(
            sorted(row.doc_id for row, _ in rows),
            list(range(21, 31)),
        )

    async def test_hidden_rows_excluded_from_lists_and_search(
        self,
    ) -> None:
        visible = make_row(1, title='visible alpha', published_ts=100)
        hidden_rows = [
            make_row(2, title='hidden alpha', deleted=True),
            make_row(3, title='hidden alpha', lazy_deleted=True),
            make_row(4, title='hidden alpha', hidden_dedup=True),
            make_row(5, title='hidden alpha', unhealthy=True),
        ]
        await self.seed([visible] + hidden_rows, [])

        page, _ = await list_videos(
            self.client, self.cats, SECRET, ListSelector(), 10, None
        )
        self.assertEqual(
            [row.doc_id for row, _ in page], [1]
        )
        found = await search_videos(self.client, 'alpha', 0, 10)
        self.assertEqual(
            [row.doc_id for row, _ in found], [1]
        )

    async def test_detail_row_includes_hidden_pod(self) -> None:
        asset_id = UUID('22222222-2222-2222-2222-222222222222')
        hidden = make_row(
            21, SourceTable.POD,
            title='hidden pod',
            asset_id=str(asset_id),
            origin=str(MEMBER_ID),
            channel_id=str(CHANNEL_ID),
            hidden_dedup=True,
            unhealthy=True,
        )
        deleted_asset = UUID('33333333-3333-3333-3333-333333333333')
        deleted_row = make_row(
            22, SourceTable.POD,
            title='deleted pod',
            asset_id=str(deleted_asset),
            origin=str(MEMBER_ID),
            deleted=True,
        )
        scrape_asset = UUID('55555555-5555-5555-5555-555555555555')
        scrape_row = make_row(
            1, title='scrape detail', asset_id=str(scrape_asset)
        )
        await self.seed([scrape_row], [hidden, deleted_row])

        row = await detail_row(self.client, asset_id, MEMBER_ID)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.doc_id, 21)
        self.assertTrue(row.hidden_dedup)
        self.assertTrue(row.unhealthy)

        scrape_detail = await detail_row(
            self.client, scrape_asset, None
        )
        self.assertIsNotNone(scrape_detail)
        assert scrape_detail is not None
        self.assertEqual(scrape_detail.doc_id, 1)

        self.assertIsNone(
            await detail_row(self.client, deleted_asset, MEMBER_ID)
        )

    async def test_search_cursors(self) -> None:
        rows: list[IndexRow] = [
            make_row(
                index + 1,
                title=f'a item {index}',
                published_ts=100 + index,
            )
            for index in range(20)
        ]
        await self.seed(rows, [])

        found = await search_videos(self.client, 'a', 10, 5)
        self.assertEqual(len(found), 5)
        self.assertEqual(
            [cursor for _, cursor in found],
            ['10', '11', '12', '13', '14'],
        )

    async def test_search_escapes_operators(self) -> None:
        first = make_row(1, title='a "b" c')
        second = make_row(2, title='x@y|z -(w)')
        await self.seed([first, second], [])

        found = await search_videos(
            self.client, 'a "b" c', 0, 10
        )
        self.assertEqual(
            [row.doc_id for row, _ in found], [1]
        )
        found = await search_videos(
            self.client, 'x@y|z -(w)', 0, 10
        )
        self.assertEqual(
            [row.doc_id for row, _ in found], [2]
        )

    async def test_search_prefix_last_term(self) -> None:
        await self.seed(
            [make_row(1, title='hello world')], []
        )
        for text in ('hel', 'hello wor', 'hello world'):
            found = await search_videos(self.client, text, 0, 10)
            self.assertEqual(
                [row.doc_id for row, _ in found], [1], text
            )
        found = await search_videos(self.client, 'hel wor', 0, 10)
        self.assertEqual(found, [])

    async def test_alternative_sources(self) -> None:
        video_id: str = 'dQw4w9WgXcQ'
        hidden = make_row(
            21, SourceTable.POD,
            publisher_asset_id=video_id,
            hidden_dedup=True,
        )
        unhealthy = make_row(
            22, SourceTable.POD,
            publisher_asset_id=video_id,
            hidden_dedup=True,
            unhealthy=True,
        )
        deleted = make_row(
            23, SourceTable.POD,
            publisher_asset_id=video_id,
            hidden_dedup=True,
            deleted=True,
        )
        await self.seed([], [hidden, unhealthy, deleted])

        rows = await alternative_sources(self.client, video_id)
        self.assertEqual([row.doc_id for row in rows], [21])


if __name__ == '__main__':
    unittest.main()
