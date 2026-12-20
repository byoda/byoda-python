'''
Cert manipulation

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os

from copy import deepcopy
from typing import ClassVar
from typing import override
from logging import Logger
import logging

from logging import getLogger
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import hashes

from byoda.datatypes import EntityId
from byoda.datatypes import IdType
from byoda.datatypes import CsrSource

from byoda.exceptions import ByodaCaExpiredError

from byoda.storage.filestorage import FileStorage

from .secret import Secret
from .secret import CertChain
from . import altsig
from .cert_validator import CertProfile
from .cert_validator import ExpectedIdentity

_LOGGER: Logger = getLogger(__name__)

_CA_ENTITY_TYPES: frozenset[IdType] = frozenset({
    IdType.ACCOUNTS_CA, IdType.SERVICES_CA, IdType.SERVICE_CA,
    IdType.MEMBERS_CA, IdType.APPS_CA,
})
_DATA_ENTITY_TYPES: frozenset[IdType] = frozenset({
    IdType.ACCOUNT_DATA, IdType.MEMBER_DATA, IdType.NETWORK_DATA,
    IdType.SERVICE_DATA, IdType.APP_DATA,
})

_BYODA_DIR: str = '/.byoda/'
_ROOT_DIR: str = os.environ['HOME'] + _BYODA_DIR

CSR = x509.CertificateSigningRequest


class CaSecret(Secret):
    __slots__: list[str] = []

    HYBRID: ClassVar[bool] = True
    profile: ClassVar[CertProfile] = CertProfile.INTERMEDIATE_CA

    @override
    def expected_identity(self) -> ExpectedIdentity:
        service_id: int | None = getattr(self, 'service_id', None)
        return ExpectedIdentity(
            id_type=self.id_type,
            network=self._network_name(),
            service_id=service_id,
        )

    # How long before the expiration of a CA cert we want to renew it
    # and how long before the expiration renewal is needed
    RENEW_WANTED: timedelta = timedelta(days=365)
    RENEW_NEEDED: timedelta = timedelta(days=90)

    # CSRs that we are willing to sign and what we set for their expiration
    _ACCEPTED_CSRS: dict[IdType, int] = {}

    # Maximum length of path in CA hierarchy under us.
    _PATHLEN: int | None = 1

    # We only sign CSRs for EC keys on curve P-256
    VALID_SIGNATURE_ALGORITHMS: set[str] = {'ecdsa-with-SHA256'}
    VALID_CURVE: str = 'secp256r1'

    VALID_SIGNATURE_HASHES: set[str] = {'sha256'}

    IGNORED_X509_NAMES: set[str] = {'C', 'ST', 'L', 'O'}

    _KEY_USAGE_CONSTRAINTS: dict[str, bool] = {
                'digital_signature': True,
                'content_commitment': True,
                'key_encipherment': True,
                'data_encipherment': True,
                'key_agreement': True,
                'key_cert_sign': True,
                'crl_sign': True,
                'encipher_only': False,
                'decipher_only': False,
    }

    # Per CABforum Baseline Reqquirements (v1.3.4) 7.2.2g, CAs must include
    # all EKUs that CSRs it would want to sign include.
    # See https://serverfault.com/questions/785108/why-does-openvpn-give-the-error-unsupported-certificate-purpose-for-an-interm        # noqa: E501
    _EXTENDED_KEY_USAGE: list[x509.ObjectIdentifier] = [
        x509.ExtendedKeyUsageOID.OCSP_SIGNING,
        x509.ExtendedKeyUsageOID.CERTIFICATE_TRANSPARENCY,
        x509.ExtendedKeyUsageOID.SERVER_AUTH,
        x509.ExtendedKeyUsageOID.CLIENT_AUTH,
        x509.ExtendedKeyUsageOID.CODE_SIGNING,
        x509.ExtendedKeyUsageOID.EMAIL_PROTECTION,
        x509.ExtendedKeyUsageOID.TIME_STAMPING,
        # x509.ExtendedKeyUsageOID.SMARTCARD_LOGON,
        # x509.ExtendedKeyUsageOID.KERBEROS_PKINIT_KDC,
        # x509.ExtendedKeyUsageOID.IPSEC_IKE,
    ]

    '''
    Interface class for the various types of secrets BYODA uses

    Properties:
    - cert                 : instance of cryptography.x509
    - key                  : instance of
                             cryptography.hazmat.primitives.asymmetric.ec
                             EllipticCurvePrivateKey on curve SECP256R1
    - password             : string protecting the private key
    - shared_key           : unprotected shared secret used by Fernet
    - protected_shared_key : protected shared secret used by Fernet
    - fernet               : instance of cryptography.fernet.Fernet
    '''

    @override
    def __init__(self, cert_file: str = None, key_file: str = None,
                 storage_driver: FileStorage = None) -> None:
        '''
        Constructor

        :param cert_file: string with the path to the certificate file
        :param key_file: string with the path to the key file. If supplied
        :returns: (none)
        :raises: (none)
        '''

        super().__init__(cert_file, key_file, storage_driver)

        # X.509 constraints
        self.ca: bool = True
        self.max_path_length: int = self._PATHLEN
        self.key_usage_constraints: dict[str, bool] = \
            CaSecret._KEY_USAGE_CONSTRAINTS
        self.extended_key_usage: dict[str, x509.ObjectIdentifier] = \
            CaSecret._EXTENDED_KEY_USAGE

        # These are the different identity types of the
        # certificates for which this secret will sign
        # CSRs
        self.accepted_csrs: dict[IdType, int] = self._ACCEPTED_CSRS

    def review_csr_crypto(self, csr: CSR, profile: CertProfile) -> None:
        '''
        Checks the cryptography of the CSR: its signature must be valid,
        its key must be EC P-256 and it must be signed with ECDSA/SHA256.
        For hybrid profiles the alternative-key attributes and ML-DSA-65
        signature must be valid; for TLS leaf profiles they must be absent.

        :raises: ValueError
        '''

        if not csr.is_signature_valid:
            raise ValueError('CSR with invalid signature')

        public_key = csr.public_key()
        if (not isinstance(public_key, ec.EllipticCurvePublicKey)
                or public_key.curve.name != CaSecret.VALID_CURVE):
            raise ValueError('CSR public key must be EC P-256')

        sign_algo: str = csr.signature_algorithm_oid._name
        if sign_algo not in CaSecret.VALID_SIGNATURE_ALGORITHMS:
            raise ValueError(f'Invalid algorithm: {sign_algo}')

        if csr.signature_hash_algorithm:
            hash_algo: str = csr.signature_hash_algorithm.name
            if hash_algo not in CaSecret.VALID_SIGNATURE_HASHES:
                raise ValueError(f'Invalid algorithm: {hash_algo}')

        if profile in (CertProfile.ROOT_CA, CertProfile.INTERMEDIATE_CA,
                       CertProfile.DATA_LEAF):
            altsig.verify_csr_alt_signature(csr)
        elif profile == CertProfile.TLS_LEAF:
            if altsig.has_alt_extensions(csr):
                raise ValueError(
                    'TLS CSR must not carry alternative-key attributes'
                )
        else:
            raise ValueError(f'Unknown certificate profile: {profile}')

    @staticmethod
    def profile_for_id_type(id_type: IdType) -> CertProfile:
        '''
        Maps an entity type to the validation profile of its certificate
        '''

        if id_type in _CA_ENTITY_TYPES:
            return CertProfile.INTERMEDIATE_CA
        if id_type in _DATA_ENTITY_TYPES:
            return CertProfile.DATA_LEAF
        return CertProfile.TLS_LEAF

    def profile_for_csr(self, csr: CSR) -> CertProfile:
        '''
        Selects the certificate profile from the entity type of the CSR's
        common name, never from the extensions the CSR carries
        '''

        distinguished_name: str = ','.join(
            [rdns.rfc4514_string() for rdns in csr.subject.rdns]
        )
        common_name: str = self.review_distinguishedname(
            distinguished_name
        )
        entity_id: EntityId = self.review_commonname(common_name)
        return CaSecret.profile_for_id_type(entity_id.id_type)

    @staticmethod
    def _secret_class_for_id_type(id_type: IdType) -> type[Secret]:
        '''
        Returns the secret class for an entity type, so that its key usage
        and extended key usage constraints can be applied at issuance
        '''

        from .account_data_secret import AccountDataSecret
        from .account_secret import AccountSecret
        from .app_data_secret import AppDataSecret
        from .app_secret import AppSecret
        from .appsca_secret import AppsCaSecret
        from .member_data_secret import MemberDataSecret
        from .member_secret import MemberSecret
        from .membersca_secret import MembersCaSecret
        from .network_data_secret import NetworkDataSecret
        from .networkaccountsca_secret import NetworkAccountsCaSecret
        from .networkservicesca_secret import NetworkServicesCaSecret
        from .service_data_secret import ServiceDataSecret
        from .service_secret import ServiceSecret
        from .serviceca_secret import ServiceCaSecret

        mapping: dict[IdType, type[Secret]] = {
            IdType.ACCOUNT: AccountSecret,
            IdType.ACCOUNT_DATA: AccountDataSecret,
            IdType.MEMBER: MemberSecret,
            IdType.MEMBER_DATA: MemberDataSecret,
            IdType.NETWORK_DATA: NetworkDataSecret,
            IdType.SERVICE: ServiceSecret,
            IdType.SERVICE_DATA: ServiceDataSecret,
            IdType.APP: AppSecret,
            IdType.APP_DATA: AppDataSecret,
            IdType.ACCOUNTS_CA: NetworkAccountsCaSecret,
            IdType.SERVICES_CA: NetworkServicesCaSecret,
            IdType.SERVICE_CA: ServiceCaSecret,
            IdType.MEMBERS_CA: MembersCaSecret,
            IdType.APPS_CA: AppsCaSecret,
        }
        try:
            return mapping[id_type]
        except KeyError:
            raise ValueError(
                f'No secret class for entity type: {id_type}'
            )

    @override
    def review_csr(self, csr: CSR, source: CsrSource = None) -> str:
        '''
        Check whether the CSR meets our requirements

        :param csr: the certificate signing request to be reviewed
        :returns: commonname of the certificate
        :raises: ValueError, NotImplementedError, PermissionError
        '''

        if not self.private_key_file:
            raise ValueError('CSR received while we do not have a private key')

        _LOGGER.debug('Reviewing cert sign request')

        if not self.ca:
            raise ValueError('Only CAs review CSRs')

        if not csr.is_signature_valid:
            raise ValueError('CSR with invalid signature')

        # We start parsing the Subject of the CSR, which
        # consists of a list of 'Relative' Distinguished Names
        distinguished_name: str = ','.join(
            [rdns.rfc4514_string() for rdns in csr.subject.rdns]
        )

        common_name: str = self.review_distinguishedname(distinguished_name)

        self.review_csr_crypto(csr, self.profile_for_csr(csr))

        subject_name: str = self.review_subjectalternative_name(csr)

        if common_name != subject_name:
            raise ValueError(
                f'Common name {common_name} does not match '
                f'subject alternative name {subject_name}'
            )

        return common_name

    def review_subjectalternative_name(self, csr, max_dns_names: int = 1
                                       ) -> str:
        '''
        Extracts the subject alternative name extension of the CSR
        '''

        try:
            extention: x509.Extension = csr.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            )
        except x509.ExtensionNotFound:
            raise ValueError('CSR does not have SubjectAlternativeName')

        dnsnames: list[str] = extention.value.get_values_for_type(x509.DNSName)

        if not dnsnames:
            raise ValueError('CSR can not have no DNS names')

        if len(dnsnames) > max_dns_names:
            raise ValueError(
                f'Only {max_dns_names} DNSs name allow for '
                f'SubjectAlternativeName, found: {", ".join(dnsnames)}'
            )

        return dnsnames[0]

    def review_distinguishedname(self, name: str) -> str:
        '''
        Reviews the DN of a certificate, extracts the commonname (CN),
        which is the only field we are interrested in

        :param distinguishedname: the DN from the cert
        :returns: commonname
        :raises: ValueError if the commonname can not be found in the
        dstinguishedname
        '''

        commonname = None
        bits: list[str] = name.split(',')
        for dn in bits:
            key: str
            value: str
            key, value = dn.split('=')
            if not key or not value:
                raise ValueError(f'Invalid commonname: {name}')
            if key in CaSecret.IGNORED_X509_NAMES:
                continue
            if key == 'CN':
                commonname: str = value
                return commonname
            else:
                raise ValueError(f'Unknown distinguished name: {key}')

        raise ValueError(f'commonname not found in {name}')

    @override
    def review_commonname(self, commonname: str, uuid_identifier=True,
                          check_service_id=True) -> EntityId:
        '''
        Checks if the structure of common name matches of a byoda secret.
        Parses the entity type, the identifier and optionally the service_id
        from the common name

        :param commonname: the commonname to check
        :param uuid_identifier: whether to check if the identifier is a UUID
        :param check_service_id: should any service_id in the common name
        match the service_id attribute of the secret?
        :returns: commonname with the network domain stripped off, ie. for
        'uuid.accounts.byoda.net' it will return 'uuid.accounts'.
        :raises: ValueError if the commonname is not a string
        '''

        if not self.ca:
            raise NotImplementedError('Only CAs need to review CNs')

        if check_service_id and self.service_id is None:
            raise ValueError(
                'No service_id set, while we want to check the service_id '
                f'in the commonname: {commonname}'
            )

        entity_id: EntityId = CaSecret.review_commonname_by_parameters(
            commonname,
            self.network,
            self.accepted_csrs,
            service_id=self.service_id,
            uuid_identifier=uuid_identifier,
            check_service_id=check_service_id
        )

        return entity_id

    @override
    @staticmethod
    def review_commonname_by_parameters(
            commonname: str, network: str, accepted_csrs: dict[IdType, int],
            service_id: int = None, uuid_identifier: bool = True,
            check_service_id: bool = True) -> EntityId:
        '''
        Reviews a common name without requiring an instance of the CA class to
        be created
        '''

        if service_id:
            service_id = int(service_id)

        entity_id: EntityId = Secret.review_commonname_by_parameters(
            commonname, network, service_id=service_id,
            uuid_identifier=uuid_identifier, check_service_id=check_service_id
        )

        if entity_id.id_type not in accepted_csrs:
            accepted_csr_values: list[str] = [
                csr.value for csr in accepted_csrs
            ]
            raise PermissionError(
                f'CA accepts CSRs for {", ".join(accepted_csr_values)} but '
                f'does not sign CSRs for subdomain {entity_id.id_type.value}'
            )

        return entity_id

    def _cap_expiration(self, csr: CSR, expiration: datetime) -> datetime:
        '''
        A cert must not outlive the CA that signs it, so the requested
        expiration is capped at the expiration of our own cert

        :raises: ByodaCaExpiredError if our own cert has already expired
        '''

        issuer_expiry: datetime = self.cert.not_valid_after_utc
        if issuer_expiry <= datetime.now(tz=UTC):
            raise ByodaCaExpiredError(
                f'Issuing CA {self.common_name} expired at {issuer_expiry}',
                loglevel=logging.ERROR
            )

        if expiration > issuer_expiry:
            subject: str = csr.subject.rfc4514_string()
            _LOGGER.warning(
                f'Capping expiration of cert for {subject} from '
                f'{expiration} to {issuer_expiry}, the expiration of '
                f'issuing CA {self.common_name}'
            )
            expiration = issuer_expiry

        return expiration

    def sign_csr(self, csr: CSR, expire: int | timedelta | datetime = None
                 ) -> CertChain:
        '''
        Sign a csr with our private key

        :param - csr: X509.CertificateSigningRequest
        :param int expire: after how many days the cert should
        :returns: the signed cert and the certchain excluding the root CA
        :raises: ValueError, KeyError
        '''

        if not self.ca:
            raise ValueError('Only CAs sign CSRs')

        if not self.private_key:
            raise KeyError('Private key not loaded')

        entity_id: EntityId | str = self.review_csr(
            csr, source=CsrSource.LOCAL
        )
        profile: CertProfile = self.profile_for_csr(csr)
        self.review_csr_crypto(csr, profile)
        if not isinstance(entity_id, EntityId):
            entity_id = self.review_commonname(entity_id)

        if entity_id.id_type not in self.accepted_csrs:
            raise ValueError(
                f'We do not sign CSRs for entity type: {entity_id.id_type}'
            )

        if expire:
            if isinstance(expire, int):
                expiration: datetime = datetime.now(tz=UTC) + timedelta(
                    days=expire
                )
            elif isinstance(expire, datetime):
                expiration = expire
            elif isinstance(expire, timedelta):
                expiration: datetime = datetime.now(tz=UTC) + expire
            else:
                raise ValueError(
                    'expire must be an int, datetime or timedelta, not: '
                    f'{type(expire)}'
                )
        else:
            expiration_days: int = self.accepted_csrs[entity_id.id_type]
            expiration: datetime = \
                datetime.now(tz=UTC) + timedelta(days=expiration_days)

        expiration = self._cap_expiration(csr, expiration)

        is_ca: bool = profile in (
            CertProfile.ROOT_CA, CertProfile.INTERMEDIATE_CA
        )
        try:
            csr_constraints: x509.Extension[x509.BasicConstraints] = \
                csr.extensions.get_extension_for_class(
                    x509.BasicConstraints
                )
            if csr_constraints.value.ca != is_ca:
                raise ValueError(
                    'CSR BasicConstraints contradict the certificate '
                    f'profile {profile.value}'
                )
        except x509.ExtensionNotFound:
            pass

        if is_ca:
            path_length: int | None = (
                self.max_path_length - 1
                if self.max_path_length is not None else None
            )
        else:
            path_length = None

        secret_class: type[Secret] = self._secret_class_for_id_type(
            entity_id.id_type
        )
        key_usage: x509.KeyUsage = x509.KeyUsage(
            **secret_class._KEY_USAGE_CONSTRAINTS
        )
        extended_key_usage: list[x509.ObjectIdentifier] = list(
            secret_class._EXTENDED_KEY_USAGE
        )

        dnsname: str = self.review_subjectalternative_name(csr)

        _LOGGER.debug(f'Signing cert with cert {self.common_name}')

        subject_key_identifier: x509.SubjectKeyIdentifier = \
            x509.SubjectKeyIdentifier.from_public_key(
                csr.public_key()
            )
        try:
            issuer_ski: x509.SubjectKeyIdentifier = \
                self.cert.extensions.get_extension_for_class(
                    x509.SubjectKeyIdentifier
                ).value
            authority_key_identifier: x509.AuthorityKeyIdentifier = \
                x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                    issuer_ski
                )
        except x509.ExtensionNotFound:
            authority_key_identifier = \
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self.private_key.public_key()
                )

        cert_builder: x509.CertificateBuilder = x509.CertificateBuilder(
        ).subject_name(
            csr.subject
        ).issuer_name(
            self.cert.subject
        ).public_key(
            csr.public_key()
        ).serial_number(
            x509.random_serial_number()
        ).not_valid_before(
            datetime.now(tz=UTC)
        ).not_valid_after(
            expiration
        ).add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(dnsname)]
            ),
            critical=False
        ).add_extension(
            x509.BasicConstraints(
                ca=is_ca, path_length=path_length
            ), critical=True,
        ).add_extension(
            subject_key_identifier, critical=False
        ).add_extension(
            key_usage, critical=True
        )

        if extended_key_usage:
            cert_builder = cert_builder.add_extension(
                x509.ExtendedKeyUsage(extended_key_usage), critical=False
            )

        cert_builder = cert_builder.add_extension(
            authority_key_identifier, critical=False
        )

        if profile == CertProfile.TLS_LEAF:
            cert: x509.Certificate = cert_builder.sign(
                self.private_key, hashes.SHA256()
            )
        else:
            if self.mldsa_private_key is None:
                raise ValueError(
                    'Issuing CA has no ML-DSA private key for '
                    f'profile {profile.value}'
                )
            subject_mldsa_pub = altsig.verify_csr_alt_signature(csr)
            cert = altsig.sign_hybrid_certificate(
                cert_builder, subject_mldsa_pub, self.private_key,
                self.mldsa_private_key
            )

        cert_chain = []
        if not self.is_root_cert:
            cert_chain: list[x509.Certificate] = [deepcopy(self.cert)]

        if self.cert_chain:
            cert_chain.extend(deepcopy(self.cert_chain))

        return CertChain(cert, cert_chain)
