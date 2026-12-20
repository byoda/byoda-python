#!/usr/bin/env python3

'''
Test cases for X.509 alternative-signature extensions and CSRs

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA44PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA44PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PublicKey
from cryptography.x509.oid import NameOID
from pyasn1.codec.der import decoder
from pyasn1.codec.der import encoder
from pyasn1.type import tag
from pyasn1.type import univ
from pyasn1_modules import rfc2986
from pyasn1_modules import rfc5280

from byoda.secrets.altsig import AltSignatureError
from byoda.secrets.altsig import OID_ALT_SIGNATURE_ALGORITHM
from byoda.secrets.altsig import OID_ALT_SIGNATURE_VALUE
from byoda.secrets.altsig import OID_SUBJECT_ALT_PUBLIC_KEY_INFO
from byoda.secrets.altsig import alt_public_key
from byoda.secrets.altsig import has_alt_extensions
from byoda.secrets.altsig import pre_tbs_certificate
from byoda.secrets.altsig import sign_hybrid_certificate
from byoda.secrets.altsig import sign_hybrid_csr
from byoda.secrets.altsig import verify_alt_signature
from byoda.secrets.altsig import verify_csr_alt_signature

VECTOR_DIR: str = 'tests/collateral/pq/'
ROOT_NAME: str = 'root-ca.test.net'
LEAF_NAME: str = 'leaf.test.net'


def _pyasn1_pre_tbs(cert: x509.Certificate) -> bytes:
    '''
    Reference PreTbsCertificate built with pyasn1: the TBSCertificate
    fields without the signature AlgorithmIdentifier, and the extensions
    without altSignatureValue
    '''

    tbs: rfc5280.TBSCertificate
    tbs, _ = decoder.decode(
        cert.tbs_certificate_bytes, asn1Spec=rfc5280.TBSCertificate()
    )
    fields: list[str] = [
        'version', 'serialNumber', 'issuer', 'validity', 'subject',
        'subjectPublicKeyInfo', 'issuerUniqueID', 'subjectUniqueID',
    ]
    parts: list[bytes] = [
        encoder.encode(tbs[name]) for name in fields if tbs[name].isValue
    ]
    if tbs['extensions'].isValue:
        extensions: rfc5280.Extensions = rfc5280.Extensions().subtype(
            explicitTag=tag.Tag(
                tag.tagClassContext, tag.tagFormatConstructed, 3
            )
        )
        for extension in tbs['extensions']:
            if str(extension['extnID']) != OID_ALT_SIGNATURE_VALUE:
                extensions.append(extension)
        parts.append(encoder.encode(extensions))
    body: bytes = b''.join(parts)
    length: int = len(body)
    if length < 128:
        return b'\x30' + bytes([length]) + body
    size: bytes = length.to_bytes((length.bit_length() + 7) // 8, 'big')
    return b'\x30' + bytes([0x80 | len(size)]) + size + body


def _load_vector(name: str) -> x509.Certificate:
    with open(VECTOR_DIR + name, 'rb') as file_desc:
        data: bytes = file_desc.read()
    return x509.load_pem_x509_certificate(data)


def _load_vector_csr(name: str) -> x509.CertificateSigningRequest:
    with open(VECTOR_DIR + name, 'rb') as file_desc:
        data: bytes = file_desc.read()
    return x509.load_pem_x509_csr(data)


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


def _sign_root(
    ec_key: EllipticCurvePrivateKey, mldsa_key: MLDSA65PrivateKey
) -> x509.Certificate:
    builder: x509.CertificateBuilder = _builder(
        ROOT_NAME, ROOT_NAME, ec_key.public_key(), 1
    )
    return sign_hybrid_certificate(
        builder, mldsa_key.public_key(), ec_key, mldsa_key
    )


def _sign_leaf(
    ec_key: EllipticCurvePrivateKey, mldsa_key: MLDSA65PrivateKey,
    issuer_ec_key: EllipticCurvePrivateKey,
    issuer_mldsa_key: MLDSA65PrivateKey, common_name: str = LEAF_NAME,
    serial: int = 2
) -> x509.Certificate:
    builder: x509.CertificateBuilder = _builder(
        common_name, ROOT_NAME, ec_key.public_key(), serial
    )
    return sign_hybrid_certificate(
        builder, mldsa_key.public_key(), issuer_ec_key, issuer_mldsa_key
    )


def _replace_extension(
    tbs: rfc5280.TBSCertificate, oid: str,
    transform: Callable[[bytes], bytes]
) -> None:
    extensions: rfc5280.Extensions = rfc5280.Extensions().subtype(
        explicitTag=tag.Tag(
            tag.tagClassContext, tag.tagFormatConstructed, 3
        )
    )
    for extension in tbs['extensions']:
        if str(extension['extnID']) == oid:
            value: bytes = bytes(extension['extnValue'])
            new_value: bytes = transform(value)
            extension['extnValue'] = univ.OctetString(new_value)
        extensions.append(extension)
    tbs['extensions'] = extensions


def _drop_extension(tbs: rfc5280.TBSCertificate, oid: str) -> None:
    extensions: rfc5280.Extensions = rfc5280.Extensions().subtype(
        explicitTag=tag.Tag(
            tag.tagClassContext, tag.tagFormatConstructed, 3
        )
    )
    for extension in tbs['extensions']:
        if str(extension['extnID']) != oid:
            extensions.append(extension)
    tbs['extensions'] = extensions


def _resign_certificate(
    cert: x509.Certificate, issuer_ec_key: EllipticCurvePrivateKey,
    mutate: Callable[[rfc5280.TBSCertificate], None]
) -> x509.Certificate:
    asn1_cert: rfc5280.Certificate
    asn1_cert, _ = decoder.decode(
        cert.public_bytes(serialization.Encoding.DER),
        asn1Spec=rfc5280.Certificate()
    )
    tbs: rfc5280.TBSCertificate = asn1_cert['tbsCertificate']
    mutate(tbs)
    tbs_der: bytes = encoder.encode(tbs)
    signature: bytes = issuer_ec_key.sign(
        tbs_der, ec.ECDSA(hashes.SHA256())
    )
    asn1_cert['signature'] = univ.BitString.fromOctetString(signature)
    der: bytes = encoder.encode(asn1_cert)
    return x509.load_der_x509_certificate(der)


def _flip_last_byte(bits_der: bytes) -> bytes:
    bits: univ.BitString
    bits, _ = decoder.decode(bits_der, asn1Spec=univ.BitString())
    octets: bytearray = bytearray(bits.asOctets())
    octets[-1] ^= 0x01
    flipped: univ.BitString = univ.BitString.fromOctetString(bytes(octets))
    return encoder.encode(flipped)


def _replace_csr_attribute(
    attr_type: str, transform: Callable[[bytes], bytes]
) -> Callable[[rfc2986.CertificationRequestInfo], None]:
    def mutate(info: rfc2986.CertificationRequestInfo) -> None:
        for attribute in info['attributes']:
            if str(attribute['type']) == attr_type:
                old: bytes = bytes(attribute['values'][0])
                attribute['values'][0] = univ.Any(transform(old))

    return mutate


def _resign_csr(
    csr: x509.CertificateSigningRequest,
    ec_key: EllipticCurvePrivateKey,
    mutate: Callable[[rfc2986.CertificationRequestInfo], None]
) -> x509.CertificateSigningRequest:
    request: rfc2986.CertificationRequest
    request, _ = decoder.decode(
        csr.public_bytes(serialization.Encoding.DER),
        asn1Spec=rfc2986.CertificationRequest()
    )
    info: rfc2986.CertificationRequestInfo = \
        request['certificationRequestInfo']
    mutate(info)
    info_der: bytes = encoder.encode(info)
    signature: bytes = ec_key.sign(
        info_der, ec.ECDSA(hashes.SHA256())
    )
    request['signature'] = univ.BitString.fromOctetString(signature)
    der: bytes = encoder.encode(request)
    return x509.load_der_x509_csr(der)


class TestAltSig(unittest.TestCase):
    def setUp(self) -> None:
        self.root_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        self.root_ml: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        self.leaf_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        self.leaf_ml: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()

    def _root(self) -> x509.Certificate:
        return _sign_root(self.root_ec, self.root_ml)

    def _leaf(
        self, common_name: str = LEAF_NAME, serial: int = 2
    ) -> x509.Certificate:
        return _sign_leaf(
            self.leaf_ec, self.leaf_ml, self.root_ec, self.root_ml,
            common_name=common_name, serial=serial
        )

    def test_bc_vectors_verify(self) -> None:
        root: x509.Certificate = _load_vector('bc-root.pem')
        intermediate: x509.Certificate = _load_vector(
            'bc-intermediate.pem'
        )
        leaf: x509.Certificate = _load_vector('bc-leaf.pem')
        csr: x509.CertificateSigningRequest = _load_vector_csr(
            'bc-leaf-csr.pem'
        )

        verify_alt_signature(leaf, alt_public_key(intermediate))
        verify_alt_signature(intermediate, alt_public_key(root))
        verify_alt_signature(root, alt_public_key(root))
        csr_key: MLDSA65PublicKey = verify_csr_alt_signature(csr)
        leaf_key: MLDSA65PublicKey = alt_public_key(leaf)
        self.assertEqual(
            csr_key.public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo
            ),
            leaf_key.public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )

    def test_round_trip(self) -> None:
        root: x509.Certificate = self._root()
        leaf: x509.Certificate = self._leaf()
        verify_alt_signature(root, alt_public_key(root))
        verify_alt_signature(leaf, alt_public_key(root))
        leaf.verify_directly_issued_by(root)
        self.assertTrue(has_alt_extensions(root))
        self.assertTrue(has_alt_extensions(leaf))

    def test_extension_order(self) -> None:
        leaf: x509.Certificate = self._leaf()
        oids: list[str] = [
            extension.oid.dotted_string
            for extension in leaf.extensions
        ]
        self.assertEqual(
            oids[-3:],
            [
                OID_SUBJECT_ALT_PUBLIC_KEY_INFO,
                OID_ALT_SIGNATURE_ALGORITHM,
                OID_ALT_SIGNATURE_VALUE,
            ]
        )

    def test_tampered_alt_signature(self) -> None:
        leaf: x509.Certificate = self._leaf()
        root: x509.Certificate = self._root()

        def mutate(tbs: rfc5280.TBSCertificate) -> None:
            _replace_extension(
                tbs, OID_ALT_SIGNATURE_VALUE, _flip_last_byte
            )

        tampered: x509.Certificate = _resign_certificate(
            leaf, self.root_ec, mutate
        )
        with self.assertRaises(AltSignatureError):
            verify_alt_signature(tampered, alt_public_key(root))

    def test_missing_extension(self) -> None:
        leaf: x509.Certificate = self._leaf()
        root: x509.Certificate = self._root()
        oids: list[str] = [
            OID_SUBJECT_ALT_PUBLIC_KEY_INFO,
            OID_ALT_SIGNATURE_ALGORITHM,
            OID_ALT_SIGNATURE_VALUE,
        ]
        for oid in oids:
            with self.subTest(oid=oid):
                def mutate(
                    tbs: rfc5280.TBSCertificate, dropped: str = oid
                ) -> None:
                    _drop_extension(tbs, dropped)

                broken: x509.Certificate = _resign_certificate(
                    leaf, self.root_ec, mutate
                )
                with self.assertRaises(AltSignatureError):
                    alt_public_key(broken)
                with self.assertRaises(AltSignatureError):
                    verify_alt_signature(broken, alt_public_key(root))

    def test_duplicate_extension(self) -> None:
        leaf: x509.Certificate = self._leaf()
        root: x509.Certificate = self._root()

        def mutate(tbs: rfc5280.TBSCertificate) -> None:
            duplicate: rfc5280.Extension | None = None
            for extension in tbs['extensions']:
                if str(extension['extnID']) == OID_ALT_SIGNATURE_ALGORITHM:
                    duplicate = extension
                    break
            if duplicate is not None:
                tbs['extensions'].append(duplicate)

        broken: x509.Certificate = _resign_certificate(
            leaf, self.root_ec, mutate
        )
        with self.assertRaises(AltSignatureError):
            alt_public_key(broken)
        with self.assertRaises(AltSignatureError):
            verify_alt_signature(broken, alt_public_key(root))

    def test_copied_alt_signature(self) -> None:
        leaf: x509.Certificate = self._leaf()
        other: x509.Certificate = self._leaf(
            common_name='other.test.net', serial=3
        )
        root: x509.Certificate = self._root()

        copied_value: bytes | None = None
        for extension in leaf.extensions:
            if extension.oid.dotted_string == OID_ALT_SIGNATURE_VALUE:
                copied_value = extension.value.value
        assert copied_value is not None

        def mutate(tbs: rfc5280.TBSCertificate) -> None:
            _replace_extension(
                tbs, OID_ALT_SIGNATURE_VALUE,
                lambda _value: copied_value
            )

        copied: x509.Certificate = _resign_certificate(
            other, self.root_ec, mutate
        )
        with self.assertRaises(AltSignatureError):
            verify_alt_signature(copied, alt_public_key(root))

    def test_wrong_parameter_set(self) -> None:
        leaf: x509.Certificate = self._leaf()
        wrong_key: MLDSA44PublicKey = (
            MLDSA44PrivateKey.generate().public_key()
        )
        wrong_spki: bytes = wrong_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo
        )

        def mutate(tbs: rfc5280.TBSCertificate) -> None:
            _replace_extension(
                tbs, OID_SUBJECT_ALT_PUBLIC_KEY_INFO,
                lambda _value: wrong_spki
            )

        broken: x509.Certificate = _resign_certificate(
            leaf, self.root_ec, mutate
        )
        with self.assertRaises(AltSignatureError):
            alt_public_key(broken)

    def test_pre_tbs_is_deterministic(self) -> None:
        leaf: x509.Certificate = self._leaf()
        first: bytes = pre_tbs_certificate(leaf)
        second: bytes = pre_tbs_certificate(leaf)
        self.assertEqual(first, second)
        self.assertNotEqual(first, leaf.tbs_certificate_bytes)

    def test_pre_tbs_matches_pyasn1_reference(self) -> None:
        '''
        The DER walk that builds the PreTbsCertificate gives the same bytes
        as decoding and re-encoding the TBSCertificate with pyasn1, for the
        Bouncy Castle vectors and for a BYODA certificate
        '''

        certs: list[x509.Certificate] = [
            _load_vector('bc-root.pem'),
            _load_vector('bc-intermediate.pem'),
            _load_vector('bc-leaf.pem'),
            self._leaf(),
        ]
        for cert in certs:
            with self.subTest(subject=cert.subject.rfc4514_string()):
                self.assertEqual(
                    pre_tbs_certificate(cert), _pyasn1_pre_tbs(cert)
                )

    def test_csr_round_trip(self) -> None:
        builder: x509.CertificateSigningRequestBuilder = \
            x509.CertificateSigningRequestBuilder()
        builder = builder.subject_name(_name(LEAF_NAME))
        constraint: x509.BasicConstraints = x509.BasicConstraints(
            ca=False, path_length=None
        )
        builder = builder.add_extension(constraint, critical=True)
        csr: x509.CertificateSigningRequest = sign_hybrid_csr(
            builder, self.leaf_ec, self.leaf_ml
        )
        self.assertTrue(csr.is_signature_valid)
        public_key: MLDSA65PublicKey = verify_csr_alt_signature(csr)
        self.assertEqual(
            public_key.public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo
            ),
            self.leaf_ml.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        self.assertTrue(has_alt_extensions(csr))
        self.assertEqual(csr.subject, _name(LEAF_NAME))

    def test_csr_bad_alt_signature(self) -> None:
        builder: x509.CertificateSigningRequestBuilder = \
            x509.CertificateSigningRequestBuilder()
        builder = builder.subject_name(_name(LEAF_NAME))
        csr: x509.CertificateSigningRequest = sign_hybrid_csr(
            builder, self.leaf_ec, self.leaf_ml
        )
        tampered: x509.CertificateSigningRequest = _resign_csr(
            csr, self.leaf_ec,
            _replace_csr_attribute(
                OID_ALT_SIGNATURE_VALUE, _flip_last_byte
            )
        )
        with self.assertRaises(AltSignatureError):
            verify_csr_alt_signature(tampered)

    def test_bc_csr_vector_verifies(self) -> None:
        csr: x509.CertificateSigningRequest = _load_vector_csr(
            'bc-leaf-csr.pem'
        )
        verify_csr_alt_signature(csr)

    def test_has_alt_extensions_false_for_classical(self) -> None:
        builder: x509.CertificateSigningRequestBuilder = \
            x509.CertificateSigningRequestBuilder()
        builder = builder.subject_name(_name(LEAF_NAME))
        csr: x509.CertificateSigningRequest = builder.sign(
            self.leaf_ec, hashes.SHA256()
        )
        self.assertFalse(has_alt_extensions(csr))


if __name__ == '__main__':
    unittest.main()
