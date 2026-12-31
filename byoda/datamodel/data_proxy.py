'''
Class for modeling REST Data API requests that are proxied by a pod to other
pods

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import orjson

from uuid import UUID
from copy import copy
from typing import TypeVar
from logging import Logger
from logging import getLogger
from collections import namedtuple
from datetime import datetime
from datetime import timedelta
from datetime import timezone

from anyio import create_task_group

from pydantic import BaseModel

from opentelemetry.trace import get_tracer
from opentelemetry.sdk.trace import Tracer


from byoda.util.api_client.api_client import ApiClient
from byoda.util.api_client.api_client import HttpResponse

from byoda.datatypes import DataRequestType
from byoda.datatypes import NetworkLink

from byoda.datatypes import DATA_API_URL

from byoda.datamodel.dataclass import SchemaDataItem
from byoda.datamodel.filter_expression import validate_filter_structure

from byoda.models.data_api_models import QueryModel
from byoda.models.data_api_models import QueryResponseModel
from byoda.models.data_api_models import RemoteWriteModel
from byoda.models.data_api_models import UpsertModel
from byoda.models.data_api_models import SIGNATURE_FORMAT_VERSION

from byoda.secrets.member_secret import MemberSecret
from byoda.secrets.member_data_secret import MemberDataSecret
from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.hybrid_signature import SignaturePurpose

from byoda import config

from ..exceptions import ByodaRuntimeError
from ..exceptions import ByodaValueError

_LOGGER: Logger = getLogger(__name__)
TRACER: Tracer = get_tracer(__name__)

POD_TO_POD_PORT = 444

# How long a signed recursive query remains valid
QUERY_EXPIRATION: timedelta = timedelta(seconds=300)

# How far the clock of the originating pod may run ahead of ours
MAX_CLOCK_SKEW: timedelta = timedelta(seconds=60)

Network = TypeVar('Network')
Member = TypeVar('Member')
Schema = TypeVar('Schema')

ProxyResponse = namedtuple('ProxyResponse', ['target', 'data'])


# Body of the response to a write request
type WriteResult = int | dict[str, object]

# The remote member may give access to a request that another pod forwards
NO_ACCESS_STATUSES: tuple[int, ...] = (401, 403)

UNREACHABLE: tuple[int, WriteResult] = (
    502, {'detail': 'Could not reach the remote member'}
)


class DataProxy:
    __slots__: list[str] = [
        'member', 'schema', 'class_name',
        'incoming_depth', 'updated_depth',
        'incoming_query', 'updated_query',
        'request_type', 'data_request_type',
    ]

    def __init__(self, member: Member) -> None:
        self.member: Member = member

        if not member.schema:
            raise ValueError('Schema has not yet been loaded')

        self.schema: Schema = member.schema

        self.incoming_depth: int | None = None
        self.updated_depth: int | None = None
        self.incoming_query: QueryModel | None = None
        self.data_request_type: DataRequestType | None | None = None
        self.updated_query: QueryModel | None = None

        self.class_name: str | None = None

    def clear(self) -> None:
        '''
        Clear state from previous queries
        '''

        self.class_name = None
        self.updated_depth = None
        self.updated_query = None
        self.incoming_depth = None
        self.incoming_query = None

    @TRACER.start_as_current_span('DataProxy.request')
    async def proxy_query_request(
        self, class_name: str, query: QueryModel, sending_member_id: UUID,
        log_data: dict[str, any]
    ) -> list[dict[str, any]]:
        '''
        Manipulates the original request to decrement the query depth by 1,
        sends the updated request to all network links that have one of the
        provided relations in the query, and returns the results.

        :param class_name: the object requested in the query
        :param query: the original query string received by the pod
        :param data_request_type:
        :param sending_member_id: member ID of the pod that sent the request
        :returns: the results as a list of dicts, with the UUID of the remote
        member as the key and the returned data as the value
        '''

        if query.depth < 1:
            raise ValueError('Requests with depth < 1 are not proxied')

        self.clear()

        self.class_name = class_name

        self.incoming_query = query
        self.incoming_depth = query.depth

        self.updated_depth = self.incoming_depth - 1
        self.updated_query = copy(self.incoming_query)
        self.updated_query.depth = self.updated_depth

        self.data_request_type: DataRequestType = DataRequestType.QUERY

        targets: list[UUID] = await self._get_proxy_targets(sending_member_id)

        if not targets:
            _LOGGER.debug('No targets to proxy query to', extra=log_data)
            return []

        _LOGGER.debug(
            'Pod to proxy query request to pod(s)',
            extra=log_data | {'targets': targets, 'target_count': len(targets)}
        )

        processed_data: list[ProxyResponse] = []

        async def query_target(target: UUID) -> None:
            # Each pod decides whether the originator of the query has access
            # so it is normal for some of the pods to reject the query. That
            # must not affect the results from the other pods.
            try:
                data: dict[str, any] | None = await self._exec_data_query(
                    target, log_data | {'target': target}
                )
            except (ByodaRuntimeError, ValueError) as exc:
                _LOGGER.debug(
                    'Got exception querying a pod',
                    extra=log_data | {'target': target, 'exception': exc}
                )
                return

            if data:
                processed_data.append(ProxyResponse(target, data))

        async with create_task_group() as task_group:
            for target in targets:
                task_group.start_soon(query_target, target)

        _LOGGER.debug(
            'Received data from pods',
            extra=log_data | {
                'pod_response_count': len(processed_data),
                'target_count': len(targets),
            }

        )

        if not processed_data:
            return []

        all_data: list[dict] = self._process_network_query_data(
                processed_data
        )

        return all_data

    async def _get_proxy_targets(self, sending_member_id: UUID) -> list[UUID]:
        '''
        Gets a list of targets that the Data request should be proxied to
        '''
        remote_member_id: UUID | None = self.incoming_query.remote_member_id
        if (remote_member_id
                and self.data_request_type == DataRequestType.QUERY):
            return [remote_member_id]

        relations: list[str] = self.incoming_query.relations or []
        network_links: list[NetworkLink] = \
            await self.member.data.load_network_links(relations) or []

        _LOGGER.debug(
            f'Filtering {len(network_links)} network links on '
            f'relations: {", ".join(relations)}'
        )

        # The originator already has its own data and would reject the query.
        # For writes, the remote member was already tried
        origin_member_id: UUID | None = self.incoming_query.origin_member_id
        network_links = [
            link for link in network_links
            if str(link.member_id) not in (
                str(origin_member_id), str(remote_member_id)
            )
        ]

        if not relations:
            targets = [
                target.member_id for target in network_links
                if target.member_id != sending_member_id
            ]
            _LOGGER.debug(
                f'Adding all {len(network_links)} network_links as targets'
            )
            return targets

        targets: list[UUID] = []
        for target in network_links:
            # Matching relations is case insensitive
            relation: str = target.relation.lower()

            member_id: UUID
            if not target.member_id:
                continue
            elif isinstance(target.member_id, str):
                member_id = UUID(target.member_id)
            else:
                member_id = target.member_id

            if relation in relations:
                if str(member_id).startswith('aaaaaaaa'):
                    _LOGGER.debug(
                        f'We do not proxy to test UUIDs: {member_id}'
                    )
                elif member_id == sending_member_id:
                    _LOGGER.debug(
                        f'Not adding target {member_id} as it is the '
                        f'sending pod'
                    )
                else:
                    _LOGGER.debug(
                        f'Adding target {member_id} as a {relation}'
                    )
                    targets.append(member_id)

        return targets

    async def proxy_write(
        self, action: DataRequestType, class_name: str,
        write: RemoteWriteModel, sending_member_id: UUID
    ) -> tuple[int, WriteResult]:
        '''
        Sends a signed request to append or upsert data to the remote member.
        If we can't reach the remote member or it does not give the originator
        access, and the depth allows it, we ask the pods in our network to
        forward the request, as the remote member may have a link with one of
        them.

        :param action: append or upsert
        :param class_name: the class to write to
        :param write: the signed request
        :param sending_member_id: member ID of the pod that sent the request
        :returns: the HTTP status and the body of the response
        :raises: ByodaValueError if the request can't be forwarded
        '''

        if write.depth < 1:
            raise ByodaValueError('Requests with depth < 1 are not proxied')

        target: UUID | None = write.remote_member_id
        if not target:
            raise ByodaValueError(
                f'{action.value.capitalize()} requests must have a '
                'remote member ID'
            )

        self.clear()

        self.class_name = class_name

        self.incoming_query = write
        self.incoming_depth = write.depth

        self.updated_depth = self.incoming_depth - 1
        self.updated_query = copy(self.incoming_query)
        self.updated_query.depth = self.updated_depth

        self.data_request_type: DataRequestType = action

        # The remote member goes first, so that the data is only shared with
        # other pods if that is needed to reach the remote member
        result: tuple[int, WriteResult] | None = await self._exec_write(target)
        if write.depth == 1 or (result and result[0] not in NO_ACCESS_STATUSES):
            return result or UNREACHABLE

        results: list[tuple[int, WriteResult]] = []

        async def write_through(relay: UUID) -> None:
            relay_result = await self._exec_write(relay)
            if relay_result:
                results.append(relay_result)

        relays: list[UUID] = await self._get_proxy_targets(sending_member_id)
        async with create_task_group() as task_group:
            for relay in relays:
                task_group.start_soon(write_through, relay)

        # The remote pod only stores the data once and returns a count of 0
        # for the copies that it received through other pods
        stored = [item for item in results if item[0] == 200]
        if stored:
            return max(stored, key=lambda item: self._get_count(item[1]))

        # Prefer the reason why the remote member did not store the data over
        # messages that a pod could not or would not forward the request
        for item in results:
            if (item[0] not in NO_ACCESS_STATUSES
                    and item[0] != UNREACHABLE[0]):
                return item

        return result or UNREACHABLE

    @staticmethod
    def _get_count(body: WriteResult) -> int | None:
        '''
        Gets the number of objects written, None if the body is not valid
        '''

        count: object = body.get('count') if isinstance(body, dict) else body
        return count if type(count) is int else None

    async def _exec_write(self, target: UUID
                          ) -> tuple[int, WriteResult] | None:
        '''
        Sends the request to a pod

        :returns: the HTTP status and body of the response or None if we could
        not reach the pod or its response is not valid
        '''

        member: Member = self.member

        fqdn: str = MemberSecret.create_commonname(
            target, member.service_id, member.network.name
        )
        url: str = DATA_API_URL.format(
            protocol='https', fqdn=fqdn, port=POD_TO_POD_PORT,
            service_id=member.service_id, class_name=self.class_name,
            action=self.data_request_type.value
        )

        try:
            resp: HttpResponse = await ApiClient.call(
                url, method='POST', secret=member.tls_secret,
                data=self.updated_query.model_dump(), raise_for_error=False
            )
            body: WriteResult = resp.json()
        except (ByodaRuntimeError, ValueError) as exc:
            _LOGGER.debug(
                'Could not send request to pod',
                extra={'target': target, 'exception': exc}
            )
            return None

        if resp.status_code == 200 and self._get_count(body) is None:
            _LOGGER.debug('Invalid response', extra={'target': target})
            return None

        return resp.status_code, body

    async def _exec_data_query(self, target: UUID, log_data: dict[str, any]
                               ) -> dict[str, any] | None:
        '''
        Execute the REST Data query

        :param target: the member ID of the pod to send the query to
        :param log_data: additional data to log
        :returns: the query response of the remote pod
        :raises: ByodaRuntimeError if the pod can not be reached or rejects
        the query, ValueError if its response is not valid
        '''

        member: Member = self.member
        network: Network = member.network
        service_id: int = member.service_id

        fqdn: str = MemberSecret.create_commonname(
            target, service_id, network.name
        )

        url: str = DATA_API_URL.format(
            protocol='https', fqdn=fqdn, port=POD_TO_POD_PORT,
            service_id=service_id, class_name=self.class_name,
            action=self.data_request_type.value
        )

        data_query: dict[str, object] = self.updated_query.model_dump()
        resp: HttpResponse = await ApiClient.call(
            url, method='POST', secret=member.tls_secret,
            data=data_query
        )

        data: dict[str, any] = resp.json()

        if not data:
            _LOGGER.debug('Did not get data back from target', extra=log_data)
            return None

        if (not isinstance(data, dict)
                or not isinstance(data.get('edges'), list)):
            raise ValueError(f'Invalid query response from pod {target}')

        _LOGGER.debug(
            'Data API request returned data class',
            extra=log_data | {'item_count': len(data['edges'])}
        )

        return data

    def _process_network_query_data(self,
                                    network_data: list[QueryResponseModel]
                                    ) -> list[dict]:
        '''
        Processes the data collected from all the queried pods

        :param class_name: The name of the object class requested in the query
        :param network_data: the data collected from the remote pods
        '''

        data_class: SchemaDataItem = self.schema.data_classes[self.class_name]
        if data_class.referenced_class:
            data_class = data_class.referenced_class
            self.class_name = data_class.name

        proxied_query_exceptions: int = 0
        all_edges: list = []
        for target_id, target_data in network_data:
            if isinstance(target_data, Exception):
                proxied_query_exceptions += 1
                continue
            elif not target_data:
                _LOGGER.debug(f'POD {target_id} returned no data')
                continue

            edges: list[dict[str, any]] = target_data['edges']

            _LOGGER.debug(
                f'Got {len(edges)} items from remote pod {target_id}'
            )
            all_edges.extend(edges)

        _LOGGER.debug(
            f'Collected {len(all_edges)} items after cleaning up the '
            f'results. Got {proxied_query_exceptions} exceptions'
        )
        return all_edges

    @staticmethod
    def check_limits(query: QueryModel | RemoteWriteModel, max_query_depth: int
                     ) -> None:
        '''
        Checks the age and the depth of a signed query

        :param query: the signed query
        :param max_query_depth: the maximum depth set by the service contract
        :raises: ByodaValueError
        '''

        timestamp: datetime = query.timestamp
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        age: timedelta = datetime.now(timezone.utc) - timestamp
        if age > QUERY_EXPIRATION or age < -MAX_CLOCK_SKEW:
            raise ByodaValueError('Signed query has expired')

        if query.origin_depth > max_query_depth:
            raise ByodaValueError(
                f'Query depth {query.origin_depth} exceeds the maximum of '
                f'{max_query_depth}'
            )

        # The pod of the originator decrements the depth before forwarding
        if query.depth >= query.origin_depth:
            raise ByodaValueError(
                'Depth of a forwarded query must be less than origin_depth'
            )

    @staticmethod
    @TRACER.start_as_current_span('DataProxy.verify_signature')
    async def verify_signature(service_id: int, class_name: str,
                               query: QueryModel | RemoteWriteModel) -> None:
        '''
        Verifies that the originator of a recursive query signed the query

        :param service_id: the service ID of the request
        :param class_name: the data class that is queried
        :param query: the query, as received
        :raises: ValueError, byoda.secrets.secret.InvalidSignature if the
        verification of the signature fails
        '''

        if not query.origin_signature or not query.origin_pq_signature:
            raise ValueError(
                'Both origin_signature and origin_pq_signature are required'
            )

        plaintext: bytes = DataProxy._create_plaintext(
            service_id, class_name, query
        )

        network: Network = config.server.network
        secret: MemberDataSecret = await MemberDataSecret.download(
            query.origin_member_id, service_id, network.name
        )

        signature: HybridSignature = HybridSignature.from_b64(
            query.origin_signature, query.origin_pq_signature
        )

        secret.verify_message_signature(
            plaintext, signature, SignaturePurpose.DATA_PROXY_REQUEST
        )

    @staticmethod
    def _create_plaintext(service_id: int, class_name: str,
                          query: QueryModel | RemoteWriteModel) -> bytes:
        '''
        Creates the message to sign. It covers everything in the request that
        determines what data is returned so that a pod forwarding the query
        can not use the signature for another query. 'depth' is not included
        as each pod decrements it.
        '''

        if query.signature_format_version != SIGNATURE_FORMAT_VERSION:
            raise ValueError(
                f'Signature format {query.signature_format_version} not '
                'supported'
            )

        envelope: dict[str, object] = {
            'signature_format_version': SIGNATURE_FORMAT_VERSION,
            'service_id': int(service_id),
            'class_name': class_name,
            'query_id': query.query_id,
            'origin_member_id': query.origin_member_id,
            'origin_depth': query.origin_depth,
            'remote_member_id': query.remote_member_id,
            'relations': query.relations,
            'timestamp': query.timestamp,
        }

        if isinstance(query, RemoteWriteModel):
            action: DataRequestType = DataRequestType.APPEND
            if isinstance(query, UpsertModel):
                action = DataRequestType.UPSERT

            data: object = query.data
            if isinstance(data, BaseModel):
                data = data.model_dump(exclude_none=True)

            envelope |= {
                'action': action.value,
                'data': data,
                'origin_class_name': getattr(
                    query, 'origin_class_name', None
                ),
            }
        else:
            validate_filter_structure(query.filter)
            envelope |= {
                'action': DataRequestType.QUERY.value,
                'filters': query.filter,
                'fields': sorted(query.fields) if query.fields else None,
                'first': query.first,
                'after': query.after,
            }

        return orjson.dumps(envelope, option=orjson.OPT_SORT_KEYS)

    @TRACER.start_as_current_span('DataProxy.sign_query')
    def sign_query(self, class_name: str, query: QueryModel | RemoteWriteModel
                   ) -> None:
        '''
        Makes our membership the originator of the query and signs it

        :param class_name: the data class that is queried
        :param query: the query to sign, which will be updated
        '''

        member: Member = self.member

        query.origin_member_id = member.member_id
        query.origin_depth = query.depth
        query.timestamp = datetime.now(timezone.utc)
        query.signature_format_version = SIGNATURE_FORMAT_VERSION

        signature: HybridSignature = member.data_secret.sign_message(
            DataProxy._create_plaintext(member.service_id, class_name, query),
            SignaturePurpose.DATA_PROXY_REQUEST
        )
        query.origin_signature = signature.ecdsa_b64()
        query.origin_pq_signature = signature.mldsa_b64()
