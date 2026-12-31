'''
The generic PubSub classes from which tech-specific classes should
derive

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from __future__ import annotations

from typing import Self
from typing import TYPE_CHECKING
from uuid import UUID

import orjson

from byoda.datamodel.origin import Origin
from byoda.datatypes import IdType, PubSubMessageAction, PubSubMessageType

if TYPE_CHECKING:
    from byoda.datamodel.dataclass import SchemaDataArray
    from byoda.datamodel.datafilter import DataFilterSet
    from byoda.datamodel.schema import Schema
    from byoda.datamodel.table import RowChange


class PubSubMessage:
    """Base for messages sent over PubSub."""

    def to_bytes(self) -> bytes:
        return orjson.dumps(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        raise NotImplementedError

    @staticmethod
    def parse(message: bytes, schema: Schema) -> PubSubDataMessage:
        data = orjson.loads(message)
        if PubSubMessageType(data['type'].lower()) != PubSubMessageType.DATA:
            raise ValueError(f"Unknown message type: {data['type']}")
        action = PubSubMessageAction(data['action'].lower())
        return _DATA_MESSAGE_TYPES[action].parse(data, schema)


class PubSubDataMessage(PubSubMessage):
    type = PubSubMessageType.DATA
    action: PubSubMessageAction

    def __init__(self, data: dict[str, object],
                 data_class: SchemaDataArray) -> None:
        self.data_class = data_class
        self.class_name = data_class.name
        self.node: dict[str, object] = data['node']
        self.cursor: str | None = data.get('cursor')
        id_type = data.get('origin_id_type')
        origin_id = data.get('origin_id')
        self.origin: Origin | None = (
            Origin.from_columns(id_type, str(origin_id))
            if id_type is not None and origin_id is not None else None
        )
        self.origin_class_name: str | None = data.get('origin_class_name')
        self.key: dict | None = data.get('key')
        self.old_counters: dict | None = data.get('old_counters')

    @property
    def origin_id(self) -> str | None:
        return self.origin.id if self.origin is not None else None

    @property
    def origin_id_type(self) -> IdType | None:
        return self.origin.id_type if self.origin is not None else None

    @staticmethod
    def from_change(change: RowChange,
                    data_class: SchemaDataArray) -> PubSubDataMessage:
        """Build an event from the row and metadata used by the store."""
        if change.new is None:
            action = PubSubMessageAction.DELETE
            node, meta = change.old, change.old_meta
        else:
            action = (PubSubMessageAction.APPEND if change.created
                      else PubSubMessageAction.MUTATE)
            node, meta = change.new, change.new_meta

        old_counters = None
        if change.old is not None and data_class.referenced_class:
            old_counters = {
                name: change.old.get(name)
                for name, field in data_class.referenced_class.fields.items()
                if field.is_counter
            }
        return _DATA_MESSAGE_TYPES[action]({
            'node': node,
            'cursor': meta.cursor,
            'origin_id': meta.origin.id if meta.origin else None,
            'origin_id_type': meta.origin.id_type if meta.origin else None,
            'origin_class_name': meta.origin_class_name,
            'key': (
                {field: node[field] for field in data_class.key_fields}
                if data_class.key_fields else None
            ),
            'old_counters': old_counters,
        }, data_class)

    @classmethod
    def create(cls, data: dict[str, object], data_class: SchemaDataArray,
               origin_id: UUID | int | str | None = None,
               origin_id_type: IdType | None = None,
               origin_class_name: str | None = None,
               cursor: str | None = None) -> Self:
        return cls({
            'node': data,
            'cursor': cursor,
            'origin_id': origin_id,
            'origin_id_type': origin_id_type,
            'origin_class_name': origin_class_name,
        }, data_class)

    @classmethod
    def parse(cls, data: bytes | dict, schema: Schema) -> Self:
        if isinstance(data, bytes):
            data = orjson.loads(data)
        if not isinstance(data, dict):
            raise ValueError('PubSub message must be a JSON object')
        if PubSubMessageAction(data['action'].lower()) != cls.action:
            raise ValueError(
                f"Invalid action: {data['action']} for {cls.__name__}"
            )

        data_class = schema.data_classes[data['class_name']]
        message = cls(data, data_class)
        if data_class.referenced_class:
            message.node = data_class.referenced_class.normalize(message.node)
        return message

    def to_dict(self) -> dict[str, object]:
        return {
            'type': self.type.value,
            'action': self.action.value,
            'class_name': self.class_name,
            'node': self.node,
            'cursor': self.cursor,
            'origin_id': self.origin_id,
            'origin_id_type': self.origin_id_type,
            'origin_class_name': self.origin_class_name,
            'key': self.key,
            'old_counters': self.old_counters,
        }


class PubSubDataAppendMessage(PubSubDataMessage):
    action = PubSubMessageAction.APPEND


class PubSubDataMutateMessage(PubSubDataMessage):
    action = PubSubMessageAction.MUTATE

    @classmethod
    def create(cls, data: dict[str, object], data_class: SchemaDataArray,
               data_filter_set: DataFilterSet | None = None,
               origin_id: UUID | int | str | None = None,
               origin_id_type: IdType | None = None,
               origin_class_name: str | None = None,
               cursor: str | None = None) -> Self:
        return super().create(
            data, data_class, origin_id, origin_id_type,
            origin_class_name, cursor,
        )


class PubSubDataDeleteMessage(PubSubDataMessage):
    action = PubSubMessageAction.DELETE


_DATA_MESSAGE_TYPES = {
    cls.action: cls for cls in (
        PubSubDataAppendMessage, PubSubDataMutateMessage,
        PubSubDataDeleteMessage,
    )
}
