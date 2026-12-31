#!/usr/bin/env python3

'''
Test cases for the validation of names in service contracts, which prevents
a service contract from running code on the pods of its members

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import ast
import unittest

from copy import deepcopy
from types import SimpleNamespace
from typing import Callable
from unittest.mock import AsyncMock
from unittest.mock import patch

import orjson

from byoda import config
from byoda.datamodel.contract_validation import validate_contract
from byoda.datamodel.schema import Schema
from byoda.datatypes import ReviewStatusType
from byoda.models import SchemaModel
from dirserver.routers.service import patch_service

CONTRACTS: list[str] = [
    'tests/collateral/byotube.json',
    'tests/collateral/addressbook.json',
    'tests/collateral/dummy-unsigned-service-schema.json',
]

INJECTION: str = 'x: int = print("injected")\n    y'

BAD_NAMES: list[object] = [
    INJECTION, 'name\n', 'a b', 'a;b', 'a-b', 'a.b', '../a', 'a/b', '', '_a',
    '__class__', 'class', 'import', '1a', 'Name', 'naïve', 'a' * 65,
]


def _load(filepath: str = CONTRACTS[0]) -> dict[str, object]:
    with open(filepath, 'rb') as file_desc:
        return orjson.loads(file_desc.read())


def _rename(data: dict[str, object], name: object) -> None:
    data[name] = data.pop(next(iter(data)))


def _data_class(contract: dict[str, object], name: str) -> dict:
    return contract['jsonschema']['$defs'][name]


class TestContractValidation(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.test_case: object = config.test_case
        config.test_case = 'TEST_CLIENT'

    def tearDown(self) -> None:
        config.test_case = self.test_case

    def test_existing_contracts(self) -> None:
        for filepath in CONTRACTS:
            with self.subTest(filepath):
                validate_contract(_load(filepath))

                schema = Schema(_load(filepath), verify_signatures=False)
                self.assertTrue(schema.get_data_classes(with_pubsub=False))

    def test_bad_names(self) -> None:
        places: dict[str, Callable[[dict, object], None]] = {
            'class': lambda contract, name: _rename(
                contract['jsonschema']['properties'], name
            ),
            'defined class': lambda contract, name: _rename(
                contract['jsonschema']['$defs'], name
            ),
            'field': lambda contract, name: _rename(
                _data_class(contract, 'network_link')['properties'], name
            ),
            'required': lambda contract, name: _data_class(
                contract, 'network_link'
            )['required'].append(name),
            'class reference': lambda contract, name: contract['jsonschema'][
                'properties'
            ]['network_links'].update(
                {'items': {'$ref': f'/schemas/{name}'}}
            ),
            'external reference in field': lambda contract, name: _data_class(
                contract, 'network_link'
            )['properties'].update({'links': {
                'type': 'array',
                'items': {'$ref': f'https://example.com/{name}'}
            }}),
        }
        for place, change in places.items():
            for name in BAD_NAMES:
                if 'reference' in place and name in ('../a', 'a/b'):
                    # Only the part after the last '/' is used
                    continue
                with self.subTest(place=place, name=name):
                    contract: dict[str, object] = _load()
                    change(contract, name)
                    with self.assertRaises(ValueError):
                        Schema(contract, verify_signatures=False)

    def test_name_of_wrong_type(self) -> None:
        for name in (None, 1, ['a']):
            contract: dict[str, object] = _load()
            _data_class(contract, 'network_link')['required'].append(name)
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_contract(contract)

    def test_access_controls(self) -> None:
        network: dict[str, object] = {'permissions': ['read']}
        valid: list[object] = [
            {'network': network | {'distance': 2, 'relation': 'friend'}},
            {'network': network | {'relation': ['friend', 'family']}},
            {'network': {'permissions': [
                {'permission': 'read', 'distance': 2, 'relation': 'friend'}
            ]}},
            {'service': {'permissions': [
                'read', {'permission': 'search', 'match': 'exact',
                         'casesensitive': True}
            ]}},
        ]
        invalid: dict[str, object] = {
            'not an object': [{'member': ['read']}],
            'empty string': '',
            'unknown entity': {'networks': network},
            'misplaced distance': {'network': network, 'distance': 1},
            'old format': {'member': ['read']},
            'no permissions': {'member': {}},
            'empty permissions': {'member': {'permissions': []}},
            'permissions not a list': {'member': {'permissions': 'read'}},
            'typo in key': {'network': network | {'relations': 'friend'}},
            'typo in distance': {'network': network | {'distence': 1}},
            'relation not for network': {
                'any_member': network | {'relation': 'friend'}
            },
            'distance of permission not for network': {'any_member': {
                'permissions': [{'permission': 'read', 'distance': 1}]
            }},
            'unknown permission': {'member': {'permissions': ['reed']}},
            'missing permission': {'network': {
                'permissions': [{'distance': 1}]
            }},
            'typo in permission key': {'network': {'permissions': [
                {'permission': 'read', 'relations': ['friend']}
            ]}},
            'unsupported cache': {'member': {'permissions': [
                {'permission': 'read', 'cache': '4h'}
            ]}},
            'flag is not a boolean': {'member': {'permissions': [
                {'permission': 'read', 'anonimized_responses': 'no'}
            ]}},
        }
        for distance in (0, -1, '1', 1.5, True, None):
            invalid[f'distance {distance!r}'] = {
                'network': network | {'distance': distance}
            }
        for relation in ('', ' ', [], ['friend', ''], [1], None, {}):
            invalid[f'relation {relation!r}'] = {
                'network': network | {'relation': relation}
            }

        def contracts(controls: object) -> list[dict[str, object]]:
            # For a class and for a field of a class
            result: list[dict[str, object]] = [_load(), _load()]
            properties: list[dict[str, object]] = [
                result[0]['jsonschema']['properties'],
                _data_class(result[1], 'network_link')['properties'],
            ]
            properties[0]['network_assets']['x-byoda-accesscontrol'] = controls
            properties[1]['relation']['x-byoda-accesscontrol'] = controls
            return result

        for controls in valid:
            for contract in contracts(controls):
                with self.subTest(controls=controls):
                    Schema(contract, verify_signatures=False)

        for name, controls in invalid.items():
            for contract in contracts(controls):
                with self.subTest(name), self.assertRaises(ValueError):
                    Schema(contract, verify_signatures=False)

    def test_unknown_marker(self) -> None:
        for key in (
            '#accesscontrol', 'x-byoda-access-control', 'x-byoda-accesscontrols'
        ):
            contract: dict[str, object] = _load()
            data_class: dict = contract['jsonschema']['properties'][
                'network_assets'
            ]
            data_class[key] = data_class.pop('x-byoda-accesscontrol')
            with self.subTest(key=key), self.assertRaises(ValueError):
                Schema(contract, verify_signatures=False)

    def test_ids(self) -> None:
        for key in ('service_id', 'version'):
            for value in (
                '1', '1\nprint("injected")', '../1', 1.5, True, -1, None
            ):
                contract: dict[str, object] = _load()
                contract[key] = value
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError):
                        Schema(contract, verify_signatures=False)

    def test_change_after_load(self) -> None:
        schema = Schema(_load(), verify_signatures=False)
        _rename(
            _data_class(schema.json_schema, 'network_link')['properties'],
            INJECTION
        )
        with self.assertRaises(ValueError):
            schema.get_data_classes(with_pubsub=False)

    def test_nesting(self) -> None:
        contract: dict[str, object] = _load()
        item: dict[str, object] = {'type': 'string'}
        for _ in range(2000):
            item = {'type': 'array', 'items': item}
        contract['jsonschema']['properties']['nested'] = item
        with self.assertRaises(ValueError):
            validate_contract(contract)

    def test_description_is_only_text(self) -> None:
        descriptions: list[str] = [
            '\\', '"', "'", '")\nprint("injected")\n#', '\\")', "it's <b> & c",
            '{{ 1 + 1 }}', '\u2028\r\n',
        ]
        for description in descriptions:
            contract: dict[str, object] = _load()
            _data_class(contract, 'network_link')['properties']['relation'][
                'description'] = description
            schema = Schema(contract, verify_signatures=False)
            schema.get_data_classes(with_pubsub=False)
            code: str = schema.data_classes[
                'network_link'
            ].get_pydantic_data_model(schema._get_jinja2_environment())

            with self.subTest(description=description):
                tree: ast.Module = ast.parse(code)
                self.assertEqual(
                    [item.name for item in tree.body], [
                        'network_link', 'network_link_update_input',
                        'network_link_upsert_input'
                    ]
                )
                found: list[object] = [
                    ast.literal_eval(keyword.value)
                    for model in tree.body for item in model.body
                    if isinstance(item, ast.AnnAssign)
                    and item.target.id == 'relation'
                    for keyword in item.value.keywords
                    if keyword.arg == 'description'
                ]
                # A field of the primary key can not be updated
                self.assertEqual(found, [description, description])

    def test_enum(self) -> None:
        def generate(values: object) -> str:
            contract: dict[str, object] = _load()
            _data_class(contract, 'asset_vote')['properties']['relation'][
                'enum'] = values
            schema = Schema(contract, verify_signatures=False)
            schema.get_data_classes(with_pubsub=False)
            return schema.data_classes['asset_vote'].get_pydantic_data_model(
                schema._get_jinja2_environment()
            )

        values: list[str] = [
            "'", '"', "'] = 1\nprint('injected')\n#", '\\', "it's <b>"
        ]
        tree: ast.Module = ast.parse(generate(values))
        self.assertEqual(len(tree.body), 3)
        field: ast.AnnAssign = next(
            item for item in tree.body[0].body if item.target.id == 'relation'
        )
        self.assertEqual(
            list(ast.literal_eval(field.annotation.slice)), values
        )

        for invalid in ([], 'like', [1.5], [None], [True], [['a']]):
            with self.subTest(invalid), self.assertRaises(ValueError):
                generate(invalid)

    def test_origin_key(self) -> None:
        for change in (
            lambda schema: schema['properties']['asset_votes_received'].update(
                {'x-byoda-origin-key': 'true'}
            ),
            lambda schema: schema['$defs']['asset_vote'].update(
                {'x-byoda-origin-key': True}
            ),
        ):
            contract: dict[str, object] = _load()
            change(contract['jsonschema'])
            with self.assertRaises(ValueError):
                validate_contract(contract)

    async def test_directory_does_not_sign(self) -> None:
        contract: dict[str, object] = _load()
        contract['signatures'] = {'service': {'signature': 'abc'}}
        bad_contract: dict[str, object] = deepcopy(contract)
        _rename(
            _data_class(bad_contract, 'network_link')['properties'], INJECTION
        )
        bad_access: dict[str, object] = deepcopy(contract)
        bad_access['jsonschema']['properties']['network_assets'][
            'x-byoda-accesscontrol'
        ]['network']['relations'] = 'subscriber'
        service_id: int = contract['service_id']
        auth = SimpleNamespace(
            authenticate=AsyncMock(), service_id=service_id
        )
        request = SimpleNamespace(client=SimpleNamespace(host='127.0.0.1'))
        # Reports an old version for contracts that pass the check of names
        service = SimpleNamespace(schema=SimpleNamespace(version=1000))
        server = SimpleNamespace(
            network=SimpleNamespace(services={service_id: service})
        )
        with patch.object(config, 'server', server, create=True):
            for data, error in (
                (bad_contract, 'Invalid name'),
                (bad_access, 'Unknown or misplaced keys'), (contract, 'is not higher')
            ):
                with self.subTest(error=error):
                    result: dict[str, object] = await patch_service(
                        request, SchemaModel(**data), service_id, auth
                    )
                    self.assertEqual(
                        result['status'], ReviewStatusType.REJECTED
                    )
                    self.assertEqual(len(result['errors']), 1)
                    self.assertIn(error, result['errors'][0])


if __name__ == '__main__':
    unittest.main()
