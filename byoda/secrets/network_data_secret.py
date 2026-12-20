'''
Cert manipulation for data of an account

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from copy import copy
from typing import ClassVar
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


class NetworkDataSecret(DataSecret):
    __slots__: list[str] = ['network']
    profile: ClassVar[CertProfile] = CertProfile.DATA_LEAF

    @override
    def expected_identity(self) -> ExpectedIdentity:
        return ExpectedIdentity(
            id_type=IdType.NETWORK_DATA,
            network=self._network_name(),
        )

    @override
    def __init__(self, paths: Paths) -> None:
        '''
        Class for the Network Data secret. This secret is used to sign
        documentslike the list of services in the network
        :param paths: instance of Paths class defining the directory structure
        and file names of a BYODA network
        :raises: ValueError if both 'paths' and 'network' parameters are
        specifiedq
        '''

        self.network: str = paths.network
        self.paths = copy(paths)
        super().__init__(
            cert_file=self.paths.get(Paths.NETWORK_DATA_CERT_FILE),
            key_file=self.paths.get(Paths.NETWORK_DATA_KEY_FILE),
            storage_driver=self.paths.storage_driver
        )

        self.id_type: IdType = IdType.NETWORK_DATA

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

        common_name: str = NetworkDataSecret.create_commonname(self.network)
        await super().create(
            common_name, expire=expire, ca=self.ca
        )

    @override
    async def create_csr(self, network: str = None, renew: bool = False
                         ) -> CertificateSigningRequest:
        '''
        Creates a private key and X.509 CSR

        :param network: the name of the network
        :param renew: should any existing private key be used to
        renew an existing certificate
        :returns: csr
        :raises: ValueError if the Secret instance already has
                                a private key or cert
        '''

        if not network:
            network = self.network

        common_name: str = NetworkDataSecret.create_commonname(network)

        return await super().create_csr(common_name, renew=renew)

    @staticmethod
    def create_commonname(network: str) -> str:
        '''
        Returns the FQDN to use in the common name for the network data secret.
        '''

        if not isinstance(network, str):
            raise TypeError(
                f'Network parameter must be a string, not a {type(network)}'
            )

        return f'network.{IdType.NETWORK_DATA.value}.{network}'
