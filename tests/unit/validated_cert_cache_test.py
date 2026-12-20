#!/usr/bin/env python3

'''
Test cases for the bounded cache of validated certificates

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import gc
import shutil
import tracemalloc
import unittest

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PublicKey
from cryptography.x509.oid import NameOID

from byoda import config
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.secrets import altsig
from byoda.secrets.cert_validator import CertProfile
from byoda.secrets.cert_validator import ExpectedIdentity
from byoda.secrets.data_secret import DataSecret
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.secret import UnvalidatedSecretError
from byoda.secrets.validated_cert_cache import ValidatedCertCache

TEST_DIR: str = '/tmp/byoda-tests/validated-cert-cache'
NETWORK: str = 'test.net'
SERVICE_ID: int = 12345678
MAX_MEMORY_BYTES: int = 100 * 1024 * 1024
MEMORY_ENTRIES: int = 10_000


class TestValidatedCertCache(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
        self.network: Network = await Network.create(
            NETWORK, TEST_DIR, 'byoda'
        )
        self.network.roles = [ServerRole.Pod]
        self.original_server: object = getattr(config, 'server', None)
        config.server = SimpleNamespace(network=self.network)
        self.service: Service = Service(
            network=self.network, service_id=SERVICE_ID
        )
        self.service.name = 'service1'
        self.service.paths.service_id = SERVICE_ID
        await self.service.create_secrets(self.network.services_ca, True)
        self.chain: list[x509.Certificate] = [
            self.service.members_ca.cert,
            self.service.service_ca.cert,
            self.network.services_ca.cert,
        ]

    async def asyncTearDown(self) -> None:
        config.server = self.original_server

    def _expected(self, member_id: UUID) -> ExpectedIdentity:
        return ExpectedIdentity(
            IdType.MEMBER_DATA, NETWORK, entity_id=member_id,
            service_id=SERVICE_ID,
        )

    def _issue_leaf(
        self,
        member_id: UUID,
        serial: int = 1,
        subject_ec_key: EllipticCurvePrivateKey | None = None,
        subject_mldsa_pub: MLDSA65PublicKey | None = None,
        now: datetime | None = None,
    ) -> x509.Certificate:
        if subject_ec_key is None:
            subject_ec_key = ec.generate_private_key(ec.SECP256R1())
        if subject_mldsa_pub is None:
            subject_mldsa_pub = MLDSA65PrivateKey.generate().public_key()
        if now is None:
            now = datetime.now(tz=UTC)

        common_name: str = MemberDataSecret.create_commonname(
            member_id, SERVICE_ID, NETWORK
        )
        subject: x509.Name = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, common_name)
        ])
        members_ca = self.service.members_ca
        issuer_ski: x509.SubjectKeyIdentifier = \
            members_ca.cert.extensions.get_extension_for_class(
                x509.SubjectKeyIdentifier
            ).value
        ski: x509.SubjectKeyIdentifier = \
            x509.SubjectKeyIdentifier.from_public_key(
                subject_ec_key.public_key()
            )
        aki: x509.AuthorityKeyIdentifier = \
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                issuer_ski
            )
        builder: x509.CertificateBuilder = x509.CertificateBuilder(
        ).subject_name(
            subject
        ).issuer_name(
            members_ca.cert.subject
        ).public_key(
            subject_ec_key.public_key()
        ).serial_number(
            serial
        ).not_valid_before(
            now - timedelta(days=1)
        ).not_valid_after(
            now + timedelta(days=30)
        ).add_extension(
            x509.SubjectAlternativeName([x509.DNSName(common_name)]),
            critical=False,
        ).add_extension(
            x509.BasicConstraints(ca=False, path_length=None),
            critical=True,
        ).add_extension(
            x509.KeyUsage(**DataSecret._KEY_USAGE_CONSTRAINTS),
            critical=True,
        ).add_extension(
            x509.ExtendedKeyUsage(DataSecret._EXTENDED_KEY_USAGE),
            critical=False,
        ).add_extension(
            ski, critical=False
        ).add_extension(
            aki, critical=False
        )
        return altsig.sign_hybrid_certificate(
            builder, subject_mldsa_pub, members_ca.private_key,
            members_ca.mldsa_private_key,
        )

    def _put(
        self,
        cache: ValidatedCertCache,
        member_id: UUID,
        leaf: x509.Certificate,
        chain: list[x509.Certificate] | None = None,
        not_after: datetime | None = None,
    ) -> tuple[bytes, ExpectedIdentity]:
        fingerprint: bytes = leaf.fingerprint(hashes.SHA256())
        expected: ExpectedIdentity = self._expected(member_id)
        if chain is None:
            chain = self.chain
        if not_after is None:
            not_after = leaf.not_valid_after_utc
        cache.put(
            fingerprint, CertProfile.DATA_LEAF, expected, leaf,
            list(chain), not_after,
        )
        return fingerprint, expected

    def test_hit_same_identity(self) -> None:
        member_id: UUID = uuid4()
        leaf: x509.Certificate = self._issue_leaf(member_id, serial=1)
        cache: ValidatedCertCache = ValidatedCertCache()
        fingerprint, expected = self._put(cache, member_id, leaf)

        hit = cache.get(fingerprint, CertProfile.DATA_LEAF, expected)
        self.assertIsNotNone(hit)
        hit_leaf, hit_chain = hit
        self.assertIs(hit_leaf, leaf)
        self.assertEqual(len(hit_chain), len(self.chain))
        for index, cert in enumerate(self.chain):
            self.assertIs(hit_chain[index], cert)

    def test_miss_other_identity(self) -> None:
        member_id: UUID = uuid4()
        other_member_id: UUID = uuid4()
        leaf: x509.Certificate = self._issue_leaf(member_id, serial=1)
        cache: ValidatedCertCache = ValidatedCertCache()
        fingerprint, expected = self._put(cache, member_id, leaf)

        other = self._expected(other_member_id)
        self.assertIsNone(
            cache.get(fingerprint, CertProfile.DATA_LEAF, other)
        )
        self.assertIsNone(
            cache.get(fingerprint, CertProfile.TLS_LEAF, expected)
        )
        self.assertIsNotNone(
            cache.get(fingerprint, CertProfile.DATA_LEAF, expected)
        )

    def test_expired_entry_removed(self) -> None:
        member_id: UUID = uuid4()
        leaf: x509.Certificate = self._issue_leaf(member_id, serial=1)
        cache: ValidatedCertCache = ValidatedCertCache()
        now: datetime = datetime.now(tz=UTC)
        not_after: datetime = now + timedelta(days=1)
        fingerprint, expected = self._put(
            cache, member_id, leaf, not_after=not_after
        )

        self.assertIsNotNone(
            cache.get(fingerprint, CertProfile.DATA_LEAF, expected, now)
        )
        later: datetime = not_after + timedelta(seconds=1)
        self.assertIsNone(
            cache.get(
                fingerprint, CertProfile.DATA_LEAF, expected, later
            )
        )
        self.assertEqual(len(cache), 0)
        self.assertEqual(cache.intermediate_count, 0)

    def test_lru_eviction(self) -> None:
        cache: ValidatedCertCache = ValidatedCertCache(max_entries=2)
        member_ids: list[UUID] = [uuid4(), uuid4(), uuid4()]
        leaves: list[x509.Certificate] = [
            self._issue_leaf(member_id, serial=index + 1)
            for index, member_id in enumerate(member_ids)
        ]
        fp_a, expected_a = self._put(cache, member_ids[0], leaves[0])
        fp_b, expected_b = self._put(cache, member_ids[1], leaves[1])
        fp_c: bytes = leaves[2].fingerprint(hashes.SHA256())
        expected_c: ExpectedIdentity = self._expected(member_ids[2])

        self.assertIsNotNone(
            cache.get(fp_a, CertProfile.DATA_LEAF, expected_a)
        )
        cache.put(
            fp_c, CertProfile.DATA_LEAF, expected_c, leaves[2],
            list(self.chain), leaves[2].not_valid_after_utc,
        )
        self.assertIsNotNone(
            cache.get(fp_a, CertProfile.DATA_LEAF, expected_a)
        )
        self.assertIsNone(
            cache.get(fp_b, CertProfile.DATA_LEAF, expected_b)
        )
        self.assertIsNotNone(
            cache.get(fp_c, CertProfile.DATA_LEAF, expected_c)
        )

    def test_put_rejects_mismatched_fingerprint(self) -> None:
        cache: ValidatedCertCache = ValidatedCertCache()
        member_ids: list[UUID] = [uuid4(), uuid4()]
        leaf_a: x509.Certificate = self._issue_leaf(member_ids[0], serial=1)
        leaf_b: x509.Certificate = self._issue_leaf(member_ids[1], serial=2)
        with self.assertRaises(ValueError):
            cache.put(
                leaf_a.fingerprint(hashes.SHA256()), CertProfile.DATA_LEAF,
                self._expected(member_ids[1]), leaf_b, list(self.chain),
                leaf_b.not_valid_after_utc,
            )
        self.assertEqual(len(cache), 0)

    def test_intermediates_shared(self) -> None:
        cache: ValidatedCertCache = ValidatedCertCache()
        member_a: UUID = uuid4()
        member_b: UUID = uuid4()
        leaf_a: x509.Certificate = self._issue_leaf(member_a, serial=1)
        leaf_b: x509.Certificate = self._issue_leaf(member_b, serial=2)
        fingerprint_a, expected_a = self._put(cache, member_a, leaf_a)
        fingerprint_b, expected_b = self._put(cache, member_b, leaf_b)

        hit_a = cache.get(
            fingerprint_a, CertProfile.DATA_LEAF, expected_a
        )
        hit_b = cache.get(
            fingerprint_b, CertProfile.DATA_LEAF, expected_b
        )
        self.assertIsNotNone(hit_a)
        self.assertIsNotNone(hit_b)
        chain_a: list[x509.Certificate] = hit_a[1]
        chain_b: list[x509.Certificate] = hit_b[1]
        for index, cert in enumerate(self.chain):
            self.assertIs(chain_a[index], cert)
            self.assertIs(chain_b[index], cert)
            self.assertIs(chain_a[index], chain_b[index])
        self.assertEqual(cache.intermediate_count, len(self.chain))

        cache.clear()
        self.assertEqual(cache.intermediate_count, 0)

    def test_intermediates_removed_when_unreferenced(self) -> None:
        cache: ValidatedCertCache = ValidatedCertCache(max_entries=1)
        member_a: UUID = uuid4()
        member_b: UUID = uuid4()
        leaf_a: x509.Certificate = self._issue_leaf(member_a, serial=1)
        leaf_b: x509.Certificate = self._issue_leaf(member_b, serial=2)
        fingerprint_a, expected_a = self._put(cache, member_a, leaf_a)
        self._put(cache, member_b, leaf_b)

        self.assertIsNone(
            cache.get(fingerprint_a, CertProfile.DATA_LEAF, expected_a)
        )
        self.assertEqual(cache.intermediate_count, len(self.chain))

        cache.clear()
        self.assertEqual(cache.intermediate_count, 0)
        self.assertEqual(len(cache), 0)

    def test_default_bound_memory(self) -> None:
        cache: ValidatedCertCache = ValidatedCertCache()
        self.assertEqual(cache.max_entries, MEMORY_ENTRIES)

        subject_ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        subject_mldsa_pub: MLDSA65PublicKey = \
            MLDSA65PrivateKey.generate().public_key()
        now: datetime = datetime.now(tz=UTC)
        members_ca = self.service.members_ca
        not_valid_before: datetime = now - timedelta(days=1)
        not_valid_after: datetime = now + timedelta(days=30)

        gc_was_enabled: bool = gc.isenabled()
        gc.collect()
        gc.disable()
        # The alternative extensions make the leaf about 6 KB, as in
        # production; extra leaf extensions would add about 5 s under
        # tracemalloc to the 10,000-entry fill.
        tracemalloc.start()
        try:
            for index in range(MEMORY_ENTRIES):
                member_id: UUID = UUID(int=index + 1)
                common_name: str = MemberDataSecret.create_commonname(
                    member_id, SERVICE_ID, NETWORK
                )
                subject: x509.Name = x509.Name([
                    x509.NameAttribute(
                        NameOID.COMMON_NAME, common_name
                    )
                ])
                builder: x509.CertificateBuilder = x509.CertificateBuilder(
                ).subject_name(
                    subject
                ).issuer_name(
                    members_ca.cert.subject
                ).public_key(
                    subject_ec_key.public_key()
                ).serial_number(
                    index + 1
                ).not_valid_before(
                    not_valid_before
                ).not_valid_after(
                    not_valid_after
                )
                leaf: x509.Certificate = altsig.sign_hybrid_certificate(
                    builder, subject_mldsa_pub, members_ca.private_key,
                    members_ca.mldsa_private_key,
                )
                fingerprint: bytes = leaf.fingerprint(hashes.SHA256())
                expected: ExpectedIdentity = self._expected(member_id)
                cache.put(
                    fingerprint, CertProfile.DATA_LEAF, expected, leaf,
                    list(self.chain), leaf.not_valid_after_utc,
                )
            if gc_was_enabled:
                gc.enable()
                gc.collect()
            current, _peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            if gc_was_enabled:
                gc.enable()

        self.assertEqual(len(cache), MEMORY_ENTRIES)
        self.assertEqual(cache.intermediate_count, len(self.chain))
        self.assertLess(current, MAX_MEMORY_BYTES)

    def test_from_string_is_unvalidated(self) -> None:
        member_id: UUID = uuid4()
        leaf: x509.Certificate = self._issue_leaf(member_id, serial=1)
        secret: MemberDataSecret = MemberDataSecret(
            member_id, SERVICE_ID
        )
        secret.validated = True
        secret.from_string(
            leaf.public_bytes(serialization.Encoding.PEM).decode('utf-8')
        )
        self.assertFalse(secret.validated)

    async def test_load_without_private_key_is_unvalidated(self) -> None:
        member_id: UUID = uuid4()
        leaf: x509.Certificate = self._issue_leaf(member_id, serial=1)
        writer: MemberDataSecret = MemberDataSecret(
            member_id, SERVICE_ID
        )
        await writer.storage_driver.write(
            writer.cert_file, leaf.public_bytes(serialization.Encoding.PEM)
        )

        secret: MemberDataSecret = MemberDataSecret(
            member_id, SERVICE_ID
        )
        secret.validated = True
        await secret.load(with_private_key=False)
        self.assertFalse(secret.validated)

    def test_unvalidated_secret_error(self) -> None:
        self.assertTrue(issubclass(UnvalidatedSecretError, ValueError))
        with self.assertRaises(UnvalidatedSecretError):
            raise UnvalidatedSecretError('not validated')


if __name__ == '__main__':
    unittest.main()
