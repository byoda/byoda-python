"""Query origins and pagination through the generated pod API."""

from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from byoda import config
from byoda.datamodel.data_proxy import QUERY_EXPIRATION
from byoda.datamodel.memberdata import MemberData
from byoda.models.data_api_models import SIGNATURE_FORMAT_VERSION
from byoda.datamodel.origin import Origin
from byoda.datamodel.table import Table
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import DataRequestType, IdType
from byoda.util.api_client.api_client import ApiClient
from tests.lib.fixtures import (
    REMOTE_MEMBER_ID, SERVICE_ID, as_caller, setup_upsert_pod,
)
from tests.lib.util import call_data_api_raw

VOTES = 'test_votes_received'
INVITES = 'network_invites'
REMOTE = (IdType.MEMBER, REMOTE_MEMBER_ID)
SERVICE = (IdType.SERVICE, SERVICE_ID)


class QueryOriginTests:
    async def asyncSetUp(self):
        root = self.enterContext(TemporaryDirectory(prefix='byoda-query-'))
        account, self.app = await setup_upsert_pod(
            root, self.store_type, pubsub=False
        )
        self.addAsyncCleanup(config.server.data_store.close)
        self.addAsyncCleanup(config.server.cache_store.close)
        self.addAsyncCleanup(ApiClient.close_all)
        member = await account.get_membership(SERVICE_ID)
        self.owner = (IdType.MEMBER, member.member_id)
        self.host = str(member.member_id)
        self.key = {'target_type': 'member', 'target_id': str(uuid4())}
        self.vote = self.key | {
            'voter': str(REMOTE_MEMBER_ID), 'relation': 'like', 'score': 1.0,
        }

    async def post(self, action, body, *, caller=None, name=VOTES, status=200):
        with as_caller(self.app, *(caller or self.owner)):
            result = await call_data_api_raw(
                SERVICE_ID, name, DataRequestType(action), data=body,
                app=self.app,
            )
        self.assertEqual(result.status_code, status, result.text)
        return result.json()

    async def query(self, *, name=VOTES, status=200, caller=None, **body):
        return await self.post(
            'query', body, name=name, status=status, caller=caller,
        )

    async def append_votes(self, count):
        for index in range(count):
            await self.post('append', {'data': self.vote | {
                'target_id': str(uuid4()), 'score': index,
            }}, caller=REMOTE)

    def assert_origin(self, edge, caller):
        self.assertEqual(edge['origin_id'], str(caller[1]))
        self.assertEqual(edge['origin_id_type'], caller[0].value)
        self.assertEqual(edge['host_member_id'], self.host)
        self.assertIsInstance(edge['rowid'], int)
        self.assertNotIn('origin', edge)

    async def test_pagination_identical_payloads_two_origins(self):
        for caller in (self.owner, REMOTE):
            await self.post('append', {'data': self.vote}, caller=caller)
        first = await self.query(first=1)
        second = await self.query(after_rowid=first['page_info']['end_rowid'])
        left, = first['edges']
        right, = second['edges']
        self.assert_origin(left, self.owner)
        self.assert_origin(right, REMOTE)
        self.assertEqual(left['node'], right['node'])
        self.assertNotEqual(left['cursor'], right['cursor'])

    async def test_pagination_identical_invites_same_origin(self):
        invite = {
            'created_timestamp': datetime.now(UTC).isoformat(),
            'member_id': str(REMOTE_MEMBER_ID), 'relation': 'friend',
        }
        for _ in range(2):
            await self.post('append', {'data': invite}, name=INVITES)

        first = await self.query(name=INVITES, first=1)
        after = first['page_info']['end_rowid']
        left, = first['edges']
        right, = (await self.query(name=INVITES, after_rowid=after))['edges']
        self.assertEqual(left['cursor'], right['cursor'])
        self.assertGreater(right['rowid'], left['rowid'])

        result = await self.post('update', {
            'filter': {'relation': {'eq': 'friend'}},
            'data': {'text': 'Updated invite'},
        }, name=INVITES)
        self.assertEqual(result, 2)
        updated, = (await self.query(
            name=INVITES, after_rowid=after, after=left['cursor'],
            filter={'relation': {'eq': 'friend'}},
        ))['edges']
        self.assertEqual(updated['rowid'], right['rowid'])
        self.assertEqual(updated['node']['text'], 'Updated invite')
        self.assertNotEqual(updated['cursor'], right['cursor'])

    async def test_service_origin_round_trip(self):
        await self.post('append', {'data': self.vote}, caller=SERVICE)
        await self.post('upsert', {'data': self.key | {'score': 4}},
                        caller=SERVICE)
        await self.post('upsert', {'data': self.vote | {
            'target_id': str(uuid4()),
        }}, caller=SERVICE)
        result = await self.query()
        self.assertEqual([edge['node']['score'] for edge in result['edges']],
                         [4, 1])
        for edge in result['edges']:
            self.assert_origin(edge, SERVICE)
            self.assertEqual(edge['origin_id'], '16384')

    async def test_projection_keeps_origin(self):
        for name in (VOTES, 'test_feed'):
            with self.subTest(array=name):
                await self.post('append', {'data': self.vote},
                                caller=REMOTE, name=name)
                full, = (await self.query(name=name))['edges']
                projected, = (await self.query(name=name, fields=['relation']))[
                    'edges'
                ]
                self.assert_origin(projected, REMOTE)
                self.assertEqual(projected['rowid'], full['rowid'])
                self.assertEqual(projected['cursor'], full['cursor'])
                self.assertIsNone(projected['node']['score'])

    async def test_cursor_after_partial_update(self):
        await self.post('append', {'data': self.vote}, caller=REMOTE)
        before, = (await self.query())['edges']
        await self.post('update', {
            'filter': {'target_id': {'eq': self.key['target_id']}},
            'data': {'score': 9},
        }, caller=REMOTE)
        after, = (await self.query())['edges']
        merged = self.vote | {'score': 9.0}
        self.assertEqual(after['node'], merged)
        self.assertNotEqual(before['cursor'], after['cursor'])
        self.assertEqual(after['cursor'], Table.get_cursor_hash(
            merged, Origin(IdType.MEMBER, str(REMOTE_MEMBER_ID)),
        ))

    def forwarded(self, origin=REMOTE_MEMBER_ID, timestamp=None):
        return {
            'origin_member_id': str(origin),
            'origin_signature': 'c2ln',
            'origin_pq_signature': 'c2ln',
            'signature_format_version': SIGNATURE_FORMAT_VERSION,
            'origin_depth': 1,
            'query_id': str(uuid4()),
            'timestamp': (timestamp or datetime.now(UTC)).isoformat(),
        }

    async def test_recursive_edges_keep_origin_and_host(self):
        # Supply the peer's response at the network boundary.
        peer_edge = {
            'node': self.vote, 'cursor': 'remote-cursor', 'rowid': 42,
            'origin_id': str(SERVICE_ID), 'origin_id_type': IdType.SERVICE.value,
            'host_member_id': str(REMOTE_MEMBER_ID), 'expires_at': None,
        }
        with patch.object(MemberData, '_get_data_from_pods_recursively',
                          new=AsyncMock(return_value=[peer_edge])):
            result = await self.query(depth=1, fields=['relation'])
        self.assertEqual(result['edges'], [peer_edge])
        self.assertIsNone(result['page_info']['end_rowid'])

    async def test_recursive_pagination_unchanged(self):
        await self.append_votes(3)
        with patch.object(MemberData, '_get_data_from_pods_recursively',
                          new=AsyncMock(return_value=[])):
            first = await self.query(depth=1, first=1)
            second = await self.query(depth=1, first=1,
                                      after=first['page_info']['end_cursor'])
        self.assertTrue(first['page_info']['has_next_page'])
        self.assertIsNone(second['page_info']['end_rowid'])
        self.assertEqual(second['edges'][0]['node']['score'], 1)

    async def test_forwarded_subrequest_not_rowid_paged(self):
        await self.append_votes(3)
        with patch('byoda.datamodel.data_proxy.DataProxy.verify_signature'):
            first = await self.query(
                first=1, caller=REMOTE, **self.forwarded()
            )
            second = await self.query(
                first=1, after=first['page_info']['end_cursor'],
                caller=REMOTE, **self.forwarded(),
            )
        self.assertIsNone(first['page_info']['end_rowid'])
        self.assertEqual(second['edges'][0]['node']['score'], 1)

    async def test_after_rowid_on_recursive_query_400(self):
        await self.query(status=400, depth=1, after_rowid=1)
        with patch('byoda.datamodel.data_proxy.DataProxy.verify_signature'):
            await self.query(
                status=400, after_rowid=1, caller=REMOTE, **self.forwarded()
            )

    async def test_expired_signature_rejected(self):
        await self.append_votes(1)
        with patch('byoda.datamodel.data_proxy.DataProxy.verify_signature'):
            await self.query(caller=REMOTE, **self.forwarded())
            await self.query(caller=REMOTE, status=400, **self.forwarded(
                timestamp=(
                    datetime.now(UTC) - QUERY_EXPIRATION - timedelta(minutes=1)
                ),
            ))

    async def test_end_rowid_after_trim(self):
        await self.append_votes(3)
        first = await self.query(first=2)
        self.assertTrue(first['page_info']['has_next_page'])
        self.assertEqual(first['page_info']['end_rowid'],
                         first['edges'][1]['rowid'])
        second = await self.query(after_rowid=first['page_info']['end_rowid'])
        edge, = second['edges']
        self.assertEqual(edge['node']['score'], 2)

    async def test_after_cursor_still_works(self):
        await self.append_votes(3)
        first = await self.query(first=1)
        cursor = first['page_info']['end_cursor']
        self.assertGreater(len(cursor), 8)
        second = await self.query(first=1, after=cursor)
        self.assertEqual(second['edges'][0]['node']['score'], 1)


class TestSqliteQueryOrigin(QueryOriginTests, unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.SQLITE


class TestPostgresQueryOrigin(QueryOriginTests,
                              unittest.IsolatedAsyncioTestCase):
    store_type = DataStoreType.POSTGRES
