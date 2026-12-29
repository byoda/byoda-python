"""SQL key constraints and origin-aware appends on both pod stores."""

import unittest
from copy import copy
from hashlib import sha256
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient, Response

from byoda import config
from byoda.datamodel.memberdata import MemberData
from byoda.datamodel.sqltable import ArraySqlTable
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import IdType
from byoda.exceptions import ByodaValueError
from byoda.util.api_client.api_client import ApiClient

from tests.lib.fixtures import REMOTE_MEMBER_ID, SERVICE_ID
from tests.lib.fixtures import as_caller, setup_upsert_pod


class SqlKeysTests:
    async def asyncSetUp(self) -> None:
        test_dir = self.enterContext(TemporaryDirectory(prefix='byoda-keys-'))
        account, self.app = await setup_upsert_pod(
            test_dir, self.store_type, pubsub=False
        )
        self.server = config.server
        self.addAsyncCleanup(self.server.data_store.close)
        self.addAsyncCleanup(self.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        self.member = await account.get_membership(SERVICE_ID)
        self.backend = self.server.data_store.backend
        self.data = {
            'voter': str(self.member.member_id),
            'target_type': 'member',
            'target_id': str(uuid4()),
            'relation': 'like',
            'score': 1,
        }

    def table(self, name: str = 'test_votes') -> ArraySqlTable:
        store = (
            self.server.cache_store if name == 'test_feed'
            else self.server.data_store
        )
        return store.get_table(self.member.member_id, name)

    async def append(self, data: dict) -> int:
        return await MemberData.append_data(
            self.server, self.member, 'test_votes', data,
            self.member.member_id, IdType.MEMBER, None,
        )

    async def post_append(self, client: AsyncClient, name: str) -> Response:
        return await client.post(
            f'/api/v1/data/{SERVICE_ID}/{name}/append',
            json={'data': self.data},
        )

    async def execute(self, stmt: str):
        return await self.backend.execute(
            stmt, self.member.member_id, fetchall=True,
        )

    async def indexes(self, table: ArraySqlTable) -> dict[str, str]:
        name = table.storage_table_name
        if self.store_type == DataStoreType.POSTGRES:
            rows = await self.execute(
                'SELECT indexname, indexdef FROM pg_indexes '
                f"WHERE schemaname = 'public' AND tablename = '{name}'"
            )
            return {row['indexname']: row['indexdef'] for row in rows}
        rows = await self.execute(
            'SELECT name, sql FROM sqlite_master '
            f"WHERE type = 'index' AND tbl_name = '{name}'"
        )
        return {row['name']: row['sql'] for row in rows}

    async def test_unique_index_created(self) -> None:
        for name in ('test_votes', 'test_votes_received', 'test_feed'):
            with self.subTest(array=name):
                columns = ['_target_type', '_target_id']
                if name != 'test_votes':
                    columns.extend(['id_type', 'id'])
                table = self.table(name)
                table_name = table.storage_table_name
                index_name = f'BYODA_PK_{table_name}_target_id_target_type'
                self.assertEqual(table.key_index_name, index_name)
                self.assertEqual(table.key_columns, columns)
                # Reconciliation can run again at startup.
                await table.create()
                indexes = await self.indexes(table)
                index_sql = indexes[index_name]
                self.assertIn('CREATE UNIQUE INDEX', index_sql)
                self.assertEqual(
                    index_sql.split('(')[-1].rstrip(')').split(', '), columns
                )
                if self.store_type == DataStoreType.POSTGRES:
                    rows = await self.execute(
                        'SELECT attname AS name, attnotnull AS required '
                        'FROM pg_attribute WHERE attrelid = '
                        f"'{table.storage_table_name}'::regclass"
                    )
                    required = {row['name'] for row in rows if row['required']}
                else:
                    rows = await self.execute(
                        f'PRAGMA table_info({table.storage_table_name})'
                    )
                    required = {row['name'] for row in rows if row['notnull']}
                self.assertTrue(set(columns) <= required)

    async def test_long_index_name_shortened(self) -> None:
        schema = self.member.schema
        array = copy(schema.data_classes['test_votes'])
        array.name = 'long_' + 'table_' * 5 + 'fixture'
        array.referenced_class = copy(array.referenced_class)
        long_key_name = 'long_' + 'key_' * 18 + 'name'
        array.referenced_class.primary_key_name = long_key_name
        table = ArraySqlTable(array, self.backend, self.member.member_id)
        prefix = f'BYODA_PK_{table.storage_table_name}'
        full_name = f'{prefix}_{long_key_name}'
        digest = sha256(full_name.encode()).hexdigest()[:12]
        self.assertEqual(table.key_index_name, f'{prefix[:50]}_{digest}')
        self.assertLessEqual(len(table.key_index_name.encode()), 63)
        await table.create()
        self.assertIn(table.key_index_name, await self.indexes(table))
        short_table = self.table()
        self.assertEqual(
            short_table.key_index_name,
            f'BYODA_PK_{short_table.storage_table_name}_target_id_target_type',
        )

    async def test_duplicate_key_rejected(self) -> None:
        self.assertEqual(await self.append(self.data), 1)
        with self.assertRaises((ValueError, RuntimeError)):
            await self.append(self.data | {'score': 2})

    async def test_same_key_two_origins(self) -> None:
        async with AsyncClient(
            transport=ASGITransport(app=self.app),
            base_url='http://testserver',
        ) as client:
            for writer in (self.member.member_id, REMOTE_MEMBER_ID):
                with as_caller(self.app, IdType.MEMBER, writer):
                    response = await self.post_append(
                        client, 'test_votes_received'
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), 1)
        table = self.table('test_votes_received')
        rows = await self.execute(f'SELECT id FROM {table.storage_table_name}')
        self.assertCountEqual(
            [row['id'] for row in rows],
            [str(self.member.member_id), str(REMOTE_MEMBER_ID)],
        )

    async def test_missing_key_rejected_before_sql(self) -> None:
        data = self.data.copy()
        del data['target_type']
        with patch.object(self.backend, 'execute') as execute:
            with self.assertRaises(ByodaValueError):
                await self.append(data)
            execute.assert_not_called()

    async def test_null_key_rejected_before_sql(self) -> None:
        with patch.object(self.backend, 'execute') as execute:
            with self.assertRaises(ByodaValueError):
                await self.append(self.data | {'target_id': None})
            execute.assert_not_called()

    async def test_missing_origin_rejected_on_marked_keyless_array(
        self,
    ) -> None:
        self.assertFalse(self.table('network_invites').key_index_name)
        with patch.object(self.backend, 'execute') as execute:
            with self.assertRaises(ByodaValueError):
                await MemberData.append_data(
                    self.server, self.member, 'network_invites', {},
                    None, None, None,
                )
            execute.assert_not_called()

    async def test_target_id_spellings_collide(self) -> None:
        uuid = self.data['target_id']
        upper = uuid.replace('-', '').upper()
        self.assertEqual(
            await self.append(self.data | {'target_id': upper}), 1
        )
        with self.assertRaises((ValueError, RuntimeError)):
            await self.append(self.data)
        rows = await self.execute(
            f'SELECT _target_id FROM {self.table().storage_table_name}'
        )
        self.assertEqual([row['_target_id'] for row in rows], [uuid])

    async def test_meta_indexes_exist(self) -> None:
        table = self.table()
        indexes = await self.indexes(table)
        for column in ('cursor', 'id'):
            name = f'BYODA_IDX_{table.storage_table_name}_{column}'
            if self.store_type == DataStoreType.POSTGRES:
                name = name.lower()
            self.assertTrue(indexes[name].endswith(f'({column})'))

    async def test_as_caller_service_identity(self) -> None:
        async with AsyncClient(
            transport=ASGITransport(app=self.app),
            base_url='http://testserver',
        ) as client:
            with as_caller(self.app, IdType.SERVICE, SERVICE_ID):
                response = await self.post_append(
                    client, 'test_votes_received'
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), 1)
                response = await self.post_append(client, 'test_votes')
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(
                    response.json()['detail'], 'Authentication failed'
                )
        self.assertFalse(self.app.dependency_overrides)
        table = self.table('test_votes_received')
        rows = await self.execute(
            f'SELECT id_type, id FROM {table.storage_table_name}'
        )
        self.assertEqual([(row['id_type'], row['id']) for row in rows],
                         [('service-', '16384')])


class TestPostgresKeys(SqlKeysTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES


class TestSqliteKeys(SqlKeysTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE
