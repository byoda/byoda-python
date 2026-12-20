'''
Python module for managing signatures of documents

:maintainer : Steven Hessing (steven@byoda.org)
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import base64
import binascii

from enum import Enum
from typing import Self
from logging import Logger
from logging import getLogger
from datetime import datetime

from byoda.secrets.data_secret import DataSecret
from byoda.secrets.service_data_secret import ServiceDataSecret
from byoda.secrets.network_data_secret import NetworkDataSecret
from byoda.secrets.hybrid_signature import HYBRID_FORMAT_VERSION
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.hybrid_signature import SignaturePurpose

_LOGGER: Logger = getLogger(__name__)

_HASH_ALGORITHM: str = 'SHA256'
_PQ_ALGORITHM: str = 'ML-DSA-65'


class SignatureType(Enum):
    NETWORK = "network"
    SERVICE = "service"


class MessageSignature:
    __slots__: list[str] = [
        'message', 'signature', 'base64_signature', 'timestamp',
        'hash_algorithm', 'data_secret', 'certificate_cn', 'verified',
        'format_version', 'pq_algorithm', 'pq_signature'
    ]

    def __init__(self, data_secret: DataSecret | None = None) -> None:
        '''
        Constructor
        '''

        self.message: str | bytes | None = None
        self.signature: bytes | None = None
        self.base64_signature: str | None = None
        self.pq_signature: str | None = None
        self.timestamp: datetime | None = None

        self.format_version: int = HYBRID_FORMAT_VERSION
        self.hash_algorithm: str = _HASH_ALGORITHM
        self.pq_algorithm: str = _PQ_ALGORITHM

        self.data_secret: DataSecret | None = data_secret
        self.certificate_cn: str | None = None
        if self.data_secret:
            self.certificate_cn = self.data_secret.common_name

        self.verified: bool = False

    def as_dict(self) -> dict:
        if self.data_secret:
            common_name: str | None = self.data_secret.common_name
        else:
            common_name = self.certificate_cn or 'unknown'

        data: dict[str, any] = {
            'format_version': self.format_version,
            'hash_algorithm': self.hash_algorithm,
            'signature': self.base64_signature,
            'pq_algorithm': self.pq_algorithm,
            'pq_signature': self.pq_signature,
            'timestamp': self.timestamp.isoformat(timespec='seconds'),
            'certificate': common_name
        }
        return data

    @staticmethod
    def from_dict(data: dict[str, str],
                  data_secret: DataSecret | None = None) -> Self:
        '''
        Factory, parse the data from the JSON Schema
        '''

        if not data or not isinstance(data, dict):
            raise ValueError('No signatures available in service schema')

        format_version: int | None = data.get('format_version')
        if format_version != HYBRID_FORMAT_VERSION:
            raise ValueError(
                f'Unsupported signature format version: {format_version}'
            )

        pq_algorithm: str | None = data.get('pq_algorithm')
        if pq_algorithm != _PQ_ALGORITHM:
            raise ValueError(
                f'Unsupported post-quantum algorithm: {pq_algorithm}'
            )

        hash_algorithm: str | None = data.get('hash_algorithm')
        if hash_algorithm != _HASH_ALGORITHM:
            raise ValueError(
                f'Unsupported hash algorithm: {hash_algorithm}'
            )

        base64_signature: str | None = data.get('signature')
        if not base64_signature:
            raise ValueError('Signature is missing from data contract')

        pq_signature: str | None = data.get('pq_signature')
        if not pq_signature:
            raise ValueError(
                'Post-quantum signature is missing from data contract'
            )

        timestamp: str | None = data.get('timestamp')
        if not isinstance(timestamp, str):
            raise ValueError('Timestamp is missing from data contract')

        try:
            ecdsa_signature: bytes = base64.b64decode(base64_signature)
            mldsa_signature: bytes = base64.b64decode(pq_signature)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise ValueError('Signature is not valid base64') from exc

        if not ecdsa_signature or not mldsa_signature:
            raise ValueError('Signature is empty')

        sig: MessageSignature = MessageSignature(data_secret)
        sig.format_version = format_version
        sig.hash_algorithm = hash_algorithm
        sig.pq_algorithm = pq_algorithm
        sig.base64_signature = base64_signature
        sig.signature = ecdsa_signature
        sig.pq_signature = pq_signature
        sig.timestamp = datetime.fromisoformat(timestamp)
        sig.certificate_cn = data.get('certificate')

        return sig

    def sign_message(self, message: str) -> HybridSignature:
        '''
        Sign a message with a hybrid secret
        '''

        if not self.data_secret:
            raise ValueError('secret is not defined')

        self.message = message

        hybrid_signature: HybridSignature = self.data_secret.sign_message(
            message, SignaturePurpose.DATA_CONTRACT
        )

        self.signature = hybrid_signature.ecdsa
        self.base64_signature = hybrid_signature.ecdsa_b64()
        self.pq_signature = hybrid_signature.mldsa_b64()
        self.format_version = HYBRID_FORMAT_VERSION
        self.hash_algorithm = _HASH_ALGORITHM
        self.pq_algorithm = _PQ_ALGORITHM

        self.timestamp = datetime.now()
        self.verified = True
        return hybrid_signature

    def verify_message(self, message: str,
                       data_secret: DataSecret | None = None) -> None:
        '''
        Verify the hybrid signature for the message
        '''

        if data_secret:
            self.data_secret = data_secret
            self.certificate_cn = data_secret.common_name

        if not self.data_secret:
            raise ValueError('secret is not defined')

        if self.certificate_cn != self.data_secret.common_name:
            raise ValueError(
                'The signing cert {} does not match the cert {}'
                'used for verfication'.format(
                    self.certificate_cn, self.data_secret.common_name
                )
            )

        if not self.signature or not self.pq_signature:
            raise ValueError('no signature available to verify')

        base64_signature: str = self.base64_signature or base64.b64encode(
            self.signature
        ).decode('ascii')
        try:
            signature: HybridSignature = HybridSignature.from_b64(
                base64_signature, self.pq_signature
            )
        except (binascii.Error, ValueError, TypeError) as exc:
            raise ValueError('Signature is not valid base64') from exc

        self.data_secret.verify_message_signature(
            message, signature, SignaturePurpose.DATA_CONTRACT
        )

        self.verified = True


class ServiceSignature(MessageSignature):
    def __init__(self, secret: ServiceDataSecret) -> None:
        '''
        Constructor

        :raises ValueError: if the class of the secret does not match
        '''

        if not isinstance(secret, ServiceDataSecret):
            raise ValueError(f'Incorrect secret type {type(secret)}')

        super().__init__(secret)


class NetworkSignature(MessageSignature):
    def __init__(self, secret: NetworkDataSecret) -> None:
        '''
        Constructor

        :raises ValueError: if the class of the secret does not match
        '''

        if not isinstance(secret, NetworkDataSecret):
            raise ValueError(f'Incorrect secret type {type(secret)}')

        super().__init__(secret)
