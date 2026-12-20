#!/usr/bin/env python3

'''
Test cases for hybrid certificate issuance: self-signed root, CSRs and
sign_csr

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import shutil
import unittest

from copy import copy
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
from cryptography.x509.oid import NameOID
from pyasn1.codec.der import decoder
from pyasn1.codec.der import encoder
from pyasn1.type import univ
from pyasn1_modules import rfc2986

from byoda import config
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.secrets import altsig
from byoda.secrets.altsig import OID_ALT_SIGNATURE_ALGORITHM
from byoda.secrets.altsig import OID_ALT_SIGNATURE_VALUE
from byoda.secrets.altsig import OID_SUBJECT_ALT_PUBLIC_KEY_INFO
from byoda.secrets.data_secret import DataSecret
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.member_secret import MemberSecret
from byoda.secrets.secret import Secret
from byoda.secrets.serviceca_secret import ServiceCaSecret

TEST_DIR: str = '/tmp/byoda-tests/hybrid-issuance'
NETWORK: str = 'test.net'
SCHEMA_FILE: str = 'addressbook.json'


def _network_namespace(network: Network) -> SimpleNamespace:
    return SimpleNamespace(name=network.name, paths=copy(network.paths))


def _name(common_name: str) -> x509.Name:
    return x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name)
    ])


def _hybrid_csr(
    common_name: str,
    ec_key: EllipticCurvePrivateKey,
    mldsa_key: MLDSA65PrivateKey,
    sans: list[str] | None = None,
    extended_key_usage: list[x509.ObjectIdentifier] | None = None,
    basic_constraints: x509.BasicConstraints | None = None,
) -> x509.CertificateSigningRequest:
    san_list: list[str] = sans if sans is not None else [common_name]
    builder: x509.CertificateSigningRequestBuilder = \
        x509.CertificateSigningRequestBuilder().subject_name(
            _name(common_name)
        ).add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(san) for san in san_list]
            ),
            critical=True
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
            critical=True
        )
    if extended_key_usage is not None:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage(extended_key_usage), critical=False
        )
    if basic_constraints is not None:
        builder = builder.add_extension(basic_constraints, critical=True)

    return altsig.sign_hybrid_csr(builder, ec_key, mldsa_key)


def _flip_last_alt_signature(value: bytes) -> bytes:
    bits: univ.BitString
    rest: bytes
    bits, rest = decoder.decode(value, asn1Spec=univ.BitString())
    octets: bytearray = bytearray(bits.asOctets())
    octets[-1] ^= 0x01
    flipped: univ.BitString = univ.BitString.fromOctetString(bytes(octets))
    return encoder.encode(flipped)


def _resign_csr_alt_signature(
    csr: x509.CertificateSigningRequest,
    ec_key: EllipticCurvePrivateKey,
) -> x509.CertificateSigningRequest:
    request: rfc2986.CertificationRequest
    rest: bytes
    request, rest = decoder.decode(
        csr.public_bytes(serialization.Encoding.DER),
        asn1Spec=rfc2986.CertificationRequest()
    )
    info: rfc2986.CertificationRequestInfo = \
        request['certificationRequestInfo']
    for attribute in info['attributes']:
        if str(attribute['type']) == OID_ALT_SIGNATURE_VALUE:
            old_value: bytes = bytes(attribute['values'][0])
            attribute['values'][0] = univ.Any(
                _flip_last_alt_signature(old_value)
            )
    info_der: bytes = encoder.encode(info)
    signature: bytes = ec_key.sign(info_der, ec.ECDSA(hashes.SHA256()))
    request['signature'] = univ.BitString.fromOctetString(signature)
    der: bytes = encoder.encode(request)
    return x509.load_der_x509_csr(der)


def _ski(cert: x509.Certificate) -> bytes:
    extension: x509.Extension[x509.SubjectKeyIdentifier] = \
        cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    return extension.value.digest


def _aki(cert: x509.Certificate) -> bytes:
    extension: x509.Extension[x509.AuthorityKeyIdentifier] = \
        cert.extensions.get_extension_for_class(
            x509.AuthorityKeyIdentifier
        )
    key_identifier: bytes | None = extension.value.key_identifier
    if key_identifier is None:
        raise AssertionError('Certificate has no AKI key identifier')
    return key_identifier


class TestHybridIssuance(unittest.IsolatedAsyncioTestCase):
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
        self.service: Service = Service(network=self.network)
        await self.service.examine_servicecontract(SCHEMA_FILE)
        await self.service.create_secrets(self.network.services_ca,
                                          local=True)
        self.original_server: object = getattr(config, 'server', None)
        config.server = SimpleNamespace(network=self.network)

    async def asyncTearDown(self) -> None:
        config.server = self.original_server

    async def _member_data(
        self, member_id: UUID | None = None
    ) -> MemberDataSecret:
        if member_id is None:
            member_id = uuid4()
        secret = MemberDataSecret(member_id, self.service.service_id)
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        secret.from_signed_cert(self.service.members_ca.sign_csr(csr))
        return secret

    async def _member_tls(
        self, member_id: UUID | None = None
    ) -> MemberSecret:
        if member_id is None:
            member_id = uuid4()
        secret = MemberSecret(
            member_id, self.service.service_id,
            paths=copy(self.network.paths), network_name=NETWORK
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        secret.from_signed_cert(self.service.members_ca.sign_csr(csr))
        return secret

    def test_root_is_hybrid(self) -> None:
        root: x509.Certificate = self.network.root_ca.cert
        oids: set[str] = {
            extension.oid.dotted_string
            for extension in root.extensions
        }
        for oid in (
            OID_SUBJECT_ALT_PUBLIC_KEY_INFO, OID_ALT_SIGNATURE_ALGORITHM,
            OID_ALT_SIGNATURE_VALUE,
        ):
            self.assertIn(oid, oids)
        self.assertTrue(altsig.has_alt_extensions(root))
        root_key = altsig.alt_public_key(root)
        altsig.verify_alt_signature(root, root_key)

    async def test_ca_chain_hybrid(self) -> None:
        member_data = await self._member_data()
        chain: list[tuple[Secret, Secret]] = [
            (self.network.services_ca, self.network.root_ca),
            (self.service.service_ca, self.network.services_ca),
            (self.service.members_ca, self.service.service_ca),
            (member_data, self.service.members_ca),
        ]
        for child, issuer in chain:
            altsig.verify_alt_signature(
                child.cert, altsig.alt_public_key(issuer.cert)
            )

    async def test_tls_leaf_is_classical(self) -> None:
        member = await self._member_tls()
        self.assertFalse(altsig.has_alt_extensions(member.cert))

    async def test_data_leaf_has_no_tls_eku(self) -> None:
        member_data = await self._member_data()
        extension: x509.Extension[x509.ExtendedKeyUsage] = \
            member_data.cert.extensions.get_extension_for_class(
                x509.ExtendedKeyUsage
            )
        usages: list[x509.ObjectIdentifier] = list(extension.value)
        self.assertNotIn(
            x509.ExtendedKeyUsageOID.SERVER_AUTH, usages
        )
        self.assertNotIn(
            x509.ExtendedKeyUsageOID.CLIENT_AUTH, usages
        )
        self.assertEqual(usages, DataSecret._EXTENDED_KEY_USAGE)

    async def test_pathlen(self) -> None:
        services_ca = self.network.services_ca.cert
        service_ca = self.service.service_ca.cert
        members_ca = self.service.members_ca.cert
        self.assertEqual(self._path_length(services_ca), 2)
        self.assertEqual(self._path_length(service_ca), 1)
        self.assertEqual(self._path_length(members_ca), 0)

    @staticmethod
    def _path_length(cert: x509.Certificate) -> int | None:
        extension: x509.Extension[x509.BasicConstraints] = \
            cert.extensions.get_extension_for_class(x509.BasicConstraints)
        return extension.value.path_length

    async def test_ski_aki(self) -> None:
        member_data = await self._member_data()
        member_tls = await self._member_tls()
        pairs: list[tuple[Secret, Secret]] = [
            (self.network.services_ca, self.network.root_ca),
            (self.network.accounts_ca, self.network.root_ca),
            (self.service.service_ca, self.network.services_ca),
            (self.service.members_ca, self.service.service_ca),
            (self.service.apps_ca, self.service.service_ca),
            (member_data, self.service.members_ca),
            (member_tls, self.service.members_ca),
        ]
        for child, issuer in pairs:
            self.assertEqual(
                _aki(child.cert), _ski(issuer.cert),
                msg=f'{type(child).__name__} AKI mismatch'
            )

    async def test_data_csr_without_alt_rejected(self) -> None:
        common_name: str = MemberDataSecret.create_common_name(
            uuid4(), self.service.service_id, NETWORK
        )
        csr: x509.CertificateSigningRequest = await Secret().create_csr(
            common_name
        )
        with self.assertRaises(ValueError):
            self.service.members_ca.sign_csr(csr)

    async def test_data_csr_bad_alt_signature_rejected(self) -> None:
        secret = MemberDataSecret(uuid4(), self.service.service_id)
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        tampered: x509.CertificateSigningRequest = _resign_csr_alt_signature(
            csr, secret.private_key
        )
        with self.assertRaises(ValueError):
            self.service.members_ca.sign_csr(tampered)

    def _tls_hybrid_csr(self) -> x509.CertificateSigningRequest:
        member_id: UUID = uuid4()
        common_name: str = MemberSecret.create_commonname(
            member_id, self.service.service_id, NETWORK
        )
        ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        mldsa_key: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        return _hybrid_csr(common_name, ec_key, mldsa_key)

    async def test_tls_csr_with_alt_rejected(self) -> None:
        csr: x509.CertificateSigningRequest = self._tls_hybrid_csr()
        with self.assertRaises(ValueError):
            self.service.members_ca.sign_csr(csr)

    async def test_sign_csr_with_expire_still_reviews(self) -> None:
        csr: x509.CertificateSigningRequest = self._tls_hybrid_csr()
        with self.assertRaises(ValueError):
            self.service.members_ca.sign_csr(csr, expire=30)

    async def test_data_csr_requesting_ca_rejected(self) -> None:
        member_id: UUID = uuid4()
        secret = MemberDataSecret(member_id, self.service.service_id)
        ec_key: EllipticCurvePrivateKey = secret.generate_private_key()
        mldsa_key: MLDSA65PrivateKey = secret.mldsa_private_key
        common_name: str = MemberDataSecret.create_common_name(
            member_id, self.service.service_id, NETWORK
        )
        csr: x509.CertificateSigningRequest = _hybrid_csr(
            common_name, ec_key, mldsa_key,
            basic_constraints=x509.BasicConstraints(
                ca=True, path_length=0
            ),
        )
        with self.assertRaises(ValueError):
            self.service.members_ca.sign_csr(csr)

    async def test_issued_extensions_from_profile(self) -> None:
        member_id: UUID = uuid4()
        secret = MemberDataSecret(member_id, self.service.service_id)
        ec_key: EllipticCurvePrivateKey = secret.generate_private_key()
        mldsa_key: MLDSA65PrivateKey = secret.mldsa_private_key
        common_name: str = MemberDataSecret.create_common_name(
            member_id, self.service.service_id, NETWORK
        )
        csr: x509.CertificateSigningRequest = _hybrid_csr(
            common_name, ec_key, mldsa_key,
            extended_key_usage=[
                x509.ExtendedKeyUsageOID.SERVER_AUTH,
                x509.ExtendedKeyUsageOID.CLIENT_AUTH,
            ],
        )
        cert_chain = self.service.members_ca.sign_csr(csr)
        cert: x509.Certificate = cert_chain.signed_cert
        eku: list[x509.ObjectIdentifier] = list(
            cert.extensions.get_extension_for_class(
                x509.ExtendedKeyUsage
            ).value
        )
        self.assertEqual(eku, DataSecret._EXTENDED_KEY_USAGE)
        constraints: x509.BasicConstraints = \
            cert.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
        self.assertFalse(constraints.ca)

        service_ca = ServiceCaSecret(
            self.service.service_id, _network_namespace(self.network)
        )
        ca_ec_key: EllipticCurvePrivateKey = \
            service_ca.generate_private_key()
        ca_mldsa_key: MLDSA65PrivateKey = service_ca.mldsa_private_key
        ca_common_name: str = (
            f'service-ca.{IdType.SERVICE_CA.value}'
            f'{self.service.service_id}.{NETWORK}'
        )
        ca_csr: x509.CertificateSigningRequest = _hybrid_csr(
            ca_common_name, ca_ec_key, ca_mldsa_key
        )
        ca_chain = self.network.services_ca.sign_csr(ca_csr)
        ca_constraints: x509.BasicConstraints = \
            ca_chain.signed_cert.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
        self.assertTrue(ca_constraints.ca)
        self.assertEqual(ca_constraints.path_length, 1)

    def test_root_aki(self) -> None:
        root: x509.Certificate = self.network.root_ca.cert
        self.assertEqual(_aki(root), _ski(root))


if __name__ == '__main__':
    unittest.main()
