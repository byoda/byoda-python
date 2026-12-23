'''
Catalogue queries executed against Manticore

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import base64
import binascii
import hashlib
import hmac
import json

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from .categories import CategoryDictionary
from .identity import ORIGIN_SCRAPE_EXCHANGE
from .manticore import ManticoreClient
from .manticore import _SELECT_COLUMNS
from .row import IndexRow
from .row import SourceTable
from .schema import DISTRIBUTED_TABLE
from .schema import TABLES
from .sql import list_sql
from .sql import quote_sql_string
from .sql import search_sql

LIST_MAX_FIRST: int = 100
ALTERNATIVE_SOURCES_LIMIT: int = 100


class ListSort(StrEnum):
    RECENT = 'recent'
    VIEWS = 'views'


_SORT_COLUMNS: dict[ListSort, str] = {
    ListSort.RECENT: 'published_ts',
    ListSort.VIEWS: 'view_count',
}


@dataclass
class ListSelector:
    sort: ListSort = ListSort.RECENT
    category: str | None = None
    publisher_channel_id: str | None = None
    member_id: UUID | None = None
    channel_id: UUID | None = None
    short: bool | None = None

    def validate(self) -> None:
        '''
        Reject selectors that cannot be combined into one query.
        '''

        has_scrape_channel: bool = bool(self.publisher_channel_id)
        has_pod_channel: bool = (
            self.member_id is not None or self.channel_id is not None
        )
        if has_scrape_channel and has_pod_channel:
            raise ValueError(
                'publisher_channel_id and pod channel selectors '
                'cannot be combined'
            )
        if (self.member_id is None) != (self.channel_id is None):
            raise ValueError(
                'member_id and channel_id must be given together'
            )


_TAG_LEN: int = hashlib.sha256().digest_size


class InvalidCursor(ValueError):
    pass


def encode_cursor(
    secret: bytes,
    sort: ListSort,
    value: int,
    table: SourceTable,
    sql_id: int,
) -> str:
    '''
    Encode a list cursor as urlsafe base64 JSON with an HMAC-SHA256 tag.
    '''

    payload: dict[str, Any] = {
        'sort': ListSort(sort).value,
        'value': int(value),
        'table': SourceTable(table).value,
        'sql_id': int(sql_id),
    }
    body: bytes = json.dumps(
        payload, separators=(',', ':'), sort_keys=True
    ).encode('utf-8')
    tag: bytes = hmac.new(secret, body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(body + tag).decode('ascii')


def decode_cursor(
    secret: bytes, cursor: str, sort: ListSort
) -> tuple[int, str, int]:
    '''
    Verify and decode a list cursor into list_sql's keyset tuple.
    '''

    if not isinstance(cursor, str):
        raise InvalidCursor('Invalid cursor')

    try:
        raw: bytes = base64.b64decode(
            cursor.encode('ascii'), altchars=b'-_', validate=True
        )
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise InvalidCursor('Invalid cursor encoding') from exc

    # The tag is a fixed-length binary digest at the end; it can contain
    # any byte, so the split is by length, not by a separator
    if len(raw) <= _TAG_LEN:
        raise InvalidCursor('Invalid cursor payload')
    body: bytes = raw[:-_TAG_LEN]
    tag: bytes = raw[-_TAG_LEN:]

    expected: bytes = hmac.new(secret, body, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise InvalidCursor('Invalid cursor signature')

    try:
        payload: Any = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidCursor('Invalid cursor payload') from exc
    if not isinstance(payload, dict):
        raise InvalidCursor('Invalid cursor payload')

    try:
        cursor_sort: str = str(payload['sort'])
        value: int = int(payload['value'])
        table: str = str(payload['table'])
        sql_id: int = int(payload['sql_id'])
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidCursor('Invalid cursor payload') from exc

    if cursor_sort != ListSort(sort).value:
        raise InvalidCursor('Cursor sort does not match')

    return value, table, sql_id


def _distributed_row(doc: dict[str, Any]) -> IndexRow:
    '''
    Build an IndexRow from a row of the distributed videos table.
    '''

    raw_table: Any = doc.get('source_table')
    if raw_table:
        table: SourceTable = SourceTable(str(raw_table))
    else:
        table = SourceTable.SCRAPE
    return IndexRow.from_document(table, doc)


async def due_pod_rows_query(
    mc: ManticoreClient, now_ms: int, limit: int
) -> list[IndexRow]:
    '''
    Return pod rows due for a refresh. Rows hidden by deduplication or
    marked unhealthy are included; only deleted rows are skipped.
    '''

    if limit <= 0:
        return []
    table_name: str = TABLES[SourceTable.POD]
    results = await mc.sql(
        f'SELECT {_SELECT_COLUMNS} FROM {table_name} '
        f'WHERE next_refresh_ts < {int(now_ms)} AND deleted = 0 '
        f'ORDER BY next_refresh_ts ASC '
        f'LIMIT {int(limit)} OPTION max_matches={int(limit)}'
    )
    rows: list[dict] = results[0].get('data', []) if results else []
    return [IndexRow.from_document(SourceTable.POD, doc) for doc in rows]


async def list_videos(
    mc: ManticoreClient,
    cats: CategoryDictionary,
    secret: bytes,
    sel: ListSelector,
    first: int,
    after: str | None,
) -> tuple[list[tuple[IndexRow, str]], bool]:
    '''
    Return one keyset page of listed rows with cursors, and has_next.
    '''

    sel.validate()
    if first < 1:
        raise ValueError('first must be at least 1')
    first = min(int(first), LIST_MAX_FIRST)

    sort: ListSort = ListSort(sel.sort)
    sort_col: str = _SORT_COLUMNS[sort]

    where: list[str] = []
    if sel.category is not None:
        cat_id: int | None = await cats.id_for(sel.category)
        if cat_id is None:
            return [], False
        where.append(f'ANY(category_ids) = {int(cat_id)}')

    if sel.short is not None:
        where.append(f'is_short = {1 if sel.short else 0}')

    if sel.publisher_channel_id:
        where.append(
            'publisher_channel_id = '
            f'{quote_sql_string(sel.publisher_channel_id)}'
        )

    if sel.member_id is not None:
        where.append(
            f'origin = {quote_sql_string(str(sel.member_id))} AND '
            f'channel_id = {quote_sql_string(str(sel.channel_id))}'
        )

    keyset: tuple[int, str, int] | None = None
    if after is not None:
        keyset = decode_cursor(secret, after, sort)

    results: list[dict[str, Any]] = await mc.sql(
        list_sql(where, sort_col, keyset, first)
    )
    raw_rows: list[dict[str, Any]] = (
        results[0].get('data', []) if results else []
    )
    has_next: bool = len(raw_rows) > first
    raw_rows = raw_rows[:first]

    rows: list[tuple[IndexRow, str]] = []
    for doc in raw_rows:
        row: IndexRow = _distributed_row(doc)
        if sort == ListSort.RECENT:
            value: int = row.published_ts
        else:
            value = row.view_count
        cursor: str = encode_cursor(
            secret, sort, int(value), SourceTable(row.source_table),
            row.sql_id,
        )
        rows.append((row, cursor))

    return rows, has_next


async def search_videos(
    mc: ManticoreClient, text: str, offset: int, num: int
) -> list[tuple[IndexRow, str]]:
    '''
    Run a full-text search and return the rows in SQL order with their
    absolute window position as cursor.
    '''

    query: str = search_sql(text, offset, num)
    results: list[dict[str, Any]] = await mc.sql(query)
    raw_rows: list[dict[str, Any]] = (
        results[0].get('data', []) if results else []
    )

    rows: list[tuple[IndexRow, str]] = []
    for index, doc in enumerate(raw_rows):
        row: IndexRow = _distributed_row(doc)
        rows.append((row, str(offset + index)))

    return rows


async def detail_row(
    mc: ManticoreClient, asset_id: UUID, member_id: UUID | None
) -> IndexRow | None:
    '''
    Look up one row by identity, excluding only deleted tombstones.
    '''

    origin: str = (
        str(member_id)
        if member_id is not None
        else str(ORIGIN_SCRAPE_EXCHANGE)
    )
    results: list[dict[str, Any]] = await mc.sql(
        f'SELECT {_SELECT_COLUMNS} FROM {DISTRIBUTED_TABLE} '
        f'WHERE asset_id = {quote_sql_string(str(asset_id))} '
        f'AND origin = {quote_sql_string(origin)} '
        'AND deleted = 0 AND lazy_deleted = 0 '
        'LIMIT 1 OPTION max_matches=1'
    )
    raw_rows: list[dict[str, Any]] = (
        results[0].get('data', []) if results else []
    )
    if not raw_rows:
        return None
    return _distributed_row(raw_rows[0])


async def alternative_sources(
    mc: ManticoreClient, video_id: str
) -> list[IndexRow]:
    '''
    Return healthy pod copies hidden by deduplication for a video id.
    '''

    table_name: str = TABLES[SourceTable.POD]
    results: list[dict[str, Any]] = await mc.sql(
        f'SELECT {_SELECT_COLUMNS} FROM {table_name} '
        f'WHERE publisher_asset_id = {quote_sql_string(video_id)} '
        'AND hidden_dedup = 1 AND unhealthy = 0 AND deleted = 0 '
        f'LIMIT {ALTERNATIVE_SOURCES_LIMIT} '
        f'OPTION max_matches={ALTERNATIVE_SOURCES_LIMIT}'
    )
    raw_rows: list[dict[str, Any]] = (
        results[0].get('data', []) if results else []
    )
    return [
        IndexRow.from_document(SourceTable.POD, doc)
        for doc in raw_rows
    ]
