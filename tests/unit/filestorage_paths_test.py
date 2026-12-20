#!/usr/bin/env python3

'''
Test cases for resolving paths on local file storage

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import tempfile
import unittest

from byoda.datatypes import CloudType

from byoda.datamodel.network import Network

from byoda.storage.filestorage import FileStorage

NETWORK: str = 'test.net'


def _nested_paths(root_dir: str) -> list[str]:
    '''
    Returns the directories under root_dir that repeat root_dir, such as
    <root_dir>/<root_dir>
    '''

    repeated: str = root_dir.strip('/')
    nested: list[str] = []
    for dirpath, _, _ in os.walk(root_dir):
        if repeated in dirpath[len(root_dir):]:
            nested.append(dirpath)
    return nested


class TestFileStoragePaths(unittest.IsolatedAsyncioTestCase):
    def test_path_directly_under_root(self) -> None:
        with tempfile.TemporaryDirectory() as root_dir:
            storage = FileStorage(root_dir, CloudType.LOCAL)
            dirpath: str
            filename: str
            dirpath, filename = storage.get_full_path(
                f'{root_dir}/network-{NETWORK}', create_dir=False
            )
            self.assertEqual(dirpath.rstrip('/'), root_dir)
            self.assertEqual(filename, f'network-{NETWORK}')

    def test_relative_and_nested_paths(self) -> None:
        with tempfile.TemporaryDirectory() as root_dir:
            storage = FileStorage(root_dir, CloudType.LOCAL)
            cases: dict[str, str] = {
                'private/key.pem': f'{root_dir}/private',
                f'{root_dir}/private/key.pem': f'{root_dir}/private',
                'key.pem': root_dir,
            }
            for filepath, expected in cases.items():
                with self.subTest(filepath=filepath):
                    dirpath: str
                    dirpath, _ = storage.get_full_path(
                        filepath, create_dir=False
                    )
                    self.assertEqual(dirpath.rstrip('/'), expected)

    async def test_create_directory_under_root_not_nested(self) -> None:
        with tempfile.TemporaryDirectory() as root_dir:
            storage = FileStorage(root_dir, CloudType.LOCAL)
            await storage.create_directory(f'{root_dir}/network-{NETWORK}')
            self.assertEqual(_nested_paths(root_dir), [])

    async def test_create_network_not_nested(self) -> None:
        '''
        Creating a network must not create a copy of the root directory
        path inside the root directory
        '''

        with tempfile.TemporaryDirectory() as root_dir:
            await Network.create(NETWORK, root_dir, 'byoda-password')
            self.assertEqual(_nested_paths(root_dir), [])
            self.assertTrue(
                os.path.isdir(os.path.join(root_dir, f'network-{NETWORK}'))
            )
            self.assertTrue(
                os.path.isdir(os.path.join(root_dir, 'private'))
            )


if __name__ == '__main__':
    unittest.main()
