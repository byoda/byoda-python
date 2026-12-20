#!/usr/bin/env python3

'''
Test cases for claims with hybrid signature format version 3

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import json
import unittest

from uuid import UUID

import orjson

from byoda.datamodel.claim import Claim
from byoda.datamodel.claim import CLAIM_FORMAT_VERSION
from byoda.datatypes import IdType
from byoda.models.content_key import Claim as ClaimModel
from byoda.secrets.data_secret import DataSecret

NETWORK: str = 'test.net'
SERVICE_ID: int = 12345678
APP_ID: UUID = UUID('509aa2fe-f957-4786-8b05-05d783304123')
REQUESTER_ID: UUID = UUID('709aa2fe-f957-4786-8b05-05d783304123')
ASSET_ID: UUID = UUID('19a5e665-7637-4dc1-b734-cbe2e960b912')
OBJECT_FIELDS: list[str] = ['asset_id', 'asset_name']


def _asset_data() -> dict:
    return {
        'asset_id': ASSET_ID,
        'asset_name': 'test asset',
    }


def _secret() -> DataSecret:
    secret = DataSecret()
    secret.private_key = secret.generate_private_key()
    secret.common_name = (
        f'{APP_ID}.{IdType.APP_DATA.value}{SERVICE_ID}.{NETWORK}'
    )
    secret.create_selfsigned_cert(expire=10950)
    secret.validated = True
    return secret


def _claim() -> Claim:
    claim: Claim = Claim.build(
        ['claim A', 'claim B'], APP_ID, IdType.APP,
        'public_assets', 'asset_id', ASSET_ID,
        OBJECT_FIELDS, REQUESTER_ID, IdType.MEMBER,
        'https://signature', 'https://renewal', 'https://confirmation'
    )
    return claim


class TestClaimFormatVersion3(unittest.TestCase):
    def test_v3_bytes_are_canonical_json(self) -> None:
        claim: Claim = _claim()
        claim.signature_format_version = 3
        claim.signature = 'ecdsa-signature'
        claim.pq_signature = 'mldsa-signature'
        data: dict = _asset_data()

        expected: bytes = orjson.dumps(
            {
                'claim': {
                    field: getattr(claim, field)
                    for field in CLAIM_FORMAT_VERSION[3][
                        'additional_claim_fields'
                    ]
                },
                'object': {
                    field: data[field] for field in claim.object_fields
                },
            },
            option=orjson.OPT_SORT_KEYS,
        )
        actual: bytes = claim._get_bytes(data, 3)

        self.assertEqual(actual, expected)
        self.assertNotIn(b'"signature"', actual)
        self.assertNotIn(b'"pq_signature"', actual)
        parsed: dict = orjson.loads(actual)
        self.assertEqual(parsed['claim']['signature_format_version'], 3)
        self.assertEqual(parsed['object']['asset_name'], 'test asset')

    def test_v1_ambiguity_fixed(self) -> None:
        data: dict = _asset_data()

        first: Claim = _claim()
        first.signature_format_version = 3
        first.signature_url = 'ab'
        first.renewal_url = 'c'

        second: Claim = _claim()
        second.signature_format_version = 3
        second.signature_url = 'a'
        second.renewal_url = 'bc'

        first_bytes: bytes = first._get_bytes(data, 3)
        second_bytes: bytes = second._get_bytes(data, 3)

        self.assertNotEqual(first_bytes, second_bytes)

    def test_round_trip(self) -> None:
        secret: DataSecret = _secret()
        claim: Claim = _claim()
        data: dict = _asset_data()

        signature: str = claim.create_signature(data, secret)
        self.assertEqual(claim.signature_format_version, 3)
        self.assertEqual(signature, claim.signature)
        self.assertTrue(claim.pq_signature)
        self.assertIsNotNone(claim.pq_signature)
        self.assertGreater(len(claim.pq_signature), 0)

        claim_dict: dict = claim.as_dict()
        self.assertEqual(claim_dict['signature_format_version'], 3)
        self.assertIn('pq_signature', claim_dict)

        parsed: Claim = Claim.from_dict(claim_dict)
        self.assertTrue(parsed.verify_signature(data, secret))

        wire: dict = orjson.loads(orjson.dumps(claim_dict))
        model: ClaimModel = ClaimModel(**wire)
        from_model: Claim = Claim.from_model(model)
        self.assertEqual(from_model.pq_signature, claim.pq_signature)
        self.assertTrue(from_model.verify_signature(data, secret))

    def test_v1_claim_rejected(self) -> None:
        secret: DataSecret = _secret()
        claim: Claim = _claim()
        data: dict = _asset_data()
        claim.create_signature(data, secret)

        with self.assertRaises(ValueError):
            claim._get_bytes(data, 1)

        for version in (None, 1, 2):
            with self.subTest(signature_format_version=version):
                claim.signature_format_version = version
                with self.assertRaises(ValueError):
                    claim.verify_signature(data, secret)

    def test_missing_pq_signature_rejected(self) -> None:
        secret: DataSecret = _secret()
        claim: Claim = _claim()
        data: dict = _asset_data()
        claim.create_signature(data, secret)

        claim.pq_signature = None
        with self.assertRaises(ValueError):
            claim.verify_signature(data, secret)

        claim_dict: dict = claim.as_dict()
        parsed: Claim = Claim.from_dict(claim_dict)
        with self.assertRaises(ValueError):
            parsed.verify_signature(data, secret)

        wire: dict = orjson.loads(orjson.dumps(claim_dict))
        with self.assertRaises(ValueError):
            ClaimModel(**wire)

    def test_schemas_require_pq_signature(self) -> None:
        for path in (
            'tests/collateral/byotube.json',
            'tests/collateral/addressbook.json',
        ):
            with self.subTest(path=path):
                with open(path, encoding='utf-8') as file_desc:
                    schema: dict = json.load(file_desc)
                claim_schema: dict = schema['jsonschema']['$defs']['claim']
                self.assertIn('pq_signature', claim_schema['required'])
                pq_property: dict = claim_schema['properties'][
                    'pq_signature'
                ]
                self.assertEqual(pq_property['type'], 'string')


if __name__ == '__main__':
    unittest.main()
