'''
AES-256-GCM message and file encryption

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import json
import base64
import struct
import hashlib
import binascii

from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PrivateKey
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CHUNK_SIZE: int = 65_536

WRAP_ALGORITHM: str = \
    'MLKEM768-ECDHP256-HKDF-SHA256-AESGCM256'

_WRAP_INFO_PREFIX: bytes = b'BYODA-KEYWRAP-v1'
_WRAP_SALT: bytes = b'\x00' * 32
_EC_POINT_SIZE: int = 65
_KEM_CIPHERTEXT_SIZE: int = 1_088
_KEM_PUBLIC_KEY_SIZE: int = 1_184
_WRAP_HASH_SIZE: int = 32
_WRAP_NONCE_SIZE: int = 12

_SALT_SIZE: int = 16
_NONCE_SIZE: int = 12
_KEY_SIZE: int = 32
_TAG_SIZE: int = 16

_MESSAGE_FORMAT_VERSION: int = 1
_MESSAGE_INFO_PREFIX: bytes = b'BYODA-MSG-v1\x00'

_FILE_MAGIC: bytes = b'BYODAENC'
_FILE_FORMAT_VERSION: int = 1
_FILE_ID_SIZE: int = 32
_FILE_HEADER_SIZE: int = len(_FILE_MAGIC) + 1 + _FILE_ID_SIZE
_FILE_INFO_PREFIX: bytes = b'BYODA-FILE-v1\x00'
_MAX_CHUNK_LENGTH: int = CHUNK_SIZE + _TAG_SIZE


class DecryptionError(ValueError):
    pass


def _derive_key(
    data_key: bytes, salt: bytes, info_prefix: bytes, context: str
) -> bytes:
    info: bytes = info_prefix + context.encode('utf-8')
    hkdf: HKDF = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_SIZE,
        salt=salt,
        info=info,
    )
    derived: bytes = hkdf.derive(data_key)
    return derived


def encrypt_message(data_key: bytes, data: bytes, context: str) -> bytes:
    salt: bytes = os.urandom(_SALT_SIZE)
    msg_key: bytes = _derive_key(
        data_key, salt, _MESSAGE_INFO_PREFIX, context
    )
    nonce: bytes = os.urandom(_NONCE_SIZE)
    aad: bytes = bytes([_MESSAGE_FORMAT_VERSION]) + salt
    ciphertext: bytes = AESGCM(msg_key).encrypt(nonce, data, aad)
    blob: bytes = (
        bytes([_MESSAGE_FORMAT_VERSION]) + salt + nonce + ciphertext
    )
    return blob


def decrypt_message(data_key: bytes, blob: bytes, context: str) -> bytes:
    minimum_length: int = (
        1 + _SALT_SIZE + _NONCE_SIZE + _TAG_SIZE
    )
    if len(blob) < 1:
        raise DecryptionError('unsupported format: empty message')
    if blob[0] != _MESSAGE_FORMAT_VERSION:
        raise DecryptionError(
            f'unsupported format: message version {blob[0]}'
        )
    if len(blob) < minimum_length:
        raise DecryptionError(
            'unsupported format: truncated encrypted message'
        )

    version: int = blob[0]
    salt: bytes = blob[1:1 + _SALT_SIZE]
    nonce_start: int = 1 + _SALT_SIZE
    nonce: bytes = blob[nonce_start:nonce_start + _NONCE_SIZE]
    ciphertext: bytes = blob[nonce_start + _NONCE_SIZE:]

    msg_key: bytes = _derive_key(
        data_key, salt, _MESSAGE_INFO_PREFIX, context
    )
    aad: bytes = bytes([version]) + salt
    try:
        plaintext: bytes = AESGCM(msg_key).decrypt(
            nonce, ciphertext, aad
        )
    except (InvalidTag, ValueError) as exc:
        raise DecryptionError('message authentication failed') from exc
    return plaintext


def _file_header(file_id: bytes) -> bytes:
    header: bytes = (
        _FILE_MAGIC + bytes([_FILE_FORMAT_VERSION]) + file_id
    )
    return header


def _chunk_nonce(index: int) -> bytes:
    nonce: bytes = (0).to_bytes(4, 'big') + index.to_bytes(8, 'big')
    return nonce


def _chunk_aad(header: bytes, index: int, final: bool) -> bytes:
    final_byte: bytes = bytes([1 if final else 0])
    aad: bytes = header + index.to_bytes(8, 'big') + final_byte
    return aad


def encrypt_stream(
    data_key: bytes, fd_in: BinaryIO, fd_out: BinaryIO, context: str
) -> None:
    file_id: bytes = os.urandom(_FILE_ID_SIZE)
    header: bytes = _file_header(file_id)
    file_key: bytes = _derive_key(
        data_key, file_id, _FILE_INFO_PREFIX, context
    )
    aesgcm: AESGCM = AESGCM(file_key)
    fd_out.write(header)

    index: int = 0
    chunk: bytes = fd_in.read(CHUNK_SIZE)
    while True:
        next_chunk: bytes = fd_in.read(CHUNK_SIZE)
        final: bool = len(next_chunk) == 0
        ciphertext: bytes = aesgcm.encrypt(
            _chunk_nonce(index), chunk, _chunk_aad(header, index, final)
        )
        fd_out.write(struct.pack('<I', len(ciphertext)))
        fd_out.write(ciphertext)
        if final:
            break
        chunk = next_chunk
        index += 1


def decrypt_stream(
    data_key: bytes, fd_in: BinaryIO, fd_out: BinaryIO, context: str
) -> None:
    header: bytes = fd_in.read(_FILE_HEADER_SIZE)
    if len(header) != _FILE_HEADER_SIZE:
        raise DecryptionError(
            'unsupported format: truncated or missing file header'
        )
    if not header.startswith(_FILE_MAGIC):
        raise DecryptionError(
            'unsupported format: bad file magic'
        )
    if header[len(_FILE_MAGIC)] != _FILE_FORMAT_VERSION:
        version: int = header[len(_FILE_MAGIC)]
        raise DecryptionError(
            f'unsupported format: file version {version}'
        )

    file_id: bytes = header[len(_FILE_MAGIC) + 1:]
    file_key: bytes = _derive_key(
        data_key, file_id, _FILE_INFO_PREFIX, context
    )
    aesgcm: AESGCM = AESGCM(file_key)

    index: int = 0
    length_prefix: bytes = fd_in.read(4)
    while True:
        if len(length_prefix) == 0:
            raise DecryptionError(
                'truncated file: missing final chunk'
            )
        if len(length_prefix) != 4:
            raise DecryptionError(
                'truncated file: incomplete chunk length'
            )

        chunk_length: int = struct.unpack('<I', length_prefix)[0]
        if chunk_length > _MAX_CHUNK_LENGTH:
            raise DecryptionError(
                f'chunk length {chunk_length} exceeds '
                f'{_MAX_CHUNK_LENGTH}'
            )
        if chunk_length < _TAG_SIZE:
            raise DecryptionError(
                f'chunk length {chunk_length} is shorter than '
                'the authentication tag'
            )

        ciphertext: bytes = fd_in.read(chunk_length)
        if len(ciphertext) != chunk_length:
            raise DecryptionError('truncated file: incomplete chunk')

        next_prefix: bytes = fd_in.read(4)
        if len(next_prefix) not in (0, 4):
            raise DecryptionError(
                'truncated file: incomplete chunk length'
            )
        final: bool = len(next_prefix) == 0

        try:
            plaintext: bytes = aesgcm.decrypt(
                _chunk_nonce(index),
                ciphertext,
                _chunk_aad(header, index, final),
            )
        except (InvalidTag, ValueError) as exc:
            raise DecryptionError(
                'file chunk authentication failed'
            ) from exc

        fd_out.write(plaintext)
        if final:
            return

        length_prefix = next_prefix
        index += 1


def _b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _b64decode(envelope: dict[str, str], key: str) -> bytes:
    value: object = envelope.get(key)
    if not isinstance(value, str):
        raise DecryptionError(
            f'protected shared key is missing {key}'
        )
    try:
        return base64.b64decode(value.encode('ascii'), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DecryptionError(
            f'protected shared key has invalid {key}'
        ) from exc


def _parse_wrap_envelope(
    envelope_bytes: bytes,
) -> tuple[bytes, bytes, bytes, bytes, bytes]:
    if not isinstance(envelope_bytes, bytes):
        raise DecryptionError('protected shared key must be bytes')

    try:
        envelope: object = json.loads(envelope_bytes.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DecryptionError(
            'protected shared key has invalid envelope'
        ) from exc

    if not isinstance(envelope, dict):
        raise DecryptionError(
            'protected shared key envelope must be an object'
        )

    algorithm: object = envelope.get('algorithm')
    if algorithm != WRAP_ALGORITHM:
        raise DecryptionError(
            f'unsupported protected shared key algorithm: {algorithm}'
        )

    ephemeral_public_key: bytes = _b64decode(
        envelope, 'ephemeral_public_key'
    )
    kem_ciphertext: bytes = _b64decode(envelope, 'kem_ciphertext')
    kem_public_key_sha256: bytes = _b64decode(
        envelope, 'kem_public_key_sha256'
    )
    nonce: bytes = _b64decode(envelope, 'nonce')
    ciphertext: bytes = _b64decode(envelope, 'ciphertext')

    if len(ephemeral_public_key) != _EC_POINT_SIZE:
        raise DecryptionError(
            'protected shared key has invalid ephemeral public key length'
        )
    if len(kem_ciphertext) != _KEM_CIPHERTEXT_SIZE:
        raise DecryptionError(
            'protected shared key has invalid KEM ciphertext length'
        )
    if len(kem_public_key_sha256) != _WRAP_HASH_SIZE:
        raise DecryptionError(
            'protected shared key has invalid KEM public key hash length'
        )
    if len(nonce) != _WRAP_NONCE_SIZE:
        raise DecryptionError(
            'protected shared key has invalid nonce length'
        )
    if len(ciphertext) < _TAG_SIZE:
        raise DecryptionError(
            'protected shared key ciphertext is too short'
        )

    return (
        ephemeral_public_key, kem_ciphertext, kem_public_key_sha256,
        nonce, ciphertext,
    )


def envelope_kem_public_key_sha256(envelope: bytes) -> bytes:
    '''
    Returns the SHA-256 hash of the ML-KEM public key recorded in the
    protected shared key envelope, after validating the envelope keys
    and field encodings.
    '''

    (_, _, kem_public_key_sha256, _, _) = _parse_wrap_envelope(envelope)
    return kem_public_key_sha256


def wrap_data_key(
    data_key: bytes,
    ec_pub: EllipticCurvePublicKey,
    kem_pub: MLKEM768PublicKey,
) -> bytes:
    '''
    Wraps a data key with ECDH P-256 and ML-KEM-768 combined in HKDF.
    '''

    ephemeral_key: EllipticCurvePrivateKey = ec.generate_private_key(
        ec.SECP256R1()
    )
    ss_ec: bytes = ephemeral_key.exchange(ec.ECDH(), ec_pub)
    (ss_kem, kem_ciphertext) = kem_pub.encapsulate()

    ephemeral_public_key: bytes = ephemeral_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    own_ec_pub: bytes = ec_pub.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    own_kem_pub: bytes = kem_pub.public_bytes_raw()
    if len(own_kem_pub) != _KEM_PUBLIC_KEY_SIZE:
        raise ValueError('ML-KEM public key must be 1,184 bytes')

    info: bytes = (
        _WRAP_INFO_PREFIX + kem_ciphertext + ephemeral_public_key
        + own_ec_pub + own_kem_pub
    )
    wrap_key: bytes = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_SIZE,
        salt=_WRAP_SALT,
        info=info,
    ).derive(ss_kem + ss_ec)

    nonce: bytes = os.urandom(_WRAP_NONCE_SIZE)
    ciphertext: bytes = AESGCM(wrap_key).encrypt(
        nonce, data_key, WRAP_ALGORITHM.encode('ascii')
    )
    envelope: dict[str, str] = {
        'algorithm': WRAP_ALGORITHM,
        'ephemeral_public_key': _b64encode(ephemeral_public_key),
        'kem_ciphertext': _b64encode(kem_ciphertext),
        'kem_public_key_sha256': _b64encode(
            hashlib.sha256(own_kem_pub).digest()
        ),
        'nonce': _b64encode(nonce),
        'ciphertext': _b64encode(ciphertext),
    }
    return json.dumps(
        envelope, separators=(',', ':'), sort_keys=True
    ).encode('utf-8')


def unwrap_data_key(
    envelope: bytes,
    ec_key: EllipticCurvePrivateKey,
    kem_key: MLKEM768PrivateKey,
) -> bytes:
    '''
    Unwraps a data key with the secret's own EC and ML-KEM private keys.
    '''

    (
        ephemeral_public_key, kem_ciphertext, kem_public_key_sha256,
        nonce, ciphertext,
    ) = _parse_wrap_envelope(envelope)

    own_kem_pub: bytes = kem_key.public_key().public_bytes_raw()
    if hashlib.sha256(own_kem_pub).digest() != kem_public_key_sha256:
        raise DecryptionError(
            'ML-KEM private key does not match the envelope '
            'kem_public_key_sha256'
        )

    try:
        ephemeral_public: EllipticCurvePublicKey = \
            ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), ephemeral_public_key
            )
    except ValueError as exc:
        raise DecryptionError(
            'protected shared key has invalid ephemeral public key'
        ) from exc

    try:
        ss_ec: bytes = ec_key.exchange(ec.ECDH(), ephemeral_public)
    except ValueError as exc:
        raise DecryptionError(
            'unable to derive ECDH shared secret'
        ) from exc

    try:
        ss_kem: bytes = kem_key.decapsulate(kem_ciphertext)
    except ValueError as exc:
        raise DecryptionError(
            'unable to decapsulate ML-KEM ciphertext'
        ) from exc

    own_ec_pub: bytes = ec_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    info: bytes = (
        _WRAP_INFO_PREFIX + kem_ciphertext + ephemeral_public_key
        + own_ec_pub + own_kem_pub
    )
    wrap_key: bytes = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_SIZE,
        salt=_WRAP_SALT,
        info=info,
    ).derive(ss_kem + ss_ec)

    try:
        data_key: bytes = AESGCM(wrap_key).decrypt(
            nonce, ciphertext, WRAP_ALGORITHM.encode('ascii')
        )
    except (InvalidTag, ValueError) as exc:
        raise DecryptionError(
            'protected shared key authentication failed'
        ) from exc
    return data_key
