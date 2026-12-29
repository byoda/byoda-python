"""Transaction behavior shared by the PostgreSQL and SQLite stores."""

import unittest
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import aiosqlite

from byoda import exceptions
from byoda.storage.postgres import PostgresStorage
from byoda.storage.sqlite import SqliteStorage
from byoda.util.paths import Paths

from tests.lib.postgres_server import postgres_connection_string


class SqlTransactionTests:
    async def asyncSetUp(self) -> None:
        self.member_id = uuid4()
        self.table_name = f'transaction_test_{self.member_id.hex}'
        self.store = await self.create_store()
        self.addAsyncCleanup(self.store.close)

        rowid = '' if self.store.has_rowid() else 'rowid BIGSERIAL UNIQUE, '
        await self.store.execute(
            f'CREATE TABLE {self.table_name} '
            f'({rowid}name TEXT NOT NULL UNIQUE)',
            self.member_id,
        )
        self.addAsyncCleanup(
            self.store.execute, f'DROP TABLE {self.table_name}',
            self.member_id,
        )
        self.insert = (
            f'INSERT INTO {self.table_name} (name) '
            f'VALUES ({self.store.get_named_placeholder("name")})'
        )
        self.select = f'SELECT name FROM {self.table_name} ORDER BY name'

    async def stored_names(self) -> list[str]:
        rows = await self.store.execute(
            self.select, self.member_id, fetchall=True,
        )
        return [row['name'] for row in rows]

    async def test_commit(self) -> None:
        async with self.store.transaction(self.member_id) as txn:
            await txn.execute(self.insert, {'name': 'first'})
            await txn.execute(self.insert, {'name': 'second'})
        self.assertEqual(await self.stored_names(), ['first', 'second'])

    async def test_rollback_on_exception(self) -> None:
        with self.assertRaisesRegex(RuntimeError, 'abort transaction'):
            async with self.store.transaction(self.member_id) as txn:
                await txn.execute(self.insert, {'name': 'first'})
                await txn.execute(self.insert, {'name': 'second'})
                raise RuntimeError('abort transaction')
        self.assertEqual(await self.stored_names(), [])

    async def test_result_modes(self) -> None:
        async with self.store.transaction(self.member_id) as txn:
            self.assertIsNone(await txn.execute(self.select, fetchall=False))
            self.assertEqual(await txn.execute(self.select, fetchall=True), [])

            count = await txn.execute(self.insert, {'name': 'first'})
            self.assertIs(type(count), int)
            self.assertEqual(count, 1)
            count = await txn.execute(
                self.insert + ' RETURNING name', {'name': 'second'},
            )
            self.assertEqual(count, 1)

            row = await txn.execute(self.select, fetchall=False)
            self.assertIs(type(row), dict)
            self.assertEqual(row, {'name': 'first'})

            rows = await txn.execute(self.select, fetchall=True)
            self.assertIs(type(rows), list)
            for row in rows:
                self.assertIs(type(row), dict)
            self.assertEqual(rows, [{'name': 'first'}, {'name': 'second'}])

    async def test_rowid_returned(self) -> None:
        async with self.store.transaction(self.member_id) as txn:
            row = await txn.execute(
                self.insert + ' RETURNING rowid, *', {'name': 'first'},
                fetchall=False,
            )
            self.assertIs(type(row['rowid']), int)
            self.assertEqual(row['name'], 'first')

    async def test_duplicate_raises_typed_error(self) -> None:
        duplicate = {'name': 'first'}
        await self.store.execute(self.insert, self.member_id, duplicate)
        with self.assertRaises(exceptions.ByodaDuplicateKeyError) as error:
            await self.store.execute(self.insert, self.member_id, duplicate)
        self.assertIsInstance(error.exception, ValueError)

        with self.assertRaises(exceptions.ByodaDuplicateKeyError):
            async with self.store.transaction(self.member_id) as txn:
                await txn.execute(self.insert, {'name': 'second'})
                await txn.execute(self.insert, duplicate)
        self.assertEqual(await self.stored_names(), ['first'])


class TestPostgresTransaction(SqlTransactionTests,
                              unittest.IsolatedAsyncioTestCase):
    async def create_store(self) -> PostgresStorage:
        connection_string = postgres_connection_string()
        # The test container starts without the pod database.
        PostgresStorage._create_database(connection_string)
        store = PostgresStorage(connection_string, None, None)
        store.pool = await store._connect()
        return store


class TestSqliteTransaction(SqlTransactionTests,
                            unittest.IsolatedAsyncioTestCase):
    async def create_store(self) -> SqliteStorage:
        test_dir = self.enterContext(TemporaryDirectory(prefix='byoda-txn-'))
        paths = Paths(
            root_directory=test_dir, network='test.net', account='pod',
        )
        store = SqliteStorage(paths)
        store.member_db_files[self.member_id] = f'{test_dir}/member.db'
        return store

    async def test_sqlite_integrity_not_retried(self) -> None:
        def execute(command, data=None):
            if command == self.insert:
                raise aiosqlite.IntegrityError('constraint failed')

        conn = MagicMock()
        conn.__aenter__.return_value = conn
        conn.execute = AsyncMock(side_effect=execute)
        conn.rollback = AsyncMock()

        with patch('aiosqlite.connect', return_value=conn):
            with self.assertRaises(exceptions.ByodaValueError) as error:
                await self.store.execute(self.insert, self.member_id)

        self.assertIs(type(error.exception), exceptions.ByodaValueError)
        attempts = [call for call in conn.execute.await_args_list
                    if call.args[0] == self.insert]
        self.assertEqual(len(attempts), 1)
