'''
Cert manipulation for service secrets: Apps CA

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from copy import copy
from typing import TypeVar
from typing import override
from logging import Logger
from logging import getLogger

from cryptography import x509
from cryptography.x509 import CertificateSigningRequest

from byoda.util.paths import Paths

from byoda.datatypes import IdType, EntityId
from byoda.datatypes import CsrSource

from .ca_secret import CaSecret

_LOGGER: Logger = getLogger(__name__)

Network = TypeVar('Network')


class AppsCaSecret(CaSecret):

    # CSRs that we are willing to sign
    _ACCEPTED_CSRS: dict[IdType, int] = {IdType.APP: 365, IdType.APP_DATA: 365}

    # There are no CAs allowed under the Apps CA
    _PATHLEN = 0

    __slots__: list[str] = ['network', 'service_id']

    def __init__(self,  service_id: int, network: Network) -> None:
        '''
        Class for the Apps CA secret. Either paths or network parameters must
        be provided. If paths parameter is not provided, the cert_file and
        private_key_file attributes of the instance must be set before the
        save() or load() methods are called

        :param service_id: the number of the service
        :param network: the BYODA network that the AppsCa is in
        :returns: ValueError if both 'paths' and 'network' parameters are
        specified
        :raises: (none)
        '''

        service_id = int(service_id)

        self.paths: Paths = copy(network.paths)
        self.paths.service_id = service_id

        super().__init__(
            cert_file=self.paths.get(
                Paths.SERVICE_APPS_CA_CERT_FILE, service_id=service_id
            ),
            key_file=self.paths.get(
                Paths.SERVICE_APPS_CA_KEY_FILE, service_id=service_id
            ),
            storage_driver=self.paths.storage_driver
        )

        self.network: str = str(network.name)
        self.service_id: int = service_id

        self.id_type: IdType = IdType.APPS_CA

        # X.509 constraints
        self.ca: bool = True
        self.max_path_length: int = self._PATHLEN

        self.accepted_csrs: dict[IdType, int] = AppsCaSecret._ACCEPTED_CSRS

    @override
    @staticmethod
    def create_commonname(service_id: int, network: str) -> str:
        '''
        Returns the common name for the service apps CA
        '''

        service_id = int(service_id)
        if not isinstance(network, str):
            raise TypeError(
                f'Network parameter must be a string, not a {type(network)}'
            )

        return f'apps-ca.{IdType.APPS_CA.value}{service_id}.{network}'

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

        common_name: str = AppsCaSecret.create_commonname(
            self.service_id, self.network
        )

        return await super().create_csr(common_name, renew=renew)

    def review_commonname(self, commonname: str) -> EntityId:
        '''
        Checks if the structure of common name matches with a common name of
        an Appsecret. If so, it sets the 'uuid' property of the
        instance to the UUID parsed from the commonname.

        The first two levels of a commmon name for an app should be:
            {app_id}.apps-{service_id}

        :param commonname: the commonname to check
        :returns: entity parsed from the commonname
        :raises: ValueError, PermissionError
        '''

        # Checks on commonname type and the network postfix
        entity_id: str = super().review_commonname(commonname)

        return entity_id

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
            commonname, network, AppsCaSecret._ACCEPTED_CSRS,
            service_id=int(service_id),
            uuid_identifier=True, check_service_id=True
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

    @override
    def review_subjectalternative_name(self, csr: CertificateSigningRequest
                                       ) -> str:
        '''
        Extracts the subject alternative name extension of the CSR
        '''

        super().review_subjectalternative_name(csr, max_dns_names=2)

        # We do additional tests as this cert should have multiple subject
        # alternative names (SAN)
        common_name = None
        for rdns in csr.subject.rdns:
            dn: str = rdns.rfc4514_string()
            if dn.startswith('CN='):
                common_name: str = dn[3:]
                break

        if not common_name:
            raise ValueError('CSR has no common name')

        extention: x509.Extension[x509.SubjectAlternativeName] = \
            csr.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            )

        dnsnames: list[str] = extention.value.get_values_for_type(x509.DNSName)

        if common_name not in dnsnames:
            raise ValueError('Common name of CSR is not in list of SANs')

        if len(dnsnames) < 2:
            raise ValueError('CSR must have at least 2 SANs')

        return common_name
