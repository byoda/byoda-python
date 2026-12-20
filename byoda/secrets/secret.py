'''
Cert manipulation

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import re
import tempfile
import subprocess

from uuid import UUID
from typing import ClassVar
from typing import TypeVar
from logging import Logger
from logging import getLogger
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from urllib.parse import urlparse
from urllib.parse import ParseResult

from httpx2 import AsyncClient as AsyncHttpClient
from httpx2 import RequestError
from httpx2 import TransportError
from httpx2 import TimeoutException
from httpx2 import Response as HttpResponse

from ssl import SSLCertVerificationError

from cryptography import x509
from cryptography import exceptions as crypto_exceptions
from cryptography.x509.oid import NameOID
from cryptography.x509 import Certificate
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.hashes import SHA256

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import \
    EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PublicKey
from cryptography.hazmat.primitives.asymmetric.mlkem import \
    MLKEM768PrivateKey

# For certchain validation
from byoda.storage.filestorage import FileStorage, FileMode

from byoda.datatypes import CloudType
from byoda.datatypes import IdType

from byoda.datatypes import EntityId

from byoda.util.paths import Paths

from . import altsig
from .cert_validator import CertProfile
from .cert_validator import CertValidationError
from .cert_validator import CertValidator
from .cert_validator import ExpectedIdentity
from .certchain import CertChain
from .key_bundle import KeyBundle
from .key_bundle import KeyBundleError

_LOGGER: Logger = getLogger(__name__)

CSR = x509.CertificateSigningRequest

CaSecret = TypeVar('CaSecret')
Server = TypeVar('Server')


class UnvalidatedSecretError(ValueError):
    pass


class Secret:
    '''
    Interface class for the various types of secrets BYODA uses

    Properties:
    - cert                 : instance of cryptography.x509
    - key                  : instance of
                             cryptography.hazmat.primitives.asymmetric.ElipticCurvePrivateKey
    - password             : string protecting the private key
    - shared_key           : unprotected shared secret used by Fernet
    - protected_shared_key : protected shared secret used by Fernet
    - fernet               : instance of cryptography.fernet.Fernet
    '''

    __slots__: list[str] = [
        'private_key', 'private_key_file', 'cert', 'cert_file', 'paths',
        'password', 'common_name', 'service_id', 'id_type', 'sans',
        'storage_driver', 'cert_chain', 'is_root_cert', 'ca',
        'max_path_length', 'accepted_csrs', 'key_usage_constraints',
        'extended_key_usage', 'mldsa_private_key', 'mlkem_private_key',
        'validated', 'fingerprint_memo'
    ]

    # Does this type of secret have an ML-DSA key in its certificate?
    HYBRID: ClassVar[bool] = False

    # Does this type of secret have an ML-KEM key for encryption?
    KEM: ClassVar[bool] = False

    # The validation profile for this type of secret
    profile: ClassVar[CertProfile]

    # How long before the expiration of the cert we want to renew it
    # and how long before the expiration renewal is needed
    RENEW_WANTED: timedelta = timedelta(days=180)
    RENEW_NEEDED: timedelta = timedelta(days=30)

    _KEY_USAGE_CONSTRAINTS: dict[str, bool] = {
                'digital_signature': True,
                'content_commitment': False,
                'key_encipherment': False,
                'data_encipherment': False,
                'key_agreement': False,
                'key_cert_sign': False,
                'crl_sign': False,
                'encipher_only': False,
                'decipher_only': False,
    }
    _EXTENDED_KEY_USAGE: list[x509.ObjectIdentifier] = [
        x509.ExtendedKeyUsageOID.SERVER_AUTH,
        x509.ExtendedKeyUsageOID.CLIENT_AUTH,
        # x509.ExtendedKeyUsageOID.CODE_SIGNING,
        # x509.ExtendedKeyUsageOID.EMAIL_PROTECTION,
        # x509.ExtendedKeyUsageOID.TIME_STAMPING,
        # x509.ExtendedKeyUsageOID.OCSP_SIGNING,
        # x509.ExtendedKeyUsageOID.SMARTCARD_LOGON,
        # x509.ExtendedKeyUsageOID.KERBEROS_PKINIT_KDC,
        # x509.ExtendedKeyUsageOID.IPSEC_IKE,
        # x509.ExtendedKeyUsageOID.CERTIFICATE_TRANSPARENCY,
    ]

    def __init__(self, cert_file: str = None, key_file: str = None,
                 storage_driver: FileStorage = None) -> None:
        '''
        Constructor

        :param cert_file: string with the path to the certificate file
        :param key_file: string with the path to the key file. If supplied
        :returns: (none)
        :raises: (none)
        '''

        self.private_key: EllipticCurvePrivateKey | RSAPrivateKey | None = None
        self.mldsa_private_key: MLDSA65PrivateKey | None = None
        self.mlkem_private_key: MLKEM768PrivateKey | None = None
        self.private_key_file: str = key_file

        self.cert: Certificate | None = None
        self.cert_file: str = cert_file

        # Only Secret.validate (Task 6) sets this to True
        self.validated: bool = False
        self.fingerprint_memo: tuple[object, bytes] | None = None

        # Some derived classes already set self.paths before
        # calling super().__init__() so we don't want to overwrite
        # that
        if not hasattr(self, 'paths'):
            self.paths: Paths | None = None

        # The password to use for saving the private key
        # to a file
        self.password: str | None = None

        self.common_name: str | None = None
        self.service_id: str | None = None
        self.id_type: IdType | None = None

        # Subject Alternative Name, usually same as common name
        # except for App Data certs
        self.sans: list[str] | None = None

        if storage_driver:
            self.storage_driver: FileStorage = storage_driver

        # Certchains never include the root cert!
        # Certs higher in the certchain hierarchy come after
        # certs signed by those certs.
        self.cert_chain: list[Certificate] = []

        # Is this a self-signed cert?
        self.is_root_cert: bool = False

        # X.509 constraints
        # is this a secret of a CA. For CAs, use the CaSecret class
        self.ca: bool = False
        self.max_path_length: int | None = None
        self.key_usage_constraints: dict[str, bool] = \
            Secret._KEY_USAGE_CONSTRAINTS
        self.extended_key_usage: list[x509.ObjectIdentifier] = \
            Secret._EXTENDED_KEY_USAGE
        self.accepted_csrs: dict[IdType, int] = {}

    def generate_private_key(self) -> EllipticCurvePrivateKey:
        '''
        Generates and returns an Elliptic Curve private key, and also
        generates the ML-DSA key when HYBRID and the ML-KEM key when KEM
        '''

        ec_key: EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1()
        )
        if self.HYBRID:
            self.mldsa_private_key = MLDSA65PrivateKey.generate()
        else:
            self.mldsa_private_key = None
        if self.KEM:
            self.mlkem_private_key = MLKEM768PrivateKey.generate()
        else:
            self.mlkem_private_key = None

        return ec_key

    def mldsa_public_key(self) -> MLDSA65PublicKey:
        '''
        Returns the ML-DSA public key from the private key if loaded,
        otherwise from the certificate's subjectAltPublicKeyInfo
        '''

        if self.mldsa_private_key is not None:
            return self.mldsa_private_key.public_key()
        if not self.cert:
            raise ValueError(
                'No ML-DSA private key or certificate available'
            )
        return altsig.alt_public_key(self.cert)

    def _secret_name(self) -> str:
        '''
        Name used in error messages about this secret's key file
        '''

        if self.common_name:
            return str(self.common_name)
        if self.private_key_file:
            return str(self.private_key_file)
        return type(self).__name__

    async def create(self, common_name: str, issuing_ca: CaSecret = None,
                     expire: int = None,
                     private_key: EllipticCurvePrivateKey = None,
                     ca: bool = False) -> None:
        '''
        Creates a private key and either a self-signed X.509 cert
        or a cert signed by the issuing_ca. The latter is a one-step
        process if you have access to the private key of the issuing CA

        :param common_name: common_name for the certificate
        :param issuing_ca: optional, CA to sign the cert with. If not provided,
        a self-signed cert will be created
        :param expire: days after which the cert should expire, only used
        for self-signed certs
        :param ca: create a secret for an CA
        :returns: (none)
        :raises: ValueError if the Secret instance already has a private key
        or set
        '''

        if self.private_key or self.cert:
            raise ValueError('Secret already has a key and cert')

        if not self.is_root_cert and not issuing_ca:
            raise ValueError('Only root certs should be self-signed')

        self.common_name = common_name
        self.ca = ca or self.ca

        _LOGGER.debug(
            f'Generating a private key with expiration {expire} and '
            f'commonname {common_name} with CA is {self.ca}'
        )

        if private_key:
            self.private_key = private_key
        else:
            # self.private_key = X25519PrivateKey.generate()
            # Cryptography python example shows use of
            self.private_key: EllipticCurvePrivateKey | RSAPrivateKey = \
                self.generate_private_key()

        if issuing_ca:
            csr: CSR = await self.create_csr(common_name, renew=True)
            self.from_signed_cert(issuing_ca.sign_csr(csr))
        else:
            self.create_selfsigned_cert(expire, ca)

    def create_selfsigned_cert(self,
                               expire: int | datetime | timedelta | None,
                               ca: bool = False,
                               pathlen: int | None = None) -> None:
        '''
        Create a self_signed certificate. There is no default lifetime:
        the caller decides, ie. NetworkRootCaSecret.LIFETIME_DAYS for
        the root CA of a network

        :param expire: number of days after which the cert should expire,
        either as int or timedelta or the date when the cert should expire
        as datetime

        :param bool: is the cert for a CA?
        :returns: (none)
        :raises: (none)
        '''

        subject: x509.Name
        issuer: x509.Name
        subject = issuer = self._generate_cert_name()

        if expire is None:
            raise ValueError('expire is required for self-signed certificates')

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

        self.is_root_cert = True
        subject_key_identifier: x509.SubjectKeyIdentifier = \
            x509.SubjectKeyIdentifier.from_public_key(
                self.private_key.public_key()
            )
        cert_builder: x509.CertificateBuilder = x509.CertificateBuilder(
        ).subject_name(
            subject
        ).issuer_name(
            issuer
        ).public_key(
            self.private_key.public_key()
        ).serial_number(
            x509.random_serial_number()
        ).not_valid_before(
            datetime.now(tz=UTC)
        ).not_valid_after(
            expiration
        ).add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(self.common_name)]
            ),
            critical=False
        ).add_extension(
            x509.BasicConstraints(
                ca=ca, path_length=pathlen
            ), critical=True,
        ).add_extension(
            subject_key_identifier, critical=False
        ).add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                subject_key_identifier
            ), critical=False
        ).add_extension(
            x509.KeyUsage(
                **self.key_usage_constraints
            ), critical=True
        )

        if self.extended_key_usage:
            _LOGGER.debug(
                f'Adding extended key usage: {self.extended_key_usage}'
            )
            cert_builder = cert_builder.add_extension(
                x509.ExtendedKeyUsage(self.extended_key_usage), critical=False
            )
        if self.HYBRID:
            if self.mldsa_private_key is None:
                raise ValueError(
                    'Cannot create a hybrid self-signed certificate '
                    'without an ML-DSA private key'
                )
            self.cert = altsig.sign_hybrid_certificate(
                cert_builder, self.mldsa_private_key.public_key(),
                self.private_key, self.mldsa_private_key
            )
        else:
            self.cert = cert_builder.sign(
                self.private_key, hashes.SHA256()
            )

    async def create_csr(self, common_name: str, sans: str | list[str] = [],
                         renew: bool = False) -> CSR:
        '''
        Creates an EC P-256 private key and a CSR. After calling this function,
        you can call Secret.get_csr_signature(issuing_ca) afterwards to
        generate the signed certificate

        :param common_name: common_name for the certificate
        :param sans:
        :param renew: should any existing private key be used to
        renew an existing certificate
        :returns: the Certificate Signature Request
        :raises: ValueError if the Secret instance already has a private key
                 or set
        '''

        if (self.private_key or self.cert) and not renew:
            raise ValueError('Secret already has a cert or private key')

        self.common_name = common_name
        self.sans = [common_name]
        if sans:
            if isinstance(sans, list):
                self.sans.extend(sans)
            elif isinstance(sans, str):
                self.sans.append(sans)
            else:
                raise ValueError('sans parameter must be a list or str')

        _LOGGER.debug(
            f'Generating a private key with commonname {self.common_name}'
        )

        if renew:
            if not self.private_key:
                await self.load(with_private_key=True)
        else:
            self.private_key: EllipticCurvePrivateKey = \
                self.generate_private_key()

        _LOGGER.debug(
            f'Generating a CSR for {self.common_name}. '
            f'Are we a CA?: {self.ca}, '
            f'path len: {self.max_path_length}'
        )

        san_names: list[str] = []
        for san in self.sans:
            san_names.append(x509.DNSName(san))

        csr_builder: x509.CertificateSigningRequestBuilder = \
            x509.CertificateSigningRequestBuilder().subject_name(
                self._generate_cert_name()
            ).add_extension(
                x509.SubjectAlternativeName(san_names),
                critical=True
            ).add_extension(
                x509.KeyUsage(**self.key_usage_constraints), critical=True
            )
        if self.extended_key_usage:
            csr_builder = csr_builder.add_extension(
                x509.ExtendedKeyUsage(self.extended_key_usage), critical=False
            )

        if self.ca and self.max_path_length is not None:
            csr_builder = csr_builder.add_extension(
                x509.BasicConstraints(
                    ca=True, path_length=self.max_path_length
                ),
                critical=True,
            )

        if self.HYBRID:
            if self.mldsa_private_key is None:
                raise ValueError(
                    'Cannot create a hybrid CSR without an ML-DSA '
                    'private key'
                )
            csr: x509.CertificateSigningRequest = altsig.sign_hybrid_csr(
                csr_builder, self.private_key, self.mldsa_private_key
            )
            return csr

        algo: SHA256 | None = hashes.SHA256()
        if isinstance(self.private_key, Ed25519PrivateKey):
            algo = None
        csr: x509.CertificateSigningRequest = csr_builder.sign(
            self.private_key, algorithm=algo
        )

        return csr

    def _generate_cert_name(self) -> x509.Name:
        '''
        Generate an X509.Name instance for a cert

        :param  : (none)
        :returns: (none)
        :raises: (none)
        '''

        return x509.Name(
            [
                x509.NameAttribute(NameOID.COUNTRY_NAME, u'SW'),
                x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, u'SW'),
                x509.NameAttribute(NameOID.LOCALITY_NAME, u'local'),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, u'memyselfandi'),
                x509.NameAttribute(NameOID.COMMON_NAME, str(self.common_name))
            ]
        )

    @staticmethod
    def extract_commonname(cert: x509.Certificate) -> str:
        '''
        Extracts the common name from a the subject of a certificate
        '''

        for attrib in cert.subject:
            if attrib.oid == NameOID.COMMON_NAME:
                commonname: str | bytes = attrib.value

        return commonname

    def csr_as_pem(self, csr) -> str:
        '''
        Returns the BASE64 encoded byte string for the CSR

        :returns: bytes with the PEM-encoded certificate
        :raises: (none)
        '''
        return csr.public_bytes(serialization.Encoding.PEM).decode('utf-8')

    async def get_csr_signature(self, csr: CSR, issuing_ca,
                                expire: int | None = None) -> None:
        '''
        Gets the cert signed and adds the signed cert to the secret

        :param csr: the certificate signature request
        :param Secret issuing_ca: Certificate to sign the CSR with
        :returns: (none)
        :raises: (none)
        '''

        _LOGGER.debug(
            f'Getting CSR with common name {self.common_name} signed'
        )
        self.from_signed_cert(issuing_ca.sign_csr(csr, expire=expire))
        await self.save(password=self.password)

    def from_signed_cert(self, cert_chain: CertChain) -> None:
        '''
        Adds the CA-signed cert and the certchain with the issuing CA
        to the certificate

        :param CertChain cert_chain: cert and its chain of issuing CAs
        :returns: (none)
        :raises: (none)
        '''

        self.cert = cert_chain.signed_cert
        self.cert_chain = cert_chain.cert_chain
        self.validated = False

    def _load_pinned_root(self) -> CaSecret:
        '''
        Loads the pinned root CA certificate for this secret's network

        :raises: CertValidationError if no network or root CA is available
        '''

        from byoda import config
        from .networkrootca_secret import NetworkRootCaSecret

        network = getattr(self, 'network', None)
        server = getattr(config, 'server', None)
        server_network = getattr(server, 'network', None)
        if network is None:
            network = server_network
        if network is None:
            raise CertValidationError(
                f'Secret {self._secret_name()} has no network to load the '
                f'pinned root CA'
            )

        if isinstance(network, str):
            network_name: str = network
        else:
            network_name = str(network.name)

        paths = getattr(self, 'paths', None)
        if paths is None and not isinstance(network, str):
            paths = getattr(network, 'paths', None)
        if paths is None and server_network is not None:
            paths = getattr(server_network, 'paths', None)

        if paths is not None and getattr(paths, 'network', None) == \
                network_name:
            root_ca: NetworkRootCaSecret = NetworkRootCaSecret(paths=paths)
            storage = root_ca.storage_driver
            dirpath: str
            filename: str
            dirpath, filename = storage.get_full_path(
                root_ca.cert_file, create_dir=False
            )
            filepath: str = os.path.join(dirpath, filename)
            try:
                with open(filepath) as file_desc:
                    root_ca.from_string(file_desc.read())
                return root_ca
            except FileNotFoundError:
                pass

        server_root = getattr(server_network, 'root_ca', None)
        if (server_root is not None
                and getattr(server_root, 'cert', None) is not None
                and getattr(server_root, 'network', None) == network_name):
            server_root.check_pin()
            return server_root

        raise CertValidationError(
            f'Could not load the pinned root CA for network {network_name}'
        )

    def _network_name(self) -> str:
        '''
        Returns the name of the network this secret was constructed for
        '''

        network = getattr(self, 'network', None)
        if isinstance(network, str):
            return network
        if network is not None:
            name: str | None = getattr(network, 'name', None)
            if name is not None:
                return str(name)
        raise CertValidationError(
            f'Secret {self._secret_name()} has no network'
        )

    def expected_identity(self) -> ExpectedIdentity:
        '''
        Returns the identity this secret was constructed for, never built
        from the certificate
        '''

        raise NotImplementedError

    def validate(self, profile: CertProfile,
                 expected: ExpectedIdentity | None,
                 root_ca: CaSecret | None = None) -> datetime:
        '''
        Validate that the cert and its certchain are anchored to the root cert
        using the given validation profile and expected identity. This does
        not check certificate revocation or OCSP.

        :param profile: the validation profile for the certificate
        :param expected: the expected identity of the certificate
        :param root_ca: the self-signed root CA to validate against. If None,
        the pinned root CA of the secret's network is loaded
        :returns: the earliest not_after on the validated path
        :raises: CertValidationError if the certchain is invalid
        '''

        from .networkrootca_secret import NetworkRootCaSecret

        self.validated = False
        if root_ca is None:
            root_ca = self._load_pinned_root()
        if not isinstance(root_ca, NetworkRootCaSecret) \
                or not root_ca.validated:
            raise CertValidationError(
                'The root CA must be a network root CA that passed the pin '
                'check'
            )
        not_after: datetime = self.validate_python_cryptography(
            profile, expected, root_ca
        )
        self.validated = True
        return not_after

    def validate_cached(
        self, expected: ExpectedIdentity | None = None
    ) -> None:
        '''
        Validates the certificate using the validated-certificate cache.
        On a cache hit the secret is marked validated without validating
        the certificate path again.
        '''

        from byoda import config

        expected_identity: ExpectedIdentity = \
            expected or self.expected_identity()
        fingerprint: bytes = self.fingerprint()
        cached: tuple[x509.Certificate, list[x509.Certificate]] | None = \
            config.validated_certs.get(
                fingerprint, self.profile, expected_identity
            )
        if cached is not None:
            self.validated = True
            return

        not_after: datetime = self.validate(
            self.profile, expected_identity
        )
        cert: x509.Certificate = self.cert
        config.validated_certs.put(
            fingerprint, self.profile, expected_identity, cert,
            list(self.cert_chain or []), not_after,
        )

    def validate_python_cryptography(
        self,
        profile: CertProfile,
        expected: ExpectedIdentity | None,
        root_ca: CaSecret,
    ) -> datetime:
        if not self.cert:
            raise CertValidationError(
                f'Secret {self._secret_name()} has no certificate'
            )
        validator: CertValidator = CertValidator(root_ca.cert)
        not_after: datetime = validator.validate(
            self.cert, list(self.cert_chain or []), profile, expected
        )
        # Keep only the intermediates of the validated path, so certificates
        # a peer added to the chain are neither used nor cached
        path: list[x509.Certificate] | None = getattr(
            validator, 'last_path', None
        )
        if path and profile != CertProfile.ROOT_CA:
            self.cert_chain = list(path[1:-1])
        return not_after

    def validate_with_openssl(self, root_ca: CaSecret) -> None:
        tmpdir: tempfile.TemporaryDirectory = tempfile.TemporaryDirectory()
        ca_file: str = tmpdir.name + '/ca.pem'
        with open(ca_file, 'w') as file_desc:
            file_desc.write(root_ca.cert_as_pem().decode('utf-8'))

        cert_file: str = tmpdir.name + '/cert.pem'
        with open(cert_file, 'w') as file_desc:
            file_desc.write(self.cert_as_pem().decode('utf-8'))

        cmd: list[str] = [
            'openssl', 'verify',
            '-CAfile', ca_file,
        ]

        if self.cert_chain:
            intermediate_file: str = tmpdir.name + '/intermediates.pem'
            cmd += ['-untrusted', intermediate_file]
            # TODO: add check whether intermediate CA is self-signed as
            # the openssl command will accept that
            with open(intermediate_file, 'a') as file_desc:
                for cert in self.cert_chain:
                    file_desc.write(
                        cert.public_bytes(
                            serialization.Encoding.PEM
                        ).decode('utf-8')
                    )

        cmd.append(cert_file)
        result: subprocess.CompletedProcess[bytes] = subprocess.run(cmd)

        if result.returncode != 0:
            raise ValueError(
                f'Certificate validation with command {" ".join(cmd)} '
                f'failed: {result.returncode} for cert {cert_file} and '
                f'root CA {ca_file}'
            )

        tmpdir.cleanup()

        _LOGGER.debug(
            'Successfully validated certchain using OpenSSL for '
            f'cert {cert_file} and root CA {ca_file}'
        )

    def review_expiration(self) -> None:
        '''
        Logs a warning if the cert must be renewed soon and an info
        message if the cert should be renewed. The time left is computed
        against the current time so this works for long-running servers

        :returns: (none)
        :raises: (none)
        '''

        # TODO: add logic to recreate the signed cert
        time_left: timedelta = \
            self.cert.not_valid_after_utc - datetime.now(tz=UTC)

        if time_left < self.RENEW_NEEDED:
            _LOGGER.warning(
                f'Certificate {self.cert_file} expires in '
                f'{time_left.days} days, renewal is needed'
            )
        elif time_left < self.RENEW_WANTED:
            _LOGGER.info(
                f'Certificate {self.cert_file} expires in '
                f'{time_left.days} days, renewal is wanted'
            )

    async def cert_file_exists(self) -> bool:
        '''
        Checks whether the file with the cert of the secret exists

        :returns: bool
        '''

        return await self.storage_driver.exists(self.cert_file)

    async def private_key_file_exists(self) -> bool:
        '''
        Checks whether the file with the cert of the secret exists

        :returns: bool
        '''

        return await self.storage_driver.exists(self.private_key_file)

    async def load(self, with_private_key: bool = True,
                   password: str = 'byoda',
                   storage_driver: FileStorage | None = None) -> None:
        '''
        Load a cert and private key from their respective files. The
        certificate file can include a cert chain. The cert chain should
        be in order from leaf cert to the highest cert in the chain.

        :param with_private_key: should private key be read for this cert
        :param password: password to decrypt the private_key
        :returns: (none)
        :raises: ValueError if a certificate or private key is already
                available in the secret FileNotFoundError if the certificate
                file or the file with the private key do not exist
        '''

        if not storage_driver:
            storage_driver = self.storage_driver

        # We allow (re-)loading an existing secret if we do not have
        # the private key and we need to read the private key.
        if self.private_key or (self.cert and not with_private_key):
            raise ValueError(
                'Secret already has certificate and/or private key'
            )

        if await storage_driver.exists(self.cert_file):
            cert_data: str = await storage_driver.read(self.cert_file)
            _LOGGER.debug(
                f'Loading cert from {self.cert_file}, '
                f'got {len(cert_data)} bytes'
            )
        else:
            filepath: str = "/".join(
                storage_driver.get_full_path(self.cert_file)
            )
            raise FileNotFoundError(f'cert file not found: {filepath}')

        self.from_string(cert_data)

        try:
            extension: x509.Extension[x509.BasicConstraints] = \
                self.cert.extensions.get_extension_for_class(
                    x509.BasicConstraints
                )
            self.ca = extension.value.ca
        except x509.ExtensionNotFound:
            self.ca = False

        if with_private_key:
            # Only croak about expiration of cert if we own the private key
            self.review_expiration()

        self.common_name = None
        for rdns in self.cert.subject.rdns:
            dn: str = rdns.rfc4514_string()
            if dn.startswith('CN='):
                self.common_name = dn[3:]
                break

        self.private_key = None
        self.mldsa_private_key = None
        self.mlkem_private_key = None
        if with_private_key:
            try:
                await self.load_private_key(password, storage_driver)
            except FileNotFoundError:
                _LOGGER.exception(
                    f'CA private key file not found: {self.private_key_file}'
                )
                raise

    async def load_private_key(self, password: str = 'byoda',
                               storage_driver: FileStorage | None = None
                               ) -> None:
        '''
        Load the private keys from the key file, requiring every key
        that this type of secret has and checking them against the
        certificate if it is loaded

        :param password: password to decrypt the private_key
        :returns: (none)
        :raises: FileNotFoundError if the file with the private key does not
        exist, KeyBundleError if a key is missing, extra or mismatched
        '''

        if not storage_driver:
            if not hasattr(self, 'storage_driver') or not self.storage_driver:
                raise ValueError('No storage driver set')
            storage_driver = self.storage_driver

        if not self.private_key_file:
            raise ValueError('No private key file set')

        if not await storage_driver.exists(self.private_key_file):
            raise FileNotFoundError(
                f'Private key file not found: {self.private_key_file}'
            )

        _LOGGER.debug(
            f'Reading private key from {self.private_key_file}'
        )
        data: bytes = await storage_driver.read(
            self.private_key_file, file_mode=FileMode.BINARY
        )

        bundle: KeyBundle = KeyBundle.from_pem(
            data, password, expect_mldsa=self.HYBRID,
            expect_mlkem=self.KEM, name=self._secret_name(),
        )
        self.private_key = bundle.ec
        self.mldsa_private_key = bundle.mldsa
        self.mlkem_private_key = bundle.mlkem

        if self.cert:
            self._check_keys_match_cert()

    @staticmethod
    def _public_key_der(key: object) -> bytes:
        return key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    def _check_keys_match_cert(self) -> None:
        '''
        Checks that the loaded EC and ML-DSA private keys match the
        certificate. This checks key consistency only and does not make
        the secret validated.
        '''

        name: str = self._secret_name()
        if self.private_key is not None:
            private_der: bytes = Secret._public_key_der(self.private_key)
            public_der: bytes = self.cert.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if private_der != public_der:
                raise KeyBundleError(
                    f'{name}: EC private key does not match the '
                    'certificate public key'
                )

        if self.HYBRID:
            if self.mldsa_private_key is None:
                raise KeyBundleError(
                    f'{name}: key file is missing the ML-DSA-65 private key'
                )
            try:
                cert_key: MLDSA65PublicKey = altsig.alt_public_key(self.cert)
            except altsig.AltSignatureError as exc:
                raise KeyBundleError(
                    f'{name}: certificate does not have a valid '
                    f'subjectAltPublicKeyInfo ML-DSA-65 key: {exc}'
                ) from exc
            private_der = Secret._public_key_der(self.mldsa_private_key)
            cert_der: bytes = cert_key.public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if private_der != cert_der:
                raise KeyBundleError(
                    f'{name}: ML-DSA private key does not match the '
                    'certificate subjectAltPublicKeyInfo'
                )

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

        if isinstance(cert, bytes):
            cert = cert.decode('utf-8')

        if certchain:
            if isinstance(certchain, bytes):
                certchain = certchain.decode('utf-8')
            cert = cert + certchain

        # The re.split results in one extra
        certs: list[str] = re.findall(
            r'^-+BEGIN\s+CERTIFICATE-+[^-]*-+END\s+CERTIFICATE-+$',
            cert, re.MULTILINE
        )

        if len(certs) == 0:
            raise ValueError(f'No cert found in {cert}')

        try:
            self.cert = x509.load_pem_x509_certificate(
                str.encode(certs[0])
            )
        except crypto_exceptions.InvalidSignature as exc:
            raise ValueError(f'Invalid signature in cert: {exc}')

        self.cert_chain = [
            x509.load_pem_x509_certificate(
                str.encode(cert_data)
            )
            for cert_data in certs[1:]
        ]
        self.validated = False

    @staticmethod
    def csr_from_string(csr: str) -> x509.CertificateSigningRequest:
        '''
        Converts a string to a X.509 CSR

        :param csr: the base64-encoded CSR
        :returns: an X509-encoded CSR
        :raises: (none)
        '''

        if isinstance(csr, str):
            csr = str.encode(csr)

        return x509.load_pem_x509_csr(csr)

    async def save(self, password: str = 'byoda', overwrite: bool = False,
                   storage_driver: FileStorage | None = None,
                   with_fingerprint: bool = True) -> None:
        '''
        Save a cert and private key (if we have it) to their respective files

        :param password: password to decrypt the private_key
        :param overwrite: should any existing files be overwritten
        :param storage_driver: the storage driver to use
        :param with_fingerprint: save an additional copy of the cert with its
        filename ending in '-<fingerprint>'
        :returns: (none)
        :raises: PermissionError if the file for the cert and/or key
        already exist and overwrite == False
        '''

        if not storage_driver:
            storage_driver = self.storage_driver

        fingerprint: str = self.fingerprint().hex()
        fingerprint_filename: str = f'{self.cert_file}-{fingerprint}'
        if (not overwrite and (await storage_driver.exists(self.cert_file)
                or (with_fingerprint and                       # noqa: E128
                    await storage_driver.exists(fingerprint_filename)))):
            raise PermissionError(
                f'Can not save cert because the certificate already '
                f'exists at {self.cert_file} or {fingerprint_filename}'
            )

        _LOGGER.debug(
            f'Saving cert to {self.cert_file} with fingerprint {fingerprint}'
        )

        # Write the key file before the certificate; a crash between the
        # two writes is detected by the key match check on load
        if self.private_key:
            await self.save_private_key(
                password=password, overwrite=overwrite,
                storage_driver=storage_driver
            )

        data: str = self.certchain_as_pem()

        await storage_driver.create_directory(self.cert_file)

        await storage_driver.write(
            self.cert_file, data, file_mode=FileMode.BINARY
        )

        if with_fingerprint:
            _LOGGER.debug(f'Saving cert to {fingerprint_filename}')
            await storage_driver.write(
                fingerprint_filename, data, file_mode=FileMode.BINARY
            )

    async def save_private_key(self, password: str = 'byoda',
                               overwrite: bool = False,
                               storage_driver: FileStorage = None) -> None:
        '''
        Save the private key bundle (if we have it) to its key file in a
        single write: a temporary file and rename on local storage, one
        object write on cloud storage

        :param password: password to decrypt the private_key
        :param overwrite: should any existing files be overwritten
        :param storage_driver: the storage driver to use
        :returns: (none)
        :raises: PermissionError if the file for the key already exists
        and overwrite == False
        '''
        if not storage_driver:
            storage_driver = self.storage_driver

        if (not overwrite and self.private_key
                and await storage_driver.exists(self.private_key_file)):
            raise PermissionError(
                f'Can not save the private key because the key already '
                f'exists at {self.private_key_file}'
            )

        if self.private_key:
            _LOGGER.debug(f'Saving private key to {self.private_key_file}')
            private_key_pem: bytes = self.private_key_as_bytes(password)
            if storage_driver.cloud_type == CloudType.LOCAL:
                dirpath: str
                filename: str
                dirpath, filename = storage_driver.get_full_path(
                    self.private_key_file
                )
                filepath: str = os.path.join(dirpath, filename)
                temp_desc: int
                temp_path: str
                temp_desc, temp_path = tempfile.mkstemp(
                    prefix=f'.{filename}.', dir=dirpath
                )
                try:
                    with os.fdopen(temp_desc, 'wb') as file_desc:
                        file_desc.write(private_key_pem)
                    # Only the owner may read the private key bundle
                    os.chmod(temp_path, 0o600)
                    os.replace(temp_path, filepath)
                except BaseException:
                    if os.path.exists(temp_path):
                        os.unlink(temp_path)
                    raise
            else:
                await storage_driver.write(
                    self.private_key_file, private_key_pem,
                    file_mode=FileMode.BINARY
                )

    def private_key_as_bytes(self, password: str = None,
                             classical_only: bool = False) -> bytes:
        '''
        Returns the private keys: with a password, the encrypted key
        bundle with all keys of the secret; with classical_only, the
        unencrypted EC key only (for the TLS key that Angie and the HTTP
        clients read)

        :raises: ValueError when a secret with ML-DSA or ML-KEM keys would
        be written without a password, which would silently drop them
        '''

        if classical_only:
            return self.private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption()
            )

        if not password and (self.mldsa_private_key is not None
                             or self.mlkem_private_key is not None):
            raise ValueError(
                f'A password is required to write the key bundle of '
                f'{self._secret_name()}: it has post-quantum keys'
            )

        if password:
            return KeyBundle(
                ec=self.private_key,
                mldsa=self.mldsa_private_key,
                mlkem=self.mlkem_private_key,
            ).to_pem(password)

        return self.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()
        )

    def private_key_as_pem(self, password: str = None,
                           classical_only: bool = False) -> str:
        '''
        Returns the private key in PEM format, see private_key_as_bytes
        '''

        private_key_bytes: bytes = self.private_key_as_bytes(
            password, classical_only=classical_only
        )
        return private_key_bytes.decode('utf-8')

    def certchain_as_pem(
        self, exclude_root: x509.Certificate | None = None
    ) -> str:
        '''
        :param exclude_root: optional root certificate to leave out of the
        returned chain
        :returns: the certchain as a str
        '''

        root_der: bytes | None = None
        if exclude_root is not None:
            root_der = exclude_root.public_bytes(serialization.Encoding.DER)
        certs: list[x509.Certificate] = []
        for cert in [self.cert] + self.cert_chain:
            if root_der is not None:
                cert_der: bytes = cert.public_bytes(
                    serialization.Encoding.DER
                )
                if cert_der == root_der:
                    continue
            certs.append(cert)

        data = bytes()
        for cert in certs:
            cert_info: str = (
                f'# Issuer {cert.issuer}\n'
                f'# Subject {cert.subject}\n'
                f'# Valid from {cert.not_valid_before_utc} to '
                f'{cert.not_valid_after_utc}\n'
            )
            data += str.encode(cert_info)
            data += cert.public_bytes(serialization.Encoding.PEM)

        return data.decode('utf-8')

    def cert_as_pem(self) -> bytes:
        '''
        Returns the BASE64 encoded byte string for the certificate

        :returns: bytes with the PEM-encoded certificate
        :raises: (none)
        '''
        return self.cert.public_bytes(serialization.Encoding.PEM)

    def fingerprint(self) -> bytes:
        '''
        Returns the SHA256 fingerprint of the certificate
        '''

        if not self.cert:
            raise ValueError('No certificate available')

        # The fingerprint is computed once per certificate: the cache lookup
        # and signature verification of a secret need it for the same cert
        memo: tuple[object, bytes] | None = getattr(
            self, 'fingerprint_memo', None
        )
        if memo is not None and memo[0] is self.cert:
            return memo[1]

        fingerprint: bytes = self.cert.fingerprint(hashes.SHA256())
        self.fingerprint_memo = (self.cert, fingerprint)
        return fingerprint

    def save_tmp_private_key(self, filepath: str) -> str:
        '''
        Create an unencrypted copy of the key to the /tmp directory
        so both the requests library and angie can read it

        :returns: filename to which the key was saved
        :raises: (none)
        '''

        # private key is used both by angie server and requests client

        _LOGGER.debug('Saving private key to %s', filepath)

        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        private_key_pem: str = self.private_key_as_pem(classical_only=True)
        # The key is not encrypted, so only the owner may read it
        file_desc: int = os.open(
            filepath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        with os.fdopen(file_desc, 'w') as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(private_key_pem)

        return filepath

    def get_tmp_private_key_filepath(self, filepath: str) -> str:
        '''
        Gets the location where on local storage the unprotected private
        key is stored
        '''

        return filepath

    def review_commonname(self, commonname: str, uuid_identifier=True,
                          check_service_id=True) -> str:
        '''
        Checks if the structure of common name matches that of a byoda secret.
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

        service_id: int | None = getattr(self, 'service_id', None)

        entity_id: EntityId = Secret.review_commonname_by_parameters(
            commonname,
            self.network,
            service_id=service_id,
            uuid_identifier=uuid_identifier,
            check_service_id=check_service_id
        )

        return entity_id

    @staticmethod
    def review_commonname_by_parameters(
            commonname: str, network: str,
            service_id: int = None, uuid_identifier: bool = True,
            check_service_id: bool = True) -> EntityId:
        '''
        Basic review for a common name

        :returns: the identifier parsed from the common_name
        :raises: ValueError
        '''

        _LOGGER.debug(f'Reviewing common name: {commonname}')

        if not isinstance(commonname, str):
            raise ValueError(
                f'Common name must be of type str, not {type(commonname)}'
            )

        if check_service_id and service_id is None:
            raise ValueError(
                'Can not check service_id as no service_id was provided'
            )

        hostname: str
        subdomain: str
        domain: str
        hostname, subdomain, domain = commonname.split('.', 2)
        if not (hostname and subdomain and domain):
            raise ValueError(f'Invalid common name: {commonname}')

        if not commonname.endswith('.' + network):
            raise PermissionError(
                f'Commonname {commonname} is not for network {network}'
            )

        commonname_prefix: str = commonname[:-(len(network) + 1)]

        bits: list[str] = commonname_prefix.split('.')
        identifier: str | UUID | None
        if len(bits) > 2:
            raise ValueError(f'Invalid number of domain levels: {commonname}')
        elif len(bits) == 2:
            identifier, subdomain = bits
        else:
            identifier = None
            subdomain = bits[0]

        if uuid_identifier:
            try:
                identifier = UUID(identifier)
            except ValueError:
                raise ValueError(
                    f'Common name {commonname} does not have a valid UUID '
                    'identifier'
                )

        # We have subdomains like 'account', 'member-123', 'network-data' and
        # 'service-ca-123'
        # We first want to check if the last segment is a number
        cn_service_id = None
        bits = subdomain.split('-')
        if len(bits) > 1:
            cn_service_id: str = bits[-1]
            try:
                cn_service_id = int(cn_service_id)
                subdomain = '-'.join(bits)[:-1]
            except ValueError:
                cn_service_id = None
                if check_service_id:
                    raise ValueError(
                        f'Invalid service id in subdomain {subdomain}'
                    )

        _LOGGER.debug('Common name for service id %s', cn_service_id)
        if (cn_service_id is not None
                and (cn_service_id < 0 or cn_service_id > (pow(2, 32) - 1))):
            raise ValueError(
                f'Service ID {cn_service_id} out of range in '
                f'{commonname}'
            )

        id_type = None
        for id_type_iter in IdType.by_value_lengths():
            if (subdomain.startswith(id_type_iter.value.rstrip('-'))):
                id_type: IdType = id_type_iter
                break

        _LOGGER.debug(f'Found IdType {id_type}')
        if not id_type:
            raise ValueError(
                f'Commonname {commonname} is not for a known certificate type'
            )

        if check_service_id and cn_service_id != service_id:
            raise PermissionError(
                f'Request for incorrect service {cn_service_id} in common '
                f'name {commonname}'
            )

        return EntityId(id_type, identifier, cn_service_id)

    @staticmethod
    async def download(url: str, root_ca_filepath: str | None = None,
                       network_name: str | None = None,
                       fingerprint: str | None = None) -> str | None:
        '''
        Downloads the secret from the given URL

        :param url:
        :param root_ca_filepath: path (starting with '/') to the root CA file
        :param network_name:
        :returns Secret : the downloaded data secret as a string
        :raises: (none)
        '''

        _LOGGER.debug(f'Downloading secret from {url}')

        try:
            parsed_url: ParseResult = urlparse(url)
            if (parsed_url.hostname.startswith('dir.')
                    or parsed_url.hostname.startswith('proxy.')
                    or (network_name
                        and network_name not in parsed_url.hostname)):
                root_ca_filepath = None

            async with AsyncHttpClient(verify=root_ca_filepath) as client:
                resp: HttpResponse = await client.get(url)
                if resp.status_code >= 400:
                    if fingerprint:
                        _LOGGER.debug(
                            f'Cert not found at {url}, '
                            f'trying {url}-{fingerprint}'
                        )
                        resp: HttpResponse = await client.get(
                            f'{url}-{fingerprint}'
                        )
                        if resp.status_code >= 400:
                            raise RuntimeError(
                                f'Failure to GET {url}: {resp.status_code}'
                            )
                        cert_data: str = resp.text
                        return cert_data
                    raise RuntimeError(
                        f'Failure to GET {url}: {resp.status_code}'
                    )

                cert_data: str = resp.text
                return cert_data
        except (RequestError, TransportError, TimeoutException,
                SSLCertVerificationError) as exc:
            _LOGGER.info(f'Failed to GET {url}: {exc}')
            raise RuntimeError(f'Could not GET {url}')
