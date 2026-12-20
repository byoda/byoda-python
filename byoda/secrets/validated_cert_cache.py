'''
Bounded cache of validated certificates keyed by identity

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from .cert_validator import CertProfile
from .cert_validator import ExpectedIdentity

DEFAULT_MAX_ENTRIES: int = 10_000

_CacheKey = tuple[bytes, CertProfile, ExpectedIdentity]


@dataclass(slots=True)
class _CacheEntry:
    leaf: x509.Certificate
    intermediate_fingerprints: tuple[bytes, ...]
    not_after: datetime


def _fingerprint(cert: x509.Certificate) -> bytes:
    return cert.fingerprint(hashes.SHA256())


class ValidatedCertCache:
    '''
    Bounded least-recently-used cache of validated certificates. Entries
    are keyed by the certificate fingerprint, the validation profile and
    the expected identity. Intermediates are stored once and shared
    between entries.
    '''

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        if max_entries < 1:
            raise ValueError('max_entries must be at least 1')
        self.max_entries: int = max_entries
        self._entries: OrderedDict[_CacheKey, _CacheEntry] = OrderedDict()
        self._intermediates: dict[bytes, x509.Certificate] = {}
        self._references: dict[bytes, int] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()
        self._intermediates.clear()
        self._references.clear()

    @property
    def intermediate_count(self) -> int:
        return len(self._intermediates)

    def _release(self, entry: _CacheEntry) -> None:
        fingerprint: bytes
        for fingerprint in entry.intermediate_fingerprints:
            remaining: int = self._references[fingerprint] - 1
            if remaining > 0:
                self._references[fingerprint] = remaining
                continue
            del self._references[fingerprint]
            del self._intermediates[fingerprint]

    def _remove(self, key: _CacheKey) -> None:
        entry: _CacheEntry = self._entries.pop(key)
        self._release(entry)

    def get(
        self,
        fingerprint: bytes,
        profile: CertProfile,
        expected: ExpectedIdentity,
        now: datetime | None = None,
    ) -> tuple[x509.Certificate, list[x509.Certificate]] | None:
        '''
        Returns the cached leaf and its intermediates, or None on a miss.
        An expired entry is removed and treated as a miss.
        '''

        key: _CacheKey = (fingerprint, profile, expected)
        entry: _CacheEntry | None = self._entries.get(key)
        if entry is None:
            return None

        if now is None:
            now = datetime.now(tz=UTC)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        if entry.not_after <= now:
            self._remove(key)
            return None

        self._entries.move_to_end(key)
        chain: list[x509.Certificate] = [
            self._intermediates[intermediate_fingerprint]
            for intermediate_fingerprint in entry.intermediate_fingerprints
        ]
        return entry.leaf, chain

    def put(
        self,
        fingerprint: bytes,
        profile: CertProfile,
        expected: ExpectedIdentity,
        cert: x509.Certificate,
        chain: list[x509.Certificate],
        not_after: datetime,
    ) -> None:
        '''
        Adds or replaces a validated certificate and its intermediates.
        Evicts the least-recently-used entry when the cache is full.
        '''

        if fingerprint != _fingerprint(cert):
            raise ValueError(
                'Fingerprint does not match the certificate being cached'
            )

        key: _CacheKey = (fingerprint, profile, expected)
        if key in self._entries:
            self._remove(key)

        intermediate_fingerprints: list[bytes] = []
        intermediate: x509.Certificate
        for intermediate in chain:
            intermediate_fingerprint: bytes = _fingerprint(intermediate)
            intermediate_fingerprints.append(intermediate_fingerprint)
            count: int = self._references.get(intermediate_fingerprint, 0)
            if count == 0:
                self._intermediates[intermediate_fingerprint] = intermediate
            self._references[intermediate_fingerprint] = count + 1

        self._entries[key] = _CacheEntry(
            leaf=cert,
            intermediate_fingerprints=tuple(intermediate_fingerprints),
            not_after=not_after,
        )

        while len(self._entries) > self.max_entries:
            oldest_key: _CacheKey = next(iter(self._entries))
            self._remove(oldest_key)
