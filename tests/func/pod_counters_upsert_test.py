"""Exercise counter buckets through the generated pod API on both stores."""

import asyncio
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from asgiref.testing import ApplicationCommunicator
from fastapi.testclient import TestClient
import orjson
from starlette.websockets import WebSocketDisconnect

from byoda import config
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import DataRequestType, IdType
from byoda.storage.pubsub_nng import PubSubNng
from byoda.util.api_client.api_client import ApiClient
from tests.lib.fixtures import (
    REMOTE_MEMBER_ID, SERVICE_ID, as_caller, setup_upsert_pod,
)
from tests.lib.util import call_data_api_raw


VOTES = 'test_votes_received'
REMOTE = (IdType.MEMBER, REMOTE_MEMBER_ID)
SERVICE = (IdType.SERVICE, SERVICE_ID)
COUNTER_PATH = f'/api/v1/data/{SERVICE_ID}/{VOTES}/counter'


class CounterTests:
    async def asyncSetUp(self):
        root = self.enterContext(TemporaryDirectory(prefix='byoda-counters-'))
        sockets = self.enterContext(TemporaryDirectory(prefix='byoda-ws-'))
        self.enterContext(patch.object(PubSubNng, 'PUBSUB_DIR', sockets))
        account, self.app = await setup_upsert_pod(
            root, self.store_type, pubsub=True
        )
        self.addAsyncCleanup(config.server.data_store.close)
        self.addAsyncCleanup(config.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        member = await account.get_membership(SERVICE_ID)
        for data_class in member.schema.data_classes.values():
            if data_class.pubsub_class:
                self.addCleanup(data_class.pubsub_class.pub.close)
        self.sender = member.schema.data_classes[VOTES].pubsub_class.pub
        self.cache = member.counter_cache
        self.table = config.server.data_store.get_table(member.member_id, VOTES)
        self.owner = (IdType.MEMBER, member.member_id)
        self.key = {'target_type': 'member', 'target_id': str(uuid4())}
        self.vote = self.key | {
            'voter': str(REMOTE_MEMBER_ID), 'relation': 'like', 'score': 1,
        }

    async def post(self, action, body, caller=REMOTE):
        with as_caller(self.app, *caller):
            result = await call_data_api_raw(
                SERVICE_ID, VOTES, action, data=body, app=self.app,
            )
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def upsert(self, data, caller=REMOTE):
        return await self.post(DataRequestType.UPSERT, {'data': data}, caller)

    async def count(self, **filters):
        return await self.cache.get(VOTES, filters, table=self.table)

    @asynccontextmanager
    async def subscribe(self, data_filter=None, caller=None):
        caller = caller or self.owner
        socket = ApplicationCommunicator(self.app, {
            'type': 'websocket', 'scheme': 'ws', 'path': COUNTER_PATH,
            'raw_path': COUNTER_PATH.encode(), 'query_string': b'',
            'headers': [], 'client': ('127.0.0.1', 12345),
            'server': ('testserver', 80), 'subprotocols': [],
        })
        receive_started = asyncio.Event()
        recv = PubSubNng.recv

        async def watch_recv(sub, *args, **kwargs):
            receive_started.set()
            return await recv(sub, *args, **kwargs)

        try:
            pipes_before = len(self.sender.pipes)
            with as_caller(self.app, *caller), patch.object(
                PubSubNng, 'recv', watch_recv,
            ):
                await socket.send_input({'type': 'websocket.connect'})
                accepted = await socket.receive_output(timeout=5)
                self.assertEqual(accepted['type'], 'websocket.accept')
                await socket.send_input({
                    'type': 'websocket.receive',
                    'bytes': orjson.dumps({'filter': data_filter}),
                })
                async with asyncio.timeout(5):
                    while not receive_started.is_set() or (
                        len(self.sender.pipes) <= pipes_before
                    ):
                        if socket.future.done():
                            socket.future.result()
                            self.fail('Counter WebSocket closed before subscribing')
                        await asyncio.sleep(0.01)
            yield socket
        finally:
            socket.stop()
            await socket.wait()

    async def delivery(self, socket):
        message = await socket.receive_output(timeout=5)
        self.assertEqual(message['type'], 'websocket.send')
        return orjson.loads(message['text'])['counter']

    async def test_vote_change_moves_bucket(self):
        self.assertEqual(await self.count(), 0)
        self.assertEqual(await self.count(relation='like'), 0)
        self.assertEqual(await self.count(relation='dislike'), 0)

        await self.upsert(self.vote)
        self.assertEqual(await self.count(relation='like'), 1)
        await self.upsert(self.key | {'relation': 'dislike'})
        self.assertEqual(await self.count(), 1)
        self.assertEqual(await self.count(relation='like'), 0)
        self.assertEqual(await self.count(relation='dislike'), 1)

    async def test_delete_lowers_bucket(self):
        await self.upsert(self.vote)
        self.assertEqual(await self.count(relation='like'), 1)
        self.assertEqual(
            await self.post(DataRequestType.DELETE, {'key': self.key}), 1
        )
        self.assertEqual(await self.count(relation='like'), 0)

    async def test_cold_cache_loads_bucket_not_total(self):
        await self.post(DataRequestType.APPEND, {'data': self.vote})
        await self.post(DataRequestType.APPEND, {'data': self.vote | {
            'target_id': str(uuid4()), 'relation': 'dislike',
        }})
        self.assertIsNone(await self.cache.get(VOTES))
        self.assertIsNone(await self.cache.get(VOTES, {'relation': 'like'}))
        self.assertEqual(await self.count(relation='like'), 1)
        self.assertEqual(await self.count(), 2)

    async def test_listen_both_buckets(self):
        await self.upsert(self.vote)
        async with (
            self.subscribe({'relation': {'eq': 'like'}}) as likes,
            self.subscribe({'relation': {'eq': 'dislike'}}) as dislikes,
        ):
            await self.upsert(self.key | {'relation': 'dislike'})
            self.assertEqual(await self.delivery(likes), 0)
            self.assertEqual(await self.delivery(dislikes), 1)

            await self.post(DataRequestType.UPDATE, {
                'key': self.key, 'data': {'relation': 'like'},
            })
            self.assertEqual(await self.delivery(likes), 1)
            self.assertEqual(await self.delivery(dislikes), 0)

    async def test_two_field_counter_filter(self):
        await self.upsert(self.vote)
        await self.upsert(self.vote | {'target_id': str(uuid4())})
        await self.upsert(self.vote | {'relation': 'dislike'}, SERVICE)
        target = self.key['target_id']
        wire_filter = {'$and': [
            {'target_id': {'eq': target}}, {'relation': {'eq': 'like'}},
        ]}

        async with self.subscribe(wire_filter) as socket:
            self.assertEqual(await self.cache.get(
                VOTES, {'target_id': target, 'relation': 'like'}
            ), 1)
            await self.upsert(self.key | {'relation': 'dislike'})
            self.assertEqual(await self.delivery(socket), 0)

    async def test_non_counter_field_filter_rejected(self):
        def check_closed(data_filter):
            with as_caller(self.app, *self.owner):
                with TestClient(self.app).websocket_connect(COUNTER_PATH) as ws:
                    ws.send_bytes(orjson.dumps({'filter': data_filter}))
                    with self.assertRaises(WebSocketDisconnect) as ctx:
                        ws.receive_text()
                    self.assertEqual(ctx.exception.code, 1008)

        for data_filter in (
            {'score': {'eq': 1}},
            {'$and': [{'relation': {'eq': 'like'}}, {'score': {'eq': 1}}]},
            {'relation': {'ne': 'like'}},
        ):
            with self.subTest(data_filter=data_filter):
                await asyncio.to_thread(check_closed, data_filter)

    async def test_concurrent_first_upserts_counts(self):
        self.assertEqual(await self.count(), 0)
        with as_caller(self.app, *REMOTE):
            responses = await asyncio.gather(*(
                call_data_api_raw(
                    SERVICE_ID, VOTES, DataRequestType.UPSERT,
                    data={'data': self.vote | {'relation': relation}},
                    app=self.app,
                )
                for relation in ('like', 'dislike')
            ))
        for response in responses:
            self.assertEqual(response.status_code, 200, response.text)
        self.assertCountEqual(
            [response.json()['created'] for response in responses],
            [True, False],
        )
        self.assertEqual(await self.count(), 1)
        self.assertCountEqual(
            [await self.count(relation=relation)
             for relation in ('like', 'dislike')],
            [0, 1],
        )

    async def test_remote_counts_unscoped(self):
        await self.upsert(self.vote)
        await self.upsert(self.vote, self.owner)
        async with self.subscribe(caller=REMOTE) as socket:
            await self.upsert(self.vote, SERVICE)
            self.assertEqual(await self.delivery(socket), 3)


class TestSqliteCounters(CounterTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE


class TestPostgresCounters(CounterTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES
