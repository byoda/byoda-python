#!/usr/bin/env python3

'''
Integration test: Bouncy Castle verifies BYODA-produced hybrid
certificates and CSRs.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import shutil
import subprocess
import tempfile
import unittest

from datetime import datetime
from datetime import timedelta
from datetime import timezone

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.x509.oid import NameOID

from byoda.secrets.altsig import sign_hybrid_certificate
from byoda.secrets.altsig import sign_hybrid_csr

IMAGE: str = 'byoda-pq-vectors'
ROOT_NAME: str = 'root-ca.test.net'
LEAF_NAME: str = 'leaf.test.net'


def _docker_image_available() -> bool:
    if shutil.which('docker') is None:
        return False
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            ['docker', 'image', 'inspect', IMAGE],
            capture_output=True,
            text=True
        )
    except OSError:
        return False
    return result.returncode == 0


def _name(common_name: str) -> x509.Name:
    attribute: x509.NameAttribute = x509.NameAttribute(
        NameOID.COMMON_NAME, common_name
    )
    return x509.Name([attribute])


def _builder(
    subject_cn: str, issuer_cn: str,
    subject_pub: EllipticCurvePublicKey, serial: int
) -> x509.CertificateBuilder:
    not_before: datetime = datetime(
        2026, 1, 1, tzinfo=timezone.utc
    )
    not_after: datetime = not_before + timedelta(days=3650)
    builder: x509.CertificateBuilder = x509.CertificateBuilder()
    builder = builder.subject_name(_name(subject_cn))
    builder = builder.issuer_name(_name(issuer_cn))
    builder = builder.public_key(subject_pub)
    builder = builder.serial_number(serial)
    builder = builder.not_valid_before(not_before)
    builder = builder.not_valid_after(not_after)
    constraints: x509.BasicConstraints = x509.BasicConstraints(
        ca=True, path_length=None
    )
    return builder.add_extension(constraints, critical=True)


class TestAltSigBcInterop(unittest.TestCase):
    def test_bc_verifies_byoda_certificates_and_csr(self) -> None:
        if not _docker_image_available():
            self.skipTest(
                f'docker or the {IMAGE} image is not available'
            )

        root_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        root_ml: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        leaf_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        leaf_ml: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()

        root_builder: x509.CertificateBuilder = _builder(
            ROOT_NAME, ROOT_NAME, root_ec.public_key(), 1
        )
        root: x509.Certificate = sign_hybrid_certificate(
            root_builder, root_ml.public_key(), root_ec, root_ml
        )

        leaf_builder: x509.CertificateBuilder = _builder(
            LEAF_NAME, ROOT_NAME, leaf_ec.public_key(), 2
        )
        leaf: x509.Certificate = sign_hybrid_certificate(
            leaf_builder, leaf_ml.public_key(), root_ec, root_ml
        )

        csr_builder: x509.CertificateSigningRequestBuilder = \
            x509.CertificateSigningRequestBuilder()
        csr_builder = csr_builder.subject_name(_name(LEAF_NAME))
        csr: x509.CertificateSigningRequest = sign_hybrid_csr(
            csr_builder, leaf_ec, leaf_ml
        )

        with tempfile.TemporaryDirectory() as directory:
            root_path: str = f'{directory}/root.pem'
            leaf_path: str = f'{directory}/leaf.pem'
            csr_path: str = f'{directory}/leaf-csr.pem'
            with open(root_path, 'wb') as file_desc:
                file_desc.write(
                    root.public_bytes(serialization.Encoding.PEM)
                )
            with open(leaf_path, 'wb') as file_desc:
                file_desc.write(
                    leaf.public_bytes(serialization.Encoding.PEM)
                )
            with open(csr_path, 'wb') as file_desc:
                file_desc.write(
                    csr.public_bytes(serialization.Encoding.PEM)
                )

            result: subprocess.CompletedProcess[str] = subprocess.run(
                [
                    'docker', 'run', '--rm',
                    '-v', f'{directory}:/in:ro',
                    IMAGE, 'verify', '/in',
                ],
                capture_output=True,
                text=True
            )
        output: str = f'{result.stdout}\n{result.stderr}'
        self.assertEqual(result.returncode, 0, output)


if __name__ == '__main__':
    unittest.main()
