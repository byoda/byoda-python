'''
Hybrid ECDSA P-256 and ML-DSA-65 signatures over data

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import base64
import binascii

from dataclasses import dataclass
from enum import StrEnum

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PublicKey
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

HYBRID_SIGNATURE_PREFIX: bytes = b'BYODA-SIG\x00'
HYBRID_FORMAT_VERSION: int = 3


class SignaturePurpose(StrEnum):
    DATA_CONTRACT = 'data-contract'
    CLAIM = 'claim'
    DATA_PROXY_REQUEST = 'data-proxy-request'


@dataclass(frozen=True)
class HybridSignature:
    ecdsa: bytes
    mldsa: bytes

    def ecdsa_b64(self) -> str:
        return base64.b64encode(self.ecdsa).decode('ascii')

    def mldsa_b64(self) -> str:
        return base64.b64encode(self.mldsa).decode('ascii')

    @staticmethod
    def from_b64(ecdsa: str, mldsa: str) -> 'HybridSignature':
        '''
        Decodes both signatures from canonical, padded, standard base64.

        :raises: ValueError if either value is not a non-empty string in
        canonical base64
        '''

        return HybridSignature(
            ecdsa=_strict_b64decode(ecdsa, 'ECDSA'),
            mldsa=_strict_b64decode(mldsa, 'ML-DSA'),
        )


def _strict_b64decode(value: str, name: str) -> bytes:
    '''
    Decodes canonical base64: only the standard alphabet with padding, no
    whitespace, and unused bits zero, so each signature has exactly one
    encoding
    '''

    if not isinstance(value, str) or not value:
        raise ValueError(f'{name} signature must be a non-empty string')

    try:
        data: bytes = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f'{name} signature is not valid base64') from exc

    if base64.b64encode(data).decode('ascii') != value:
        raise ValueError(f'{name} signature is not canonical base64')

    return data


def signed_bytes(purpose: SignaturePurpose, message: bytes,
                 format_version: int = HYBRID_FORMAT_VERSION) -> bytes:
    '''
    Builds the bytes signed by both algorithms: the purpose and format
    version are prefixed to the message so a signature can't be replayed
    for another purpose or version.
    '''

    purpose_bytes: bytes = purpose.value.encode('ascii')
    if len(purpose_bytes) > 255:
        raise ValueError(f'Purpose is too long: {purpose}')

    return (
        HYBRID_SIGNATURE_PREFIX
        + bytes([len(purpose_bytes)])
        + purpose_bytes
        + format_version.to_bytes(2, 'big')
        + message
    )


def _sha256_digest(data: bytes) -> bytes:
    digest: hashes.Hash = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return digest.finalize()


def hybrid_sign(ec_key: EllipticCurvePrivateKey,
                mldsa_key: MLDSA65PrivateKey, purpose: SignaturePurpose,
                message: bytes) -> HybridSignature:
    '''
    Signs the purpose-separated message with both ECDSA P-256 and ML-DSA-65
    '''

    data: bytes = signed_bytes(purpose, message)
    context: bytes = purpose.value.encode('ascii')

    ecdsa_signature: bytes = ec_key.sign(
        _sha256_digest(data), ec.ECDSA(Prehashed(hashes.SHA256()))
    )
    mldsa_signature: bytes = mldsa_key.sign(data, context=context)

    return HybridSignature(
        ecdsa=ecdsa_signature,
        mldsa=mldsa_signature,
    )


def hybrid_verify(ec_pub: EllipticCurvePublicKey,
                  mldsa_pub: MLDSA65PublicKey,
                  signature: HybridSignature, purpose: SignaturePurpose,
                  message: bytes) -> None:
    '''
    Verifies both signatures and raises InvalidSignature if either fails
    '''

    data: bytes = signed_bytes(purpose, message)
    context: bytes = purpose.value.encode('ascii')

    ec_pub.verify(
        signature.ecdsa, _sha256_digest(data),
        ec.ECDSA(Prehashed(hashes.SHA256()))
    )
    mldsa_pub.verify(signature.mldsa, data, context=context)
