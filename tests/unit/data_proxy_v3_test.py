#!/usr/bin/env python3

'''
Test cases for data-proxy signature format version 3

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import ast
import base64
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest

from datetime import datetime
from datetime import timezone
from types import ModuleType
from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4
from unittest.mock import AsyncMock
from unittest.mock import patch

import jinja2
import orjson

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from pydantic import ValidationError

from cryptography.exceptions import InvalidSignature

from byoda import config
from byoda.datamodel.data_proxy import DataProxy
from byoda.datamodel.memberdata import MemberData
from byoda.datamodel.network import Network
from byoda.datamodel.schema import Schema
from byoda.datamodel.service import Service
from byoda.datatypes import DataOperationType, DataRequestType, IdType
from byoda.datatypes import ServerRole
from byoda.models.data_api_models import QueryModel
from byoda.models.data_api_models import UpdatesModel, UpsertResponse
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.util.api_client.api_client import ApiClient, HttpResponse
from podserver.dependencies.pod_api_request_auth import PodApiRequestAuth

TEST_DIR: str = '/tmp/byoda-tests/data-proxy-v3'
NETWORK: str = 'test.net'
SCHEMA_PATH: str = 'tests/collateral/dummy-unsigned-service-schema.json'
SCHEMA_FILE: str = 'schema.json'
SERVICE_ID: int = 12345678
CLASS_NAME: str = 'items'
VERSION: int = 1
MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')

PLAIN_FILTER: dict[str, dict[str, str]] = {
    'creator': {'eq': 'alice'},
}
NESTED_FILTER: dict[str, object] = {
    '$and': [
        {'score': {'gt': 10}},
        {
            '$or': [
                {'creator': {'eq': 'alice'}},
                {'creator': {'eq': 'bob'}},
            ]
        },
    ]
}


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode('ascii')


def _fake_data_class() -> SimpleNamespace:
    return SimpleNamespace(
        name=CLASS_NAME,
        service_id=SERVICE_ID,
        version=VERSION,
        type=SimpleNamespace(value='object'),
        referenced_class=None,
    )


def _render_template(data_class: object) -> str:
    environment: jinja2.Environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(Schema.SCHEMA_TEMPLATE_DIRECTORY),
        trim_blocks=True,
        autoescape=True,
        extensions=['jinja2.ext.do', 'jinja2.ext.loopcontrols'],
    )
    template = environment.get_template('pydantic-model-rest-apis.py.jinja')
    return template.render(data_class=data_class)


def _write_rendered_module(directory: str, code: str) -> str:
    filename: str = os.path.join(
        directory,
        f'pydantic_{SERVICE_ID}_{VERSION}_{CLASS_NAME}.py',
    )
    with open(filename, 'w') as file_desc:
        file_desc.write(code)
    return filename


class _FakeObject(BaseModel):
    item_id: str | None = None


def _load_generated_module(filename: str) -> ModuleType:
    dependency: str = (
        f'podserver.codegen.pydantic_service_{SERVICE_ID}_{VERSION}'
    )
    dependency_module: ModuleType = ModuleType(dependency)
    setattr(dependency_module, CLASS_NAME, _FakeObject)
    setattr(dependency_module, f'{CLASS_NAME}_update_input', _FakeObject)
    setattr(dependency_module, f'{CLASS_NAME}_upsert_input', _FakeObject)

    module_name: str = f'generated_data_proxy_v3_{uuid4().hex}'
    spec = importlib.util.spec_from_file_location(module_name, filename)
    module: ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    with patch.dict(sys.modules, {dependency: dependency_module}):
        spec.loader.exec_module(module)
    return module


class _StubAuth:
    def __init__(self) -> None:
        self.id: UUID = UUID('22222222-2222-2222-2222-222222222222')
        self.id_type: IdType = IdType.MEMBER

    async def review_data_request(
        self, *args: object, **kwargs: object
    ) -> bool:
        return True

    async def authorize_data_request(self, *args: object) -> bool:
        return True


class TestDataProxyV3(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.original_server: object = getattr(config, 'server', None)
        config.server = SimpleNamespace(
            network=SimpleNamespace(name=NETWORK)
        )

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.validated_certs.clear()

    async def _create_fixture(
        self,
    ) -> tuple[Network, Service, MemberDataSecret]:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
        network: Network = await Network.create(
            NETWORK, TEST_DIR, 'byoda'
        )
        network.roles = [ServerRole.Pod]
        backend: object = network.paths.storage_driver
        config.server = SimpleNamespace(
            network=network,
            paths=network.paths,
            document_store=SimpleNamespace(backend=backend),
            local_storage=backend,
            data_store=None,
            cache_store=None,
        )
        config.validated_certs.clear()
        shutil.copy(SCHEMA_PATH, os.path.join(TEST_DIR, SCHEMA_FILE))
        service: Service = Service(network=network)
        await service.examine_servicecontract(SCHEMA_FILE)
        await service.create_secrets(
            network.services_ca, local=True
        )

        secret: MemberDataSecret = MemberDataSecret(
            MEMBER_ID, service.service_id
        )
        csr = await secret.create_csr()
        cert_chain = service.members_ca.sign_csr(csr)
        secret.from_signed_cert(cert_chain)
        secret.validate_cached()
        self.assertTrue(secret.validated)
        return network, service, secret

    async def test_v3_plaintext(self) -> None:
        timestamp: datetime = datetime(
            2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc
        )
        filters_cases: dict[str, object] = {
            'plain': PLAIN_FILTER,
            'nested': NESTED_FILTER,
        }
        for name, filters in filters_cases.items():
            with self.subTest(filter=name):
                actual: bytes = DataProxy._create_plaintext(
                    SERVICE_ID,
                    ['friend'],
                    filters,
                    timestamp,
                    MEMBER_ID,
                    signature_format_version=3,
                )
                expected: bytes = orjson.dumps(
                    {
                        'signature_format_version': 3,
                        'service_id': SERVICE_ID,
                        'relations': ['friend'],
                        'timestamp': timestamp,
                        'origin_member_id': MEMBER_ID,
                        'filters': filters,
                    },
                    option=orjson.OPT_SORT_KEYS,
                )
                self.assertEqual(actual, expected)

    async def test_round_trip(self) -> None:
        network, service, secret = await self._create_fixture()
        member = SimpleNamespace(
            schema=object(),
            data_secret=secret,
            member_id=MEMBER_ID,
            service_id=service.service_id,
        )
        proxy = DataProxy(member)
        timestamp: datetime = datetime(
            2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc
        )
        signature: HybridSignature = proxy.create_signature(
            service.service_id,
            ['friend'],
            PLAIN_FILTER,
            timestamp,
            MEMBER_ID,
            member_data_secret=secret,
            signature_format_version=3,
        )
        self.assertGreater(len(signature.ecdsa), 0)
        self.assertEqual(len(signature.mldsa), 3309)

        with patch(
            'byoda.datamodel.data_proxy.MemberDataSecret.download',
            new=AsyncMock(return_value=secret),
        ):
            await proxy.verify_signature(
                service.service_id,
                ['friend'],
                PLAIN_FILTER,
                timestamp,
                MEMBER_ID,
                signature.ecdsa_b64(),
                signature.mldsa_b64(),
                3,
            )

    async def test_versions_rejected(self) -> None:
        ecdsa: str = _b64(b'ecdsa-signature')
        mldsa: str = _b64(b'mldsa-signature')
        for version in (1, 2):
            with self.subTest(version=version):
                with self.assertRaises(ValidationError):
                    QueryModel(
                        origin_signature=ecdsa,
                        origin_pq_signature=mldsa,
                        signature_format_version=version,
                    )
                with self.assertRaises(ValidationError):
                    UpdatesModel(
                        origin_signature=ecdsa,
                        origin_pq_signature=mldsa,
                        signature_format_version=version,
                    )

        with self.assertRaises(ValidationError):
            QueryModel(
                origin_signature=ecdsa,
                origin_pq_signature=mldsa,
            )
        with self.assertRaises(ValidationError):
            UpdatesModel(
                origin_signature=ecdsa,
                origin_pq_signature=mldsa,
            )

        timestamp: datetime = datetime(
            2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc
        )
        for version in (None, 1, 2):
            with self.subTest(verify_version=version):
                with self.assertRaises(ValueError):
                    await DataProxy.verify_signature(
                        SERVICE_ID,
                        None,
                        None,
                        timestamp,
                        MEMBER_ID,
                        ecdsa,
                        mldsa,
                        version,
                    )

    async def test_unsigned_query_valid(self) -> None:
        query: QueryModel = QueryModel()
        self.assertIsNone(query.origin_signature)
        self.assertIsNone(query.origin_pq_signature)
        self.assertIsNone(query.signature_format_version)

        query = QueryModel(filter=PLAIN_FILTER, depth=0)
        self.assertIsNone(query.origin_signature)
        self.assertIsNone(query.origin_pq_signature)
        self.assertIsNone(query.signature_format_version)

        updates: UpdatesModel = UpdatesModel()
        self.assertIsNone(updates.origin_signature)
        self.assertIsNone(updates.origin_pq_signature)
        self.assertIsNone(updates.signature_format_version)

    async def test_missing_pq_signature_rejected(self) -> None:
        ecdsa: str = _b64(b'ecdsa-signature')
        with self.assertRaises(ValidationError):
            QueryModel(
                origin_signature=ecdsa,
                signature_format_version=3,
            )
        with self.assertRaises(ValidationError):
            UpdatesModel(
                origin_signature=ecdsa,
                signature_format_version=3,
            )
        with self.assertRaises(ValidationError):
            QueryModel(
                origin_pq_signature=_b64(b'mldsa-signature'),
                signature_format_version=3,
            )

        timestamp: datetime = datetime(
            2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc
        )
        with self.assertRaises(ValueError):
            await DataProxy.verify_signature(
                SERVICE_ID,
                None,
                None,
                timestamp,
                MEMBER_ID,
                ecdsa,
                None,
                3,
            )
        with self.assertRaises(ValueError):
            await DataProxy.verify_signature(
                SERVICE_ID,
                None,
                None,
                timestamp,
                MEMBER_ID,
                None,
                _b64(b'mldsa-signature'),
                3,
            )

    async def test_memberdata_uses_v3(self) -> None:
        member = SimpleNamespace(
            schema=object(),
            member_id=MEMBER_ID,
            service_id=SERVICE_ID,
        )
        created: list[dict[str, object]] = []
        forwarded: list[QueryModel] = []

        def fake_create_signature(
            proxy_self: DataProxy,
            service_id: int,
            relations: list[str] | None,
            filters: dict[str, str] | None,
            timestamp: datetime,
            origin_member_id: UUID | str,
            member_data_secret: MemberDataSecret | None = None,
            log_data: dict[str, object] = {},
            signature_format_version: int | None = None,
        ) -> HybridSignature:
            created.append({'version': signature_format_version})
            return HybridSignature(ecdsa=b'ecdsa', mldsa=b'mldsa')

        async def fake_proxy_query_request(
            proxy_self: DataProxy,
            class_name: str,
            query: QueryModel,
            sending_member_id: UUID,
            log_data: dict[str, object],
        ) -> list[dict[str, object]]:
            forwarded.append(query)
            return []

        cases: dict[str, object] = {
            'plain': PLAIN_FILTER,
            'nested': NESTED_FILTER,
        }
        with patch.object(
            DataProxy, 'create_signature', new=fake_create_signature
        ), patch.object(
            DataProxy, 'proxy_query_request', new=fake_proxy_query_request
        ):
            for name, filter_expression in cases.items():
                with self.subTest(filter=name):
                    query: QueryModel = QueryModel(
                        filter=filter_expression,
                        relations=['friend'],
                        depth=1,
                    )
                    await MemberData._get_data_from_pods_recursively(
                        member,
                        CLASS_NAME,
                        query,
                        MEMBER_ID,
                        {},
                    )
                    self.assertEqual(created[-1]['version'], 3)
                    self.assertEqual(query.signature_format_version, 3)
                    self.assertEqual(
                        query.origin_signature, _b64(b'ecdsa')
                    )
                    self.assertEqual(
                        query.origin_pq_signature, _b64(b'mldsa')
                    )
                    self.assertIs(forwarded[-1], query)

    async def test_forwarded_request_verifies(self) -> None:
        network, service, secret = await self._create_fixture()
        data_class = _fake_data_class()
        code: str = _render_template(data_class)
        with tempfile.TemporaryDirectory() as directory:
            filename: str = _write_rendered_module(directory, code)
            with patch.object(config, 'app', FastAPI(), create=True):
                module: ModuleType = _load_generated_module(filename)

            route = getattr(
                module,
                f'{CLASS_NAME}_query_{SERVICE_ID}_{VERSION}',
            )
            timestamp: datetime = datetime(
                2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc
            )
            member = SimpleNamespace(
                schema=object(),
                data_secret=secret,
                member_id=MEMBER_ID,
                service_id=service.service_id,
            )
            proxy = DataProxy(member)
            signature: HybridSignature = proxy.create_signature(
                service.service_id,
                ['friend'],
                NESTED_FILTER,
                timestamp,
                MEMBER_ID,
                member_data_secret=secret,
                signature_format_version=3,
            )
            query: QueryModel = QueryModel(
                query_id=uuid4(),
                filter=NESTED_FILTER,
                depth=1,
                relations=['friend'],
                timestamp=timestamp,
                origin_member_id=MEMBER_ID,
                origin_signature=signature.ecdsa_b64(),
                origin_pq_signature=signature.mldsa_b64(),
                signature_format_version=3,
            )
            forwarded: dict[str, object] = query.model_dump()

            received: dict[str, object] = {}

            async def verifying_get(
                service_id: int,
                class_name: str,
                query_id: UUID,
                fields: list[str] | None,
                data_filter: object,
                first: int,
                after: str | None,
                depth: int,
                relations: list[str] | None,
                remote_member_id: UUID | None,
                query_timestamp: datetime,
                origin_member_id: UUID,
                origin_signature: str,
                origin_pq_signature: str,
                signature_format_version: int,
                query_model: QueryModel,
                remote_addr: str,
                auth: object,
                class_ref: object,
                edge_class_ref: object,
                log_data: dict[str, object] | None = None,
            ) -> list[object]:
                received['origin_signature'] = origin_signature
                received['origin_pq_signature'] = origin_pq_signature
                received['signature_format_version'] = (
                    signature_format_version
                )
                await DataProxy.verify_signature(
                    service_id,
                    relations,
                    data_filter,
                    query_timestamp,
                    origin_member_id,
                    origin_signature,
                    origin_pq_signature,
                    signature_format_version,
                )
                return []

            request = SimpleNamespace(
                headers={},
                client=SimpleNamespace(host='localhost'),
            )
            auth = _StubAuth()

            with patch.object(
                MemberData, 'get', new=verifying_get
            ), patch(
                'byoda.datamodel.data_proxy.MemberDataSecret.download',
                new=AsyncMock(return_value=secret),
            ):
                received.clear()
                response = await route(
                    request,
                    auth,
                    QueryModel.model_validate(forwarded),
                )
                self.assertEqual(response.total_count, 0)
                self.assertEqual(
                    received['origin_signature'],
                    signature.ecdsa_b64(),
                )
                self.assertEqual(
                    received['origin_pq_signature'],
                    signature.mldsa_b64(),
                )
                self.assertEqual(
                    received['signature_format_version'], 3
                )

                altered_cases: dict[str, tuple[bytes, bytes]] = {
                    'ecdsa': (
                        signature.ecdsa[:-1]
                        + bytes([signature.ecdsa[-1] ^ 1]),
                        signature.mldsa,
                    ),
                    'mldsa': (
                        signature.ecdsa,
                        signature.mldsa[:-1]
                        + bytes([signature.mldsa[-1] ^ 1]),
                    ),
                }
                for name, (ecdsa, mldsa) in altered_cases.items():
                    with self.subTest(altered=name):
                        altered: QueryModel = query.model_copy(
                            deep=True
                        )
                        altered.origin_signature = _b64(ecdsa)
                        altered.origin_pq_signature = _b64(mldsa)
                        with self.assertRaises(InvalidSignature):
                            await route(request, auth, altered)

                removed_cases: dict[str, str] = {
                    'origin_signature': 'origin_signature',
                    'origin_pq_signature': 'origin_pq_signature',
                }
                for name, field_name in removed_cases.items():
                    with self.subTest(removed=name):
                        removed: dict[str, object] = dict(forwarded)
                        del removed[field_name]
                        with self.assertRaises(ValidationError):
                            QueryModel.model_validate(removed)

    async def test_template_passes_pq_signature(self) -> None:
        data_class = _fake_data_class()
        code: str = _render_template(data_class)
        with tempfile.TemporaryDirectory() as directory:
            filename: str = _write_rendered_module(directory, code)
            with open(filename) as file_desc:
                source: str = file_desc.read()

        self.assertIn('query.origin_pq_signature', source)
        tree = ast.parse(source)
        found: bool = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr == 'get'
                and isinstance(func.value, ast.Name)
                and func.value.id == 'MemberData'
            ):
                continue
            arguments: list[str] = [
                ast.unparse(argument) for argument in node.args
            ]
            if 'query.origin_signature' not in arguments:
                continue
            found = True
            index: int = arguments.index('query.origin_signature')
            self.assertGreater(len(arguments), index + 1)
            self.assertEqual(
                arguments[index + 1], 'query.origin_pq_signature'
            )
        self.assertTrue(found)


class TestDataProxyWrites(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.remote_id = uuid4()
        self.app = FastAPI()
        self.app.dependency_overrides[PodApiRequestAuth] = _StubAuth
        data_class = _fake_data_class()
        data_class.type.value = 'array'
        data_class.referenced_class = SimpleNamespace(name=CLASS_NAME)
        data_class.key_fields = ['item_id']
        self.member = SimpleNamespace(
            member_id=MEMBER_ID, network=SimpleNamespace(name=NETWORK),
            service_id=SERVICE_ID, tls_secret=object(),
            schema=SimpleNamespace(data_classes={CLASS_NAME: data_class}),
            data=SimpleNamespace(add_log_entry=AsyncMock()),
        )
        self.enterContext(patch.object(config, 'app', self.app))
        self.enterContext(patch.object(config, 'server', SimpleNamespace(
            account=SimpleNamespace(get_membership=AsyncMock(
                return_value=self.member
            )),
        )))

        directory = self.enterContext(tempfile.TemporaryDirectory())
        filename = _write_rendered_module(
            directory, _render_template(data_class)
        )
        module = _load_generated_module(filename)
        self.addCleanup(sys.modules.pop, module.__name__, None)
        self.app.include_router(module.router)
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=self.app), base_url='http://testserver',
        ))
        self.transport = self.enterContext(
            patch.object(ApiClient, 'call')
        )
        self.local_upsert = self.enterContext(patch.object(
            MemberData, 'upsert', new_callable=AsyncMock
        ))
        self.local_append = self.enterContext(patch.object(
            MemberData, 'append_data', new_callable=AsyncMock,
        ))

    async def post_upsert(self, member_id, **envelope):
        return await self.client.post(
            f'/api/v1/data/{SERVICE_ID}/{CLASS_NAME}/upsert',
            json={'data': {'item_id': 'example'},
                  'remote_member_id': str(member_id), **envelope},
        )

    async def test_proxied_upsert_409_passed_through(self):
        body = {'detail': 'duplicate key'}
        self.transport.return_value = HttpResponse(409, json=body)
        response = await self.post_upsert(self.remote_id)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), body)
        self.local_upsert.assert_not_called()

    async def test_proxied_upsert_returns_created_flag(self):
        for created in (True, False):
            with self.subTest(created=created):
                body = {'count': 1, 'created': created}
                self.transport.return_value = HttpResponse(200, json=body)
                response = await self.post_upsert(self.remote_id)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), body)

    async def test_proxied_upsert_envelope(self):
        self.transport.return_value = HttpResponse(
            200, json={'count': 1, 'created': True},
        )
        query_id = uuid4()
        response = await self.post_upsert(
            self.remote_id, query_id=str(query_id), depth=3,
        )
        self.assertEqual(response.status_code, 200)
        self.transport.assert_awaited_once_with(
            f'https://{self.remote_id}.mem-{SERVICE_ID}.{NETWORK}:444'
            f'/api/v1/data/{SERVICE_ID}/{CLASS_NAME}/upsert',
            method='POST', secret=self.member.tls_secret, raise_for_error=False,
            data={
                'data': {'item_id': 'example'}, 'remote_member_id': None,
                'query_id': query_id, 'depth': 0,
            },
        )

    async def test_upsert_to_self_not_proxied(self):
        self.local_upsert.return_value = UpsertResponse(count=1, created=True)
        response = await self.post_upsert(MEMBER_ID, depth=2)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'count': 1, 'created': True})
        self.local_upsert.assert_awaited_once()
        self.transport.assert_not_called()

    async def post_append(self, member_id, **envelope):
        return await self.client.post(
            f'/api/v1/data/{SERVICE_ID}/{CLASS_NAME}/append',
            json={'data': {'item_id': 'example'}, 'depth': 1,
                  'remote_member_id': str(member_id), **envelope},
        )

    async def test_proxied_append_409_passed_through(self):
        body = {'detail': 'duplicate key'}
        self.transport.return_value = HttpResponse(409, json=body)
        response = await self.post_append(self.remote_id)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), body)
        self.local_append.assert_not_called()

    async def test_proxied_append_403_passed_through(self):
        body = {'detail': 'append permission denied'}
        self.transport.return_value = HttpResponse(403, json=body)
        response = await self.post_append(self.remote_id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), body)
        self.local_append.assert_not_called()

    async def test_proxied_append_success_returns_count(self):
        self.transport.return_value = HttpResponse(200, json=1)
        query_id = uuid4()
        response = await self.post_append(
            self.remote_id, query_id=str(query_id), origin_class_name='source',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), 1)
        self.transport.assert_awaited_once_with(
            f'https://{self.remote_id}.mem-{SERVICE_ID}.{NETWORK}:444'
            f'/api/v1/data/{SERVICE_ID}/{CLASS_NAME}/append',
            method='POST', secret=self.member.tls_secret, raise_for_error=False,
            data={
                'data': {'item_id': 'example'},
                'remote_member_id': self.remote_id,
                'query_id': query_id, 'depth': 0, 'origin_class_name': 'source',
            },
        )
        log_entry = self.member.data.add_log_entry
        log_entry.assert_awaited_once()
        self.assertEqual(log_entry.await_args.args[2:], (
            DataRequestType.APPEND, 'REST Data', CLASS_NAME,
        ))
        self.assertEqual(log_entry.await_args.kwargs, {
            'query_id': query_id, 'depth': 1, 'remote_member_id': self.remote_id,
        })

    async def test_proxied_append_invalid_depth_returns_400(self):
        with patch.object(
            _StubAuth, 'review_data_request', return_value=True,
        ) as review:
            for depth in (0, 2):
                with self.subTest(depth=depth):
                    response = await self.post_append(
                        self.remote_id, depth=depth,
                    )
                    self.assertEqual(response.status_code, 400)
                    review.assert_awaited_with(
                        SERVICE_ID, CLASS_NAME, DataOperationType.APPEND, 1,
                    )
        self.transport.assert_not_called()
        self.local_append.assert_not_called()

    async def test_append_to_self_not_proxied(self):
        self.local_append.return_value = 1
        response = await self.post_append(MEMBER_ID, depth=0)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), 1)
        self.local_append.assert_awaited_once()
        self.member.data.add_log_entry.assert_awaited_once()
        self.transport.assert_not_called()

    async def test_local_append_passes_origin_class_name(self):
        self.local_append.return_value = 1
        response = await self.post_append(
            MEMBER_ID, depth=0, origin_class_name='source'
        )
        self.assertEqual(response.status_code, 200)
        args = self.local_append.await_args.args
        self.assertEqual(args[6], 'source')


if __name__ == '__main__':
    unittest.main()
