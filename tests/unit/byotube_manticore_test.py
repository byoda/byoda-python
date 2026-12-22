#!/usr/bin/env python3
'''
Unit tests for the Manticore catalogue client and schemas.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.schema import LISTABLE_SQL
from byotubesvr.catalogue.sql import search_sql

from tests.lib.manticore_server import manticore_url

HIGH_ID: int = 10147761149933278492


class ByotubeManticoreTest(unittest.IsolatedAsyncioTestCase):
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

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_schemas_identical(self) -> None:
        scrape_results = await self.client.sql('DESCRIBE scrape_videos')
        pod_results = await self.client.sql('DESCRIBE pod_videos')
        scrape_fields = scrape_results[0].get('data', [])
        pod_fields = pod_results[0].get('data', [])

        self.assertTrue(scrape_fields)
        self.assertEqual(scrape_fields, pod_fields)

    async def test_replace_and_get_high_id(self) -> None:
        row = IndexRow(
            doc_id=HIGH_ID,
            source_table='scrape',
            source_key='youtube:jNQXAC9IVRw',
            title='high document id',
            category_ids=[3, 7],
            is_family_safe=-1,
        )
        await self.client.replace(SourceTable.SCRAPE, [row])

        rows: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE, [HIGH_ID]
        )

        self.assertIn(HIGH_ID, rows)
        fetched: IndexRow = rows[HIGH_ID]
        self.assertEqual(fetched.doc_id, HIGH_ID)
        self.assertEqual(fetched.title, 'high document id')
        self.assertEqual(fetched.category_ids, [3, 7])
        self.assertEqual(fetched.is_family_safe, -1)

    async def test_update_flags_rowwise(self) -> None:
        row = IndexRow(
            doc_id=7,
            source_table='scrape',
            title='row-wise flags',
        )
        await self.client.replace(SourceTable.SCRAPE, [row])

        await self.client.update_flags(
            SourceTable.SCRAPE, row.doc_id, hidden_dedup=1
        )

        rows: dict[int, IndexRow] = await self.client.get(
            SourceTable.SCRAPE, [row.doc_id]
        )
        fetched: IndexRow = rows[row.doc_id]
        self.assertTrue(fetched.hidden_dedup)
        self.assertFalse(fetched.listable())

    async def test_distributed_query_both_tables(self) -> None:
        await self.client.replace(
            SourceTable.SCRAPE,
            [
                IndexRow(
                    doc_id=1,
                    source_table='scrape',
                    title='scrape video',
                )
            ],
        )
        await self.client.replace(
            SourceTable.POD,
            [
                IndexRow(
                    doc_id=2,
                    source_table='pod',
                    title='pod video',
                )
            ],
        )

        results = await self.client.sql(
            'SELECT source_table FROM videos '
            f'WHERE {LISTABLE_SQL}'
        )
        rows: list[dict] = results[0].get('data', [])
        tables: list[str] = sorted(
            str(row['source_table']) for row in rows
        )
        self.assertEqual(tables, ['pod', 'scrape'])

    async def test_get_and_find_more_than_20_rows(self) -> None:
        rows: list[IndexRow] = [
            IndexRow(
                doc_id=HIGH_ID + i if i % 2 else 100 + i,
                source_table='pod',
                publisher_asset_id='dQw4w9WgXcQ',
            )
            for i in range(50)
        ]
        await self.client.replace(SourceTable.POD, rows)

        fetched = await self.client.get(
            SourceTable.POD, [row.doc_id for row in rows]
        )
        self.assertEqual(set(fetched), {row.doc_id for row in rows})

        found = await self.client.find_by_publisher_asset_id(
            SourceTable.POD, 'dQw4w9WgXcQ'
        )
        self.assertEqual(len(found), 50)

    async def test_title_full_text_search(self) -> None:
        # A text field declared only 'stored' is not indexed; this pins
        # that title search finds Latin, CJK and Arabic titles and treats
        # query operators literally
        await self.client.replace(
            SourceTable.SCRAPE,
            [
                IndexRow(doc_id=1, source_table='scrape',
                         title='hello "world" 你好世界'),
                IndexRow(doc_id=2, source_table='scrape',
                         title='x@y|z -(w) مرحبا'),
            ],
        )
        for text, expected in (
            ('hello', [1]), ('hello "world"', [1]), ('你好', [1]),
            ('x@y|z -(w)', [2]), ('مرحبا', [2]),
        ):
            results = await self.client.sql(search_sql(text, 0, 10))
            ids: list[int] = [
                int(doc['id']) for doc in results[0].get('data', [])
            ]
            self.assertEqual(ids, expected, text)

    def test_listable_predicate(self) -> None:
        self.assertTrue(IndexRow(doc_id=1).listable())
        for flag in (
            'deleted',
            'lazy_deleted',
            'hidden_dedup',
            'unhealthy',
        ):
            row = IndexRow(doc_id=1, **{flag: 1})
            self.assertFalse(row.listable(), flag)


if __name__ == '__main__':
    unittest.main()
