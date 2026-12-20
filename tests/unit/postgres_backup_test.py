#!/usr/bin/env python3

'''
Test cases for the encryption context of Postgres backups

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import tempfile
import unittest

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from byoda.datatypes import CloudType

from byoda.storage.postgres import PostgresStorage

EXPECTED_CONTEXT: str = 'postgres-backup:byoda'

CONNECTION_STRINGS: list[str] = [
    'postgresql://postgres:secret@postgres/byoda',
    'postgresql://postgres:secret@postgres/byoda?sslmode=require',
    'postgresql://postgres:secret@postgres:5432/',
    'postgresql://postgres:secret@postgres',
]


def _write_output(source: str, target: str, context: str) -> None:
    with open(target, 'wb') as file_desc:
        file_desc.write(b'data')


class TestPostgresBackupContext(unittest.IsolatedAsyncioTestCase):
    def _server(self, tmp_dir: str) -> SimpleNamespace:
        paths = MagicMock()
        paths.get.return_value = tmp_dir
        data_secret = MagicMock()
        data_secret.encrypt_file.side_effect = _write_output
        data_secret.decrypt_file.side_effect = _write_output
        backend = MagicMock()
        backend.write = AsyncMock()
        backend.read = AsyncMock()
        return SimpleNamespace(
            cloud=CloudType.AWS,
            account=SimpleNamespace(paths=paths, data_secret=data_secret),
            document_store=SimpleNamespace(backend=backend),
        )

    async def test_backup_and_restore_use_fixed_context(self) -> None:
        '''
        The context binds the backup to its purpose, not to the connection
        string, so a backup restores whatever options the connection
        string carries
        '''

        for connection_string in CONNECTION_STRINGS:
            with self.subTest(connection_string=connection_string), \
                    tempfile.TemporaryDirectory() as tmp_dir, \
                    patch('byoda.storage.postgres.subprocess.run') as run:
                server: SimpleNamespace = self._server(tmp_dir)
                data_secret: MagicMock = server.account.data_secret
                storage = PostgresStorage(
                    connection_string, server.account.paths, data_secret
                )
                await storage.backup_datastore(server)
                await PostgresStorage.restore_backup(
                    connection_string, server
                )

                data_secret.encrypt_file.assert_called_once()
                data_secret.decrypt_file.assert_called_once()
                self.assertEqual(
                    data_secret.encrypt_file.call_args.args[2],
                    EXPECTED_CONTEXT,
                )
                self.assertEqual(
                    data_secret.decrypt_file.call_args.args[2],
                    EXPECTED_CONTEXT,
                )

                # Restore decrypts to the same file that backup dumped to
                dump_filepath: str = f'{tmp_dir}/backup.dump'
                self.assertEqual(
                    data_secret.encrypt_file.call_args.args[0],
                    dump_filepath,
                )
                self.assertEqual(
                    data_secret.decrypt_file.call_args.args[1],
                    dump_filepath,
                )
                self.assertEqual(
                    run.call_args_list[-1].args[0][-1], dump_filepath
                )


if __name__ == '__main__':
    unittest.main()
