"""Tests for compound primary keys and origin markers in service schemas."""

from copy import deepcopy
from pathlib import Path
import unittest

import orjson

from byoda.datamodel.schema import Schema


COLLATERAL = Path(__file__).resolve().parents[1] / 'collateral'
ORIGIN_KEY = 'x-byoda-origin-key'
ACCESS_CONTROL = 'x-byoda-accesscontrol'


def add_pk(contract: dict, *names: str) -> None:
    fields = contract['jsonschema']['$defs']['vote']['properties']
    for name in names:
        fields[name].setdefault('x-byoda-properties', []).append('primary_key')


def drop_marker(array: dict) -> None:
    del array[ORIGIN_KEY]


def set_marker(array: dict, enabled: bool) -> None:
    array[ORIGIN_KEY] = enabled


def add_field(contract: dict, name: str, field: dict) -> None:
    contract['jsonschema']['$defs']['vote']['properties'][name] = field


def data_classes(contract: dict) -> dict:
    return Schema(contract, verify_signatures=False).get_data_classes(
        with_pubsub=False
    )


class TestSchemaPrimaryKey(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = orjson.loads(
            (COLLATERAL / 'schema-keys-test.json').read_bytes()
        )

    def setUp(self) -> None:
        self.contract = deepcopy(self.fixture)
        self.defs = self.contract['jsonschema']['$defs']
        self.arrays = self.contract['jsonschema']['properties']

    def test_compound_key(self) -> None:
        add_pk(self.contract, 'target_id', 'relation')
        classes = data_classes(self.contract)
        self.assertEqual(classes['vote'].primary_keys, ['target_id', 'relation'])
        self.assertEqual(classes['vote'].primary_key_name, 'relation_target_id')
        self.assertEqual(classes['votes'].key_fields, ['target_id', 'relation'])

    def test_key_fields_required(self) -> None:
        add_pk(self.contract, 'target_id', 'relation')
        for required in (['voter'], ['voter', 'target_id'], []):
            with self.subTest(required=required):
                self.defs['vote']['required'] = required.copy()
                vote = data_classes(self.contract)['vote']
                for field in ('target_id', 'relation'):
                    self.assertIn(field, vote.required_fields)
                    self.assertTrue(vote.fields[field].required)
                self.assertEqual(vote.required_fields.count('target_id'), 1)
                if 'voter' in required:
                    self.assertIn('voter', vote.required_fields)
                self.assertEqual(self.defs['vote']['required'], required)

    def test_string_primary_key_allowed(self) -> None:
        add_pk(self.contract, 'target_id')
        vote = data_classes(self.contract)['vote']
        self.assertEqual(vote.primary_keys, ['target_id'])
        self.assertEqual(vote.primary_key_name, 'target_id')

    def test_float_primary_key_rejected(self) -> None:
        add_pk(self.contract, 'score')
        with self.assertRaisesRegex(ValueError, 'Primary key score'):
            data_classes(self.contract)

    def test_marker_required_for_external_writers(self) -> None:
        array = self.arrays['votes_received']
        drop_marker(array)
        for permission in ('append', {'permission': 'update'}, 'delete'):
            with self.subTest(permission=permission):
                array[ACCESS_CONTROL]['any_member']['permissions'] = [
                    'read', permission
                ]
                with self.assertRaisesRegex(ValueError, ORIGIN_KEY):
                    data_classes(self.contract)

    def test_marker_required_in_defs(self) -> None:
        drop_marker(self.defs['inbox'])
        with self.assertRaisesRegex(ValueError, ORIGIN_KEY):
            data_classes(self.contract)

    def test_marker_false_rejected_for_external_writers(self) -> None:
        set_marker(self.arrays['votes_received'], False)
        with self.assertRaisesRegex(ValueError, ORIGIN_KEY):
            data_classes(self.contract)

    def test_marker_optional_for_member_only(self) -> None:
        classes = data_classes(self.contract)
        self.assertIs(classes['votes'].origin_key, False)
        self.assertEqual(classes['votes'].key_fields, [])
        self.assertIsNone(classes['vote'].primary_key_name)
        set_marker(self.arrays['votes'], True)
        self.assertIs(data_classes(self.contract)['votes'].origin_key, True)

    def test_field_named_like_meta_column_rejected_on_marked_array(self) -> None:
        for name in ('id_type', 'id', 'cursor'):
            with self.subTest(name=name):
                contract = deepcopy(self.contract)
                add_field(contract, name, {'type': 'string'})
                with self.assertRaisesRegex(ValueError, name):
                    data_classes(contract)

    def test_shipped_schemas_load(self) -> None:
        for name in ('byotube.json', 'addressbook.json'):
            with self.subTest(name=name):
                contract = orjson.loads((COLLATERAL / name).read_bytes())
                data_classes(contract)
