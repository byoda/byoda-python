'''
Class for modeling claims, signing them and verifying their signature.

Content keys do not affect the content but are used to
restrict streaming & download access to the content.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from uuid import uuid4
from uuid import UUID
from typing import Self
from typing import override
from datetime import UTC
from datetime import datetime
from dataclasses import dataclass
from logging import Logger
from logging import getLogger

import orjson

from dateutil import parser as dateutil_parser

from byoda.datamodel.datafilter import DataFilterSet
from byoda.datamodel.table import QueryResult

from byoda.models.content_key import Claim as ClaimModel

from byoda.datatypes import ClaimStatus
from byoda.datatypes import IdType

from byoda.datastore.data_store import DataStore

from byoda.secrets.data_secret import DataSecret
from byoda.secrets.data_secret import InvalidSignature
from byoda.secrets.app_data_secret import AppDataSecret
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.hybrid_signature import SignaturePurpose

from byoda.util.api_client.restapi_client import RestApiClient
from byoda.util.api_client.restapi_client import HttpMethod
from byoda.util.api_client.api_client import HttpResponse

_LOGGER: Logger = getLogger(__name__)

CLAIM_FORMAT_VERSION: list[None | dict[str, str | dict[str, str]]] = [
    None,
    None,
    None,
    {
        'hash_algorithm': 'SHA256',
        'additional_claim_fields': [
            'claim_id', 'claims', 'issuer_id', 'issuer_type',
            'object_type', 'keyfield',
            'keyfield_id', 'requester_id',
            'requester_type', 'object_fields',
            'signature_timestamp', 'signature_format_version',
            'signature_url', 'renewal_url', 'confirmation_url',
            'cert_fingerprint', 'cert_expiration'
        ]
    }
]

CLAIM_FIELDS: dict[str, dict[str, UUID | list[str] | IdType | datetime]] = {
    'claim_id': {'type': UUID},
    'claims': {'type': list[str]},
    'issuer_id': {'type': str},
    'issuer_type': {'type': IdType},
    'object_type': {'type': str},
    'keyfield': {'type': str},
    'keyfield_id': {'type': UUID},
    'requester_id': {'type': UUID},
    'requester_type': {'type': IdType},
    'object_fields': {'type': list[str]},
    'signature': {'type': str},
    'pq_signature': {'type': str},
    'signature_timestamp': {'type': datetime},
    'signature_format_version': {'type': int},
    'signature_url': {'type': str},
    'renewal_url': {'type': str},
    'confirmation_url': {'type': str},
    'cert_fingerprint': {'type': str},
    'cert_expiration': {'type': datetime},
}


class Claim:
    '''
    Class for managing claims and their signatures
    '''

    __slots__: list[str] = [
        'claim_id', 'claims', 'issuer_id', 'issuer_type',
        'claim_status', 'request_id', 'object_type',
        'keyfield', 'keyfield_id', 'object_fields',
        'requester_id', 'requester_type', 'signature',
        'pq_signature', 'signature_timestamp',
        'signature_format_version',
        'signature_url', 'renewal_url', 'confirmation_url',
        'cert_fingerprint', 'cert_expiration',
        'secret', 'verified'
    ]

    def __init__(self) -> None:
        self.claim_id: UUID | None = None
        self.claims: list[str] | None = None
        self.issuer_id: UUID | None = None
        self.issuer_type: IdType | None

        self.claim_status: ClaimStatus | None = None
        self.request_id: UUID | None = None

        self.object_type: str | None = None
        self.keyfield: str | None = None
        self.keyfield_id: UUID | None = None
        self.object_fields: list[str] | None = None

        self.requester_id: UUID | None = None
        self.requester_type: IdType | None = None

        self.signature: bytes | None = None
        self.pq_signature: str | None = None
        self.signature_timestamp: datetime | None = None
        self.signature_format_version: int | None = None

        self.signature_url: str | None = None
        self.renewal_url: str | None = None
        self.confirmation_url: str | None = None

        self.cert_fingerprint: str | None = None
        self.cert_expiration: datetime | None = None

        # The secret used to create the signature
        self.secret: DataSecret | None = None

        # Did we verify the signature?
        self.verified: bool | None = None

    def as_dict(self) -> dict:
        claim_data: dict = {}
        for fieldname in CLAIM_FIELDS:
            claim_data[fieldname] = getattr(self, fieldname)

        return claim_data

    @staticmethod
    def from_model(model: ClaimModel) -> Self:
        '''
        Create Claim from the pydantic model ClaimModel

        :param model: the pydantic model
        :returns: the Claim instance
        :raises: ValueError if the model is missing required fields
        '''

        claim = Claim()
        claim._process_model(model)

        return claim

    def _process_model(self, model: ClaimModel) -> None:
        '''
        Take the data from the model to populate
        the properties of this class instance
        '''

        self.claim_id = model.claim_id
        if isinstance(self.claim_id, str):
            self.claim_id = UUID(self.claim_id)

        self.claims = model.claims
        self.issuer_id = model.issuer_id

        self.issuer_type = model.issuer_type
        if isinstance(self.issuer_type, str):
            self.issuer_type = IdType(self.issuer_type)

        self.object_type = model.object_type
        self.keyfield = model.keyfield
        self.keyfield_id = model.keyfield_id
        if isinstance(self.keyfield_id, str):
            self.keyfield_id = UUID(self.keyfield_id)

        self.object_fields = model.object_fields

        self.requester_id = model.requester_id
        if isinstance(self.requester_id, str):
            self.requester_id = UUID(self.requester_id)

        self.requester_type = model.requester_type
        if isinstance(self.requester_type, str):
            self.requester_type = IdType(self.requester_type)

        self.signature = model.signature
        self.pq_signature = model.pq_signature

        self.signature_timestamp = model.signature_timestamp
        if isinstance(self.signature_timestamp, str):
            self.signature_timestamp = dateutil_parser.parse(
                model.signature_timestamp
            )

        self.signature_format_version = model.signature_format_version

        self.signature_url = model.signature_url
        self.renewal_url = model.renewal_url
        self.confirmation_url = model.confirmation_url

        self.cert_fingerprint = model.cert_fingerprint

        self.cert_expiration = model.cert_expiration
        if isinstance(self.cert_expiration, str):
            self.cert_expiration = dateutil_parser.parse(
                self.cert_expiration
            )

    @staticmethod
    def from_dict(claim_data: dict[str, str]) -> Self:
        '''
        Factory for creating an instance of the class from claim data
        retrieved from the data store
        '''

        claim = Claim()

        claim.claim_id = claim_data.get('claim_id')
        if isinstance(claim.claim_id, str):
            claim.claim_id = UUID(claim.claim_id)

        claim.claims = claim_data.get('claims')
        claim.issuer_id = claim_data.get('issuer_id')

        claim.issuer_type = claim_data.get('issuer_type')
        if isinstance(claim.issuer_type, str):
            claim.issuer_type = IdType(claim.issuer_type)

        claim.object_type = claim_data.get('object_type')
        claim.keyfield = claim_data.get('keyfield')
        claim.keyfield_id = claim_data.get('keyfield_id')
        if isinstance(claim.keyfield_id, str):
            claim.keyfield_id = UUID(claim.keyfield_id)

        claim.object_fields = claim_data.get('object_fields')

        claim.requester_id = claim_data.get('requester_id')
        if isinstance(claim.requester_id, str):
            claim.requester_id = UUID(claim.requester_id)

        claim.requester_type = claim_data.get('requester_type')
        if isinstance(claim.requester_type, str):
            claim.requester_type = IdType(claim.requester_type)

        claim.signature = claim_data.get('signature')
        claim.pq_signature = claim_data.get('pq_signature')

        claim.signature_timestamp = claim_data.get('signature_timestamp')
        if isinstance(claim.signature_timestamp, str):
            claim.signature_timestamp = dateutil_parser.parse(
                claim_data['signature_timestamp']
            )

        claim.signature_format_version = claim_data.get(
            'signature_format_version'
        )

        claim.signature_url = claim_data.get('signature_url')
        claim.renewal_url = claim_data.get('renewal_url')
        claim.confirmation_url = claim_data.get('confirmation_url')

        claim.cert_fingerprint = claim_data.get('cert_fingerprint')

        claim.cert_expiration = claim_data.get('cert_expiration')
        if isinstance(claim.cert_expiration, str):
            claim.cert_expiration = dateutil_parser.parse(
                claim.cert_expiration
            )

        return claim

    @staticmethod
    def build(claims: list[str], issuer_id: str, issuer_type: IdType,
              object_type: str, keyfield: str, keyfield_id: UUID,
              object_fields: list[str],
              requester_id: UUID, requester_type: IdType,
              signature_url: str, renewal_url: str,
              confirmation_url, claim_id: UUID | None = None) -> Self:
        '''
        Factory for creating an instance of the class
        '''

        claim = Claim()
        if claim_id:
            claim.claim_id = claim_id
        else:
            claim.claim_id = uuid4()

        claim.claims = claims
        claim.issuer_id = issuer_id
        claim.issuer_type = issuer_type

        claim.object_type = object_type
        claim.keyfield = keyfield
        claim.keyfield_id = keyfield_id
        claim.object_fields = object_fields

        claim.requester_id = requester_id
        claim.requester_type = requester_type

        claim.signature_url = signature_url
        claim.renewal_url = renewal_url
        claim.confirmation_url = confirmation_url

        return claim

    async def get_claim_data(self, member_id: UUID, data_store: DataStore
                             ) -> list:
        '''
        Gets the data covered by the signature from the data store

        :returns: a list of Claim instances
        '''

        if (not self.object_type or not self.keyfield_id
                or not self.keyfield or not self.object_fields):
            raise ValueError('Claim is missing required fields')

        filter_set = DataFilterSet(
            {
                self.keyfield: {
                    'eq': self.keyfield_id
                }
            }
        )
        data: list[QueryResult] = await data_store.query(
            member_id, self.object_type, filter_set
        )

        claims: list[Claim] = []
        for item, _ in data or []:
            claim: Claim = Claim.from_claim_data(item)
            claims.append(claim)

        return claims

    async def store_claim(self, member_id: UUID, data_store: DataStore,
                          table_name: str) -> None:
        '''
        Stores the claim data in the data store
        '''

        for field in CLAIM_FIELDS:
            if not getattr(self, field):
                raise ValueError(f'Claim field has no data for: {field}')

        await data_store.append(member_id, table_name, self.as_dict())

    def create_signature(self, data: dict[str, any],
                         secret: DataSecret = None) -> str:
        '''
        Creates a signature for the fields in the data parameter.

        :returns: base64-encoded signature
        '''

        for field in CLAIM_FIELDS:
            if not getattr(self, field):
                if field not in ['signature', 'pq_signature',
                                 'signature_timestamp',
                                 'signature_format_version',
                                 'cert_expiration', 'cert_fingerprint']:
                    raise ValueError(f'Claim field has no data: {field}')

        if not (secret or self.secret):
            raise ValueError('No secret available to create signature')

        if not secret:
            secret = self.secret

        self.issuer_id = UUID(secret.common_name.split('.')[0])
        self.signature_timestamp = datetime.now(tz=UTC)
        self.cert_expiration = secret.cert.not_valid_after_utc
        self.cert_fingerprint = secret.fingerprint().hex()
        self.signature_format_version = 3

        sig_data: bytes = self._get_bytes(data, format_version=3)
        hybrid_signature: HybridSignature = secret.sign_message(
            sig_data, SignaturePurpose.CLAIM
        )
        self.signature = hybrid_signature.ecdsa_b64()
        self.pq_signature = hybrid_signature.mldsa_b64()
        self.verified = True

        return self.signature

    def verify_signature(self, data: dict[str, any], secret: DataSecret = None
                         ) -> bool:
        '''
        Verifies the signature
        '''

        if self.signature_format_version != 3:
            raise ValueError(
                'Unsupported signature format version: '
                f'{self.signature_format_version}'
            )

        if not self.signature or not self.pq_signature:
            raise ValueError('Claim has no signature')

        if self.cert_expiration < datetime.now(tz=UTC):
            _LOGGER.debug(f'Cert {self.cert_fingerprint} expired')
            return False

        if (not self.claim_id or not self.claims
                or not self.issuer_id or not self.issuer_type
                or not self.object_type or not self.keyfield
                or not self.keyfield_id or not self.object_fields):
            raise ValueError('Claim is missing required fields')

        if not secret:
            secret = self.secret

        if not secret:
            raise ValueError('No secret available to create signature')

        sig_data: bytes = self._get_bytes(data)

        try:
            signature: HybridSignature = HybridSignature.from_b64(
                self.signature, self.pq_signature
            )
            secret.verify_message_signature(
                sig_data, signature, SignaturePurpose.CLAIM
            )
            self.verified = True
        except InvalidSignature as exc:
            _LOGGER.info(f'Failed to verify signature: {exc}')
            self.verified = False

        return self.verified

    def _get_bytes(self, data: dict[str, any], format_version: int = 3
                   ) -> bytes:
        '''
        Creates the canonical JSON data that is subject to a signature

        :param data: the data of the target class covered by the signature
        :returns: the bytes encoding the data covered by the signature
        '''

        if format_version != 3:
            raise ValueError(
                f'Unsupported signature format version: {format_version}'
            )

        claim_data: dict[str, any] = {}
        for field in CLAIM_FORMAT_VERSION[3]['additional_claim_fields']:
            if field in ('signature', 'pq_signature'):
                continue
            claim_data[field] = getattr(self, field)

        object_data: dict[str, any] = {}
        for field in self.object_fields:
            value: any = data.get(field)
            if value is None:
                raise ValueError(f'Object data is missing field {field}')
            object_data[field] = value

        return orjson.dumps(
            {
                'claim': claim_data,
                'object': object_data,
            },
            option=orjson.OPT_SORT_KEYS,
        )


class AppClaim(Claim):
    '''
    Class for managing claims and their signatures
    '''

    @override
    @staticmethod
    def from_model(model: ClaimModel) -> Self:
        '''
        Create Claim from the pydantic model ClaimModel

        :param model: the pydantic model
        :returns: the Claim instance
        :raises: ValueError if the model is missing required fields
        '''

        claim: AppClaim = AppClaim()
        claim._process_model(model)

        return claim

    async def get_secret(self, issuer_id: UUID, service_id: int,
                         fingerprint: str) -> DataSecret:
        '''
        Returns the secret for the claim
        '''

        secret: AppDataSecret = AppDataSecret(
            issuer_id, service_id
        )

        await secret.download_cert(fingerprint)

        self.secret = secret


@dataclass(slots=True)
class ClaimRequest:
    '''
    Class tracking requests for claim signatures
    '''

    status: ClaimStatus
    request_id: UUID
    request_timestamp: datetime | None = None
    requester_id: UUID | None = None
    requester_type: IdType = IdType.MEMBER
    issuer_id: UUID | None = None
    issuer_type: IdType | None = None
    signature: str | None = None
    pq_signature: str | None = None
    signature_timestamp: datetime | None = None
    cert_fingerprint: str | None = None
    cert_expiration: datetime | None = None

    @staticmethod
    async def from_api(url: str, jwt_header: str, claims: list[str],
                       claim_data: dict[str, any]) -> Self:
        '''
        Factory for Claim. Call the moderate API and return the signed claim

        :param jwt_header: JWT signed with member_data_secret and as audience
        the app
        :param claims: claims submitted for review
        :claim_data: data for the claim
        '''

        resp: HttpResponse = await RestApiClient.call(
            url, HttpMethod.POST,
            data={
                'claims': claims,
                'claim_data': claim_data
            },
            headers={
                'Authorization': f'bearer {jwt_header}'
            }
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f'Failed to call the moderation API {url}: {resp.status_code}'
            )

        data: HttpResponse = resp.json()

        request_timestamp = data.get('request_timestamp')
        if request_timestamp:
            request_timestamp: datetime = dateutil_parser.parse(
                request_timestamp
            )

        signature_timestamp = data.get('signature_timestamp')
        if signature_timestamp:
            signature_timestamp: datetime = dateutil_parser.parse(
                signature_timestamp
            )

        cert_expiration = data.get('cert_expiration')
        if cert_expiration:
            cert_expiration: datetime = dateutil_parser.parse(cert_expiration)

        issuer_type: str = data.get('issuer_type')
        if issuer_type:
            issuer_type: IdType = IdType(issuer_type)

        claim_request = ClaimRequest(
            status=ClaimStatus(data['status']),
            request_timestamp=request_timestamp,
            request_id=data['request_id'],
            signature=data.get('signature'),
            pq_signature=data.get('pq_signature'),
            signature_timestamp=signature_timestamp,
            issuer_id=data.get('issuer_id'),
            issuer_type=IdType(data.get('issuer_type')),
            cert_fingerprint=data.get('cert_fingerprint'),
            cert_expiration=cert_expiration
        )

        return claim_request
