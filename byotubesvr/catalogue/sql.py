'''
Pure SQL builders for BYO.Tube catalogue lists and search

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from .schema import DISTRIBUTED_TABLE
from .schema import LISTABLE_SQL

SEARCH_MAX_MATCHES: int = 1000

_QUERY_OPERATORS: str = '\\()|-!@~"&/^$=<>[]*?\''

_SELECT_COLUMNS: str = '*'


def quote_sql_string(value: str) -> str:
    '''
    Quote a string for use as a Manticore SQL literal.

    Backslashes and single quotes are escaped so the value cannot close
    the string.
    '''

    escaped: str = value.replace('\\', '\\\\').replace("'", "\\'")
    return f"'{escaped}'"


# Kept as an alias for callers that used the private helper name before
_quote_sql_string = quote_sql_string


def escape_query(text: str) -> str:
    '''
    Escape every Manticore full-text operator character so that search
    text is matched literally.
    '''

    escaped: list[str] = []
    for char in text:
        if char in _QUERY_OPERATORS:
            escaped.append('\\')
        escaped.append(char)
    return ''.join(escaped)


def list_sql(
    where: list[str],
    sort_col: str,
    keyset: tuple[int, str, int] | None,
    first: int,
) -> str:
    '''
    Build a list query over the distributed table.

    The keyset tuple is (sort value, source table, signed document id)
    and is bound verbatim.
    '''

    limit: int = first + 1
    clauses: list[str] = [LISTABLE_SQL]
    clauses.extend(clause for clause in where if clause)

    if keyset is not None:
        value, table, sql_id = keyset
        quoted_table: str = quote_sql_string(table)
        clauses.append(
            f'({sort_col} < {value} OR ({sort_col} = {value} AND '
            f'(source_table < {quoted_table} OR '
            f'(source_table = {quoted_table} AND id < {sql_id}))))'
        )

    where_sql: str = ' AND '.join(clauses)
    return (
        f'SELECT {_SELECT_COLUMNS} FROM {DISTRIBUTED_TABLE} '
        f'WHERE {where_sql} '
        f'ORDER BY {sort_col} DESC, source_table DESC, id DESC '
        f'LIMIT {limit} OPTION max_matches={limit}'
    )


def search_sql(
    text: str,
    offset: int,
    num: int,
    prefix_last: bool = True,
) -> str:
    '''
    Build a full-text search query over the distributed table.

    The result window is capped at SEARCH_MAX_MATCHES rows. With
    prefix_last, a trailing wildcard is appended to the last term when
    it has at least min_prefix_len (2) characters.
    '''

    if offset < 0 or num < 0:
        raise ValueError('offset and num must not be negative')
    if offset + num > SEARCH_MAX_MATCHES:
        raise ValueError(
            f'Search window {offset} + {num} exceeds '
            f'{SEARCH_MAX_MATCHES}'
        )
    if not text or not text.strip():
        raise ValueError('Search text must not be empty')

    stripped: str = text.rstrip()
    split_at: int = 0
    for index, char in enumerate(stripped):
        if char.isspace():
            split_at = index + 1
    prefix: str = stripped[:split_at]
    last_term: str = stripped[split_at:]
    escaped: str = escape_query(prefix) + escape_query(last_term)
    if prefix_last and len(last_term) >= 2:
        escaped += '*'

    match: str = quote_sql_string(escaped)
    return (
        f'SELECT {_SELECT_COLUMNS} FROM {DISTRIBUTED_TABLE} '
        f"WHERE MATCH({match}) AND {LISTABLE_SQL} "
        f'ORDER BY weight() DESC, published_ts DESC '
        f'LIMIT {offset}, {num} OPTION max_matches={SEARCH_MAX_MATCHES}'
    )
