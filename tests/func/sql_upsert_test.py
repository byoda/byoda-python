"""Transactional append and upsert on both pod stores."""

import asyncio
import unittest
from tempfile import TemporaryDirectory
from time import time
from uuid import uuid4

from byoda import config
from byoda.datamodel.origin import Origin
from byoda.datamodel.table import RowChange, Table
from byoda.datamodel.table import UpsertDenied, UpsertIncomplete
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import DataOperationType, IdType
from byoda.util.api_client.api_client import ApiClient

from tests.lib.fixtures import REMOTE_MEMBER_ID, SERVICE_ID, setup_upsert_pod


class SqlUpsertTests:
    async def asyncSetUp(self) -> None:
        test_dir = self.enterContext(
            TemporaryDirectory(prefix='byoda-upsert-')
        )
        account, _ = await setup_upsert_pod(
            test_dir, self.store_type, pubsub=False
        )
        self.server = config.server
        self.addAsyncCleanup(self.server.data_store.close)
        self.addAsyncCleanup(self.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        self.member = await account.get_membership(SERVICE_ID)
        self.origin = Origin(IdType.MEMBER, str(self.member.member_id))
        self.remote = Origin(IdType.MEMBER, str(REMOTE_MEMBER_ID))
        self.data = {
            'voter': self.origin.id,
            'target_type': 'member',
            'target_id': str(uuid4()),
            'relation': 'like',
            'score': 1,
        }
        self.key = {
            name: self.data[name] for name in ('target_type', 'target_id')
        }

    def store(self, name):
        if name == 'test_feed':
            return self.server.cache_store
        return self.server.data_store

    async def upsert(self, data, name='test_votes', *, origin=None,
                     origin_class_name=None, allow_insert=True,
                     allow_update=True) -> RowChange:
        store = self.store(name)
        table = store.get_table(self.member.member_id, name)
        return await store.upsert(
            self.member.member_id, self.member.schema.data_classes[name], data,
            origin or self.origin, origin_class_name, allow_insert,
            allow_update, set(table.required_fields),
        )

    async def rows(self, name='test_votes') -> list[dict]:
        store = self.store(name)
        table = store.get_table(self.member.member_id, name)
        return await store.backend.execute(
            f'SELECT rowid, * FROM {table.storage_table_name} ORDER BY rowid',
            self.member.member_id, fetchall=True,
        )

    async def test_append_returns_row_change(self) -> None:
        name = 'test_votes_received'
        change = await self.store(name).append_row(
            self.member.member_id, self.member.schema.data_classes[name],
            self.data, 'append-cursor', self.remote.id, self.remote.id_type,
        )
        self.assertIsInstance(change, RowChange)
        self.assertTrue(change.created)
        self.assertIsNone(change.old)
        self.assertIsNone(change.old_meta)
        self.assertEqual(change.new, self.data)
        self.assertEqual(change.new_meta.origin, self.remote)
        self.assertEqual(change.new_meta.cursor, 'append-cursor')
        self.assertEqual(change.rowid, (await self.rows(name))[0]['rowid'])

    async def test_insert_then_patch(self) -> None:
        name = 'test_votes_received'
        # Identical keys from different origins select different rows.
        await self.upsert(self.data, name)
        created = await self.upsert(self.data, name, origin=self.remote)
        updated = await self.upsert(
            self.key | {'relation': 'dislike'}, name, origin=self.remote,
            allow_insert=False,
        )
        self.assertTrue(created.created)
        self.assertFalse(updated.created)
        self.assertEqual(updated.rowid, created.rowid)
        self.assertEqual(updated.old, created.new)
        self.assertEqual(updated.old_meta, created.new_meta)
        self.assertEqual(updated.old['relation'], 'like')
        self.assertEqual(updated.new, self.data | {'relation': 'dislike'})
        self.assertEqual(updated.new_meta.origin, self.remote)
        rows = await self.rows(name)
        self.assertEqual(
            {row['id']: row['_relation'] for row in rows},
            {self.origin.id: 'like', self.remote.id: 'dislike'},
        )

    async def test_null_is_absent(self) -> None:
        await self.upsert(self.data)
        updated = await self.upsert(
            self.key | {'voter': None, 'score': None, 'relation': 'dislike'}
        )
        self.assertEqual(updated.new, self.data | {'relation': 'dislike'})

    async def test_key_never_changes(self) -> None:
        await self.upsert(self.data)
        equivalent_key = self.key | {
            'target_id': self.key['target_id'].replace('-', '').upper()
        }
        updated = await self.upsert(
            equivalent_key | {'score': 2}, origin=self.remote,
        )
        self.assertEqual(updated.new, self.data | {'score': 2})
        self.assertEqual(updated.new_meta.origin, self.origin)
        self.assertEqual(len(await self.rows()), 1)

    async def test_denied_insert(self) -> None:
        with self.assertRaises(UpsertDenied) as error:
            await self.upsert(self.data, allow_insert=False)
        self.assertEqual(error.exception.action, DataOperationType.APPEND)
        self.assertEqual(await self.rows(), [])

    async def test_denied_update(self) -> None:
        await self.upsert(self.data, allow_update=False)
        before = await self.rows()
        with self.assertRaises(UpsertDenied) as error:
            await self.upsert(
                self.data | {'relation': 'dislike'}, allow_update=False
            )
        self.assertEqual(error.exception.action, DataOperationType.UPDATE)
        self.assertEqual(await self.rows(), before)

    async def test_incomplete_insert_writes_nothing(self) -> None:
        with self.assertRaises(UpsertIncomplete):
            await self.upsert(self.key | {'voter': None})
        self.assertEqual(await self.rows(), [])

    async def test_cursor_from_merged_row(self) -> None:
        table = self.store('test_votes').get_table(
            self.member.member_id, 'test_votes'
        )
        created = await self.upsert(self.data)
        self.assertEqual(
            created.new_meta.cursor,
            Table.get_cursor_hash(
                self.data, self.origin.id, table.required_fields
            ),
        )
        updated = await self.upsert(
            self.key | {'relation': 'dislike'}, origin=self.remote,
        )
        merged = self.data | {'relation': 'dislike'}
        self.assertEqual(
            updated.new_meta.cursor,
            Table.get_cursor_hash(
                merged, self.origin.id, table.required_fields
            ),
        )

    async def test_concurrent_first_upserts(self) -> None:
        changes = await asyncio.gather(
            self.upsert(self.data),
            self.upsert(self.data | {'relation': 'dislike'}),
        )
        self.assertEqual(sum(change.created for change in changes), 1)
        updated, created = sorted(changes, key=lambda change: change.created)
        self.assertEqual(updated.old['relation'], created.new['relation'])
        self.assertNotEqual(updated.new['relation'], created.new['relation'])
        self.assertEqual(updated.rowid, created.rowid)
        rows = await self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['_relation'], updated.new['relation'])

    async def test_cache_only_expiry_reset(self) -> None:
        name = 'test_feed'
        store = self.store(name)
        table = store.get_table(self.member.member_id, name)
        before = int(time())
        created = await self.upsert(
            self.data, name, origin_class_name='source'
        )
        self.assertTrue(created.created)
        self.assertGreaterEqual(
            (await self.rows(name))[0]['expires'],
            before + table.expires_after,
        )
        await store.backend.execute(
            f'UPDATE {table.storage_table_name} SET expires = 1',
            self.member.member_id,
        )
        before = int(time())
        updated = await self.upsert(
            self.key | {'score': 2}, name, origin_class_name='other',
        )
        self.assertNotIn('expires', updated.new)
        self.assertEqual(updated.new_meta, created.new_meta)
        row, = await self.rows(name)
        self.assertGreaterEqual(row['expires'], before + table.expires_after)
        self.assertEqual(row['origin_class_name'], 'source')


class TestPostgresUpsert(SqlUpsertTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES


class TestSqliteUpsert(SqlUpsertTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE
