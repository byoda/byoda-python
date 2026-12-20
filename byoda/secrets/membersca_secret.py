'''
Cert manipulation for service secrets: Service CA, Service Members CA and
Service secret

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from copy import copy
from typing import TypeVar
from typing import override
from logging import Logger
from logging import getLogger

from cryptography.x509 import CertificateSigningRequest

from byoda.util.paths import Paths

from byoda.datatypes import IdType, EntityId
from byoda.datatypes import CsrSource

from .ca_secret import CaSecret

_LOGGER: Logger = getLogger(__name__)

Network = TypeVar('Network')


class MembersCaSecret(CaSecret):
    __slots__: list[str] = ['network', 'service_id']

    # CSRs that we are willing to sign and what we set for their expiration
    _ACCEPTED_CSRS: dict[IdType, int] = {
        IdType.MEMBER: 365,
        IdType.MEMBER_DATA: 365
    }

    # There are no CAs allowed under the Members CA
    _PATHLEN = 0

    @override
    def __init__(self, service_id: int, network: Network) -> None:
        '''
        Class for the Service Members CA secret.

        The first two levels of a commmon name for a member should be:
            {member_id}.members-ca-{service_id}
        :param paths: instance of Paths class defining the directory structure
        and file names of a BYODA network
        :param service: label for the service
        :param paths: object containing all the file paths for the network. If
        this parameter has a value then the 'network' parameter must be None
        :param network: name of the network. If this parameter has a value then
        the 'paths' parameter must be None
        :returns: ValueError if both 'paths' and 'network' parameters are
        specified
        :raises: (none)
        '''

        self.network: str = str(network.name)
        service_id = int(service_id)

        self.paths: Paths = copy(network.paths)
        self.paths.service_id = service_id

        super().__init__(
            cert_file=self.paths.get(
                Paths.SERVICE_MEMBERS_CA_CERT_FILE, service_id=service_id
            ),
            key_file=self.paths.get(
                Paths.SERVICE_MEMBERS_CA_KEY_FILE, service_id=service_id
            ),
            storage_driver=self.paths.storage_driver
        )

        self.service_id: int = service_id
        self.id_type: IdType = IdType.MEMBERS_CA

        # X.509 constraints
        self.ca: bool = True
        self.max_path_length = self._PATHLEN

        self.accepted_csrs: dict[IdType, int] = MembersCaSecret._ACCEPTED_CSRS

    @override
    @staticmethod
    def create_commonname(service_id: int, network: str) -> str:
        '''
        Returns the common name for the service members CA
        '''

        service_id = int(service_id)
        if not isinstance(network, str):
            raise TypeError(
                f'Network parameter must be a string, not a {type(network)}'
            )

        return (
            f'members-ca.{IdType.MEMBERS_CA.value}{service_id}.{network}'
        )

    @override
    async def create_csr(self, renew: bool = False
                         ) -> CertificateSigningRequest:
        '''
        Creates an EC P-256 private key and X.509 CSR

        :param renew: should any existing private key be used to
        renew an existing certificate
        :returns: csr
        :raises: ValueError if the Secret instance already has
                                a private key or cert
        '''

        common_name: str = MembersCaSecret.create_commonname(
            self.service_id, self.network
        )

        return await super().create_csr(common_name, renew=renew)

    def review_commonname(self, commonname: str) -> EntityId:
        '''
        Checks if the structure of common name matches with a common name of
        an MemberSecret.

        :param commonname: the commonname to check
        :returns: entity parsed from the commonname
        :raises: ValueError if the commonname is not valid for this class
        '''

        # Checks on commonname type and the network postfix
        entity_id: str = super().review_commonname(commonname)

        return entity_id

    @override
    @staticmethod
    def review_commonname_by_parameters(commonname: str, network: str,
                                        service_id: int) -> EntityId:
        '''
        Review the commonname for the specified network. Allows CNs to be
        reviewed without instantiating a class instance.

        :param commonname: the CN to check
        :raises: ValueError if the commonname is not valid for certs signed
        by instances of this class        '''

        entity_id: EntityId = CaSecret.review_commonname_by_parameters(
            commonname, network, MembersCaSecret._ACCEPTED_CSRS,
            service_id=int(service_id), uuid_identifier=True,
            check_service_id=True
        )

        return entity_id

    @override
    def review_csr(self, csr: CertificateSigningRequest,
                   source: CsrSource = None) -> EntityId:
        '''
        Review a CSR. CSRs for registering service member are permissable.

        :param csr: CSR to review
        :returns: entity, identifier
        :raises: ValueError if this object is not a CA (because it only has
        access to the cert and not the private_key) or if the CommonName
        in the CSR is not valid for signature by this CA
        '''

        if not self.private_key_file:
            _LOGGER.exception('CSR received while we are not a CA')
            raise ValueError('CSR received while we are not a CA')

        commonname: str = super().review_csr(csr)

        entity_id: EntityId = self.review_commonname(commonname)

        return entity_id
