'''
Cert manipulation for data of an account

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from uuid import UUID
from copy import copy
from typing import ClassVar
from typing import TypeVar
from typing import override
from logging import Logger
from logging import getLogger

from cryptography.x509 import CertificateSigningRequest

from byoda.util.paths import Paths

from byoda.datatypes import IdType

from .cert_validator import CertProfile
from .cert_validator import ExpectedIdentity
from .data_secret import DataSecret

_LOGGER: Logger = getLogger(__name__)

Network = TypeVar('Network')


class AccountDataSecret(DataSecret):
    '''
    The account data secret is used to encrypt account data
    '''

    __slots__: list[str] = ['account_id', 'account', 'network']
    profile: ClassVar[CertProfile] = CertProfile.DATA_LEAF

    @override
    def expected_identity(self) -> ExpectedIdentity:
        return ExpectedIdentity(
            id_type=IdType.ACCOUNT_DATA,
            network=self._network_name(),
            entity_id=self.account_id,
        )

    @override
    def __init__(self, account: str = 'pod', account_id: UUID = None,
                 network: Network = None) -> None:
        '''
        Class for the account-data secret. This secret is used to encrypt
        account data and to sign documents

        :raises: (none)
        '''

        self.account_id: UUID = account_id
        if account_id and not isinstance(account_id, UUID):
            self.account_id = UUID(account_id)

        self.paths = copy(network.paths)
        self.account = str(account)
        self.paths.account = self.account
        self.paths.account_id = self.account_id

        super().__init__(
            cert_file=self.paths.get(Paths.ACCOUNT_DATA_CERT_FILE),
            key_file=self.paths.get(Paths.ACCOUNT_DATA_KEY_FILE),
            storage_driver=self.paths.storage_driver
        )
        self.account: str = self.paths.account
        self.network: Network = network
        self.id_type = IdType.ACCOUNT_DATA

    @override
    @staticmethod
    def create_commonname(account_id: UUID, network: str) -> str:
        '''
        Returns the FQDN to use in the common name for the secret
        '''

        if not isinstance(account_id, UUID):
            account_id = UUID(account_id)

        if not isinstance(network, str):
            raise TypeError(
                f'Network parameter must be a string, not a {type(network)}'
            )

        return f'{account_id}.{IdType.ACCOUNT_DATA.value}.{network}'

    @override
    async def create_csr(self, account_id: UUID = None, renew: bool = False
                         ) -> CertificateSigningRequest:
        '''
        Creates a private key and X.509 CSR

        :param account_id: identifier for the account to be used in the CSR
        :param renew: should any existing private key be used to
        renew an existing certificate
        :returns: csr
        :raises: ValueError if the Secret instance already has
                                a private key or cert
        '''

        if account_id:
            self.account_id = account_id

        if not self.network:
            raise ValueError('Network not defined')

        common_name: str = AccountDataSecret.create_commonname(
            self.account_id, self.network.name
        )

        return await super().create_csr(common_name, renew=renew)
