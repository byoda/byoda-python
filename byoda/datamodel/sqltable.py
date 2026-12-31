'''
Class for SQL tables generated based on data classes


:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import re

from hashlib import sha256
from uuid import UUID
from typing import Self
from typing import TypeVar
from datetime import UTC
from datetime import datetime
from logging import Logger
from logging import getLogger

import orjson

from byoda.datamodel.table import QueryResult, RowChange, Table
from byoda.datamodel.table import UpsertDenied, UpsertIncomplete
from byoda.datamodel.table import row_to_change_side

from byoda.datamodel.table import META_COLUMNS
from byoda.datamodel.table import META_CURSOR_COLUMN
from byoda.datamodel.table import META_ID_COLUMN
from byoda.datamodel.table import META_ID_TYPE_COLUMN
from byoda.datamodel.table import CACHE_COLUMNS
from byoda.datamodel.table import CACHE_EXPIRE_COLUMN
from byoda.datamodel.table import CACHE_ORIGIN_CLASS_COLUMN

from byoda.datatypes import IdType, PagingMode
from byoda.datatypes import DataType
from byoda.datatypes import CounterFilter
from byoda.datatypes import DataOperationType

from byoda.datamodel.dataclass import SchemaDataItem
from byoda.datamodel.dataclass import SchemaDataScalar
from byoda.datamodel.dataclass import SchemaDataArray

from byoda.datamodel.datafilter import DataFilterSet
from byoda.datamodel.origin import Origin
from byoda.datamodel.origin import canonicalise_key_values
from byoda.datamodel.selector import Selector, SelectorKind

from byoda.exceptions import ByodaRuntimeError, ByodaValueError

from byoda.limits import MAX_REGEX_QUERY_TIME

_LOGGER: Logger = getLogger(__name__)

Sql = TypeVar('Sql')
SqlConnection = TypeVar('SqlConnection')

RX_SQL_SAFE_VALUE: re.Pattern[str] = re.compile(r'^[a-zA-Z0-9_]+$')


class SqlTable(Table):
    '''
    Models a SQL table based on a top-level item in the schema for a
    service
    '''

    __slots__: list[str] = [
        'class_name', 'sql_store', 'member_id', 'table_name', 'type',
        'referenced_class', 'columns', 'cache_only', 'expires_after',
        'log_extra'
    ]
    not_null_columns: frozenset[str] = frozenset()

    def __init__(self, data_class: SchemaDataItem, sql_store: Sql,
                 member_id: UUID) -> None:
        '''
        Constructor for a SQL table for a top-level item in the schema
        '''

        self.class_name: str = data_class.name

        # Should data in this table be periodically expired and purged?
        self.cache_only: bool = data_class.cache_only

        # Time (in seconds) after which data should be purged from the cache
        self.expires_after: int | None = data_class.expires_after

        self.sql_store: Sql = sql_store
        self.member_id: UUID = member_id
        sql_table_name: str = SqlTable.get_table_name(data_class.name)

        self.storage_table_name = self.sql_store.get_table_name(
            sql_table_name, data_class.service_id
        )

        self.type: DataType = data_class.type
        self.referenced_class: SchemaDataItem | None = \
            data_class.referenced_class

        self.columns: dict[SchemaDataItem] | None = None

        self.log_extra: dict[str, any] = {
            'class_name': self.class_name,
            'cache_only': self.cache_only,
            'table_name': sql_table_name,
            'storage_table_name': self.storage_table_name,
            'member_id': self.member_id,
            'type': self.type.value,
        }

        if self.referenced_class:
            self.log_extra['referenced_class'] = self.referenced_class.name

        if self.cache_only:
            self.log_extra['expires_after'] = self.expires_after

    @staticmethod
    async def setup(data_class: SchemaDataItem,
                    sql_store: Sql, member_id: UUID) -> Self:
        '''
        Factory for creating a SqlTable for a data_class
        '''

        if data_class.type == DataType.OBJECT:
            sql_table = ObjectSqlTable(data_class, sql_store, member_id)
        elif data_class.type == DataType.ARRAY:
            sql_table = ArraySqlTable(data_class, sql_store, member_id)
        else:
            raise ValueError(
                'Invalid top-level data class type for '
                f'{data_class.name}: {data_class.type}'
            )

        _LOGGER.info('Setting up SqlTable', extra=sql_table.log_extra)

        await sql_table.create()

        return sql_table

    async def create(self) -> None:
        '''
        Create the table
        '''

        stmt: str = f'CREATE TABLE IF NOT EXISTS {self.storage_table_name}('

        for column in self.columns.values():
            storage_type: str = self.sql_store.get_column_type(
                column.storage_type
            )
            definition = self._column_definition(
                column.storage_name, storage_type
            )
            stmt += f'{definition}, '

        # We calculate a hash for each row, which is used for pagination
        column_name: str
        column_type: str
        for column_name, column_type in META_COLUMNS.items():
            stmt += f'{self._column_definition(column_name, column_type)}, '

        # rowids are used as cursors for pagination
        if not self.sql_store.has_rowid():
            stmt += 'rowid BIGSERIAL UNIQUE, '

        # SqlTable can be used for cache-only content. In that case, we
        # add an 'expires' column to the table and make sure it is updated
        # every time we append or mutate data
        if self.cache_only:
            expire_type = self.sql_store.get_column_type(
                CACHE_COLUMNS[CACHE_EXPIRE_COLUMN]
            )
            stmt += f'{CACHE_EXPIRE_COLUMN} {expire_type}, '
            stmt += f'{CACHE_ORIGIN_CLASS_COLUMN} TEXT, '

        stmt = stmt.rstrip(', ') + f'){self.sql_store.supports_strict()}'

        _LOGGER.debug(
            f'Conditionally creating table: {stmt}', extra=self.log_extra
        )
        await self.sql_store.execute(stmt, self.member_id)

        await self.reconcile_table_columns()

    def _column_definition(self, name: str, storage_type: str) -> str:
        not_null = ' NOT NULL' if name in self.not_null_columns else ''
        return f'{name} {storage_type}{not_null}'

    async def reconcile_table_columns(self) -> None:
        '''
        When a table has been modified in a new version of the schema,
        new columns may have been added and the above 'CREATE TABLE'
        would not add them to existing tables. So we add them to
        the table with this method.
        '''

        sql_columns: dict[str, str] = await self.sql_store.get_table_columns(
            self.storage_table_name, self.member_id
        )

        for column in self.columns.values():
            _LOGGER.debug(
                'Reviewing column', extra=self.log_extra | {
                    'column': column.name
                }
            )
            if type(column) in (SchemaDataScalar, SchemaDataArray):
                await self.reconcile_column(
                    column, sql_columns.get(column.storage_name)
                )

        await self.reconcile_meta_columns(sql_columns)

        if self.cache_only:
            await self.reconcile_cache_only_columns(sql_columns)

    async def reconcile_column(
            self, column: SchemaDataScalar | SchemaDataArray,
            current_sql_type: str | None
    ) -> None:
        '''
        Ensure a field in the data class is present in the table, has the
        correct data type and, if specified, is indexed

        :raises: ValueError if the data type of an existing column has changed
        '''

        # TODO: should we re-enable this somehow?
        # if current_sql_type:
        #    storage_type: str = self.sql_store.get_column_type(
        #        column.storage_type
        #    )
        #   if storage_type.lower() != current_sql_type.lower():
        #         raise ValueError(
        #            f'Can not convert existing SQL column '
        #             f'{column.storage_name} from {column.storage_type} '
        #             f'to {current_sql_type} in table {self.storage_table_name}'
        #        )

        _LOGGER.debug(
            'Reconciling column', extra=self.log_extra | {
                'column': column.name,
            }
        )

        if not current_sql_type:
            _LOGGER.debug('Adding column', extra=self.log_extra)
            definition = self._column_definition(
                column.storage_name, column.storage_type
            )
            stmt = (
                f'ALTER TABLE {self.storage_table_name} '
                f'ADD COLUMN {definition};'
            )
            await self.sql_store.execute(stmt, self.member_id)

        if (isinstance(column, SchemaDataScalar)
                and (column.is_index
                     or column.is_counter
                     or column.format == 'uuid')):
            stmt: str = (
                f'CREATE INDEX IF NOT EXISTS '
                f'BYODA_IDX_{self.storage_table_name}_{column.name} '
                f'ON {self.storage_table_name}({column.storage_name})'
            )
            await self.sql_store.execute(stmt, self.member_id)
            _LOGGER.debug(
                'Created index for column', extra=self.log_extra | {
                    'column': column.name
                }
            )

    async def reconcile_meta_columns(self, sql_columns: dict[str, str]
                                     ) -> None:
        for column_name, column_type in META_COLUMNS.items():
            stmt: str
            if column_name not in sql_columns:
                _LOGGER.debug(
                    'Adding meta_column', extra=self.log_extra | {
                        'column': column_name
                    }
                )
                definition = self._column_definition(column_name, column_type)
                stmt = (
                    f'ALTER TABLE {self.storage_table_name} '
                    f'ADD COLUMN {definition};'
                )
                await self.sql_store.execute(stmt, self.member_id)

            if column_name in (META_ID_COLUMN, META_CURSOR_COLUMN):
                stmt = (
                    f'CREATE INDEX IF NOT EXISTS '
                    f'BYODA_IDX_{self.storage_table_name}_{column_name} '
                    f'ON {self.storage_table_name}({column_name})'
                )
                await self.sql_store.execute(stmt, self.member_id)
                _LOGGER.debug(
                    'Created index', extra=self.log_extra | {
                        'column_storage_name': self.storage_table_name,
                        'column': column_name
                    }
                )

    async def reconcile_cache_only_columns(self, sql_columns: dict[str, str]
                                           ) -> None:
        for column_name, column_type in CACHE_COLUMNS.items():
            stmt: str
            if column_name not in sql_columns:
                stmt = (
                    f'ALTER TABLE {self.storage_table_name} '
                    f'ADD COLUMN {column_name} {column_type};'
                )
                await self.sql_store.execute(stmt, self.member_id)

            if column_name in (CACHE_EXPIRE_COLUMN):
                stmt = (
                    f'CREATE INDEX IF NOT EXISTS '
                    f'BYODA_IDX_{self.storage_table_name}_{column_name} '
                    f'ON {self.storage_table_name}({column_name})'
                )
                await self.sql_store.execute(stmt, self.member_id)
                _LOGGER.debug(
                    f'Created index on {self.storage_table_name}:{column_name}'
                )

    async def query(self, data_filter_set: DataFilterSet):
        '''
        Get data matching the specified criteria
        '''

        raise NotImplementedError

    async def mutate(self, data: dict, data_filters: DataFilterSet = None):
        '''
        Update data matching the specified criteria
        '''

        raise NotImplementedError

    async def append(self, data: dict):
        '''
        Insert data into the table
        '''

        raise NotImplementedError

    async def delete(self, data_filters: DataFilterSet):
        '''
        Delete data matching the specified criteria
        '''

        raise NotImplementedError

    def normalize(self, value: object, column: str) -> str | int | float:
        '''
        Normalizes the value returned by the dat store to the python type for
        the JSONSchema type specified in the schema of the service
        '''

        field_name: str = SqlTable.get_field_name(column)
        if field_name not in self.data_class.fields:
            raise ValueError(
                f'Field {field_name} not found in data class '
                f'{self.data_class.name}'
            )

        field: SchemaDataItem = self.data_class.fields[field_name]
        result: str | int | float = field.normalize(value)
        return result

    def _normalize_row(self, row: list[dict[str, object]]
                       ) -> tuple[dict[str, object],
                                  dict[str, str | int | float]]:
        '''
        Normalizes the row returned by Sqlite3 to the python type for
        the JSONSchema type specified in the schema of the service

        '''

        result: dict[str, object] = {}
        meta: dict[str, str | int | float] = {}
        for column_name in row.keys():
            value: str | int | float | datetime | UUID = row[column_name]
            if (column_name in META_COLUMNS
                    or column_name == 'rowid'
                    or column_name in CACHE_COLUMNS):
                if value is not None:
                    meta[column_name] = value
                continue

            field_name: str = SqlTable.get_field_name(column_name)
            field: SchemaDataItem = self.columns.get(field_name)
            if field:
                result[field_name] = field.normalize(value)

        return result, meta

    @staticmethod
    def get_table_name(table: str) -> str:
        return f'_{table}'

    @staticmethod
    def get_column_name(field: str) -> str:
        '''
        Returns the name of the SQL column for a JSONSchema field
        '''

        if field.startswith('_'):
            return field
        else:
            return f'_{field}'

    @staticmethod
    def get_field_name(column: str) -> str:
        '''
        Returns the name of the JSONSchema field for an SQL column
        '''
        return column.lstrip('_')

    @staticmethod
    def convert_to_storage_type(column: str, value: object) -> object:
        '''
        Converts the value to the type expected by the database
        '''

        # Normalize value to python type expected by the database driver
        if value is None:
            return None
        elif column.storage_type == 'TEXT':
            return str(value)
        elif column.storage_type == 'INTEGER':
            return int(value)
        elif column.storage_type in ('REAL', 'FLOAT8'):
            # We store date-time values as an epoch timestamp
            if (hasattr(column, 'format')
                    and column.format == 'date-time'):
                if isinstance(value, str):
                    if value[-1] == 'Z':
                        value = f'{value[:-1]}+00:00'
                    return datetime.fromisoformat(value).timestamp()
                elif isinstance(value, datetime):
                    return value.timestamp()
                elif type(value) in (int, float):
                    pass
                else:
                    raise ValueError(
                        f'Invalid type {type(value)} for '
                        f'date-time value: {value}'
                    )
            else:
                return float(value)
        elif column.storage_type in ('BLOB', 'bytea'):
            if type(value) in (list, dict):
                # For nested objects or arrays, we store them as JSON
                try:
                    return orjson.dumps(value)
                except TypeError as exc:
                    _LOGGER.warning(
                        f'Could not convert {value} to JSON: {exc}'
                    )
                    raise

        return value

    def get_cursor_hash(self, data: dict, origin: Origin | None) -> str:
        """Hash the values as they will be stored in this table."""
        return Table.get_cursor_hash({
            name: self.convert_to_storage_type(column, data[name])
            for name, column in self.columns.items() if name in data
        }, origin)

    def sql_insert_values_clause(
        self, data: dict[str, object], cursor: str, origin_id: UUID | None,
        origin_id_type: IdType | None, origin_class_name: str | None
    ) -> tuple[str, dict[str, object]]:
        '''
        Gets the 'values' part of an SQL INSERT or SQL UPDATE statement

        :param data: the values that will be used for the placeholders
        in the statement
        :param separator: the separator between the list of columns and
        the list of placeholders

        '''

        values: dict[str, object] = {}

        # We first generate the list of variables
        stmt: str = '('

        column: SchemaDataItem
        for column in self.columns.values():
            value: str = data.get(column.name)

            # We only include columns for which a value is available
            # in the 'data' dict
            if value is None:
                continue

            # Add the column to the list of columns
            stmt += f'{column.storage_name}, '

            db_value: object = self.convert_to_storage_type(column, value)

            values[column.storage_name] = db_value

        if cursor:
            stmt += f'{META_CURSOR_COLUMN}, '
            values[META_CURSOR_COLUMN] = cursor

        if origin_id and origin_id_type:
            stmt += f'{META_ID_COLUMN}, {META_ID_TYPE_COLUMN}, '
            values[META_ID_COLUMN] = str(origin_id)
            values[META_ID_TYPE_COLUMN] = origin_id_type.value

        if self.cache_only:
            stmt += CACHE_EXPIRE_COLUMN
            now: datetime = datetime.now(tz=UTC).timestamp()
            values[CACHE_EXPIRE_COLUMN] = now + self.expires_after

            if origin_class_name is not None:
                stmt += f', {CACHE_ORIGIN_CLASS_COLUMN}'
                values[CACHE_ORIGIN_CLASS_COLUMN] = origin_class_name

        # Now we generate the 'placeholders' part of the statement
        stmt = stmt.rstrip(', ') + ') VALUES ('

        for column in self.columns.values():
            if data.get(column.name) is not None:
                placeholder: str = self.sql_store.get_named_placeholder(
                    column.storage_name
                )
                stmt += f'{placeholder}, '

        if cursor:
            placeholder: str = self.sql_store.get_named_placeholder(
                META_CURSOR_COLUMN
            )
            stmt += f'{placeholder}, '

        if origin_id and origin_id_type:
            placeholder: str = self.sql_store.get_named_placeholder(
                META_ID_COLUMN
            )
            stmt += f'{placeholder}, '
            placeholder: str = self.sql_store.get_named_placeholder(
                META_ID_TYPE_COLUMN
            )
            stmt += f'{placeholder}, '

        if self.cache_only:
            placeholder: str = self.sql_store.get_named_placeholder(
                CACHE_EXPIRE_COLUMN
            )
            stmt += f'{placeholder}, '

            if origin_class_name is not None:
                placeholder: str = self.sql_store.get_named_placeholder(
                    CACHE_ORIGIN_CLASS_COLUMN
                )
                stmt += f'{placeholder}, '

        stmt = stmt.rstrip(', ') + ') '
        return stmt, values

    def sql_where_clause(self, data_filters: DataFilterSet | dict,
                         placeholder_function: callable) -> str:
        '''
        Generate SQL where clause for the data filters
        '''

        if isinstance(data_filters, dict):
            data_filters = DataFilterSet(data_filters)

        return data_filters.sql_where_clause(placeholder_function)


class ObjectSqlTable(SqlTable):
    def __init__(self, data_class: SchemaDataItem, sql_store: Sql,
                 member_id: UUID):
        '''
        Constructor for a SQL table for a top-level objects in the schema
        '''

        if data_class.defined_class:
            raise ValueError(
                'We do not create tables for referenced classes: '
                f'{data_class.name}'
            )
        if data_class.referenced_class:
            raise ValueError(
                f'Referenced classes for data class {data_class.name} '
                'are not supported for objects'
            )

        super().__init__(data_class, sql_store, member_id)
        self.columns: dict[SchemaDataItem] = data_class.fields

        for column in self.columns.values():
            column.storage_name = SqlTable.get_column_name(column.name)
            column.storage_type = self.sql_store.get_native_datatype(
                column.type
            )

    @property
    def required_fields(self) -> set[str]:
        '''
        :returns: the set of required fields for the array
        '''

        required_fields: set[str] = set(
            [
                field.name for field in self.columns.values()
                if field.required
            ]
        )

        return required_fields

    async def query(self, data_filter_set: DataFilterSet = None,
                    first: int = None, after: int = None,
                    fields: set[str] | None = None,
                    meta_filters: DataFilterSet | None = None,
                    paging: PagingMode = PagingMode.CURSOR,
                    after_rowid: int | None = None,
                    ) -> list[QueryResult] | None:
        '''
        Get the data from the table. As this is an object table,
        only 0 or 1 rows of results are expected

        :param data_filter_set: filters to apply to the SQL query
        :param first: number of objects to return
        :param after: content cursor to start returning objects after

        :returns: list of tuples of the data and its metadata
        '''

        # Note: parameters data_filter_set, first & after are ignored for
        # 'object' SQL tables as it does not make sense for SQL queries for
        # 'objects'. However, it does make sense for recursive Data API queries
        # so that's why they may have values

        query_fields: str = ''
        for field in fields or []:
            data_class = self.columns.get(field)
            if not data_class or not _is_sql_safe_value(field):
                raise ValueError('Invalid field name: {field}')

            if (data_class.type == DataType.OBJECT
                    and not data_class.referenced_class.is_scalar):
                continue

            query_fields += self.get_column_name(field) + ', '

        query_fields = query_fields.rstrip(', ')

        if query_fields:
            query_fields += ', ' + ', '.join(META_COLUMNS)
        else:
            query_fields = '*'

        stmt: str = (
            f'SELECT rowid, {query_fields} FROM {self.storage_table_name} '
        )
        parameters = None
        if paging == PagingMode.ROWID and after_rowid is not None:
            placeholder = self.sql_store.get_named_placeholder('after_rowid')
            stmt += f'WHERE rowid > {placeholder}'
            parameters = {'after_rowid': after_rowid}

        rows = await self.sql_store.execute(
            stmt, member_id=self.member_id, data=parameters,
            autocommit=False, fetchall=True
        )

        if len(rows) == 0:
            return None
        elif len(rows) > 1:
            _LOGGER.error(
                f'Query for {self.storage_table_name} returned more than one '
                f'row: {rows}'
            )

        result: dict[str, object]
        meta: dict[str, str | int | float | UUID | datetime]
        result, meta = self._normalize_row(rows[0])

        if result:
            return [(result, meta)]
        else:
            return []

    async def mutate(self, data: dict, cursor: str, origin_id: UUID | None,
                     origin_id_type: IdType | None,
                     origin_class_name: str | None,
                     data_filters: DataFilterSet = None) -> int:
        '''
        Sets the data for the object. If existing data is present, any value
        will be wiped if not present in the supplied data

        :returns: dict with data for the row in the table or None
        if no data was in the table
        '''

        if data_filters:
            raise ValueError(
                f'mutation of object {self.storage_table_name} does not '
                'support data filters'
            )

        # Tables for objects only have a single row so to mutate the data,
        # we delete that row and then insert a new one. This means the
        # supplied data must include for all fields in the table. Any
        # field in the table not in the data will be set to an empty or 0
        # value
        # SqLite 'UPSERT' does not work here as it depends on a constraint
        # violation for detecting an existing row. We may not have constraints
        # in the data model for the field in the service schema
        stmt: str = f'DELETE FROM {self.storage_table_name}'
        await self.sql_store.execute(
            stmt, member_id=self.member_id, data=None, autocommit=True
        )

        stmt = f'INSERT INTO {self.storage_table_name} '
        values: dict[str, object] = {}

        values_stmt: str
        values_data: dict[str, object]
        values_stmt, values_data = self.sql_insert_values_clause(
            data=data, cursor=cursor,
            origin_id=origin_id, origin_id_type=origin_id_type,
            origin_class_name=origin_class_name
        )

        stmt += values_stmt
        values |= values_data

        result = await self.sql_store.execute(
            stmt, member_id=self.member_id, data=values,
            autocommit=True
        )

        count: int = self.sql_store.get_row_count(result)

        return count


class ArraySqlTable(SqlTable):
    def __init__(self, data_class: SchemaDataArray, sql_store: Sql,
                 member_id: UUID) -> None:
        '''
        Constructor for a SQL table for a top-level arrays in the schema
        '''

        if data_class.defined_class:
            raise ValueError(
                f'Defined class {data_class.name} can not be an array'
            )

        super().__init__(data_class, sql_store, member_id)

        self.data_class = data_class
        self.columns: dict[str, SchemaDataItem] = self.referenced_class.fields

        for data_item in self.columns.values():
            adapted_type: DataType = data_item.type

            data_item.storage_name = SqlTable.get_column_name(data_item.name)
            data_item.storage_type = self.sql_store.get_native_datatype(
                adapted_type
            )

        self.key_columns: list[str] = [
            self.columns[name].storage_name for name in data_class.key_fields
        ]
        origin_columns = (
            [META_ID_TYPE_COLUMN, META_ID_COLUMN] if data_class.origin_key
            else []
        )
        self.not_null_columns = frozenset(self.key_columns + origin_columns)
        self.key_index_name: str | None = None
        if self.key_columns:
            self.key_columns.extend(origin_columns)
            prefix = f'BYODA_PK_{self.storage_table_name}'
            name = f'{prefix}_{self.referenced_class.primary_key_name}'
            name_bytes = name.encode('utf-8')
            if len(name_bytes) > 63:
                digest = sha256(name_bytes).hexdigest()[:12]
                prefix_bytes = prefix.encode('utf-8')[:63 - len(digest) - 1]
                prefix = prefix_bytes.decode('utf-8', 'ignore')
                name = f'{prefix}_{digest}'
            self.key_index_name = name

    async def create(self) -> None:
        await super().create()
        if self.key_index_name:
            columns = ', '.join(self.key_columns)
            stmt = (
                f'CREATE UNIQUE INDEX IF NOT EXISTS "{self.key_index_name}" '
                f'ON {self.storage_table_name}({columns})'
            )
            await self.sql_store.execute(stmt, self.member_id)

    @property
    def required_fields(self) -> set[str]:
        '''
        Returns the list of required fields for the array
        '''

        if not self.referenced_class:
            raise ValueError('This array does not reference objects')

        return self.referenced_class.required_fields

    def counter_storage_value(self, field: str, value: object) -> object:
        """Use the stored representation without rounding a comparison."""
        column = self.columns[field]
        if (column.type == DataType.INTEGER and isinstance(value, float)
                and not value.is_integer()):
            return value
        stored = self.convert_to_storage_type(column, value)
        if stored is not None and column.type == DataType.DATETIME:
            return float(stored)
        return stored

    @staticmethod
    def _get_timeout(*filter_sets: DataFilterSet | None) -> float | None:
        '''
        Gets the maximum duration for a SQL command. Only commands with a
        'regex' filter have one, as the caller of the API provides the regular
        expression and some of those take a very long time to evaluate
        '''

        if any(filters and filters.uses('regex') for filters in filter_sets):
            return MAX_REGEX_QUERY_TIME

        return None

    @staticmethod
    def _get_selector_timeout(selector: Selector | DataFilterSet
                              ) -> float | None:
        if isinstance(selector, Selector):
            selector = selector.filter
        return ArraySqlTable._get_timeout(selector)

    async def count(self, counter_filter: CounterFilter) -> int:
        '''
        Gets the number of items from the array stored in the table

        :param counter_filter: list of field/value pairs to filter the
        data
        '''

        stmt: str = (
            f'SELECT COUNT(rowid) AS counter '
            f'FROM {self.storage_table_name}'
        )

        data: dict = {}
        if counter_filter:
            conditions = []
            for field_name, value in counter_filter.items():
                column_name = self.get_column_name(field_name)
                placeholder = self.sql_store.get_named_placeholder(column_name)
                conditions.append(f'{column_name} = {placeholder}')
                data[column_name] = self.counter_storage_value(
                    field_name, value
                )
            stmt += ' WHERE ' + ' AND '.join(conditions)

        rows: list[dict[str, any]] = await self.sql_store.execute(
            stmt, member_id=self.member_id, data=data, fetchall=True)

        row_count: int = rows[0]['counter']

        return row_count

    async def query(self, data_filters: DataFilterSet = None,
                    first: int = None, after: str = None,
                    fields: set[str] | None = None,
                    meta_filters: DataFilterSet | None = None,
                    paging: PagingMode = PagingMode.CURSOR,
                    after_rowid: int | None = None,
                    ) -> list[QueryResult] | None:
        '''
        Get one of more rows from the table normalized to the
        python types for the JSONSchema types specified in the schema

        :param data_filter_set: filters to apply to the SQL query
        :param first: number of objects to return
        :param after: content cursor to start returning objects after
        :param fields: fields to include in the response
        :param meta_filters: filters to apply to the metadata
        :param paging: pagination boundary type
        :param after_rowid: optional row ID boundary for ROWID pagination
        :returns: list of tuples of the data and its metadata
        '''

        query_fields: str = ''
        for field in fields or []:
            data_class: SchemaDataItem | None = self.columns.get(field)
            if not data_class or not _is_sql_safe_value(field):
                raise ValueError('Invalid field name: {field}')

            query_fields += self.get_column_name(field) + ', '

        query_fields = query_fields.rstrip(', ')

        if query_fields:
            query_fields += ', ' + ', '.join(META_COLUMNS)
        else:
            query_fields = '*'

        stmt: str = (
            f'SELECT rowid, {query_fields} FROM {self.storage_table_name} '
        )

        placeholders: dict[str, str] = {}

        expressions = []
        for filters, namespace in ((data_filters, 'df'), (meta_filters, 'mf')):
            if filters:
                expression, values = filters.sql_expression(
                    self.sql_store.get_named_placeholder, namespace=namespace
                )
                expressions.append(f'({expression})')
                placeholders.update(values)
        if expressions:
            stmt += 'WHERE ' + ' AND '.join(expressions)

        if after or (paging == PagingMode.ROWID and after_rowid is not None):
            try:
                stmt = await self._add_cursor_to_query(
                    stmt, placeholders, after, bool(expressions),
                    paging=paging, after_rowid=after_rowid,
                )
            except FileNotFoundError:
                # Cursor was not found in the table
                return None

        stmt += ' ORDER BY rowid ASC'

        if first:
            placeholder: str = self.sql_store.get_named_placeholder('first')
            stmt += f' LIMIT {placeholder} '
            placeholders['first'] = first

        rows: list[dict[str, any]] = await self.sql_store.execute(
            stmt, member_id=self.member_id, data=placeholders,
            autocommit=False, fetchall=True,
            timeout=self._get_timeout(data_filters, meta_filters)
        )

        if len(rows) == 0:
            return None

        # Reconcile results with the field names in the Schema
        results: list = []
        for row in rows:
            result: dict[str, object]
            meta: dict[str, str | int | float]
            result, meta = self._normalize_row(dict(row))

            results.append(QueryResult(data=result, metadata=meta))

            # Release memory
            row = None

        # Release memory
        rows = None

        return results

    async def _add_cursor_to_query(self, stmt: str,
                                   placeholders: dict[str, object],
                                   after: str | None, has_where: bool,
                                   paging: PagingMode = PagingMode.CURSOR,
                                   after_rowid: int | None = None) -> str:
        """Apply the row-ID boundary, resolving a content cursor if needed."""
        conjunction = ' AND ' if has_where else ' WHERE '
        if paging != PagingMode.ROWID or after_rowid is None:
            placeholder = self.sql_store.get_named_placeholder('cursor')
            cursor_stmt = (
                f'{stmt}{conjunction}cursor = {placeholder} '
                'ORDER BY rowid ASC LIMIT 1'
            )
            rows = await self.sql_store.execute(
                cursor_stmt, member_id=self.member_id,
                data=placeholders | {'cursor': after},
                autocommit=False, fetchall=True,
            )
            if not rows:
                _LOGGER.debug(
                    f'Cursor {after} not found in {self.storage_table_name}'
                )
                raise FileNotFoundError('Cursor not found in table')
            after_rowid = rows[0]['rowid']

        placeholder = self.sql_store.get_named_placeholder('after_rowid')
        placeholders['after_rowid'] = after_rowid
        return f'{stmt}{conjunction}rowid > {placeholder}'

    async def append(self, data: dict[str, object], cursor: str | None,
                     origin_id: UUID | int | str | None,
                     origin_id_type: IdType | None,
                     origin_class_name: str | None) -> RowChange:
        """Append a row and return its stored data and metadata."""

        data = self._canonicalise_write_data(data)
        if self.data_class.origin_key and (
            origin_id is None or origin_id_type is None
        ):
            raise ByodaValueError(
                f'An origin is required for {self.class_name}'
            )
        origin = None
        if origin_id is not None and origin_id_type is not None:
            origin = Origin.from_columns(origin_id_type.value, origin_id)
            origin_id = origin.id
        if cursor is None:
            cursor = self.get_cursor_hash(data, origin)

        values_stmt, values = self.sql_insert_values_clause(
            data=data, cursor=cursor,
            origin_id=origin_id, origin_id_type=origin_id_type,
            origin_class_name=origin_class_name,
        )
        stmt = (
            f'INSERT INTO {self.storage_table_name} {values_stmt}'
            'RETURNING rowid, *'
        )
        async with self.sql_store.transaction(self.member_id) as txn:
            row = await txn.execute(stmt, values, fetchall=False)
            new, new_meta = row_to_change_side(self, row)
            return RowChange(row['rowid'], None, new, None, new_meta)

    def _canonicalise_write_data(self, data: dict) -> dict:
        for field in self.data_class.key_fields:
            if data.get(field) is None:
                raise ByodaValueError(f'Key field {field} is required')
        return canonicalise_key_values(self.data_class, data)

    async def upsert(self, data: dict, origin: Origin,
                     origin_class_name: str | None, allow_insert: bool,
                     allow_update: bool, required_fields: set[str]
                     ) -> RowChange:
        """Insert a complete row or patch the row matching its full key."""
        if not self.key_columns:
            raise ByodaValueError(
                f'Upsert requires a key on {self.class_name}'
            )

        data = self._canonicalise_write_data({
            name: value for name, value in data.items() if value is not None
        })
        origin = Origin.from_columns(origin.id_type.value, origin.id)
        placeholder = self.sql_store.get_named_placeholder
        key_values = {
            self.columns[name].storage_name:
                self.convert_to_storage_type(self.columns[name], data[name])
            for name in self.data_class.key_fields
        }
        if self.data_class.origin_key:
            key_values[META_ID_TYPE_COLUMN] = origin.id_type.value
            key_values[META_ID_COLUMN] = origin.id

        key_filter = ' AND '.join(
            f'{column} = {placeholder(column)}' for column in self.key_columns
        )
        select = (
            f'SELECT rowid, * FROM {self.storage_table_name} '
            f'WHERE {key_filter}'
        )
        # PostgreSQL provides explicit row IDs and row locks. SQLite takes
        # the write lock at BEGIN IMMEDIATE.
        if not self.sql_store.has_rowid():
            select += ' FOR UPDATE'

        missing_fields = set(required_fields) - data.keys()
        try_insert = allow_insert and not missing_fields
        if try_insert:
            cursor = self.get_cursor_hash(data, origin)
            insert_clause, insert_values = self.sql_insert_values_clause(
                data, cursor, origin.id, origin.id_type, origin_class_name,
            )
            conflict_columns = ', '.join(self.key_columns)
            insert = (
                f'INSERT INTO {self.storage_table_name} {insert_clause}'
                f'ON CONFLICT ({conflict_columns}) DO NOTHING '
                'RETURNING rowid, *'
            )

        async with self.sql_store.transaction(self.member_id) as txn:
            # A conflicting row can disappear before SELECT locks it.
            for _ in range(4):  # Initial attempt and up to three retries.
                if try_insert:
                    row = await txn.execute(
                        insert, insert_values, fetchall=False
                    )
                    if row is not None:
                        new, new_meta = row_to_change_side(self, row)
                        return RowChange(
                            row['rowid'], None, new, None, new_meta
                        )

                row = await txn.execute(select, key_values, fetchall=False)
                if row is not None:
                    break
                if not allow_insert:
                    raise UpsertDenied(DataOperationType.APPEND)
                if not try_insert:
                    missing = ', '.join(sorted(missing_fields))
                    raise UpsertIncomplete(
                        f'Missing required fields: {missing}'
                    )
            else:
                raise ByodaRuntimeError(
                    f'Repeatedly lost the conflicting row in {self.class_name}'
                )

            if not allow_update:
                raise UpsertDenied(DataOperationType.UPDATE)

            old, old_meta = row_to_change_side(self, row)
            merged = old.copy()
            values = {}
            for name, column in self.columns.items():
                if name in data and column.storage_name not in key_values:
                    value = self.convert_to_storage_type(column, data[name])
                    values[column.storage_name] = value
                    merged[name] = value

            values[META_CURSOR_COLUMN] = Table.get_cursor_hash(
                merged, old_meta.origin
            )
            if self.cache_only:
                values[CACHE_EXPIRE_COLUMN] = (
                    datetime.now(tz=UTC).timestamp() + self.expires_after
                )
            assignments = ', '.join(
                f'{column} = {placeholder(column)}' for column in values
            )
            values['rowid'] = row['rowid']
            update = (
                f'UPDATE {self.storage_table_name} SET {assignments} '
                f'WHERE rowid = {placeholder("rowid")} RETURNING rowid, *'
            )
            updated = await txn.execute(update, values, fetchall=False)
            new, new_meta = row_to_change_side(self, updated)
            return RowChange(updated['rowid'], old, new, old_meta, new_meta)

    async def mutate(self, data: dict, cursor: str, origin_id: UUID,
                     origin_id_type: IdType, origin_class_name: str,
                     data_filters: DataFilterSet) -> int:
        '''
        Mutates ones or more records. For SQL Arrays, mutation is
        implemented using SQL UPDATE

        :param data: k/v pairs for data to be stored in the table
        :param data_filters: filters to select the rows to update
        :returns: the number of rows mutated in the table
        '''

        return len(await self.update(data=data, selector=data_filters))

    def _capture_statement(
        self, selector: Selector | DataFilterSet, origin_scope: Origin | None,
    ) -> tuple[str, dict]:
        if isinstance(selector, DataFilterSet):
            selector = Selector.from_filter(selector)

        placeholder = self.sql_store.get_named_placeholder
        if selector is None:
            raise ValueError('This operation requires a selector')
        if selector.kind == SelectorKind.FILTER:
            selector.filter.require_single()
            expression, values = selector.filter.sql_expression(placeholder)
        else:
            values = {}
            for name, value in selector.key.items():
                column = self.columns[name]
                values[column.storage_name] = self.convert_to_storage_type(
                    column, value
                )
            expression = ' AND '.join(
                f'{name} = {placeholder(name)}' for name in values
            )

        predicates = [f'({expression})']
        for origin, prefix in ((origin_scope, 'scope'),
                               (selector.key_origin, 'key_origin')):
            if origin is not None:
                type_param = f'{prefix}_type'
                id_param = f'{prefix}_id'
                predicates.extend((
                    f'{META_ID_TYPE_COLUMN} = {placeholder(type_param)}',
                    f'{META_ID_COLUMN} = {placeholder(id_param)}',
                ))
                values[type_param] = origin.id_type.value
                values[id_param] = origin.id

        where = ' AND '.join(predicates)
        stmt = (
            f'SELECT rowid, * FROM {self.storage_table_name} WHERE {where} '
            'ORDER BY rowid'
        )
        if not self.sql_store.has_rowid():
            stmt += ' FOR UPDATE'
        return stmt, values

    async def update(self, data: dict, selector: Selector | DataFilterSet,
                     origin_scope: Origin | None = None) -> list[RowChange]:
        """Capture the matching rows and patch each one in the transaction."""
        select, select_values = self._capture_statement(selector, origin_scope)
        placeholder = self.sql_store.get_named_placeholder
        patch = {
            name: self.convert_to_storage_type(column, data[name])
            for name, column in self.columns.items()
            if data.get(name) is not None
            and column.storage_name not in self.key_columns
        }
        values = {
            self.columns[name].storage_name: value
            for name, value in patch.items()
        }
        if self.cache_only:
            values[CACHE_EXPIRE_COLUMN] = (
                datetime.now(tz=UTC).timestamp() + self.expires_after
            )
        assignments = ', '.join(
            f'{column} = {placeholder(column)}'
            for column in (*values, META_CURSOR_COLUMN)
        )
        update = (
            f'UPDATE {self.storage_table_name} SET {assignments} '
            f'WHERE rowid = {placeholder("rowid")} RETURNING rowid, *'
        )

        changes = []
        async with self.sql_store.transaction(self.member_id) as txn:
            rows = await txn.execute(
                select, select_values, fetchall=True,
                timeout=self._get_selector_timeout(selector),
            )
            for row in rows:
                old, old_meta = row_to_change_side(self, row)
                values[META_CURSOR_COLUMN] = Table.get_cursor_hash(
                    old | patch, old_meta.origin,
                )
                values['rowid'] = row['rowid']
                updated = await txn.execute(update, values, fetchall=False)
                new, new_meta = row_to_change_side(self, updated)
                changes.append(
                    RowChange(row['rowid'], old, new, old_meta, new_meta)
                )
        return changes

    async def delete(self, selector: Selector | DataFilterSet,
                     origin_scope: Origin | None = None) -> list[RowChange]:
        """Delete only the rows captured and locked by the transaction."""
        select, values = self._capture_statement(selector, origin_scope)
        placeholder = self.sql_store.get_named_placeholder
        async with self.sql_store.transaction(self.member_id) as txn:
            captured = await txn.execute(
                select, values, fetchall=True,
                timeout=self._get_selector_timeout(selector),
            )
            if not captured:
                return []

            ids = {f'row_{i}': row['rowid'] for i, row in enumerate(captured)}
            in_clause = ', '.join(placeholder(name) for name in ids)
            stmt = (
                f'DELETE FROM {self.storage_table_name} '
                f'WHERE rowid IN ({in_clause}) RETURNING rowid, *'
            )
            rows = await txn.execute(stmt, ids, fetchall=True)
            changes = []
            for row in rows:
                old, old_meta = row_to_change_side(self, row)
                changes.append(
                    RowChange(row['rowid'], old, None, old_meta, None)
                )
        return changes

    async def expire(self, timestamp: int | float | datetime | None = None
                     ) -> int:
        '''
        Expires data in a 'cache_only' table. Calling this method does
        not update counters and updates

        :param timestamp: the timestamp (in seconds) before which data should
        be deleted. If not specified, the current time plus the expiration time
        specified for the data class is used
        :returns: number of items deleted from the table
        :raises: ValueError if the table is not a 'cache_only' table
        '''

        if not self.cache_only:
            raise ValueError(
                'Can not expire data in non-cache_only '
                f'table: {self.class_name}'
            )

        seconds: float | int
        if not timestamp:
            # We add 900 seconds to the current time so we'll delete data that
            # expires in the next 15 minutes
            seconds: float = datetime.now(tz=UTC).timestamp() + 900
        elif isinstance(timestamp, datetime):
            seconds = timestamp.timestamp()
        elif type(timestamp) in (int, float):
            seconds = timestamp
        else:
            raise ValueError(f'Invalid timestamp type: {type(timestamp)}')

        stmt: str = (
            f'DELETE FROM {self.storage_table_name} '
            f'WHERE {CACHE_EXPIRE_COLUMN} <= :timestamp'
        )
        data: dict[str, float | int] = {'timestamp': seconds}

        result = await self.sql_store.execute(
            stmt, member_id=self.member_id, data=data, autocommit=True
        )

        return self.sql_store.get_row_count(result)


def _is_sql_safe_value(field: str) -> bool:
    '''
    Checks whether the field name is safe to include as-is in an SQL query
    '''
    if RX_SQL_SAFE_VALUE.match(field):
        return True
    else:
        return False
