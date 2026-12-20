#!/usr/bin/env python3

'''
Integration benchmark for the hybrid post-quantum scale budget

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import re
import shutil
import statistics
import tempfile
import time
import unittest

from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4
from unittest.mock import AsyncMock
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey

from byoda import config
from byoda.datamodel.data_proxy import DataProxy
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.secrets.cert_validator import CertProfile
from byoda.secrets.cert_validator import CertValidator
from byoda.secrets.cert_validator import ExpectedIdentity
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.hybrid_signature import SignaturePurpose
from byoda.secrets.hybrid_signature import hybrid_sign
from byoda.secrets.hybrid_signature import hybrid_verify
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.secret import Secret

NETWORK: str = 'test.net'
SERVICE_ID: int = 12345678
SCHEMA_FILE: str = 'schema.json'
SCHEMA_PATH: str = 'tests/collateral/dummy-unsigned-service-schema.json'
POD_COUNT: int = 50
QUERY_COUNT: int = 100
RUN_COUNT: int = 1_000
HYBRID_VERIFY_MAX_CPU: float = 0.0005
PATH_VALIDATION_MAX_CPU: float = 0.002
CACHE_OVERHEAD_MAX: float = 0.05

FILTER: dict[str, dict[str, str]] = {
    'creator': {'eq': 'alice'},
}
RELATIONS: list[str] = ['friend']
UUID_PATTERN: re.Pattern[str] = re.compile(
    r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-'
    r'[0-9a-f]{4}-[0-9a-f]{12}'
)


def _median_cpu_ms(samples: list[float]) -> float:
    return statistics.median(samples) * 1_000


class _Pod:
    def __init__(
        self,
        secret: MemberDataSecret,
        signature: HybridSignature,
        cert_pem: str,
    ) -> None:
        self.member_id: UUID = secret.member_id
        self.ecdsa_b64: str = signature.ecdsa_b64()
        self.mldsa_b64: str = signature.mldsa_b64()
        self.cert_pem: str = cert_pem


class TestHybridBenchmark(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir: str = tempfile.mkdtemp(prefix='byoda-benchmark-')
        self.original_server: object = getattr(config, 'server', None)
        self.network: Network = await Network.create(
            NETWORK, self.tmpdir, 'byoda'
        )
        self.network.roles = [ServerRole.Pod]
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
        shutil.copy(SCHEMA_PATH, os.path.join(self.tmpdir, SCHEMA_FILE))
        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract(SCHEMA_FILE)
        await self.service.create_secrets(
            self.network.services_ca, local=True
        )
        self.data_secret: MemberDataSecret = await self._issue_data_secret()
        self.timestamp: datetime = datetime.now(tz=UTC)

    async def asyncTearDown(self) -> None:
        config.server = self.original_server
        config.validated_certs.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _issue_data_secret(self) -> MemberDataSecret:
        secret: MemberDataSecret = MemberDataSecret(
            uuid4(), self.service.service_id
        )
        csr = await secret.create_csr()
        secret.from_signed_cert(self.service.members_ca.sign_csr(csr))
        return secret

    def _expected(self, member_id: UUID) -> ExpectedIdentity:
        return ExpectedIdentity(
            IdType.MEMBER_DATA,
            NETWORK,
            entity_id=member_id,
            service_id=self.service.service_id,
        )

    async def test_hybrid_signature_verify_cpu(self) -> None:
        ec_key = ec.generate_private_key(ec.SECP256R1())
        mldsa_key: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        message: bytes = b'benchmark message'
        signature: HybridSignature = hybrid_sign(
            ec_key, mldsa_key, SignaturePurpose.DATA_PROXY_REQUEST, message
        )
        ec_pub = ec_key.public_key()
        mldsa_pub = mldsa_key.public_key()
        for _ in range(20):
            hybrid_verify(
                ec_pub, mldsa_pub, signature,
                SignaturePurpose.DATA_PROXY_REQUEST, message
            )

        samples: list[float] = []
        for _ in range(RUN_COUNT):
            started: float = time.process_time()
            hybrid_verify(
                ec_pub, mldsa_pub, signature,
                SignaturePurpose.DATA_PROXY_REQUEST, message
            )
            samples.append(time.process_time() - started)

        median_ms: float = _median_cpu_ms(samples)
        print(
            f'\nhybrid_verify median CPU time: {median_ms:.4f} ms '
            f'(budget {HYBRID_VERIFY_MAX_CPU * 1_000:.1f} ms)'
        )
        self.assertLess(median_ms / 1_000, HYBRID_VERIFY_MAX_CPU)

    async def test_uncached_path_validation_cpu(self) -> None:
        secret: MemberDataSecret = self.data_secret
        validator: CertValidator = CertValidator(self.network.root_ca.cert)
        chain = list(secret.cert_chain)
        expected: ExpectedIdentity = self._expected(secret.member_id)
        for _ in range(5):
            validator.validate(
                secret.cert, chain, CertProfile.DATA_LEAF, expected
            )

        samples: list[float] = []
        for _ in range(RUN_COUNT):
            started: float = time.process_time()
            validator.validate(
                secret.cert, chain, CertProfile.DATA_LEAF, expected
            )
            samples.append(time.process_time() - started)

        median_ms: float = _median_cpu_ms(samples)
        print(
            f'\nCertValidator.validate median CPU time: '
            f'{median_ms:.4f} ms '
            f'(budget {PATH_VALIDATION_MAX_CPU * 1_000:.1f} ms)'
        )
        self.assertLess(
            median_ms / 1_000, PATH_VALIDATION_MAX_CPU
        )

    async def _build_pods(self) -> list[_Pod]:
        pods: list[_Pod] = []
        for _ in range(POD_COUNT):
            secret: MemberDataSecret = await self._issue_data_secret()
            secret.validate_cached()
            plaintext: bytes = DataProxy._create_plaintext(
                SERVICE_ID, RELATIONS, FILTER, self.timestamp,
                secret.member_id, signature_format_version=3,
            )
            signature: HybridSignature = secret.sign_message(
                plaintext, SignaturePurpose.DATA_PROXY_REQUEST
            )
            pods.append(
                _Pod(secret, signature, secret.certchain_as_pem())
            )
        return pods

    async def _run_recursive_queries(self, pods: list[_Pod]) -> None:
        for pod in pods:
            await DataProxy.verify_signature(
                SERVICE_ID,
                RELATIONS,
                FILTER,
                self.timestamp,
                pod.member_id,
                pod.ecdsa_b64,
                pod.mldsa_b64,
                3,
            )

    async def _measure_queries(
        self, pods: list[_Pod], stub_validation: bool
    ) -> float:
        certs: dict[str, str] = {
            str(pod.member_id): pod.cert_pem for pod in pods
        }

        async def fake_download(
            url: str, *args: object, **kwargs: object
        ) -> str:
            match: re.Match[str] | None = UUID_PATTERN.search(url)
            if match is None:
                raise RuntimeError(f'No member ID in URL {url}')
            return certs[match.group(0)]

        def skip_validation(
            secret: Secret, expected: ExpectedIdentity | None = None
        ) -> None:
            secret.validated = True

        config.validated_certs.clear()
        patches: list[object] = [
            patch(
                'byoda.secrets.secret.Secret.download',
                new=AsyncMock(side_effect=fake_download),
            )
        ]
        if stub_validation:
            patches.append(
                patch.object(
                    Secret, 'validate_cached', new=skip_validation
                )
            )
        with patches[0]:
            extra = patches[1] if stub_validation else None
            if extra is not None:
                extra.__enter__()
            try:
                samples: list[float] = []
                for _ in range(QUERY_COUNT):
                    started: float = time.process_time()
                    await self._run_recursive_queries(pods)
                    samples.append(time.process_time() - started)
            finally:
                if extra is not None:
                    extra.__exit__(None, None, None)
        return statistics.median(samples)

    async def test_recursive_query_validation_overhead(self) -> None:
        pods: list[_Pod] = await self._build_pods()

        cached_median: float = await self._measure_queries(
            pods, stub_validation=False
        )
        stub_median: float = await self._measure_queries(
            pods, stub_validation=True
        )
        overhead: float = (
            (cached_median - stub_median) / stub_median
            if stub_median > 0 else 0.0
        )
        print(
            f'\n50-pod recursive query median CPU time: '
            f'cached validation {cached_median * 1_000:.4f} ms, '
            f'stubbed validation {stub_median * 1_000:.4f} ms, '
            f'overhead {overhead * 100:.2f}% '
            f'(budget {CACHE_OVERHEAD_MAX * 100:.0f}%)'
        )
        self.assertLess(overhead, CACHE_OVERHEAD_MAX)


if __name__ == '__main__':
    unittest.main()
