'''
Catalogue identity helpers for the BYO.Tube service

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from hashlib import blake2b
from uuid import UUID
from uuid import uuid5

from byoda.datatypes import IdType

NS_BYOTUBE_VIDEO: UUID = UUID('a0124d85-72fa-4227-9d18-4f7bc906e6ea')
NS_BYOTUBE_CHANNEL: UUID = UUID('375eb403-8cec-48c1-9b53-d9f6c02ad77b')
ORIGIN_SCRAPE_EXCHANGE: UUID = UUID('ed2279da-4ee7-4b00-9029-753dadf8a7f9')


def edge_origin(origin: UUID) -> dict[str, object]:
    '''
    Gets the values for the origin and host of an EdgeResponse. Content from
    scrape.exchange uses ORIGIN_SCRAPE_EXCHANGE as if it was a member.
    '''

    return {
        'origin_id': str(origin), 'origin_id_type': IdType.MEMBER,
        'host_member_id': origin,
    }

_BASE64URL: str = (
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
)
_BASE64URL_VALUES: dict[str, int] = {
    char: index for index, char in enumerate(_BASE64URL)
}
_VIDEO_ID_LENGTH: int = 11


class InvalidVideoId(ValueError):
    pass


def decode_video_id(video_id: str) -> int:
    '''
    Decode an 11-character YouTube video id to a 64-bit unsigned integer.

    The last character carries only 4 bits, so it must be one of the 16
    canonical base64url characters whose 6-bit value is a multiple of 4.
    '''

    if not isinstance(video_id, str) or len(video_id) != _VIDEO_ID_LENGTH:
        raise InvalidVideoId(f'Invalid video id length: {video_id!r}')

    value: int = 0
    for char in video_id:
        digit: int | None = _BASE64URL_VALUES.get(char)
        if digit is None:
            raise InvalidVideoId(f'Invalid video id character: {char!r}')
        value = (value << 6) | digit

    if value & 0x3:
        raise InvalidVideoId(f'Non-canonical video id: {video_id!r}')

    video_value: int = value >> 2
    if not video_value:
        raise InvalidVideoId('Video id decodes to zero')

    return video_value


def encode_video_id(doc_id: int) -> str:
    '''
    Encode a 64-bit unsigned integer to an 11-character YouTube video id.
    '''

    if doc_id < 0 or doc_id >= 2**64:
        raise ValueError(f'Document id out of range: {doc_id}')

    value: int = doc_id << 2
    return ''.join(
        _BASE64URL[(value >> shift) & 0x3F]
        for shift in range(60, -1, -6)
    )


def video_asset_id(video_id: str) -> UUID:
    return uuid5(NS_BYOTUBE_VIDEO, f'youtube:{video_id}')


def channel_uuid(youtube_channel_id: str) -> UUID:
    return uuid5(NS_BYOTUBE_CHANNEL, f'youtube-channel:{youtube_channel_id}')


def pod_doc_id(member_id: UUID, asset_id: UUID, probe: int = 0) -> int:
    digest: bytes = blake2b(
        f'{member_id}:{asset_id}'.encode(), digest_size=8
    ).digest()
    value: int = (
        int.from_bytes(digest, 'big') + probe
    ) % 2**64
    return value or 1


def scrape_source_key(video_id: str) -> str:
    return f'youtube:{video_id}'


def pod_source_key(member_id: UUID, asset_id: UUID) -> str:
    return f'pod:{member_id}:{asset_id}'


def to_unsigned(doc_id: int) -> int:
    '''
    Map a signed document id returned by SQL back to its unsigned form.
    '''

    return doc_id + 2**64 if doc_id < 0 else doc_id


def to_signed(doc_id: int) -> int:
    '''
    Map an unsigned document id to the signed form Manticore SQL returns.
    '''

    return doc_id - 2**64 if doc_id >= 2**63 else doc_id
