"""Upsert through the generated pod API on SQLite and PostgreSQL."""

from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from byoda import config
from byoda.datamodel.origin import Origin
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import DataRequestType, IdType
from byoda.util.api_client.api_client import ApiClient
from tests.lib.fixtures import (
    REMOTE_MEMBER_ID, SERVICE_ID, as_caller, setup_upsert_pod,
)
from tests.lib.util import call_data_api_raw

VOTES = 'test_votes_received'
REMOTE = (IdType.MEMBER, REMOTE_MEMBER_ID)
SERVICE = (IdType.SERVICE, SERVICE_ID)


class RestUpsertTests:
    async def asyncSetUp(self) -> None:
        root = self.enterContext(TemporaryDirectory(prefix='byoda-upsert-'))
        account, self.app = await setup_upsert_pod(
            root, self.store_type, pubsub=False
        )
        self.store = config.server.data_store
        self.addAsyncCleanup(self.store.close)
        self.addAsyncCleanup(config.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        self.member = await account.get_membership(SERVICE_ID)
        self.owner = (IdType.MEMBER, self.member.member_id)
        self.key = {'target_type': 'member', 'target_id': str(uuid4())}
        self.vote = self.key | {
            'voter': str(REMOTE_MEMBER_ID), 'relation': 'like', 'score': 1,
        }

    async def post(self, action, caller, body, *, name=VOTES, status=200):
        with as_caller(self.app, *caller):
            result = await call_data_api_raw(
                SERVICE_ID, name, DataRequestType(action), data=body,
                app=self.app,
            )
        self.assertEqual(result.status_code, status, result.text)
        return result.json()

    async def upsert(self, caller, data, **kwargs):
        return await self.post('upsert', caller, {'data': data}, **kwargs)

    async def query(self, caller, name=VOTES):
        result = await self.post('query', caller, {}, name=name)
        return [edge['node'] for edge in result['edges']]

    async def test_upsert_creates_then_patches(self):
        for name in (VOTES, 'test_feed'):
            with self.subTest(array=name):
                self.assertEqual(
                    await self.upsert(REMOTE, self.vote, name=name),
                    {'count': 1, 'created': True},
                )
                self.assertEqual(
                    await self.upsert(
                        REMOTE, self.key | {
                            'relation': 'dislike', 'score': None,
                        }, name=name,
                    ),
                    {'count': 1, 'created': False},
                )
                row, = await self.query(REMOTE, name)
                self.assertEqual(row['relation'], 'dislike')
                self.assertEqual(row['score'], 1)
                self.assertEqual(row['target_id'], self.key['target_id'])

    async def test_append_duplicate_409(self):
        body = {'data': self.vote}
        self.assertEqual(await self.post('append', REMOTE, body), 1)
        await self.post('append', REMOTE, body, status=409)
        self.assertEqual(len(await self.query(REMOTE)), 1)

    async def test_upsert_on_keyless_array_400(self):
        result = await self.upsert(
            self.owner, {}, name='network_invites', status=400,
        )
        self.assertEqual(result, {'detail': 'upsert requires a primary key'})

    async def test_key_only_upsert_missing_required_400(self):
        await self.upsert(REMOTE, self.key, status=400)
        self.assertEqual(await self.query(REMOTE), [])

    async def test_append_only_caller(self):
        name = 'test_append_only'
        self.assertEqual(
            await self.upsert(REMOTE, self.vote, name=name),
            {'count': 1, 'created': True},
        )
        await self.upsert(
            REMOTE, self.key | {'score': 2}, name=name, status=403,
        )
        row, = await self.query(REMOTE, name)
        self.assertEqual(row['score'], 1)

    async def test_update_only_caller(self):
        name = 'test_update_only'
        await self.upsert(REMOTE, self.vote, name=name, status=403)
        self.assertEqual(await self.query(REMOTE, name), [])

        table = self.store.get_table(self.member.member_id, name)
        origin = Origin.from_columns(IdType.MEMBER.value, REMOTE_MEMBER_ID)
        await table.upsert(
            self.vote, origin, origin_class_name=None,
            allow_insert=True, allow_update=False,
            required_fields=set(table.required_fields),
        )
        self.assertEqual(
            await self.upsert(REMOTE, self.key | {'score': 2}, name=name),
            {'count': 1, 'created': False},
        )
        row, = await self.query(REMOTE, name)
        self.assertEqual(row['score'], 2)

    async def test_service_upsert_round_trip(self):
        self.assertEqual(
            await self.upsert(SERVICE, self.vote),
            {'count': 1, 'created': True},
        )
        table = self.store.get_table(self.member.member_id, VOTES)
        row, = await self.store.backend.execute(
            f'SELECT id_type, id FROM {table.storage_table_name}',
            table.member_id, fetchall=True,
        )
        self.assertEqual(row['id_type'], 'service-')
        self.assertEqual(row['id'], '16384')

    async def test_remote_reads_all_rows(self):
        for score, caller in enumerate((self.owner, REMOTE, SERVICE)):
            await self.upsert(caller, self.vote | {'score': score})
        rows = await self.query(REMOTE)
        self.assertCountEqual([row['score'] for row in rows], [0, 1, 2])

    async def test_write_denials_are_403(self):
        name = 'test_votes'
        for action, body in (
            ('append', {'data': self.vote}),
            ('update', {'key': self.key, 'data': {'score': 2}}),
            ('delete', {'key': self.key}),
            ('upsert', {'data': self.vote}),
        ):
            with self.subTest(action=action):
                await self.post(action, REMOTE, body, name=name, status=403)
        self.assertEqual(await self.query(self.owner, name), [])

    async def test_upsert_rejects_missing_key_and_extra_fields(self):
        for data in (
            {'score': 2},
            self.vote | {'target_id': None},
            self.vote | {'id': str(self.member.member_id)},
        ):
            with self.subTest(data=data):
                await self.upsert(REMOTE, data, status=422)
        self.assertEqual(await self.query(REMOTE), [])


class TestSqliteRestUpsert(RestUpsertTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE


class TestPostgresRestUpsert(RestUpsertTests,
                             unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES
