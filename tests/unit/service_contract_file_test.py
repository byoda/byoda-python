#!/usr/bin/env python3

'''
Test cases for finding the service contract file of a service

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import tempfile
import unittest

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch

from byoda.datamodel.service import RegistrationStatus
from byoda.datamodel.service import Service

from byoda.datatypes import CloudType
from byoda.datatypes import ServerType

from byoda.storage.filestorage import FileStorage

from byoda.util.paths import Paths

from byoda import config

NETWORK: str = 'test.net'
SERVICE_ID: int = 16384


def _service(root_dir: str) -> Service:
    storage = FileStorage(root_dir, CloudType.LOCAL)
    paths = Paths(
        root_directory=root_dir, network=NETWORK, storage_driver=storage
    )
    paths.service_id = SERVICE_ID
    service: Service = Service.__new__(Service)
    service.service_id = SERVICE_ID
    service.paths = paths
    service.storage_driver = storage
    return service


class TestServiceContractFile(unittest.IsolatedAsyncioTestCase):
    async def test_contract_found_under_root_directory(self) -> None:
        '''
        The contract file is looked up under the root directory of the
        server, not under the working directory of the process
        '''

        server = SimpleNamespace(server_type=ServerType.DIRECTORY)
        with tempfile.TemporaryDirectory() as root_dir, \
                patch.object(config, 'server', server, create=True):
            service: Service = _service(root_dir)
            self.assertNotEqual(os.getcwd(), root_dir)
            self.assertFalse(await service.schema_file_exists())

            filepath: str = os.path.join(
                root_dir, f'network-{NETWORK}', 'services',
                f'service-{SERVICE_ID}', 'service-contract.json'
            )
            os.makedirs(os.path.dirname(filepath))
            with open(filepath, 'w') as file_desc:
                file_desc.write('{}')

            self.assertTrue(await service.schema_file_exists())

    async def test_registration_status_loads_signed_contract(self) -> None:
        '''
        A service with a data secret and a signed contract on disk, but no
        contract in memory, reports SchemaSigned
        '''

        server = SimpleNamespace(server_type=ServerType.DIRECTORY)
        with tempfile.TemporaryDirectory() as root_dir, \
                patch.object(config, 'server', server, create=True):
            service: Service = _service(root_dir)
            service.schema = None
            service.data_secret = SimpleNamespace(cert=object())

            async def load_schema(filepath: str) -> None:
                service.schema = SimpleNamespace(
                    signatures={
                        'network': {'signature': 'n'},
                        'service': {'signature': 's'},
                    }
                )

            with patch.object(
                Service, 'schema_file_exists',
                new=AsyncMock(return_value=True)
            ), patch.object(
                Service, 'load_schema', new=AsyncMock(side_effect=load_schema)
            ), patch.object(
                Service, 'load_data_secret', new=AsyncMock()
            ) as load_data_secret:
                status: RegistrationStatus = \
                    await service.get_registration_status()

            self.assertEqual(status, RegistrationStatus.SchemaSigned)
            load_data_secret.assert_not_called()


if __name__ == '__main__':
    unittest.main()
