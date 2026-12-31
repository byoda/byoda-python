'''
Class for modeling permissions specified in the JSON Schema used
for generating the Rest Data API code based on Jinja2
templates

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from uuid import UUID
from typing import TypeVar
from logging import Logger
from logging import getLogger

from byoda.datatypes import IdType
from byoda.datatypes import RightsEntityType
from byoda.datatypes import DataOperationType
from byoda.datatypes import NetworkLink

from byoda import config

_LOGGER: Logger = getLogger(__name__)

RequestAuth = TypeVar('RequestAuth')
Member = TypeVar('Member')
Account = TypeVar('Account')
PodServer = TypeVar('PodServer')


class DataAccessRight:
    '''
    Models a permission for a entity listed under the '#accesscontrol'
    of an object in the service contract / JSON Schema
    '''

    __slots__: list[str] = [
        'distance', 'relations', 'source_signature_required',
        'anonimized_responses', 'search_condition', 'search_match',
        'search_casesensitive', 'data_operation', 'distance',
        'casesensitive'
    ]

    def __init__(self, permission_data: str | dict):
        self.distance: int | None = None
        self.relations: set[str] | None = None
        self.source_signature_required: bool | None = None
        self.anonimized_responses: bool | None = None
        self.search_condition: str | None = None
        self.search_match: str | None = None
        self.search_casesensitive: bool | None = None

        if isinstance(permission_data, str):
            self.data_operation: DataOperationType = \
                DataOperationType(permission_data)
            return

        self.data_operation: DataOperationType = \
            DataOperationType(permission_data['permission'])

        self.distance = permission_data.get('distance', 0)

        # Relations are converted to lower case
        self.relations = self._parse_relations(permission_data)

        self.source_signature_required = \
            permission_data.get('source_signature_required')
        self.anonimized_responses = permission_data.get('anonimized_responses')

        if self.data_operation == DataOperationType.SEARCH:
            if (self.distance or self.relations or
                    self.source_signature_required or
                    self.anonimized_responses):
                raise ValueError(
                    'Search right cannot have other '
                    'parameters than the permission'
                )
            self.search_condition = permission_data.get('match', 'exact')
            self.casesensitive = permission_data.get('casesensitive', True)

    @staticmethod
    def _parse_relations(rights: dict[str, object]) -> set[str]:
        '''
        Gets the relations, in lower case, from an access right. The contract
        can specify a single relation or a list of relations
        '''

        relations: str | list[str] = rights.get('relation') or []
        if isinstance(relations, str):
            relations = [relations]

        return {relation.lower() for relation in relations}

    @staticmethod
    def get_access_rights(entity_type_data: str, permission_data: str | dict
                          ) -> tuple[RightsEntityType, list]:
        '''
        Factory for DataAccessRight

        returns: tuple of RightsEntityType and list of DataAccessRights
        '''

        entity_type: RightsEntityType = RightsEntityType(entity_type_data)

        permissions = list()
        for action in permission_data['permissions']:
            if entity_type == RightsEntityType.MEMBER:
                permission = MemberDataAccessRight(action)
            elif entity_type == RightsEntityType.NETWORK:
                permission = NetworkDataAccessRight(action)
            elif entity_type == RightsEntityType.SERVICE:
                permission = ServiceDataAccessRight(action)
            elif entity_type == RightsEntityType.ANY_MEMBER:
                permission = AnyMemberDataAccessRight(action)
            elif entity_type == RightsEntityType.ANONYMOUS:
                permission = AnonymousDataAccessRight(action)

            # The distance and relation can be set for all permissions of
            # the entity
            if not permission.distance:
                permission.distance = permission_data.get('distance')
            if not permission.relations:
                permission.relations = DataAccessRight._parse_relations(
                    permission_data
                )

            permissions.append(permission)

        permissions_log: str = ''
        for permission in permissions:
            permissions_log += f'{type(permission)}{permission.data_operation}'

        log_extra: dict[str, str | UUID | int] = {
            'entity_type': entity_type,
            'permissions': permissions_log
        }
        _LOGGER.debug('Access right found', extra=log_extra)
        return entity_type, permissions

    async def authorize(self, service_id: int, operation: DataOperationType,
                        depth: int) -> tuple[bool | None, Member | None]:
        '''
        Returns our membership for the service if the operation matches
        this access right

        :param service_id: the requested ID of the service
        :param operation: the requested operation to authorize
        :param depth: the requested depth of recursion
        :returns: tuple of bool and Member. the bool may be None if the
        requested operation does not match this instance of the class
        derived from DataAccessRight. bool will be Fals if the requested
        recursion depth exceeds to 'distance' for the access right.
        '''

        server: PodServer = config.server
        account: Account = server.account

        if self.data_operation != operation:
            return None, None

        if self.distance and depth > self.distance:
            log_extra: dict[str, str | UUID | int] = {
                'service_id': service_id,
                'operation': operation.value,
                'depth': depth,
                'max_distance': self.distance
            }
            _LOGGER.debug(
                'Requested recursion depth exceeds the max distance',
                extra=log_extra
            )
            return False, None

        member: Member = await account.get_membership(service_id)

        return True, member


class MemberDataAccessRight(DataAccessRight):
    async def authorize(self, auth: RequestAuth, service_id: int,
                        operation: DataOperationType, depth: int) -> bool:
        '''
        Authorizes Data API requests by ourselves

        :param auth: the object with info about the authentication of the
        client
        :param service_id: service membership that received the Data API
        request
        :param operation: the requested operation
        :returns: whether this access right authorizes the requested
        operation. A False return does not mean that the operation is not
        authorized, it just means that this access right does not authorize
        it
        '''

        log_extra: dict[str, str | UUID | int] = {
            'service_id': service_id,
            'operation': operation.value,
            'depth': depth
        }
        _LOGGER.debug(
            'Authorizing member access for data item', extra=log_extra
        )

        allowed: bool | None
        member: Member | None
        allowed, member = await super().authorize(service_id, operation, depth)
        log_extra['allowed'] = allowed
        if allowed is False:
            _LOGGER.debug('Request not authorized', extra=log_extra)

        if not member:
            _LOGGER.debug(
                'This pod is not a member of service', extra=log_extra
            )
            return False

        if auth.member_id and auth.member_id == member.member_id:
            _LOGGER.debug(
                'Authorization success for ourselves', extra=log_extra
            )
            return True

        _LOGGER.debug(f'{auth.member_id} is not ourselves: {member.member_id}')
        return False


class AnyMemberDataAccessRight(DataAccessRight):
    async def authorize(self, auth: RequestAuth, service_id: int,
                        operation: DataOperationType, depth: int) -> bool:
        '''
        Authorizes Data API requests by any member of the service

        :param auth: the object with info about the authentication of the
        client
        :param service_id: service membership that received the Data API
        request
        :param operation: the requested operation
        :returns: whether this access right authorizes the requested
        operation. A False return does not mean that the operation is not
        authorized, it just means that this access right does not authorize
        it
        '''

        log_extra: dict[str, str | UUID | int] = {
            'service_id': service_id,
            'operation': operation.value,
            'depth': depth
        }
        _LOGGER.debug(
            'Authorizing any member access for data item', extra=log_extra
        )

        allowed: bool | None
        member: Member | None
        allowed, member = await super().authorize(service_id, operation, depth)
        log_extra['allowed'] = allowed
        if allowed is False:
            _LOGGER.debug('Request not authorized', extra=log_extra)

        if not member:
            _LOGGER.debug(
                'This pod is not a member of service', extra=log_extra
            )
            return False

        if auth.member_id and auth.service_id == service_id:
            _LOGGER.debug(
                'Authorization success for any member of the service: '
                f'{auth.member_id}', extra=log_extra
            )
            return True

        _LOGGER.debug(
            'Authorization failed for any member of the service: '
            f'{auth.member_id}', extra=log_extra
        )

        return False


class NetworkDataAccessRight(DataAccessRight):
    async def authorize(self, auth: RequestAuth, service_id: int,
                        operation: DataOperationType, depth: int) -> bool:
        '''
        Authorizes Data API requests by people that are in your network

        For recursive requests, 'auth' is for the originator of the request.
        If we do not have a link with the originator then the originator is
        only authorized if this access right permits a distance of more than
        1 and we have a link with the pod that forwarded the request to us.
        That pod performed the same check for the originator.

        :param auth: the object with info about the authentication of the
        client
        :param service_id: service membership that received the Data API
        request
        :returns: whether the client is authorized to perform the requested
        operation
        '''

        log_extra: dict[str, str | UUID | int] = {
            'service_id': service_id,
            'operation': operation.value,
            'depth': depth
        }
        _LOGGER.debug(
            'Authorizing network access for data item', extra=log_extra
        )

        if self.relations:
            _LOGGER.debug(
               'Relation of network links must be one of '
               f'{", ".join(self.relations or {})} '
               f'for member_id {auth.member_id}', extra=log_extra
            )
        else:
            _LOGGER.debug(
                'Network links with any relation are acceptable',
                extra=log_extra
            )

        allowed: bool | None
        member: Member | None
        allowed, member = await super().authorize(service_id, operation, depth)
        log_extra['allowed'] = allowed
        if allowed is False:
            _LOGGER.debug('Request not authorized', extra=log_extra)

        if not member:
            _LOGGER.debug(
                'This pod is not a member of service', extra=log_extra
            )
            return False

        if auth.member_id:
            links: list[NetworkLink] = await member.load_network_links() or []
            log_extra['links'] = len(links)

            if self._has_link(links, auth.member_id):
                _LOGGER.debug(
                    'Network authorization successful', extra=log_extra
                )
                return True

            max_distance: int = self.distance or 1
            if (auth.relay_member_id and 1 < auth.hops <= max_distance
                    and self._has_link(links, auth.relay_member_id)):
                _LOGGER.debug(
                    'Network authorization successful through relay',
                    extra=log_extra | {
                        'relay_member_id': auth.relay_member_id,
                        'hops': auth.hops
                    }
                )
                return True

        _LOGGER.debug('Network authorization rejected', extra=log_extra)
        return False

    def _has_link(self, links: list[NetworkLink], member_id: UUID) -> bool:
        '''
        Do we have a link with the member with one of the permitted relations?
        '''

        return any(
            link.member_id == member_id
            and (not self.relations or link.relation.lower() in self.relations)
            for link in links
        )


class ServiceDataAccessRight(DataAccessRight):
    async def authorize(self, auth: RequestAuth, service_id: int,
                        operation: DataOperationType, depth: int) -> bool:
        '''
        Authorizes Data API requests by the service itself

        :param auth: the object with info about the authentication of the
        client
        :param service_id: service membership that received the Data API
        request
        :param operation: the requested operation
        :returns: whether this access right authorizes the requested
        operation. A False return does not mean that the operation is not
        authorized, it just means that this access right does not authorize
        it
        '''

        log_extra: dict[str, str | UUID | int] = {
            'service_id': service_id,
            'operation': operation.value,
            'depth': depth
        }
        _LOGGER.debug(
            'Authorizing access by the service for data item', extra=log_extra
        )

        allowed: bool | None
        member: Member | None
        allowed, member = await super().authorize(service_id, operation, depth)
        log_extra['allowed'] = allowed
        if allowed is False:
            _LOGGER.debug('Request not authorized', extra=log_extra)

        if not member:
            _LOGGER.debug(
                'This pod is not a member of service', extra=log_extra
            )
            return False

        if (auth is not None and auth.id_type == IdType.SERVICE
                and service_id == auth.service_id):
            _LOGGER.debug(
                'Authorization success for request from the service: '
                f'{auth.service_id}', extra=log_extra
            )
            return True

        _LOGGER.debug(
            'Authorization failed for request from the service: '
            f'{auth.service_id if auth else None}', extra=log_extra
        )
        return False


class AnonymousDataAccessRight(DataAccessRight):
    async def authorize(self, auth: RequestAuth | None, service_id: int,
                        operation: DataOperationType, depth: int) -> bool:
        '''
        Authorizes Data API requests by the service itself

        :param auth: the object with info about the authentication of the
        client
        :param service_id: service membership that received the Data API
        request
        :param operation: the requested operation
        :returns: whether this access right authorizes the requested
        operation. A False return does not mean that the operation is not
        authorized, it just means that this access right does not authorize
        it
        '''

        log_extra: dict[str, str | UUID | int] = {
            'service_id': service_id,
            'operation': operation.value,
            'depth': depth
        }
        _LOGGER.debug(
            'Authorizing anonymous access by the service for data item',
            extra=log_extra
        )
        allowed: bool | None
        member: Member | None
        allowed, member = await super().authorize(service_id, operation, depth)
        log_extra['allowed'] = allowed
        if allowed is False:
            _LOGGER.debug('Request not authorized', extra=log_extra)

        if not member:
            _LOGGER.debug(
                'This pod is not a member of service', extra=log_extra
            )
            return False

        if not auth.service_id or service_id == auth.service_id:
            _LOGGER.debug(
                'Authorization success for request by an anonymous client to '
                f'service', extra=log_extra
            )
            return True

        _LOGGER.debug(
            f'Authorization failed for the service: {auth.service_id}',
            extra=log_extra
        )
        return False
