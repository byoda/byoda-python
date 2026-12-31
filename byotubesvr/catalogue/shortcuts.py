'''
Source-aware channel shortcuts for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import base64

from hashlib import sha256
from uuid import UUID

from redis.asyncio import Redis

from byoda.models.data_api_models import ChannelShortcutResponse

from .identity import ORIGIN_SCRAPE_EXCHANGE
from .row import SourceTable

SHORTCUT_KEY_PREFIX: str = 'channel_shortcuts:'


def shortcut_value_scrape(publisher_channel_id: str) -> str:
    '''
    Return the shortcut value for a scrape.exchange channel.
    '''

    return f's:{publisher_channel_id}'


def shortcut_value_pod(member_id: UUID, channel_id: UUID) -> str:
    '''
    Return the shortcut value for a pod channel.
    '''

    return f'p:{member_id}:{channel_id}'


def shortcut_for(value: str) -> str:
    '''
    Return the deterministic shortcut token for a shortcut value.
    '''

    digest: bytes = sha256(value.encode('utf-8')).digest()
    encoded: str = base64.urlsafe_b64encode(digest).decode('ascii')
    return encoded.rstrip('=')[:12]


def shortcut_key(shortcut: str) -> str:
    return f'{SHORTCUT_KEY_PREFIX}{shortcut}'


def parse_shortcut_value(value: str) -> ChannelShortcutResponse:
    '''
    Parse a stored shortcut value back into its channel selector.

    Unknown prefixes, malformed UUIDs and empty ids raise ValueError.
    '''

    if isinstance(value, bytes):
        value = value.decode('utf-8')

    if value.startswith('s:'):
        publisher_channel_id: str = value[2:]
        if not publisher_channel_id:
            raise ValueError('Shortcut has an empty publisher_channel_id')
        return ChannelShortcutResponse(
            source=SourceTable.SCRAPE,
            origin=ORIGIN_SCRAPE_EXCHANGE,
            publisher_channel_id=publisher_channel_id,
            channel_id=None,
        )

    if value.startswith('p:'):
        parts: list[str] = value.split(':')
        if len(parts) != 3 or not parts[1] or not parts[2]:
            raise ValueError(f'Malformed pod shortcut value: {value!r}')
        try:
            member_id: UUID = UUID(parts[1])
            channel_id: UUID = UUID(parts[2])
        except ValueError as exc:
            raise ValueError(
                f'Malformed pod shortcut value: {value!r}'
            ) from exc
        return ChannelShortcutResponse(
            source=SourceTable.POD,
            origin=member_id,
            publisher_channel_id=None,
            channel_id=channel_id,
        )

    raise ValueError(f'Unknown shortcut value prefix: {value!r}')


class ChannelShortcuts:
    '''
    Stores durable source-aware channel shortcuts in dragonfly-store.
    '''

    def __init__(self, store: Redis) -> None:
        self.store: Redis = store

    async def set(self, value: str) -> str:
        '''
        Store a shortcut value with no expiry and return its shortcut.
        '''

        shortcut: str = shortcut_for(value)
        await self.store.set(shortcut_key(shortcut), value)
        return shortcut

    async def get(self, shortcut: str) -> ChannelShortcutResponse:
        '''
        Return the channel selector for a shortcut.

        Raises FileNotFoundError for an unknown shortcut and ValueError
        for a malformed stored value.
        '''

        value: str | bytes | None = await self.store.get(
            shortcut_key(shortcut)
        )
        if value is None:
            raise FileNotFoundError(f'Unknown channel shortcut: {shortcut}')
        return parse_shortcut_value(value)
