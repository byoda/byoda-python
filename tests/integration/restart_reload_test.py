#!/usr/bin/env python3

'''
Integration test for loading hybrid secrets after a simulated restart

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import shutil
import tempfile
import unittest

from copy import copy
from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4

from byoda import config
from byoda.datamodel.member import Member
from byoda.datamodel.network import Network
from byoda.datamodel.schema import SignatureType
from byoda.datamodel.service import Service
from byoda.datatypes import CloudType
from byoda.datatypes import ServerType
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.member_secret import MemberSecret
from byoda.storage.filestorage import FileStorage
from byoda.util.paths import Paths

NETWORK: str = 'test.net'
PASSWORD: str = 'byoda'
SCHEMA_FILE: str = 'tests/collateral/addressbook.json'


class TestRestartReload(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir: str = tempfile.mkdtemp(prefix='byoda-restart-')
        self.storage: FileStorage = FileStorage(
            self.tmpdir, CloudType.LOCAL
        )
        self.original_server: object = getattr(config, 'server', None)

        self.network: Network = await Network.create(
            NETWORK, self.tmpdir, PASSWORD
        )
        config.server = SimpleNamespace(
            network=self.network,
            paths=self.network.paths,
            document_store=SimpleNamespace(backend=self.storage),
            storage_driver=self.storage,
            local_storage=self.storage,
            data_store=None,
            cache_store=None,
            server_type=ServerType.SERVICE,
        )

        schema_file: str = 'addressbook.json'
        shutil.copy(SCHEMA_FILE, os.path.join(self.tmpdir, schema_file))

        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract(schema_file)
        await self.service.create_secrets(
            self.network.services_ca, local=True, password=PASSWORD
        )

        await self.service.load_schema(
            schema_file, verify_contract_signatures=False
        )
        self.service.schema.create_signature(
            self.service.data_secret, SignatureType.SERVICE
        )
        self.service.schema.create_signature(
            self.network.data_secret, SignatureType.NETWORK
        )
        self.contract_file: str = self.service.paths.get(
            Paths.SERVICE_FILE, service_id=self.service.service_id
        )
        await self.service.schema.save(self.contract_file, self.storage)

        self.member_id: UUID = uuid4()
        self.account_id: UUID = uuid4()
        account_paths = copy(self.network.paths)
        account_paths.account = 'pod'
        account_paths.account_id = self.account_id
        account = SimpleNamespace(
            account_id=self.account_id,
            account='pod',
            network=self.network,
            paths=account_paths,
            document_store=SimpleNamespace(backend=self.storage),
            private_key_password=PASSWORD,
        )
        member: Member = Member(
            self.service.service_id, account, member_id=self.member_id
        )
        await Member._create_secret(
            member, MemberSecret, self.service.members_ca
        )
        await Member._create_secret(
            member, MemberDataSecret, self.service.members_ca
        )

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.validated_certs.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_restart_reload_verifies_contract_signatures(self) -> None:
        # Simulate a restart: drop all in-memory objects and the cache
        service_id: int = self.service.service_id
        network: Network | None = None
        service: Service | None = None
        member: Member | None = None
        self.network = None
        self.service = None
        config.validated_certs.clear()

        config.server = SimpleNamespace(
            network=None,
            paths=None,
            document_store=SimpleNamespace(backend=self.storage),
            storage_driver=self.storage,
            local_storage=self.storage,
            data_store=None,
            cache_store=None,
            server_type=ServerType.SERVICE,
        )

        # Load the network secrets the way the servers do at startup
        network = Network(
            {
                'root_dir': self.tmpdir,
                'private_key_password': PASSWORD,
                'roles': ['client'],
            },
            {'network': NETWORK},
        )
        await network.load_network_secrets(storage_driver=self.storage)
        self.assertTrue(network.data_secret.validated)
        self.assertTrue(network.root_ca.validated)
        config.server.network = network
        config.server.paths = network.paths

        # Load the service secrets the way the service server does
        service = Service(network=network, service_id=service_id)
        await service.load_secrets(
            with_private_key=True, password=PASSWORD
        )
        self.assertTrue(service.data_secret.validated)
        self.assertTrue(service.tls_secret.validated)
        self.assertTrue(service.service_ca.validated)
        self.assertTrue(service.members_ca.validated)
        self.assertTrue(service.apps_ca.validated)

        # Load the service contract and verify both signatures
        contract_file: str = service.paths.get(
            Paths.SERVICE_FILE, service_id=service_id
        )
        await service.load_schema(
            filepath=contract_file, verify_contract_signatures=True
        )
        self.assertIn(
            SignatureType.SERVICE, service.schema.verified_signatures
        )
        self.assertIn(
            SignatureType.NETWORK, service.schema.verified_signatures
        )

        # Load the member secrets the way a pod does at startup
        account_paths = copy(network.paths)
        account_paths.account = 'pod'
        account_paths.account_id = self.account_id
        account = SimpleNamespace(
            account_id=self.account_id,
            account='pod',
            network=network,
            paths=account_paths,
            document_store=SimpleNamespace(backend=self.storage),
            private_key_password=PASSWORD,
        )
        member = Member(service_id, account, member_id=self.member_id)
        await member.load_secrets()
        self.assertTrue(member.tls_secret.validated)
        self.assertTrue(member.data_secret.validated)
        self.assertIsNotNone(network)
        self.assertIsNotNone(service)
        self.assertIsNotNone(member)


if __name__ == '__main__':
    unittest.main()
