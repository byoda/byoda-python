'''
X.509 alternative-key extensions and PreTbsCertificate handling

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from cryptography import x509
from cryptography.x509 import ExtensionNotFound
from cryptography.x509 import ObjectIdentifier
from cryptography.x509.extensions import DuplicateExtension
from cryptography.exceptions import InvalidSignature
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PublicKey
from pyasn1.codec.der import decoder
from pyasn1.codec.der import encoder
from pyasn1.error import PyAsn1Error
from pyasn1.type import univ
from pyasn1_modules import rfc2986
from pyasn1_modules import rfc5280

OID_SUBJECT_ALT_PUBLIC_KEY_INFO: str = '2.5.29.72'
OID_ALT_SIGNATURE_ALGORITHM: str = '2.5.29.73'
OID_ALT_SIGNATURE_VALUE: str = '2.5.29.74'
OID_ML_DSA_65: str = '2.16.840.1.101.3.4.3.18'

ALT_OIDS: frozenset[str] = frozenset({
    OID_SUBJECT_ALT_PUBLIC_KEY_INFO,
    OID_ALT_SIGNATURE_ALGORITHM,
    OID_ALT_SIGNATURE_VALUE,
})

PRE_TBS_FIELDS: list[str] = [
    'version', 'serialNumber', 'issuer', 'validity', 'subject',
    'subjectPublicKeyInfo', 'issuerUniqueID', 'subjectUniqueID',
]


class AltSignatureError(ValueError):
    pass


def _der_sequence(body: bytes) -> bytes:
    length: int = len(body)
    if length < 128:
        return b'\x30' + bytes([length]) + body

    size: bytes = length.to_bytes(
        (length.bit_length() + 7) // 8, 'big'
    )
    return b'\x30' + bytes([0x80 | len(size)]) + size + body


def _decode_tbs(cert: x509.Certificate) -> rfc5280.TBSCertificate:
    tbs: rfc5280.TBSCertificate
    rest: bytes
    try:
        tbs, rest = decoder.decode(
            cert.tbs_certificate_bytes, asn1Spec=rfc5280.TBSCertificate()
        )
    except PyAsn1Error as exc:
        raise AltSignatureError(
            f'Invalid certificate TBSCertificate: {exc}'
        ) from exc
    if rest:
        raise AltSignatureError(
            'Trailing data after certificate TBSCertificate'
        )
    return tbs


def _decode_request(
    csr: x509.CertificateSigningRequest
) -> rfc2986.CertificationRequest:
    request: rfc2986.CertificationRequest
    rest: bytes
    try:
        request, rest = decoder.decode(
            csr.public_bytes(serialization.Encoding.DER),
            asn1Spec=rfc2986.CertificationRequest()
        )
    except PyAsn1Error as exc:
        raise AltSignatureError(
            f'Invalid certificate signing request: {exc}'
        ) from exc
    if rest:
        raise AltSignatureError(
            'Trailing data after certificate signing request'
        )
    return request


def _tbs_extensions(
    tbs: rfc5280.TBSCertificate
) -> list[rfc5280.Extension]:
    if not tbs['extensions'].isValue:
        return []
    return [extension for extension in tbs['extensions']]


def _algorithm_identifier_der() -> bytes:
    identifier: rfc5280.AlgorithmIdentifier = rfc5280.AlgorithmIdentifier()
    identifier['algorithm'] = univ.ObjectIdentifier(OID_ML_DSA_65)
    return encoder.encode(identifier)


_ML_DSA_65_ALGORITHM_DER: bytes = _algorithm_identifier_der()


def _check_alt_algorithm(value: bytes) -> None:
    identifier: rfc5280.AlgorithmIdentifier
    rest: bytes
    try:
        identifier, rest = decoder.decode(
            value, asn1Spec=rfc5280.AlgorithmIdentifier()
        )
    except PyAsn1Error as exc:
        raise AltSignatureError(
            f'Invalid altSignatureAlgorithm value: {exc}'
        ) from exc
    if rest:
        raise AltSignatureError(
            'Trailing data after altSignatureAlgorithm value'
        )
    if str(identifier['algorithm']) != OID_ML_DSA_65:
        raise AltSignatureError(
            'altSignatureAlgorithm is not ML-DSA-65: '
            f"{identifier['algorithm']}"
        )
    if identifier['parameters'].isValue:
        raise AltSignatureError(
            'altSignatureAlgorithm must not have parameters'
        )


def _load_alt_public_key(value: bytes) -> MLDSA65PublicKey:
    key: object
    try:
        key = serialization.load_der_public_key(value)
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise AltSignatureError(
            f'Invalid subjectAltPublicKeyInfo value: {exc}'
        ) from exc
    if not isinstance(key, MLDSA65PublicKey):
        raise AltSignatureError(
            'subjectAltPublicKeyInfo is not an ML-DSA-65 public key'
        )
    return key


_DER_SEQUENCE: int = 0x30
_DER_INTEGER: int = 0x02
_DER_OID: int = 0x06
_DER_BIT_STRING: int = 0x03
_DER_VERSION: int = 0xa0
_DER_EXTENSIONS: int = 0xa3

# DER of the OBJECT IDENTIFIER 2.5.29.74 (altSignatureValue)
_ALT_SIGNATURE_VALUE_OID_DER: bytes = b'\x06\x03\x55\x1d\x4a'


def _der_tlv(tag_byte: int, body: bytes) -> bytes:
    length: int = len(body)
    if length < 128:
        return bytes([tag_byte, length]) + body

    size: bytes = length.to_bytes(
        (length.bit_length() + 7) // 8, 'big'
    )
    return bytes([tag_byte, 0x80 | len(size)]) + size + body


def _der_elements(
    data: bytes, start: int, end: int
) -> list[tuple[int, int, int, int]]:
    '''
    Splits DER content into its TLV elements. Each element is returned as
    (tag, element start, content start, element end). Only low-number tags
    are accepted, which is all a TBSCertificate uses.
    '''

    elements: list[tuple[int, int, int, int]] = []
    offset: int = start
    while offset < end:
        if end - offset < 2:
            raise AltSignatureError('Truncated DER element')
        tag_byte: int = data[offset]
        if tag_byte & 0x1f == 0x1f:
            raise AltSignatureError('Unsupported DER tag')
        first: int = data[offset + 1]
        header: int = 2
        length: int
        if first < 0x80:
            length = first
        else:
            size: int = first & 0x7f
            if size == 0 or size > 4 or offset + 2 + size > end:
                raise AltSignatureError('Invalid DER length')
            length = int.from_bytes(
                data[offset + 2:offset + 2 + size], 'big'
            )
            if length < 128 or data[offset + 2] == 0:
                raise AltSignatureError('Non-minimal DER length')
            header += size
        content: int = offset + header
        element_end: int = content + length
        if element_end > end:
            raise AltSignatureError('DER element exceeds its container')
        elements.append((tag_byte, offset, content, element_end))
        offset = element_end
    return elements


def _single_element(
    data: bytes, tag_byte: int, what: str
) -> tuple[int, int]:
    elements: list[tuple[int, int, int, int]] = _der_elements(
        data, 0, len(data)
    )
    if len(elements) != 1 or elements[0][0] != tag_byte:
        raise AltSignatureError(f'Invalid {what}')
    return elements[0][2], elements[0][3]


def _alt_extension_values(cert: x509.Certificate) -> dict[str, bytes]:
    '''
    Returns the DER extnValue of each of the three alternative-key
    extensions, read with cryptography's strict DER parser
    '''

    try:
        extensions: x509.Extensions = cert.extensions
    except DuplicateExtension as exc:
        raise AltSignatureError(
            f'Duplicate alternative extension {exc.oid.dotted_string}'
        ) from exc
    except ValueError as exc:
        raise AltSignatureError(
            f'Invalid certificate extensions: {exc}'
        ) from exc

    values: dict[str, bytes] = {}
    for oid in ALT_OIDS:
        try:
            extension: x509.Extension[x509.ExtensionType] = \
                extensions.get_extension_for_oid(ObjectIdentifier(oid))
        except ExtensionNotFound as exc:
            raise AltSignatureError(
                f'Missing alternative extension {oid}'
            ) from exc
        values[oid] = extension.value.public_bytes()
    return values


def _check_alt_algorithm_der(value: bytes) -> None:
    if value == _ML_DSA_65_ALGORITHM_DER:
        return
    # Use the full decoder to say what is wrong with it
    _check_alt_algorithm(value)
    raise AltSignatureError(
        'altSignatureAlgorithm is not the DER encoding of ML-DSA-65'
    )


def _alt_signature_bits(value: bytes) -> bytes:
    content: int
    end: int
    content, end = _single_element(
        value, _DER_BIT_STRING, 'altSignatureValue'
    )
    if end - content < 2 or value[content] != 0:
        raise AltSignatureError(
            'altSignatureValue must be a BIT STRING without unused bits'
        )
    return value[content + 1:end]


def alt_public_key(cert: x509.Certificate) -> MLDSA65PublicKey:
    '''
    Returns the subject's ML-DSA-65 public key from a certificate, after
    checking that all three alternative-key extensions are present,
    unique, and name ML-DSA-65.
    '''

    values: dict[str, bytes] = _alt_extension_values(cert)
    _check_alt_algorithm_der(values[OID_ALT_SIGNATURE_ALGORITHM])
    _alt_signature_bits(values[OID_ALT_SIGNATURE_VALUE])
    return _load_alt_public_key(values[OID_SUBJECT_ALT_PUBLIC_KEY_INFO])


def pre_tbs_certificate(cert: x509.Certificate) -> bytes:
    '''
    Builds the DER PreTbsCertificate: the TBSCertificate fields in order
    without the signature AlgorithmIdentifier and with the extensions
    minus altSignatureValue. The fields are copied as they are from the
    certificate's DER TBSCertificate, which cryptography has already
    parsed as strict DER.
    '''

    tbs: bytes = cert.tbs_certificate_bytes
    content: int
    end: int
    content, end = _single_element(tbs, _DER_SEQUENCE, 'TBSCertificate')
    fields: list[tuple[int, int, int, int]] = _der_elements(
        tbs, content, end
    )

    serial_index: int = 1 if fields and fields[0][0] == _DER_VERSION else 0
    signature_index: int = serial_index + 1
    if len(fields) <= signature_index \
            or fields[serial_index][0] != _DER_INTEGER \
            or fields[signature_index][0] != _DER_SEQUENCE:
        raise AltSignatureError('Invalid TBSCertificate structure')

    parts: list[bytes] = []
    for index, (tag_byte, start, inner, stop) in enumerate(fields):
        if index == signature_index:
            continue
        if tag_byte != _DER_EXTENSIONS:
            parts.append(tbs[start:stop])
            continue

        ext_content: int
        ext_end: int
        ext_content, ext_end = _single_element(
            tbs[inner:stop], _DER_SEQUENCE, 'extensions'
        )
        ext_content += inner
        ext_end += inner
        kept: list[bytes] = []
        for _, ext_start, ext_inner, ext_stop in _der_elements(
            tbs, ext_content, ext_end
        ):
            ext_fields: list[tuple[int, int, int, int]] = _der_elements(
                tbs, ext_inner, ext_stop
            )
            if not ext_fields or ext_fields[0][0] != _DER_OID:
                raise AltSignatureError('Invalid certificate extension')
            oid_der: bytes = tbs[ext_fields[0][1]:ext_fields[0][3]]
            if oid_der != _ALT_SIGNATURE_VALUE_OID_DER:
                kept.append(tbs[ext_start:ext_stop])
        parts.append(
            _der_tlv(
                _DER_EXTENSIONS, _der_tlv(_DER_SEQUENCE, b''.join(kept))
            )
        )
    return _der_sequence(b''.join(parts))


def verify_alt_signature(
    cert: x509.Certificate, issuer_mldsa_pub: MLDSA65PublicKey
) -> None:
    '''
    Verifies the certificate's ML-DSA-65 alternative signature with the
    issuer's ML-DSA-65 public key.
    '''

    values: dict[str, bytes] = _alt_extension_values(cert)
    _check_alt_algorithm_der(values[OID_ALT_SIGNATURE_ALGORITHM])
    _load_alt_public_key(values[OID_SUBJECT_ALT_PUBLIC_KEY_INFO])
    signature: bytes = _alt_signature_bits(values[OID_ALT_SIGNATURE_VALUE])
    data: bytes = pre_tbs_certificate(cert)
    try:
        issuer_mldsa_pub.verify(signature, data)
    except InvalidSignature as exc:
        raise AltSignatureError(
            'Alternative signature does not verify'
        ) from exc


def sign_hybrid_certificate(
    builder: x509.CertificateBuilder,
    subject_mldsa_pub: MLDSA65PublicKey,
    issuer_ec_key: EllipticCurvePrivateKey,
    issuer_mldsa_key: MLDSA65PrivateKey,
) -> x509.Certificate:
    '''
    Adds the subject's alternative public key and algorithm to the
    certificate, signs the PreTbsCertificate with the issuer's ML-DSA-65
    key, then adds the alternative signature and signs the full
    certificate with the issuer's ECDSA key.
    '''

    subject_spki: bytes = subject_mldsa_pub.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo
    )
    builder = builder.add_extension(
        x509.UnrecognizedExtension(
            x509.ObjectIdentifier(OID_SUBJECT_ALT_PUBLIC_KEY_INFO),
            subject_spki
        ),
        critical=False
    )
    builder = builder.add_extension(
        x509.UnrecognizedExtension(
            x509.ObjectIdentifier(OID_ALT_SIGNATURE_ALGORITHM),
            _algorithm_identifier_der()
        ),
        critical=False
    )

    temporary: x509.Certificate = builder.sign(
        issuer_ec_key, hashes.SHA256()
    )
    pre_tbs: bytes = pre_tbs_certificate(temporary)
    alt_signature: bytes = issuer_mldsa_key.sign(pre_tbs)
    alt_signature_der: bytes = encoder.encode(
        univ.BitString.fromOctetString(alt_signature)
    )
    builder = builder.add_extension(
        x509.UnrecognizedExtension(
            x509.ObjectIdentifier(OID_ALT_SIGNATURE_VALUE),
            alt_signature_der
        ),
        critical=False
    )
    return builder.sign(issuer_ec_key, hashes.SHA256())


def _make_attribute(
    oid: str, value_der: bytes
) -> rfc2986.Attribute:
    attribute: rfc2986.Attribute = rfc2986.Attribute()
    attribute['type'] = univ.ObjectIdentifier(oid)
    attribute['values'][0] = univ.Any(value_der)
    return attribute


def sign_hybrid_csr(
    builder: x509.CertificateSigningRequestBuilder,
    ec_key: EllipticCurvePrivateKey,
    mldsa_key: MLDSA65PrivateKey,
) -> x509.CertificateSigningRequest:
    '''
    Builds a CSR whose CertificationRequestInfo carries the three
    alternative-key fields as separate attributes, signs the request
    info with ML-DSA-65 over the info without altSignatureValue, then
    signs it with ECDSA.
    '''

    temporary: x509.CertificateSigningRequest = builder.sign(
        ec_key, hashes.SHA256()
    )
    request: rfc2986.CertificationRequest = _decode_request(temporary)
    info: rfc2986.CertificationRequestInfo = \
        request['certificationRequestInfo']

    subject_spki: bytes = mldsa_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo
    )
    info['attributes'].append(
        _make_attribute(OID_SUBJECT_ALT_PUBLIC_KEY_INFO, subject_spki)
    )
    info['attributes'].append(
        _make_attribute(
            OID_ALT_SIGNATURE_ALGORITHM, _algorithm_identifier_der()
        )
    )
    pre_info: bytes = encoder.encode(info)
    alt_signature: bytes = mldsa_key.sign(pre_info)
    alt_signature_der: bytes = encoder.encode(
        univ.BitString.fromOctetString(alt_signature)
    )
    info['attributes'].append(
        _make_attribute(OID_ALT_SIGNATURE_VALUE, alt_signature_der)
    )

    info_der: bytes = encoder.encode(info)
    signature: bytes = ec_key.sign(
        info_der, ec.ECDSA(hashes.SHA256())
    )
    request['certificationRequestInfo'] = info
    request['signature'] = univ.BitString.fromOctetString(signature)
    der: bytes = encoder.encode(request)
    return x509.load_der_x509_csr(der)


def _single_attribute_value(
    attribute: rfc2986.Attribute, oid: str
) -> bytes:
    if len(attribute['values']) != 1:
        raise AltSignatureError(
            f'Attribute {oid} must have exactly one value'
        )
    return bytes(attribute['values'][0])


def verify_csr_alt_signature(
    csr: x509.CertificateSigningRequest
) -> MLDSA65PublicKey:
    '''
    Verifies a CSR's ML-DSA-65 alternative signature and returns the
    subject's ML-DSA-65 public key.
    '''

    request: rfc2986.CertificationRequest = _decode_request(csr)
    info: rfc2986.CertificationRequestInfo = \
        request['certificationRequestInfo']
    attributes: list[rfc2986.Attribute] = (
        [attribute for attribute in info['attributes']]
        if info['attributes'].isValue else []
    )

    found: dict[str, list[rfc2986.Attribute]] = {
        oid: [] for oid in ALT_OIDS
    }
    for attribute in attributes:
        oid: str = str(attribute['type'])
        if oid in found:
            found[oid].append(attribute)

    selected: dict[str, rfc2986.Attribute] = {}
    for oid, matches in found.items():
        if not matches:
            raise AltSignatureError(
                f'Missing alternative CSR attribute {oid}'
            )
        if len(matches) > 1:
            raise AltSignatureError(
                f'Duplicate alternative CSR attribute {oid}'
            )
        selected[oid] = matches[0]

    algorithm_der: bytes = _single_attribute_value(
        selected[OID_ALT_SIGNATURE_ALGORITHM],
        OID_ALT_SIGNATURE_ALGORITHM
    )
    _check_alt_algorithm(algorithm_der)
    spki_der: bytes = _single_attribute_value(
        selected[OID_SUBJECT_ALT_PUBLIC_KEY_INFO],
        OID_SUBJECT_ALT_PUBLIC_KEY_INFO
    )
    public_key: MLDSA65PublicKey = _load_alt_public_key(spki_der)

    signature_der: bytes = _single_attribute_value(
        selected[OID_ALT_SIGNATURE_VALUE], OID_ALT_SIGNATURE_VALUE
    )
    bits: univ.BitString
    rest: bytes
    try:
        bits, rest = decoder.decode(
            signature_der, asn1Spec=univ.BitString()
        )
    except PyAsn1Error as exc:
        raise AltSignatureError(
            f'Invalid CSR altSignatureValue: {exc}'
        ) from exc
    if rest:
        raise AltSignatureError(
            'Trailing data after CSR altSignatureValue'
        )
    signature: bytes = bits.asOctets()

    pre_info: rfc2986.CertificationRequestInfo = \
        rfc2986.CertificationRequestInfo()
    for field in ('version', 'subject', 'subjectPKInfo'):
        pre_info[field] = info[field]
    for attribute in attributes:
        if str(attribute['type']) != OID_ALT_SIGNATURE_VALUE:
            pre_info['attributes'].append(attribute)

    data: bytes = encoder.encode(pre_info)
    try:
        public_key.verify(signature, data)
    except InvalidSignature as exc:
        raise AltSignatureError(
            'CSR alternative signature does not verify'
        ) from exc
    return public_key


def has_alt_extensions(
    cert_or_csr: x509.Certificate | x509.CertificateSigningRequest
) -> bool:
    '''
    Returns whether a certificate or CSR carries any of the three
    alternative-key extensions or attributes. Intended only for
    rejecting them on TLS CSRs; never for selecting a validation
    profile.
    '''

    oids: set[str] = set()
    if isinstance(cert_or_csr, x509.Certificate):
        tbs: rfc5280.TBSCertificate = _decode_tbs(cert_or_csr)
        oids = {
            str(extension['extnID'])
            for extension in _tbs_extensions(tbs)
        }
    elif isinstance(cert_or_csr, x509.CertificateSigningRequest):
        request: rfc2986.CertificationRequest = _decode_request(
            cert_or_csr
        )
        info: rfc2986.CertificationRequestInfo = \
            request['certificationRequestInfo']
        if info['attributes'].isValue:
            oids = {
                str(attribute['type'])
                for attribute in info['attributes']
            }
    else:
        raise TypeError(
            'Expected a certificate or certificate signing request'
        )
    return bool(oids & ALT_OIDS)
