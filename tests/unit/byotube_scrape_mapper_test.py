#!/usr/bin/env python3
'''
Unit tests for the scrape.exchange to contract v3 mapper.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import json
import unittest

from datetime import datetime

import orjson

from byoda.models.data_api_models import Asset

from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import channel_uuid
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.scrape_mapper import RejectCause
from byotubesvr.catalogue.scrape_mapper import RejectedPayload
from byotubesvr.catalogue.scrape_mapper import parquet_record_to_row
from byotubesvr.catalogue.scrape_mapper import payload_to_asset
from byotubesvr.catalogue.scrape_mapper import payload_to_row

from tests.unit.scrape_exchange_youtube_test import video_payload

BYOTUBE_CONTRACT: str = 'tests/collateral/byotube.json'
NOW_MS: int = 1_700_000_000_000


class FakeCategoryDictionary:
    def __init__(self) -> None:
        self.by_name: dict[str, int] = {}
        self.by_id: dict[int, str] = {}
        self.next_id: int = 1

    async def ids_for(self, names: list[str]) -> list[int]:
        ids: list[int] = []
        for name in names:
            normalized: str = name.strip().casefold()
            if not normalized:
                continue
            if normalized not in self.by_name:
                self.by_name[normalized] = self.next_id
                self.by_id[self.next_id] = name.strip()
                self.next_id += 1
            ids.append(self.by_name[normalized])
        return ids

    async def names_for(self, ids: list[int]) -> list[str]:
        return [self.by_id[cat_id] for cat_id in ids if cat_id in self.by_id]


def _epoch_ms(value: str) -> int:
    return int(
        datetime.fromisoformat(value.replace('Z', '+00:00'))
        .timestamp() * 1000
    )


def flat_parquet_record(payload: dict[str, object]) -> dict[str, object]:
    return {
        'video_id': payload['video_id'],
        'title': payload['title'],
        'channel_id': payload['channel_id'],
        'channel_handle': payload['channel_handle'],
        'channel_name': payload.get('channel_name'),
        'created_timestamp': _epoch_ms(payload['created_timestamp']),
        'published_timestamp': _epoch_ms(payload['published_timestamp']),
        'view_count': payload['view_count'],
        'like_count': payload['like_count'],
        'duration': payload['duration'],
        'categories': ['Music'],
        'category': 'Music',
        'thumbnails': json.dumps(payload['thumbnails']),
        'aspect_ratio': payload['aspect_ratio'],
        'locale': payload['locale'],
        'is_family_safe': payload['is_family_safe'],
        'age_restricted': payload['age_restricted'],
        'url': payload['url'],
        'embed_url': payload['embed_url'],
        'channel_thumbnail': payload.get('channel_thumbnail'),
    }


class ByotubeScrapeMapperTest(unittest.IsolatedAsyncioTestCase):
    async def test_payload_to_row_fields(self) -> None:
        payload: dict[str, object] = video_payload()
        row = await payload_to_row(
            payload, FakeCategoryDictionary(), NOW_MS
        )

        self.assertEqual(
            row.doc_id, decode_video_id('dQw4w9WgXcQ')
        )
        self.assertEqual(row.source_key, 'youtube:dQw4w9WgXcQ')
        self.assertEqual(row.origin, str(ORIGIN_SCRAPE_EXCHANGE))
        self.assertEqual(
            row.publisher_channel_id, payload['channel_id']
        )
        self.assertEqual(
            row.channel_id, str(channel_uuid(payload['channel_id']))
        )
        self.assertEqual(
            row.version_ts, _epoch_ms(payload['created_timestamp'])
        )
        self.assertEqual(row.source_table, 'scrape')
        self.assertEqual(row.ingested_ts, NOW_MS)
        self.assertEqual(
            row.published_ts, _epoch_ms(payload['published_timestamp'])
        )
        self.assertEqual(row.thumbnail_url, 'https://img.example/video.jpg')
        self.assertEqual(row.watch_url, payload['url'])
        self.assertEqual(row.asset_url, payload['url'])
        self.assertEqual(row.is_family_safe, 1)
        self.assertEqual(row.age_restricted, 0)

    async def test_payload_without_title_rejected(self) -> None:
        payload: dict[str, object] = video_payload()
        del payload['title']

        with self.assertRaises(RejectedPayload) as context:
            await payload_to_row(
                payload, FakeCategoryDictionary(), NOW_MS
            )
        self.assertEqual(
            context.exception.cause, RejectCause.MISSING_FIELD
        )

    async def test_noncanonical_video_id_rejected(self) -> None:
        payload: dict[str, object] = video_payload()
        payload['video_id'] = 'dQw4w9WgXcR'

        with self.assertRaises(RejectedPayload) as context:
            await payload_to_row(
                payload, FakeCategoryDictionary(), NOW_MS
            )
        self.assertEqual(
            context.exception.cause, RejectCause.INVALID_VIDEO_ID
        )

    async def test_missing_aspect_ratio_not_short(self) -> None:
        payload: dict[str, object] = video_payload()
        payload.pop('media_type', None)
        del payload['aspect_ratio']
        row = await payload_to_row(
            payload, FakeCategoryDictionary(), NOW_MS
        )
        self.assertEqual(row.is_short, 0)

        payload = video_payload()
        payload.pop('media_type', None)
        payload['aspect_ratio'] = 0.5625
        row = await payload_to_row(
            payload, FakeCategoryDictionary(), NOW_MS
        )
        self.assertEqual(row.is_short, 1)

        payload = video_payload()
        payload.pop('media_type', None)
        payload['aspect_ratio'] = 1.7778
        row = await payload_to_row(
            payload, FakeCategoryDictionary(), NOW_MS
        )
        self.assertEqual(row.is_short, 0)

    async def test_short_from_media_type_and_unknown_aspect(self) -> None:
        cases: list[tuple[dict[str, object], int]] = [
            ({'aspect_ratio': 0.0}, 0),
            ({'aspect_ratio': 0.0, 'media_type': 'short'}, 1),
            ({'aspect_ratio': 0.56, 'media_type': 'video'}, 0),
            ({'aspect_ratio': 1.78, 'media_type': 'short'}, 1),
            ({'aspect_ratio': 0.56}, 1),
        ]
        for fields, expected in cases:
            payload: dict[str, object] = video_payload()
            payload.pop('media_type', None)
            payload.update(fields)
            row = await payload_to_row(
                payload, FakeCategoryDictionary(), NOW_MS
            )
            self.assertEqual(row.is_short, expected, fields)

    async def test_percent_encoded_handle_decoded(self) -> None:
        payload: dict[str, object] = video_payload()
        payload['channel_name'] = None
        payload['channel_handle'] = '%E3%81%B1%E3%81%A1TV'
        row = await payload_to_row(
            payload, FakeCategoryDictionary(), NOW_MS
        )
        self.assertEqual(row.channel_handle, 'ぱちTV')
        self.assertEqual(row.channel_name, 'ぱちTV')

    async def test_parquet_record_matches_payload(self) -> None:
        payload: dict[str, object] = video_payload()
        record: dict[str, object] = flat_parquet_record(payload)

        payload_row = await payload_to_row(
            payload, FakeCategoryDictionary(), NOW_MS
        )
        record_row = await parquet_record_to_row(
            record, FakeCategoryDictionary(), NOW_MS + 5000
        )

        self.assertEqual(
            payload_row.model_dump(exclude={'ingested_ts'}),
            record_row.model_dump(exclude={'ingested_ts'}),
        )

    def test_payload_to_asset_fields(self) -> None:
        payload: dict[str, object] = video_payload()
        asset: Asset = payload_to_asset(payload)

        self.assertEqual(asset.title, payload['title'])
        self.assertEqual(asset.publisher_asset_id, payload['video_id'])
        self.assertEqual(
            asset.publisher_channel_id, payload['channel_id']
        )
        self.assertEqual(
            asset.asset_id, video_asset_id(payload['video_id'])
        )
        self.assertEqual(
            asset.channel_id, channel_uuid(payload['channel_id'])
        )
        self.assertEqual(
            asset.created_timestamp,
            datetime.fromisoformat(
                payload['created_timestamp'].replace('Z', '+00:00')
            ),
        )
        self.assertTrue(asset.video_thumbnails)
        largest = max(asset.video_thumbnails, key=lambda item: item.width)
        self.assertEqual(largest.width, 480)
        self.assertEqual(
            len(asset.video_chapters), len(payload['chapters'])
        )
        self.assertEqual(len(asset.video_captions), 1)

    def test_payload_to_asset_matches_contract(self) -> None:
        with open(BYOTUBE_CONTRACT, 'rb') as file_desc:
            contract: dict = orjson.loads(file_desc.read())
        defs: dict = contract['jsonschema']['$defs']

        asset: Asset = payload_to_asset(video_payload())
        data: dict = asset.model_dump(exclude_none=True)

        asset_properties: set[str] = set(
            defs['asset']['properties'].keys()
        )
        for key in data:
            self.assertIn(key, asset_properties)

        nested: dict[str, str] = {
            'video_thumbnails': 'video_thumbnail',
            'video_chapters': 'video_chapter',
            'video_captions': 'video_caption',
        }
        for field, definition in nested.items():
            properties: set[str] = set(
                defs[definition]['properties'].keys()
            )
            for item in data.get(field, []):
                for key in item:
                    self.assertIn(key, properties)

        for field in defs['asset']['required']:
            self.assertIn(field, data)

    def test_payload_without_created_timestamp_rejected(self) -> None:
        payload: dict[str, object] = video_payload()
        del payload['created_timestamp']

        with self.assertRaises(RejectedPayload) as context:
            payload_to_asset(payload)
        self.assertEqual(
            context.exception.cause, RejectCause.MISSING_FIELD
        )


if __name__ == '__main__':
    unittest.main()
