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
from pydantic import BaseModel
from pydantic import ValidationError

from cryptography.exceptions import InvalidSignature

from byoda import config
from byoda.datamodel.data_proxy import DataProxy
from byoda.datamodel.memberdata import MemberData
from byoda.datamodel.network import Network
from byoda.datamodel.schema import Schema
from byoda.datamodel.service import Service
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.models.data_api_models import QueryModel
from byoda.models.data_api_models import UpdatesModel
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.member_data_secret import MemberDataSecret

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


if __name__ == '__main__':
    unittest.main()
