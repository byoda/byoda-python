#!/usr/bin/env python3
'''
Unit tests for source-aware channel shortcuts and scrape reactions.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import base64
import hashlib
import unittest

from uuid import UUID

from pydantic import ValidationError

from byoda.models.data_api_models import ChannelShortcutResponse
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.shortcuts import ChannelShortcuts
from byotubesvr.catalogue.shortcuts import parse_shortcut_value
from byotubesvr.catalogue.shortcuts import shortcut_for
from byotubesvr.catalogue.shortcuts import shortcut_key
from byotubesvr.catalogue.shortcuts import shortcut_value_pod
from byotubesvr.catalogue.shortcuts import shortcut_value_scrape
from byotubesvr.models.lite_api_models import AssetReactionRequestModel

MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
CHANNEL_ID: UUID = UUID('44444444-4444-4444-4444-444444444444')
VIDEO_ID: str = 'dQw4w9WgXcQ'
WATCH_URL: str = f'https://www.youtube.com/watch?v={VIDEO_ID}'


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str) -> None:
        self.data[key] = value

    async def get(self, key: str) -> str | None:
        return self.data.get(key)


class ShortcutValuesTest(unittest.TestCase):
    def test_value_formats(self) -> None:
        self.assertEqual(
            shortcut_value_scrape('UC22BdTgxefuvUivrjesETjg'),
            's:UC22BdTgxefuvUivrjesETjg',
        )
        self.assertEqual(
            shortcut_value_pod(MEMBER_ID, CHANNEL_ID),
            f'p:{MEMBER_ID}:{CHANNEL_ID}',
        )

    def test_shortcut_deterministic(self) -> None:
        value: str = shortcut_value_scrape('UC22BdTgxefuvUivrjesETjg')
        expected: str = base64.urlsafe_b64encode(
            hashlib.sha256(value.encode('utf-8')).digest()
        ).decode('ascii')[:12]
        shortcut: str = shortcut_for(value)
        self.assertEqual(shortcut, expected)
        self.assertEqual(len(shortcut), 12)
        self.assertEqual(shortcut, shortcut_for(value))
        self.assertNotEqual(shortcut, shortcut_for(value + 'x'))

    def test_parse_scrape_value(self) -> None:
        response: ChannelShortcutResponse = parse_shortcut_value(
            's:UCabc'
        )
        self.assertEqual(response.source, SourceTable.SCRAPE)
        self.assertEqual(response.origin, ORIGIN_SCRAPE_EXCHANGE)
        self.assertEqual(response.publisher_channel_id, 'UCabc')
        self.assertIsNone(response.channel_id)

    def test_parse_pod_value(self) -> None:
        response: ChannelShortcutResponse = parse_shortcut_value(
            f'p:{MEMBER_ID}:{CHANNEL_ID}'
        )
        self.assertEqual(response.source, SourceTable.POD)
        self.assertEqual(response.origin, MEMBER_ID)
        self.assertIsNone(response.publisher_channel_id)
        self.assertEqual(response.channel_id, CHANNEL_ID)

    def test_malformed_values_rejected(self) -> None:
        bad_values: list[str] = [
            '',
            'x:abc',
            'abc',
            's:',
            'p:',
            f'p:{MEMBER_ID}',
            f'p:{MEMBER_ID}:{CHANNEL_ID}:extra',
            f'p::{CHANNEL_ID}',
            'p:not-a-uuid:' + str(CHANNEL_ID),
            f'p:{MEMBER_ID}:not-a-uuid',
        ]
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_shortcut_value(value)


class ChannelShortcutsTest(unittest.IsolatedAsyncioTestCase):
    async def test_set_and_get_round_trip(self) -> None:
        redis: FakeRedis = FakeRedis()
        shortcuts: ChannelShortcuts = ChannelShortcuts(redis)  # type: ignore
        value: str = shortcut_value_scrape('UCabc')
        shortcut: str = await shortcuts.set(value)
        self.assertEqual(shortcut, shortcut_for(value))
        self.assertEqual(redis.data[shortcut_key(shortcut)], value)
        response: ChannelShortcutResponse = await shortcuts.get(shortcut)
        self.assertEqual(response.publisher_channel_id, 'UCabc')
        self.assertEqual(response.source, SourceTable.SCRAPE)

    async def test_unknown_shortcut(self) -> None:
        shortcuts: ChannelShortcuts = ChannelShortcuts(
            FakeRedis()  # type: ignore
        )
        with self.assertRaises(FileNotFoundError):
            await shortcuts.get('unknown')

    async def test_malformed_stored_value(self) -> None:
        redis: FakeRedis = FakeRedis()
        redis.data[shortcut_key('bad')] = 'x:nope'
        shortcuts: ChannelShortcuts = ChannelShortcuts(redis)  # type: ignore
        with self.assertRaises(ValueError):
            await shortcuts.get('bad')


class ScrapeReactionValidatorTest(unittest.TestCase):
    def valid_fields(self) -> dict[str, object]:
        return {
            'member_id': ORIGIN_SCRAPE_EXCHANGE,
            'asset_id': video_asset_id(VIDEO_ID),
            'asset_url': WATCH_URL,
            'asset_class': 'public_assets',
        }

    def test_valid_scrape_reaction(self) -> None:
        reaction = AssetReactionRequestModel(**self.valid_fields())
        self.assertEqual(reaction.member_id, ORIGIN_SCRAPE_EXCHANGE)
        self.assertEqual(reaction.asset_id, video_asset_id(VIDEO_ID))
        self.assertEqual(str(reaction.asset_url), WATCH_URL)

    def test_private_asset_class_rejected(self) -> None:
        fields = self.valid_fields()
        fields['asset_class'] = 'private_assets'
        with self.assertRaises(ValidationError):
            AssetReactionRequestModel(**fields)

    def test_non_youtube_url_rejected(self) -> None:
        fields = self.valid_fields()
        fields['asset_url'] = 'https://example.com/x'
        with self.assertRaises(ValidationError):
            AssetReactionRequestModel(**fields)

    def test_other_youtube_urls_rejected(self) -> None:
        bad_urls: list[str] = [
            f'https://youtube.com/watch?v={VIDEO_ID}',
            f'https://www.youtube.com/watch?v={VIDEO_ID}&t=1',
            'https://www.youtube.com/watch?v=short',
            'https://www.youtube.com/watch?v=dQw4w9WgXcQ/',
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                fields = self.valid_fields()
                fields['asset_url'] = url
                with self.assertRaises(ValidationError):
                    AssetReactionRequestModel(**fields)

    def test_mismatched_asset_id_rejected(self) -> None:
        fields = self.valid_fields()
        fields['asset_id'] = video_asset_id('jNQXAC9IVRw')
        with self.assertRaises(ValidationError):
            AssetReactionRequestModel(**fields)

    def test_other_member_unaffected(self) -> None:
        reaction = AssetReactionRequestModel(
            member_id=MEMBER_ID,
            asset_id=UUID('22222222-2222-2222-2222-222222222222'),
            asset_url='https://example.com/x',
            asset_class='private_assets',
        )
        self.assertEqual(reaction.member_id, MEMBER_ID)


if __name__ == '__main__':
    unittest.main()
