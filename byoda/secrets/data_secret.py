'''
Cert manipulation

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import hashlib

from typing import ClassVar
from typing import TypeVar
from typing import override
from logging import Logger
from logging import getLogger

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PrivateKey

# Imports that enable code to import from this module
from cryptography.exceptions import InvalidSignature        # noqa: F401

from byoda.storage.filestorage import FileStorage

from byoda.util.paths import Paths

from byoda import config

from .secret import Secret
from .secret import UnvalidatedSecretError
from .cert_validator import ExpectedIdentity
from .key_bundle import KeyBundleError
from .encryption import decrypt_message
from .encryption import decrypt_stream
from .encryption import encrypt_message
from .encryption import encrypt_stream
from .encryption import envelope_kem_public_key_sha256
from .encryption import unwrap_data_key
from .encryption import wrap_data_key
from .hybrid_signature import HybridSignature
from .hybrid_signature import SignaturePurpose
from .hybrid_signature import hybrid_sign
from .hybrid_signature import hybrid_verify

Server = TypeVar('Server')

_LOGGER: Logger = getLogger(__name__)


class DataSecret(Secret):
    '''
    Interface class for the PKI secrets used for:
    - signing and verification of the signature of documents
    - encrypting and decrypting documents

    Properties:
    - cert                 : instance of cryptography.x509
    - key                  : instance of
                             cryptography.hazmat.primitives.asymmetric.ec
    - password             : string protecting the private key
    - shared_key           : unprotected data key for AES-256-GCM
    - protected_shared_key : protected data key for AES-256-GCM
    '''

    __slots__: list[str] = [
        'shared_key', 'protected_shared_key'
    ]

    HYBRID: ClassVar[bool] = True
    KEM: ClassVar[bool] = True

    _KEY_USAGE_CONSTRAINTS: dict[str, bool] = {
                'digital_signature': True,
                'content_commitment': True,
                'key_encipherment': False,
                'data_encipherment': False,
                'key_agreement': True,
                'key_cert_sign': False,
                'crl_sign': False,
                'encipher_only': False,
                'decipher_only': False,
    }

    _EXTENDED_KEY_USAGE: list[x509.ObjectIdentifier] = [
        # x509.ExtendedKeyUsageOID.SERVER_AUTH,
        # x509.ExtendedKeyUsageOID.CLIENT_AUTH,
        x509.ExtendedKeyUsageOID.CODE_SIGNING,
        x509.ExtendedKeyUsageOID.EMAIL_PROTECTION,
        # x509.ExtendedKeyUsageOID.TIME_STAMPING,
        # x509.ExtendedKeyUsageOID.OCSP_SIGNING,
        # x509.ExtendedKeyUsageOID.SMARTCARD_LOGON,
        # x509.ExtendedKeyUsageOID.KERBEROS_PKINIT_KDC,
        # x509.ExtendedKeyUsageOID.IPSEC_IKE,
        # x509.ExtendedKeyUsageOID.CERTIFICATE_TRANSPARENCY,
    ]

    @override
    def __init__(self, cert_file: str = None, key_file: str = None,
                 storage_driver: FileStorage = None) -> None:

        super().__init__(cert_file, key_file, storage_driver)

        # the data key used for AES-256-GCM encryption/decryption
        self.shared_key: bytes | None = None

        # The shared key encrypted for this secret's certificate
        self.protected_shared_key: bytes | None = None

        self.key_usage_constraints: dict[str, bool] = \
            DataSecret._KEY_USAGE_CONSTRAINTS
        self.extended_key_usage: list[x509.ObjectIdentifier] = \
            DataSecret._EXTENDED_KEY_USAGE

    def generate_private_key(self) -> ec.EllipticCurvePrivateKey:
        _LOGGER.debug('Generating private keys for a data secret')
        return super().generate_private_key()

    def encrypt(self, data: bytes, context: str) -> bytes:
        '''
        Encrypts the provided data with AES-256-GCM

        :param data: data to be encrypted
        :param context: logical name the encrypted data is bound to
        :returns: encrypted data
        :raises: KeyError if no shared key was generated or
                            loaded for this instance of Secret
        '''

        if not self.shared_key:
            raise KeyError('No shared secret available to encrypt')

        _LOGGER.debug('Encrypting data with %d bytes', len(data))

        ciphertext: bytes = encrypt_message(
            self.shared_key, data, context
        )
        return ciphertext

    def encrypt_file(
        self, file_in: str, file_out: str, context: str
    ) -> None:
        '''
        Encrypts a file with AES-256-GCM in chunks

        :param file_in: path of the unencrypted input file
        :param file_out: path of the encrypted output file
        :param context: logical name the encrypted file is bound to
        :raises: KeyError if no shared key was generated or
                            loaded for this instance of Secret
        '''

        if not self.shared_key:
            raise KeyError('No shared secret available to encrypt')

        with open(file_in, 'rb') as fd_in, open(file_out, 'wb') as fd_out:
            encrypt_stream(self.shared_key, fd_in, fd_out, context)

        _LOGGER.debug(f'Encrypted {file_in} to {file_out}')

    def decrypt(self, blob: bytes, context: str) -> bytes:
        '''
        Decrypts the ciphertext

        :param blob: data to be decrypted
        :param context: logical name the encrypted data is bound to
        :returns: decrypted data
        :raises: KeyError if no shared key was generated
                                  or loaded for this instance of Secret
        '''

        if not self.shared_key:
            raise KeyError('No shared secret available to decrypt')

        data: bytes = decrypt_message(self.shared_key, blob, context)
        _LOGGER.debug('Decrypted data with %d bytes', len(data))

        return data

    def decrypt_file(
        self, file_in: str, file_out: str, context: str
    ) -> None:
        '''
        Decrypts a file in chunks and renames the temporary output on success

        :param file_in: path of the encrypted input file
        :param file_out: path of the decrypted output file
        :param context: logical name the encrypted file is bound to
        :raises: KeyError if no shared key was generated or
                                  loaded for this instance of Secret
        '''

        if not self.shared_key:
            raise KeyError('No shared secret available to decrypt')

        tmp_file: str = file_out + '.tmp'
        try:
            with open(file_in, 'rb') as fd_in, \
                    open(tmp_file, 'wb') as fd_out:
                decrypt_stream(self.shared_key, fd_in, fd_out, context)
            os.replace(tmp_file, file_out)
        except BaseException:
            try:
                os.remove(tmp_file)
            except FileNotFoundError:
                pass
            raise

        _LOGGER.debug(f'Decrypted {file_in} to {file_out}')

    def create_shared_key(self) -> None:
        '''
        Creates a shared data key wrapped with ECDH P-256 and ML-KEM-768
        for this secret's own keys

        :returns: (none)
        :raises: UnvalidatedSecretError if the secret has not been validated
        '''

        if not self.validated:
            raise UnvalidatedSecretError(
                f'Secret {self._secret_name()} has not been validated'
            )

        _LOGGER.debug(
            f'Creating a shared key protected with cert '
            f'{self.common_name}'
        )

        if self.shared_key:
            _LOGGER.debug('Replacing existing shared key')

        public_key = self.cert.public_key()
        if not isinstance(public_key, ec.EllipticCurvePublicKey):
            raise TypeError(
                'Data secret certificates must use EC public keys'
            )

        self.shared_key = os.urandom(32)
        self.protected_shared_key = self._protect_shared_key(
            public_key, self.shared_key
        )

    def load_shared_key(self, protected_shared_key: bytes) -> None:
        '''
        Loads a protected shared key

        :param protected_shared_key : the protected shared key
        :returns: (none)
        :raises: KeyBundleError if the loaded ML-KEM key does not match the
                 envelope, DecryptionError if the envelope is invalid
        '''

        _LOGGER.debug(
            f'Decrypting protected shared key with cert {self.common_name}'
        )

        name: str = self._secret_name()
        envelope_hash: bytes = envelope_kem_public_key_sha256(
            protected_shared_key
        )
        if not isinstance(self.mlkem_private_key, MLKEM768PrivateKey):
            raise KeyBundleError(
                f'{name}: secret has no ML-KEM-768 private key'
            )

        own_kem_pub: bytes = \
            self.mlkem_private_key.public_key().public_bytes_raw()
        if hashlib.sha256(own_kem_pub).digest() != envelope_hash:
            raise KeyBundleError(
                f'{name}: ML-KEM private key does not match the '
                'protected shared key kem_public_key_sha256'
            )

        self.shared_key = self._unprotect_shared_key(protected_shared_key)
        self.protected_shared_key = protected_shared_key

    def _protect_shared_key(
        self, public_key: ec.EllipticCurvePublicKey, shared_key: bytes
    ) -> bytes:
        if not self.validated:
            raise UnvalidatedSecretError(
                f'Secret {self._secret_name()} has not been validated'
            )
        if not isinstance(public_key, ec.EllipticCurvePublicKey):
            raise TypeError(
                'Data secret certificates must use EC public keys'
            )
        if not isinstance(self.mlkem_private_key, MLKEM768PrivateKey):
            raise KeyBundleError(
                f'{self._secret_name()}: secret has no ML-KEM-768 '
                'private key'
            )
        return wrap_data_key(
            shared_key, public_key, self.mlkem_private_key.public_key()
        )

    def _unprotect_shared_key(self, protected_shared_key: bytes) -> bytes:
        if not isinstance(self.private_key, ec.EllipticCurvePrivateKey):
            raise TypeError('Data secret private key must be an EC key')
        if not isinstance(self.mlkem_private_key, MLKEM768PrivateKey):
            raise KeyBundleError(
                f'{self._secret_name()}: secret has no ML-KEM-768 '
                'private key'
            )
        return unwrap_data_key(
            protected_shared_key, self.private_key,
            self.mlkem_private_key,
        )

    def sign_message(self, message: bytes | str,
                     purpose: SignaturePurpose) -> HybridSignature:
        '''
        Sign a message with ECDSA P-256 and ML-DSA-65

        :returns: the hybrid signature for the message
        :raises: ValueError if the input or secret is invalid
        '''

        if isinstance(message, str):
            message = message.encode('utf-8')
        elif not isinstance(message, bytes):
            raise ValueError(
                f'Message must be of type string or bytes, not {type(message)}'
            )

        if not isinstance(self.private_key, ec.EllipticCurvePrivateKey):
            raise ValueError(
                'Data secret does not have an EC private key to sign with'
            )
        if self.mldsa_private_key is None:
            raise ValueError(
                'Data secret does not have an ML-DSA private key to sign with'
            )

        fingerprint: str = self.fingerprint().hex()
        _LOGGER.debug(
            f'Creating hybrid signature with cert with fingerprint '
            f'{fingerprint}'
        )

        return hybrid_sign(
            self.private_key, self.mldsa_private_key, purpose, message
        )

    def verify_message_signature(self, message: bytes | str,
                                 signature: HybridSignature,
                                 purpose: SignaturePurpose) -> None:
        '''
        Verify the hybrid signature for a message

        :raises: UnvalidatedSecretError if the secret has not been validated,
                 InvalidSignature if the signature is invalid, ValueError
                 if the input is invalid
        '''

        if isinstance(message, str):
            message = message.encode('utf-8')
        elif not isinstance(message, bytes):
            raise ValueError(
                f'Message must be of type string or bytes, not {type(message)}'
            )

        if not isinstance(signature, HybridSignature):
            raise ValueError(
                f'Signature must be a HybridSignature, not {type(signature)}'
            )

        if not self.validated:
            raise UnvalidatedSecretError(
                f'Secret {self._secret_name()} has not been validated'
            )

        if not self.cert:
            raise ValueError('Data secret does not have a certificate')

        public_key = self.cert.public_key()
        if not isinstance(public_key, ec.EllipticCurvePublicKey):
            raise ValueError(
                'Data secret certificate does not have an EC public key'
            )

        fingerprint: str = self.fingerprint().hex()
        _LOGGER.debug(
            f'Verifying hybrid signature with cert with fingerprint '
            f'{fingerprint}'
        )

        hybrid_verify(
            public_key, self.mldsa_public_key(), signature, purpose, message
        )

    @override
    async def download(self, url: str, ca_filepath: str = None,
                       network_name: str | None = None,
                       fingerprint: str | None = None,
                       expected: ExpectedIdentity | None = None,
                       validate: bool = True) -> str | None:
        '''
        Downloads the data secret of a remote member

        :param expected: the identity the certificate must have; by default
        the identity this secret was constructed with
        :param validate: parse and validate the downloaded certificate.
        Callers that must check something before the certificate is
        validated and cached pass False and validate it themselves.
        :returns MemberSecret : the downloaded data secret as a string
        :raises: (none)
        '''

        if not ca_filepath:
            server: Server = config.server
            paths: Paths = server.paths
            ca_filepath = (
                paths.storage_driver.local_path +
                paths.get(Paths.NETWORK_ROOT_CA_CERT_FILE)
            )

        _LOGGER.debug(f'Downloading data secret from {url}')
        cert_data: str | None = await Secret.download(
            url, root_ca_filepath=ca_filepath, network_name=network_name,
            fingerprint=fingerprint
        )
        if cert_data is not None and validate:
            self.from_string(cert_data)
            self.validate_cached(expected=expected)

        return cert_data
