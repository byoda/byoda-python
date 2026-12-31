#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube API wiring over the catalogue.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import unittest

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from redis import Redis
from starlette.testclient import TestClient

from byoda import config
from byoda.data_import.scrape_exchange_youtube import DEFAULT_API_URL
from byoda.data_import.scrape_exchange_youtube import (
    ScrapeExchangeYouTubeClient,
)

from byotubesvr.auth.request_auth import LiteRequestAuth
from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import pod_doc_id
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.scrape_mapper import channel_payload_to_channel
from byotubesvr.catalogue.scrape_mapper import payload_to_asset
from byotubesvr.catalogue.setup import setup_catalogue
from byotubesvr.catalogue.setup import teardown_catalogue
from byotubesvr.catalogue.shortcuts import shortcut_for
from byotubesvr.database.asset_reaction_store import AssetReactionStore
from byotubesvr.routers import asset_reaction as AssetReactionRouter
from byotubesvr.routers import data as DataRouter
from byotubesvr.routers import search as SearchRouter

from tests.lib.dragonfly_server import dragonfly_cache_url
from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.manticore_server import manticore_url
from tests.unit.scrape_exchange_youtube_test import FakeHttpClient
from tests.unit.scrape_exchange_youtube_test import FakeResponse
from tests.unit.scrape_exchange_youtube_test import channel_payload
from tests.unit.scrape_exchange_youtube_test import video_payload


VIDEO_ID: str = 'dQw4w9WgXcQ'
OTHER_VIDEO_ID: str = 'jNQXAC9IVRw'
MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
POD_ASSET_ID: UUID = UUID('22222222-2222-2222-2222-222222222222')
POD_CHANNEL_ID: UUID = UUID('44444444-4444-4444-4444-444444444444')
LITE_ID: UUID = UUID('55555555-5555-5555-5555-555555555555')
PUBLISHER_CHANNEL_ID: str = 'UC22BdTgxefuvUivrjesETjg'
CONTENT_URL: str = (
    f'{DEFAULT_API_URL}/api/v1/data/content/youtube/video/{VIDEO_ID}'
)
DATA_URL: str = 'https://data.example/video.json'
CHANNEL_DATA_URL: str = 'https://data.example/channel.json'


def content_node(data_url: str = DATA_URL) -> dict[str, object]:
    return {
        'item_id': 'item-1',
        'username': 'drand',
        'schema_username': 'boinko',
        'platform': 'youtube',
        'entity': 'video',
        'version': '0.0.2',
        'platform_content_id': VIDEO_ID,
        'platform_creator_id': PUBLISHER_CHANNEL_ID,
        'data_url': data_url,
        'created_timestamp': '2024-01-02T03:04:05Z',
        'last_modified_timestamp': 100,
    }


def content_response(node: dict[str, object]) -> FakeResponse:
    return FakeResponse(
        body={
            'total_count': 1,
            'edges': [{'cursor': 'c0', 'node': node}],
            'page_info': {'has_next_page': False, 'end_cursor': None},
        }
    )


def make_lifespan():
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svcserver = {
            'manticore_url': manticore_url(),
            'dragonfly_cache_url': dragonfly_cache_url(),
            'dragonfly_store_url': dragonfly_store_url(),
            'cursor_secret': 'test-secret',
            'scrape_exchange_url': 'http://127.0.0.1:9',
        }
        await setup_catalogue(svcserver, pod_secret=Mock())
        reaction_store = AssetReactionStore(dragonfly_store_url())
        config.asset_reaction_store = reaction_store
        try:
            yield
        finally:
            await teardown_catalogue()
            await reaction_store.close()

    return lifespan


def make_app() -> FastAPI:
    app = FastAPI(lifespan=make_lifespan())
    app.include_router(DataRouter.router)
    app.include_router(SearchRouter.router)
    app.include_router(AssetReactionRouter.router)
    app.dependency_overrides[LiteRequestAuth] = lambda: SimpleNamespace(
        lite_id=LITE_ID
    )
    return app


class ByotubeApiTest(unittest.TestCase):
    def setUp(self) -> None:
        flush_dragonfly()
        asyncio.run(self._seed())

    async def _seed(self) -> None:
        cats = await CategoryDictionary.setup(dragonfly_store_url())
        try:
            music_ids = await cats.ids_for(['Music'])
        finally:
            await cats.close()

        scrape_asset_id: UUID = video_asset_id(VIDEO_ID)
        other_asset_id: UUID = video_asset_id(OTHER_VIDEO_ID)
        scrape_rows: list[IndexRow] = [
            IndexRow(
                doc_id=decode_video_id(VIDEO_ID),
                title='First video',
                channel_name='Test Channel',
                source_table=SourceTable.SCRAPE.value,
                source_key=f'youtube:{VIDEO_ID}',
                asset_id=str(scrape_asset_id),
                origin=str(ORIGIN_SCRAPE_EXCHANGE),
                publisher_asset_id=VIDEO_ID,
                channel_id=str(POD_CHANNEL_ID),
                publisher_channel_id=PUBLISHER_CHANNEL_ID,
                published_ts=3000,
                ingested_ts=1000,
                view_count=5,
                category_ids=music_ids,
            ),
            IndexRow(
                doc_id=decode_video_id(OTHER_VIDEO_ID),
                title='Second video',
                channel_name='Other Channel',
                source_table=SourceTable.SCRAPE.value,
                source_key=f'youtube:{OTHER_VIDEO_ID}',
                asset_id=str(other_asset_id),
                origin=str(ORIGIN_SCRAPE_EXCHANGE),
                publisher_asset_id=OTHER_VIDEO_ID,
                published_ts=2000,
                ingested_ts=1000,
                view_count=9,
            ),
        ]
        pod_rows: list[IndexRow] = [
            IndexRow(
                doc_id=pod_doc_id(MEMBER_ID, POD_ASSET_ID),
                title='Pod copy',
                source_table=SourceTable.POD.value,
                source_key=f'pod:{MEMBER_ID}:{POD_ASSET_ID}',
                asset_id=str(POD_ASSET_ID),
                origin=str(MEMBER_ID),
                publisher_asset_id=VIDEO_ID,
                channel_id=str(POD_CHANNEL_ID),
                publisher_channel_id=PUBLISHER_CHANNEL_ID,
                published_ts=3000,
                ingested_ts=1000,
                hidden_dedup=True,
            ),
        ]
        mc = await ManticoreClient.setup(manticore_url())
        try:
            for statement in (
                'DROP TABLE IF EXISTS videos',
                'DROP TABLE IF EXISTS scrape_videos',
                'DROP TABLE IF EXISTS pod_videos',
            ):
                await mc.sql(statement)
            await mc.ensure_tables()
            await mc.replace(SourceTable.SCRAPE, scrape_rows)
            await mc.replace(SourceTable.POD, pod_rows)
        finally:
            await mc.close()

    def _scrape_http(self, title: str = 'Fetched title') -> FakeHttpClient:
        http_client = FakeHttpClient()
        payload = video_payload()
        payload['title'] = title
        http_client.get_responses[CONTENT_URL] = content_response(
            content_node()
        )
        http_client.get_responses[DATA_URL] = FakeResponse(body=payload)
        return http_client

    def test_data_recent_first_page(self) -> None:
        with TestClient(make_app()) as client:
            response = client.get(
                '/api/v1/service/data', params={'first': 1}
            )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body['total_count'], 1)
            self.assertEqual(len(body['edges']), 1)
            edge = body['edges'][0]
            self.assertEqual(
                edge['node']['asset_id'], str(video_asset_id(VIDEO_ID))
            )
            self.assertEqual(edge['origin_id'], str(ORIGIN_SCRAPE_EXCHANGE))
            self.assertEqual(edge['node']['categories'], ['Music'])
            self.assertTrue(body['page_info']['has_next_page'])
            cursor = body['page_info']['end_cursor']
            self.assertIsNotNone(cursor)

            second = client.get(
                '/api/v1/service/data',
                params={'first': 1, 'after': cursor},
            )
            self.assertEqual(second.status_code, 200)
            second_body = second.json()
            self.assertEqual(
                second_body['edges'][0]['node']['asset_id'],
                str(video_asset_id(OTHER_VIDEO_ID)),
            )
            self.assertFalse(second_body['page_info']['has_next_page'])

    def test_invalid_cursor_returns_400(self) -> None:
        with TestClient(make_app()) as client:
            response = client.get(
                '/api/v1/service/data', params={'after': 'garbage'}
            )
            self.assertEqual(response.status_code, 400)

    def test_conflicting_selectors_400(self) -> None:
        with TestClient(make_app()) as client:
            response = client.get(
                '/api/v1/service/data',
                params={
                    'publisher_channel_id': PUBLISHER_CHANNEL_ID,
                    'member_id': str(MEMBER_ID),
                    'channel_id': str(POD_CHANNEL_ID),
                },
            )
            self.assertEqual(response.status_code, 400)
            only_member = client.get(
                '/api/v1/service/data',
                params={'member_id': str(MEMBER_ID)},
            )
            self.assertEqual(only_member.status_code, 400)

    def test_lists_work_when_scrape_exchange_down(self) -> None:
        with TestClient(make_app()) as client:
            listed = client.get('/api/v1/service/data')
            self.assertEqual(listed.status_code, 200)
            searched = client.get(
                '/api/v1/service/search/asset', params={'text': 'video'}
            )
            self.assertEqual(searched.status_code, 200)

    def test_asset_detail_scrape_with_alternatives(self) -> None:
        http_client = self._scrape_http()
        with TestClient(make_app()) as client:
            config.detail_service.scrape_client = (
                ScrapeExchangeYouTubeClient(client=http_client)
            )
            asset_id = video_asset_id(VIDEO_ID)
            response = client.get(
                '/api/v1/service/asset',
                params={'asset_id': str(asset_id)},
            )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body['cursor'], str(asset_id))
            self.assertEqual(body['origin_id'], str(ORIGIN_SCRAPE_EXCHANGE))
            self.assertEqual(body['node']['title'], 'Fetched title')
            self.assertEqual(len(body['alternative_sources']), 1)
            self.assertEqual(
                body['alternative_sources'][0]['asset_id'],
                str(POD_ASSET_ID),
            )

    def test_asset_detail_hidden_pod_row_200(self) -> None:
        pod_asset = payload_to_asset(video_payload())
        mocked = AsyncMock(return_value=pod_asset)
        with TestClient(make_app()) as client:
            config.detail_service.scrape_client = (
                ScrapeExchangeYouTubeClient(client=FakeHttpClient())
            )
            with patch(
                'byotubesvr.catalogue.detail.query_pod_asset',
                new=mocked,
            ):
                response = client.get(
                    '/api/v1/service/asset',
                    params={
                        'asset_id': str(POD_ASSET_ID),
                        'member_id': str(MEMBER_ID),
                    },
                )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body['origin_id'], str(MEMBER_ID))
            self.assertEqual(body['cursor'], str(POD_ASSET_ID))
            self.assertEqual(
                body['node']['asset_id'], str(pod_asset.asset_id)
            )
            self.assertEqual(body['alternative_sources'], [])
        mocked.assert_awaited_once()

    def test_asset_detail_lazy404_returns_404(self) -> None:
        http_client = FakeHttpClient()
        http_client.get_responses[CONTENT_URL] = FakeResponse(
            status_code=404, text='not found'
        )
        with TestClient(make_app()) as client:
            config.detail_service.scrape_client = (
                ScrapeExchangeYouTubeClient(client=http_client)
            )
            response = client.get(
                '/api/v1/service/asset',
                params={'asset_id': str(video_asset_id(VIDEO_ID))},
            )
            self.assertEqual(response.status_code, 404)

    def test_asset_detail_unavailable_502(self) -> None:
        http_client = FakeHttpClient()
        http_client.get_responses[CONTENT_URL] = FakeResponse(
            status_code=503, text='unavailable'
        )
        with TestClient(make_app()) as client:
            config.detail_service.scrape_client = (
                ScrapeExchangeYouTubeClient(client=http_client)
            )
            response = client.get(
                '/api/v1/service/asset',
                params={'asset_id': str(video_asset_id(VIDEO_ID))},
            )
            self.assertEqual(response.status_code, 502)

    def test_search_returns_listing_assets(self) -> None:
        with TestClient(make_app()) as client:
            response = client.get(
                '/api/v1/service/search/asset',
                params={'text': 'video'},
            )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertGreaterEqual(len(body), 2)
            for edge in body:
                self.assertIn('origin_id', edge)
                self.assertIn('cursor', edge)
                self.assertEqual(
                    edge['origin_id'], str(ORIGIN_SCRAPE_EXCHANGE)
                )
                self.assertIsNotNone(edge['cursor'])
                self.assertEqual(edge['node']['asset_type'], 'video')

            too_deep = client.get(
                '/api/v1/service/search/asset',
                params={'text': 'video', 'offset': 995, 'num': 10},
            )
            self.assertEqual(too_deep.status_code, 400)

    def test_channel_scrape_and_pod(self) -> None:
        http_client = FakeHttpClient()
        http_client.post_responses.append(
            content_response(content_node(CHANNEL_DATA_URL))
        )
        http_client.get_responses[CHANNEL_DATA_URL] = FakeResponse(
            body=channel_payload()
        )
        channel = channel_payload_to_channel(channel_payload())
        pod_mock = AsyncMock(return_value=channel)

        with TestClient(make_app()) as client:
            config.detail_service.scrape_client = (
                ScrapeExchangeYouTubeClient(client=http_client)
            )
            scrape_response = client.get(
                '/api/v1/service/channel',
                params={'publisher_channel_id': PUBLISHER_CHANNEL_ID},
            )
            self.assertEqual(scrape_response.status_code, 200)
            scrape_body = scrape_response.json()
            self.assertEqual(
                scrape_body['origin_id'], str(ORIGIN_SCRAPE_EXCHANGE)
            )
            self.assertEqual(
                scrape_body['cursor'], PUBLISHER_CHANNEL_ID
            )
            self.assertEqual(scrape_body['node']['title'], 'Test Channel')

            with patch(
                'byotubesvr.catalogue.detail.query_pod_channel',
                new=pod_mock,
            ):
                pod_response = client.get(
                    '/api/v1/service/channel',
                    params={
                        'member_id': str(MEMBER_ID),
                        'channel_id': str(POD_CHANNEL_ID),
                    },
                )
            self.assertEqual(pod_response.status_code, 200)
            pod_body = pod_response.json()
            self.assertEqual(pod_body['origin_id'], str(MEMBER_ID))
            self.assertEqual(pod_body['cursor'], str(POD_CHANNEL_ID))
            self.assertEqual(pod_body['node']['title'], 'Test Channel')

            invalid = client.get('/api/v1/service/channel')
            self.assertEqual(invalid.status_code, 400)
        pod_mock.assert_awaited_once()

    def test_shortcut_scrape_round_trip(self) -> None:
        with TestClient(make_app()) as client:
            response = client.get(
                '/api/v1/service/channel/shortcut_by_value',
                params={'publisher_channel_id': PUBLISHER_CHANNEL_ID},
            )
            self.assertEqual(response.status_code, 200)
            shortcut = response.json()['shortcut']
            self.assertEqual(
                shortcut, shortcut_for(f's:{PUBLISHER_CHANNEL_ID}')
            )

            lookup = client.get(
                '/api/v1/service/channel/shortcut',
                params={'shortcut': shortcut},
            )
            self.assertEqual(lookup.status_code, 200)
            body = lookup.json()
            self.assertEqual(body['source'], 'scrape')
            self.assertEqual(body['origin'], str(ORIGIN_SCRAPE_EXCHANGE))
            self.assertEqual(
                body['publisher_channel_id'], PUBLISHER_CHANNEL_ID
            )
            self.assertIsNone(body['channel_id'])

            missing = client.get(
                '/api/v1/service/channel/shortcut',
                params={'shortcut': 'does-not-exist'},
            )
            self.assertEqual(missing.status_code, 404)

            raw: Redis = Redis.from_url(dragonfly_store_url())
            try:
                raw.set('channel_shortcuts:malformed', 'x:nope')
            finally:
                raw.close()
            malformed = client.get(
                '/api/v1/service/channel/shortcut',
                params={'shortcut': 'malformed'},
            )
            self.assertEqual(malformed.status_code, 400)

            for params in (
                {},
                {'member_id': str(MEMBER_ID)},
                {'channel_id': str(POD_CHANNEL_ID)},
                {
                    'publisher_channel_id': PUBLISHER_CHANNEL_ID,
                    'member_id': str(MEMBER_ID),
                    'channel_id': str(POD_CHANNEL_ID),
                },
            ):
                invalid = client.get(
                    '/api/v1/service/channel/shortcut_by_value',
                    params=params,
                )
                self.assertEqual(invalid.status_code, 400)

    def test_shortcut_pod_round_trip(self) -> None:
        with TestClient(make_app()) as client:
            response = client.get(
                '/api/v1/service/channel/shortcut_by_value',
                params={
                    'member_id': str(MEMBER_ID),
                    'channel_id': str(POD_CHANNEL_ID),
                },
            )
            self.assertEqual(response.status_code, 200)
            shortcut = response.json()['shortcut']
            self.assertEqual(
                shortcut,
                shortcut_for(f'p:{MEMBER_ID}:{POD_CHANNEL_ID}'),
            )

            lookup = client.get(
                '/api/v1/service/channel/shortcut',
                params={'shortcut': shortcut},
            )
            self.assertEqual(lookup.status_code, 200)
            body = lookup.json()
            self.assertEqual(body['source'], 'pod')
            self.assertEqual(body['origin'], str(MEMBER_ID))
            self.assertIsNone(body['publisher_channel_id'])
            self.assertEqual(body['channel_id'], str(POD_CHANNEL_ID))

    def test_reaction_on_scrape_video(self) -> None:
        body: dict[str, str] = {
            'member_id': str(ORIGIN_SCRAPE_EXCHANGE),
            'asset_id': str(video_asset_id(VIDEO_ID)),
            'asset_url': f'https://www.youtube.com/watch?v={VIDEO_ID}',
            'asset_class': 'public_assets',
            'relation': 'like',
        }
        with TestClient(make_app()) as client:
            valid = client.post(
                '/api/v1/lite/assetreaction', json=body
            )
            self.assertEqual(valid.status_code, 201)

            invalid_payloads: list[dict[str, str]] = [
                body | {'asset_class': 'private_assets'},
                body | {'asset_url': 'https://example.com/x'},
                body | {
                    'asset_id': str(video_asset_id(OTHER_VIDEO_ID))
                },
            ]
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    invalid = client.post(
                        '/api/v1/lite/assetreaction', json=payload
                    )
                    self.assertEqual(invalid.status_code, 422)


if __name__ == '__main__':
    unittest.main()
