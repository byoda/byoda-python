#!/usr/bin/env python3

'''
Test cases for hybrid private key bundles and secrets

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import re
import tempfile
import unittest

from unittest.mock import MagicMock

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PrivateKey
from cryptography.x509.oid import NameOID

from byoda import config

from byoda.datatypes import CloudType
from byoda.secrets.altsig import sign_hybrid_certificate
from byoda.secrets.data_secret import DataSecret
from byoda.secrets.key_bundle import KeyBundle
from byoda.secrets.key_bundle import KeyBundleError
from byoda.secrets.member_secret import MemberSecret
from byoda.secrets.networkrootca_secret import NetworkRootCaSecret
from byoda.storage.filestorage import FileMode
from byoda.storage.filestorage import FileStorage
from byoda.util.paths import Paths

PEM_BLOCK: re.Pattern[str] = re.compile(
    rb'-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----',
    re.DOTALL,
)
NETWORK: str = 'test.net'
SERVICE_ID: int = 1234


def _pem_blocks(data: bytes) -> list[bytes]:
    return PEM_BLOCK.findall(data)


def _public_der(key: object) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _name(common_name: str) -> x509.Name:
    return x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name)
    ])


def _hybrid_cert(
    common_name: str,
    ec_key: EllipticCurvePrivateKey,
    mldsa_key: MLDSA65PrivateKey,
    issuer_ec_key: EllipticCurvePrivateKey | None = None,
    issuer_mldsa_key: MLDSA65PrivateKey | None = None,
    issuer_name: str | None = None,
    not_before: datetime | None = None,
    not_after: datetime | None = None,
    ca: bool = False,
) -> x509.Certificate:
    now: datetime = datetime.now(tz=UTC)
    if issuer_ec_key is None:
        issuer_ec_key = ec_key
    if issuer_mldsa_key is None:
        issuer_mldsa_key = mldsa_key
    if issuer_name is None:
        issuer_name = common_name
    if not_before is None:
        not_before = now - timedelta(days=1)
    if not_after is None:
        not_after = now + timedelta(days=30)

    builder: x509.CertificateBuilder = x509.CertificateBuilder(
    ).subject_name(
        _name(common_name)
    ).issuer_name(
        _name(issuer_name)
    ).public_key(
        ec_key.public_key()
    ).serial_number(
        x509.random_serial_number()
    ).not_valid_before(
        not_before
    ).not_valid_after(
        not_after
    ).add_extension(
        x509.BasicConstraints(ca=ca, path_length=None), critical=True
    ).add_extension(
        x509.SubjectKeyIdentifier.from_public_key(ec_key.public_key()),
        critical=False,
    ).add_extension(
        x509.KeyUsage(
            digital_signature=True,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=ca,
            crl_sign=ca,
            encipher_only=False,
            decipher_only=False,
        ),
        critical=True,
    )
    return sign_hybrid_certificate(
        builder, mldsa_key.public_key(), issuer_ec_key, issuer_mldsa_key
    )


def _paths(tmp_dir: str) -> Paths:
    storage: FileStorage = FileStorage(tmp_dir, CloudType.LOCAL)
    return Paths(
        network=NETWORK, root_directory=tmp_dir, account='pod',
        storage_driver=storage,
    )


class TestKeyBundle(unittest.IsolatedAsyncioTestCase):
    def test_round_trip_all_keys(self) -> None:
        ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        mldsa_key: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        mlkem_key: MLKEM768PrivateKey = MLKEM768PrivateKey.generate()
        bundle: KeyBundle = KeyBundle(
            ec=ec_key, mldsa=mldsa_key, mlkem=mlkem_key
        )

        data: bytes = bundle.to_pem('secret-password')
        blocks: list[bytes] = _pem_blocks(data)
        self.assertEqual(len(blocks), 3)

        block_keys: list[object] = [
            serialization.load_pem_private_key(
                block, password=b'secret-password'
            )
            for block in blocks
        ]
        self.assertIsInstance(
            block_keys[0], EllipticCurvePrivateKey
        )
        self.assertIsInstance(block_keys[1], MLDSA65PrivateKey)
        self.assertIsInstance(block_keys[2], MLKEM768PrivateKey)

        loaded: KeyBundle = KeyBundle.from_pem(
            data, 'secret-password', expect_mldsa=True,
            expect_mlkem=True, name='all-keys',
        )
        self.assertEqual(_public_der(loaded.ec), _public_der(ec_key))
        self.assertEqual(_public_der(loaded.mldsa), _public_der(mldsa_key))
        self.assertEqual(_public_der(loaded.mlkem), _public_der(mlkem_key))

    async def test_round_trip_ec_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            paths: Paths = _paths(tmp_dir)
            member_id = uuid4()
            common_name: str = MemberSecret.create_commonname(
                member_id, SERVICE_ID, NETWORK
            )
            secret = MemberSecret(
                member_id, SERVICE_ID, paths=paths, network_name=NETWORK
            )
            secret.common_name = common_name
            secret.private_key = secret.generate_private_key()
            self.assertIsNone(secret.mldsa_private_key)
            self.assertIsNone(secret.mlkem_private_key)
            secret.create_selfsigned_cert(expire=30)
            await secret.save(password='secret-password')

            data: bytes = await paths.storage_driver.read(
                secret.private_key_file, file_mode=FileMode.BINARY
            )
            self.assertEqual(len(_pem_blocks(data)), 1)

            loaded = MemberSecret(
                member_id, SERVICE_ID, paths=paths, network_name=NETWORK
            )
            await loaded.load(
                with_private_key=True, password='secret-password'
            )
            self.assertIsInstance(
                loaded.private_key, EllipticCurvePrivateKey
            )
            self.assertIsNone(loaded.mldsa_private_key)
            self.assertIsNone(loaded.mlkem_private_key)

    def test_missing_mldsa_names_secret(self) -> None:
        ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        data: bytes = KeyBundle(
            ec=ec_key, mldsa=None, mlkem=None
        ).to_pem('secret-password')

        with self.assertRaises(KeyBundleError) as context:
            KeyBundle.from_pem(
                data, 'secret-password', expect_mldsa=True,
                expect_mlkem=False, name='member-data',
            )

        message: str = str(context.exception)
        self.assertIn('member-data', message)
        self.assertIn('ML-DSA', message)

    def test_extra_key_rejected(self) -> None:
        ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        mlkem_key: MLKEM768PrivateKey = MLKEM768PrivateKey.generate()
        data: bytes = KeyBundle(
            ec=ec_key, mldsa=None, mlkem=mlkem_key
        ).to_pem('secret-password')

        with self.assertRaises(KeyBundleError) as context:
            KeyBundle.from_pem(
                data, 'secret-password', expect_mldsa=False,
                expect_mlkem=False, name='tls-secret',
            )

        message: str = str(context.exception)
        self.assertIn('tls-secret', message)
        self.assertIn('ML-KEM', message)

    def test_wrong_password_rejected(self) -> None:
        bundle: KeyBundle = KeyBundle(
            ec=ec.generate_private_key(ec.SECP256R1()),
            mldsa=MLDSA65PrivateKey.generate(),
            mlkem=MLKEM768PrivateKey.generate(),
        )
        data: bytes = bundle.to_pem('right-password')

        with self.assertRaises(KeyBundleError) as context:
            KeyBundle.from_pem(
                data, 'wrong-password', expect_mldsa=True,
                expect_mlkem=True, name='protected-secret',
            )

        self.assertIn('protected-secret', str(context.exception))


class TestHybridSecret(unittest.IsolatedAsyncioTestCase):
    def _new_data_secret(
        self, tmp_dir: str, common_name: str = 'data.test.net'
    ) -> DataSecret:
        storage: FileStorage = FileStorage(tmp_dir, CloudType.LOCAL)
        secret = DataSecret('data.pem', 'data.key', storage)
        secret.private_key = secret.generate_private_key()
        secret.common_name = common_name
        return secret

    async def test_saved_key_file_is_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret: DataSecret = self._new_data_secret(tmp_dir)
            await secret.save_private_key(password='secret-password')
            mode: int = os.stat(
                os.path.join(tmp_dir, 'data.key')
            ).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_tmp_key_file_is_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret: DataSecret = self._new_data_secret(tmp_dir)
            filepath: str = os.path.join(tmp_dir, 'tmp', 'tls.key')
            secret.save_tmp_private_key(filepath)
            self.assertEqual(os.stat(filepath).st_mode & 0o777, 0o600)

            # An existing, readable copy is made owner-only as well
            os.chmod(filepath, 0o644)
            secret.save_tmp_private_key(filepath)
            self.assertEqual(os.stat(filepath).st_mode & 0o777, 0o600)

    def test_fingerprint_computed_once_per_cert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret: DataSecret = self._new_data_secret(tmp_dir)
            cert = _hybrid_cert(
                secret.common_name, secret.private_key,
                secret.mldsa_private_key,
            )
            wrapped = MagicMock(wraps=cert)
            secret.cert = wrapped
            first: bytes = secret.fingerprint()
            self.assertEqual(secret.fingerprint(), first)
            self.assertEqual(first, cert.fingerprint(hashes.SHA256()))
            self.assertEqual(wrapped.fingerprint.call_count, 1)

            # A new certificate gets its own fingerprint
            other = _hybrid_cert(
                'other.test.net', secret.private_key,
                secret.mldsa_private_key,
            )
            secret.cert = other
            self.assertEqual(
                secret.fingerprint(), other.fingerprint(hashes.SHA256())
            )

    async def test_secret_save_load_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret: DataSecret = self._new_data_secret(tmp_dir)
            self.assertIsNotNone(secret.mldsa_private_key)
            self.assertIsNotNone(secret.mlkem_private_key)
            secret.cert = _hybrid_cert(
                secret.common_name, secret.private_key,
                secret.mldsa_private_key,
            )
            await secret.save(password='secret-password')

            loaded: DataSecret = DataSecret(
                'data.pem', 'data.key', secret.storage_driver
            )
            await loaded.load(
                with_private_key=True, password='secret-password'
            )
            self.assertIsInstance(
                loaded.private_key, EllipticCurvePrivateKey
            )
            self.assertIsInstance(loaded.mldsa_private_key, MLDSA65PrivateKey)
            self.assertIsInstance(loaded.mlkem_private_key, MLKEM768PrivateKey)
            self.assertEqual(
                _public_der(loaded.private_key),
                _public_der(secret.private_key),
            )
            self.assertEqual(
                _public_der(loaded.mldsa_private_key),
                _public_der(secret.mldsa_private_key),
            )
            self.assertEqual(
                _public_der(loaded.mlkem_private_key),
                _public_der(secret.mlkem_private_key),
            )
            self.assertFalse(loaded.validated)

            wrong_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
            bad_bundle: bytes = KeyBundle(
                ec=secret.private_key, mldsa=wrong_mldsa,
                mlkem=secret.mlkem_private_key,
            ).to_pem('secret-password')
            await secret.storage_driver.write(
                secret.private_key_file, bad_bundle,
                file_mode=FileMode.BINARY,
            )

            mismatched: DataSecret = DataSecret(
                'data.pem', 'data.key', secret.storage_driver
            )
            with self.assertRaises(KeyBundleError) as context:
                await mismatched.load(
                    with_private_key=True, password='secret-password'
                )
            message: str = str(context.exception)
            self.assertIn('subjectAltPublicKeyInfo', message)

    async def test_cert_only_load_needs_no_key_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage: FileStorage = FileStorage(tmp_dir, CloudType.LOCAL)
            ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
                ec.SECP256R1()
            )
            mldsa_key: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
            cert: x509.Certificate = _hybrid_cert(
                'data.test.net', ec_key, mldsa_key
            )
            await storage.write(
                'cert.pem',
                cert.public_bytes(serialization.Encoding.PEM),
                file_mode=FileMode.BINARY,
            )
            self.assertFalse(await storage.exists('key.pem'))

            secret = DataSecret('cert.pem', 'key.pem', storage)
            await secret.load(with_private_key=False)

            self.assertIsNotNone(secret.cert)
            self.assertIsNone(secret.private_key)
            self.assertIsNone(secret.mldsa_private_key)
            self.assertIsNone(secret.mlkem_private_key)
            self.assertFalse(secret.validated)

    async def test_matching_keys_do_not_validate(self) -> None:
        now: datetime = datetime.now(tz=UTC)
        cases: dict[str, tuple[datetime, datetime, bool]] = {
            'current': (
                now - timedelta(days=1), now + timedelta(days=30), False
            ),
            'expired': (
                now - timedelta(days=10), now - timedelta(days=1), False
            ),
            'unrelated-root': (
                now - timedelta(days=1), now + timedelta(days=30), True
            ),
        }
        for name, (not_before, not_after, unrelated) in cases.items():
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp_dir:
                    secret: DataSecret = self._new_data_secret(tmp_dir)
                    issuer_ec = secret.private_key
                    issuer_mldsa = secret.mldsa_private_key
                    issuer_name = secret.common_name
                    if unrelated:
                        issuer_ec = ec.generate_private_key(
                            ec.SECP256R1()
                        )
                        issuer_mldsa = MLDSA65PrivateKey.generate()
                        issuer_name = 'root-ca.test.net'
                    secret.cert = _hybrid_cert(
                        secret.common_name, secret.private_key,
                        secret.mldsa_private_key,
                        issuer_ec_key=issuer_ec,
                        issuer_mldsa_key=issuer_mldsa,
                        issuer_name=issuer_name,
                        not_before=not_before,
                        not_after=not_after,
                    )
                    await secret.save(password='secret-password')

                    loaded: DataSecret = DataSecret(
                        'data.pem', 'data.key', secret.storage_driver
                    )
                    await loaded.load(
                        with_private_key=True,
                        password='secret-password',
                    )
                    self.assertIsNotNone(loaded.mldsa_private_key)
                    self.assertIsNotNone(loaded.mlkem_private_key)
                    self.assertFalse(loaded.validated)

    def test_hybrid_key_without_password_rejected(self) -> None:
        '''
        Without a password, a hybrid secret's key bundle can't be written:
        an EC-only file would silently drop the ML-DSA and ML-KEM keys
        '''

        secret = DataSecret()
        secret.private_key = secret.generate_private_key()
        self.assertIsNotNone(secret.mldsa_private_key)

        for password in (None, ''):
            with self.subTest(password=password):
                with self.assertRaises(ValueError):
                    secret.private_key_as_bytes(password)
                with self.assertRaises(ValueError):
                    secret.private_key_as_pem(password)

        ec_only: bytes = secret.private_key_as_bytes(classical_only=True)
        blocks: list[bytes] = _pem_blocks(ec_only)
        self.assertEqual(len(blocks), 1)

    async def test_hybrid_save_without_password_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret: DataSecret = self._new_data_secret(tmp_dir)
            with self.assertRaises(ValueError):
                await secret.save_private_key(password='')

    def test_tmp_private_key_is_ec_only(self) -> None:
        secret = DataSecret()
        secret.private_key = secret.generate_private_key()
        self.assertIsNotNone(secret.mldsa_private_key)
        self.assertIsNotNone(secret.mlkem_private_key)

        with tempfile.TemporaryDirectory() as tmp_dir:
            filepath: str = f'{tmp_dir}/tmp.key'
            secret.save_tmp_private_key(filepath)

            with open(filepath, 'rb') as file_desc:
                data: bytes = file_desc.read()

            blocks: list[bytes] = _pem_blocks(data)
            self.assertEqual(len(blocks), 1)
            key = serialization.load_pem_private_key(
                blocks[0], password=None
            )
            self.assertIsInstance(key, EllipticCurvePrivateKey)

    async def test_root_ca_save_keeps_mldsa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            paths: Paths = _paths(tmp_dir)
            saved_override: str | None = \
                config.root_ca_fingerprint_overrides.get(NETWORK)
            root = NetworkRootCaSecret(paths=paths, new_root=True)
            await root.create()
            config.root_ca_fingerprint_overrides[NETWORK] = \
                root.cert.fingerprint(hashes.SHA384()).hex()
            self.assertIsNotNone(root.mldsa_private_key)
            self.assertIsNone(root.mlkem_private_key)
            await root.save(password='secret-password')

            loaded = NetworkRootCaSecret(paths=paths)
            await loaded.load(
                with_private_key=True, password='secret-password'
            )
            self.assertIsInstance(
                loaded.mldsa_private_key, MLDSA65PrivateKey
            )
            self.assertIsNone(loaded.mlkem_private_key)
            self.assertEqual(
                _public_der(loaded.mldsa_private_key),
                _public_der(root.mldsa_private_key),
            )
            self.assertTrue(loaded.validated)

            if saved_override is None:
                config.root_ca_fingerprint_overrides.pop(NETWORK, None)
            else:
                config.root_ca_fingerprint_overrides[NETWORK] = saved_override
