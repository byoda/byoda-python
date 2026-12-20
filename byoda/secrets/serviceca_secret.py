'''
Cert manipulation for service secrets: Service CA

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from typing import TypeVar
from typing import override
from logging import Logger
from logging import getLogger

from cryptography.x509 import CertificateSigningRequest

from byoda.util.paths import Paths

from byoda.datatypes import IdType
from byoda.datatypes import EntityId
from byoda.datatypes import CsrSource

from .ca_secret import CaSecret

_LOGGER: Logger = getLogger(__name__)

Network = TypeVar('Network', bound='Network')


class ServiceCaSecret(CaSecret):
    __slots__: list[str] = ['service_id', 'network']

    # CSRs that we are willing to sign and what we set for their expiration
    _ACCEPTED_CSRS: dict[IdType, int] = {
            IdType.MEMBERS_CA: 3 * 365,
            IdType.APPS_CA: 3 * 365,
            IdType.SERVICE: 365,
            IdType.SERVICE_DATA: 365,
    }

    # The longest path under service CA is: -> members_ca
    _PATHLEN = 1

    @override
    def __init__(self, service_id: int, network: Network) -> None:
        '''
        Class for the Service CA secret. Either paths or network
        parameters must be provided. If paths parameter is not provided,
        the cert_file and private_key_file attributes of the instance must
        be set before the save() or load() members are called

        :returns: ValueError if both 'paths' and 'network' parameters are
        specified
        :raises: (none)
        '''

        service_id = int(service_id)

        self.paths = network.paths
        self.paths.service_id = service_id

        super().__init__(
            cert_file=self.paths.get(
                Paths.SERVICE_CA_CERT_FILE, service_id=service_id
            ),
            key_file=self.paths.get(
                Paths.SERVICE_CA_KEY_FILE, service_id=service_id
            ),
            storage_driver=self.paths.storage_driver
        )

        self.service_id = int(service_id)

        if self.service_id < 0:
            raise ValueError(
                f'Service ID must be 0 or greater: {self.service_id}'
            )

        _LOGGER.debug(
            'Instantiating Service CA secret for service ID: '
            f'{self.service_id}'
        )

        self.network: str = network.name

        self.id_type = IdType.SERVICE_CA

        self.ca: bool = True
        self.max_path_length = self._PATHLEN

        self.accepted_csrs = self._ACCEPTED_CSRS

    @override
    @staticmethod
    def create_commonname(service_id: int, network: str) -> str:
        '''
        Returns the common name for the service CA
        '''

        service_id = int(service_id)
        if not isinstance(network, str):
            raise TypeError(
                f'Network parameter must be a string, not a {type(network)}'
            )

        return (
            f'service-ca.{IdType.SERVICE_CA.value}{service_id}.{network}'
        )

    @override
    async def create_csr(self, renew: bool = False
                         ) -> CertificateSigningRequest:
        '''
        Creates an EC P-256 private key and X.509 CSR for the Service
        issuing CA

        :param renew: should any existing private key be used to
        renew an existing certificate
        :returns: csr
        :raises: ValueError if the Secret instance already has a private key
        or cert
        '''

        commonname: str = ServiceCaSecret.create_commonname(
            self.service_id, self.network
        )

        return await super().create_csr(commonname, renew=renew)

    @override
    def review_commonname(self, commonname: str) -> EntityId:
        '''
        Checks if the structure of common name matches with a common name of
        an ServiceSecret or a MembersCaSecret. If so, it sets the 'service_id'
        property of the instance to the id parsed from the commonname

        :param commonname: the commonname to check
        :returns: service entity
        :raises: ValueError if the commonname is not valid for this class
        '''

        # Checks on the network postfix
        entity_id: str = super().review_commonname(
            commonname, uuid_identifier=False, check_service_id=False
        )

        return entity_id

    @override
    def review_csr(self, csr: CertificateSigningRequest,
                   source: CsrSource = CsrSource.WEBAPI) -> EntityId:
        '''
        Review a CSR. CSRs for register a service or or service_member_ca
        are permissable. Note that this function does not check whether the
        service identifier is already in use

        :param csr: cryptography.X509.CertificateSigningRequest
        :param source: source of the CSR
        :returns: Entity for the CSR
        :raises: ValueError if this object is not a CA (because it only has
        access to the cert and not the private_key) or if the CommonName is
        not valid in the CSR for signature by this CA
        '''

        if source != CsrSource.LOCAL:
            raise ValueError(
                'This CA does not accept CSRs received via an API call'
            )

        commonname: str = super().review_csr(csr)

        entity_id: EntityId = self.review_commonname(commonname)

        return entity_id
