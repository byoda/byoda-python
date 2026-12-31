#!/usr/bin/env python3
'''
Unit tests for the scrape.exchange message stream consumer.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import inspect
import json
import time
import unittest

from contextlib import suppress
from typing import Any
from typing import Callable
from unittest.mock import AsyncMock
from unittest.mock import Mock
from uuid import UUID
from uuid import uuid4

from prometheus_client import REGISTRY

from redis.asyncio import Redis

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.identity import encode_video_id
from byotubesvr.catalogue.scrape_mapper import RejectCause
from byotubesvr.catalogue.scrape_stream import ScrapeStreamConsumer
from byotubesvr.catalogue.writer import WriteStats

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.unit.scrape_exchange_youtube_test import video_payload


DEFAULT_VIDEO_ID: str = 'dQw4w9WgXcQ'


async def wait_until(predicate: Callable[[], Any],
                     timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline: float = loop.time() + timeout
    while True:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        if loop.time() >= deadline:
            raise AssertionError('condition not met within timeout')
        await asyncio.sleep(0.01)


def metric_value(name: str, labels: dict[str, str] | None = None) -> float:
    value: float | None = REGISTRY.get_sample_value(name, labels)
    return value if value is not None else 0.0


def make_payload(video_id: str) -> dict[str, Any]:
    payload: dict[str, Any] = video_payload()
    payload['video_id'] = video_id
    payload['url'] = f'https://www.youtube.com/watch?v={video_id}'
    payload['embed_url'] = f'https://www.youtube.com/embed/{video_id}'
    return payload


def make_event(
    payload: dict[str, Any] | None = None,
    *,
    video_id: str = DEFAULT_VIDEO_ID,
    publish_type: str = 'create',
    username: str = 'drand',
) -> dict[str, Any]:
    if payload is None:
        payload = make_payload(video_id)
    content_id: str = str(payload['video_id'])
    return {
        'request_id': str(uuid4()),
        'channel': (
            f'publish_payload:{username};youtube;video;UC;topic;'
            f'{content_id}'
        ),
        'subscription_type': 'payload',
        'data': {
            'username': username,
            'platform': 'youtube',
            'entity': 'video',
            'platform_creator_id': payload.get('channel_id'),
            'platform_topic_id': None,
            'platform_content_id': content_id,
            'item_id': str(uuid4()),
            'publish_type': publish_type,
            'data_url': None,
            'data': None if publish_type == 'delete' else payload,
        },
    }


class FakeStreamServer:
    '''
    Local websockets server that records subscriptions and sends payload
    events with a 10 s per-message timeout, closing with code 1013 when
    the client does not read fast enough.
    '''

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.subscribe_messages: list[dict[str, Any]] = []
        self.connections: int = 0
        self.subscribe_count: int = 0
        self.closed_1013: bool = False
        self.subscribe_event: asyncio.Event = asyncio.Event()
        self.on_subscribe: Callable[..., Any] | None = None
        self.url: str = ''
        self._server: Any = None
        self._websockets: list[Any] = []

    async def start(self) -> None:
        self._server = await serve(
            self._handler, '127.0.0.1', 0, max_queue=128
        )
        port: int = self._server.sockets[0].getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'

    async def stop(self) -> None:
        for websocket in self._websockets:
            with suppress(Exception):
                await websocket.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handler(self, websocket: Any) -> None:
        self.connections += 1
        self._websockets.append(websocket)
        try:
            async for raw in websocket:
                message: dict[str, Any] = json.loads(raw)
                self.received.append(message)
                if message.get('command') != 'subscribe':
                    continue

                self.subscribe_messages.append(message)
                self.subscribe_count += 1
                await self.send(websocket, {
                    'request_id': message.get('request_id'),
                    'success': True,
                    'command': 'subscribe',
                    'channel': (
                        'publish_payload:drand;youtube;video;UC;topic;'
                        f'{DEFAULT_VIDEO_ID}'
                    ),
                    'message': 'subscribed',
                })
                self.subscribe_event.set()
                if self.on_subscribe is not None:
                    result = self.on_subscribe(
                        self, websocket, self.subscribe_count
                    )
                    if inspect.isawaitable(result):
                        await result
        except ConnectionClosed:
            pass

    async def send(self, websocket: Any, message: dict[str, Any]) -> None:
        try:
            await asyncio.wait_for(
                websocket.send(json.dumps(message)), 10
            )
        except TimeoutError:
            self.closed_1013 = True
            with suppress(Exception):
                await websocket.close(code=1013, reason='slow consumer')
            raise

    async def send_latest(self, message: dict[str, Any]) -> None:
        await self.send(self._websockets[-1], message)


class ByotubeScrapeStreamTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.server: FakeStreamServer = FakeStreamServer()
        await self.server.start()
        self.tasks: list[asyncio.Task] = []

    async def asyncTearDown(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with suppress(asyncio.CancelledError):
                await task
        await self.server.stop()

    def make_writer(self) -> Mock:
        writer: Mock = Mock()
        writer.upsert_scrape = AsyncMock(return_value=WriteStats())
        writer.delete_scrape = AsyncMock(return_value=None)
        return writer

    def make_categories(self) -> Mock:
        categories: Mock = Mock(spec=CategoryDictionary)
        categories.ids_for = AsyncMock(return_value=[])
        return categories

    def make_consumer(
        self,
        writer: Mock,
        categories: Mock,
        store: Any,
        *,
        batch_size: int = 500,
        flush_interval: float = 0.05,
    ) -> ScrapeStreamConsumer:
        consumer = ScrapeStreamConsumer(
            self.server.url,
            writer,
            categories,
            store,
            batch_size=batch_size,
            flush_interval=flush_interval,
            reconnect_min=0.05,
            reconnect_max=0.2,
        )
        self.tasks.append(asyncio.create_task(consumer.run()))
        return consumer

    async def test_subscribes_with_drand_filter(self) -> None:
        self.make_consumer(
            self.make_writer(), self.make_categories(), AsyncMock()
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        self.assertEqual(len(self.server.received), 1)
        message: dict[str, Any] = self.server.received[0]
        request_id: str = message['request_id']
        UUID(request_id)
        self.assertEqual(message, {
            'request_id': request_id,
            'command': 'subscribe',
            'subscription_type': 'payload',
            'username': 'drand',
            'platform': 'youtube',
            'entity': 'video',
        })

    async def test_payload_events_batched(self) -> None:
        writer: Mock = self.make_writer()
        self.make_consumer(
            writer,
            self.make_categories(),
            AsyncMock(),
            batch_size=500,
            flush_interval=1.0,
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        for index in range(1200):
            await self.server.send_latest(
                make_event(video_id=encode_video_id(index + 1))
            )
            if index % 50 == 49:
                await asyncio.sleep(0)

        await wait_until(
            lambda: sum(
                len(call.args[0])
                for call in writer.upsert_scrape.await_args_list
            ) >= 1200,
            timeout=10.0,
        )

        self.assertEqual(writer.upsert_scrape.await_count, 3)
        sizes: list[int] = [
            len(call.args[0])
            for call in writer.upsert_scrape.await_args_list
        ]
        self.assertEqual(sizes, [500, 500, 200])

    async def test_delete_event_calls_delete_scrape(self) -> None:
        writer: Mock = self.make_writer()
        self.make_consumer(
            writer, self.make_categories(), AsyncMock()
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        before_ms: int = int(time.time() * 1000)
        await self.server.send_latest(
            make_event(
                video_id=DEFAULT_VIDEO_ID, publish_type='delete'
            )
        )
        await wait_until(
            lambda: writer.delete_scrape.await_count == 1, timeout=2.0
        )

        video_id: str = writer.delete_scrape.await_args.args[0]
        event_ts_ms: int = writer.delete_scrape.await_args.args[1]
        self.assertEqual(video_id, DEFAULT_VIDEO_ID)
        self.assertLessEqual(abs(event_ts_ms - before_ms), 1000)
        self.assertEqual(writer.upsert_scrape.await_count, 0)

    async def test_invalid_delete_id_rejected_not_stuck(self) -> None:
        writer: Mock = self.make_writer()
        self.make_consumer(
            writer, self.make_categories(), AsyncMock()
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        before: float = metric_value(
            'scrape_stream_rejected_total', {'cause': 'invalid_video_id'}
        )
        for bad_id in ('not-a-video-id!', None):
            await self.server.send_latest(
                make_event(video_id=bad_id, publish_type='delete')
            )
        await self.server.send_latest(
            make_event(
                video_id=DEFAULT_VIDEO_ID, publish_type='delete'
            )
        )
        await wait_until(
            lambda: writer.delete_scrape.await_count == 1, timeout=2.0
        )
        self.assertEqual(
            writer.delete_scrape.await_args.args[0], DEFAULT_VIDEO_ID
        )
        self.assertEqual(
            metric_value(
                'scrape_stream_rejected_total',
                {'cause': 'invalid_video_id'},
            ) - before,
            2,
        )

    async def test_foreign_uploader_dropped(self) -> None:
        writer: Mock = self.make_writer()
        self.make_consumer(
            writer, self.make_categories(), AsyncMock()
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        before: float = metric_value(
            'scrape_stream_foreign_total'
        )
        await self.server.send_latest(
            make_event(video_id=DEFAULT_VIDEO_ID, username='other')
        )
        await wait_until(
            lambda: metric_value(
                'scrape_stream_foreign_total'
            ) - before >= 1,
            timeout=2.0,
        )
        await asyncio.sleep(0.2)

        self.assertEqual(writer.upsert_scrape.await_count, 0)
        self.assertEqual(writer.delete_scrape.await_count, 0)
        self.assertEqual(
            metric_value('scrape_stream_foreign_total') - before, 1
        )

    async def test_rejected_payload_counted_not_fatal(self) -> None:
        writer: Mock = self.make_writer()
        self.make_consumer(
            writer, self.make_categories(), AsyncMock()
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        labels: dict[str, str] = {
            'cause': RejectCause.MISSING_FIELD.value
        }
        before: float = metric_value(
            'scrape_stream_rejected_total', labels
        )

        bad_payload: dict[str, Any] = make_payload(
            encode_video_id(10)
        )
        del bad_payload['title']
        await self.server.send_latest(
            make_event(payload=bad_payload)
        )

        null_event: dict[str, Any] = make_event(
            payload=make_payload(encode_video_id(11)),
            publish_type='update',
        )
        null_event['data']['data'] = None
        await self.server.send_latest(null_event)

        good_id: str = encode_video_id(12)
        await self.server.send_latest(
            make_event(payload=make_payload(good_id))
        )

        await wait_until(
            lambda: sum(
                len(call.args[0])
                for call in writer.upsert_scrape.await_args_list
            ) >= 1,
            timeout=2.0,
        )

        rows: list[Any] = [
            row
            for call in writer.upsert_scrape.await_args_list
            for row in call.args[0]
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].publisher_asset_id, good_id)
        self.assertEqual(
            metric_value('scrape_stream_rejected_total', labels)
            - before,
            2,
        )

    async def test_reconnect_records_outage(self) -> None:
        store: Redis = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )
        try:
            await store.delete('ingest:outages')

            async def close_first(
                server: FakeStreamServer,
                websocket: Any,
                subscribe_count: int,
            ) -> None:
                if subscribe_count == 1:
                    await websocket.close(code=1000)

            self.server.on_subscribe = close_first
            self.make_consumer(
                self.make_writer(),
                self.make_categories(),
                store,
            )

            async def outage_recorded() -> bool:
                if self.server.subscribe_count < 2:
                    return False
                return await store.llen('ingest:outages') >= 1

            await wait_until(outage_recorded, timeout=5.0)

            entries: list[str] = await store.lrange(
                'ingest:outages', 0, -1
            )
            self.assertEqual(len(entries), 1)
            record: dict[str, Any] = json.loads(entries[0])
            self.assertIsInstance(record['start_ms'], int)
            self.assertIsInstance(record['end_ms'], int)
            self.assertLessEqual(record['start_ms'], record['end_ms'])
            self.assertGreaterEqual(self.server.subscribe_count, 2)
            self.assertEqual(len(self.server.subscribe_messages), 2)
        finally:
            await store.aclose()

    async def test_slow_writer_does_not_block_receive(self) -> None:
        writer: Mock = self.make_writer()
        completed_rows: int = 0

        async def slow_upsert(rows: list[Any]) -> None:
            nonlocal completed_rows
            await asyncio.sleep(2.0)
            completed_rows += len(rows)

        writer.upsert_scrape = AsyncMock(side_effect=slow_upsert)
        self.make_consumer(
            writer,
            self.make_categories(),
            AsyncMock(),
            batch_size=500,
            flush_interval=0.05,
        )
        await asyncio.wait_for(
            self.server.subscribe_event.wait(), timeout=2.0
        )

        events: list[dict[str, Any]] = [
            make_event(video_id=encode_video_id(1000 + index))
            for index in range(300)
        ]
        for event in events:
            await self.server.send_latest(event)
            await asyncio.sleep(0.5 / 300)

        await wait_until(
            lambda: completed_rows >= 300, timeout=10.0
        )
        self.assertEqual(completed_rows, 300)
        self.assertFalse(self.server.closed_1013)


if __name__ == '__main__':
    unittest.main()
