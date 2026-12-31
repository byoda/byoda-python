"""Origin isolation and key selection through the generated pod API."""

import asyncio
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient

from byoda import config
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import IdType
from byoda.util.api_client.api_client import ApiClient
from tests.lib.fixtures import (
    REMOTE_MEMBER_ID, SERVICE_ID, as_caller, setup_upsert_pod,
)

VOTES = 'test_votes_received'
REMOTE = (IdType.MEMBER, REMOTE_MEMBER_ID)
SERVICE = (IdType.SERVICE, SERVICE_ID)
LIKES = {'relation': {'eq': 'like'}}


class RestIsolationTests:
    async def asyncSetUp(self) -> None:
        root = self.enterContext(TemporaryDirectory(prefix='byoda-isolation-'))
        account, self.app = await setup_upsert_pod(root, self.store_type, pubsub=False)
        self.server = config.server
        self.addAsyncCleanup(self.server.data_store.close)
        self.addAsyncCleanup(self.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        self.member = await account.get_membership(SERVICE_ID)
        self.owner = (IdType.MEMBER, self.member.member_id)
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=self.app), base_url='http://testserver'
        ))
        self.key = {'target_type': 'member', 'target_id': str(uuid4())}
        self.vote = self.key | {
            'voter': str(REMOTE_MEMBER_ID), 'relation': 'like', 'score': 1,
        }

    async def post(self, action, caller, body, *, name=VOTES, status=200):
        with as_caller(self.app, *caller):
            result = await self.client.post(
                f'/api/v1/data/{SERVICE_ID}/{name}/{action}', json=body
            )
        self.assertEqual(result.status_code, status, result.text)
        return result.json()

    async def append(self, caller, *, data=None, name=VOTES):
        result = await self.post(
            'append', caller, {'data': data or self.vote}, name=name
        )
        self.assertEqual(result, 1)

    async def seed_pair(self):
        await self.append(REMOTE)
        await self.append(SERVICE)

    async def rows(self, name=VOTES):
        store = (
            self.server.cache_store if name == 'test_feed'
            else self.server.data_store
        )
        table = store.get_table(self.member.member_id, name)
        return await store.backend.execute(
            f'SELECT rowid, * FROM {table.storage_table_name} ORDER BY rowid',
            self.member.member_id, fetchall=True,
        )

    async def test_partial_filter_cannot_reach_other_origin(self):
        await self.seed_pair()
        changed = await self.post(
            'update', REMOTE, {'filter': LIKES, 'data': {'score': 2}}
        )
        self.assertEqual(changed, 1)
        self.assertEqual(
            {row['id']: row['_score'] for row in await self.rows()},
            {str(REMOTE_MEMBER_ID): 2, str(SERVICE_ID): 1},
        )

    async def test_delete_scoped(self):
        await self.seed_pair()
        self.assertEqual(await self.post('delete', SERVICE, {'filter': LIKES}), 1)
        row, = await self.rows()
        self.assertEqual(row['id'], str(REMOTE_MEMBER_ID))

    async def test_key_only_delete_by_remote(self):
        await self.append(REMOTE)
        self.assertEqual(await self.post('delete', REMOTE, {'key': self.key}), 1)
        self.assertEqual(await self.rows(), [])

    async def test_update_keeps_origin(self):
        cache = self.server.cache_store
        class_name = 'test_feed'
        data_class = self.member.schema.data_classes[class_name]
        await cache.append_row(
            self.member.member_id, data_class, self.vote, 'before',
            REMOTE_MEMBER_ID, IdType.MEMBER, VOTES,
        )
        table = cache.get_table(self.member.member_id, class_name)
        await cache.backend.execute(
            f'UPDATE {table.storage_table_name} SET expires = 1',
            self.member.member_id,
        )
        self.assertEqual(await self.post(
            'update', self.owner,
            {'filter': LIKES, 'data': {'relation': 'dislike', 'score': None}},
            name=class_name,
        ), 1)
        row, = await self.rows(class_name)
        self.assertEqual(row['id'], str(REMOTE_MEMBER_ID))
        self.assertEqual(row['id_type'], IdType.MEMBER.value)
        self.assertEqual(row['origin_class_name'], VOTES)
        self.assertEqual(row['_relation'], 'dislike')
        self.assertEqual(row['_score'], 1)
        self.assertEqual(row['_target_id'], self.key['target_id'])
        self.assertGreater(row['expires'], 1)

        # The origin also survives on arrays without the origin marker.
        data_class = self.member.schema.data_classes['test_votes']
        await self.server.data_store.append_row(
            self.member.member_id, data_class, self.vote, 'before',
            REMOTE_MEMBER_ID, IdType.MEMBER,
        )
        self.assertEqual(await self.post(
            'update', self.owner, {'key': self.key, 'data': {'score': 2}},
            name='test_votes',
        ), 1)
        row, = await self.rows('test_votes')
        self.assertEqual(row['id'], str(REMOTE_MEMBER_ID))
        self.assertEqual(row['id_type'], IdType.MEMBER.value)
        self.assertEqual(row['_score'], 2)

    async def test_member_moderates_one_of_two(self):
        await self.seed_pair()
        key = self.key | {'id_type': IdType.SERVICE.value, 'id': f'0{SERVICE_ID}'}
        changed = await self.post(
            'update', self.owner, {'key': key, 'data': {'relation': 'dislike'}}
        )
        self.assertEqual(changed, 1)
        self.assertEqual(
            {row['id']: row['_relation'] for row in await self.rows()},
            {str(REMOTE_MEMBER_ID): 'like', str(SERVICE_ID): 'dislike'},
        )

    async def test_member_key_without_origin_rejected(self):
        await self.seed_pair()
        before = await self.rows()
        await self.post('delete', self.owner, {'key': self.key}, status=400)
        self.assertEqual(await self.rows(), before)

    async def test_external_key_with_origin_rejected(self):
        await self.seed_pair()
        before = await self.rows()
        key = self.key | {'id_type': IdType.SERVICE.value, 'id': SERVICE_ID}
        await self.post('update', REMOTE, {'key': key, 'data': {'score': 2}}, status=400)
        self.assertEqual(await self.rows(), before)

    async def test_withdraw_own_vote_not_other(self):
        await self.seed_pair()
        self.assertEqual(await self.post('delete', REMOTE, {'key': self.key}), 1)
        self.assertEqual(await self.post('delete', REMOTE, {'key': self.key}), 0)
        self.assertEqual([row['id'] for row in await self.rows()], [str(SERVICE_ID)])

    async def test_update_with_key_field_422(self):
        await self.append(REMOTE)
        before = await self.rows()
        await self.post(
            'update', REMOTE, {'filter': LIKES, 'data': {'target_id': str(uuid4())}},
            status=422,
        )
        self.assertEqual(await self.rows(), before)

    async def test_invalid_key_selector_400(self):
        await self.append(REMOTE)
        before = await self.rows()
        await self.post(
            'delete', REMOTE, {'key': {'target_id': self.key['target_id']}},
            status=400,
        )
        self.assertEqual(await self.rows(), before)

    async def test_exactly_one_selector_required(self):
        for selector in ({}, {'key': self.key, 'filter': LIKES}):
            await self.post('delete', REMOTE, selector, status=422)
            await self.post(
                'update', REMOTE, selector | {'data': {'score': 2}}, status=422
            )

    async def test_multi_row_update_cursors_differ(self):
        # The rows share their origin and all required fields. Only their
        # optional annotations distinguish their content after the update.
        name = 'network_links'
        link = {
            'member_id': str(REMOTE_MEMBER_ID),
            'created_timestamp': '2026-01-01T00:00:00Z',
            'relation': 'friend',
        }
        for annotation in ('first', 'second'):
            await self.append(
                self.owner, data=link | {'annotations': [annotation]}, name=name
            )
        changed = await self.post(
            'update', self.owner,
            {'filter': {'relation': {'eq': 'friend'}},
             'data': {'relation': 'follower'}},
            name=name,
        )
        self.assertEqual(changed, 2)
        rows = await self.rows(name)
        self.assertEqual([row['_relation'] for row in rows], ['follower', 'follower'])
        self.assertEqual(len({row['cursor'] for row in rows}), 2)


class TestSqliteIsolation(RestIsolationTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE


class TestPostgresIsolation(RestIsolationTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES

    async def test_capture_excludes_late_match(self):
        await self.append(REMOTE)
        captured = asyncio.Event()
        inserted = asyncio.Event()
        store = self.server.data_store.backend
        transaction = store.transaction

        @asynccontextmanager
        async def pause_after_capture(*args, **kwargs):
            async with transaction(*args, **kwargs) as txn:
                execute = txn.execute

                async def wait_on_select(command, data=None, fetchall=None,
                                         **kwargs):
                    result = await execute(command, data, fetchall, **kwargs)
                    if (command.startswith('SELECT rowid, *')
                            and command.endswith(' FOR UPDATE')):
                        captured.set()
                        await inserted.wait()
                    return result

                with patch.object(txn, 'execute', side_effect=wait_on_select):
                    yield txn

        # Use the store directly for the concurrent append so that the REST
        # caller override remains in effect for the request being paused.
        async def append_after_capture():
            await captured.wait()
            table = self.server.data_store.get_table(self.member.member_id, VOTES)
            await table.append(
                self.vote | {'target_id': str(uuid4())}, 'late',
                REMOTE_MEMBER_ID, IdType.MEMBER, None,
            )
            inserted.set()

        with patch.object(store, 'transaction', pause_after_capture):
            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(append_after_capture())
                changed = await self.post(
                    'update', REMOTE, {'filter': LIKES, 'data': {'score': 2}}
                )
        self.assertEqual(changed, 1)
        self.assertEqual([row['_score'] for row in await self.rows()], [2, 1])
