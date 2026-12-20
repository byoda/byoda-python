#!/usr/bin/env python3
'''
Verifies the Bouncy Castle alternative-signature vectors with an
independent encoding of PreTbsCertificate and of the CSR's
CertificationRequestInfo, built with pyasn1-modules. Run from the
repository root.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import sys

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
from pyasn1.codec.der import decoder
from pyasn1.codec.der import encoder
from pyasn1.type import tag
from pyasn1.type import univ
from pyasn1_modules import rfc2986
from pyasn1_modules import rfc5280

VECTOR_DIR: str = 'tests/collateral/pq/'
ALT_SPKI: str = '2.5.29.72'
ALT_SIG: str = '2.5.29.74'

PRE_TBS_FIELDS: list[str] = [
    'version', 'serialNumber', 'issuer', 'validity', 'subject',
    'subjectPublicKeyInfo', 'issuerUniqueID', 'subjectUniqueID'
]


def der_sequence(body: bytes) -> bytes:
    length: int = len(body)
    if length < 128:
        return b'\x30' + bytes([length]) + body

    size: bytes = length.to_bytes((length.bit_length() + 7) // 8, 'big')
    return b'\x30' + bytes([0x80 | len(size)]) + size + body


def load_cert(name: str) -> x509.Certificate:
    with open(VECTOR_DIR + name, 'rb') as file_desc:
        return x509.load_pem_x509_certificate(file_desc.read())


def alt_public_key(cert: x509.Certificate) -> MLDSA65PublicKey:
    ext: x509.Extension = cert.extensions.get_extension_for_oid(
        x509.ObjectIdentifier(ALT_SPKI)
    )
    return serialization.load_der_public_key(ext.value.value)


def pre_tbs_certificate(cert: x509.Certificate) -> tuple[bytes, bytes]:
    '''
    :returns: the DER PreTbsCertificate and the alternative signature
    '''

    tbs: rfc5280.TBSCertificate
    tbs, _ = decoder.decode(
        cert.tbs_certificate_bytes, asn1Spec=rfc5280.TBSCertificate()
    )

    parts: list[bytes] = [
        encoder.encode(tbs[name]) for name in PRE_TBS_FIELDS
        if tbs[name].isValue
    ]

    extensions: rfc5280.Extensions = rfc5280.Extensions().subtype(
        explicitTag=tag.Tag(tag.tagClassContext, tag.tagFormatConstructed, 3)
    )
    signature: bytes | None = None
    for extension in tbs['extensions']:
        if str(extension['extnID']) == ALT_SIG:
            bits: univ.BitString = decoder.decode(
                bytes(extension['extnValue']), asn1Spec=univ.BitString()
            )[0]
            signature = bits.asOctets()
        else:
            extensions.append(extension)

    parts.append(encoder.encode(extensions))
    return der_sequence(b''.join(parts)), signature


def check_csr(name: str) -> None:
    with open(VECTOR_DIR + name, 'rb') as file_desc:
        csr: x509.CertificateSigningRequest = x509.load_pem_x509_csr(
            file_desc.read()
        )

    request: rfc2986.CertificationRequest
    request, _ = decoder.decode(
        csr.public_bytes(serialization.Encoding.DER),
        asn1Spec=rfc2986.CertificationRequest()
    )
    info: rfc2986.CertificationRequestInfo = \
        request['certificationRequestInfo']

    pre_info: rfc2986.CertificationRequestInfo = \
        rfc2986.CertificationRequestInfo()
    for field in ('version', 'subject', 'subjectPKInfo'):
        pre_info[field] = info[field]

    signature: bytes | None = None
    alt_spki: bytes | None = None
    for attribute in info['attributes']:
        attr_type: str = str(attribute['type'])
        if attr_type == ALT_SIG:
            bits: univ.BitString = decoder.decode(
                bytes(attribute['values'][0]), asn1Spec=univ.BitString()
            )[0]
            signature = bits.asOctets()
            continue
        if attr_type == ALT_SPKI:
            alt_spki = bytes(attribute['values'][0])
        pre_info['attributes'].append(attribute)

    public_key: MLDSA65PublicKey = serialization.load_der_public_key(
        alt_spki
    )
    public_key.verify(signature, encoder.encode(pre_info))
    print(f'OK csr  {csr.subject.rfc4514_string()}')


def main() -> int:
    root: x509.Certificate = load_cert('bc-root.pem')
    intermediate: x509.Certificate = load_cert('bc-intermediate.pem')
    leaf: x509.Certificate = load_cert('bc-leaf.pem')

    for cert, issuer in ((root, root), (intermediate, root),
                         (leaf, intermediate)):
        data: bytes
        signature: bytes
        data, signature = pre_tbs_certificate(cert)
        alt_public_key(issuer).verify(signature, data)
        print(f'OK cert {cert.subject.rfc4514_string()}')

    check_csr('bc-leaf-csr.pem')
    return 0


if __name__ == '__main__':
    sys.exit(main())
