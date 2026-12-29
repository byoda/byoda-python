"""Tests for canonical origin IDs and array key values."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from uuid import UUID

import orjson

from byoda.datamodel.origin import (
    Origin, TARGET_TYPE_TO_ID_TYPE, canonical_id, canonical_target_id,
    canonicalise_key_values,
)
from byoda.datamodel.schema import Schema
from byoda.datatypes import IdType


COLLATERAL = Path(__file__).resolve().parents[1] / 'collateral'
UPPER_UUID = '2EF57991-47AB-46C8-8B1E-C17B5206CE5E'


class TestOrigin(unittest.TestCase):
    def test_canonical_uuid(self) -> None:
        for value in (UPPER_UUID, UUID(UPPER_UUID)):
            with self.subTest(value=value):
                self.assertEqual(canonical_id(value), UPPER_UUID.lower())

    def test_canonical_service_id(self) -> None:
        for value in (16384, '16384', '016384'):
            with self.subTest(value=value):
                self.assertEqual(canonical_id(value), '16384')

    def test_target_ids(self) -> None:
        cases = (
            ('member', UPPER_UUID, UPPER_UUID.lower()),
            ('app', UUID(UPPER_UUID), UPPER_UUID.lower()),
            ('service', '016384', '16384'),
            ('network', 'BYODA.Example', 'byoda.example'),
            ('network', 'byoda.example.', 'byoda.example'),
        )
        for target_type, value, expected in cases:
            with self.subTest(target_type=target_type):
                self.assertEqual(
                    canonical_target_id(target_type, value), expected
                )

        for target_type, value in (
            ('unknown', UPPER_UUID), ('member', '16384'), ('app', 16384),
            ('service', UPPER_UUID), ('service', '1.5'),
            ('service', '-5'), ('service', '+16384'), ('service', -5),
            ('network', 'https://byoda.example'), ('network', 16384),
        ):
            with self.subTest(target_type=target_type, value=value):
                with self.assertRaises(ValueError):
                    canonical_target_id(target_type, value)

        self.assertEqual(TARGET_TYPE_TO_ID_TYPE, {
            'member': IdType.MEMBER,
            'service': IdType.SERVICE,
            'app': IdType.APP,
        })

    def test_from_auth_service(self) -> None:
        auth = SimpleNamespace(id=16384, id_type=IdType.SERVICE)
        origin = Origin.from_auth(auth)
        self.assertEqual(origin, Origin(IdType.SERVICE, '16384'))
        self.assertEqual(
            Origin.from_columns(IdType.SERVICE.value, '016384'), origin
        )
        self.assertEqual(
            Origin.from_columns(IdType.MEMBER.value, UPPER_UUID),
            Origin(IdType.MEMBER, UPPER_UUID.lower()),
        )

    def test_canonicalise_key_values(self) -> None:
        fixture = orjson.loads(
            (COLLATERAL / 'schema-keys-test.json').read_bytes()
        )
        contract = deepcopy(fixture)
        fields = contract['jsonschema']['$defs']['vote']['properties']
        fields['target_type'] = {'type': 'string'}
        fields['voter']['format'] = 'uuid'
        for name in ('voter', 'target_type', 'target_id'):
            fields[name]['x-byoda-properties'] = ['primary_key']
        votes = Schema(contract, verify_signatures=False).get_data_classes(
            with_pubsub=False
        )['votes']

        data = {
            'voter': UUID(UPPER_UUID), 'target_type': 'network',
            'target_id': 'BYODA.Example', 'relation': 'like', 'score': 0.5,
        }
        normalized = canonicalise_key_values(votes, data)
        self.assertEqual(normalized, dict(
            data, voter=UPPER_UUID.lower(), target_id='byoda.example'
        ))
        self.assertEqual(normalized, canonicalise_key_values(
            votes, dict(data, voter=UPPER_UUID, target_id='byoda.example')
        ))
        self.assertIsNot(normalized, data)
        self.assertIsInstance(data['voter'], UUID)
        self.assertEqual(data['target_id'], 'BYODA.Example')
