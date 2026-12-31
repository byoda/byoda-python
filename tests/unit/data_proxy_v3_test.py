#!/usr/bin/env python3

'''
Test cases for data-proxy signature format version 4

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
from unittest.mock import ANY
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
from byoda.exceptions import ByodaRuntimeError
from byoda.models.data_api_models import AppendModel
from byoda.models.data_api_models import QueryModel
from byoda.models.data_api_models import SIGNATURE_FORMAT_VERSION
from byoda.models.data_api_models import UpdatesModel, UpsertResponse
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.util.api_client.api_client import ApiClient, HttpResponse
from podserver.dependencies.pod_api_request_auth import PodApiRequestAuth

TEST_DIR: str = '/tmp/byoda-tests/data-proxy-signature'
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

    module_name: str = f'generated_data_proxy_{uuid4().hex}'
    spec = importlib.util.spec_from_file_location(module_name, filename)
    module: ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    with patch.dict(sys.modules, {dependency: dependency_module}):
        spec.loader.exec_module(module)
    return module


class _FakeItem(BaseModel):
    item_id: UUID | None = None
    created: datetime | None = None
    score: float | None = None
    tags: list[str] | None = None
    child: '_FakeItem | None' = None


class _StubAuth:
    def __init__(self) -> None:
        self.id: UUID = UUID('22222222-2222-2222-2222-222222222222')
        self.id_type: IdType = IdType.MEMBER
        self.member_id: UUID = MEMBER_ID

    async def review_upsert_request(
        self, *args: object
    ) -> tuple[bool, bool]:
        self.review_args: tuple[object, ...] = args
        return True, True

    async def review_data_request(
        self, *args: object, **kwargs: object
    ) -> bool:
        self.review_args: tuple[object, ...] = args
        return True

    async def authorize_data_request(self, *args: object) -> bool:
        return True


class TestDataProxySignature(unittest.IsolatedAsyncioTestCase):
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

    def _query(self, **kwargs: object) -> QueryModel:
        values: dict[str, object] = {
            'query_id': uuid4(), 'filter': NESTED_FILTER, 'depth': 2,
            'relations': ['friend'], 'fields': {'score', 'creator'},
        }
        return QueryModel(**(values | kwargs))

    def _proxy(self, service_id: int, secret: MemberDataSecret) -> DataProxy:
        return DataProxy(SimpleNamespace(
            schema=object(), data_secret=secret, member_id=MEMBER_ID,
            service_id=service_id,
        ))

    async def test_signature_covers_query(self) -> None:
        _, service, secret = await self._create_fixture()
        service_id: int = service.service_id
        query: QueryModel = self._query()
        self._proxy(service_id, secret).sign_query(CLASS_NAME, query)
        self.assertEqual(query.origin_depth, 2)

        # What a pod receives after the query has been forwarded
        received: QueryModel = QueryModel.model_validate_json(
            orjson.dumps(query.model_copy(update={'depth': 1}).model_dump(),
                         default=list)
        )
        with patch(
            'byoda.datamodel.data_proxy.MemberDataSecret.download',
            new=AsyncMock(return_value=secret),
        ):
            await DataProxy.verify_signature(service_id, CLASS_NAME, received)

            with self.assertRaises(InvalidSignature):
                await DataProxy.verify_signature(
                    service_id, 'other_class', received
                )
            with self.assertRaises(InvalidSignature):
                await DataProxy.verify_signature(
                    service_id + 1, CLASS_NAME, received
                )

            changes: dict[str, object] = {
                'query_id': uuid4(), 'origin_member_id': uuid4(),
                'origin_depth': 3, 'remote_member_id': uuid4(),
                'relations': ['family'], 'filter': PLAIN_FILTER,
                'fields': {'score'}, 'first': 1000, 'after': '12345678',
                'timestamp': datetime.now(timezone.utc),
            }
            for field, value in changes.items():
                with self.subTest(field=field):
                    with self.assertRaises(InvalidSignature):
                        await DataProxy.verify_signature(
                            service_id, CLASS_NAME,
                            received.model_copy(update={field: value})
                        )

    async def test_versions_rejected(self) -> None:
        ecdsa: str = _b64(b'ecdsa-signature')
        mldsa: str = _b64(b'mldsa-signature')
        for version in (1, 2, 3):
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

        for version in (None, 1, 2, 3):
            with self.subTest(verify_version=version):
                with self.assertRaises(ValueError):
                    await DataProxy.verify_signature(
                        SERVICE_ID, CLASS_NAME, self._query().model_copy(
                            update={
                                'origin_signature': ecdsa,
                                'origin_pq_signature': mldsa,
                                'signature_format_version': version,
                            }
                        )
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
                signature_format_version=4,
            )
        with self.assertRaises(ValidationError):
            UpdatesModel(
                origin_signature=ecdsa,
                signature_format_version=4,
            )
        with self.assertRaises(ValidationError):
            QueryModel(
                origin_pq_signature=_b64(b'mldsa-signature'),
                signature_format_version=4,
            )

        for ecdsa_value, mldsa_value in ((ecdsa, None), (None, ecdsa)):
            with self.assertRaises(ValueError):
                await DataProxy.verify_signature(
                    SERVICE_ID, CLASS_NAME, self._query().model_copy(update={
                        'origin_signature': ecdsa_value,
                        'origin_pq_signature': mldsa_value,
                        'signature_format_version': 4,
                    })
                )

    async def test_origin_requires_signature(self) -> None:
        for values in ({'origin_member_id': MEMBER_ID}, {'origin_depth': 1}):
            with self.subTest(values=values):
                with self.assertRaises(ValidationError):
                    QueryModel(**values)

    async def test_memberdata_signs_query(self) -> None:
        signature = HybridSignature(ecdsa=b'ecdsa', mldsa=b'mldsa')
        member = SimpleNamespace(
            schema=object(),
            member_id=MEMBER_ID,
            service_id=SERVICE_ID,
            data_secret=SimpleNamespace(
                sign_message=lambda message, purpose: signature
            ),
        )
        for filters in (PLAIN_FILTER, NESTED_FILTER):
            with self.subTest(filter=filters), patch.object(
                DataProxy, 'proxy_query_request',
                new=AsyncMock(return_value=[])
            ) as forward:
                query: QueryModel = self._query(filter=filters)
                await MemberData._get_data_from_pods_recursively(
                    member, CLASS_NAME, query, MEMBER_ID, {}
                )
                self.assertEqual(query.signature_format_version, 4)
                self.assertEqual(query.origin_member_id, MEMBER_ID)
                self.assertEqual(query.origin_depth, query.depth)
                self.assertEqual(query.origin_signature, _b64(b'ecdsa'))
                self.assertEqual(query.origin_pq_signature, _b64(b'mldsa'))
                self.assertIs(forward.call_args.args[1], query)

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
            query: QueryModel = self._query()
            self._proxy(service.service_id, secret).sign_query(
                CLASS_NAME, query
            )
            query.depth = 1
            signature: HybridSignature = HybridSignature.from_b64(
                query.origin_signature, query.origin_pq_signature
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
                    service_id, class_name, query_model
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
                # Access is based on the originator so the authorization
                # needs the signed query
                self.assertEqual(
                    auth.review_args[-1].origin_signature,
                    signature.ecdsa_b64(),
                )
                self.assertEqual(
                    received['origin_signature'],
                    signature.ecdsa_b64(),
                )
                self.assertEqual(
                    received['origin_pq_signature'],
                    signature.mldsa_b64(),
                )
                self.assertEqual(
                    received['signature_format_version'], 4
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

    async def test_generated_append_route(self) -> None:
        '''
        The signature must still match after the data went through JSON and
        the model of the data class, and authorization needs the request
        '''

        _, service, secret = await self._create_fixture()
        data_class = _fake_data_class()
        data_class.type.value = 'array'
        with tempfile.TemporaryDirectory() as directory:
            filename: str = _write_rendered_module(
                directory, _render_template(data_class)
            )
            with (
                patch.object(config, 'app', FastAPI(), create=True),
                patch.object(sys.modules[__name__], '_FakeObject', _FakeItem)
            ):
                module: ModuleType = _load_generated_module(filename)

        route = getattr(module, f'{CLASS_NAME}_append_{SERVICE_ID}_{VERSION}')
        append = AppendModel[_FakeItem](
            data={
                'item_id': uuid4(), 'created': '2026-12-31T12:00:00.5+02:00',
                'score': 1.10, 'tags': ['b', 'a'],
                'child': {'created': '2026-12-31T12:00:00Z'},
            }, query_id=uuid4(), depth=2, remote_member_id=uuid4()
        )
        config.server.account = SimpleNamespace(
            get_membership=AsyncMock(return_value=SimpleNamespace(
                member_id=append.remote_member_id
            ))
        )
        self._proxy(service.service_id, secret).sign_query(CLASS_NAME, append)
        append.depth = 1
        received = AppendModel[_FakeItem].model_validate_json(
            orjson.dumps(append.model_dump())
        )
        auth = _StubAuth()
        request = SimpleNamespace(
            headers={}, client=SimpleNamespace(host='localhost')
        )
        with patch.object(
            MemberData, 'append', new=AsyncMock(return_value=1)
        ) as mock_append:
            self.assertEqual(await route(request, auth, received), 1)
        self.assertIs(auth.review_args[-1], received)
        self.assertIs(mock_append.call_args.args[2], received)

        with patch(
            'byoda.datamodel.data_proxy.MemberDataSecret.download',
            new=AsyncMock(return_value=secret),
        ):
            await DataProxy.verify_signature(
                service.service_id, CLASS_NAME, received
            )
            received.data.score = 2.0
            with self.assertRaises(InvalidSignature):
                await DataProxy.verify_signature(
                    service.service_id, CLASS_NAME, received
                )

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
            schema=SimpleNamespace(
                data_classes={CLASS_NAME: data_class}, max_query_depth=3
            ),
            data_secret=SimpleNamespace(
                sign_message=lambda *_: SimpleNamespace(
                    ecdsa_b64=lambda: 'ecdsa', mldsa_b64=lambda: 'mldsa'
                )
            ),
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
            json={'data': {'item_id': 'example'}, 'depth': 1,
                  'remote_member_id': str(member_id), **envelope},
        )

    def signed_envelope(self, query_id: UUID, **kwargs: object
                        ) -> dict[str, object]:
        return {
            'data': {'item_id': 'example'}, 'query_id': query_id,
            'remote_member_id': self.remote_id, 'timestamp': ANY,
            'origin_member_id': MEMBER_ID, 'origin_signature': 'ecdsa',
            'origin_pq_signature': 'mldsa',
            'signature_format_version': SIGNATURE_FORMAT_VERSION,
        } | kwargs

    async def test_unreachable_member(self):
        self.transport.side_effect = ByodaRuntimeError('no connection')
        for post in (self.post_append, self.post_upsert):
            response = await post(self.remote_id)
            self.assertEqual(response.status_code, 502)

    async def test_invalid_response(self):
        self.transport.return_value = HttpResponse(200, json={'count': 'a'})
        for post in (self.post_append, self.post_upsert):
            response = await post(self.remote_id)
            self.assertEqual(response.status_code, 502)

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
            relations=['friend'],
        )
        self.assertEqual(response.status_code, 200)
        self.transport.assert_awaited_once_with(
            f'https://{self.remote_id}.mem-{SERVICE_ID}.{NETWORK}:444'
            f'/api/v1/data/{SERVICE_ID}/{CLASS_NAME}/upsert',
            method='POST', secret=self.member.tls_secret, raise_for_error=False,
            data=self.signed_envelope(
                query_id, depth=2, origin_depth=3, relations=['friend']
            ),
        )

    async def test_upsert_to_self_not_proxied(self):
        self.local_upsert.return_value = UpsertResponse(count=1, created=True)
        response = await self.post_upsert(MEMBER_ID, depth=0)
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
            data=self.signed_envelope(
                query_id, depth=0, origin_depth=1, relations=None
            ) | {'origin_class_name': 'source'},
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
            for depth in (0, 4):
                with self.subTest(depth=depth):
                    response = await self.post_append(
                        self.remote_id, depth=depth,
                    )
                    self.assertEqual(response.status_code, 400)
                    review.assert_awaited_with(
                        SERVICE_ID, CLASS_NAME, DataOperationType.APPEND,
                        depth, ANY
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
