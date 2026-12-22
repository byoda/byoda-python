'''
Map scrape.exchange payloads and Parquet records to index rows and models

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import json

from datetime import datetime
from datetime import timezone
from enum import Enum
from enum import StrEnum
from typing import Any
from urllib.parse import unquote

from byoda.data_import.scrape_exchange_youtube import (
    ScrapeExchangeValidationError,
)
from byoda.data_import.scrape_exchange_youtube import VIDEO_ENTITY
from byoda.data_import.scrape_exchange_youtube import channel_from_payload
from byoda.data_import.scrape_exchange_youtube import validate_payload
from byoda.data_import.scrape_exchange_youtube import video_from_payload
from byoda.data_import.scrape_exchange_youtube import _parse_datetime
from byoda.data_import.youtube_channel import YouTubeChannel
from byoda.data_import.youtube_video import YouTubeVideo

from byoda.models.data_api_models import Asset
from byoda.models.data_api_models import Channel

from .categories import CategoryDictionary
from .identity import InvalidVideoId
from .identity import ORIGIN_SCRAPE_EXCHANGE
from .identity import channel_uuid
from .identity import decode_video_id
from .identity import scrape_source_key
from .identity import video_asset_id
from .row import IndexRow
from .row import SourceTable


class RejectCause(StrEnum):
    MISSING_FIELD = 'missing_field'
    INVALID_VIDEO_ID = 'invalid_video_id'
    SCHEMA = 'schema'


class RejectedPayload(ValueError):
    def __init__(self, message: str, cause: RejectCause) -> None:
        super().__init__(message)
        self.cause: RejectCause = cause


def _is_blank(value: object) -> bool:
    return value is None or (
        isinstance(value, str) and not value.strip()
    )


def _parse_timestamp_ms(value: object) -> int | None:
    '''
    Parse an ISO timestamp string or an epoch number to milliseconds.
    '''

    if _is_blank(value):
        return None

    if isinstance(value, datetime):
        parsed: datetime = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)

    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        return _epoch_to_ms(float(value))

    if isinstance(value, str):
        text: str = value.strip()
        parsed = _parse_datetime(text)
        if parsed is not None:
            return int(parsed.timestamp() * 1000)
        try:
            return _epoch_to_ms(float(text))
        except ValueError:
            return None

    try:
        return _epoch_to_ms(float(value))
    except (TypeError, ValueError):
        return None


def _epoch_to_ms(value: float) -> int:
    # Milliseconds since 1973-03-03 are at least 1e11; epoch seconds are
    # about 1.7e9 for the current century
    if abs(value) >= 1e11:
        return int(value)
    return int(value * 1000)


def _timestamp_to_datetime(value: object) -> datetime | None:
    timestamp_ms: int | None = _parse_timestamp_ms(value)
    if timestamp_ms is None:
        return None
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)


def _normalize_payload_timestamps(
    payload: dict[str, object],
) -> dict[str, object]:
    normalized: dict[str, object] = dict(payload)
    for field in (
        'created_timestamp', 'uploaded_timestamp', 'published_timestamp'
    ):
        value: object = payload.get(field)
        if value is None or isinstance(value, str):
            continue
        parsed: datetime | None = _timestamp_to_datetime(value)
        if parsed is not None:
            normalized[field] = parsed.isoformat()
    return normalized


def _as_str(value: object) -> str:
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return str(value)


def _as_int(value: object, default: int = 0) -> int:
    if _is_blank(value):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float = 0.0) -> float:
    if _is_blank(value):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _tri_state(value: object) -> int:
    if _is_blank(value):
        return -1
    if isinstance(value, str):
        text: str = value.strip().lower()
        if text in ('true', '1', 'yes'):
            return 1
        if text in ('false', '0', 'no'):
            return 0
        return -1
    return 1 if value else 0


def _load_json(value: object) -> object:
    if not isinstance(value, str):
        return value
    text: str = value.strip()
    if not text or text[0] not in '[{':
        return value
    try:
        return json.loads(text)
    except ValueError:
        return value


def _thumbnail_items(value: object) -> list[dict[str, object]]:
    value = _load_json(value)
    if value is None:
        return []
    if isinstance(value, dict):
        if value.get('url'):
            return [value]
        items: list[dict[str, object]] = []
        for item in value.values():
            item = _load_json(item)
            if isinstance(item, dict):
                if item.get('url'):
                    items.append(item)
            elif isinstance(item, (list, tuple)):
                for entry in item:
                    if isinstance(entry, dict) and entry.get('url'):
                        items.append(entry)
            elif isinstance(item, str) and item:
                items.append({'url': item})
        return items
    if isinstance(value, (list, tuple)):
        items = []
        for entry in value:
            entry = _load_json(entry)
            if isinstance(entry, dict) and entry.get('url'):
                items.append(entry)
            elif (
                isinstance(entry, str) and entry.strip()
                and entry.strip()[0] != '{'
            ):
                items.append({'url': entry})
        return items
    return []


def _widest_thumbnail_url(value: object) -> str:
    items: list[dict[str, object]] = _thumbnail_items(value)
    if not items:
        return ''
    widest: dict[str, object] = max(
        items,
        key=lambda item: (
            _as_int(item.get('width')), _as_int(item.get('height'))
        ),
    )
    return _as_str(widest.get('url'))


def _channel_thumbnail_url(value: object) -> str:
    if isinstance(value, str):
        parsed: object = _load_json(value)
        if isinstance(parsed, str):
            return parsed
        value = parsed
    if isinstance(value, dict):
        if value.get('url'):
            return _as_str(value.get('url'))
        return _widest_thumbnail_url(value)
    if isinstance(value, list):
        return _widest_thumbnail_url(value)
    return _as_str(value)


def _category_names(value: object) -> list[str]:
    value = _load_json(value)
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        names: list[str] = []
        for item in value:
            text: str = _as_str(item).strip()
            if text:
                names.append(text)
        return names
    return []


def _record_categories(record: dict[str, object]) -> list[str]:
    names: set[str] = set(_category_names(record.get('categories')))
    names.update(_category_names(record.get('category')))
    return sorted(names)


def _check_required(record: dict[str, object]) -> None:
    for field in ('video_id', 'title', 'created_timestamp'):
        if _is_blank(record.get(field)):
            raise RejectedPayload(
                f'Payload is missing {field}', cause=RejectCause.MISSING_FIELD
            )


def _is_short(record: dict[str, object]) -> bool:
    '''
    A video is a short when scrape.exchange says so in media_type. Without
    media_type, a portrait aspect ratio counts; 0 means the aspect ratio is
    unknown (85% of archive rows), not portrait.
    '''

    media_type: str = _as_str(record.get('media_type')).strip().lower()
    if media_type:
        return media_type == 'short'

    aspect_ratio: float = _as_float(record.get('aspect_ratio'), 0.0)
    return 0 < aspect_ratio < 1


def _channel_handle(record: dict[str, object]) -> str:
    # The archive stores handles percent-encoded, e.g. '%E3%81%B1...'
    return unquote(_as_str(record.get('channel_handle'))).strip()


def _build_row_fields(
    record: dict[str, object], now_ms: int
) -> dict[str, Any]:
    _check_required(record)

    video_id: str = _as_str(record.get('video_id'))
    try:
        doc_id: int = decode_video_id(video_id)
    except InvalidVideoId as exc:
        raise RejectedPayload(
            f'Invalid video id: {video_id!r}',
            cause=RejectCause.INVALID_VIDEO_ID,
        ) from exc

    version_ts: int | None = _parse_timestamp_ms(
        record.get('created_timestamp')
    )
    if version_ts is None:
        raise RejectedPayload(
            'Invalid created_timestamp', cause=RejectCause.SCHEMA
        )

    published_ts: int = _parse_timestamp_ms(
        record.get('published_timestamp')
    ) or 0

    channel_id_raw: str = _as_str(record.get('channel_id'))
    channel_id: str = (
        str(channel_uuid(channel_id_raw)) if channel_id_raw else ''
    )

    watch_url: str = _as_str(record.get('url'))
    channel_name: str = _as_str(
        record.get('channel_name')
    ).strip() or _channel_handle(record)

    return {
        'doc_id': doc_id,
        'title': _as_str(record.get('title')),
        'channel_name': channel_name,
        'source_table': SourceTable.SCRAPE.value,
        'source_key': scrape_source_key(video_id),
        'asset_id': str(video_asset_id(video_id)),
        'origin': str(ORIGIN_SCRAPE_EXCHANGE),
        'publisher_asset_id': video_id,
        'channel_id': channel_id,
        'publisher_channel_id': channel_id_raw,
        'channel_handle': _channel_handle(record),
        'published_ts': published_ts,
        'ingested_ts': now_ms,
        'version_ts': version_ts,
        'view_count': _as_int(record.get('view_count')),
        'like_count': _as_int(record.get('like_count')),
        'duration': _as_float(record.get('duration')),
        'is_short': _is_short(record),
        'locale': _as_str(record.get('locale')),
        'is_family_safe': _tri_state(record.get('is_family_safe')),
        'age_restricted': _tri_state(record.get('age_restricted')),
        'thumbnail_url': _widest_thumbnail_url(record.get('thumbnails')),
        'channel_thumbnail_url': _channel_thumbnail_url(
            record.get('channel_thumbnail')
        ),
        'embed_url': _as_str(record.get('embed_url')),
        'watch_url': watch_url,
        'asset_url': watch_url,
    }


async def payload_to_row(
    payload: dict[str, object],
    categories: CategoryDictionary,
    now_ms: int,
) -> IndexRow:
    try:
        if not isinstance(payload, dict):
            raise RejectedPayload(
                'Payload is not an object', cause=RejectCause.SCHEMA
            )
        _check_required(payload)
        validate_payload(payload, VIDEO_ENTITY)
        fields: dict[str, Any] = _build_row_fields(payload, now_ms)
        category_ids: list[int] = await categories.ids_for(
            _record_categories(payload)
        )
        return IndexRow(category_ids=category_ids, **fields)
    except RejectedPayload:
        raise
    except ScrapeExchangeValidationError as exc:
        raise RejectedPayload(
            str(exc), cause=RejectCause.SCHEMA
        ) from exc
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RejectedPayload(str(exc), cause=RejectCause.SCHEMA) from exc


async def parquet_record_to_row(
    record: dict[str, object],
    categories: CategoryDictionary,
    now_ms: int,
) -> IndexRow:
    try:
        if not isinstance(record, dict):
            raise RejectedPayload(
                'Parquet record is not an object', cause=RejectCause.SCHEMA
            )
        fields: dict[str, Any] = _build_row_fields(record, now_ms)
        category_ids: list[int] = await categories.ids_for(
            _record_categories(record)
        )
        return IndexRow(category_ids=category_ids, **fields)
    except RejectedPayload:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RejectedPayload(str(exc), cause=RejectCause.SCHEMA) from exc


def payload_to_asset(payload: dict[str, object]) -> Asset:
    if not isinstance(payload, dict):
        raise RejectedPayload(
            'Payload is not an object', cause=RejectCause.SCHEMA
        )

    # video_from_payload defaults created_timestamp to now; reject a
    # payload without a timestamp before it gets the chance
    if _is_blank(payload.get('created_timestamp')):
        raise RejectedPayload(
            'Payload is missing created_timestamp',
            cause=RejectCause.MISSING_FIELD,
        )
    _check_required(payload)

    if _timestamp_to_datetime(payload.get('created_timestamp')) is None:
        raise RejectedPayload(
            'Invalid created_timestamp', cause=RejectCause.SCHEMA
        )

    video_id: str = _as_str(payload.get('video_id'))
    try:
        decode_video_id(video_id)
    except InvalidVideoId as exc:
        raise RejectedPayload(
            f'Invalid video id: {video_id!r}',
            cause=RejectCause.INVALID_VIDEO_ID,
        ) from exc

    try:
        video = video_from_payload(_normalize_payload_timestamps(payload))
    except ScrapeExchangeValidationError as exc:
        raise RejectedPayload(
            str(exc), cause=RejectCause.SCHEMA
        ) from exc
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RejectedPayload(str(exc), cause=RejectCause.SCHEMA) from exc

    try:
        asset: dict[str, Any] = {}
        for field, mapping in (
            YouTubeVideo.DATASTORE_FIELD_MAPPINGS.items()
        ):
            value: Any = getattr(video, field)
            if value is not None:
                if isinstance(value, Enum):
                    asset[mapping] = value.value
                elif isinstance(value, set):
                    asset[mapping] = list(value)
                else:
                    asset[mapping] = value

        asset[YouTubeVideo.DATASTORE_CLASS_NAME_THUMBNAILS] = [
            thumbnail.as_dict()
            for thumbnail in video.thumbnails.values() or []
        ]
        asset[YouTubeVideo.DATASTORE_CLASS_NAME_CHAPTERS] = [
            chapter.as_dict() for chapter in video.chapters or []
        ]
        asset['encoding_profiles'] = list(
            video.encoding_profiles.keys()
        )
        asset['video_captions'] = [
            caption.as_dict() for caption in video.captions or []
        ]

        channel_id_raw: str = _as_str(payload.get('channel_id'))
        asset['asset_id'] = video_asset_id(video_id)
        if channel_id_raw:
            asset['channel_id'] = channel_uuid(channel_id_raw)
        asset['publisher_channel_id'] = channel_id_raw
        asset['asset_type'] = 'video'

        return Asset.model_validate(asset)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RejectedPayload(str(exc), cause=RejectCause.SCHEMA) from exc


def channel_payload_to_channel(payload: dict[str, object]) -> Channel:
    try:
        if not isinstance(payload, dict):
            raise RejectedPayload(
                'Payload is not an object', cause=RejectCause.SCHEMA
            )
        channel: YouTubeChannel = YouTubeChannel(name='placeholder')
        channel_from_payload(payload, channel)
        data: dict[str, Any] = channel.as_dict()

        channel_id_raw: str = _as_str(payload.get('channel_id'))
        if channel_id_raw:
            data['channel_id'] = channel_uuid(channel_id_raw)
        data['publisher_channel_id'] = payload.get('publisher_channel_id') \
            or channel_id_raw
        data.pop('creator', None)

        created: datetime | None = _timestamp_to_datetime(
            payload.get('created_timestamp')
        )
        if created is not None:
            data['created_timestamp'] = created

        if payload.get('annotations') is not None:
            data['annotations'] = _category_names(payload.get('annotations'))

        normalized: dict[str, Any] = {}
        for field in Channel.model_fields:
            if field in data:
                normalized[field] = data[field]
        return Channel.model_validate(normalized)
    except RejectedPayload:
        raise
    except ScrapeExchangeValidationError as exc:
        raise RejectedPayload(
            str(exc), cause=RejectCause.SCHEMA
        ) from exc
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RejectedPayload(str(exc), cause=RejectCause.SCHEMA) from exc
