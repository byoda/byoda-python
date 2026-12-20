'''
Cert manipulation of network secrets: root CA

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
from copy import copy
from typing import ClassVar
from typing import override
from logging import Logger
from logging import getLogger

from cryptography.hazmat.primitives import hashes

from byoda import config

from byoda.util.paths import Paths

from byoda.datatypes import CsrSource
from byoda.datatypes import EntityId
from byoda.datatypes import IdType

from byoda.storage.filestorage import FileStorage
from byoda.storage.filestorage import FileMode

from .secret import CSR
from .ca_secret import CaSecret
from .cert_validator import CertProfile
from .cert_validator import CertValidator
from .cert_validator import ExpectedIdentity

_LOGGER: Logger = getLogger(__name__)

# SHA-384 fingerprints of the DER-encoded root CA certificate, lower-case
# hex. A value of 'UNSET' matches no fingerprint.
ROOT_CA_FINGERPRINTS: dict[str, str] = {
    'byoda.net': (
        'e80cad2721d5cdbd90b9f51455a5f543ef4b74ba62c14ddcaa2900acf0e895ba'
        'a0c7d269543919b8c0f0dbc71836d673'
    ),
}


class RootCaPinError(ValueError):
    pass


class NetworkRootCaSecret(CaSecret):
    __slots__: list[str] = ['network', 'new_root', 'created_here']
    profile: ClassVar[CertProfile] = CertProfile.ROOT_CA

    @override
    def expected_identity(self) -> ExpectedIdentity:
        return ExpectedIdentity(
            id_type=IdType.NETWORK_DATA,
            network=self._network_name(),
        )

    # CSRs that we are willing to sign and what we set for their expiration
    _ACCEPTED_CSRS: dict[IdType, int] = {
        IdType.ACCOUNTS_CA: 5 * 365,
        IdType.SERVICES_CA: 5 * 365,
        IdType.NETWORK_DATA: 5 * 365
    }

    # Lifetime of the self-signed root CA cert, in days
    LIFETIME_DAYS: int = 100 * 365

    # The longest path under root CA is:
    #   -> services_ca -> service_ca -> members_ca
    _PATHLEN = 3

    @override
    def __init__(self, paths: Paths = None, network: str = None,
                 new_root: bool = False) -> None:
        '''
        Class for the network root CA secret. Either paths or network
        parameters must be provided. If paths parameter is not provided,
        the cert_file and private_key_file attributes of the instance must
        be set before the save() or load() members are called
        :param paths: instance of Paths class defining the directory structure
        and file names of a BYODA network
        :param paths: object containing all the file paths for the network. If
        this parameter has a value then the 'network' parameter must be None
        :param network: name of the network. If this parameter has a value then
        the 'paths' parameter must be None
        :returns: ValueError if both 'paths' and 'network' parameters are
        specified
        :raises: (none)
        '''

        if paths and network:
            raise ValueError('Either paths or network parameters must be set')

        if paths:
            self.paths = copy(paths)
            self.network: str = paths.network
            super().__init__(
                cert_file=self.paths.get(Paths.NETWORK_ROOT_CA_CERT_FILE),
                key_file=self.paths.get(Paths.NETWORK_ROOT_CA_KEY_FILE),
                storage_driver=self.paths.storage_driver
            )
        else:
            super().__init__()
            self.network = network
            self.paths = None

        # X.509 constraints
        self.ca: bool = True
        self.max_path_length: int = self._PATHLEN

        self.is_root_cert = True
        self.accepted_csrs = NetworkRootCaSecret._ACCEPTED_CSRS

        self.new_root: bool = bool(new_root)
        self.created_here: bool = False

    @staticmethod
    def pinned_fingerprint(network: str) -> str:
        '''
        Returns the pinned or overridden SHA-384 fingerprint for a network

        :raises: RootCaPinError if the network has no pin or override, or
        if its pin is the 'UNSET' placeholder
        '''

        override: str | None = \
            config.root_ca_fingerprint_overrides.get(network)
        compiled: str | None = ROOT_CA_FINGERPRINTS.get(network)
        fingerprint: str | None = override or compiled
        # Overrides are for networks without a compiled-in pin; one can't
        # replace the trust anchor of a pinned network
        if compiled is not None and compiled.lower() != 'unset':
            if override is not None \
                    and override.lower() != compiled.lower():
                raise RootCaPinError(
                    f'Refusing a root CA fingerprint override for network '
                    f'{network}, which has a compiled-in pin'
                )
            fingerprint = compiled
        if fingerprint is None:
            raise RootCaPinError(
                f'No root CA fingerprint pin or override for '
                f'network {network}'
            )
        fingerprint = fingerprint.lower()
        if fingerprint == 'unset':
            raise RootCaPinError(
                f'Root CA fingerprint pin for network {network} is unset'
            )
        return fingerprint

    def check_pin(self) -> None:
        '''
        Checks that the certificate matches the pinned root CA fingerprint
        and passes the ROOT_CA validation profile

        :raises: RootCaPinError if the fingerprint does not match,
        CertValidationError if the certificate is not a valid hybrid root
        '''

        if not self.cert:
            raise RootCaPinError(
                f'No root CA certificate for network {self.network}'
            )

        # A root created by this process (create_network.py --new-root)
        # has no pin yet; it still has to pass the root CA profile
        if not (self.new_root and self.created_here):
            self._check_fingerprint()

        validator: CertValidator = CertValidator(self.cert)
        validator.validate(self.cert, [], CertProfile.ROOT_CA, None)
        self.validated = True

    def _check_fingerprint(self) -> None:
        expected: str = NetworkRootCaSecret.pinned_fingerprint(self.network)
        actual: str = self.cert.fingerprint(hashes.SHA384()).hex().lower()
        if actual != expected:
            raise RootCaPinError(
                f'Root CA certificate fingerprint {actual} does not match '
                f'pinned fingerprint {expected} for network {self.network}'
            )

    @override
    def from_string(self, cert: str, certchain: str = None) -> None:
        self.created_here = False
        super().from_string(cert, certchain)
        self.check_pin()

    @override
    @staticmethod
    def create_commonname(network: str) -> str:
        '''
        Returns the common name for the network root CA
        '''

        if not isinstance(network, str):
            raise TypeError(
                f'Network parameter must be a string, not a {type(network)}'
            )

        return f'root-ca.{network}'

    @override
    async def create(self, expire: int = LIFETIME_DAYS) -> None:
        '''
        Creates an EC P-256 private key and X.509 cert

        :param int expire: days after which the cert should expire
        :returns: (none)
        :raises: ValueError if the Secret instance already
                            has a private key or cert

        '''

        common_name: str = NetworkRootCaSecret.create_commonname(
            self.network
        )
        await super().create(
            common_name, expire=expire, ca=self.ca,
        )
        self.created_here = True
        if self.new_root:
            self.check_pin()

    @override
    async def create_csr(self, renew: bool = False) -> CSR:
        raise NotImplementedError

    @override
    def review_commonname(self, commonname: str) -> str:
        '''
        Checks if the structure of common name matches with a common name of
        an root CA Secret.

        :param commonname: the commonname to check
        :returns: the common name with the network domain stripped off
        :raises: ValueError if the commonname is not valid for this class
        '''

        # Checks on commonname type and the network postfix
        entity_id: str = super().review_commonname(
            commonname, uuid_identifier=False, check_service_id=False
        )

        return entity_id

    @override
    @staticmethod
    def review_commonname_by_parameters(commonname: str, network: str
                                        ) -> str:
        '''
        Review the commonname for the specified network. Allows CNs to be
        reviewed without instantiating a class instance.

        :param commonname: the CN to check
        :raises: ValueError if the commonname is not valid for certs signed
        by instances of this class        '''

        entity_id: EntityId = CaSecret.review_commonname_by_parameters(
            commonname, network, NetworkRootCaSecret._ACCEPTED_CSRS,
            uuid_identifier=False, check_service_id=False
        )

        return entity_id

    @override
    def review_csr(self, csr: CSR, source: CsrSource = CsrSource.WEBAPI
                   ) -> EntityId:
        '''
        Review a CSR. CSRs from NetworkAccountCA and NetworkServicesCA are
        permissable.

        :param csr: cryptography.X509.CertificateSigningRequest
        :param source: source of the CSR
        :returns: entity_id for the common name in the CSR
        :raises: ValueError if this object is not a CA because it only has
        access to the cert and not the private_key) or if the CommonName is
        not valid in the CSR for signature by this CA
        '''

        if not self.private_key_file:
            _LOGGER.exception('CSR received while we are not a CA')
            raise ValueError('CSR received while we are not a CA')

        if source == CsrSource.WEBAPI:
            raise ValueError(
                'This CA does not accept CSRs received via API call'
            )

        common_name: str = super().review_csr(csr)

        entity_id: str = self.review_commonname(common_name)

        return entity_id

    @override
    async def save(self, password: str = 'byoda', overwrite: bool = False,
                   storage_driver: FileStorage = None) -> None:
        '''
        Save a cert and private key to their respective files

        :param password: password to decrypt the private_key
        :param overwrite: should any existing files be overwritten
        :param storage_driver: the storage driver to use
        :returns: (none)
        :raises: PermissionError if the file for the cert and/or key
        already exist and overwrite == False
        '''

        self.check_pin()

        if not storage_driver:
            storage_driver = self.storage_driver

        if not overwrite and await storage_driver.exists(self.cert_file):
            raise PermissionError(
                f'Can not save cert because the certificate '
                f'already exists at {self.cert_file}'
            )
        if (not overwrite and self.private_key
                and await storage_driver.exists(self.private_key_file)):
            raise PermissionError(
                f'Can not save the private key because the key already '
                f'exists at {self.private_key_file}'
            )

        _LOGGER.debug('Saving cert to %s', self.cert_file)

        # Write the full key bundle before the certificate
        if self.private_key:
            await self.save_private_key(
                password=password, overwrite=overwrite,
                storage_driver=storage_driver
            )

        data: bytes = self.cert_as_pem()

        directory: str = os.path.dirname(self.cert_file)
        await storage_driver.create_directory(directory)

        await storage_driver.write(
            self.cert_file, data, file_mode=FileMode.BINARY
        )
