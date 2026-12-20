#!/usr/bin/env python3

'''
Test cases for pinning the network root CA by SHA-384 fingerprint

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import shutil
import sys
import unittest
import tempfile
import subprocess

from types import SimpleNamespace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import AsyncMock
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from byoda import config
from byoda.datamodel.network import Network
from byoda.datatypes import CloudType
from byoda.datatypes import IdType
from byoda.secrets.cert_validator import CertProfile
from byoda.secrets.cert_validator import CertValidationError
from byoda.secrets.cert_validator import ExpectedIdentity
from byoda.secrets.networkrootca_secret import NetworkRootCaSecret
from byoda.secrets.networkrootca_secret import ROOT_CA_FINGERPRINTS
from byoda.secrets.networkrootca_secret import RootCaPinError
from byoda.storage.filestorage import FileStorage
from byoda.util.paths import Paths

NETWORK: str = 'test.net'

BYODA_NET_PIN: str = (
    'e80cad2721d5cdbd90b9f51455a5f543ef4b74ba62c14ddcaa2900acf0e895ba'
    'a0c7d269543919b8c0f0dbc71836d673'
)
BYODA_NET_ROOT_CERT: str = \
    'tests/collateral/network-byoda.net-root-ca-cert.pem'
PASSWORD: str = 'byoda-secret-password'


def _paths(root_dir: str, network: str = NETWORK) -> Paths:
    storage = FileStorage(root_dir, CloudType.LOCAL)
    return Paths(
        network=network, root_directory=root_dir, account='pod',
        storage_driver=storage,
    )


def _fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA384()).hex()


def _classical_root_cert(network: str = NETWORK) -> x509.Certificate:
    now: datetime = datetime.now(tz=UTC)
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, f'root-ca.{network}')
    ])
    key = ec.generate_private_key(ec.SECP256R1())
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    return x509.CertificateBuilder(
    ).subject_name(
        name
    ).issuer_name(
        name
    ).public_key(
        key.public_key()
    ).serial_number(
        x509.random_serial_number()
    ).not_valid_before(
        now - timedelta(days=1)
    ).not_valid_after(
        now + timedelta(days=30)
    ).add_extension(
        x509.BasicConstraints(ca=True, path_length=None), critical=True
    ).add_extension(
        ski, critical=False
    ).add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
        critical=False
    ).add_extension(
        x509.KeyUsage(
            digital_signature=True,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=True,
            crl_sign=True,
            encipher_only=False,
            decipher_only=False,
        ),
        critical=True,
    ).sign(key, hashes.SHA256())


class TestRootCaPin(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved_overrides = dict(config.root_ca_fingerprint_overrides)
        self._saved_server = getattr(config, 'server', None)
        self._saved_env = os.environ.get('BYODA_ROOT_CA_PINS')
        config.root_ca_fingerprint_overrides.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        config.root_ca_fingerprint_overrides.clear()
        config.root_ca_fingerprint_overrides.update(self._saved_overrides)
        config.server = self._saved_server
        if self._saved_env is None:
            os.environ.pop('BYODA_ROOT_CA_PINS', None)
        else:
            os.environ['BYODA_ROOT_CA_PINS'] = self._saved_env

    def _dir(self, name: str) -> str:
        root_dir: str = os.path.join(self._tmp.name, name)
        os.makedirs(root_dir, exist_ok=True)
        return root_dir

    async def _create_root(
        self, root_dir: str, network: str = NETWORK
    ) -> NetworkRootCaSecret:
        root = NetworkRootCaSecret(
            paths=_paths(root_dir, network), new_root=True
        )
        await root.create()
        return root

    async def test_matching_root_accepted(self) -> None:
        root = await self._create_root(self._dir('pinned'))
        config.root_ca_fingerprint_overrides[NETWORK] = \
            _fingerprint(root.cert)
        await root.save(password=PASSWORD)

        loaded = NetworkRootCaSecret(paths=_paths(self._dir('pinned')))
        await loaded.load(with_private_key=True, password=PASSWORD)
        self.assertTrue(loaded.validated)
        self.assertEqual(
            loaded.cert.public_bytes(serialization.Encoding.DER),
            root.cert.public_bytes(serialization.Encoding.DER),
        )

        parsed = NetworkRootCaSecret(paths=_paths(self._dir('pinned')))
        parsed.from_string(root.cert_as_pem().decode('utf-8'))
        self.assertTrue(parsed.validated)

    async def test_other_root_rejected_on_load(self) -> None:
        pinned = await self._create_root(self._dir('pinned'))
        config.root_ca_fingerprint_overrides[NETWORK] = \
            _fingerprint(pinned.cert)
        other = await self._create_root(self._dir('other'))
        await other.save(password=PASSWORD)

        loaded = NetworkRootCaSecret(paths=_paths(self._dir('other')))
        with self.assertRaises(RootCaPinError):
            await loaded.load(with_private_key=False)

    async def test_other_root_rejected_on_from_string(self) -> None:
        pinned = await self._create_root(self._dir('pinned'))
        config.root_ca_fingerprint_overrides[NETWORK] = \
            _fingerprint(pinned.cert)
        other = await self._create_root(self._dir('other'))

        target = NetworkRootCaSecret(paths=_paths(self._dir('other')))
        with self.assertRaises(RootCaPinError):
            target.from_string(other.cert_as_pem().decode('utf-8'))

    async def test_other_root_rejected_on_save(self) -> None:
        pinned = await self._create_root(self._dir('pinned'))
        config.root_ca_fingerprint_overrides[NETWORK] = \
            _fingerprint(pinned.cert)
        other_dir: str = self._dir('other')
        other = await self._create_root(other_dir)
        other.new_root = False

        with self.assertRaises(RootCaPinError):
            await other.save(password=PASSWORD)

        cert_path: str = os.path.join(other_dir, other.cert_file)
        key_path: str = os.path.join(other_dir, other.private_key_file)
        self.assertFalse(os.path.exists(cert_path))
        self.assertFalse(os.path.exists(key_path))

    async def test_download_path_rejects_and_does_not_save(self) -> None:
        pinned = await self._create_root(self._dir('pinned'))
        config.root_ca_fingerprint_overrides[NETWORK] = \
            _fingerprint(pinned.cert)
        other = await self._create_root(self._dir('other'))
        other_pem: str = other.cert_as_pem().decode('utf-8')

        network_dir: str = self._dir('download')
        storage = FileStorage(network_dir, CloudType.LOCAL)
        config.server = SimpleNamespace(
            document_store=SimpleNamespace(backend=storage)
        )
        network = Network(
            {
                'root_dir': network_dir,
                'private_key_password': PASSWORD,
                'roles': ['client'],
            },
            {'network': NETWORK},
        )
        response = SimpleNamespace(status_code=200, text=other_pem)
        with patch(
            'byoda.datamodel.network.ApiClient.call',
            new=AsyncMock(return_value=response)
        ):
            with self.assertRaises(RootCaPinError):
                await network.load_network_secrets()

        root_cert_path: str = os.path.join(
            network_dir, network.root_ca.cert_file
        )
        root_key_path: str = os.path.join(
            network_dir, network.root_ca.private_key_file
        )
        self.assertFalse(os.path.exists(root_cert_path))
        self.assertFalse(os.path.exists(root_key_path))

    async def test_unknown_network_fails_at_startup(self) -> None:
        network: str = 'unknown.test.net'
        root = await self._create_root(self._dir('unknown'), network)
        await root.save(password=PASSWORD)
        config.root_ca_fingerprint_overrides.pop(network, None)

        with self.assertRaises(RootCaPinError) as context:
            NetworkRootCaSecret.pinned_fingerprint(network)
        self.assertIn(network, str(context.exception))

        loaded = NetworkRootCaSecret(
            paths=_paths(self._dir('unknown'), network)
        )
        with self.assertRaises(RootCaPinError) as load_context:
            await loaded.load(with_private_key=False)
        self.assertIn(network, str(load_context.exception))

    def test_override_cannot_replace_compiled_pin(self) -> None:
        '''
        Overrides are for networks without a compiled-in pin: one that
        names another fingerprint for a pinned network is refused
        '''

        pinned: str = 'ab' * 48
        other: str = 'cd' * 48
        with patch.dict(ROOT_CA_FINGERPRINTS, {NETWORK: pinned}), \
                patch.dict(
                    config.root_ca_fingerprint_overrides, {NETWORK: other}
                ):
            with self.assertRaises(RootCaPinError) as context:
                NetworkRootCaSecret.pinned_fingerprint(NETWORK)
            self.assertIn(NETWORK, str(context.exception))

        with patch.dict(ROOT_CA_FINGERPRINTS, {NETWORK: pinned}), \
                patch.dict(
                    config.root_ca_fingerprint_overrides,
                    {NETWORK: pinned.upper()},
                ):
            self.assertEqual(
                NetworkRootCaSecret.pinned_fingerprint(NETWORK), pinned
            )

    def test_byoda_net_pin_compiled(self) -> None:
        config.root_ca_fingerprint_overrides.pop('byoda.net', None)
        pin: str = NetworkRootCaSecret.pinned_fingerprint('byoda.net')
        self.assertEqual(pin, BYODA_NET_PIN)

    async def test_byoda_net_root_matches_pin(self) -> None:
        '''
        The published byoda.net root CA cert passes the compiled-in pin
        '''

        network: str = 'byoda.net'
        root_dir: str = self._dir('byoda-published')
        config.root_ca_fingerprint_overrides.pop(network, None)
        paths: Paths = _paths(root_dir, network)
        target: str = os.path.join(
            root_dir, f'network-{network}',
            f'network-{network}-root-ca-cert.pem'
        )
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy(BYODA_NET_ROOT_CERT, target)

        loaded = NetworkRootCaSecret(paths=paths)
        await loaded.load(with_private_key=False)
        self.assertTrue(loaded.validated)

    async def test_byoda_net_load_rejects_other_root(self) -> None:
        network: str = 'byoda.net'
        root_dir: str = self._dir('byoda')
        root = await self._create_root(root_dir, network)
        await root.save(password=PASSWORD)
        config.root_ca_fingerprint_overrides.pop(network, None)

        loaded = NetworkRootCaSecret(paths=_paths(root_dir, network))
        with self.assertRaises(RootCaPinError) as context:
            await loaded.load(with_private_key=False)
        self.assertIn('byoda.net', str(context.exception).lower())
        self.assertFalse(loaded.validated)

    def test_create_network_requires_new_root_flag(self) -> None:
        root_dir: str = self._dir('empty')
        env: dict[str, str] = os.environ.copy()
        env.pop('BYODA_ROOT_CA_PINS', None)
        repo_root: str = os.getcwd()
        env['PYTHONPATH'] = repo_root + os.pathsep + env.get(
            'PYTHONPATH', ''
        )
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [
                sys.executable, 'tools/create_network.py',
                '--network', NETWORK,
                '--root-directory', root_dir,
                '--password', PASSWORD,
            ],
            cwd=repo_root, env=env, capture_output=True, text=True,
            timeout=120,
        )
        self.assertNotEqual(result.returncode, 0)
        output: str = result.stdout + result.stderr
        self.assertNotIn('ModuleNotFoundError', output)
        self.assertIn('--new-root', output)
        self.assertEqual(os.listdir(root_dir), [])

    async def test_pinned_classical_root_rejected(self) -> None:
        root_dir: str = self._dir('classical')
        cert: x509.Certificate = _classical_root_cert()
        config.root_ca_fingerprint_overrides[NETWORK] = \
            _fingerprint(cert)
        pem: str = cert.public_bytes(
            serialization.Encoding.PEM
        ).decode('utf-8')

        target = NetworkRootCaSecret(paths=_paths(root_dir))
        with self.assertRaises(CertValidationError):
            target.from_string(pem)

        other = NetworkRootCaSecret(paths=_paths(root_dir))
        other.cert = cert
        other.new_root = False
        with self.assertRaises(CertValidationError):
            await other.save(password=PASSWORD)
        self.assertFalse(
            os.path.exists(os.path.join(root_dir, other.cert_file))
        )

    def test_env_override(self) -> None:
        first: str = 'aa' * 48
        second: str = 'bb' * 48
        os.environ['BYODA_ROOT_CA_PINS'] = (
            f'one.test.net={first},two.test.net={second}'
        )
        loaded: dict[str, str] = config.load_root_ca_pin_overrides()
        self.assertEqual(loaded['one.test.net'], first)
        self.assertEqual(loaded['two.test.net'], second)
        self.assertEqual(
            config.root_ca_fingerprint_overrides['one.test.net'], first
        )
        self.assertEqual(
            config.root_ca_fingerprint_overrides['two.test.net'], second
        )

    async def test_validate_loads_pinned_root(self) -> None:
        root_dir: str = self._dir('validate')
        network = await Network.create(NETWORK, root_dir, PASSWORD)
        self.assertEqual(
            config.root_ca_fingerprint_overrides[NETWORK],
            _fingerprint(network.root_ca.cert),
        )
        network.data_secret.validate(
            CertProfile.DATA_LEAF,
            ExpectedIdentity(IdType.NETWORK_DATA, NETWORK),
        )
        self.assertTrue(network.data_secret.validated)

    async def test_validate_rejects_unpinned_root(self) -> None:
        root_dir: str = self._dir('unpinned')
        network = await Network.create(NETWORK, root_dir, PASSWORD)
        # The same root certificate, but not loaded through the pin check
        unpinned: NetworkRootCaSecret = NetworkRootCaSecret(
            paths=network.paths
        )
        unpinned.cert = network.root_ca.cert
        self.assertFalse(unpinned.validated)
        with self.assertRaises(CertValidationError):
            network.data_secret.validate(
                CertProfile.DATA_LEAF,
                ExpectedIdentity(IdType.NETWORK_DATA, NETWORK),
                root_ca=unpinned,
            )
        self.assertFalse(network.data_secret.validated)

    async def test_new_root_is_validated(self) -> None:
        root_dir: str = self._dir('newroot')
        network = await Network.create(NETWORK, root_dir, PASSWORD)
        self.assertTrue(network.root_ca.validated)
        network.data_secret.validate(
            CertProfile.DATA_LEAF,
            ExpectedIdentity(IdType.NETWORK_DATA, NETWORK),
            root_ca=network.root_ca,
        )
        self.assertTrue(network.data_secret.validated)


if __name__ == '__main__':
    unittest.main()
