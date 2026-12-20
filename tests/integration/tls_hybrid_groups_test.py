#!/usr/bin/env python3

'''
Integration test: internal TLS connections negotiate X25519MLKEM768

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import ipaddress
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID
from cryptography.x509.oid import NameOID

from httpx2 import Client as SyncHttpClient

from byoda import config
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.util.api_client.api_client import create_ssl_context

IMAGE: str = 'byoda-angie:pq'
NETWORK: str = 'test.net'
SCHEMA_FILE: str = 'schema.json'
SCHEMA_PATH: str = 'tests/collateral/dummy-unsigned-service-schema.json'
HYBRID_CURVE: str = 'X25519MLKEM768'
CLASSICAL_GROUPS: str = 'X25519:secp384r1'
MANDATORY_PORT: int = 8443
OPPORTUNISTIC_PORT: int = 8444
UPSTREAM_PORT: int = 9443
CONTAINER_CONF: str = '/etc/angie/angie.conf'

_ANGIE_READY: bool
_SKIP_REASON: str


def _check_docker() -> tuple[bool, str]:
    if shutil.which('docker') is None:
        return False, 'docker is not available'
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            ['docker', 'image', 'inspect', IMAGE],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f'docker is not usable: {exc}'
    if result.returncode != 0:
        return (
            False,
            f'docker image {IMAGE} is not available; build it with '
            'docker build -f Dockerfile-angie -t byoda-angie:pq .',
        )
    return True, ''


_ANGIE_READY, _SKIP_REASON = _check_docker()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def _name(common_name: str) -> x509.Name:
    return x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, common_name)]
    )


def _write_pem(path: str, data: bytes) -> None:
    with open(path, 'wb') as file_desc:
        file_desc.write(data)


def _private_key_pem(key: EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _cert_pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _ca_bundle(certs: list[x509.Certificate]) -> bytes:
    return b''.join(_cert_pem(cert) for cert in certs)


def _tls_leaf(
    ca_cert: x509.Certificate,
    ca_key: EllipticCurvePrivateKey,
    common_name: str,
    eku: list[x509.ObjectIdentifier],
) -> tuple[x509.Certificate, EllipticCurvePrivateKey]:
    key: EllipticCurvePrivateKey = ec.generate_private_key(
        ec.SECP256R1()
    )
    now: datetime = datetime.now(tz=UTC)
    issuer_ski: x509.SubjectKeyIdentifier = (
        ca_cert.extensions.get_extension_for_class(
            x509.SubjectKeyIdentifier
        ).value
    )
    builder: x509.CertificateBuilder = x509.CertificateBuilder(
    ).subject_name(
        _name(common_name)
    ).issuer_name(
        ca_cert.subject
    ).public_key(
        key.public_key()
    ).serial_number(
        x509.random_serial_number()
    ).not_valid_before(
        now - timedelta(minutes=5)
    ).not_valid_after(
        now + timedelta(days=1)
    ).add_extension(
        x509.SubjectAlternativeName(
            [
                x509.DNSName('localhost'),
                x509.IPAddress(ipaddress.IPv4Address('127.0.0.1')),
            ]
        ),
        critical=False,
    ).add_extension(
        x509.BasicConstraints(ca=False, path_length=None), critical=True
    ).add_extension(
        x509.KeyUsage(
            digital_signature=True,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=False,
            crl_sign=False,
            encipher_only=False,
            decipher_only=False,
        ),
        critical=True,
    ).add_extension(
        x509.ExtendedKeyUsage(eku), critical=False
    ).add_extension(
        x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
        critical=False,
    ).add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            issuer_ski
        ),
        critical=False,
    )
    return builder.sign(ca_key, hashes.SHA256()), key


def _self_signed_server(
    common_name: str,
) -> tuple[x509.Certificate, EllipticCurvePrivateKey]:
    key: EllipticCurvePrivateKey = ec.generate_private_key(
        ec.SECP256R1()
    )
    now: datetime = datetime.now(tz=UTC)
    subject: x509.Name = _name(common_name)
    builder: x509.CertificateBuilder = x509.CertificateBuilder(
    ).subject_name(
        subject
    ).issuer_name(
        subject
    ).public_key(
        key.public_key()
    ).serial_number(
        x509.random_serial_number()
    ).not_valid_before(
        now - timedelta(minutes=5)
    ).not_valid_after(
        now + timedelta(days=1)
    ).add_extension(
        x509.SubjectAlternativeName(
            [
                x509.DNSName('localhost'),
                x509.IPAddress(ipaddress.IPv4Address('127.0.0.1')),
            ]
        ),
        critical=False,
    ).add_extension(
        x509.BasicConstraints(ca=True, path_length=None), critical=True
    ).add_extension(
        x509.KeyUsage(
            digital_signature=True,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=True,
            crl_sign=False,
            encipher_only=False,
            decipher_only=False,
        ),
        critical=True,
    ).add_extension(
        x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
        critical=False,
    )
    return builder.sign(key, hashes.SHA256()), key


def _write_log(container_id: str, filename: str) -> None:
    result: subprocess.CompletedProcess[str] = subprocess.run(
        ['docker', 'logs', container_id],
        capture_output=True,
        text=True,
    )
    output: str = f'{result.stdout}\n{result.stderr}'
    Path(filename).write_text(output)


@unittest.skipUnless(_ANGIE_READY, _SKIP_REASON)
class TestTlsHybridGroups(unittest.TestCase):
    tmpdir: str
    container_id: str
    mandatory_port: int
    opportunistic_port: int
    root_ca_file: str
    opportunistic_cert_file: str
    member_cert: tuple[str, str]
    service_cert: tuple[str, str]
    mandatory_log: str
    opportunistic_log: str
    upstream_log: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix='byoda-tls-groups-')
        os.chmod(cls.tmpdir, 0o755)
        certs_dir: str = os.path.join(cls.tmpdir, 'certs')
        logs_dir: str = os.path.join(cls.tmpdir, 'logs')
        os.makedirs(certs_dir)
        os.makedirs(logs_dir)
        os.chmod(certs_dir, 0o755)
        os.chmod(logs_dir, 0o777)

        cls.original_server: object = getattr(config, 'server', None)
        cls.original_overrides: dict[str, str] = dict(
            config.root_ca_fingerprint_overrides
        )
        asyncio.run(cls._create_byoda_secrets(certs_dir))

        opp_cert: x509.Certificate
        opp_key: EllipticCurvePrivateKey
        opp_cert, opp_key = _self_signed_server('localhost')
        cls.opportunistic_cert_file = os.path.join(
            certs_dir, 'opportunistic.pem'
        )
        _write_pem(
            os.path.join(certs_dir, 'opportunistic.pem'),
            _cert_pem(opp_cert),
        )
        _write_pem(
            os.path.join(certs_dir, 'opportunistic.key'),
            _private_key_pem(opp_key),
        )

        cls.mandatory_log = os.path.join(logs_dir, 'mandatory.log')
        cls.opportunistic_log = os.path.join(
            logs_dir, 'opportunistic.log'
        )
        cls.upstream_log = os.path.join(logs_dir, 'upstream.log')
        conf_path: str = os.path.join(cls.tmpdir, 'angie.conf')
        Path(conf_path).write_text(cls._angie_config())

        cls.mandatory_port = _free_port()
        cls.opportunistic_port = _free_port()
        name: str = f'byoda-pq-tls-{uuid4().hex[:8]}'
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [
                'docker', 'run', '-d', '--rm',
                '--name', name,
                '-p', f'127.0.0.1:{cls.mandatory_port}:{MANDATORY_PORT}',
                '-p',
                f'127.0.0.1:{cls.opportunistic_port}:'
                f'{OPPORTUNISTIC_PORT}',
                '-v', f'{certs_dir}:/certs:ro',
                '-v', f'{logs_dir}:/logs',
                '-v', f'{conf_path}:{CONTAINER_CONF}:ro',
                IMAGE,
                'angie', '-g', 'daemon off;',
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f'Failed to start Angie container: {result.stderr}'
            )
        cls.container_id = result.stdout.strip()
        try:
            cls._wait_for_port(cls.mandatory_port)
            cls._wait_for_port(cls.opportunistic_port)
        except Exception:
            _write_log(
                cls.container_id, os.path.join(logs_dir, 'docker.log')
            )
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, 'container_id', None):
            subprocess.run(
                ['docker', 'stop', cls.container_id],
                capture_output=True,
                text=True,
            )
        config.server = cls.original_server
        config.root_ca_fingerprint_overrides.clear()
        config.root_ca_fingerprint_overrides.update(
            cls.original_overrides
        )
        config.validated_certs.clear()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    @classmethod
    async def _create_byoda_secrets(cls, certs_dir: str) -> None:
        network: Network = await Network.create(
            NETWORK, cls.tmpdir, 'byoda'
        )
        backend: object = network.paths.storage_driver
        config.server = SimpleNamespace(
            network=network,
            paths=network.paths,
            document_store=SimpleNamespace(backend=backend),
            local_storage=backend,
            data_store=None,
            cache_store=None,
        )
        config.validated_certs.clear()
        shutil.copy(
            SCHEMA_PATH, os.path.join(cls.tmpdir, SCHEMA_FILE)
        )
        service: Service = Service(network=network)
        await service.examine_servicecontract(SCHEMA_FILE)
        await service.create_secrets(
            network.services_ca, local=True
        )
        members_ca = service.members_ca
        service_ca = service.service_ca
        services_ca = network.services_ca
        root_ca = network.root_ca

        cls.root_ca_file = os.path.join(certs_dir, 'root-ca.pem')
        _write_pem(cls.root_ca_file, _cert_pem(root_ca.cert))

        intermediates: list[x509.Certificate] = [
            members_ca.cert,
            service_ca.cert,
            services_ca.cert,
        ]
        client_ca_chain: list[x509.Certificate] = (
            intermediates + [root_ca.cert]
        )
        _write_pem(
            os.path.join(certs_dir, 'client-ca-chain.pem'),
            _ca_bundle(client_ca_chain),
        )

        member_leaf: x509.Certificate
        member_key: EllipticCurvePrivateKey
        member_leaf, member_key = _tls_leaf(
            members_ca.cert,
            members_ca.private_key,
            'localhost',
            [
                ExtendedKeyUsageOID.CLIENT_AUTH,
                ExtendedKeyUsageOID.SERVER_AUTH,
            ],
        )
        _write_pem(
            os.path.join(certs_dir, 'server-chain.pem'),
            _ca_bundle([member_leaf] + intermediates),
        )
        _write_pem(
            os.path.join(certs_dir, 'server.key'),
            _private_key_pem(member_key),
        )
        member_cert_path: str = os.path.join(
            certs_dir, 'member-client.pem'
        )
        member_key_path: str = os.path.join(
            certs_dir, 'member-client.key'
        )
        _write_pem(
            member_cert_path,
            _ca_bundle([member_leaf] + intermediates),
        )
        _write_pem(member_key_path, _private_key_pem(member_key))
        cls.member_cert = (member_cert_path, member_key_path)

        service_leaf: x509.Certificate
        service_key: EllipticCurvePrivateKey
        service_leaf, service_key = _tls_leaf(
            service_ca.cert,
            service_ca.private_key,
            'localhost',
            [
                ExtendedKeyUsageOID.CLIENT_AUTH,
                ExtendedKeyUsageOID.SERVER_AUTH,
            ],
        )
        service_cert_path: str = os.path.join(
            certs_dir, 'service-client.pem'
        )
        service_key_path: str = os.path.join(
            certs_dir, 'service-client.key'
        )
        _write_pem(
            service_cert_path,
            _ca_bundle([service_leaf, service_ca.cert, services_ca.cert]),
        )
        _write_pem(service_key_path, _private_key_pem(service_key))
        cls.service_cert = (service_cert_path, service_key_path)

    @classmethod
    def _angie_config(cls) -> str:
        return f'''worker_processes 1;
pid /tmp/angie.pid;
error_log /logs/error.log info;

events {{
    worker_connections 128;
}}

http {{
    log_format hybrid '$remote_addr $request $status '
                      'curve=$ssl_curve';

    server {{
        listen {MANDATORY_PORT} ssl;
        server_name localhost;

        ssl_certificate /certs/server-chain.pem;
        ssl_certificate_key /certs/server.key;
        ssl_protocols TLSv1.3;
        ssl_ecdh_curve X25519MLKEM768;

        ssl_verify_client optional;
        ssl_client_certificate /certs/client-ca-chain.pem;
        ssl_verify_depth 3;

        access_log /logs/mandatory.log hybrid;

        location = /upstream {{
            proxy_pass https://127.0.0.1:{UPSTREAM_PORT}/;
            proxy_ssl_verify off;
            proxy_ssl_server_name on;
            proxy_ssl_name localhost;
            proxy_ssl_conf_command Groups X25519MLKEM768;
        }}

        location / {{
            return 200 'mandatory\\n';
        }}
    }}

    server {{
        listen {OPPORTUNISTIC_PORT} ssl;
        server_name localhost;

        ssl_certificate /certs/opportunistic.pem;
        ssl_certificate_key /certs/opportunistic.key;
        ssl_protocols TLSv1.3 TLSv1.2;
        ssl_ecdh_curve X25519MLKEM768:X25519:secp384r1;

        ssl_verify_client optional;
        ssl_client_certificate /certs/client-ca-chain.pem;
        ssl_verify_depth 3;

        access_log /logs/opportunistic.log hybrid;

        location / {{
            return 200 'opportunistic\\n';
        }}
    }}

    server {{
        listen {UPSTREAM_PORT} ssl;
        server_name localhost;

        ssl_certificate /certs/server-chain.pem;
        ssl_certificate_key /certs/server.key;
        ssl_protocols TLSv1.3;
        ssl_ecdh_curve X25519MLKEM768;

        access_log /logs/upstream.log hybrid;

        location / {{
            return 200 'upstream\\n';
        }}
    }}
}}
'''

    @classmethod
    def _wait_for_port(cls, port: int) -> None:
        '''
        Waits until a TLS handshake succeeds: docker's port proxy accepts
        TCP connections before Angie listens, so a TCP connect alone
        does not prove that the server is ready
        '''

        context: ssl.SSLContext = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        deadline: float = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(
                    ('127.0.0.1', port), timeout=0.5
                ) as sock:
                    with context.wrap_socket(
                        sock, server_hostname='localhost'
                    ):
                        return
            except (OSError, ssl.SSLError):
                time.sleep(0.1)
        raise TimeoutError(f'Port {port} did not accept TLS handshakes')

    def _log_offset(self, path: str) -> int:
        return os.path.getsize(path) if os.path.exists(path) else 0

    def _new_log(self, path: str, offset: int) -> str:
        deadline: float = time.monotonic() + 5.0
        data: str = ''
        while time.monotonic() < deadline:
            if os.path.exists(path):
                with open(path) as file_desc:
                    file_desc.seek(offset)
                    data = file_desc.read()
                if data.strip():
                    return data
            time.sleep(0.05)
        return data

    def _get(
        self,
        port: int,
        path: str,
        ca_file: str,
        client_cert: tuple[str, str] | None,
    ) -> int:
        ctx: ssl.SSLContext = create_ssl_context(ca_file, client_cert)
        with SyncHttpClient(
            verify=ctx, http2=False, timeout=10.0
        ) as client:
            response = client.get(f'https://127.0.0.1:{port}{path}')
            return response.status_code

    def _assert_curve_logged(
        self, log_path: str, offset: int, request_path: str
    ) -> None:
        lines: str = self._new_log(log_path, offset)
        matching: list[str] = [
            line for line in lines.splitlines()
            if request_path in line
        ]
        self.assertTrue(
            matching,
            f'No access log line for {request_path} in {log_path}: '
            f'{lines!r}',
        )
        for line in matching:
            self.assertIn(
                f'curve={HYBRID_CURVE}',
                line,
                f'Unexpected negotiated group: {line}',
            )

    def test_pod_to_pod(self) -> None:
        offset: int = self._log_offset(self.mandatory_log)
        status: int = self._get(
            self.mandatory_port, '/pod-to-pod',
            self.root_ca_file, self.member_cert
        )
        self.assertEqual(status, 200)
        self._assert_curve_logged(
            self.mandatory_log, offset, '/pod-to-pod'
        )

    def test_pod_to_service_server(self) -> None:
        offset: int = self._log_offset(self.mandatory_log)
        status: int = self._get(
            self.mandatory_port, '/pod-to-service',
            self.root_ca_file, self.member_cert
        )
        self.assertEqual(status, 200)
        self._assert_curve_logged(
            self.mandatory_log, offset, '/pod-to-service'
        )

    def test_pod_to_directory(self) -> None:
        offset: int = self._log_offset(self.opportunistic_log)
        status: int = self._get(
            self.opportunistic_port, '/pod-to-directory',
            self.opportunistic_cert_file, self.member_cert
        )
        self.assertEqual(status, 200)
        self._assert_curve_logged(
            self.opportunistic_log, offset, '/pod-to-directory'
        )

    def test_service_server_to_directory(self) -> None:
        offset: int = self._log_offset(self.opportunistic_log)
        status: int = self._get(
            self.opportunistic_port, '/service-to-directory',
            self.opportunistic_cert_file, self.service_cert
        )
        self.assertEqual(status, 200)
        self._assert_curve_logged(
            self.opportunistic_log, offset, '/service-to-directory'
        )

    def test_angie_to_upstream(self) -> None:
        mandatory_offset: int = self._log_offset(self.mandatory_log)
        upstream_offset: int = self._log_offset(self.upstream_log)
        status: int = self._get(
            self.mandatory_port, '/upstream',
            self.root_ca_file, self.member_cert
        )
        self.assertEqual(status, 200)
        self._assert_curve_logged(
            self.mandatory_log, mandatory_offset, '/upstream'
        )
        self._assert_curve_logged(
            self.upstream_log, upstream_offset, '/'
        )

    def _openssl_s_client(self, port: int) -> tuple[int, str]:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [
                'docker', 'exec', '-i', self.container_id,
                'openssl', 's_client',
                '-connect', f'127.0.0.1:{port}',
                '-groups', CLASSICAL_GROUPS,
                '-tls1_3',
                '-servername', 'localhost',
            ],
            input='',
            capture_output=True,
            text=True,
            timeout=20,
        )
        return result.returncode, f'{result.stdout}\n{result.stderr}'

    def test_classical_only_groups_rejected_by_mandatory(self) -> None:
        returncode: int
        output: str
        returncode, output = self._openssl_s_client(MANDATORY_PORT)
        self.assertNotEqual(
            returncode, 0,
            f'Mandatory server accepted classical groups: {output}',
        )

    def test_classical_groups_accepted_by_opportunistic(self) -> None:
        returncode: int
        output: str
        returncode, output = self._openssl_s_client(OPPORTUNISTIC_PORT)
        self.assertEqual(
            returncode, 0,
            f'Opportunistic server rejected classical groups: {output}',
        )


if __name__ == '__main__':
    unittest.main()
