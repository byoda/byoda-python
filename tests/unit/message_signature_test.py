#!/usr/bin/env python3

'''
Test cases for hybrid data contract signatures

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import shutil
import base64
import unittest

from copy import deepcopy
from types import SimpleNamespace

import orjson

from byoda import config
from byoda.datamodel.network import Network
from byoda.datamodel.schema import Schema
from byoda.datamodel.service import Service
from byoda.datatypes import ServerRole
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.hybrid_signature import SignaturePurpose
from byoda.secrets.secret import UnvalidatedSecretError
from byoda.util.message_signature import MessageSignature
from byoda.util.message_signature import NetworkSignature
from byoda.util.message_signature import ServiceSignature
from byoda.util.message_signature import SignatureType

TEST_DIR: str = '/tmp/byoda-tests/message-signature'
NETWORK: str = 'test.net'
SCHEMA_PATH: str = 'tests/collateral/dummy-unsigned-service-schema.json'
SCHEMA_FILE: str = 'schema.json'


class TestMessageSignature(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
        self.network: Network = await Network.create(
            NETWORK, TEST_DIR, 'byoda'
        )
        self.network.roles = [ServerRole.Pod]
        self.original_server: object = getattr(config, 'server', None)
        backend: object = self.network.paths.storage_driver
        config.server = SimpleNamespace(
            network=self.network,
            paths=self.network.paths,
            document_store=SimpleNamespace(backend=backend),
            local_storage=backend,
            data_store=None,
            cache_store=None,
        )
        config.validated_certs.clear()
        shutil.copy(SCHEMA_PATH, os.path.join(TEST_DIR, SCHEMA_FILE))
        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract(SCHEMA_FILE)
        await self.service.create_secrets(
            self.network.services_ca, local=True
        )

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.validated_certs.clear()

    def _schema(self) -> Schema:
        with open(SCHEMA_PATH, 'rb') as file_desc:
            data: dict = orjson.loads(file_desc.read())
        schema: Schema = Schema(data, verify_signatures=False)
        schema.service_data_secret = self.service.data_secret
        schema.network_data_secret = self.network.data_secret
        return schema

    def _signed_schema(self) -> Schema:
        schema: Schema = self._schema()
        schema.create_signature(
            self.service.data_secret, SignatureType.SERVICE
        )
        schema.create_signature(
            self.network.data_secret, SignatureType.NETWORK
        )
        return schema

    def test_contract_round_trip(self) -> None:
        schema: Schema = self._signed_schema()

        schema.verify_signature(
            self.service.data_secret, SignatureType.SERVICE
        )
        schema.verify_signature(
            self.network.data_secret, SignatureType.NETWORK
        )

    def test_contract_dict_keys(self) -> None:
        schema: Schema = self._schema()
        schema.create_signature(
            self.service.data_secret, SignatureType.SERVICE
        )
        data: dict = schema.json_schema['signatures']['service']

        expected_keys: set[str] = {
            'certificate', 'format_version', 'hash_algorithm',
            'pq_algorithm', 'pq_signature', 'signature', 'timestamp'
        }
        self.assertEqual(set(data), expected_keys)
        self.assertEqual(data['format_version'], 3)
        self.assertEqual(data['hash_algorithm'], 'SHA256')
        self.assertEqual(data['pq_algorithm'], 'ML-DSA-65')
        self.assertEqual(
            data['certificate'], self.service.data_secret.common_name
        )
        ecdsa: bytes = base64.b64decode(data['signature'])
        mldsa: bytes = base64.b64decode(data['pq_signature'])
        self.assertGreater(len(ecdsa), 0)
        self.assertEqual(len(mldsa), 3309)

        message_signature = ServiceSignature.from_dict(
            data, data_secret=self.service.data_secret
        )
        self.assertEqual(message_signature.format_version, 3)
        self.assertEqual(message_signature.pq_algorithm, 'ML-DSA-65')
        self.assertEqual(message_signature.pq_signature,
                         data['pq_signature'])

    def test_contract_missing_pq_signature(self) -> None:
        schema: Schema = self._signed_schema()
        data: dict = deepcopy(schema.json_schema)
        del data['signatures']['service']['pq_signature']

        with self.assertRaises(ValueError):
            ServiceSignature.from_dict(
                data['signatures']['service'],
                data_secret=self.service.data_secret,
            )

        broken: Schema = Schema(data, verify_signatures=False)
        broken.service_data_secret = self.service.data_secret
        broken.network_data_secret = self.network.data_secret
        with self.assertRaises(ValueError):
            broken.verify_signature(
                self.service.data_secret, SignatureType.SERVICE
            )

    def test_contract_format_version_1(self) -> None:
        schema: Schema = self._signed_schema()
        data: dict = deepcopy(schema.json_schema)
        data['signatures']['service']['format_version'] = 1

        with self.assertRaises(ValueError):
            ServiceSignature.from_dict(
                data['signatures']['service'],
                data_secret=self.service.data_secret,
            )

        broken: Schema = Schema(data, verify_signatures=False)
        broken.service_data_secret = self.service.data_secret
        broken.network_data_secret = self.network.data_secret
        with self.assertRaises(ValueError):
            broken.verify_signature(
                self.service.data_secret, SignatureType.SERVICE
            )

    def test_unvalidated_secret_cannot_verify(self) -> None:
        message: str = 'contract message'
        signature: HybridSignature = self.service.data_secret.sign_message(
            message, SignaturePurpose.DATA_CONTRACT
        )

        self.service.data_secret.validated = False
        with self.assertRaises(UnvalidatedSecretError):
            self.service.data_secret.verify_message_signature(
                message, signature, SignaturePurpose.DATA_CONTRACT
            )

    def test_extra_keys_ignored(self) -> None:
        schema: Schema = self._signed_schema()
        cases: list[tuple[str, object, SignatureType]] = [
            ('service', self.service.data_secret, SignatureType.SERVICE),
            ('network', self.network.data_secret, SignatureType.NETWORK),
        ]
        for role, secret, signature_type in cases:
            with self.subTest(role=role):
                data: dict = deepcopy(schema.json_schema)
                data['signatures'][role]['unexpected'] = 'ignored'
                data['signatures'][role]['another'] = {'nested': True}

                from_dict_signature = (
                    ServiceSignature if role == 'service'
                    else NetworkSignature
                )
                parsed: MessageSignature = from_dict_signature.from_dict(
                    data['signatures'][role], data_secret=secret
                )
                self.assertTrue(parsed.pq_signature)

                loaded: Schema = Schema(data, verify_signatures=False)
                loaded.service_data_secret = self.service.data_secret
                loaded.network_data_secret = self.network.data_secret
                loaded.verify_signature(secret, signature_type)


if __name__ == '__main__':
    unittest.main()
