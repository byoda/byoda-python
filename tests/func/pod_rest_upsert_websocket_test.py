"""Subscribe through the generated WebSocket API on both SQL backends."""

import asyncio
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from asgiref.testing import ApplicationCommunicator
import orjson

from byoda import config
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import DataRequestType, IdType
from byoda.models.data_api_models import UpdatesResponseModel
from byoda.storage.pubsub_nng import PubSubNng
from byoda.util.api_client.api_client import ApiClient
from tests.lib.fixtures import (
    REMOTE_MEMBER_ID, SERVICE_ID, as_caller, setup_upsert_pod,
)
from tests.lib.util import call_data_api_raw

VOTES = 'test_votes_received'
REMOTE = (IdType.MEMBER, REMOTE_MEMBER_ID)
SERVICE = (IdType.SERVICE, SERVICE_ID)

EVENT_KEYS = {
    'action', 'node', 'cursor', 'origin_id', 'origin_id_type',
    'origin_class_name', 'key', 'old_counters', 'query_id', 'hops',
}


class UpsertWebSocketTests:
    async def asyncSetUp(self):
        root = self.enterContext(TemporaryDirectory(prefix='byoda-upsert-'))
        sockets = self.enterContext(TemporaryDirectory(prefix='byoda-ws-'))
        self.enterContext(patch.object(PubSubNng, 'PUBSUB_DIR', sockets))
        account, self.app = await setup_upsert_pod(
            root, self.store_type, pubsub=True
        )
        self.addAsyncCleanup(config.server.data_store.close)
        self.addAsyncCleanup(config.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        self.member = await account.get_membership(SERVICE_ID)
        for data_class in self.member.schema.data_classes.values():
            if data_class.pubsub_class:
                self.addCleanup(data_class.pubsub_class.pub.close)
        self.owner = (IdType.MEMBER, self.member.member_id)
        self.query_id = str(uuid4())
        self.key = {'target_type': 'member', 'target_id': str(uuid4())}
        self.vote = self.key | {
            'voter': str(REMOTE_MEMBER_ID), 'relation': 'like', 'score': 1,
        }

    @asynccontextmanager
    async def subscribe(self, name=VOTES, data_filter=None):
        path = f'/api/v1/data/{SERVICE_ID}/{name}/updates'
        socket = ApplicationCommunicator(self.app, {
            'type': 'websocket', 'scheme': 'ws', 'path': path,
            'raw_path': path.encode(), 'query_string': b'', 'headers': [],
            'client': ('127.0.0.1', 12345), 'server': ('testserver', 80),
            'subprotocols': [],
        })
        try:
            with as_caller(self.app, *self.owner):
                await socket.send_input({'type': 'websocket.connect'})
                accepted = await socket.receive_output(timeout=5)
                self.assertEqual(accepted['type'], 'websocket.accept')
                await socket.send_input({
                    'type': 'websocket.receive',
                    'bytes': orjson.dumps({
                        'query_id': self.query_id, 'filter': data_filter,
                    }),
                })
                sender = self.member.schema.data_classes[name].pubsub_class.pub
                async with asyncio.timeout(5):
                    while not sender.pipes:
                        if socket.future.done():
                            socket.future.result()
                            self.fail('WebSocket closed before subscribing')
                        await asyncio.sleep(0.01)
            yield socket
        finally:
            socket.stop()
            await socket.wait()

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

    async def event(self, socket):
        message = await socket.receive_output(timeout=5)
        self.assertEqual(message['type'], 'websocket.send')
        event = orjson.loads(message['text'])
        self.assertEqual(set(event), EVENT_KEYS)
        self.assertEqual(event['query_id'], self.query_id)
        self.assertEqual(event['hops'], 0)
        self.assertTrue(event['cursor'])
        self.assertEqual(UpdatesResponseModel(**event).origin_id,
                         event['origin_id'])
        return event

    async def test_vote_change_event(self):
        async with self.subscribe(data_filter={
            'target_id': {'eq': self.key['target_id']},
        }) as socket:
            await self.post('append', REMOTE, {'data': self.vote})
            appended = await self.event(socket)
            self.assertEqual(appended['action'], 'append')
            self.assertEqual(appended['node'], self.vote)
            self.assertEqual(appended['key'], self.key)
            self.assertIsNone(appended['old_counters'])

            await self.upsert(REMOTE, self.key | {'relation': 'dislike'})
            event = await self.event(socket)
            self.assertEqual(event['action'], 'mutate')
            self.assertEqual(event['key'], self.key)
            self.assertEqual(
                event['node'], self.vote | {'relation': 'dislike'}
            )
            self.assertEqual(event['old_counters'], {
                'target_id': self.key['target_id'], 'relation': 'like',
            })

            await self.upsert(REMOTE, self.key)
            repeat = await self.event(socket)
            self.assertEqual(repeat['action'], 'mutate')
            self.assertEqual(repeat['node'], event['node'])

            await self.post('delete', REMOTE, {'key': self.key})
            deleted = await self.event(socket)
            self.assertEqual(deleted['action'], 'delete')
            self.assertEqual(deleted['node'], event['node'])
            self.assertEqual(deleted['key'], self.key)
            self.assertEqual(deleted['origin_id'], str(REMOTE_MEMBER_ID))

    async def test_concurrent_first_upserts_events(self):
        async with self.subscribe() as socket:
            with as_caller(self.app, *REMOTE):
                responses = await asyncio.gather(*(
                    call_data_api_raw(
                        SERVICE_ID, VOTES, DataRequestType.UPSERT,
                        data={'data': self.vote | {'score': score}},
                        app=self.app,
                    )
                    for score in (1, 2)
                ))
            for response in responses:
                self.assertEqual(response.status_code, 200, response.text)
            self.assertCountEqual(
                [response.json()['created'] for response in responses],
                [True, False],
            )
            events = [await self.event(socket), await self.event(socket)]
            self.assertCountEqual(
                [event['action'] for event in events], ['append', 'mutate'],
            )
            self.assertCountEqual([event['node']['score'] for event in events],
                                  [1, 2])
            self.assertTrue(await socket.receive_nothing(timeout=0.25))

    async def test_rollback_is_silent(self):
        name = 'test_append_only'
        await self.upsert(REMOTE, self.vote, name=name)
        async with self.subscribe(name) as socket:
            await self.upsert(REMOTE, self.key | {'score': 2},
                              name=name, status=403)
            self.assertTrue(await socket.receive_nothing(timeout=2))

    async def test_moderation_update_per_row(self):
        await self.upsert(REMOTE, self.vote)
        await self.upsert(SERVICE, self.vote)
        async with self.subscribe() as socket:
            count = await self.post('update', self.owner, {
                'filter': {'score': {'eq': 1}},
                'data': {'score': 3},
            })
            self.assertEqual(count, 2)
            events = [await self.event(socket), await self.event(socket)]
            self.assertCountEqual(
                [(event['origin_id'], event['origin_id_type'])
                 for event in events],
                [(str(REMOTE_MEMBER_ID), IdType.MEMBER.value),
                 (str(SERVICE_ID), IdType.SERVICE.value)],
            )
            for event in events:
                self.assertEqual(event['action'], 'mutate')
                self.assertEqual(event['key'], self.key)
                self.assertEqual(event['node'], self.vote | {'score': 3})
            self.assertTrue(await socket.receive_nothing(timeout=0.25))

    async def test_service_origin_in_ws_event(self):
        data = self.vote | {
            'target_type': 'service', 'target_id': str(SERVICE_ID),
        }
        async with self.subscribe() as socket:
            await self.upsert(SERVICE, data)
            event = await self.event(socket)
            self.assertEqual(event['action'], 'append')
            self.assertEqual(event['origin_id'], str(SERVICE_ID))
            self.assertEqual(event['origin_id_type'], IdType.SERVICE.value)
            self.assertEqual(event['node']['target_id'], str(SERVICE_ID))
            self.assertEqual(event['key']['target_id'], str(SERVICE_ID))
            self.assertIsNone(event['old_counters'])


class TestSqliteUpsertWebSocket(UpsertWebSocketTests,
                                unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE


class TestPostgresUpsertWebSocket(UpsertWebSocketTests,
                                  unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES
