'''
Private key bundle holding the EC, ML-DSA and ML-KEM private keys of a
secret

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import re

from dataclasses import dataclass

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PrivateKey

_PEM_BLOCK: re.Pattern[str] = re.compile(
    rb'-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----',
    re.DOTALL,
)


class KeyBundleError(ValueError):
    '''
    Raised when a key file does not hold exactly the private keys that the
    type of secret requires, or holds keys that can not be loaded.
    '''


@dataclass
class KeyBundle:
    ec: EllipticCurvePrivateKey
    mldsa: MLDSA65PrivateKey | None
    mlkem: MLKEM768PrivateKey | None

    def to_pem(self, password: str) -> bytes:
        '''
        Serializes the keys as consecutive encrypted PKCS8 PEM blocks in
        the order EC, ML-DSA, ML-KEM.
        '''

        keys: list[object] = [self.ec, self.mldsa, self.mlkem]
        blocks: list[bytes] = []
        for key in keys:
            if key is None:
                continue
            blocks.append(
                key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=(
                        serialization.BestAvailableEncryption(
                            password.encode('utf-8')
                        )
                    ),
                )
            )
        return b''.join(blocks)

    @staticmethod
    def from_pem(
        data: bytes,
        password: str,
        expect_mldsa: bool,
        expect_mlkem: bool,
        name: str,
    ) -> 'KeyBundle':
        '''
        Loads the keys from a key file and checks that the set of keys
        matches what the type of secret requires. Raises KeyBundleError
        naming the secret when a key is missing, extra, or can not be
        decrypted.
        '''

        blocks: list[bytes] = _PEM_BLOCK.findall(data)
        if not blocks:
            raise KeyBundleError(
                f'{name}: key file does not contain a private key'
            )

        ec: EllipticCurvePrivateKey | None = None
        mldsa: MLDSA65PrivateKey | None = None
        mlkem: MLKEM768PrivateKey | None = None

        for block in blocks:
            key: object
            try:
                key = serialization.load_pem_private_key(
                    block, password=password.encode('utf-8')
                )
            except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
                raise KeyBundleError(
                    f'{name}: private key could not be loaded (wrong '
                    f'password or unsupported format): {exc}'
                ) from exc

            if isinstance(key, EllipticCurvePrivateKey):
                if ec is not None:
                    raise KeyBundleError(
                        f'{name}: key file contains more than one EC '
                        'private key'
                    )
                ec = key
            elif isinstance(key, MLDSA65PrivateKey):
                if mldsa is not None:
                    raise KeyBundleError(
                        f'{name}: key file contains more than one ML-DSA '
                        'private key'
                    )
                mldsa = key
            elif isinstance(key, MLKEM768PrivateKey):
                if mlkem is not None:
                    raise KeyBundleError(
                        f'{name}: key file contains more than one ML-KEM '
                        'private key'
                    )
                mlkem = key
            else:
                raise KeyBundleError(
                    f'{name}: key file contains an unsupported private '
                    f'key type: {type(key).__name__}'
                )

        if ec is None:
            raise KeyBundleError(
                f'{name}: key file is missing the EC private key'
            )

        if expect_mldsa and mldsa is None:
            raise KeyBundleError(
                f'{name}: key file is missing the ML-DSA-65 private key'
            )
        if not expect_mldsa and mldsa is not None:
            raise KeyBundleError(
                f'{name}: key file has an unexpected extra ML-DSA-65 '
                'private key'
            )

        if expect_mlkem and mlkem is None:
            raise KeyBundleError(
                f'{name}: key file is missing the ML-KEM-768 private key'
            )
        if not expect_mlkem and mlkem is not None:
            raise KeyBundleError(
                f'{name}: key file has an unexpected extra ML-KEM-768 '
                'private key'
            )

        return KeyBundle(ec=ec, mldsa=mldsa, mlkem=mlkem)
