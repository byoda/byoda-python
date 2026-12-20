#!/usr/bin/env python3

'''
Test cases for the hybrid crypto tools

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import re
import sys
import shutil
import tempfile
import unittest
import subprocess

from types import SimpleNamespace
from uuid import UUID

import orjson

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization

from byoda import config
from byoda.secrets import altsig
from byoda.secrets.serviceca_secret import ServiceCaSecret
from byoda.secrets.service_data_secret import ServiceDataSecret
from byoda.util.paths import Paths

NETWORK: str = 'test.net'
PASSWORD: str = 'byoda-secret-password'
SERVICE_ID: int = 4294929430
APP_ID: UUID = UUID('929aa2fe-f957-4786-8b05-05d783304123')
SCHEMA_SOURCE: str = 'tests/collateral/addressbook.json'
SCHEMA_NAME: str = 'addressbook.json'
FINGERPRINT_RE: re.Pattern[str] = re.compile(
    r'root CA SHA-384 fingerprint: ([0-9a-f]{96})'
)
KEY_BLOCK_RE: re.Pattern[bytes] = re.compile(
    rb'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
)


class TestHybridTools(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._repo_root: str = os.getcwd()
        self._saved_overrides: dict[str, str] = dict(
            config.root_ca_fingerprint_overrides
        )
        self._saved_server: object = getattr(config, 'server', None)
        config.root_ca_fingerprint_overrides.clear()
        config.validated_certs.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        config.root_ca_fingerprint_overrides.clear()
        config.root_ca_fingerprint_overrides.update(self._saved_overrides)
        config.server = self._saved_server
        config.validated_certs.clear()

    def _dir(self, name: str) -> str:
        path: str = os.path.join(self._tmp.name, name)
        os.makedirs(path, exist_ok=True)
        return path

    def _run_tool(
        self,
        script: str,
        args: list[str],
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        tool_env: dict[str, str] = os.environ.copy()
        tool_env.pop('BYODA_ROOT_CA_PINS', None)
        tool_env.pop('ROOT_DIR', None)
        tool_env['PYTHONPATH'] = (
            self._repo_root + os.pathsep
            + tool_env.get('PYTHONPATH', '')
        )
        if env:
            tool_env.update(env)
        return subprocess.run(
            [sys.executable, f'tools/{script}', *args],
            cwd=self._repo_root,
            env=tool_env,
            capture_output=True,
            text=True,
            timeout=240,
        )

    def _assert_success(
        self, result: subprocess.CompletedProcess[str]
    ) -> None:
        output: str = result.stdout + result.stderr
        self.assertNotIn('ModuleNotFoundError', output)
        self.assertEqual(result.returncode, 0, output)

    def _create_network(self, root_dir: str) -> str:
        result: subprocess.CompletedProcess[str] = self._run_tool(
            'create_network.py',
            [
                '--network', NETWORK,
                '--root-directory', root_dir,
                '--password', PASSWORD,
                '--new-root',
            ],
        )
        self._assert_success(result)
        match: re.Match[str] | None = FINGERPRINT_RE.search(result.stdout)
        self.assertIsNotNone(match, result.stdout + result.stderr)
        return match.group(1)

    def _create_service(self, root_dir: str, fingerprint: str) -> None:
        shutil.copy(
            os.path.join(self._repo_root, SCHEMA_SOURCE),
            os.path.join(root_dir, SCHEMA_NAME),
        )
        result: subprocess.CompletedProcess[str] = self._run_tool(
            'create_service_secrets.py',
            [
                '--network', NETWORK,
                '--root-directory', root_dir,
                '--password', PASSWORD,
                '--schema', SCHEMA_NAME,
                '--local',
            ],
            env={'BYODA_ROOT_CA_PINS': f'{NETWORK}={fingerprint}'},
        )
        self._assert_success(result)

    def _root_cert(self, root_dir: str) -> x509.Certificate:
        cert_path: str = os.path.join(
            root_dir, f'network-{NETWORK}',
            f'network-{NETWORK}-root-ca-cert.pem',
        )
        with open(cert_path, 'rb') as file_desc:
            return x509.load_pem_x509_certificate(file_desc.read())

    async def test_create_network_root_and_reuse(self) -> None:
        root_dir: str = self._dir('network')
        fingerprint: str = self._create_network(root_dir)

        cert: x509.Certificate = self._root_cert(root_dir)
        self.assertEqual(
            cert.fingerprint(hashes.SHA384()).hex(), fingerprint
        )
        self.assertTrue(altsig.has_alt_extensions(cert))
        mldsa_pub = altsig.alt_public_key(cert)
        altsig.verify_alt_signature(cert, mldsa_pub)

        second: subprocess.CompletedProcess[str] = self._run_tool(
            'create_network.py',
            [
                '--network', NETWORK,
                '--root-directory', root_dir,
                '--password', PASSWORD,
            ],
            env={'BYODA_ROOT_CA_PINS': f'{NETWORK}={fingerprint}'},
        )
        self._assert_success(second)
        reused: x509.Certificate = self._root_cert(root_dir)
        self.assertEqual(
            reused.public_bytes(serialization.Encoding.DER),
            cert.public_bytes(serialization.Encoding.DER),
        )

    async def test_create_service_secrets_hybrid_and_validated(self) -> None:
        root_dir: str = self._dir('service')
        fingerprint: str = self._create_network(root_dir)
        self._create_service(root_dir, fingerprint)

        config.root_ca_fingerprint_overrides[NETWORK] = fingerprint
        paths = Paths(network=NETWORK, root_directory=root_dir)
        network = SimpleNamespace(name=NETWORK, paths=paths)

        service_ca = ServiceCaSecret(SERVICE_ID, network)
        await service_ca.load(with_private_key=False)
        service_ca.validate_cached()
        self.assertTrue(service_ca.validated)
        self.assertTrue(altsig.has_alt_extensions(service_ca.cert))

        data_secret = ServiceDataSecret(SERVICE_ID, network)
        await data_secret.load(
            with_private_key=True, password=PASSWORD
        )
        data_secret.validate_cached()
        self.assertTrue(data_secret.validated)
        self.assertTrue(altsig.has_alt_extensions(data_secret.cert))
        self.assertIsNotNone(data_secret.mldsa_private_key)
        self.assertIsNotNone(data_secret.mlkem_private_key)

        key_path: str = os.path.join(
            root_dir, 'private',
            f'network-{NETWORK}-service-{SERVICE_ID}-data.key',
        )
        with open(key_path, 'rb') as file_desc:
            blocks: list[bytes] = KEY_BLOCK_RE.findall(file_desc.read())
        self.assertEqual(len(blocks), 3)

    async def test_create_csr_key_bundles(self) -> None:
        root_dir: str = self._dir('csr-root')
        out_dir: str = self._dir('csr-out')
        result: subprocess.CompletedProcess[str] = self._run_tool(
            'create_csr.py',
            [
                '--network', NETWORK,
                '--service-id', str(SERVICE_ID),
                '--app-id', str(APP_ID),
                '--type', 'app',
                '--fqdn', 'localhost',
                '--password', PASSWORD,
                '--out-dir', out_dir,
                '--no-submit',
            ],
            env={'ROOT_DIR': root_dir},
        )
        self._assert_success(result)

        tls_key: str = os.path.join(out_dir, 'app-localhost.key')
        data_key: str = os.path.join(out_dir, 'app-data-localhost.key')
        with open(tls_key, 'rb') as file_desc:
            tls_blocks: list[bytes] = KEY_BLOCK_RE.findall(file_desc.read())
        with open(data_key, 'rb') as file_desc:
            data_blocks: list[bytes] = KEY_BLOCK_RE.findall(
                file_desc.read()
            )
        self.assertEqual(len(tls_blocks), 1)
        self.assertEqual(len(data_blocks), 3)

        tls_csr_path: str = os.path.join(out_dir, 'app-localhost.csr')
        data_csr_path: str = os.path.join(
            out_dir, 'app-data-localhost.csr'
        )
        with open(tls_csr_path, 'rb') as file_desc:
            tls_csr = x509.load_pem_x509_csr(file_desc.read())
        with open(data_csr_path, 'rb') as file_desc:
            data_csr = x509.load_pem_x509_csr(file_desc.read())
        self.assertFalse(altsig.has_alt_extensions(tls_csr))
        self.assertTrue(altsig.has_alt_extensions(data_csr))
        altsig.verify_csr_alt_signature(data_csr)

    async def test_sign_csr_hybrid_offline(self) -> None:
        root_dir: str = self._dir('signcsr-root')
        out_dir: str = self._dir('signcsr-out')
        fingerprint: str = self._create_network(root_dir)
        self._create_service(root_dir, fingerprint)
        pin_env: dict[str, str] = {
            'BYODA_ROOT_CA_PINS': f'{NETWORK}={fingerprint}',
        }

        csr_result: subprocess.CompletedProcess[str] = self._run_tool(
            'create_csr.py',
            [
                '--network', NETWORK,
                '--service-id', str(SERVICE_ID),
                '--app-id', str(APP_ID),
                '--type', 'app',
                '--fqdn', 'localhost',
                '--password', PASSWORD,
                '--out-dir', out_dir,
                '--no-submit',
            ],
            env={**pin_env, 'ROOT_DIR': root_dir},
        )
        self._assert_success(csr_result)

        data_csr: str = os.path.join(out_dir, 'app-data-localhost.csr')
        sign_result: subprocess.CompletedProcess[str] = self._run_tool(
            'sign_csr.py',
            [
                '--network', NETWORK,
                '--root-dir', root_dir,
                '--service-id', str(SERVICE_ID),
                '--csr-file', data_csr,
                '--type', 'app',
                '--password', PASSWORD,
                '--out-dir', out_dir,
            ],
            env=pin_env,
        )
        self._assert_success(sign_result)
        cert_path: str = os.path.join(out_dir, f'apps-d-{APP_ID}.pem')
        with open(cert_path, 'rb') as file_desc:
            cert: x509.Certificate = x509.load_pem_x509_certificate(
                file_desc.read()
            )
        self.assertTrue(altsig.has_alt_extensions(cert))

    async def test_sign_data_contract_v3(self) -> None:
        root_dir: str = self._dir('contract-root')
        fingerprint: str = self._create_network(root_dir)
        self._create_service(root_dir, fingerprint)

        config_path: str = os.path.join(self._tmp.name, 'config.yml')
        config_data: str = (
            'application:\n'
            '  debug: True\n'
            '  environment: dev\n'
            f'  network: {NETWORK}\n'
            'svcserver:\n'
            '  name: serviceserver\n'
            f'  root_dir: {root_dir}\n'
            '  roles: [service]\n'
            f'  service_id: {SERVICE_ID}\n'
            f'  private_key_password: {PASSWORD}\n'
            "  member_cache: 'redis://localhost:6379/0'\n"
        )
        with open(config_path, 'w') as file_desc:
            file_desc.write(config_data)

        result: subprocess.CompletedProcess[str] = self._run_tool(
            'sign_data_contract.py',
            [
                '--local',
                '--contract', SCHEMA_NAME,
                '--config', config_path,
            ],
            env={'BYODA_ROOT_CA_PINS': f'{NETWORK}={fingerprint}'},
        )
        self._assert_success(result)

        contract_path: str = os.path.join(
            root_dir, f'network-{NETWORK}', 'services',
            f'service-{SERVICE_ID}', 'service-contract.json',
        )
        with open(contract_path, 'rb') as file_desc:
            data: dict = orjson.loads(file_desc.read())
        signatures: dict = data['signatures']
        for party in ('service', 'network'):
            with self.subTest(party=party):
                signature: dict = signatures[party]
                self.assertEqual(signature['format_version'], 3)
                self.assertEqual(signature['pq_algorithm'], 'ML-DSA-65')
                self.assertTrue(signature['signature'])
                self.assertTrue(signature['pq_signature'])


if __name__ == '__main__':
    unittest.main()
