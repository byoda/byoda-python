#!/usr/bin/env python3
'''
Unit tests for BYO.Tube detail fetch and lazy delete.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch
from uuid import UUID

from redis.asyncio import Redis

from byoda.data_import.scrape_exchange_youtube import DEFAULT_API_URL
from byoda.data_import.scrape_exchange_youtube import (
    ScrapeExchangeYouTubeClient,
)
from byoda.datatypes import DataRequestType
from byoda.models.data_api_models import Asset

from byotubesvr.catalogue.detail import DetailService
from byotubesvr.catalogue.detail import DetailUnavailable
from byotubesvr.catalogue.detail import query_pod_asset
from byotubesvr.catalogue.detail import query_pod_channel
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.scrape_mapper import channel_payload_to_channel
from byotubesvr.catalogue.scrape_mapper import payload_to_asset
from byotubesvr.catalogue.write_queue import WriteOp
from byotubesvr.catalogue.writer import detail_cache_key

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.unit.scrape_exchange_youtube_test import FakeHttpClient
from tests.unit.scrape_exchange_youtube_test import FakeResponse
from tests.unit.scrape_exchange_youtube_test import channel_payload
from tests.unit.scrape_exchange_youtube_test import video_payload


VIDEO_ID: str = 'dQw4w9WgXcQ'
MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
ASSET_ID: UUID = UUID('22222222-2222-2222-2222-222222222222')
CHANNEL_ID: str = 'UC22BdTgxefuvUivrjesETjg'
POD_CHANNEL_ID: UUID = UUID('44444444-4444-4444-4444-444444444444')
CONTENT_URL: str = (
    f'{DEFAULT_API_URL}/api/v1/data/content/youtube/video/{VIDEO_ID}'
)
MARKER_KEY: str = f'lazy404:{VIDEO_ID}'


class FakeRedis:
    '''
    Minimal async Redis stand-in supporting get, set(nx, ex) and delete.
    '''

    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key: str) -> object | None:
        return self.data.get(key)

    async def set(
        self,
        key: str,
        value: object,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttls[key] = ex
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


def scrape_row() -> IndexRow:
    return IndexRow(
        doc_id=decode_video_id(VIDEO_ID),
        asset_id=str(video_asset_id(VIDEO_ID)),
        publisher_asset_id=VIDEO_ID,
        origin=str(ORIGIN_SCRAPE_EXCHANGE),
        source_table='scrape',
    )


def content_node(
    username: str = 'drand',
    schema_username: str = 'boinko',
    data_url: str | None = None,
    last_modified_timestamp: object = None,
) -> dict[str, object]:
    return {
        'item_id': 'item-1',
        'username': username,
        'schema_username': schema_username,
        'platform': 'youtube',
        'entity': 'video',
        'version': '0.0.2',
        'platform_content_id': VIDEO_ID,
        'platform_creator_id': CHANNEL_ID,
        'data_url': data_url,
        'created_timestamp': '2024-01-02T03:04:05Z',
        'last_modified_timestamp': last_modified_timestamp,
    }


def content_response(*nodes: dict[str, object]) -> FakeResponse:
    return FakeResponse(
        body={
            'total_count': len(nodes),
            'edges': [
                {'cursor': f'c{index}', 'node': node}
                for index, node in enumerate(nodes)
            ],
            'page_info': {'has_next_page': False, 'end_cursor': None},
        }
    )


class ByotubeDetailTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.now: list[float] = [1000.0]
        self.row: IndexRow = scrape_row()

    def _make_service(
        self,
        http_client: FakeHttpClient,
        cache: FakeRedis | None = None,
        store: object | None = None,
    ):
        cache = cache if cache is not None else FakeRedis()
        store = store if store is not None else FakeRedis()
        queue = Mock()
        queue.put = AsyncMock()
        client = ScrapeExchangeYouTubeClient(client=http_client)
        service = DetailService(
            client,
            cache,
            store,
            queue,
            ttl=60,
            lazy_delete_after=3600,
            clock=lambda: self.now[0],
        )
        return service, cache, store, queue, client

    async def test_cache_hit_no_fetch(self) -> None:
        asset = payload_to_asset(video_payload())
        cache = FakeRedis()
        await cache.set(
            detail_cache_key(UUID(self.row.asset_id)),
            asset.model_dump_json(),
            ex=60,
        )
        http_client = FakeHttpClient()
        service, _, _, queue, _ = self._make_service(
            http_client, cache=cache
        )

        result = await service.scrape_asset(self.row)

        self.assertIsNotNone(result)
        self.assertEqual(result.asset_id, asset.asset_id)
        self.assertEqual(result.title, asset.title)
        self.assertEqual(http_client.gets, [])
        self.assertEqual(http_client.posts, [])
        queue.put.assert_not_awaited()

    async def test_picks_drand_record(self) -> None:
        http_client = FakeHttpClient()
        other_url: str = 'https://data.example/other.json'
        older_url: str = 'https://data.example/older.json'
        drand_url: str = 'https://data.example/drand.json'
        other_payload = video_payload()
        other_payload['title'] = 'Other title'
        older_payload = video_payload()
        older_payload['title'] = 'Older drand title'
        drand_payload = video_payload()
        drand_payload['title'] = 'Drand title'
        http_client.get_responses[CONTENT_URL] = content_response(
            content_node('other', 'boinko', other_url, 100),
            content_node('drand', 'boinko', older_url, 200),
            content_node('drand', 'boinko', drand_url, 300),
        )
        http_client.get_responses[other_url] = FakeResponse(
            body=other_payload
        )
        http_client.get_responses[older_url] = FakeResponse(
            body=older_payload
        )
        http_client.get_responses[drand_url] = FakeResponse(
            body=drand_payload
        )
        service, cache, _, queue, _ = self._make_service(http_client)

        asset = await service.scrape_asset(self.row)

        self.assertIsNotNone(asset)
        self.assertEqual(asset.title, 'Drand title')
        self.assertEqual(
            http_client.gets, [CONTENT_URL, drand_url]
        )
        self.assertIn(
            detail_cache_key(UUID(self.row.asset_id)), cache.data
        )
        queue.put.assert_not_awaited()

    async def test_single_404_no_lazy_delete(self) -> None:
        http_client = FakeHttpClient()
        http_client.get_responses[CONTENT_URL] = FakeResponse(
            status_code=404, text='not found'
        )
        service, _, store, queue, _ = self._make_service(http_client)

        result = await service.scrape_asset(self.row)

        self.assertIsNone(result)
        self.assertIsNotNone(await store.get(MARKER_KEY))
        queue.put.assert_not_awaited()

    async def test_second_404_after_window_enqueues(self) -> None:
        http_client = FakeHttpClient()
        http_client.get_responses[CONTENT_URL] = FakeResponse(
            status_code=404, text='not found'
        )
        service, _, store, queue, _ = self._make_service(http_client)

        self.assertIsNone(await service.scrape_asset(self.row))
        queue.put.assert_not_awaited()

        self.now[0] += 3601
        self.assertIsNone(await service.scrape_asset(self.row))

        queue.put.assert_awaited_once()
        req = queue.put.await_args.args[0]
        self.assertEqual(req.op, WriteOp.SCRAPE_LAZY_DELETE)
        self.assertEqual(req.video_id, VIDEO_ID)
        self.assertIsNone(await store.get(MARKER_KEY))

    async def test_second_404_inside_window_no_enqueue(self) -> None:
        http_client = FakeHttpClient()
        http_client.get_responses[CONTENT_URL] = FakeResponse(
            status_code=404, text='not found'
        )
        service, _, store, queue, _ = self._make_service(http_client)

        self.assertIsNone(await service.scrape_asset(self.row))
        self.now[0] += 1800
        self.assertIsNone(await service.scrape_asset(self.row))

        queue.put.assert_not_awaited()
        self.assertIsNotNone(await store.get(MARKER_KEY))

    async def test_no_drand_node_counts_as_404(self) -> None:
        http_client = FakeHttpClient()
        other_url: str = 'https://data.example/other.json'
        http_client.get_responses[CONTENT_URL] = content_response(
            content_node('other', 'boinko', other_url, 100)
        )
        http_client.get_responses[other_url] = FakeResponse(
            body=video_payload()
        )
        service, _, store, queue, _ = self._make_service(http_client)

        result = await service.scrape_asset(self.row)

        self.assertIsNone(result)
        self.assertEqual(http_client.gets, [CONTENT_URL])
        self.assertIsNotNone(await store.get(MARKER_KEY))
        queue.put.assert_not_awaited()

    async def test_429_and_5xx_not_counted_as_404(self) -> None:
        for status in (429, 500, 503):
            http_client = FakeHttpClient()
            http_client.get_responses[CONTENT_URL] = FakeResponse(
                status_code=status, text='failure'
            )
            service, _, store, queue, _ = self._make_service(http_client)

            with self.assertRaises(DetailUnavailable):
                await service.scrape_asset(self.row)

            self.assertIsNone(await store.get(MARKER_KEY))
            queue.put.assert_not_awaited()

    async def test_data_url_failure_unavailable(self) -> None:
        http_client = FakeHttpClient()
        data_url: str = 'https://data.example/fail.json'
        http_client.get_responses[CONTENT_URL] = content_response(
            content_node('drand', 'boinko', data_url, 100)
        )
        http_client.get_responses[data_url] = FakeResponse(
            status_code=500, text='failed'
        )
        service, _, store, queue, _ = self._make_service(http_client)

        with self.assertRaises(DetailUnavailable):
            await service.scrape_asset(self.row)

        self.assertIsNone(await store.get(MARKER_KEY))
        queue.put.assert_not_awaited()

    async def test_channel_fetch_cached(self) -> None:
        http_client = FakeHttpClient()
        data_url: str = 'https://data.example/channel.json'
        http_client.post_responses.append(
            content_response(
                content_node('drand', 'boinko', data_url, 100)
            )
        )
        http_client.get_responses[data_url] = FakeResponse(
            body=channel_payload()
        )
        service, cache, _, _, _ = self._make_service(http_client)

        channel = await service.scrape_channel(CHANNEL_ID)

        self.assertIsNotNone(channel)
        self.assertEqual(channel.title, 'Test Channel')
        self.assertEqual(len(http_client.posts), 1)
        body = http_client.posts[0][1]
        self.assertEqual(body.get('username'), 'drand')
        self.assertEqual(body.get('entity'), 'channel')
        self.assertEqual(body.get('platform_content_id'), CHANNEL_ID)
        self.assertEqual(body.get('schema_username'), 'boinko')
        self.assertEqual(body.get('version'), '0.0.2')
        self.assertIn(f'detail:channel:{CHANNEL_ID}', cache.data)

        again = await service.scrape_channel(CHANNEL_ID)

        self.assertIsNotNone(again)
        self.assertEqual(again.title, 'Test Channel')
        self.assertEqual(len(http_client.posts), 1)
        self.assertEqual(http_client.gets, [data_url])

    async def test_pod_asset_cached(self) -> None:
        asset = payload_to_asset(video_payload())
        row = IndexRow(
            doc_id=1,
            asset_id=str(ASSET_ID),
            origin=str(MEMBER_ID),
            publisher_asset_id=VIDEO_ID,
            source_table='pod',
        )
        http_client = FakeHttpClient()
        service, cache, _, _, _ = self._make_service(http_client)
        service.pod_secret = Mock()

        mocked = AsyncMock(return_value=asset)
        with patch(
            'byotubesvr.catalogue.detail.query_pod_asset', new=mocked
        ):
            first = await service.pod_asset(row)
            second = await service.pod_asset(row)

        self.assertIsNotNone(first)
        self.assertEqual(first.asset_id, asset.asset_id)
        self.assertEqual(second, first)
        mocked.assert_awaited_once_with(
            MEMBER_ID, ASSET_ID, 'public_assets', service.pod_secret
        )
        self.assertIn(detail_cache_key(ASSET_ID), cache.data)

    async def test_pod_channel_cached(self) -> None:
        channel = channel_payload_to_channel(channel_payload())
        http_client = FakeHttpClient()
        service, cache, _, _, _ = self._make_service(http_client)
        service.pod_secret = Mock()

        mocked = AsyncMock(return_value=channel)
        with patch(
            'byotubesvr.catalogue.detail.query_pod_channel', new=mocked
        ):
            first = await service.pod_channel(MEMBER_ID, POD_CHANNEL_ID)
            second = await service.pod_channel(MEMBER_ID, POD_CHANNEL_ID)

        self.assertIsNotNone(first)
        self.assertEqual(first.title, channel.title)
        self.assertEqual(second, first)
        mocked.assert_awaited_once_with(
            MEMBER_ID, POD_CHANNEL_ID, service.pod_secret
        )
        self.assertIn(
            f'detail:pod_channel:{MEMBER_ID}:{POD_CHANNEL_ID}', cache.data
        )

    async def test_query_pod_channel_calls_data_api(self) -> None:
        channel = channel_payload_to_channel(channel_payload())
        resp = Mock()
        resp.status_code = 200
        resp.json.return_value = {
            'total_count': 1,
            'edges': [
                {
                    'cursor': 'c0',
                    'node': channel.model_dump(mode='json'),
                }
            ],
        }
        secret = Mock()
        secret.service_id = 123
        secret.network = 'byoda.net'
        call = AsyncMock(return_value=resp)
        with patch(
            'byotubesvr.catalogue.detail.DataApiClient.call', new=call
        ):
            result = await query_pod_channel(
                MEMBER_ID, POD_CHANNEL_ID, secret
            )

        self.assertIsNotNone(result)
        self.assertEqual(result.title, channel.title)
        kwargs = call.await_args.kwargs
        self.assertEqual(kwargs['action'], DataRequestType.QUERY)
        self.assertEqual(kwargs['first'], 1)
        self.assertEqual(
            kwargs['data_filter'], {'channel_id': {'eq': POD_CHANNEL_ID}}
        )
        self.assertEqual(call.await_args.args[1], 'channels')

    async def test_query_pod_channel_failures(self) -> None:
        secret = Mock()
        secret.service_id = 123
        secret.network = 'byoda.net'

        for status, expected in ((404, None), (503, DetailUnavailable)):
            resp = Mock()
            resp.status_code = status
            call = AsyncMock(return_value=resp)
            with patch(
                'byotubesvr.catalogue.detail.DataApiClient.call', new=call
            ):
                if expected is None:
                    result = await query_pod_channel(
                        MEMBER_ID, POD_CHANNEL_ID, secret
                    )
                    self.assertIsNone(result)
                else:
                    with self.assertRaises(DetailUnavailable):
                        await query_pod_channel(
                            MEMBER_ID, POD_CHANNEL_ID, secret
                        )

    async def test_query_pod_asset_calls_data_api(self) -> None:
        asset = payload_to_asset(video_payload())
        resp = Mock()
        resp.status_code = 200
        resp.json.return_value = {
            'total_count': 1,
            'edges': [
                {
                    'cursor': 'c0',
                    'node': asset.model_dump(mode='json'),
                }
            ],
        }
        secret = Mock()
        secret.service_id = 123
        secret.network = 'byoda.net'
        call = AsyncMock(return_value=resp)
        with patch(
            'byotubesvr.catalogue.detail.DataApiClient.call', new=call
        ):
            result = await query_pod_asset(
                MEMBER_ID, ASSET_ID, 'public_assets', secret
            )

        self.assertIsNotNone(result)
        self.assertEqual(result.asset_id, asset.asset_id)
        kwargs = call.await_args.kwargs
        self.assertEqual(kwargs['action'], DataRequestType.QUERY)
        self.assertEqual(kwargs['first'], 1)
        self.assertEqual(
            kwargs['data_filter'], {'asset_id': {'eq': ASSET_ID}}
        )

    async def _query_with(self, call: AsyncMock) -> Asset | None:
        secret = Mock()
        secret.service_id = 123
        secret.network = 'byoda.net'
        with patch(
            'byotubesvr.catalogue.detail.DataApiClient.call', new=call
        ):
            return await query_pod_asset(
                MEMBER_ID, ASSET_ID, 'public_assets', secret
            )

    async def test_pod_failures_unavailable_not_missing(self) -> None:
        resp = Mock()
        resp.status_code = 503
        with self.assertRaises(DetailUnavailable):
            await self._query_with(AsyncMock(return_value=resp))
        with self.assertRaises(DetailUnavailable):
            await self._query_with(
                AsyncMock(side_effect=TimeoutError('pod down'))
            )

        row = IndexRow(
            doc_id=1,
            asset_id=str(ASSET_ID),
            origin=str(MEMBER_ID),
            publisher_asset_id=VIDEO_ID,
            source_table='pod',
        )
        service, cache, _, _, _ = self._make_service(FakeHttpClient())
        service.pod_secret = Mock()
        with patch(
            'byotubesvr.catalogue.detail.query_pod_asset',
            new=AsyncMock(side_effect=DetailUnavailable('pod down')),
        ):
            with self.assertRaises(DetailUnavailable):
                await service.pod_asset(row)
        self.assertNotIn(detail_cache_key(ASSET_ID), cache.data)

    async def test_query_pod_asset_404_returns_none(self) -> None:
        resp = Mock()
        resp.status_code = 404
        secret = Mock()
        secret.service_id = 123
        secret.network = 'byoda.net'
        call = AsyncMock(return_value=resp)
        with patch(
            'byotubesvr.catalogue.detail.DataApiClient.call', new=call
        ):
            result = await query_pod_asset(
                MEMBER_ID, ASSET_ID, 'public_assets', secret
            )

        self.assertIsNone(result)

    async def test_lazy404_marker_persists_in_store(self) -> None:
        store = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        try:
            await store.flushdb()
            http_client = FakeHttpClient()
            http_client.get_responses[CONTENT_URL] = FakeResponse(
                status_code=404, text='not found'
            )
            service, _, _, _, _ = self._make_service(
                http_client, store=store
            )

            result = await service.scrape_asset(self.row)

            self.assertIsNone(result)
            value = await store.get(MARKER_KEY)
            self.assertIsNotNone(value)
            self.assertEqual(float(value), 1000.0)
            self.assertGreater(await store.ttl(MARKER_KEY), 0)
        finally:
            await store.flushdb()
            await store.aclose()


if __name__ == '__main__':
    unittest.main()
