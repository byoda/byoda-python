'''
Cert manipulation for data of an account

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from uuid import UUID
from copy import copy
from typing import ClassVar
from typing import Self
from typing import override
from typing import TypeVar
from logging import Logger
from logging import getLogger

from cryptography.x509 import CertificateSigningRequest

from byoda.util.paths import Paths

from byoda.datatypes import IdType

from byoda import config

from .cert_validator import CertProfile
from .cert_validator import ExpectedIdentity
from .data_secret import DataSecret
from .data_secret import Secret
_LOGGER: Logger = getLogger(__name__)

Network = TypeVar('Network')
Account = TypeVar('Account')


class MemberDataSecret(DataSecret):
    __slots__: list[str] = ['member_id', 'network', 'service_id']
    profile: ClassVar[CertProfile] = CertProfile.DATA_LEAF

    @override
    def expected_identity(self) -> ExpectedIdentity:
        return ExpectedIdentity(
            id_type=IdType.MEMBER_DATA,
            network=self._network_name(),
            entity_id=self.member_id,
            service_id=self.service_id,
        )

    @override
    def __init__(self, member_id: UUID, service_id: int,
                 account: Account | None = None):
        '''
        Class for the member-data secret. This secret is used to encrypt
        data of an member of a service.

        :param member_id: the UUID for the membership
        :param service_id: the service id
        :param account: the account of the member
        :raises: ValueError if both 'paths' and 'network' parameters are
        specified
        :raises: (none)
        '''

        if not isinstance(member_id, UUID):
            member_id = UUID(member_id)

        self.member_id: UUID = member_id

        service_id = int(service_id)

        account_id: UUID | None = None
        if account:
            account_id: UUID = account.account_id

        network: Network = config.server.network
        self.paths: Paths = copy(network.paths)
        self.paths.service_id = service_id

        # secret.review_commonname requires self.network to be string
        self.network: str = config.server.network.name

        super().__init__(
            cert_file=self.paths.get(
                Paths.MEMBER_DATA_CERT_FILE,
                service_id=service_id, member_id=self.member_id,
                account_id=account_id
            ),
            key_file=self.paths.get(
                Paths.MEMBER_DATA_KEY_FILE,
                service_id=service_id, member_id=self.member_id,
                account_id=account_id
            ),
            storage_driver=self.paths.storage_driver
        )

        self.service_id: int = service_id
        self.id_type: IdType = IdType.MEMBER_DATA

    @override
    async def create(self, expire: int | None = None) -> None:
        '''
        Creates a private key and X.509 cert

        :param int expire: days after which the cert should expire, only
        used for self-signed certs in tests
        :returns: (none)
        :raises: ValueError if the Secret instance already
                            has a private key or cert

        '''

        common_name: str = MemberDataSecret.create_commonname(
            self.member_id, self.service_id, self.network
        )
        await super().create(
            common_name, expire=expire, ca=self.ca
        )

    @override
    async def create_csr(self, renew: bool = False
                         ) -> CertificateSigningRequest:
        '''
        Creates a private key and X.509 CSR

        :param renew: should any existing private key be used to
        renew an existing certificate
        :returns: csr
        :raises: ValueError if the Secret instance already has
                                a private key or cert
        '''

        common_name: str = MemberDataSecret.create_commonname(
            self.member_id, self.service_id, self.network
        )

        return await super().create_csr(common_name, renew=renew)

    @override
    @staticmethod
    def create_commonname(member_id: UUID, service_id: int,
                          network: Network | str) -> str:
        '''
        Creates a common name for a member-data secret
        :param member_id: identifier for the member
        :param service_id: identifier for the service
        :param network: name of the network
        :returns: common name
        :raises: (none)
        '''

        if not isinstance(network, str):
            network = network.name

        service_id = int(service_id)

        return f'{member_id}.{IdType.MEMBER_DATA.value}{service_id}.{network}'

    @override
    @staticmethod
    async def download(member_id: UUID, service_id: int,
                       network: Network | str) -> Self:
        '''
        Downloads the member-data secret from the remote member

        :returns: MemberDataSecret
        '''

        if not isinstance(network, str):
            network = network.name

        service_id = int(service_id)
        member_data_secret = MemberDataSecret(member_id, service_id)
        # The identity the caller asked for, never the one in the cert
        expected: ExpectedIdentity = ExpectedIdentity(
            id_type=IdType.MEMBER_DATA,
            network=str(network),
            entity_id=member_data_secret.member_id,
            service_id=member_data_secret.service_id,
        )

        try:
            url: str = Paths.resolve(
                Paths.MEMBER_DATACERT_DOWNLOAD, network=network,
                service_id=service_id, member_id=member_id
            )
            cert_data: str | None = await DataSecret.download(
                member_data_secret, url, network_name=network,
                expected=expected
            )
            _LOGGER.debug(
                f'Downloaded member data secret of {len(cert_data or "")} '
                f'bytes from pod: {url}'
            )
        except RuntimeError:
            # Pod may be down or disconnected, let's try the service server
            url = Paths.resolve(
                Paths.SERVICE_MEMBER_DATACERT_DOWNLOAD, network=network,
                service_id=service_id, member_id=member_id
            )
            cert_data = await DataSecret.download(
                member_data_secret, url, expected=expected
            )
            _LOGGER.debug(
                'Falling back to downloading member data secret of '
                f'{len(cert_data or "")} bytes from service server {url}'
            )

        _LOGGER.debug(
            f'Downloaded member data secret for member {member_id} of '
            f'service {service_id} in network {network}'
        )

        if not cert_data:
            raise RuntimeError(
                f'No member data certificate received for member '
                f'{member_id} of service {service_id}'
            )

        # DataSecret.download has parsed and validated the certificate
        return member_data_secret

    def from_string(self, cert: str, certchain: str = None) -> None:
        '''
        Loads an X.509 cert and certchain from a string. If the cert has an
        certchain then the certchain can either be included at the end
        of the string of the cert or can be provided as a separate parameter

        :param cert: the base64-encoded cert
        :param certchain: the base64-encoded certchain
        :returns: (none)
        :raises: (none)
        '''

        super().from_string(cert, certchain)

        self.common_name = Secret.extract_commonname(self.cert)
