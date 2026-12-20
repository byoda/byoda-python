#!/usr/bin/env python3

'''
Test cases for certificate path validation profiles and identities

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import shutil
import unittest

from copy import copy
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
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PublicKey
from cryptography.x509.extensions import DuplicateExtension
from cryptography.x509.oid import ExtensionOID
from cryptography.x509.oid import NameOID
from pyasn1.codec.der import decoder
from pyasn1.codec.der import encoder
from pyasn1.type import tag
from pyasn1_modules import rfc5280

from byoda import config
from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datatypes import IdType
from byoda.datatypes import ServerRole
from byoda.secrets import altsig
from byoda.secrets.altsig import OID_ALT_SIGNATURE_VALUE
from byoda.secrets.cert_validator import CertProfile
from byoda.secrets.cert_validator import CertValidationError
from byoda.secrets.cert_validator import CertValidator
from byoda.secrets.cert_validator import ExpectedIdentity
from byoda.secrets.account_data_secret import AccountDataSecret
from byoda.secrets.data_secret import DataSecret
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.member_secret import MemberSecret

TEST_DIR: str = '/tmp/byoda-tests/cert-validator'
NETWORK: str = 'test.net'
SERVICE_ID_1: int = 12345678
SERVICE_ID_2: int = 87654321

_DER = serialization.Encoding.DER
_AKI_OID: str = \
    ExtensionOID.AUTHORITY_KEY_IDENTIFIER.dotted_string
_BC_OID: str = ExtensionOID.BASIC_CONSTRAINTS.dotted_string
_SKI_OID: str = ExtensionOID.SUBJECT_KEY_IDENTIFIER.dotted_string


def _name(common_name: str) -> x509.Name:
    return x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name)
    ])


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


def _decode(cert: x509.Certificate) -> rfc5280.Certificate:
    decoded: rfc5280.Certificate
    rest: bytes
    decoded, rest = decoder.decode(
        cert.public_bytes(_DER), asn1Spec=rfc5280.Certificate()
    )
    if rest:
        raise AssertionError('Trailing data after certificate')
    return decoded


def _der_sequence(body: bytes) -> bytes:
    length: int = len(body)
    if length < 128:
        return b'\x30' + bytes([length]) + body
    size: bytes = length.to_bytes(
        (length.bit_length() + 7) // 8, 'big'
    )
    return b'\x30' + bytes([0x80 | len(size)]) + size + body


def _pre_tbs_from_tbs(tbs: rfc5280.TBSCertificate) -> bytes:
    fields: list[str] = [
        'version', 'serialNumber', 'issuer', 'validity', 'subject',
        'subjectPublicKeyInfo', 'issuerUniqueID', 'subjectUniqueID',
    ]
    parts: list[bytes] = [
        encoder.encode(tbs[name]) for name in fields
        if tbs[name].isValue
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
    return _der_sequence(b''.join(parts))


def _builder_from_cert(
    template: x509.Certificate,
    *,
    subject_mldsa_pub: MLDSA65PublicKey,
    issuer_ec_key: EllipticCurvePrivateKey,
    issuer_mldsa_key: MLDSA65PrivateKey,
    subject: x509.Name | None = None,
    issuer_name: x509.Name | None = None,
    public_key: EllipticCurvePublicKey | None = None,
    not_before: datetime | None = None,
    not_after: datetime | None = None,
    overrides: dict[str, tuple[object, bool]] | None = None,
    extra_extensions: list[tuple[object, bool]] | None = None,
) -> x509.Certificate:
    overrides = overrides or {}
    remove_oids: set[str] = set(altsig.ALT_OIDS) | set(overrides)
    builder: x509.CertificateBuilder = x509.CertificateBuilder(
    ).subject_name(
        subject if subject is not None else template.subject
    ).issuer_name(
        issuer_name if issuer_name is not None else template.issuer
    ).public_key(
        public_key if public_key is not None else template.public_key()
    ).serial_number(
        template.serial_number
    ).not_valid_before(
        not_before if not_before is not None
        else template.not_valid_before_utc
    ).not_valid_after(
        not_after if not_after is not None else template.not_valid_after_utc
    )
    for extension in template.extensions:
        oid: str = extension.oid.dotted_string
        if oid in remove_oids:
            continue
        builder = builder.add_extension(
            extension.value, critical=extension.critical
        )
    for oid, (value, critical) in overrides.items():
        builder = builder.add_extension(value, critical=critical)
    for value, critical in extra_extensions or []:
        builder = builder.add_extension(value, critical=critical)
    return altsig.sign_hybrid_certificate(
        builder, subject_mldsa_pub, issuer_ec_key, issuer_mldsa_key
    )


def _make_ca_cert(
    subject: x509.Name,
    subject_ec_pub: EllipticCurvePublicKey,
    subject_mldsa_pub: MLDSA65PublicKey,
    issuer_cert: x509.Certificate,
    issuer_ec_key: EllipticCurvePrivateKey,
    issuer_mldsa_key: MLDSA65PrivateKey,
    path_length: int | None,
    ski_override: bytes | None = None,
) -> x509.Certificate:
    now: datetime = datetime.now(tz=UTC)
    ski: x509.SubjectKeyIdentifier = \
        x509.SubjectKeyIdentifier.from_public_key(subject_ec_pub)
    if ski_override is not None:
        ski = x509.SubjectKeyIdentifier(ski_override)
    issuer_ski: x509.SubjectKeyIdentifier = \
        issuer_cert.extensions.get_extension_for_class(
            x509.SubjectKeyIdentifier
        ).value
    aki: x509.AuthorityKeyIdentifier = \
        x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            issuer_ski
        )
    builder: x509.CertificateBuilder = x509.CertificateBuilder(
    ).subject_name(
        subject
    ).issuer_name(
        issuer_cert.subject
    ).public_key(
        subject_ec_pub
    ).serial_number(
        x509.random_serial_number()
    ).not_valid_before(
        now - timedelta(days=1)
    ).not_valid_after(
        now + timedelta(days=30)
    ).add_extension(
        x509.BasicConstraints(ca=True, path_length=path_length),
        critical=True,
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
    ).add_extension(ski, critical=False).add_extension(
        aki, critical=False
    )
    return altsig.sign_hybrid_certificate(
        builder, subject_mldsa_pub, issuer_ec_key, issuer_mldsa_key
    )


def _duplicate_extension_cert(cert: x509.Certificate) -> x509.Certificate:
    decoded: rfc5280.Certificate = _decode(cert)
    extensions: rfc5280.Extensions = \
        decoded['tbsCertificate']['extensions']
    for extension in extensions:
        if str(extension['extnID']) == _BC_OID:
            extensions.append(extension)
            break
    return x509.load_der_x509_certificate(encoder.encode(decoded))


class TestCertValidator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
        self.network: Network = await Network.create(
            NETWORK, TEST_DIR, 'byoda'
        )
        self.network.roles = [ServerRole.Pod]
        self.original_server: object = getattr(config, 'server', None)
        config.server = SimpleNamespace(network=self.network)
        self.service1: Service = await self._create_service(
            SERVICE_ID_1, 'service1'
        )
        self.service2: Service = await self._create_service(
            SERVICE_ID_2, 'service2'
        )
        self.validator: CertValidator = CertValidator(
            self.network.root_ca.cert
        )

    async def asyncTearDown(self) -> None:
        config.server = self.original_server

    async def _create_service(
        self, service_id: int, name: str
    ) -> Service:
        service: Service = Service(
            network=self.network, service_id=service_id
        )
        service.name = name
        service.paths.service_id = service_id
        await service.create_secrets(self.network.services_ca, local=True)
        return service

    async def _member_data(
        self,
        service: Service,
        member_id: UUID | None = None,
        expire: int | None = None,
    ) -> MemberDataSecret:
        if member_id is None:
            member_id = uuid4()
        secret = MemberDataSecret(member_id, service.service_id)
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        secret.from_signed_cert(
            service.members_ca.sign_csr(csr, expire=expire)
        )
        return secret

    async def _member_tls(
        self,
        service: Service,
        member_id: UUID | None = None,
    ) -> MemberSecret:
        if member_id is None:
            member_id = uuid4()
        secret = MemberSecret(
            member_id, service.service_id,
            paths=copy(self.network.paths), network_name=NETWORK,
        )
        csr: x509.CertificateSigningRequest = await secret.create_csr()
        secret.from_signed_cert(service.members_ca.sign_csr(csr))
        return secret

    def _data_expected(
        self,
        member_id: UUID,
        service_id: int = SERVICE_ID_1,
    ) -> ExpectedIdentity:
        return ExpectedIdentity(
            IdType.MEMBER_DATA, NETWORK, entity_id=member_id,
            service_id=service_id,
        )

    def _tls_expected(
        self,
        member_id: UUID,
        service_id: int = SERVICE_ID_1,
    ) -> ExpectedIdentity:
        return ExpectedIdentity(
            IdType.MEMBER, NETWORK, entity_id=member_id,
            service_id=service_id,
        )

    async def test_valid_member_data_path(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(
            self.service1, member_id, expire=5
        )
        not_after: datetime = self.validator.validate(
            leaf.cert, leaf.cert_chain, CertProfile.DATA_LEAF,
            self._data_expected(member_id),
        )
        self.assertEqual(not_after, leaf.cert.not_valid_after_utc)
        path_not_after: list[datetime] = [
            cert.not_valid_after_utc
            for cert in [leaf.cert] + list(leaf.cert_chain)
        ]
        self.assertEqual(not_after, min(path_not_after))

    async def test_ecdsa_invalid_mldsa_valid(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        wrong_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        tampered: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=wrong_ec,
            issuer_mldsa_key=self.service1.members_ca.mldsa_private_key,
        )
        altsig.verify_alt_signature(
            tampered,
            altsig.alt_public_key(self.service1.members_ca.cert),
        )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                tampered, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_mldsa_invalid_ecdsa_valid(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        wrong_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        tampered: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=self.service1.members_ca.private_key,
            issuer_mldsa_key=wrong_mldsa,
        )
        self.service1.members_ca.cert.public_key().verify(
            tampered.signature,
            tampered.tbs_certificate_bytes,
            ec.ECDSA(hashes.SHA256()),
        )
        with self.assertRaises(altsig.AltSignatureError):
            altsig.verify_alt_signature(
                tampered,
                altsig.alt_public_key(self.service1.members_ca.cert),
            )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                tampered, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_issuer_name_mismatch(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        tampered: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=self.service1.members_ca.private_key,
            issuer_mldsa_key=self.service1.members_ca.mldsa_private_key,
            issuer_name=_name('other-ca.test.net'),
        )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                tampered, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_aki_mismatch(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        wrong_aki: x509.AuthorityKeyIdentifier = \
            x509.AuthorityKeyIdentifier(
                key_identifier=b'\x00' * 20,
                authority_cert_issuer=None,
                authority_cert_serial_number=None,
            )
        tampered: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=self.service1.members_ca.private_key,
            issuer_mldsa_key=self.service1.members_ca.mldsa_private_key,
            overrides={_AKI_OID: (wrong_aki, False)},
        )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                tampered, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_duplicate_extension(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        duplicate: x509.Certificate = _duplicate_extension_cert(leaf.cert)
        with self.assertRaises(DuplicateExtension):
            _ = list(duplicate.extensions)
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                duplicate, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_unknown_critical_extension(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        unknown_critical: x509.UnrecognizedExtension = \
            x509.UnrecognizedExtension(
                x509.ObjectIdentifier('1.2.3.4.5'), b'\x05\x00'
            )
        tampered: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=self.service1.members_ca.private_key,
            issuer_mldsa_key=self.service1.members_ca.mldsa_private_key,
            extra_extensions=[(unknown_critical, True)],
        )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                tampered, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_expired_intermediate(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        intermediate_expiry: datetime = \
            self.service1.members_ca.cert.not_valid_after_utc
        extended_leaf: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=self.service1.members_ca.private_key,
            issuer_mldsa_key=self.service1.members_ca.mldsa_private_key,
            not_after=intermediate_expiry + timedelta(days=10),
        )
        check_time: datetime = intermediate_expiry + timedelta(days=1)
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                extended_leaf, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id), now=check_time,
            )

    async def test_pathlen_violated(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        violated_constraints: x509.BasicConstraints = \
            x509.BasicConstraints(ca=True, path_length=0)
        service_ca: x509.Certificate = _builder_from_cert(
            self.service1.service_ca.cert,
            subject_mldsa_pub=altsig.alt_public_key(
                self.service1.service_ca.cert
            ),
            issuer_ec_key=self.network.services_ca.private_key,
            issuer_mldsa_key=self.network.services_ca.mldsa_private_key,
            overrides={_BC_OID: (violated_constraints, True)},
        )
        chain: list[x509.Certificate] = [
            self.service1.members_ca.cert, service_ca,
            self.network.services_ca.cert,
        ]
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                leaf.cert, chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_too_many_intermediates(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        extra_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        extra_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        extra_ca: x509.Certificate = _make_ca_cert(
            _name('extra-ca.extra-ca.test.net'),
            extra_ec.public_key(), extra_mldsa.public_key(),
            self.network.services_ca.cert,
            self.network.services_ca.private_key,
            self.network.services_ca.mldsa_private_key,
            path_length=2,
        )
        extra_ski: bytes = _ski(extra_ca)
        anti_aki: x509.AuthorityKeyIdentifier = \
            x509.AuthorityKeyIdentifier(
                key_identifier=extra_ski,
                authority_cert_issuer=None,
                authority_cert_serial_number=None,
            )
        service_ca: x509.Certificate = _builder_from_cert(
            self.service1.service_ca.cert,
            subject_mldsa_pub=altsig.alt_public_key(
                self.service1.service_ca.cert
            ),
            issuer_ec_key=extra_ec,
            issuer_mldsa_key=extra_mldsa,
            issuer_name=extra_ca.subject,
            overrides={_AKI_OID: (anti_aki, False)},
        )
        chain: list[x509.Certificate] = [
            self.service1.members_ca.cert, service_ca, extra_ca,
            self.network.services_ca.cert,
        ]
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                leaf.cert, chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_tls_leaf_as_data_leaf(self) -> None:
        member_id: UUID = uuid4()
        member = await self._member_tls(self.service1, member_id)
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                member.cert, member.cert_chain, CertProfile.DATA_LEAF,
                self._tls_expected(member_id),
            )

    async def test_data_leaf_as_tls_leaf(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                leaf.cert, leaf.cert_chain, CertProfile.TLS_LEAF,
                self._data_expected(member_id),
            )

    async def test_data_leaf_without_extensions(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        # Build the same leaf without any of the alternative extensions
        plain_builder: x509.CertificateBuilder = x509.CertificateBuilder(
        ).subject_name(
            leaf.cert.subject
        ).issuer_name(
            leaf.cert.issuer
        ).public_key(
            leaf.cert.public_key()
        ).serial_number(
            leaf.cert.serial_number
        ).not_valid_before(
            leaf.cert.not_valid_before_utc
        ).not_valid_after(
            leaf.cert.not_valid_after_utc
        )
        for extension in leaf.cert.extensions:
            if extension.oid.dotted_string in altsig.ALT_OIDS:
                continue
            plain_builder = plain_builder.add_extension(
                extension.value, critical=extension.critical
            )
        plain: x509.Certificate = plain_builder.sign(
            self.service1.members_ca.private_key, hashes.SHA256()
        )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                plain, leaf.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_valid_tls_leaf(self) -> None:
        member_id: UUID = uuid4()
        member = await self._member_tls(self.service1, member_id)
        not_after: datetime = self.validator.validate(
            member.cert, member.cert_chain, CertProfile.TLS_LEAF,
            self._tls_expected(member_id),
        )
        self.assertEqual(not_after, member.cert.not_valid_after_utc)

        wrong_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        tampered_members_ca: x509.Certificate = _builder_from_cert(
            self.service1.members_ca.cert,
            subject_mldsa_pub=altsig.alt_public_key(
                self.service1.members_ca.cert
            ),
            issuer_ec_key=self.service1.service_ca.private_key,
            issuer_mldsa_key=wrong_mldsa,
        )
        tampered_chain: list[x509.Certificate] = [
            tampered_members_ca, self.service1.service_ca.cert,
            self.network.services_ca.cert,
        ]
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                member.cert, tampered_chain, CertProfile.TLS_LEAF,
                self._tls_expected(member_id),
            )

    async def test_wrong_common_name(self) -> None:
        member_a: UUID = uuid4()
        member_b: UUID = uuid4()
        leaf_b = await self._member_data(self.service1, member_b)
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                leaf_b.cert, leaf_b.cert_chain, CertProfile.DATA_LEAF,
                self._data_expected(member_a),
            )

    async def test_other_service_members_ca(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        members_ca: x509.Certificate = self.service2.members_ca.cert
        service2_aki: x509.AuthorityKeyIdentifier = \
            x509.AuthorityKeyIdentifier(
                key_identifier=_ski(members_ca),
                authority_cert_issuer=None,
                authority_cert_serial_number=None,
            )
        leaf_from_service2: x509.Certificate = _builder_from_cert(
            leaf.cert,
            subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=self.service2.members_ca.private_key,
            issuer_mldsa_key=self.service2.members_ca.mldsa_private_key,
            issuer_name=members_ca.subject,
            overrides={_AKI_OID: (service2_aki, False)},
        )
        chain: list[x509.Certificate] = [
            members_ca, self.service2.service_ca.cert,
            self.network.services_ca.cert,
        ]
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                leaf_from_service2, chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id, SERVICE_ID_1),
            )

    async def test_rogue_ca_under_other_service_ca(self) -> None:
        '''
        Service 2's operator holds its service CA keys and creates a CA
        under it that copies the name of service 1's members CA: a leaf it
        signs must not validate as a member data cert of service 1
        '''

        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        real_members_ca: x509.Certificate = self.service1.members_ca.cert
        rogue_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        rogue_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        rogue_ca: x509.Certificate = _make_ca_cert(
            real_members_ca.subject, rogue_ec.public_key(),
            rogue_mldsa.public_key(), self.service2.service_ca.cert,
            self.service2.service_ca.private_key,
            self.service2.service_ca.mldsa_private_key, path_length=0,
        )
        aki: x509.AuthorityKeyIdentifier = x509.AuthorityKeyIdentifier(
            key_identifier=_ski(rogue_ca), authority_cert_issuer=None,
            authority_cert_serial_number=None,
        )
        forged: x509.Certificate = _builder_from_cert(
            leaf.cert, subject_mldsa_pub=altsig.alt_public_key(leaf.cert),
            issuer_ec_key=rogue_ec, issuer_mldsa_key=rogue_mldsa,
            issuer_name=rogue_ca.subject,
            overrides={_AKI_OID: (aki, False)},
        )
        chain: list[x509.Certificate] = [
            rogue_ca, self.service2.service_ca.cert,
            self.network.services_ca.cert,
        ]
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                forged, chain, CertProfile.DATA_LEAF,
                self._data_expected(member_id),
            )

    async def test_rogue_accounts_ca_under_service_ca(self) -> None:
        '''
        A CA under a service CA that copies the accounts CA name must not
        issue account data certs: the accounts CA is issued by the root
        '''

        account_id: UUID = uuid4()
        real_accounts_ca: x509.Certificate = self.network.accounts_ca.cert
        rogue_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        rogue_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        rogue_ca: x509.Certificate = _make_ca_cert(
            real_accounts_ca.subject, rogue_ec.public_key(),
            rogue_mldsa.public_key(), self.service2.service_ca.cert,
            self.service2.service_ca.private_key,
            self.service2.service_ca.mldsa_private_key, path_length=0,
        )
        leaf_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        leaf_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        now: datetime = datetime.now(tz=UTC)
        common_name: str = AccountDataSecret.create_commonname(
            account_id, NETWORK
        )
        builder: x509.CertificateBuilder = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name([
                    x509.NameAttribute(NameOID.COMMON_NAME, common_name)
                ])
            )
            .issuer_name(rogue_ca.subject)
            .public_key(leaf_ec.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=10))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(**DataSecret._KEY_USAGE_CONSTRAINTS),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage(DataSecret._EXTENDED_KEY_USAGE),
                critical=False,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(
                    leaf_ec.public_key()
                ),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier(
                    key_identifier=_ski(rogue_ca),
                    authority_cert_issuer=None,
                    authority_cert_serial_number=None,
                ),
                critical=False,
            )
        )
        leaf: x509.Certificate = altsig.sign_hybrid_certificate(
            builder, leaf_mldsa.public_key(), rogue_ec, rogue_mldsa
        )
        chain: list[x509.Certificate] = [
            rogue_ca, self.service2.service_ca.cert,
            self.network.services_ca.cert,
        ]
        expected: ExpectedIdentity = ExpectedIdentity(
            IdType.ACCOUNT_DATA, NETWORK, entity_id=account_id
        )
        with self.assertRaises(CertValidationError):
            self.validator.validate(
                leaf, chain, CertProfile.DATA_LEAF, expected
            )

    async def test_expired_same_key_issuer_listed_first(self) -> None:
        '''
        A renewed CA keeps its key: when the expired and the current copy
        are both in the chain, the path through the current one is found
        '''

        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        current: x509.Certificate = self.service1.members_ca.cert
        now: datetime = datetime.now(tz=UTC)
        expired: x509.Certificate = _builder_from_cert(
            current, subject_mldsa_pub=altsig.alt_public_key(current),
            issuer_ec_key=self.service1.service_ca.private_key,
            issuer_mldsa_key=self.service1.service_ca.mldsa_private_key,
            not_before=now - timedelta(days=30),
            not_after=now - timedelta(days=1),
        )
        chain: list[x509.Certificate] = [
            expired, current, self.service1.service_ca.cert,
            self.network.services_ca.cert,
        ]
        self.validator.validate(
            leaf.cert, chain, CertProfile.DATA_LEAF,
            self._data_expected(member_id),
        )

    async def test_validated_chain_drops_extras(self) -> None:
        '''
        After validation the secret's chain is the validated path: extra
        certificates and the root that a peer sent are not kept, so they
        are not cached either
        '''

        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        unrelated = await self._member_data(self.service1, uuid4())
        path_ders: list[bytes] = [
            cert.public_bytes(serialization.Encoding.DER)
            for cert in leaf.cert_chain
        ]
        leaf.cert_chain = (
            [unrelated.cert] + list(leaf.cert_chain)
            + [self.network.root_ca.cert]
        )
        leaf.validate(
            CertProfile.DATA_LEAF, self._data_expected(member_id),
            self.network.root_ca,
        )
        self.assertEqual(
            [
                cert.public_bytes(serialization.Encoding.DER)
                for cert in leaf.cert_chain
            ],
            path_ders,
        )

    async def test_chain_order_and_extras(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        unrelated_member: UUID = uuid4()
        unrelated = await self._member_data(
            self.service1, unrelated_member
        )
        chain: list[x509.Certificate] = list(leaf.cert_chain)
        cases: dict[str, list[x509.Certificate]] = {
            'reversed': list(reversed(chain)),
            'with_root': chain + [self.network.root_ca.cert],
            'unrelated_after': chain + [unrelated.cert],
            'root_and_unrelated': (
                [self.network.root_ca.cert]
                + list(reversed(chain)) + [unrelated.cert]
            ),
        }
        for name, candidate in cases.items():
            with self.subTest(name=name):
                self.validator.validate(
                    leaf.cert, candidate, CertProfile.DATA_LEAF,
                    self._data_expected(member_id),
                )

    async def test_competing_issuers_same_subject(self) -> None:
        member_id: UUID = uuid4()
        leaf = await self._member_data(self.service1, member_id)
        real_members_ca: x509.Certificate = self.service1.members_ca.cert
        fake_ec: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        fake_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        fake: x509.Certificate = _make_ca_cert(
            real_members_ca.subject,
            fake_ec.public_key(), fake_mldsa.public_key(),
            self.service1.service_ca.cert,
            self.service1.service_ca.private_key,
            self.service1.service_ca.mldsa_private_key,
            path_length=0,
        )
        fake_claimed_ski: x509.Certificate = _make_ca_cert(
            real_members_ca.subject,
            fake_ec.public_key(), fake_mldsa.public_key(),
            self.service1.service_ca.cert,
            self.service1.service_ca.private_key,
            self.service1.service_ca.mldsa_private_key,
            path_length=0,
            ski_override=_ski(real_members_ca),
        )
        parent_chain: list[x509.Certificate] = [
            self.service1.service_ca.cert, self.network.services_ca.cert,
        ]
        variants: dict[str, list[x509.Certificate]] = {
            'fake_first': [fake, real_members_ca] + parent_chain,
            'fake_after': [real_members_ca, fake] + parent_chain,
            'same_ski_fake_first': (
                [fake_claimed_ski, real_members_ca] + parent_chain
            ),
            'same_ski_real_first': (
                [real_members_ca, fake_claimed_ski] + parent_chain
            ),
        }
        for name, candidate in variants.items():
            with self.subTest(name=name):
                self.validator.validate(
                    leaf.cert, candidate, CertProfile.DATA_LEAF,
                    self._data_expected(member_id),
                )

        wrong_variants: dict[str, list[x509.Certificate]] = {
            'only_fake': [fake] + parent_chain,
            'only_same_ski_fake': [fake_claimed_ski] + parent_chain,
        }
        for name, candidate in wrong_variants.items():
            with self.subTest(name=name):
                with self.assertRaises(CertValidationError):
                    self.validator.validate(
                        leaf.cert, candidate, CertProfile.DATA_LEAF,
                        self._data_expected(member_id),
                    )

    async def test_root_profile(self) -> None:
        root: x509.Certificate = self.network.root_ca.cert
        self.validator.validate(root, [], CertProfile.ROOT_CA, None)
        wrong_mldsa: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()
        tampered: x509.Certificate = _builder_from_cert(
            root,
            subject_mldsa_pub=altsig.alt_public_key(root),
            issuer_ec_key=self.network.root_ca.private_key,
            issuer_mldsa_key=wrong_mldsa,
        )
        tampered_validator: CertValidator = CertValidator(tampered)
        with self.assertRaises(CertValidationError):
            tampered_validator.validate(
                tampered, [], CertProfile.ROOT_CA, None
            )


if __name__ == '__main__':
    unittest.main()
