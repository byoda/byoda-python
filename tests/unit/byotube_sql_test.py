#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube catalogue SQL builders.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from byotubesvr.catalogue.sql import escape_query
from byotubesvr.catalogue.sql import list_sql
from byotubesvr.catalogue.sql import quote_sql_string
from byotubesvr.catalogue.sql import search_sql


class ByotubeSqlTest(unittest.TestCase):
    def test_escape_query_operators(self):
        self.assertEqual(
            escape_query('x@y|z -(w) "q"'),
            'x\\@y\\|z \\-\\(w\\) \\"q\\"'
        )

    def test_list_sql_keyset(self):
        sql: str = list_sql(
            ['category_ids = 3'],
            'published_ts',
            (100, 'scrape', -5),
            20,
        )
        self.assertIn(
            "published_ts < 100 OR (published_ts = 100 AND "
            "(source_table < 'scrape' OR "
            "(source_table = 'scrape' AND id < -5)))",
            sql,
        )
        self.assertIn('LIMIT 21', sql)
        self.assertIn('max_matches=21', sql)

    def test_list_sql_quotes_strings(self):
        quoted: str = quote_sql_string("O'Brien")
        self.assertEqual(quoted, "'O\\'Brien'")
        self.assertEqual(quote_sql_string('a\\b'), "'a\\\\b'")

        sql: str = list_sql(
            [f'locale = {quoted}'], 'published_ts', None, 20
        )
        self.assertIn(f'locale = {quoted}', sql)

    def test_search_sql_window(self):
        sql: str = search_sql('a', 990, 10)
        self.assertIn('LIMIT 990, 10', sql)
        self.assertIn('max_matches=1000', sql)

        with self.assertRaises(ValueError):
            search_sql('a', 990, 20)

    def test_search_prefix_last_term(self):
        self.assertIn("MATCH('hel*')", search_sql('hel', 0, 10))
        self.assertIn(
            "MATCH('hello wor*')", search_sql('hello wor', 0, 10)
        )
        self.assertIn("MATCH('a')", search_sql('a', 0, 10))
        self.assertIn(
            "MATCH('hello x\\\\@*')", search_sql('hello x@', 0, 10)
        )
        self.assertIn(
            "MATCH('hello \\\\-')", search_sql('hello -', 0, 10)
        )
        self.assertNotIn(
            "MATCH('hel*')", search_sql('hel', 0, 10, prefix_last=False)
        )
        self.assertIn(
            "MATCH('hel')", search_sql('hel', 0, 10, prefix_last=False)
        )
        with self.assertRaises(ValueError):
            search_sql('', 0, 10)
        with self.assertRaises(ValueError):
            search_sql('   ', 0, 10)


if __name__ == '__main__':
    unittest.main()
