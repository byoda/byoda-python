'''
Catalogue queries executed against Manticore

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from .manticore import ManticoreClient
from .manticore import _SELECT_COLUMNS
from .row import IndexRow
from .row import SourceTable
from .schema import TABLES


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
