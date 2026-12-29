"""Selectors for array updates and deletes."""

from dataclasses import dataclass
from enum import StrEnum

from byoda.datamodel.dataclass import SchemaDataArray
from byoda.datamodel.datafilter import DataFilterSet
from byoda.datamodel.origin import Origin, canonicalise_key_values
from byoda.datatypes import AnyScalarType


class SelectorKind(StrEnum):
    FILTER = 'filter'
    KEY = 'key'


@dataclass(frozen=True)
class Selector:
    kind: SelectorKind
    filter: DataFilterSet | None = None
    key: dict[str, AnyScalarType] | None = None
    key_origin: Origin | None = None

    @classmethod
    def from_filter(cls, filter: DataFilterSet) -> 'Selector':
        return cls(SelectorKind.FILTER, filter=filter)

    @classmethod
    def from_key(cls, data_class: SchemaDataArray, key: dict,
                 caller_is_member: bool) -> 'Selector':
        fields = set(data_class.key_fields)
        if not fields:
            raise ValueError(f'{data_class.name} has no key fields')

        needs_origin = data_class.origin_key and caller_is_member
        expected = fields | {'id_type', 'id'} if needs_origin else fields
        if key.keys() != expected or any(key[name] is None for name in expected):
            components = ', '.join(sorted(expected))
            raise ValueError(f'Key must contain values for {components}')

        origin = (
            Origin.from_columns(key['id_type'], key['id'])
            if needs_origin else None
        )
        values = {name: key[name] for name in data_class.key_fields}
        return cls(
            SelectorKind.KEY,
            key=canonicalise_key_values(data_class, values),
            key_origin=origin,
        )
