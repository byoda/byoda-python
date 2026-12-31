'''
Index row model for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from enum import StrEnum
from typing import Any

from pydantic import BaseModel
from pydantic import Field

from .identity import to_signed
from .identity import to_unsigned

MULTI64_FIELDS: frozenset[str] = frozenset({'category_ids'})
BOOL_FIELDS: frozenset[str] = frozenset({
    'is_short',
    'deleted',
    'lazy_deleted',
    'hidden_dedup',
    'unhealthy',
})
_INT_FIELDS: frozenset[str] = frozenset({
    'published_ts',
    'ingested_ts',
    'version_ts',
    'view_count',
    'like_count',
    'is_family_safe',
    'age_restricted',
    'last_verified_ts',
    'next_refresh_ts',
    'refresh_failures',
})
_FLOAT_FIELDS: frozenset[str] = frozenset({'duration'})
_STRING_FIELDS: frozenset[str] = frozenset({
    'title',
    'channel_name',
    'source_table',
    'source_key',
    'asset_id',
    'origin',
    'publisher_asset_id',
    'channel_id',
    'publisher_channel_id',
    'channel_handle',
    'locale',
    'thumbnail_url',
    'channel_thumbnail_url',
    'embed_url',
    'watch_url',
    'asset_url',
    'ingest_status',
})


class SourceTable(StrEnum):
    SCRAPE = 'scrape'
    POD = 'pod'


class IndexRow(BaseModel):
    doc_id: int
    title: str = ''
    channel_name: str = ''
    source_table: str = ''
    source_key: str = ''
    asset_id: str = ''
    origin: str = ''
    publisher_asset_id: str = ''
    channel_id: str = ''
    publisher_channel_id: str = ''
    channel_handle: str = ''
    published_ts: int = 0
    ingested_ts: int = 0
    version_ts: int = 0
    view_count: int = 0
    like_count: int = 0
    duration: float = 0.0
    is_short: bool = False
    category_ids: list[int] = Field(default_factory=list)
    locale: str = ''
    is_family_safe: int = -1
    age_restricted: int = -1
    thumbnail_url: str = ''
    channel_thumbnail_url: str = ''
    embed_url: str = ''
    watch_url: str = ''
    asset_url: str = ''
    ingest_status: str = ''
    deleted: bool = False
    lazy_deleted: bool = False
    hidden_dedup: bool = False
    unhealthy: bool = False
    last_verified_ts: int = 0
    next_refresh_ts: int = 0
    refresh_failures: int = 0

    @property
    def sql_id(self) -> int:
        '''
        Return the document id in the signed form used by Manticore SQL.
        '''

        return to_signed(self.doc_id)

    def listable(self) -> bool:
        '''
        Return whether a list or search query may return this row.
        '''

        return not (
            self.deleted
            or self.lazy_deleted
            or self.hidden_dedup
            or self.unhealthy
        )

    def to_document(self) -> dict[str, Any]:
        '''
        Return the Manticore document fields for this row.
        '''

        document: dict[str, Any] = self.model_dump()
        document.pop('doc_id', None)
        for field in BOOL_FIELDS:
            document[field] = int(document[field])
        for field in MULTI64_FIELDS:
            document[field] = [int(value) for value in document[field]]

        return document

    @classmethod
    def from_document(
        cls, table: SourceTable, doc: dict[str, Any]
    ) -> 'IndexRow':
        '''
        Build an index row from a Manticore SQL result row.
        '''

        raw_id: Any = doc.get('id')
        if raw_id is None:
            raw_id = doc.get('doc_id')
        doc_id: int = to_unsigned(int(raw_id))

        values: dict[str, Any] = {'doc_id': doc_id}
        for field in _STRING_FIELDS:
            value: Any = doc.get(field)
            if field == 'source_table' and not value:
                value = table.value
            values[field] = '' if value is None else str(value)

        for field in _INT_FIELDS:
            value = doc.get(field)
            if value is None or value == '':
                values[field] = 0
            else:
                values[field] = int(value)

        for field in _FLOAT_FIELDS:
            value = doc.get(field)
            if value is None or value == '':
                values[field] = 0.0
            else:
                values[field] = float(value)

        for field in BOOL_FIELDS:
            value = doc.get(field)
            if value is None or value == '':
                values[field] = False
            else:
                values[field] = bool(int(value))

        for field in MULTI64_FIELDS:
            value = doc.get(field)
            if not value:
                values[field] = []
            elif isinstance(value, str):
                values[field] = [
                    int(part) for part in value.split(',') if part.strip()
                ]
            elif isinstance(value, (list, tuple)):
                values[field] = [int(part) for part in value]
            else:
                values[field] = [int(value)]

        return cls(**values)
