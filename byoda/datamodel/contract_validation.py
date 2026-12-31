'''
Validation of the names and access controls in service contracts.

Pods generate and execute Python code, filenames and SQL statements based on
the names in the service contract. A contract comes from a third party, so any
name that is not a plain identifier must be rejected before the contract is
used.

Mistakes in access controls must be rejected too. If we would ignore an unknown
or misplaced key then data could be available to more people than intended.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import re

from keyword import iskeyword

from byoda.datatypes import DataOperationType
from byoda.datatypes import MARKER_ACCESS_CONTROL
from byoda.datatypes import MARKER_OBSOLETE
from byoda.datatypes import MARKER_ORIGIN_KEY
from byoda.datatypes import MARKER_PROPERTIES
from byoda.datatypes import RightsEntityType

from byoda.limits import MAX_FIELD_NAME_LENGTH

# The names can not start with an underscore, so dunder names are not possible
NAME_PATTERN: re.Pattern[str] = re.compile(r'[a-z][a-z0-9_]*', re.ASCII)

# Limits the recursion for a contract with deeply nested data
MAX_NESTING: int = 16

# Prefixes for the keys that byoda adds to JSON Schema. The '#' was used in old
# versions of contracts
MARKER_PREFIXES: tuple[str, ...] = ('x-byoda', '#')
MARKERS: set[str] = {
    MARKER_ACCESS_CONTROL, MARKER_OBSOLETE, MARKER_ORIGIN_KEY,
    MARKER_PROPERTIES
}

ENTITIES: set[str] = {entity.value for entity in RightsEntityType}
OPERATIONS: set[str] = {operation.value for operation in DataOperationType}

# These only have a meaning for access by the network
NETWORK_KEYS: set[str] = {'distance', 'relation'}
FLAG_KEYS: set[str] = {'source_signature_required', 'anonimized_responses'}
SEARCH_KEYS: set[str] = {'match', 'casesensitive'}


def validate_name(name: object, location: str) -> None:
    '''
    Checks that the name of a class or field is safe to use in generated code

    :param name: the name to check
    :param location: where in the contract the name is used
    :raises: ValueError
    '''

    # fullmatch() because '$' also matches before a trailing newline
    if (not isinstance(name, str) or len(name) > MAX_FIELD_NAME_LENGTH
            or not NAME_PATTERN.fullmatch(name) or iskeyword(name)):
        raise ValueError(
            f'Invalid name {str(name)[:MAX_FIELD_NAME_LENGTH]!r} in '
            f'{location} of the service contract: names must be at most '
            f'{MAX_FIELD_NAME_LENGTH} characters, start with a lower case '
            'letter, only have lower case letters, digits and underscores, '
            'and can not be a Python keyword'
        )


def validate_contract(contract: dict[str, object]) -> None:
    '''
    Checks the access controls and all values of the service contract that end
    up in generated code

    :param contract: the service contract
    :raises: ValueError
    '''

    for key in ('service_id', 'version'):
        value: object = contract.get(key)
        # Python considers a bool to be an int
        if type(value) is not int or value < 0:
            raise ValueError(
                f'{key} of the service contract must be a positive integer'
            )

    jsonschema: object = contract.get('jsonschema')
    if not isinstance(jsonschema, dict):
        raise ValueError('The jsonschema of the contract must be an object')

    _validate_item(jsonschema, 'jsonschema', 0)
    _validate_properties(jsonschema.get('$defs', {}), '$defs', 0)


def _validate_properties(properties: object, location: str, depth: int
                         ) -> None:
    if not isinstance(properties, dict):
        raise ValueError(
            f'{location} of the service contract must be an object'
        )

    for name, item in properties.items():
        validate_name(name, location)
        _validate_item(item, f'{location}.{name}', depth + 1)


def _validate_item(item: object, location: str, depth: int) -> None:
    if not isinstance(item, dict):
        raise ValueError(
            f'{location} of the service contract must be an object'
        )

    if depth > MAX_NESTING:
        raise ValueError('The service contract has too many levels of nesting')

    for key in item:
        if (isinstance(key, str) and key.startswith(MARKER_PREFIXES)
                and key not in MARKERS):
            raise ValueError(f'Unknown key {key!r} for {location}')

    if MARKER_ACCESS_CONTROL in item:
        _validate_access_controls(item[MARKER_ACCESS_CONTROL], location)

    if MARKER_ORIGIN_KEY in item and (
        type(item[MARKER_ORIGIN_KEY]) is not bool
        or item.get('type') != 'array'
    ):
        raise ValueError(
            f'{MARKER_ORIGIN_KEY} for {location} must be a boolean and is only '
            'supported for arrays'
        )

    if 'enum' in item:
        values: object = item['enum']
        if (not isinstance(values, list) or not values
                or any(type(value) not in (str, int) for value in values)):
            raise ValueError(
                f'"enum" for {location} must be a list of strings or integers'
            )

    if 'properties' in item:
        _validate_properties(item['properties'], location, depth)

    required: object = item.get('required', [])
    if not isinstance(required, list):
        raise ValueError(f'"required" for {location} must be a list')

    for name in required:
        validate_name(name, f'{location}.required')

    if '$ref' in item:
        reference: object = item['$ref']
        if not isinstance(reference, str):
            raise ValueError(f'"$ref" for {location} must be a string')

        # Only the last part is used, as name of the referenced class
        validate_name(reference.split('/')[-1], f'{location}.$ref')

    if 'items' in item:
        _validate_item(item['items'], f'{location}.items', depth + 1)


def _validate_access_controls(controls: object, location: str) -> None:
    location = f'the access controls of {location}'
    if not isinstance(controls, dict):
        raise ValueError(f'{location} must be an object')

    _check_keys(controls, ENTITIES, location)

    for entity, rights in controls.items():
        entity_location: str = f'{location} for {entity}'
        if not isinstance(rights, dict):
            raise ValueError(f'{entity_location} must be an object')

        network_keys: set[str] = set()
        if entity == RightsEntityType.NETWORK.value:
            network_keys = NETWORK_KEYS

        _check_keys(rights, {'permissions'} | network_keys, entity_location)
        _check_network_specifiers(rights, entity_location)

        permissions: object = rights.get('permissions')
        if not isinstance(permissions, list) or not permissions:
            raise ValueError(
                f'{entity_location} must have a list of permissions'
            )

        for permission in permissions:
            _validate_permission(permission, network_keys, entity_location)


def _validate_permission(permission: object, network_keys: set[str],
                         location: str) -> None:
    operation: object = permission
    if isinstance(permission, dict):
        operation = permission.get('permission')

    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise ValueError(f'Unknown permission {operation!r} in {location}')

    if not isinstance(permission, dict):
        return

    location = f'{location}, permission {operation}'
    allowed: set[str] = {'permission'}
    if operation == DataOperationType.SEARCH.value:
        allowed |= SEARCH_KEYS
    else:
        allowed |= FLAG_KEYS | network_keys

    _check_keys(permission, allowed, location)
    _check_network_specifiers(permission, location)

    for key in FLAG_KEYS | {'casesensitive'}:
        if key in permission and not isinstance(permission[key], bool):
            raise ValueError(f'{key} in {location} must be a boolean')

    if not isinstance(permission.get('match', ''), str):
        raise ValueError(f'match in {location} must be a string')


def _check_keys(data: dict[str, object], allowed: set[str], location: str
                ) -> None:
    unknown: list[str] = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise ValueError(
            f'Unknown or misplaced keys {unknown} in {location}, supported '
            f'are: {", ".join(sorted(allowed))}'
        )


def _check_network_specifiers(data: dict[str, object], location: str) -> None:
    if 'distance' in data:
        distance: object = data['distance']
        # Python considers a bool to be an int
        if type(distance) is not int or distance < 1:
            raise ValueError(
                f'distance in {location} must be an integer of at least 1'
            )

    if 'relation' in data:
        relations: object = data['relation']
        if isinstance(relations, str):
            relations = [relations]

        # An empty value would give access to members with any relation
        if (not isinstance(relations, list) or not relations or not all(
                isinstance(relation, str) and relation.strip()
                for relation in relations)):
            raise ValueError(
                f'relation in {location} must be a string or a list of strings'
            )
