#!/usr/bin/env python3
'''
Unit tests for the Manticore and Dragonfly test containers.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

import httpx

from redis import Redis

from byotubesvr.catalogue.identity import to_signed
from byotubesvr.catalogue.identity import to_unsigned

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import restart_dragonfly_store
from tests.lib.manticore_server import manticore_url


class ByotubeTestContainersTest(unittest.TestCase):
    def _manticore_sql(self, query: str) -> list[dict]:
        response: httpx.Response = httpx.post(
            f'{manticore_url()}/sql',
            params={'mode': 'raw', 'query': query},
            timeout=30.0,
        )
        self.assertEqual(response.status_code, 200, response.text)
        # mode=raw returns one result object per statement, with the
        # rows of a SELECT under 'data'
        results: list[dict] = response.json()
        self.assertIsInstance(results, list)
        self.assertEqual(results[0].get('error', ''), '', results)
        return results[0].get('data', [])

    def test_manticore_columnar_rt_table(self) -> None:
        table: str = 'test_columnar_videos'
        self._manticore_sql(f'DROP TABLE IF EXISTS {table}')
        self._manticore_sql(
            f'CREATE TABLE {table} ('
            'title text stored, '
            'is_family_safe bool engine=\'rowwise\', '
            'category_ids multi64, '
            'publisher_channel_id string'
            ') engine=\'columnar\''
        )

        doc_id: int = 10147761149933278492
        response: httpx.Response = httpx.post(
            f'{manticore_url()}/insert',
            json={
                'index': table,
                'id': doc_id,
                'doc': {
                    'title': 'hello world',
                    'is_family_safe': 0,
                    'category_ids': [3, 7],
                    'publisher_channel_id': 'UCabc',
                },
            },
            timeout=30.0,
        )
        self.assertIn(response.status_code, (200, 201), response.text)

        sql_id: int = to_signed(doc_id)
        self._manticore_sql(
            f'UPDATE {table} SET is_family_safe=1 '
            f'WHERE id={sql_id}'
        )

        rows: list[dict] = self._manticore_sql(
            f'SELECT id, title, is_family_safe, category_ids, '
            f'publisher_channel_id FROM {table} WHERE id={sql_id}'
        )
        self.assertEqual(len(rows), 1)
        row: dict = rows[0]
        self.assertEqual(to_unsigned(int(row['id'])), doc_id)
        self.assertEqual(row['title'], 'hello world')
        self.assertEqual(int(row['is_family_safe']), 1)
        self.assertEqual(
            # SQL returns a multi-value attribute as '3,7'
            sorted(int(v) for v in row['category_ids'].split(',')), [3, 7]
        )
        self.assertEqual(row['publisher_channel_id'], 'UCabc')

    def test_dragonfly_streams_and_json(self) -> None:
        client: Redis = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        stream: str = 'test:byotube:stream'
        group: str = 'test-group'
        try:
            client.delete(stream)
            first_id: str = client.xadd(stream, {'field': 'value'})
            client.xgroup_create(stream, group, id='0', mkstream=True)

            messages = client.xreadgroup(
                group, 'consumer1', {stream: '>'}, count=10
            )
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0][1][0][0], first_id)
            self.assertEqual(messages[0][1][0][1], {'field': 'value'})
            self.assertEqual(client.xack(stream, group, first_id), 1)
            self.assertEqual(client.xpending(stream, group)['pending'], 0)

            second_id: str = client.xadd(stream, {'field': 'pending'})
            messages = client.xreadgroup(
                group, 'consumer1', {stream: '>'}, count=10
            )
            self.assertEqual(messages[0][1][0][0], second_id)

            claimed = client.xautoclaim(
                stream, group, 'consumer2',
                min_idle_time=0, start_id='0-0', count=10,
            )
            self.assertEqual(claimed[1][0][0], second_id)
            self.assertEqual(
                claimed[1][0][1], {'field': 'pending'}
            )
            self.assertEqual(client.xack(stream, group, second_id), 1)
        finally:
            client.close()

    def test_dragonfly_jsonpath_ops(self) -> None:
        client: Redis = Redis.from_url(dragonfly_store_url())
        key: str = 'test:byotube:links'
        selector: str = '$[?(@.remote_member_id==\'x\')]'
        try:
            client.delete(key)
            client.json().set(key, '$', [])
            client.json().arrappend(
                key, '$', {'remote_member_id': 'x', 'relation': 'friend'}
            )
            client.json().arrappend(
                key, '$', {'remote_member_id': 'y', 'relation': 'friend'}
            )

            matches = client.json().get(key, selector)
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]['remote_member_id'], 'x')

            deleted: int = client.json().delete(key, selector)
            self.assertEqual(deleted, 1)
        finally:
            client.close()

    def test_dragonfly_store_restart_keeps_keys(self) -> None:
        key: str = 'test:byotube:persist'
        client: Redis = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        try:
            client.set(key, 'persisted')
        finally:
            client.close()

        restart_dragonfly_store()

        client = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        try:
            self.assertEqual(client.get(key), 'persisted')
        finally:
            client.close()


if __name__ == '__main__':
    unittest.main()
