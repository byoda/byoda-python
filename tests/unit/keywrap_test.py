#!/usr/bin/env python3

'''
Test cases for hybrid ECDH P-256 and ML-KEM-768 key wrapping

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import json
import base64
import inspect
import tempfile
import unittest

from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PrivateKey

from byoda.datatypes import CloudType

from byoda.secrets.data_secret import DataSecret
from byoda.secrets.encryption import DecryptionError
from byoda.secrets.encryption import WRAP_ALGORITHM
from byoda.secrets.encryption import unwrap_data_key
from byoda.secrets.encryption import wrap_data_key
from byoda.secrets.key_bundle import KeyBundle
from byoda.secrets.key_bundle import KeyBundleError
from byoda.secrets.secret import UnvalidatedSecretError
from byoda.storage.filestorage import FileMode
from byoda.storage.filestorage import FileStorage

VECTOR_FILE: str = os.path.join(
    os.path.dirname(__file__), '..', 'collateral', 'pq',
    'keywrap-vector.json'
)
ENVELOPE_KEYS: set[str] = {
    'algorithm', 'ephemeral_public_key', 'kem_ciphertext',
    'kem_public_key_sha256', 'nonce', 'ciphertext',
}


def _data_secret(
    common_name: str = 'data.test.net',
    validated: bool = True,
) -> DataSecret:
    secret: DataSecret = DataSecret()
    secret.private_key = secret.generate_private_key()
    secret.common_name = common_name
    secret.create_selfsigned_cert(expire=10950)
    secret.validated = validated
    return secret


def _dumps(envelope: dict[str, Any]) -> bytes:
    return json.dumps(
        envelope, separators=(',', ':'), sort_keys=True
    ).encode('utf-8')


class TestKeyWrap(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.ec_key: ec.EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        self.kem_key: MLKEM768PrivateKey = MLKEM768PrivateKey.generate()
        self.data_key: bytes = os.urandom(32)

    def _wrap(self) -> bytes:
        return wrap_data_key(
            self.data_key, self.ec_key.public_key(),
            self.kem_key.public_key(),
        )

    def test_round_trip(self) -> None:
        secret: DataSecret = _data_secret()
        secret.create_shared_key()
        self.assertEqual(len(secret.shared_key), 32)
        self.assertIsNotNone(secret.protected_shared_key)

        envelope: dict[str, Any] = json.loads(
            secret.protected_shared_key.decode('utf-8')
        )
        self.assertEqual(set(envelope), ENVELOPE_KEYS)
        self.assertEqual(envelope['algorithm'], WRAP_ALGORITHM)

        ephemeral: bytes = base64.b64decode(
            envelope['ephemeral_public_key']
        )
        kem_ciphertext: bytes = base64.b64decode(
            envelope['kem_ciphertext']
        )
        self.assertEqual(len(ephemeral), 65)
        self.assertEqual(len(kem_ciphertext), 1_088)

        unwrapped: bytes = unwrap_data_key(
            secret.protected_shared_key, secret.private_key,
            secret.mlkem_private_key,
        )
        self.assertEqual(unwrapped, secret.shared_key)

        loaded: DataSecret = DataSecret()
        loaded.common_name = secret.common_name
        loaded.private_key = secret.private_key
        loaded.mlkem_private_key = secret.mlkem_private_key
        loaded.load_shared_key(secret.protected_shared_key)
        self.assertEqual(loaded.shared_key, secret.shared_key)

        envelope_bytes: bytes = wrap_data_key(
            self.data_key, self.ec_key.public_key(),
            self.kem_key.public_key(),
        )
        self.assertEqual(
            unwrap_data_key(envelope_bytes, self.ec_key, self.kem_key),
            self.data_key,
        )

    def test_vector(self) -> None:
        with open(VECTOR_FILE, 'r', encoding='utf-8') as fd:
            vector: dict[str, Any] = json.load(fd)

        self.assertIn('TEST VECTOR', vector['warning'])
        self.assertIn('wrap_data_key', vector['method'])

        ec_key: ec.EllipticCurvePrivateKey = ec.derive_private_key(
            int(vector['ec_private_scalar_hex'], 16), ec.SECP256R1()
        )
        kem_key: MLKEM768PrivateKey = MLKEM768PrivateKey.from_seed_bytes(
            bytes.fromhex(vector['mlkem_seed_hex'])
        )
        envelope: bytes = vector['envelope'].encode('utf-8')
        unwrapped: bytes = unwrap_data_key(envelope, ec_key, kem_key)
        self.assertEqual(unwrapped.hex(), vector['data_key_hex'])

    async def test_load_checks_mlkem_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            storage: FileStorage = FileStorage(tmp_dir, CloudType.LOCAL)
            secret: DataSecret = DataSecret(
                'data.pem', 'data.key', storage
            )
            secret.private_key = secret.generate_private_key()
            secret.common_name = 'data.test.net'
            secret.create_selfsigned_cert(expire=10950)
            secret.validated = True
            secret.create_shared_key()
            await secret.save(password='secret-password')

            wrong_kem: MLKEM768PrivateKey = MLKEM768PrivateKey.generate()
            bundle: bytes = KeyBundle(
                ec=secret.private_key, mldsa=secret.mldsa_private_key,
                mlkem=wrong_kem,
            ).to_pem('secret-password')
            await storage.write(
                secret.private_key_file, bundle,
                file_mode=FileMode.BINARY,
            )

            loaded: DataSecret = DataSecret(
                'data.pem', 'data.key', storage
            )
            await loaded.load(
                with_private_key=True, password='secret-password'
            )
            with self.assertRaises(KeyBundleError) as context:
                loaded.load_shared_key(secret.protected_shared_key)
            message: str = str(context.exception)
            self.assertIn('data.test.net', message)
            self.assertIn('kem_public_key_sha256', message)

    def test_tamper_each_field(self) -> None:
        envelope: dict[str, Any] = json.loads(self._wrap().decode('utf-8'))
        fields: list[str] = [
            'ephemeral_public_key', 'kem_ciphertext',
            'kem_public_key_sha256', 'nonce', 'ciphertext',
        ]
        for field in fields:
            with self.subTest(field=field):
                tampered: dict[str, Any] = dict(envelope)
                raw: bytearray = bytearray(
                    base64.b64decode(tampered[field])
                )
                raw[len(raw) // 2] ^= 0x01
                tampered[field] = base64.b64encode(
                    bytes(raw)
                ).decode('ascii')
                with self.assertRaises(DecryptionError):
                    unwrap_data_key(
                        _dumps(tampered), self.ec_key, self.kem_key
                    )

    def test_old_algorithm_rejected(self) -> None:
        envelope: dict[str, Any] = json.loads(self._wrap().decode('utf-8'))
        envelope['algorithm'] = 'ECDH-P256-HKDF-SHA256-AESGCM'
        with self.assertRaises(DecryptionError):
            unwrap_data_key(_dumps(envelope), self.ec_key, self.kem_key)

    def test_mismatched_kem_key(self) -> None:
        envelope: bytes = self._wrap()
        other_kem: MLKEM768PrivateKey = MLKEM768PrivateKey.generate()
        with self.assertRaises(DecryptionError) as context:
            unwrap_data_key(envelope, self.ec_key, other_kem)
        self.assertIn(
            'kem_public_key_sha256', str(context.exception)
        )

    def test_no_target_secret_parameter(self) -> None:
        parameters: list[str] = list(
            inspect.signature(DataSecret.create_shared_key).parameters
        )
        self.assertEqual(parameters, ['self'])

        secret: DataSecret = _data_secret()
        target: DataSecret = _data_secret('target.test.net')
        with self.assertRaises(TypeError):
            secret.create_shared_key(target)

    def test_unvalidated_secret_rejected(self) -> None:
        secret: DataSecret = _data_secret(validated=False)
        with self.assertRaises(UnvalidatedSecretError):
            secret.create_shared_key()
        self.assertIsNone(secret.shared_key)
        self.assertIsNone(secret.protected_shared_key)

        with self.assertRaises(UnvalidatedSecretError):
            secret._protect_shared_key(
                secret.cert.public_key(), os.urandom(32)
            )
