#!/usr/bin/env python3

'''
Test cases for certificate validation at secret creation entry points

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import shutil
import unittest

from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4
from unittest.mock import patch

from cryptography import x509

from byoda import config
from byoda.datamodel.account import Account
from byoda.datamodel.member import Member
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import ServerRole
from byoda.secrets.cert_validator import CertValidator
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.member_secret import MemberSecret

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
            document_store=SimpleNamespace(backend=backend),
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


if __name__ == '__main__':
    unittest.main()
