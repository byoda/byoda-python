#!/usr/bin/env python3

'''
Test cases for access control for requests that pods forward to other pods.

The tests use the BYO.Tube service contract, real certificates and the
authentication headers that the reverse proxy sets for M-TLS

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import shutil
import tempfile
import unittest

from contextvars import ContextVar
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch
from urllib.parse import quote
from uuid import UUID
from uuid import uuid4

import orjson

from cryptography.exceptions import InvalidSignature
from cryptography.x509.oid import NameOID
from fastapi import HTTPException

from byoda import config
from byoda.datamodel.data_proxy import DataProxy
from byoda.datamodel.dataaccessright import NetworkDataAccessRight
from byoda.datamodel.memberdata import MemberData
from byoda.datamodel.network import Network
from byoda.datamodel.origin import Origin
from byoda.datamodel.schema import Schema
from byoda.datamodel.service import Service
from byoda.datatypes import DataOperationType
from byoda.datatypes import DataRequestType
from byoda.datatypes import IdType
from byoda.datatypes import NetworkLink
from byoda.datatypes import RightsEntityType
from byoda.datatypes import ServerRole
from byoda.datatypes import ServerType
from byoda.exceptions import ByodaRuntimeError
from byoda.exceptions import ByodaValueError
from byoda.models.data_api_models import AppendModel
from byoda.models.data_api_models import BaseModel
from byoda.models.data_api_models import EdgeResponse
from byoda.models.data_api_models import QueryModel
from byoda.models.data_api_models import UpsertModel
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.member_secret import MemberSecret
from podserver.dependencies.pod_api_request_auth import PodApiRequestAuth

NETWORK: str = 'test.net'
SCHEMA_PATH: str = 'tests/collateral/dummy-unsigned-service-schema.json'
CONTRACT_PATH: str = 'tests/collateral/byotube.json'
CLASS_NAME: str = 'network_assets'
READ: DataOperationType = DataOperationType.READ


# Enables tests with multiple pods, as config.server is a global variable
CURRENT_POD: ContextVar[SimpleNamespace] = ContextVar('current_pod')


class CurrentServer:
    def __getattr__(self, name: str) -> object:
        return getattr(CURRENT_POD.get(), name)


class Node(BaseModel):
    title: str | None = None


class TestRecursiveQueryAuth(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.original_server: object = getattr(config, 'server', None)
        self.original_test_case: object = config.test_case
        config.test_case = 'TEST_CLIENT'
        config.validated_certs.clear()

        self.tmpdir: str = tempfile.mkdtemp(prefix='byoda-recursive-auth-')
        self.network: Network = await Network.create(
            NETWORK, self.tmpdir, 'byoda'
        )
        self.network.roles = [ServerRole.Pod]
        backend: object = self.network.paths.storage_driver
        config.server = SimpleNamespace(
            network=self.network, paths=self.network.paths,
            document_store=SimpleNamespace(backend=backend),
            local_storage=backend, data_store=None, cache_store=None,
        )
        shutil.copy(SCHEMA_PATH, os.path.join(self.tmpdir, 'schema.json'))
        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract('schema.json')
        await self.service.create_secrets(self.network.services_ca, local=True)
        self.service_id: int = self.service.service_id

        # The pod under test is owned by 'owner'
        self.data_secrets: dict[UUID, MemberDataSecret] = {}
        self.tls_secrets: dict[UUID, MemberSecret] = {}
        self.owner: UUID = await self._create_member()
        self.origin: UUID = await self._create_member()
        self.relay: UUID = await self._create_member()

        with open(CONTRACT_PATH, 'rb') as file_desc:
            contract: dict[str, object] = orjson.loads(file_desc.read())
        contract['service_id'] = self.service_id
        schema: Schema = Schema(contract, verify_signatures=False)
        schema.get_data_classes(with_pubsub=False)

        self.links: list[NetworkLink] = []

        async def load_network_links(*args: object) -> list[NetworkLink]:
            return self.links

        self.member = SimpleNamespace(
            member_id=self.owner, service_id=self.service_id,
            network=self.network, schema=schema,
            tls_secret=self.tls_secrets[self.owner],
            data_secret=self.data_secrets[self.owner],
            load_network_links=load_network_links,
            data=SimpleNamespace(
                add_log_entry=AsyncMock(),
                load_network_links=load_network_links
            ),
            query_cache=SimpleNamespace(set=AsyncMock(return_value=True)),
        )

        async def get_membership(service_id: int) -> object:
            return self.member

        store = SimpleNamespace(query=AsyncMock(return_value=[]))
        config.server = SimpleNamespace(
            account=SimpleNamespace(
                get_membership=get_membership, network=self.network,
                memberships={self.service_id: self.member}
            ),
            network=self.network, server_type=ServerType.POD,
            local_storage=backend, data_store=store, cache_store=store,
        )

        async def download(member_id: UUID, *args: object
                           ) -> MemberDataSecret:
            return self.data_secrets[member_id]

        patcher = patch(
            'byoda.datamodel.data_proxy.MemberDataSecret.download',
            new=AsyncMock(side_effect=download)
        )
        self.download: AsyncMock = patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.test_case = self.original_test_case
        config.validated_certs.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _create_member(self) -> UUID:
        member_id: UUID = uuid4()
        tls_secret = MemberSecret(
            member_id, self.service_id, paths=self.network.paths,
            network_name=NETWORK
        )
        data_secret = MemberDataSecret(member_id, self.service_id)
        for secret in (tls_secret, data_secret):
            csr = await secret.create_csr()
            secret.from_signed_cert(self.service.members_ca.sign_csr(csr))
        data_secret.validate_cached()
        self.tls_secrets[member_id] = tls_secret
        self.data_secrets[member_id] = data_secret
        return member_id

    def _auth(self, member_id: UUID | None) -> PodApiRequestAuth:
        '''
        Auth object with the headers set by the reverse proxy
        '''

        request = SimpleNamespace(
            method='POST', client=SimpleNamespace(host='127.0.0.1')
        )
        headers: dict[str, str | None] = {
            'x_client_ssl_verify': None, 'x_client_ssl_subject': None,
            'x_client_ssl_issuing_ca': None, 'x_client_ssl_cert': None,
        }
        if member_id:
            secret: MemberSecret = self.tls_secrets[member_id]

            def common_name(name: object) -> str:
                return name.get_attributes_for_oid(
                    NameOID.COMMON_NAME
                )[0].value

            headers = {
                'x_client_ssl_verify': 'SUCCESS',
                'x_client_ssl_subject':
                    f'CN={common_name(secret.cert.subject)}',
                'x_client_ssl_issuing_ca':
                    f'CN={common_name(secret.cert.issuer)}',
                'x_client_ssl_cert': quote(secret.cert_as_pem().decode()),
            }
        return PodApiRequestAuth(request, authorization=None, **headers)

    def _link(self, member_id: UUID, relation: str = 'subscriber') -> None:
        self.links.append(NetworkLink(
            created_timestamp=datetime.now(timezone.utc), member_id=member_id,
            relation=relation, annotations=None, last_health_api_success=None
        ))

    def _signed_query(self, origin: UUID, origin_depth: int, depth: int,
                      class_name: str = CLASS_NAME,
                      **kwargs: object) -> QueryModel:
        query = QueryModel(query_id=uuid4(), depth=origin_depth, **kwargs)
        DataProxy(SimpleNamespace(
            schema=object(), member_id=origin, service_id=self.service_id,
            data_secret=self.data_secrets[origin]
        )).sign_query(class_name, query)
        query.depth = depth
        return query

    async def _review(self, sender: UUID | None, query: QueryModel,
                      class_name: str = CLASS_NAME) -> bool:
        return await self._auth(sender).review_data_request(
            self.service_id, class_name, READ, query.depth, query
        )

    def _set_distance(self, distance: int | None) -> None:
        right: NetworkDataAccessRight = self.member.schema.data_classes[
            CLASS_NAME
        ].access_rights[RightsEntityType.NETWORK][0]
        right.distance = distance

    async def test_relayed_query_uses_rights_of_origin(self) -> None:
        query: QueryModel = self._signed_query(self.origin, 2, 0)

        self._set_distance(1)
        self._link(self.relay)
        # The relay has access itself, but the originator does not
        self.assertTrue(await self._review(self.relay, QueryModel()))
        self.assertFalse(await self._review(self.relay, query))

        self.links.clear()
        self._link(self.origin)
        self.assertFalse(await self._review(self.relay, QueryModel()))
        self.assertTrue(await self._review(self.relay, query))

    async def test_direct_query_from_origin(self) -> None:
        query: QueryModel = self._signed_query(self.origin, 1, 0)
        self.assertFalse(await self._review(self.origin, query))
        self._link(self.origin)
        self.assertTrue(await self._review(self.origin, query))

    async def test_distance(self) -> None:
        self._link(self.relay)
        cases: list[tuple[int | None, int, bool]] = [
            # max distance, hops, authorized
            (None, 2, False), (1, 2, False), (2, 2, True), (2, 3, False),
            (3, 3, True),
        ]
        for distance, hops, expected in cases:
            with self.subTest(distance=distance, hops=hops):
                self._set_distance(distance)
                query = self._signed_query(self.origin, hops, 0)
                self.assertEqual(
                    await self._review(self.relay, query), expected
                )

        # The relay needs a link with us
        self.links.clear()
        self._set_distance(3)
        self.assertFalse(await self._review(
            self.relay, self._signed_query(self.origin, 2, 0)
        ))

    async def test_contract_distance(self) -> None:
        for right in self.member.schema.data_classes[
                CLASS_NAME].access_rights[RightsEntityType.NETWORK]:
            self.assertEqual(right.distance, 2)

        self._link(self.relay)
        for hops, expected in ((2, True), (3, False)):
            self.assertEqual(await self._review(
                self.relay, self._signed_query(self.origin, hops, 0)
            ), expected)

    async def test_contract_relation(self) -> None:
        for right in self.member.schema.data_classes[
                CLASS_NAME].access_rights[RightsEntityType.NETWORK]:
            self.assertEqual(right.relations, {'subscriber'})

        for relation, expected in (
            ('subscriber', True), ('Subscriber', True), ('follow', False),
            ('s', False)
        ):
            with self.subTest(relation=relation):
                self.links.clear()
                self._link(self.origin, relation)
                self.assertEqual(
                    await self._review(self.origin, QueryModel()), expected
                )
                self.links.clear()
                self._link(self.relay, relation)
                self.assertEqual(await self._review(
                    self.relay, self._signed_query(self.origin, 2, 0)
                ), expected)

    async def test_relation_formats(self) -> None:
        for relation, expected in (
            ('Friend', {'friend'}), (['Friend', 'family'],
                                     {'friend', 'family'}), (None, set())
        ):
            right = NetworkDataAccessRight(
                {'permission': 'read', 'relation': relation}
            )
            self.assertEqual(right.relations, expected)

    async def test_own_query_can_not_be_replayed_to_us(self) -> None:
        for class_name in ('private_messages', CLASS_NAME, 'public_assets'):
            query = self._signed_query(self.owner, 2, 0, class_name)
            with self.subTest(class_name=class_name):
                with self.assertRaises(HTTPException):
                    await self._review(self.relay, query, class_name)

    async def test_rejected_queries(self) -> None:
        self._link(self.origin)
        self._link(self.relay)

        def changed(**kwargs: object) -> QueryModel:
            return self._signed_query(self.origin, 2, 0).model_copy(
                update=kwargs
            )

        now: datetime = datetime.now(timezone.utc)
        with patch('byoda.datamodel.data_proxy.datetime') as mock_datetime:
            mock_datetime.now.return_value = now - timedelta(minutes=6)
            expired: QueryModel = self._signed_query(self.origin, 2, 0)
            mock_datetime.now.return_value = now + timedelta(minutes=6)
            future: QueryModel = self._signed_query(self.origin, 2, 0)

        cases: dict[str, tuple[UUID | None, QueryModel]] = {
            'expired': (self.relay, expired),
            'future': (self.relay, future),
            'too deep': (self.relay, self._signed_query(self.origin, 4, 0)),
            'depth not decremented': (
                self.relay, self._signed_query(self.origin, 2, 2)
            ),
            'relay understates hops': (
                self.relay, self._signed_query(self.origin, 2, 1)
            ),
            'forged origin': (
                self.relay, changed(origin_member_id=self.owner)
            ),
            'changed fields': (self.relay, changed(first=100000)),
            'other class': (
                self.relay, self._signed_query(self.origin, 2, 0, 'channels')
            ),
            'anonymous relay': (None, changed()),
        }
        for name, (sender, query) in cases.items():
            with self.subTest(name):
                with self.assertRaises(HTTPException):
                    await self._review(sender, query)

        # Queries that can be rejected without the cert of the originator
        # must not make us download it
        self.download.reset_mock()
        with self.assertRaises(HTTPException):
            await self._review(self.relay, expired)
        self.download.assert_not_called()

    async def _get(self, auth: PodApiRequestAuth, query: QueryModel
                   ) -> list[EdgeResponse]:
        return await MemberData.get(
            self.service_id, CLASS_NAME, query.query_id, query.fields,
            query.filter, query.first, query.after, query.depth,
            query.relations, query.remote_member_id, query.timestamp,
            query.origin_member_id, query.origin_signature,
            query.origin_pq_signature, query.signature_format_version, query,
            '127.0.0.1', auth, Node, EdgeResponse[Node], log_data={}
        )

    async def test_get_requires_verified_origin(self) -> None:
        query: QueryModel = self._signed_query(self.origin, 2, 0)
        with self.assertRaises(ByodaValueError):
            await self._get(self._auth(self.relay), query)

    async def test_owner_depth_limit(self) -> None:
        auth: PodApiRequestAuth = self._auth(self.owner)
        query = QueryModel(query_id=uuid4(), depth=4)
        self.assertTrue(await auth.review_data_request(
            self.service_id, CLASS_NAME, READ, query.depth, query
        ))
        with self.assertRaises(ByodaValueError):
            await self._get(auth, query)

    async def test_forwarding(self) -> None:
        '''
        The pod forwards a relayed query with fields to multiple pods, some
        of which reject it, and the forwarded signature is still valid
        '''

        targets: list[UUID] = [uuid4() for _ in range(4)]
        self._link(self.origin)
        for target in targets:
            self._link(target)

        calls: list[tuple[str, QueryModel]] = []

        async def call(url: str, data: dict[str, object], secret: object,
                       **kwargs: object) -> object:
            self.assertIs(secret, self.member.tls_secret)
            calls.append((url, QueryModel.model_validate(data)))
            if str(targets[0]) in url:
                raise ByodaRuntimeError('400: Authentication failed')
            if str(targets[1]) in url:
                return SimpleNamespace(json=lambda: {'detail': 'bogus'})
            edge = {
                'cursor': '', 'origin_id': str(uuid4()),
                'origin_id_type': IdType.MEMBER.value,
                'host_member_id': str(uuid4()), 'node': {'title': 'a'}
            }
            return SimpleNamespace(json=lambda: {'edges': [edge]})

        query: QueryModel = self._signed_query(
            self.origin, 3, 1, fields={'title'}
        )
        auth: PodApiRequestAuth = self._auth(self.relay)
        self.assertTrue(await auth.review_data_request(
            self.service_id, CLASS_NAME, READ, query.depth, query
        ))
        with patch(
            'byoda.datamodel.data_proxy.ApiClient.call', new=call
        ):
            result: list[EdgeResponse] = await self._get(auth, query)

        self.assertEqual(len(result), 2)
        # Not sent to the originator
        self.assertEqual(len(calls), len(targets))
        for url, forwarded in calls:
            self.assertNotIn(str(self.origin), url)
            self.assertEqual(forwarded.depth, 0)
            self.assertEqual(forwarded.origin_depth, 3)
            await DataProxy.verify_signature(
                self.service_id, CLASS_NAME, forwarded
            )

    async def _write(self, action: DataRequestType,
                     pods: dict[UUID, SimpleNamespace], sender: UUID,
                     receiver: UUID, body: dict[str, object]
                     ) -> tuple[int, object]:
        '''
        What the append and upsert APIs of the pod of the receiver do
        '''

        is_upsert: bool = action == DataRequestType.UPSERT
        model: type = UpsertModel if is_upsert else AppendModel
        member: SimpleNamespace = pods[receiver].member
        token = CURRENT_POD.set(pods[receiver])
        try:
            write = model[Node].model_validate(body)
            auth: PodApiRequestAuth = self._auth(sender)
            allowed: tuple[bool, bool]
            if is_upsert:
                allowed = await auth.review_upsert_request(
                    self.service_id, CLASS_NAME, write
                )
            else:
                allowed = await auth.review_data_request(
                    self.service_id, CLASS_NAME, DataOperationType.APPEND,
                    write.depth, write
                ), False
            if not any(allowed):
                raise HTTPException(status_code=403, detail='Not authorized')

            if write.remote_member_id != receiver:
                return await MemberData.proxy_write(
                    member, action, CLASS_NAME, write, '127.0.0.1', auth
                )
            if is_upsert:
                result = await MemberData.upsert(
                    member, SimpleNamespace(name=CLASS_NAME), write,
                    '127.0.0.1', auth, *allowed, log_data={}
                )
                return 200, result.model_dump()
            return 200, await MemberData.append(
                self.service_id, CLASS_NAME, write, '127.0.0.1', auth
            )
        except HTTPException as exc:
            return exc.status_code, {'detail': exc.detail}
        except ValueError as exc:
            return 400, {'detail': str(exc)}
        finally:
            CURRENT_POD.reset(token)

    def _create_pods(self, links: dict[UUID, list[UUID]], distance: int,
                     permissions: tuple[str, ...] = ('append', )
                     ) -> dict[UUID, SimpleNamespace]:
        '''
        Creates a pod for each member. All of them use the same schema
        '''

        self.member.schema.data_classes[CLASS_NAME].access_rights[
            RightsEntityType.NETWORK
        ] = [
            NetworkDataAccessRight(
                {'permission': permission, 'distance': distance}
            ) for permission in permissions
        ]

        def create_pod(member_id: UUID) -> SimpleNamespace:
            network_links: list[NetworkLink] = [
                NetworkLink(
                    created_timestamp=datetime.now(timezone.utc),
                    member_id=link, relation='friend', annotations=None,
                    last_health_api_success=None
                ) for link in links[member_id]
            ]

            async def load_network_links(relations: list[str] | None = None
                                         ) -> list[NetworkLink]:
                return network_links

            seen: set[object] = set()

            async def cache_set(key: object, value: object) -> bool:
                if key in seen:
                    return False
                seen.add(key)
                return True

            async def cache_delete(key: object) -> None:
                seen.discard(key)

            member = SimpleNamespace(**(vars(self.member) | {
                'member_id': member_id,
                'tls_secret': self.tls_secrets[member_id],
                'data_secret': self.data_secrets[member_id],
                'load_network_links': load_network_links,
                'data': SimpleNamespace(
                    add_log_entry=AsyncMock(),
                    load_network_links=load_network_links
                ),
                'query_cache': SimpleNamespace(
                    set=cache_set, delete=cache_delete
                ),
            }))

            async def get_membership(service_id: int) -> object:
                return member

            return SimpleNamespace(**(vars(config.server) | {
                'account': SimpleNamespace(
                    get_membership=get_membership, network=self.network,
                    memberships={self.service_id: member}
                ),
                'member': member,
            }))

        return {member_id: create_pod(member_id) for member_id in links}

    async def _run_append(
        self, links: dict[UUID, list[UUID]], distance: int, depth: int,
        tamper: bool = False, fail_first_store: bool = False,
        action: DataRequestType = DataRequestType.APPEND,
        permissions: tuple[str, ...] = ('append', )
    ) -> tuple[int, list[tuple[UUID, UUID, dict]], list[tuple[UUID, UUID]]]:
        '''
        The originator writes to the pod of the owner, using the API
        of the pod of the originator

        :returns: result, stored data and the sender and receiver of requests
        '''

        pods: dict[UUID, SimpleNamespace] = self._create_pods(
            links, distance, permissions
        )
        stored: list[tuple[UUID, UUID, dict]] = []
        calls: list[tuple[UUID, UUID]] = []
        failures: list[bool] = [True] if fail_first_store else []

        async def append_data(server: object, member: object, class_name: str,
                              data: dict, origin_id: UUID,
                              origin_id_type: IdType, *args: object,
                              **kwargs: object) -> int:
            self.assertEqual(origin_id_type, IdType.MEMBER)
            if failures:
                failures.pop()
                raise ValueError('storage failure')
            stored.append((member.member_id, UUID(origin_id), data))
            return 1

        async def upsert_data(server: object, member: object,
                              data_class: object, data: dict, origin: Origin,
                              *args: object) -> object:
            await append_data(
                server, member, data_class.name, data, origin.id,
                origin.id_type
            )
            return SimpleNamespace(created=True)

        async def call(url: str, data: dict[str, object], secret: object,
                       **kwargs: object) -> object:
            receiver: UUID = next(pod for pod in pods if str(pod) in url)
            sender: UUID = secret.member_id
            calls.append((sender, receiver))
            body: dict[str, object] = orjson.loads(orjson.dumps(data))
            if tamper and sender != self.origin:
                body['data']['title'] = 'changed by relay'
            status: int
            result: object
            status, result = await self._write(
                action, pods, sender, receiver, body
            )
            return SimpleNamespace(status_code=status, json=lambda: result)

        original_server: object = config.server
        config.server = CurrentServer()
        try:
            with (
                patch('byoda.datamodel.data_proxy.ApiClient.call', new=call),
                patch.object(MemberData, 'append_data', new=append_data),
                patch.object(MemberData, 'upsert_data', new=upsert_data)
            ):
                status: int
                result: object
                status, result = await self._write(
                    action, pods, self.origin, self.origin, {
                        'data': {'title': 'hello'}, 'depth': depth,
                        'remote_member_id': str(self.owner)
                    }
                )
        finally:
            config.server = original_server
        if status != 200:
            raise ByodaValueError(f'{status}: {result}')
        return result, stored, calls

    async def test_append_friend_of_friend(self) -> None:
        relay2: UUID = await self._create_member()
        # Two friends of the originator are friends of the owner
        links: dict[UUID, list[UUID]] = {
            self.origin: [self.relay, relay2],
            self.relay: [self.origin, self.owner],
            relay2: [self.origin, self.owner],
            self.owner: [self.relay, relay2],
        }
        result, stored, calls = await self._run_append(links, 2, 2)
        self.assertEqual(result, 1)
        # Stored once, with the originator as author instead of the relay
        self.assertEqual(
            stored, [(self.owner, self.origin, {'title': 'hello'})]
        )
        self.assertEqual(calls[0], (self.origin, self.owner))
        self.assertIn((self.relay, self.owner), calls)
        self.assertIn((relay2, self.owner), calls)

        # A failure to store the first copy does not block the second copy
        result, stored, _ = await self._run_append(
            links, 2, 2, fail_first_store=True
        )
        self.assertEqual((result, len(stored)), (1, 1))

        for name, distance, depth, tamper in (
            ('contract only allows friends', 1, 2, False),
            ('depth does not allow relays', 2, 1, False),
            ('relay changes data', 2, 2, True),
            ('depth exceeds contract', 2, 4, False),
        ):
            with self.subTest(name), self.assertRaises(ByodaValueError):
                await self._run_append(links, distance, depth, tamper)

        # The relay does not have a link with the originator
        links[self.relay] = [self.owner]
        links[relay2] = [self.owner]
        with self.assertRaises(ByodaValueError):
            await self._run_append(links, 2, 2)

    async def test_upsert_friend_of_friend(self) -> None:
        relay2: UUID = await self._create_member()
        links: dict[UUID, list[UUID]] = {
            self.origin: [self.relay, relay2],
            self.relay: [self.origin, self.owner],
            relay2: [self.origin, self.owner],
            self.owner: [self.relay, relay2],
        }
        for permissions in (('append', ), ('update', ), ('append', 'update')):
            with self.subTest(permissions=permissions):
                result, stored, _ = await self._run_append(
                    links, 2, 2, action=DataRequestType.UPSERT,
                    permissions=permissions
                )
                self.assertEqual(result, {'count': 1, 'created': True})
                # The writer is the originator and not one of the relays
                self.assertEqual(
                    stored, [(self.owner, self.origin, {'title': 'hello'})]
                )

        for name, kwargs in (
            ('no permission', {'permissions': ('read', )}),
            ('relay changes data', {'tamper': True}),
        ):
            with self.subTest(name), self.assertRaises(ByodaValueError):
                await self._run_append(
                    links, 2, 2, action=DataRequestType.UPSERT, **kwargs
                )

    async def test_signature_covers_action(self) -> None:
        values: dict[str, object] = {
            'data': {'title': 'hello'}, 'depth': 1, 'query_id': uuid4(),
            'remote_member_id': self.owner
        }
        append = AppendModel[Node](**values)
        proxy = DataProxy(SimpleNamespace(
            schema=object(), data_secret=self.data_secrets[self.origin],
            member_id=self.origin, service_id=self.service_id
        ))
        proxy.sign_query(CLASS_NAME, append)
        await DataProxy.verify_signature(self.service_id, CLASS_NAME, append)
        upsert = UpsertModel[Node].model_validate(
            append.model_dump(exclude={'origin_class_name'})
        )
        with self.assertRaises(InvalidSignature):
            await DataProxy.verify_signature(
                self.service_id, CLASS_NAME, upsert
            )

    async def test_append_distance_three(self) -> None:
        relay2: UUID = await self._create_member()
        links: dict[UUID, list[UUID]] = {
            self.origin: [self.relay],
            self.relay: [self.origin, relay2],
            relay2: [self.relay, self.owner],
            self.owner: [relay2],
        }
        result, stored, _ = await self._run_append(links, 3, 3)
        self.assertEqual(result, 1)
        self.assertEqual(stored[0][:2], (self.owner, self.origin))
        with self.assertRaises(ByodaValueError):
            await self._run_append(links, 2, 3)

    async def test_append_direct_link(self) -> None:
        links: dict[UUID, list[UUID]] = {
            self.origin: [self.relay], self.relay: [self.origin],
            self.owner: [self.origin],
        }
        for depth in (1, 2, 3):
            with self.subTest(depth=depth):
                result, stored, calls = await self._run_append(links, 1, depth)
                self.assertEqual(result, 1)
                self.assertEqual(stored[0][:2], (self.owner, self.origin))
                # The data is not shared with other pods
                self.assertEqual(calls, [(self.origin, self.owner)])

    async def test_append_unsigned_not_forwarded_for_others(self) -> None:
        append = AppendModel(
            data={'contents': 'test'}, depth=1, remote_member_id=uuid4()
        )
        auth: PodApiRequestAuth = self._auth(self.origin)
        self.assertTrue(await auth.review_data_request(
            self.service_id, 'messages', DataOperationType.APPEND, 1, append
        ))
        with patch(
            'byoda.datamodel.data_proxy.ApiClient.call', new=AsyncMock()
        ) as call:
            with self.assertRaises(ByodaValueError):
                await MemberData.proxy_write(
                    self.member, DataRequestType.APPEND, 'messages', append,
                    '127.0.0.1', auth
                )
            call.assert_not_called()

    async def test_service_rights_only_for_service(self) -> None:
        data_class = self.member.schema.data_classes['messages']
        for id_type, expected in (
            (IdType.SERVICE, True), (IdType.MEMBER, None), (IdType.APP, None)
        ):
            with self.subTest(id_type=id_type):
                auth: PodApiRequestAuth = self._auth(None)
                auth.is_authenticated = True
                auth.id_type = id_type
                auth.service_id = self.service_id
                if id_type == IdType.MEMBER:
                    auth.member_id = self.origin
                self.assertEqual(
                    await data_class.authorize_access(
                        DataOperationType.SUBSCRIBE, auth, self.service_id, 0
                    ), expected
                )


if __name__ == '__main__':
    unittest.main()
