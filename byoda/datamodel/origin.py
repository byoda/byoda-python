"""Canonical text identities for authenticated origins and array keys."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING
from uuid import UUID

from byoda.datatypes import DataType, IdType

if TYPE_CHECKING:
    from byoda.datamodel.dataclass import SchemaDataArray
    from byoda.requestauth.requestauth import RequestAuth


TARGET_TYPE_TO_ID_TYPE: dict[str, IdType] = {
    'member': IdType.MEMBER,
    'service': IdType.SERVICE,
    'app': IdType.APP,
}

_DECIMAL_ID = re.compile(r'[0-9]+', re.ASCII)
_DOMAIN_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_DOMAIN_NAME = re.compile(
    rf'{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*\.?', re.ASCII | re.IGNORECASE
)


def _parse_uuid(value: UUID | int | str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        return UUID(value)
    raise ValueError(f'Invalid UUID: {value!r}')


def _canonical_service_id(value: UUID | int | str) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return str(int(value))
    if isinstance(value, str) and _DECIMAL_ID.fullmatch(value):
        return str(int(value, 10))
    raise ValueError(f'Invalid service ID: {value!r}')


def canonical_id(value: UUID | int | str) -> str:
    """Return canonical text for a UUID or a numeric service ID."""
    if not isinstance(value, int):
        try:
            return str(_parse_uuid(value))
        except ValueError:
            pass
    return _canonical_service_id(value)


def canonical_target_id(target_type: str, value: str | UUID | int) -> str:
    """Return canonical text for an ID of the specified target type."""
    if target_type == 'network':
        if (isinstance(value, str) and len(value.rstrip('.')) <= 253
                and _DOMAIN_NAME.fullmatch(value)):
            return value.rstrip('.').lower()
        raise ValueError(f'Invalid network domain: {value!r}')

    id_type = (TARGET_TYPE_TO_ID_TYPE.get(target_type)
               if isinstance(target_type, str) else None)
    if id_type is None:
        raise ValueError(f'Unknown target type: {target_type!r}')
    return _canonical_origin_id(id_type, value)


def _canonical_origin_id(id_type: IdType, value: UUID | int | str) -> str:
    if id_type == IdType.SERVICE:
        return _canonical_service_id(value)
    return str(_parse_uuid(value))


@dataclass(frozen=True)
class Origin:
    id_type: IdType
    id: str

    @classmethod
    def from_auth(cls, auth: RequestAuth) -> Origin:
        return cls(auth.id_type, _canonical_origin_id(auth.id_type, auth.id))

    @classmethod
    def from_columns(cls, id_type: str, id: str) -> Origin:
        origin_type = IdType(id_type)
        return cls(origin_type, _canonical_origin_id(origin_type, id))


def canonicalise_key_values(data_class: SchemaDataArray, data: dict) -> dict:
    """Copy the input and canonicalise target IDs and UUID key fields."""
    result = data.copy()
    fields = data_class.referenced_class.fields
    if not fields:
        return result

    has_target = 'target_type' in fields and 'target_id' in data
    if has_target:
        result['target_id'] = canonical_target_id(
            data.get('target_type'), data['target_id']
        )

    for name in data_class.key_fields:
        if name == 'target_id' and has_target:
            continue
        if name in data and fields[name].type == DataType.UUID:
            result[name] = canonical_id(_parse_uuid(data[name]))
    return result
