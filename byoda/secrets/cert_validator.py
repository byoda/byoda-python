'''
Certificate validation profiles and validator

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from enum import Enum
from typing import Iterator
from dataclasses import dataclass
from uuid import UUID
from logging import Logger
from logging import getLogger
from datetime import UTC
from datetime import datetime

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.extensions import DuplicateExtension
from cryptography.x509.oid import ExtensionOID
from cryptography.x509.oid import NameOID
from cryptography.x509.oid import SignatureAlgorithmOID

from byoda.datatypes import IdType

from . import altsig

_LOGGER: Logger = getLogger(__name__)

MAX_INTERMEDIATES: int = 3

# Upper bound on the candidate paths tried for one certificate, so that a
# chain with many same-name candidates can't make validation expensive
MAX_CANDIDATE_PATHS: int = 8

_DER = serialization.Encoding.DER

_KNOWN_CRITICAL_OIDS: frozenset[str] = frozenset({
    ExtensionOID.BASIC_CONSTRAINTS.dotted_string,
    ExtensionOID.KEY_USAGE.dotted_string,
    ExtensionOID.EXTENDED_KEY_USAGE.dotted_string,
    ExtensionOID.SUBJECT_ALTERNATIVE_NAME.dotted_string,
})

_CA_ISSUER_TYPES_WITH_SERVICE_ID: frozenset[IdType] = frozenset({
    IdType.SERVICE_CA, IdType.MEMBERS_CA, IdType.APPS_CA,
})


class CertProfile(Enum):
    ROOT_CA = 'root-ca'
    INTERMEDIATE_CA = 'intermediate-ca'
    DATA_LEAF = 'data-leaf'
    TLS_LEAF = 'tls-leaf'


class CertValidationError(ValueError):
    pass


@dataclass(frozen=True)
class ExpectedIdentity:
    id_type: IdType
    network: str
    entity_id: UUID | int | None = None
    service_id: int | None = None


EXPECTED_ISSUER: dict[IdType, IdType | None] = {
    IdType.NETWORK_DATA: None,
    IdType.ACCOUNT_DATA: IdType.ACCOUNTS_CA,
    IdType.ACCOUNT: IdType.ACCOUNTS_CA,
    IdType.SERVICE_CA: IdType.SERVICES_CA,
    IdType.SERVICE_DATA: IdType.SERVICE_CA,
    IdType.SERVICE: IdType.SERVICE_CA,
    IdType.MEMBERS_CA: IdType.SERVICE_CA,
    IdType.APPS_CA: IdType.SERVICE_CA,
    IdType.MEMBER_DATA: IdType.MEMBERS_CA,
    IdType.MEMBER: IdType.MEMBERS_CA,
    IdType.APP_DATA: IdType.APPS_CA,
    IdType.APP: IdType.APPS_CA,
    IdType.ACCOUNTS_CA: None,
    IdType.SERVICES_CA: None,
}


def _require_entity_id(expected: ExpectedIdentity) -> UUID | int:
    if expected.entity_id is None:
        raise CertValidationError(
            f'Expected identity {expected.id_type} requires an entity ID'
        )
    return expected.entity_id


def _require_service_id(expected: ExpectedIdentity) -> int:
    if expected.service_id is None:
        raise CertValidationError(
            f'Expected identity {expected.id_type} requires a service ID'
        )
    return expected.service_id


def expected_common_name(expected: ExpectedIdentity) -> str:
    '''
    Builds the common name expected for an identity using the static
    create_commonname methods of the entity secret classes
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

    id_type: IdType = expected.id_type
    network: str = expected.network

    if id_type == IdType.NETWORK_DATA:
        return NetworkDataSecret.create_commonname(network)
    if id_type == IdType.ACCOUNT_DATA:
        entity_id: UUID | int = _require_entity_id(expected)
        return AccountDataSecret.create_commonname(entity_id, network)
    if id_type == IdType.ACCOUNT:
        entity_id = _require_entity_id(expected)
        return AccountSecret.create_commonname(entity_id, network)
    if id_type == IdType.SERVICE_DATA:
        service_id: int = _require_service_id(expected)
        return ServiceDataSecret.create_commonname(service_id, network)
    if id_type == IdType.SERVICE:
        service_id = _require_service_id(expected)
        return ServiceSecret.create_commonname(service_id, network)
    if id_type == IdType.SERVICE_CA:
        service_id = _require_service_id(expected)
        return ServiceCaSecret.create_commonname(service_id, network)
    if id_type == IdType.MEMBERS_CA:
        service_id = _require_service_id(expected)
        return MembersCaSecret.create_commonname(service_id, network)
    if id_type == IdType.APPS_CA:
        service_id = _require_service_id(expected)
        return AppsCaSecret.create_commonname(service_id, network)
    if id_type == IdType.ACCOUNTS_CA:
        return NetworkAccountsCaSecret.create_commonname(network)
    if id_type == IdType.SERVICES_CA:
        return NetworkServicesCaSecret.create_commonname(network)
    if id_type == IdType.MEMBER_DATA:
        entity_id = _require_entity_id(expected)
        service_id = _require_service_id(expected)
        return MemberDataSecret.create_commonname(
            entity_id, service_id, network
        )
    if id_type == IdType.MEMBER:
        entity_id = _require_entity_id(expected)
        service_id = _require_service_id(expected)
        return MemberSecret.create_commonname(entity_id, service_id, network)
    if id_type == IdType.APP_DATA:
        entity_id = _require_entity_id(expected)
        service_id = _require_service_id(expected)
        return AppDataSecret.create_commonname(
            entity_id, service_id, network
        )
    if id_type == IdType.APP:
        entity_id = _require_entity_id(expected)
        service_id = _require_service_id(expected)
        return AppSecret.create_commonname(entity_id, service_id, network)

    raise CertValidationError(
        f'No expected common name for identity type {id_type}'
    )


class CertValidator:
    '''
    Validates a certificate path from a leaf to a pinned root CA using the
    ECDSA and, for hybrid profiles, ML-DSA-65 alternative signatures
    '''

    def __init__(self, root: x509.Certificate) -> None:
        self.root: x509.Certificate = root
        # The path, leaf first and root last, of the last validation that
        # passed
        self.last_path: list[x509.Certificate] | None = None

    @staticmethod
    def _extensions(
        cert: x509.Certificate
    ) -> dict[str, x509.Extension[x509.ExtensionType]]:
        try:
            extensions = list(cert.extensions)
        except DuplicateExtension as exc:
            raise CertValidationError(
                f'Duplicate extension in certificate: {exc}'
            ) from exc

        result: dict[str, x509.Extension[x509.ExtensionType]] = {}
        for extension in extensions:
            oid: str = extension.oid.dotted_string
            if oid in result:
                raise CertValidationError(
                    f'Duplicate extension {oid} in certificate'
                )
            if extension.critical and oid not in _KNOWN_CRITICAL_OIDS:
                raise CertValidationError(
                    f'Unknown critical extension {oid} in certificate'
                )
            result[oid] = extension
        return result

    @staticmethod
    def _basic_constraints(
        extensions: dict[str, x509.Extension[x509.ExtensionType]],
        cert: x509.Certificate,
    ) -> x509.BasicConstraints:
        extension = extensions.get(
            ExtensionOID.BASIC_CONSTRAINTS.dotted_string
        )
        if extension is None or not isinstance(
            extension.value, x509.BasicConstraints
        ):
            raise CertValidationError(
                'Certificate has no basicConstraints extension: '
                f'{cert.subject.rfc4514_string()}'
            )
        return extension.value

    @staticmethod
    def _key_usage(
        extensions: dict[str, x509.Extension[x509.ExtensionType]],
        cert: x509.Certificate,
    ) -> x509.KeyUsage:
        extension = extensions.get(ExtensionOID.KEY_USAGE.dotted_string)
        if extension is None or not isinstance(
            extension.value, x509.KeyUsage
        ):
            raise CertValidationError(
                'Certificate has no keyUsage extension: '
                f'{cert.subject.rfc4514_string()}'
            )
        return extension.value

    @staticmethod
    def _extended_key_usage(
        extensions: dict[str, x509.Extension[x509.ExtensionType]],
    ) -> list[x509.ObjectIdentifier] | None:
        extension = extensions.get(
            ExtensionOID.EXTENDED_KEY_USAGE.dotted_string
        )
        if extension is None:
            return None
        if not isinstance(extension.value, x509.ExtendedKeyUsage):
            raise CertValidationError(
                'Invalid extendedKeyUsage extension in certificate'
            )
        return list(extension.value)

    @staticmethod
    def _subject_key_identifier(
        extensions: dict[str, x509.Extension[x509.ExtensionType]]
    ) -> bytes:
        extension = extensions.get(
            ExtensionOID.SUBJECT_KEY_IDENTIFIER.dotted_string
        )
        if extension is None or not isinstance(
            extension.value, x509.SubjectKeyIdentifier
        ):
            raise CertValidationError(
                'Certificate has no subjectKeyIdentifier extension'
            )
        return extension.value.digest

    @staticmethod
    def _authority_key_identifier(
        extensions: dict[str, x509.Extension[x509.ExtensionType]]
    ) -> bytes:
        extension = extensions.get(
            ExtensionOID.AUTHORITY_KEY_IDENTIFIER.dotted_string
        )
        if extension is None or not isinstance(
            extension.value, x509.AuthorityKeyIdentifier
        ):
            raise CertValidationError(
                'Certificate has no authorityKeyIdentifier extension'
            )
        key_identifier: bytes | None = extension.value.key_identifier
        if key_identifier is None:
            raise CertValidationError(
                'AuthorityKeyIdentifier has no key identifier'
            )
        return key_identifier

    @staticmethod
    def _common_name(cert: x509.Certificate) -> str:
        names: list[str] = [
            str(attribute.value)
            for attribute in cert.subject
            if attribute.oid == NameOID.COMMON_NAME
        ]
        if len(names) != 1:
            raise CertValidationError(
                'Certificate must have exactly one common name'
            )
        return names[0]

    @staticmethod
    def _check_validity(
        cert: x509.Certificate, now: datetime
    ) -> None:
        if cert.not_valid_before_utc > now:
            raise CertValidationError(
                f'Certificate not valid before {cert.not_valid_before_utc}'
            )
        if cert.not_valid_after_utc < now:
            raise CertValidationError(
                f'Certificate expired at {cert.not_valid_after_utc}'
            )

    @staticmethod
    def _verify_ecdsa_link(
        child: x509.Certificate, issuer: x509.Certificate
    ) -> None:
        if child.signature_algorithm_oid != \
                SignatureAlgorithmOID.ECDSA_WITH_SHA256:
            raise CertValidationError(
                f'Unsupported signature algorithm: '
                f'{child.signature_algorithm_oid._name}'
            )
        hash_algorithm = child.signature_hash_algorithm
        if hash_algorithm is None or hash_algorithm.name != 'sha256':
            raise CertValidationError(
                'Certificate signature hash must be SHA-256'
            )
        issuer_key = issuer.public_key()
        if not isinstance(issuer_key, ec.EllipticCurvePublicKey):
            raise CertValidationError(
                'Issuer public key is not an EC key'
            )
        if issuer_key.curve.name != 'secp256r1':
            raise CertValidationError(
                'Issuer public key is not on curve P-256'
            )
        try:
            issuer_key.verify(
                child.signature, child.tbs_certificate_bytes,
                ec.ECDSA(hashes.SHA256())
            )
        except (InvalidSignature, UnsupportedAlgorithm, ValueError,
                TypeError) as exc:
            raise CertValidationError(
                'Certificate ECDSA signature does not verify'
            ) from exc

    def _verify_link(
        self,
        child: x509.Certificate,
        issuer: x509.Certificate,
        child_is_hybrid: bool,
    ) -> None:
        if child.issuer != issuer.subject:
            raise CertValidationError(
                'Certificate issuer name does not match issuer subject'
            )
        child_extensions = self._extensions(child)
        issuer_extensions = self._extensions(issuer)
        child_aki: bytes = self._authority_key_identifier(child_extensions)
        issuer_ski: bytes = self._subject_key_identifier(issuer_extensions)
        if child_aki != issuer_ski:
            raise CertValidationError(
                'Certificate authority key identifier does not match '
                'issuer subject key identifier'
            )
        self._verify_ecdsa_link(child, issuer)
        if child_is_hybrid:
            try:
                issuer_alt_key = altsig.alt_public_key(issuer)
                altsig.verify_alt_signature(child, issuer_alt_key)
            except altsig.AltSignatureError as exc:
                raise CertValidationError(
                    f'Alternative signature check failed: {exc}'
                ) from exc

    def _is_root(self, cert: x509.Certificate) -> bool:
        return cert.public_bytes(_DER) == self.root.public_bytes(_DER)

    def _issuer_candidates(
        self,
        child: x509.Certificate,
        candidates: list[x509.Certificate],
        child_is_hybrid: bool,
        path_ders: set[bytes],
        verified: set[tuple[bytes, bytes, bool]],
        errors: list[CertValidationError],
    ) -> list[x509.Certificate]:
        '''
        Returns the candidates that issued the child: same name as the
        child's issuer, not yet on the path, and whose link (names, key
        identifiers, ECDSA and, for hybrid children, ML-DSA signatures)
        verifies. A candidate that is the pinned root is returned as
        self.root.
        '''

        root_der: bytes = self.root.public_bytes(_DER)
        child_der: bytes = child.public_bytes(_DER)
        issuers: list[x509.Certificate] = []
        for candidate in candidates:
            if candidate.subject != child.issuer:
                continue
            candidate_der: bytes = candidate.public_bytes(_DER)
            if candidate_der in path_ders:
                continue
            try:
                self._verify_link(child, candidate, child_is_hybrid)
            except CertValidationError as exc:
                errors.append(exc)
                continue
            verified.add((child_der, candidate_der, child_is_hybrid))
            issuers.append(self.root if candidate_der == root_der
                           else candidate)
        return issuers

    def _check_ca(
        self,
        cert: x509.Certificate,
        extensions: dict[str, x509.Extension[x509.ExtensionType]],
        cas_below: int,
    ) -> None:
        constraints = self._basic_constraints(extensions, cert)
        if not constraints.ca:
            raise CertValidationError(
                'CA certificate does not have basicConstraints CA true'
            )
        key_usage = self._key_usage(extensions, cert)
        if not key_usage.key_cert_sign:
            raise CertValidationError(
                'CA certificate does not have keyCertSign key usage'
            )
        path_length: int | None = constraints.path_length
        if path_length is not None and cas_below > path_length:
            raise CertValidationError(
                f'CA path length constraint {path_length} violated by '
                f'{cas_below} CAs below it'
            )

    def _check_data_leaf(
        self,
        cert: x509.Certificate,
        extensions: dict[str, x509.Extension[x509.ExtensionType]],
    ) -> None:
        from .data_secret import DataSecret

        constraints = self._basic_constraints(extensions, cert)
        if constraints.ca:
            raise CertValidationError(
                'Data leaf certificate must not be a CA'
            )
        key_usage = self._key_usage(extensions, cert)
        for field, expected_value in \
                DataSecret._KEY_USAGE_CONSTRAINTS.items():
            try:
                actual_value = getattr(key_usage, field)
            except ValueError:
                actual_value = None
            if actual_value != expected_value:
                raise CertValidationError(
                    f'Data leaf keyUsage {field} is {actual_value}, '
                    f'expected {expected_value}'
                )
        usages = self._extended_key_usage(extensions)
        if usages is None:
            raise CertValidationError(
                'Data leaf certificate has no extendedKeyUsage'
            )
        if (x509.ExtendedKeyUsageOID.SERVER_AUTH in usages
                or x509.ExtendedKeyUsageOID.CLIENT_AUTH in usages):
            raise CertValidationError(
                'Data leaf certificate must not have serverAuth or '
                'clientAuth extended key usage'
            )

    def _check_tls_leaf(
        self,
        cert: x509.Certificate,
        extensions: dict[str, x509.Extension[x509.ExtensionType]],
    ) -> None:
        constraints = self._basic_constraints(extensions, cert)
        if constraints.ca:
            raise CertValidationError(
                'TLS leaf certificate must not be a CA'
            )
        key_usage = self._key_usage(extensions, cert)
        if not key_usage.digital_signature:
            raise CertValidationError(
                'TLS leaf certificate must have digitalSignature key usage'
            )
        usages = self._extended_key_usage(extensions)
        if usages is None:
            raise CertValidationError(
                'TLS leaf certificate has no extendedKeyUsage'
            )
        if (x509.ExtendedKeyUsageOID.SERVER_AUTH not in usages
                and x509.ExtendedKeyUsageOID.CLIENT_AUTH not in usages):
            raise CertValidationError(
                'TLS leaf certificate must have serverAuth or clientAuth '
                'extended key usage'
            )

    def _check_expected_identity(
        self,
        cert: x509.Certificate,
        path: list[x509.Certificate],
        expected: ExpectedIdentity,
    ) -> None:
        common_name: str = self._common_name(cert)
        try:
            expected_name: str = expected_common_name(expected)
        except (ValueError, TypeError) as exc:
            raise CertValidationError(
                f'Invalid expected identity: {exc}'
            ) from exc
        if common_name != expected_name:
            raise CertValidationError(
                f'Certificate common name {common_name} does not match '
                f'expected {expected_name}'
            )

        if expected.id_type not in EXPECTED_ISSUER:
            raise CertValidationError(
                f'No expected issuer for identity type {expected.id_type}'
            )

        # Walk the whole path, not just the immediate issuer: every CA
        # must be of the type the issuer table names for the certificate
        # below it, for the same service, up to the pinned root. Otherwise
        # a service operator, who holds its service CA keys, could create a
        # CA under its own service CA that copies the name of another CA
        # and issue certificates of other services or of accounts.
        child_type: IdType = expected.id_type
        for index in range(1, len(path)):
            issuer_cert: x509.Certificate = path[index]
            issuer_type: IdType | None = EXPECTED_ISSUER.get(child_type)
            if issuer_type is None:
                self._check_root_issuer(issuer_cert, expected, index, path)
                return
            self._check_ca_issuer(issuer_cert, issuer_type, expected)
            child_type = issuer_type

        raise CertValidationError(
            'Certificate path ends before the pinned network root CA'
        )

    def _check_root_issuer(
        self,
        issuer_cert: x509.Certificate,
        expected: ExpectedIdentity,
        index: int,
        path: list[x509.Certificate],
    ) -> None:
        if issuer_cert.public_bytes(_DER) != self.root.public_bytes(_DER):
            raise CertValidationError(
                f'Issuer {self._common_name(issuer_cert)} at depth {index} '
                'is not the pinned network root CA'
            )
        if index != len(path) - 1:
            raise CertValidationError(
                'Certificate path continues past the pinned network root CA'
            )
        from .networkrootca_secret import NetworkRootCaSecret
        expected_issuer_name: str = \
            NetworkRootCaSecret.create_commonname(expected.network)
        issuer_common_name: str = self._common_name(issuer_cert)
        if issuer_common_name != expected_issuer_name:
            raise CertValidationError(
                f'Issuer {issuer_common_name} is not the network root CA '
                f'{expected_issuer_name}'
            )

    def _check_ca_issuer(
        self,
        issuer_cert: x509.Certificate,
        issuer_type: IdType,
        expected: ExpectedIdentity,
    ) -> None:
        issuer_common_name: str = self._common_name(issuer_cert)
        from .secret import Secret
        try:
            issuer_entity = Secret.review_commonname_by_parameters(
                issuer_common_name,
                expected.network,
                service_id=expected.service_id,
                uuid_identifier=False,
                check_service_id=False,
            )
        except (ValueError, PermissionError) as exc:
            raise CertValidationError(
                f'Invalid issuer common name {issuer_common_name}: {exc}'
            ) from exc
        if issuer_entity.id_type != issuer_type:
            raise CertValidationError(
                f'Issuer {issuer_common_name} has type '
                f'{issuer_entity.id_type}, expected {issuer_type}'
            )
        if issuer_type in _CA_ISSUER_TYPES_WITH_SERVICE_ID:
            if expected.service_id is None:
                raise CertValidationError(
                    'Expected identity has no service ID for service CA'
                )
            if issuer_entity.service_id != expected.service_id:
                raise CertValidationError(
                    f'Issuer {issuer_common_name} has service ID '
                    f'{issuer_entity.service_id}, expected '
                    f'{expected.service_id}'
                )

    def validate(
        self,
        cert: x509.Certificate,
        chain: list[x509.Certificate],
        profile: CertProfile,
        expected: ExpectedIdentity | None,
        now: datetime | None = None,
    ) -> datetime:
        '''
        Validates a certificate path and returns the earliest not_after
        on the path. Raises CertValidationError on any failed check.
        '''

        if now is None:
            now = datetime.now(tz=UTC)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        if profile == CertProfile.ROOT_CA:
            if not self._is_root(cert):
                raise CertValidationError(
                    'ROOT_CA profile requires the pinned root certificate'
                )
            path: list[x509.Certificate] = [self.root]
            self._verify_link(self.root, self.root, child_is_hybrid=True)
        else:
            if self._is_root(cert):
                raise CertValidationError(
                    f'Certificate is the pinned root CA, not {profile.value}'
                )
            if expected is None:
                raise CertValidationError(
                    f'Expected identity is required for profile '
                    f'{profile.value}'
                )
            # Links verified while building paths are not verified again
            verified: set[tuple[bytes, bytes, bool]] = set()
            errors: list[CertValidationError] = []
            self._verify_link(self.root, self.root, child_is_hybrid=True)
            # The error of the last complete path tried says more than
            # that of a link that did not verify
            path_errors: list[CertValidationError] = []
            for candidate_path in self._candidate_paths(
                cert, chain, profile, verified, errors
            ):
                try:
                    self._verify_path_links(
                        candidate_path, profile, verified
                    )
                    self._check_path(
                        candidate_path, profile, expected, now
                    )
                except CertValidationError as exc:
                    path_errors.append(exc)
                    if len(path_errors) >= MAX_CANDIDATE_PATHS:
                        break
                    continue
                self.last_path = candidate_path
                return self._earliest_not_after(candidate_path, profile)
            if path_errors:
                raise path_errors[-1]
            if errors:
                raise errors[-1]
            raise CertValidationError(
                'Certificate path does not end at the pinned root CA'
            )

        self._check_path(path, profile, expected, now)
        self.last_path = path
        return self._earliest_not_after(path, profile)

    def _check_path(
        self,
        path: list[x509.Certificate],
        profile: CertProfile,
        expected: ExpectedIdentity | None,
        now: datetime,
    ) -> None:
        intermediates: int = len(path) - 2
        if intermediates > MAX_INTERMEDIATES:
            raise CertValidationError(
                f'Path has {intermediates} intermediate CAs, maximum is '
                f'{MAX_INTERMEDIATES}'
            )

        extension_maps: list[
            dict[str, x509.Extension[x509.ExtensionType]]
        ] = []
        for path_cert in path:
            extensions = self._extensions(path_cert)
            self._check_validity(path_cert, now)
            extension_maps.append(extensions)

        is_ca_by_index: list[bool] = [
            True if index > 0 else profile in (
                CertProfile.ROOT_CA, CertProfile.INTERMEDIATE_CA
            )
            for index in range(len(path))
        ]
        for index, path_cert in enumerate(path):
            if not is_ca_by_index[index]:
                continue
            cas_below: int = sum(
                1 for below in is_ca_by_index[:index] if below
            )
            self._check_ca(
                path_cert, extension_maps[index], cas_below
            )

        if profile == CertProfile.DATA_LEAF:
            self._check_data_leaf(path[0], extension_maps[0])
        elif profile == CertProfile.TLS_LEAF:
            self._check_tls_leaf(path[0], extension_maps[0])

        if profile != CertProfile.ROOT_CA:
            assert expected is not None
            self._check_expected_identity(path[0], path, expected)

    def _earliest_not_after(
        self, path: list[x509.Certificate], profile: CertProfile
    ) -> datetime:
        not_after: list[datetime] = [
            path_cert.not_valid_after_utc for path_cert in path
        ]
        earliest: datetime = min(not_after)
        _LOGGER.debug(
            f'Validated certificate path with profile {profile.value}, '
            f'earliest not_after {earliest}'
        )
        return earliest

    def _candidate_paths(
        self,
        cert: x509.Certificate,
        chain: list[x509.Certificate],
        profile: CertProfile,
        verified: set[tuple[bytes, bytes, bool]],
        errors: list[CertValidationError],
    ) -> Iterator[list[x509.Certificate]]:
        '''
        Yields, depth first, the paths from the certificate to the pinned
        root whose every link verifies. The caller applies the remaining
        checks to each path and takes the first that passes, so a chain
        that also holds, for example, an expired copy of a renewed CA with
        the same key still validates through the current copy.
        '''

        root_der: bytes = self.root.public_bytes(_DER)
        candidates: list[x509.Certificate] = list(chain) + [self.root]

        def extend(
            path: list[x509.Certificate], path_ders: set[bytes]
        ) -> Iterator[list[x509.Certificate]]:
            current: x509.Certificate = path[-1]
            if current.public_bytes(_DER) == root_der:
                yield list(path)
                return
            # leaf + intermediates + root
            if len(path) > MAX_INTERMEDIATES + 1:
                errors.append(CertValidationError(
                    f'Path has more than {MAX_INTERMEDIATES} '
                    'intermediate CAs'
                ))
                return
            child_is_hybrid: bool = not (
                profile == CertProfile.TLS_LEAF and len(path) == 1
            )
            issuers: list[x509.Certificate] = self._issuer_candidates(
                current, candidates, child_is_hybrid, path_ders,
                verified, errors
            )
            if not issuers:
                errors.append(CertValidationError(
                    'No valid issuer found for certificate: '
                    f'{current.subject.rfc4514_string()}'
                ))
            for issuer in issuers:
                issuer_der: bytes = issuer.public_bytes(_DER)
                path.append(issuer)
                path_ders.add(issuer_der)
                yield from extend(path, path_ders)
                path.pop()
                path_ders.discard(issuer_der)

        yield from extend([cert], {cert.public_bytes(_DER)})

    def _verify_path_links(
        self,
        path: list[x509.Certificate],
        profile: CertProfile,
        verified: set[tuple[bytes, bytes, bool]],
    ) -> None:
        for index in range(len(path) - 1):
            child: x509.Certificate = path[index]
            issuer: x509.Certificate = path[index + 1]
            child_is_hybrid: bool = not (
                index == 0 and profile == CertProfile.TLS_LEAF
            )
            link: tuple[bytes, bytes, bool] = (
                child.public_bytes(_DER), issuer.public_bytes(_DER),
                child_is_hybrid,
            )
            if link not in verified:
                self._verify_link(child, issuer, child_is_hybrid)
