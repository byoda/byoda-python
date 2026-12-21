#!/usr/bin/env python3

'''
Test cases for certificate validation at secret creation entry points

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import shutil
import tempfile
import unittest

from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4
from urllib.parse import quote
from unittest.mock import AsyncMock
from unittest.mock import patch

from fastapi import HTTPException

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization

from byoda import config
from byoda.datamodel.account import Account
from byoda.datamodel.member import Member
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import CloudType
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.datatypes import ServerType
from byoda.models import CertChainRequestModel
from byoda.requestauth.jwt import JWT
from byoda.requestauth.requestauth import RequestAuth
from byoda.secrets.account_data_secret import AccountDataSecret
from byoda.secrets.app_data_secret import AppDataSecret
from byoda.secrets.cert_validator import CertProfile
from byoda.secrets.cert_validator import CertValidationError
from byoda.secrets.cert_validator import CertValidator
from byoda.secrets.cert_validator import ExpectedIdentity
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.member_secret import MemberSecret
from byoda.secrets.network_data_secret import NetworkDataSecret
from byoda.secrets.networkrootca_secret import NetworkRootCaSecret
from byoda.secrets.service_data_secret import ServiceDataSecret
from byoda.secrets.serviceca_secret import ServiceCaSecret
from byoda.storage.filestorage import FileStorage
from byoda.util.api_client.api_client import HttpMethod
from byoda.util.paths import Paths

TEST_DIR: str = '/tmp/byoda-tests/cert-entry-points'
NETWORK: str = 'test.net'
SERVICE_ID: int = 12345678
SCHEMA_FILE: str = 'addressbook.json'


class TestCertEntryPoints(unittest.IsolatedAsyncioTestCase):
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
        config.server = SimpleNamespace(
            network=self.network,
            paths=self.network.paths,
            document_store=SimpleNamespace(backend=backend),
            local_storage=backend,
            data_store=None,
            cache_store=None,
        )
        config.validated_certs.clear()
        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract(SCHEMA_FILE)
        await self.service.create_secrets(self.network.services_ca,
                                          local=True)

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.validated_certs.clear()

    async def test_cache_hit_skips_path_validation(self) -> None:
        member_id: UUID = uuid4()
        secret: MemberDataSecret = MemberDataSecret(
            member_id, self.service.service_id
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        secret.from_signed_cert(self.service.members_ca.sign_csr(csr))

        calls: list[None] = []
        original = CertValidator.validate

        def counting_validate(
            validator_self: CertValidator, *args: object, **kwargs: object
        ) -> object:
            calls.append(None)
            return original(validator_self, *args, **kwargs)

        with patch.object(
            CertValidator, 'validate', new=counting_validate
        ):
            secret.validate_cached()
            self.assertTrue(secret.validated)
            first_calls: int = len(calls)
            self.assertGreaterEqual(first_calls, 1)

            secret.validated = False
            secret.validate_cached()
            self.assertTrue(secret.validated)
            self.assertEqual(len(calls), first_calls)

    async def test_new_secrets_are_validated(self) -> None:
        self.assertTrue(self.service.data_secret.validated)
        self.service.data_secret.create_shared_key()

        account_id: UUID = uuid4()
        account: Account = Account(account_id, self.network)
        await account.paths.create_account_directory()
        await account.create_secrets(self.network.accounts_ca)
        self.assertTrue(account.tls_secret.validated)
        self.assertTrue(account.data_secret.validated)
        account.data_secret.create_shared_key()

        member_id: UUID = uuid4()
        member: Member = Member(
            self.service.service_id, account, member_id=member_id
        )
        member_secret: MemberDataSecret = await Member._create_secret(
            member, MemberDataSecret, self.service.members_ca
        )
        self.assertTrue(member_secret.validated)
        member_secret.create_shared_key()
        member_tls: MemberSecret = await Member._create_secret(
            member, MemberSecret, self.service.members_ca
        )
        self.assertTrue(member_tls.validated)

    async def _issue_member_data(
        self, member_id: UUID | None = None
    ) -> MemberDataSecret:
        if member_id is None:
            member_id = uuid4()
        secret: MemberDataSecret = MemberDataSecret(
            member_id, self.service.service_id
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        certchain = self.service.members_ca.sign_csr(csr)
        secret.from_signed_cert(certchain)
        return secret

    def _split_cert_chain(
        self, secret: MemberDataSecret
    ) -> tuple[str, str]:
        leaf: str = secret.cert_as_pem().decode('utf-8')
        full: str = secret.certchain_as_pem()
        chain: str = full.replace(leaf, '', 1)
        return leaf, chain

    def _account_and_member(
        self, member_id: UUID | None = None
    ) -> tuple[Account, Member]:
        account: Account = Account(uuid4(), self.network)
        member: Member = Member(
            self.service.service_id, account, member_id=member_id or uuid4()
        )
        return account, member

    async def test_downloads_reject_other_identity(self) -> None:
        other: MemberDataSecret = await self._issue_member_data()
        other_pem: str = other.certchain_as_pem()
        other_fp: str = other.cert.fingerprint(hashes.SHA256()).hex()
        requested_id: UUID = uuid4()
        app_id: UUID = uuid4()

        async def member_data_download() -> None:
            await MemberDataSecret.download(
                requested_id, self.service.service_id, NETWORK
            )

        async def member_download() -> None:
            await MemberSecret.download(
                requested_id, self.service.service_id, NETWORK,
                self.network.paths, '/root-ca.pem',
            )

        async def app_data_download() -> None:
            secret = AppDataSecret(
                app_id, self.service.service_id, self.network
            )
            await secret.download()

        async def app_data_download_cert() -> None:
            secret = AppDataSecret(
                app_id, self.service.service_id, self.network
            )
            await secret.download_cert(fingerprint=other_fp)

        async def service_download_data_secret() -> None:
            service = Service(
                network=self.network, service_id=self.service.service_id
            )
            response = SimpleNamespace(status_code=200, text=other_pem)
            with patch(
                'byoda.datamodel.service.ApiClient.call',
                new=AsyncMock(return_value=response)
            ):
                await service.download_data_secret(save=True)

        async def service_get_csr_signature() -> None:
            service_id: int = 87654321
            service = Service(network=self.network, service_id=service_id)
            secret = ServiceCaSecret(service_id, self.network)
            csr: x509.CertificateSigningRequest = await secret.create_csr()
            payload: dict[str, str] = {
                'signed_cert': self.service.service_ca.certchain_as_pem(),
                'cert_chain': '',
                'network_data_cert_chain':
                    self.network.data_secret.certchain_as_pem(),
            }
            response = SimpleNamespace(
                status_code=201, json=lambda: payload
            )
            with patch(
                'byoda.datamodel.service.RestApiClient.call',
                new=AsyncMock(return_value=response)
            ):
                await service.get_csr_signature(secret, csr, None)

        async def member_download_secret() -> None:
            account, member = self._account_and_member(requested_id)
            response = SimpleNamespace(status_code=200, text=other_pem)
            with patch(
                'byoda.datamodel.member.ApiClient.call',
                new=AsyncMock(return_value=response)
            ):
                await member.download_secret(requested_id)

        async def app_server_jwt_secret() -> None:
            from byoda.servers.app_server import AppServer

            secret = MemberDataSecret(
                requested_id, self.service.service_id
            )
            await secret.storage_driver.write(
                secret.cert_file, other_pem.encode('utf-8')
            )
            fake_self = SimpleNamespace(
                service=SimpleNamespace(
                    service_id=self.service.service_id,
                    network=self.network,
                )
            )
            jwt = SimpleNamespace(
                issuer_id=requested_id,
                service_id=self.service.service_id,
            )
            await AppServer.get_jwt_secret(fake_self, jwt)

        async def service_server_jwt_secret() -> None:
            from byoda.servers.service_server import ServiceServer

            secret = MemberDataSecret(
                requested_id, self.service.service_id
            )
            await secret.storage_driver.write(
                secret.cert_file, other_pem.encode('utf-8')
            )
            config.server.service = SimpleNamespace(
                service_id=self.service.service_id,
                network=self.network,
            )
            jwt = SimpleNamespace(
                issuer_id=requested_id,
                service_id=self.service.service_id,
            )
            await ServiceServer.get_jwt_secret(SimpleNamespace(), jwt)

        async def requestauth_jwt_secret() -> None:
            secret = MemberDataSecret(
                requested_id, self.service.service_id
            )
            await secret.storage_driver.write(
                secret.cert_file, other_pem.encode('utf-8')
            )
            fake_jwt = SimpleNamespace(
                _get_issuer_secret=AsyncMock(return_value=secret),
                service_id=None,
                issuer_type=None,
                issuer_id=None,
            )
            config.server.accepts_jwts = lambda: True
            auth = RequestAuth('127.0.0.1', HttpMethod.GET)
            with patch.object(
                JWT, 'decode', new=AsyncMock(return_value=fake_jwt)
            ):
                # A JWT whose issuer cert fails validation is a client
                # error, not a server error
                try:
                    await auth.authenticate_authorization_header(
                        'bearer token'
                    )
                except HTTPException as exc:
                    self.assertEqual(exc.status_code, 401)
                    self.assertIsInstance(
                        exc.__cause__, CertValidationError
                    )
                    raise exc.__cause__
                except CertValidationError:
                    self.fail('CertValidationError was not mapped to 401')

        cases = {
            'MemberDataSecret.download': member_data_download,
            'MemberSecret.download': member_download,
            'AppDataSecret.download': app_data_download,
            'AppDataSecret.download_cert': app_data_download_cert,
            'Service.download_data_secret': service_download_data_secret,
            'Service.get_csr_signature': service_get_csr_signature,
            'Member.download_secret': member_download_secret,
            'AppServer.get_jwt_secret': app_server_jwt_secret,
            'ServiceServer.get_jwt_secret': service_server_jwt_secret,
            'RequestAuth.authenticate_authorization_header':
                requestauth_jwt_secret,
        }
        for name, case in cases.items():
            with self.subTest(entry_point=name):
                config.validated_certs.clear()
                with patch(
                    'byoda.secrets.secret.Secret.download',
                    new=AsyncMock(return_value=other_pem),
                ):
                    with self.assertRaises(CertValidationError):
                        await case()
                self.assertEqual(len(config.validated_certs), 0)

    async def test_cert_only_load_validates(self) -> None:
        other: MemberDataSecret = await self._issue_member_data()
        other_pem: str = other.certchain_as_pem()
        right_pem: str = self.service.data_secret.certchain_as_pem()

        # Service.load_data_secret
        with self.subTest(site='Service.load_data_secret'):
            service = Service(
                network=self.network, service_id=self.service.service_id
            )
            probe: ServiceDataSecret = ServiceDataSecret(
                self.service.service_id, self.network
            )
            await probe.storage_driver.write(
                probe.cert_file, other_pem.encode('utf-8')
            )
            config.validated_certs.clear()
            with self.assertRaises(CertValidationError):
                await service.load_data_secret(with_private_key=False)
            await probe.storage_driver.write(
                probe.cert_file, right_pem.encode('utf-8')
            )
            service = Service(
                network=self.network, service_id=self.service.service_id
            )
            await service.load_data_secret(with_private_key=False)
            self.assertTrue(service.data_secret.validated)

        # Service.load_secrets cert-only service CA
        with self.subTest(site='Service.load_secrets.service_ca'):
            probe = ServiceCaSecret(self.service.service_id, self.network)
            await probe.storage_driver.write(
                probe.cert_file, other_pem.encode('utf-8')
            )
            service = Service(
                network=self.network, service_id=self.service.service_id
            )
            config.validated_certs.clear()
            with self.assertRaises(CertValidationError):
                await service.load_secrets(with_private_key=False)
            await probe.storage_driver.write(
                probe.cert_file, self.service.service_ca.certchain_as_pem()
                .encode('utf-8')
            )
            service = Service(
                network=self.network, service_id=self.service.service_id
            )
            await service.load_secrets(with_private_key=False)
            self.assertTrue(service.service_ca.validated)

        # Network.load_network_secrets local data secret
        with self.subTest(site='Network.load_network_secrets'):
            with tempfile.TemporaryDirectory() as tmp_dir:
                storage = FileStorage(tmp_dir, CloudType.LOCAL)
                paths = Paths(
                    network=NETWORK, root_directory=tmp_dir, account='pod',
                    storage_driver=storage,
                )
                root = NetworkRootCaSecret(paths=paths)
                await root.storage_driver.write(
                    root.cert_file,
                    self.network.root_ca.cert_as_pem(),
                )
                data_probe = NetworkDataSecret(paths)
                await data_probe.storage_driver.write(
                    data_probe.cert_file, other_pem.encode('utf-8')
                )
                old_server = config.server
                config.server = SimpleNamespace(
                    document_store=SimpleNamespace(backend=storage)
                )
                try:
                    network = Network(
                        {
                            'root_dir': tmp_dir,
                            'private_key_password': 'byoda',
                            'roles': ['client'],
                        },
                        {'network': NETWORK},
                    )
                    config.validated_certs.clear()
                    with self.assertRaises(CertValidationError):
                        await network.load_network_secrets()
                    self.assertEqual(len(config.validated_certs), 0)

                    await data_probe.storage_driver.write(
                        data_probe.cert_file,
                        self.network.data_secret.certchain_as_pem()
                        .encode('utf-8'),
                    )
                    network = Network(
                        {
                            'root_dir': tmp_dir,
                            'private_key_password': 'byoda',
                            'roles': ['client'],
                        },
                        {'network': NETWORK},
                    )
                    await network.load_network_secrets()
                    self.assertTrue(network.data_secret.validated)
                finally:
                    config.server = old_server

        # Server get_jwt_secret cert-only member data load
        for name in ('AppServer', 'ServiceServer'):
            with self.subTest(site=f'{name}.get_jwt_secret'):
                requested_id: UUID = uuid4()
                secret = MemberDataSecret(
                    requested_id, self.service.service_id
                )
                await secret.storage_driver.write(
                    secret.cert_file, other_pem.encode('utf-8')
                )
                jwt = SimpleNamespace(
                    issuer_id=requested_id,
                    service_id=self.service.service_id,
                )
                config.validated_certs.clear()
                if name == 'AppServer':
                    from byoda.servers.app_server import AppServer
                    fake_self = SimpleNamespace(
                        service=SimpleNamespace(
                            service_id=self.service.service_id,
                            network=self.network,
                        )
                    )
                    with self.assertRaises(CertValidationError):
                        await AppServer.get_jwt_secret(fake_self, jwt)
                    right: MemberDataSecret = await self._issue_member_data(
                        requested_id
                    )
                    await secret.storage_driver.write(
                        secret.cert_file, right.certchain_as_pem()
                        .encode('utf-8')
                    )
                    loaded = await AppServer.get_jwt_secret(
                        fake_self, jwt
                    )
                    self.assertTrue(loaded.validated)
                else:
                    from byoda.servers.service_server import ServiceServer
                    config.server.service = SimpleNamespace(
                        service_id=self.service.service_id,
                        network=self.network,
                    )
                    with self.assertRaises(CertValidationError):
                        await ServiceServer.get_jwt_secret(
                            SimpleNamespace(), jwt
                        )
                    right = await self._issue_member_data(requested_id)
                    await secret.storage_driver.write(
                        secret.cert_file, right.certchain_as_pem()
                        .encode('utf-8')
                    )
                    loaded = await ServiceServer.get_jwt_secret(
                        SimpleNamespace(), jwt
                    )
                    self.assertTrue(loaded.validated)

    async def test_register_and_service_cacert_validate(self) -> None:
        other: MemberDataSecret = await self._issue_member_data()
        other_pem: str = other.certchain_as_pem()
        leaf, chain = self._split_cert_chain(other)
        requested_id: UUID = uuid4()
        account, member = self._account_and_member(requested_id)
        secret = MemberDataSecret(requested_id, self.service.service_id)
        payload: dict[str, str] = {
            'signed_cert': leaf,
            'cert_chain': chain,
        }
        response = SimpleNamespace(
            status_code=201, json=lambda: payload
        )
        config.validated_certs.clear()
        with patch(
            'byoda.datamodel.member.RestApiClient.call',
            new=AsyncMock(return_value=response),
        ):
            with self.assertRaises(CertValidationError):
                await member.register(secret)
        self.assertEqual(len(config.validated_certs), 0)

        # load_service_cacert download rejects another identity
        config.server.local_storage = self.network.paths.storage_driver
        member2: Member = Member(
            self.service.service_id, account, member_id=requested_id
        )
        cacert_file: str = member2.paths.get(
            Paths.SERVICE_CA_CERTCHAIN_FILE
        )
        dirpath, filename = \
            self.network.paths.storage_driver.get_full_path(
                cacert_file, create_dir=False
            )
        local_path: str = os.path.join(dirpath, filename)
        try:
            if os.path.exists(local_path):
                os.unlink(local_path)
        except OSError:
            pass
        response = SimpleNamespace(status_code=200, text=other_pem)
        config.validated_certs.clear()
        with patch(
            'byoda.datamodel.member.ApiClient.call',
            new=AsyncMock(return_value=response),
        ):
            with self.assertRaises(CertValidationError):
                await member2.load_service_cacert()
        self.assertEqual(len(config.validated_certs), 0)

        # The right service CA chain validates and is saved
        right_pem: str = self.service.service_ca.certchain_as_pem()
        member3: Member = Member(
            self.service.service_id, account, member_id=requested_id
        )
        response = SimpleNamespace(status_code=200, text=right_pem)
        with patch(
            'byoda.datamodel.member.ApiClient.call',
            new=AsyncMock(return_value=response),
        ):
            await member3.load_service_cacert()
        self.assertTrue(member3.service_ca_certchain.validated)

    async def _issue_member_tls(
        self, member_id: UUID
    ) -> MemberSecret:
        secret: MemberSecret = MemberSecret(
            member_id, self.service.service_id,
            paths=self.network.paths, network_name=NETWORK,
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        secret.from_signed_cert(self.service.members_ca.sign_csr(csr))
        return secret

    def _parse_chain(self, pem: str | bytes) -> list[x509.Certificate]:
        if isinstance(pem, str):
            pem = pem.encode('utf-8')
        return x509.load_pem_x509_certificates(pem)

    def _validate_chain(
        self, certs: list[x509.Certificate], expected: ExpectedIdentity
    ) -> None:
        validator = CertValidator(self.network.root_ca.cert)
        validator.validate(
            certs[0], certs[1:], CertProfile.DATA_LEAF, expected
        )

    async def test_put_member_data_cert_other_member(self) -> None:
        from dirserver.routers import service as service_router
        from svcserver.routers import member as member_router

        other: MemberDataSecret = await self._issue_member_data()
        other_pem: str = other.certchain_as_pem()
        request = SimpleNamespace(
            client=SimpleNamespace(host='127.0.0.1')
        )

        # svcserver PUT member: member A uploads member B's data cert
        with self.subTest(endpoint='svcserver.put_member'):
            member_a_id: UUID = uuid4()
            auth = SimpleNamespace(
                authenticate=AsyncMock(),
                member_id=member_a_id,
                service_id=self.service.service_id,
                remote_addr='127.0.0.1',
            )
            config.server.service = self.service
            config.server.member_db = SimpleNamespace(
                add_meta=AsyncMock()
            )
            self.service.paths.service_id = self.service.service_id
            config.validated_certs.clear()
            with self.assertRaises(HTTPException) as exc:
                await member_router.put_member(
                    request, 1,
                    CertChainRequestModel(certchain=other_pem), auth,
                )
            self.assertEqual(exc.exception.status_code, 403)
            self.assertEqual(len(config.validated_certs), 0)
            member_paths = self.service.paths
            member_cert_file: str = member_paths.get(
                Paths.SERVICE_MEMBER_DATACERT_FILE,
                member_id=member_a_id,
            )
            driver = self.network.paths.storage_driver
            self.assertFalse(await driver.exists(member_cert_file))

        # dirserver PUT service: service uploads another identity's cert
        with self.subTest(endpoint='dirserver.put_service'):
            auth = SimpleNamespace(
                authenticate=AsyncMock(),
                service_id=self.service.service_id,
                remote_addr='127.0.0.1',
            )
            self.network.services[self.service.service_id] = self.service
            config.server.network = self.network
            config.server.network.dnsdb = SimpleNamespace(
                create_update=AsyncMock(),
            )
            config.validated_certs.clear()
            original_secret = self.service.data_secret
            with self.assertRaises(HTTPException) as exc:
                await service_router.put_service(
                    request, self.service.service_id,
                    CertChainRequestModel(certchain=other_pem), auth,
                )
            self.assertEqual(exc.exception.status_code, 403)
            self.assertEqual(len(config.validated_certs), 0)
            self.assertIs(self.service.data_secret, original_secret)
            self.assertEqual(
                self.service.data_secret.certchain_as_pem(),
                original_secret.certchain_as_pem(),
            )

    async def test_chain_endpoints_return_intermediates(self) -> None:
        from dirserver.routers import account as account_router
        from dirserver.routers import service as service_router
        from svcserver.routers import member as member_router

        request = SimpleNamespace(
            client=SimpleNamespace(host='127.0.0.1')
        )
        network_expected = ExpectedIdentity(
            id_type=IdType.NETWORK_DATA, network=NETWORK
        )

        # dirserver POST service returns network data cert chain
        with self.subTest(endpoint='dirserver.post_service'):
            new_service_id: int = 87654321
            service_ca: ServiceCaSecret = ServiceCaSecret(
                new_service_id, self.network
            )
            csr: x509.CertificateSigningRequest = await service_ca.create_csr()
            dnsdb = SimpleNamespace(
                lookup=AsyncMock(side_effect=KeyError),
                lookup_fqdn=AsyncMock(side_effect=KeyError),
                create_update=AsyncMock(),
            )
            self.network.dnsdb = dnsdb
            config.server.network = self.network
            auth = SimpleNamespace(
                is_authenticated=False, remote_addr='127.0.0.1'
            )
            response = await service_router.post_service(
                request,
                SimpleNamespace(
                    csr=csr.public_bytes(
                        serialization.Encoding.PEM
                    ).decode('utf-8')
                ),
                auth,
            )
            data_certs = self._parse_chain(
                response['network_data_cert_chain']
            )
            self.assertEqual(len(data_certs), 1)
            self._validate_chain(data_certs, network_expected)

        # dirserver POST account returns account data and network data
        with self.subTest(endpoint='dirserver.post_account'):
            account_id: UUID = uuid4()
            account_data = AccountDataSecret(
                account_id=account_id, network=self.network
            )
            csr = await account_data.create_csr()
            dnsdb = SimpleNamespace(
                lookup=AsyncMock(side_effect=KeyError),
                lookup_fqdn=AsyncMock(side_effect=KeyError),
                create_update=AsyncMock(),
            )
            self.network.dnsdb = dnsdb
            config.server.network = self.network
            auth = SimpleNamespace(
                authenticate=AsyncMock(),
                is_authenticated=False,
                remote_addr='127.0.0.1',
            )
            response = await account_router.post_account(
                request,
                SimpleNamespace(
                    csr=csr.public_bytes(
                        serialization.Encoding.PEM
                    ).decode('utf-8')
                ),
                auth,
            )
            signed = self._parse_chain(
                response['signed_cert'] + response['cert_chain']
            )
            self.assertEqual(len(signed), 2)
            self._validate_chain(signed, ExpectedIdentity(
                id_type=IdType.ACCOUNT_DATA, network=NETWORK,
                entity_id=account_id,
            ))
            data_certs = self._parse_chain(
                response['network_data_cert_chain']
            )
            self.assertEqual(len(data_certs), 1)
            self._validate_chain(data_certs, network_expected)

        # svcserver POST member returns member data and service data
        with self.subTest(endpoint='svcserver.post_member'):
            member_id: UUID = uuid4()
            member_data = MemberDataSecret(
                member_id, self.service.service_id
            )
            csr = await member_data.create_csr()
            config.server.network = self.network
            config.server.service = self.service
            config.server.member_db = SimpleNamespace(
                add_meta=AsyncMock()
            )
            config.server.dns_resolver = SimpleNamespace(
                resolve=lambda name: []
            )
            auth = SimpleNamespace(
                authenticate=AsyncMock(),
                is_authenticated=False,
                remote_addr='127.0.0.1',
            )
            response = await member_router.post_member(
                request,
                SimpleNamespace(
                    csr=csr.public_bytes(
                        serialization.Encoding.PEM
                    ).decode('utf-8')
                ),
                auth,
            )
            member_chain = self._parse_chain(
                response['signed_cert'] + response['cert_chain']
            )
            self.assertEqual(len(member_chain), 4)
            self._validate_chain(member_chain, ExpectedIdentity(
                id_type=IdType.MEMBER_DATA, network=NETWORK,
                entity_id=member_id,
                service_id=self.service.service_id,
            ))
            service_data_chain = self._parse_chain(
                response['service_data_cert_chain']
            )
            self.assertEqual(len(service_data_chain), 3)
            self._validate_chain(service_data_chain, ExpectedIdentity(
                id_type=IdType.SERVICE_DATA, network=NETWORK,
                service_id=self.service.service_id,
            ))

    async def test_requestauth_uses_tls_profile(self) -> None:
        member_id: UUID = uuid4()
        member_tls: MemberSecret = await self._issue_member_tls(member_id)
        member_data: MemberDataSecret = await self._issue_member_data(
            member_id
        )
        intermediates: list[x509.Certificate] = [
            self.service.members_ca.cert,
            *self.service.members_ca.cert_chain,
        ]
        config.server.server_type = ServerType.POD

        def make_auth(
            cert: MemberSecret | MemberDataSecret,
            id_type: IdType,
        ) -> RequestAuth:
            auth: RequestAuth = RequestAuth('127.0.0.1', HttpMethod.GET)
            auth.client_cert = quote(
                cert.cert_as_pem().decode('utf-8'), safe=''
            )
            auth.client_cn = cert.common_name
            auth.issuing_ca_cn = self.service.members_ca.common_name
            auth.id_type = id_type
            auth.id = member_id
            auth.member_id = member_id
            auth.service_id = self.service.service_id
            return auth

        auth_tls: RequestAuth = make_auth(member_tls, IdType.MEMBER)
        auth_tls._verify_pod_client_certchain(
            intermediates, 'member'
        )

        auth_data: RequestAuth = make_auth(
            member_data, IdType.MEMBER_DATA
        )
        with self.assertRaises(HTTPException) as exc:
            auth_data._verify_pod_client_certchain(
                intermediates, 'member'
            )
        self.assertEqual(exc.exception.status_code, 403)


if __name__ == '__main__':
    unittest.main()
