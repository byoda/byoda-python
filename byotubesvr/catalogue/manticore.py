'''
Async Manticore Search HTTP JSON and SQL client for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import json
from typing import Any

import httpx

from .identity import to_signed
from .row import IndexRow
from .row import SourceTable
from .schema import TABLES
from .schema import create_statements

_ROW_COLUMNS: tuple[str, ...] = tuple(
    name for name in IndexRow.model_fields if name != 'doc_id'
)
_SELECT_COLUMNS: str = 'id, ' + ', '.join(_ROW_COLUMNS)

# Without LIMIT, Manticore SQL returns at most 20 rows
MAX_PUBLISHER_MATCHES: int = 1000

_UPDATABLE_FLAGS: frozenset[str] = frozenset({
    'deleted',
    'lazy_deleted',
    'hidden_dedup',
    'unhealthy',
    'last_verified_ts',
    'next_refresh_ts',
    'refresh_failures',
})


def _quote_sql_string(value: str) -> str:
    escaped: str = value.replace('\\', '\\\\').replace("'", "\\'")
    return f"'{escaped}'"


class ManticoreClient:
    '''
    Client for a Manticore Search instance.

    SQL reads go through POST /sql?mode=raw and writes go through the JSON
    bulk API, which accepts the full unsigned range of document ids.
    '''

    def __init__(self, url: str, client: httpx.AsyncClient) -> None:
        self._url: str = url.rstrip('/')
        self._client: httpx.AsyncClient = client

    @classmethod
    async def setup(cls, url: str) -> 'ManticoreClient':
        client: httpx.AsyncClient = httpx.AsyncClient(
            base_url=url.rstrip('/'),
            timeout=60.0,
        )
        return cls(url, client)

    async def ensure_tables(self) -> None:
        for statement in create_statements():
            await self.sql(statement)

    async def sql(self, query: str) -> list[dict[str, Any]]:
        response: httpx.Response = await self._client.post(
            '/sql',
            params={'mode': 'raw'},
            data={'query': query},
        )
        response.raise_for_status()
        results: list[dict[str, Any]] = response.json()
        for result in results:
            if result.get('error'):
                raise RuntimeError(
                    f'Manticore SQL error: {result["error"]}'
                )

        return results

    async def replace(
        self, table: SourceTable, rows: list[IndexRow]
    ) -> None:
        if not rows:
            return

        table_name: str = TABLES[SourceTable(table)]
        lines: list[str] = []
        for row in rows:
            document: dict[str, Any] = row.to_document()
            if not document.get('source_table'):
                document['source_table'] = table.value
            operation: dict[str, Any] = {
                'replace': {
                    'table': table_name,
                    'id': row.doc_id,
                    'doc': document,
                }
            }
            lines.append(json.dumps(operation, separators=(',', ':')))

        body: str = '\n'.join(lines) + '\n'
        response: httpx.Response = await self._client.post(
            '/bulk',
            content=body.encode(),
            headers={'Content-Type': 'application/x-ndjson'},
        )
        response.raise_for_status()
        if not response.content:
            return

        payload: Any = response.json()
        if isinstance(payload, dict):
            if payload.get('errors'):
                raise RuntimeError(f'Manticore bulk error: {payload}')
            items: list[Any] = payload.get('items', [])
        elif isinstance(payload, list):
            items = payload
        else:
            items = []

        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get('error'):
                raise RuntimeError(f'Manticore bulk error: {item}')

    async def update_flags(
        self, table: SourceTable, doc_id: int, **flags: Any
    ) -> None:
        if not flags:
            return

        assignments: list[str] = []
        for flag, value in flags.items():
            if flag not in _UPDATABLE_FLAGS:
                raise ValueError(f'Unknown flag: {flag}')
            assignments.append(f'{flag}={int(value)}')

        table_name: str = TABLES[SourceTable(table)]
        await self.sql(
            f'UPDATE {table_name} SET {", ".join(assignments)} '
            f'WHERE id={to_signed(doc_id)}'
        )

    async def get(
        self, table: SourceTable, doc_ids: list[int]
    ) -> dict[int, IndexRow]:
        if not doc_ids:
            return {}

        table_name: str = TABLES[SourceTable(table)]
        signed_ids: str = ', '.join(str(to_signed(i)) for i in doc_ids)
        results: list[dict[str, Any]] = await self.sql(
            f'SELECT {_SELECT_COLUMNS} FROM {table_name} '
            f'WHERE id IN ({signed_ids}) '
            f'LIMIT {len(doc_ids)} OPTION max_matches={len(doc_ids)}'
        )
        rows: list[dict[str, Any]] = results[0].get('data', [])
        result: dict[int, IndexRow] = {}
        for doc in rows:
            row: IndexRow = IndexRow.from_document(table, doc)
            result[row.doc_id] = row

        return result

    async def find_by_publisher_asset_id(
        self, table: SourceTable, video_id: str
    ) -> list[IndexRow]:
        if not video_id:
            return []

        table_name: str = TABLES[SourceTable(table)]
        results: list[dict[str, Any]] = await self.sql(
            f'SELECT {_SELECT_COLUMNS} FROM {table_name} '
            f'WHERE publisher_asset_id={_quote_sql_string(video_id)} '
            f'LIMIT {MAX_PUBLISHER_MATCHES} '
            f'OPTION max_matches={MAX_PUBLISHER_MATCHES}'
        )
        rows: list[dict[str, Any]] = results[0].get('data', [])
        return [IndexRow.from_document(table, doc) for doc in rows]

    async def close(self) -> None:
        await self._client.aclose()
