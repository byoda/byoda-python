'''
Tests for AES-256-GCM message and file encryption

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import io
import os
import struct
import tempfile
import unittest

from cryptography.fernet import Fernet

from byoda.datastore.document_store import DocumentStore
from byoda.datatypes import CloudType
from byoda.secrets.data_secret import DataSecret
from byoda.secrets.encryption import CHUNK_SIZE
from byoda.secrets.encryption import DecryptionError
from byoda.secrets.encryption import decrypt_message
from byoda.secrets.encryption import decrypt_stream
from byoda.secrets.encryption import encrypt_message
from byoda.secrets.encryption import encrypt_stream
from byoda.storage.filestorage import FileStorage

FILE_HEADER_SIZE: int = 41
LEGACY_FILE: str = os.path.join(
    os.path.dirname(__file__), '..', 'collateral', 'pq',
    'legacy-fernet-file.bin'
)


def _data_secret(key: bytes | None = None) -> DataSecret:
    secret: DataSecret = DataSecret()
    secret.shared_key = key or os.urandom(32)
    return secret


def _split_chunks(blob: bytes) -> tuple[bytes, list[bytes]]:
    header: bytes = blob[:FILE_HEADER_SIZE]
    chunks: list[bytes] = []
    pos: int = FILE_HEADER_SIZE
    while pos < len(blob):
        length: int = struct.unpack_from('<I', blob, pos)[0]
        end: int = pos + 4 + length
        chunks.append(blob[pos:end])
        pos = end
    return header, chunks


class _CountingReader:
    def __init__(self, data: bytes) -> None:
        self._buf: io.BytesIO = io.BytesIO(data)
        self.bytes_read: int = 0

    def read(self, size: int = -1) -> bytes:
        data: bytes = self._buf.read(size)
        self.bytes_read += len(data)
        return data


class TestEncryption(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.key: bytes = os.urandom(32)

    def test_message_round_trip(self) -> None:
        blob: bytes = encrypt_message(self.key, b'hello', 'test-context')
        self.assertEqual(blob[0], 1)
        self.assertEqual(len(blob), 1 + 16 + 12 + 5 + 16)
        plain: bytes = decrypt_message(self.key, blob, 'test-context')
        self.assertEqual(plain, b'hello')

    def test_message_wrong_context(self) -> None:
        blob: bytes = encrypt_message(self.key, b'hello', 'context-a')
        with self.assertRaises(DecryptionError):
            decrypt_message(self.key, blob, 'context-b')

    def test_message_tampered(self) -> None:
        blob: bytes = bytearray(
            encrypt_message(self.key, b'hello', 'test-context')
        )
        blob[-1] ^= 1
        with self.assertRaises(DecryptionError):
            decrypt_message(self.key, bytes(blob), 'test-context')

    def test_message_wrong_version(self) -> None:
        blob: bytes = bytearray(
            encrypt_message(self.key, b'hello', 'test-context')
        )
        blob[0] = 2
        with self.assertRaises(DecryptionError):
            decrypt_message(self.key, bytes(blob), 'test-context')

    def test_file_round_trip(self) -> None:
        sizes: list[int] = [0, 1, 65_535, 65_536, 65_537, 200_000]
        for size in sizes:
            with self.subTest(size=size), \
                    tempfile.TemporaryDirectory() as temp_dir:
                source: str = os.path.join(temp_dir, 'input.bin')
                protected: str = os.path.join(temp_dir, 'input.protected')
                output: str = os.path.join(temp_dir, 'output.bin')
                data: bytes = (b'0123456789abcdef' * 20_000)[:size]
                with open(source, 'wb') as file_desc:
                    file_desc.write(data)

                secret: DataSecret = _data_secret(self.key)
                secret.encrypt_file(source, protected, 'file:test')
                secret.decrypt_file(protected, output, 'file:test')

                with open(output, 'rb') as file_desc:
                    self.assertEqual(file_desc.read(), data)

    def test_empty_file_is_one_final_chunk(self) -> None:
        out: io.BytesIO = io.BytesIO()
        encrypt_stream(self.key, io.BytesIO(b''), out, 'empty-file')
        blob: bytes = out.getvalue()
        self.assertEqual(blob[:8], b'BYODAENC')
        self.assertEqual(blob[8], 1)
        self.assertEqual(len(blob), FILE_HEADER_SIZE + 4 + 16)
        length: int = struct.unpack_from('<I', blob, FILE_HEADER_SIZE)[0]
        self.assertEqual(length, 16)
        self.assertEqual(
            decrypt_stream(self.key, io.BytesIO(blob), io.BytesIO(),
                           'empty-file'),
            None
        )

    def test_chunk_swapped_from_other_file(self) -> None:
        context: str = 'shared-context'
        out_a: io.BytesIO = io.BytesIO()
        out_b: io.BytesIO = io.BytesIO()
        encrypt_stream(
            self.key, io.BytesIO(b'A' * 70_000), out_a, context
        )
        encrypt_stream(
            self.key, io.BytesIO(b'B' * 70_000), out_b, context
        )
        header_b, chunks_b = _split_chunks(out_b.getvalue())
        _, chunks_a = _split_chunks(out_a.getvalue())
        mixed: bytes = header_b + chunks_a[0] + b''.join(chunks_b[1:])
        with self.assertRaises(DecryptionError):
            decrypt_stream(
                self.key, io.BytesIO(mixed), io.BytesIO(), context
            )

    def test_whole_file_other_context(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source: str = os.path.join(temp_dir, 'input.bin')
            protected: str = os.path.join(temp_dir, 'input.protected')
            output: str = os.path.join(temp_dir, 'output.bin')
            with open(source, 'wb') as file_desc:
                file_desc.write(b'x' * 1000)

            secret: DataSecret = _data_secret(self.key)
            secret.encrypt_file(source, protected, 'context-a')
            with self.assertRaises(DecryptionError):
                secret.decrypt_file(protected, output, 'context-b')

    def test_reordered_dropped_truncated(self) -> None:
        out: io.BytesIO = io.BytesIO()
        data: bytes = b'z' * (2 * CHUNK_SIZE + 100)
        encrypt_stream(self.key, io.BytesIO(data), out, 'chunk-orders')
        header, chunks = _split_chunks(out.getvalue())
        self.assertEqual(len(chunks), 3)

        variants: dict[str, bytes] = {
            'reordered': (
                header + chunks[1] + chunks[0] + chunks[2]
            ),
            'dropped': header + chunks[0] + chunks[2],
            'truncated_body': out.getvalue()[:-1],
            'truncated_chunk': header + chunks[0] + chunks[1],
        }
        for name, blob in variants.items():
            with self.subTest(case=name):
                with self.assertRaises(DecryptionError):
                    decrypt_stream(
                        self.key, io.BytesIO(blob), io.BytesIO(),
                        'chunk-orders'
                    )

    def test_data_after_final_chunk(self) -> None:
        out: io.BytesIO = io.BytesIO()
        encrypt_stream(
            self.key, io.BytesIO(b'payload'), out, 'trailing-data'
        )
        blob: bytes = out.getvalue() + b'junk'
        with self.assertRaises(DecryptionError):
            decrypt_stream(
                self.key, io.BytesIO(blob), io.BytesIO(), 'trailing-data'
            )

    def test_oversized_chunk_length_rejected_before_read(self) -> None:
        header: bytes = b'BYODAENC' + bytes([1]) + os.urandom(32)
        blob: bytes = (
            header + struct.pack('<I', 2 ** 31) + b'x' * 1000
        )
        reader: _CountingReader = _CountingReader(blob)
        with self.assertRaises(DecryptionError):
            decrypt_stream(
                self.key, reader, io.BytesIO(), 'oversized'
            )
        self.assertEqual(reader.bytes_read, FILE_HEADER_SIZE + 4)

    def test_no_output_on_failure(self) -> None:
        secret: DataSecret = _data_secret(self.key)
        with tempfile.TemporaryDirectory() as temp_dir:
            source: str = os.path.join(temp_dir, 'input.bin')
            protected: str = os.path.join(temp_dir, 'input.protected')
            target: str = os.path.join(temp_dir, 'output.bin')
            with open(source, 'wb') as file_desc:
                file_desc.write(b'payload' * 100)
            secret.encrypt_file(source, protected, 'no-output')

            with open(protected, 'rb') as file_desc:
                blob: bytearray = bytearray(file_desc.read())
            blob[-1] ^= 1
            with open(protected, 'wb') as file_desc:
                file_desc.write(blob)

            with self.assertRaises(DecryptionError):
                secret.decrypt_file(protected, target, 'no-output')
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(target + '.tmp'))

    def test_fernet_blob_rejected(self) -> None:
        blob: bytes = Fernet(Fernet.generate_key()).encrypt(b'x')
        secret: DataSecret = _data_secret(self.key)

        with self.assertRaises(DecryptionError) as context:
            secret.decrypt(blob, 'context')
        self.assertIn('unsupported format', str(context.exception))

        with tempfile.TemporaryDirectory() as temp_dir:
            source: str = os.path.join(temp_dir, 'fernet.bin')
            target: str = os.path.join(temp_dir, 'output.bin')
            with open(source, 'wb') as file_desc:
                file_desc.write(blob)
            with self.assertRaises(DecryptionError) as context:
                secret.decrypt_file(source, target, 'context')
            self.assertIn('unsupported format', str(context.exception))
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(target + '.tmp'))

    async def test_document_store_context(self) -> None:
        secret: DataSecret = _data_secret(self.key)
        with tempfile.TemporaryDirectory() as temp_dir:
            store: DocumentStore = DocumentStore()
            store.backend = FileStorage(temp_dir, CloudType.LOCAL)
            await store.write(
                'document.json', {'key': 'value'}, secret, 'document:a'
            )
            data: dict = await store.read(
                'document.json', secret, 'document:a'
            )
            self.assertEqual(data, {'key': 'value'})
            with self.assertRaises(DecryptionError):
                await store.read('document.json', secret, 'document:b')

    def test_legacy_encrypted_file_rejected(self) -> None:
        secret: DataSecret = _data_secret(self.key)
        with tempfile.TemporaryDirectory() as temp_dir:
            target: str = os.path.join(temp_dir, 'output.bin')
            with self.assertRaises(DecryptionError) as context:
                secret.decrypt_file(LEGACY_FILE, target, 'legacy')
            self.assertIn('unsupported format', str(context.exception))
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(target + '.tmp'))


if __name__ == '__main__':
    unittest.main()
