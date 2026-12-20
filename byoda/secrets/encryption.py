'''
AES-256-GCM message and file encryption

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import struct

from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CHUNK_SIZE: int = 65_536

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
