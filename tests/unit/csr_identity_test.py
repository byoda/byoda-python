#!/usr/bin/env python3

'''
Test cases for caller identity checks on CSR endpoints

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import shutil
import unittest

from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4
from unittest.mock import AsyncMock
from unittest.mock import patch

from fastapi import HTTPException

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from byoda import config
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import AuthSource
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.secrets.account_secret import AccountSecret
from byoda.secrets.app_data_secret import AppDataSecret
from byoda.secrets.member_secret import MemberSecret
from byoda.secrets.service_secret import ServiceSecret
from byoda.secrets.serviceca_secret import ServiceCaSecret
from byoda.util.paths import Paths

TEST_DIR: str = '/tmp/byoda-tests/csr-identity'
NETWORK: str = 'test.net'
SCHEMA_FILE: str = 'addressbook.json'


class TestCsrIdentity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
        self.network: Network = await Network.create(
            NETWORK, TEST_DIR, 'byoda'
        )
        shutil.copy(
            f'tests/collateral/{SCHEMA_FILE}',
            f'{TEST_DIR}/{SCHEMA_FILE}'
        )
        self.network.roles = [ServerRole.Pod]
        self.original_server: object = getattr(config, 'server', None)
        backend: object = self.network.paths.storage_driver
        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract(SCHEMA_FILE)
        self.service.paths.service_id = self.service.service_id
        await self.service.create_secrets(
            self.network.services_ca, local=True
        )
        config.server = SimpleNamespace(
            network=self.network,
            paths=self.network.paths,
            service=self.service,
            storage_driver=backend,
            member_db=SimpleNamespace(add_meta=AsyncMock()),
            dns_resolver=SimpleNamespace(resolve=lambda name: []),
        )
        config.validated_certs.clear()
        self.request = SimpleNamespace(
            client=SimpleNamespace(host='127.0.0.1')
        )

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.validated_certs.clear()

    async def _member_csr(
        self, member_id: UUID, service_id: int
    ) -> SimpleNamespace:
        secret: MemberSecret = MemberSecret(
            member_id, service_id,
            paths=self.network.paths, network_name=NETWORK,
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        return SimpleNamespace(
            csr=csr.public_bytes(
                serialization.Encoding.PEM
            ).decode('utf-8')
        )

    def _member_auth(
        self, member_id: UUID, service_id: int
    ) -> SimpleNamespace:
        return SimpleNamespace(
            authenticate=AsyncMock(),
            is_authenticated=True,
            auth_source=AuthSource.CERT,
            id_type=IdType.MEMBER,
            member_id=member_id,
            service_id=service_id,
            remote_addr='127.0.0.1',
        )

    async def test_member_csr_other_uuid(self) -> None:
        from svcserver.routers import member as member_router

        csr: SimpleNamespace = await self._member_csr(
            uuid4(), self.service.service_id
        )
        auth: SimpleNamespace = self._member_auth(
            uuid4(), self.service.service_id
        )
        with patch(
            'svcserver.routers.member.CertStore.sign_for_api'
        ) as sign_mock:
            with self.assertRaises(HTTPException) as exc:
                await member_router.post_member(self.request, csr, auth)
        self.assertEqual(exc.exception.status_code, 403)
        sign_mock.assert_not_called()
        config.server.member_db.add_meta.assert_not_called()

    async def test_member_csr_other_service(self) -> None:
        from svcserver.routers import member as member_router

        member_id: UUID = uuid4()
        csr: SimpleNamespace = await self._member_csr(
            member_id, self.service.service_id
        )
        auth: SimpleNamespace = self._member_auth(
            member_id, self.service.service_id + 1
        )
        with patch(
            'svcserver.routers.member.CertStore.sign_for_api'
        ) as sign_mock:
            with self.assertRaises(HTTPException) as exc:
                await member_router.post_member(self.request, csr, auth)
        self.assertEqual(exc.exception.status_code, 403)
        sign_mock.assert_not_called()

    async def test_member_csr_same_identity(self) -> None:
        from svcserver.routers import member as member_router

        member_id: UUID = uuid4()
        csr: SimpleNamespace = await self._member_csr(
            member_id, self.service.service_id
        )
        auth: SimpleNamespace = self._member_auth(
            member_id, self.service.service_id
        )
        response: dict[str, str] = await member_router.post_member(
            self.request, csr, auth
        )
        self.assertIn('signed_cert', response)
        self.assertTrue(response['signed_cert'])
        config.server.member_db.add_meta.assert_awaited_once()

    async def test_app_data_csr_authenticated(self) -> None:
        from svcserver.routers import app as app_router

        app_id: UUID = uuid4()
        auth: SimpleNamespace = SimpleNamespace(
            authenticate=AsyncMock(),
            is_authenticated=True,
            auth_source=AuthSource.CERT,
            id_type=IdType.APP,
            app_id=app_id,
            service_id=self.service.service_id,
            remote_addr='127.0.0.1',
        )
        secret: AppDataSecret = AppDataSecret(
            app_id, self.service.service_id, self.network
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr(
            'localhost'
        )
        model: SimpleNamespace = SimpleNamespace(
            csr=csr.public_bytes(
                serialization.Encoding.PEM
            ).decode('utf-8')
        )
        await app_router.post_app(self.request, model, auth)
        csr_filepath: str = self.service.paths.get(
            Paths.APP_DATA_CSR_FILE, app_id=app_id
        )
        self.assertTrue(
            await self.network.paths.storage_driver.exists(csr_filepath)
        )

        other_id: UUID = uuid4()
        other_secret: AppDataSecret = AppDataSecret(
            other_id, self.service.service_id, self.network
        )
        other_csr: x509.CertificateSigningRequest = \
            await other_secret.create_csr('localhost')
        other_model: SimpleNamespace = SimpleNamespace(
            csr=other_csr.public_bytes(
                serialization.Encoding.PEM
            ).decode('utf-8')
        )
        with self.assertRaises(HTTPException) as exc:
            await app_router.post_app(self.request, other_model, auth)
        self.assertEqual(exc.exception.status_code, 403)
        other_filepath: str = self.service.paths.get(
            Paths.APP_DATA_CSR_FILE, app_id=other_id
        )
        self.assertFalse(
            await self.network.paths.storage_driver.exists(other_filepath)
        )

    async def test_account_csr_other_account(self) -> None:
        from dirserver.routers import account as account_router

        account_id: UUID = uuid4()
        secret: AccountSecret = AccountSecret(
            account_id=account_id, network=self.network
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        self.network.dnsdb = SimpleNamespace(
            lookup_fqdn=AsyncMock(side_effect=KeyError),
            create_update=AsyncMock(),
        )
        config.server.network = self.network
        auth: SimpleNamespace = SimpleNamespace(
            authenticate=AsyncMock(),
            is_authenticated=True,
            auth_source=AuthSource.CERT,
            account_id=uuid4(),
            remote_addr='127.0.0.1',
        )
        model: SimpleNamespace = SimpleNamespace(
            csr=csr.public_bytes(
                serialization.Encoding.PEM
            ).decode('utf-8')
        )
        with self.assertRaises(HTTPException) as exc:
            await account_router.post_account(self.request, model, auth)
        self.assertEqual(exc.exception.status_code, 401)

    async def test_service_csr_other_service(self) -> None:
        from dirserver.routers import service as service_router

        service_id: int = 87654321
        secret: ServiceCaSecret = ServiceCaSecret(
            service_id, self.network
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        self.network.dnsdb = self._dnsdb(None)
        config.server.network = self.network
        auth: SimpleNamespace = SimpleNamespace(
            authenticate=AsyncMock(),
            is_authenticated=True,
            auth_source=AuthSource.CERT,
            id_type=IdType.SERVICE,
            service_id=service_id + 1,
            remote_addr='127.0.0.1',
        )
        model: SimpleNamespace = SimpleNamespace(
            csr=csr.public_bytes(
                serialization.Encoding.PEM
            ).decode('utf-8')
        )
        with self.assertRaises(HTTPException) as exc:
            await service_router.post_service(self.request, model, auth)
        self.assertEqual(exc.exception.status_code, 403)

    def _unauthenticated(self) -> SimpleNamespace:
        return SimpleNamespace(
            authenticate=AsyncMock(),
            is_authenticated=False,
            auth_source=None,
            id_type=None,
            service_id=None,
            remote_addr='127.0.0.1',
        )

    def _dnsdb(self, registered_service_id: int | None) -> SimpleNamespace:
        '''
        A DNS database that has an A record only for the service with
        registered_service_id
        '''

        registered: set[str] = set()
        if registered_service_id is not None:
            registered.add(
                ServiceSecret.create_commonname(registered_service_id, NETWORK)
            )

        async def lookup_fqdn(fqdn: str, record_type: object) -> str:
            if fqdn not in registered:
                raise KeyError(fqdn)
            return '127.0.0.1'

        async def lookup(uuid: object, id_type: IdType, record_type: object,
                         service_id: int | None = None) -> str:
            return await lookup_fqdn(
                ServiceSecret.create_commonname(service_id, NETWORK),
                record_type
            )

        return SimpleNamespace(
            lookup_fqdn=lookup_fqdn, lookup=lookup,
            create_update=AsyncMock(),
        )

    async def _service_ca_csr(self, service_id: int) -> SimpleNamespace:
        secret: ServiceCaSecret = ServiceCaSecret(service_id, self.network)
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        return SimpleNamespace(
            csr=csr.public_bytes(serialization.Encoding.PEM).decode('utf-8')
        )

    async def test_service_csr_unauthenticated_for_registered_service(
        self
    ) -> None:
        '''
        A service with a DNS record can only get a new service CA signed
        when it authenticates with its TLS client cert
        '''

        from dirserver.routers import service as service_router

        service_id: int = 87654322
        self.network.dnsdb = self._dnsdb(service_id)
        config.server.network = self.network
        model: SimpleNamespace = await self._service_ca_csr(service_id)
        with self.assertRaises(HTTPException) as exc:
            await service_router.post_service(
                self.request, model, self._unauthenticated()
            )
        self.assertEqual(exc.exception.status_code, 403)
        self.network.dnsdb.create_update.assert_not_called()

    async def test_service_csr_unauthenticated_for_signed_service_ca(
        self
    ) -> None:
        '''
        A service whose service CA cert the directory server already saved
        can only get a new one signed when it authenticates, also when its
        DNS record is missing
        '''

        from dirserver.routers import service as service_router

        service_id: int = 87654323
        self.network.dnsdb = self._dnsdb(None)
        config.server.network = self.network
        model: SimpleNamespace = await self._service_ca_csr(service_id)
        await service_router.post_service(
            self.request, model, self._unauthenticated()
        )

        other: SimpleNamespace = await self._service_ca_csr(service_id)
        with self.assertRaises(HTTPException) as exc:
            await service_router.post_service(
                self.request, other, self._unauthenticated()
            )
        self.assertEqual(exc.exception.status_code, 403)

    async def test_service_csr_unauthenticated_for_new_service(self) -> None:
        from dirserver.routers import service as service_router

        service_id: int = 87654324
        self.network.dnsdb = self._dnsdb(None)
        config.server.network = self.network
        model: SimpleNamespace = await self._service_ca_csr(service_id)
        result: dict[str, str] = await service_router.post_service(
            self.request, model, self._unauthenticated()
        )
        self.assertIn('BEGIN CERTIFICATE', result['signed_cert'])
        self.network.dnsdb.create_update.assert_called_once()


if __name__ == '__main__':
    unittest.main()
