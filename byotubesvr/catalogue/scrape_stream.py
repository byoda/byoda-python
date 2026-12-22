'''
Consumer for the scrape.exchange payload message stream

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import json
import time

from collections import deque
from collections.abc import Awaitable
from collections.abc import Callable
from itertools import islice
from logging import Logger
from logging import getLogger
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from prometheus_client import Counter

from redis.asyncio import Redis

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .categories import CategoryDictionary
from .identity import InvalidVideoId
from .identity import decode_video_id
from .scrape_mapper import RejectCause
from .scrape_mapper import RejectedPayload
from .scrape_mapper import payload_to_row
from .writer import CatalogueWriter


OUTAGES_KEY: str = 'ingest:outages'
MESSAGES_PATH: str = '/api/v1/messages'

SCRAPE_STREAM_REJECTED = Counter(
    'scrape_stream_rejected',
    'scrape.exchange payload events rejected by reason',
    ['cause'],
)
SCRAPE_STREAM_FOREIGN = Counter(
    'scrape_stream_foreign',
    'scrape.exchange payload events from another uploader',
)

_LOGGER: Logger = getLogger(__name__)


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


class _SubscribeFailed(Exception):
    pass


def _websocket_url(base_url: str) -> str:
    '''
    Map the configured http(s) base URL to its websocket messages URL.
    '''

    parts = urlsplit(base_url.rstrip('/'))
    scheme: str = parts.scheme.lower()
    if scheme == 'https':
        scheme = 'wss'
    elif scheme == 'http':
        scheme = 'ws'
    path: str = parts.path.rstrip('/') + MESSAGES_PATH
    return parts._replace(scheme=scheme, path=path).geturl()


class ScrapeStreamConsumer:
    '''
    Subscribe to scrape.exchange payload events for drand.

    The receive task parses messages and buffers payload events. The flush
    task maps buffered events to index rows and writes them through the
    shared CatalogueWriter in order, preserving deletes against the rows
    collected before them.
    '''

    def __init__(
        self,
        url: str,
        writer: CatalogueWriter,
        categories: CategoryDictionary,
        store: Redis,
        batch_size: int = 500,
        flush_interval: float = 1.0,
        *,
        reconnect_min: float = 1.0,
        reconnect_max: float = 60.0,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self._ws_url: str = _websocket_url(url)
        self._writer: CatalogueWriter = writer
        self._categories: CategoryDictionary = categories
        self._store: Redis = store
        self._batch_size: int = batch_size
        self._flush_interval: float = flush_interval
        self._reconnect_min: float = reconnect_min
        self._reconnect_max: float = reconnect_max
        self._clock: Callable[[], int] = (
            clock if clock is not None else _default_clock_ms
        )

        self._buffer: deque[tuple[dict[str, Any], int]] = deque()
        self._wakeup: asyncio.Event = asyncio.Event()
        self._reconnect_delay: float = reconnect_min
        self._outage_start_ms: int | None = None
        self._connection_subscribed: bool = False

    def _now_ms(self) -> int:
        return self._clock()

    async def run(self) -> None:
        '''
        Run the receive and flush tasks until cancelled.
        '''

        async with asyncio.TaskGroup() as task_group:
            task_group.create_task(self._receive_loop())
            task_group.create_task(self._flush_loop())

    async def _receive_loop(self) -> None:
        while True:
            try:
                await self._consume_connection()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning(
                    'scrape.exchange stream connection failed',
                    extra={'exception': str(exc)},
                )

            delay: float = self._reconnect_delay
            await asyncio.sleep(delay)
            self._reconnect_delay = min(
                self._reconnect_delay * 2, self._reconnect_max
            )

    async def _consume_connection(self) -> None:
        self._connection_subscribed = False
        try:
            async with connect(self._ws_url) as websocket:
                await websocket.send(json.dumps({
                    'request_id': str(uuid4()),
                    'command': 'subscribe',
                    'subscription_type': 'payload',
                    'username': 'drand',
                    'platform': 'youtube',
                    'entity': 'video',
                }))

                async for raw in websocket:
                    await self._handle_message(raw)
        except ConnectionClosed as exc:
            _LOGGER.info(
                'scrape.exchange stream disconnected',
                extra={'exception': str(exc)},
            )
        finally:
            if (
                self._connection_subscribed
                and self._outage_start_ms is None
            ):
                self._outage_start_ms = self._now_ms()

    async def _handle_message(self, raw: str | bytes) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='replace')
        try:
            message: Any = json.loads(raw)
        except ValueError:
            _LOGGER.warning('Ignoring non-JSON stream message')
            return
        if not isinstance(message, dict):
            return

        event: Any = message.get('data')
        if isinstance(event, dict):
            self._handle_event(event)
            return

        # Not a payload event: the subscribe response or another frame
        if message.get('success') is False:
            _LOGGER.warning(
                'scrape.exchange subscription refused',
                extra={'message': message.get('message')},
            )
            raise _SubscribeFailed(str(message.get('message') or ''))
        if message.get('success') is True:
            await self._mark_subscribed()

    def _handle_event(self, event: dict[str, Any]) -> None:
        if event.get('username') != 'drand':
            SCRAPE_STREAM_FOREIGN.inc()
            return
        self._buffer.append((event, self._now_ms()))
        self._wakeup.set()

    async def _mark_subscribed(self) -> None:
        if self._connection_subscribed:
            return
        self._connection_subscribed = True
        self._reconnect_delay = self._reconnect_min
        if self._outage_start_ms is not None:
            start_ms: int = self._outage_start_ms
            end_ms: int = self._now_ms()
            self._outage_start_ms = None
            await self._record_outage(start_ms, end_ms)

    async def _record_outage(self, start_ms: int, end_ms: int) -> None:
        try:
            await self._store.rpush(
                OUTAGES_KEY,
                json.dumps({
                    'start_ms': start_ms,
                    'end_ms': end_ms,
                }),
            )
        except Exception as exc:
            _LOGGER.exception(
                'Failed to record scrape.exchange outage',
                extra={'exception': str(exc)},
            )
            if self._outage_start_ms is None:
                self._outage_start_ms = start_ms

    async def _flush_loop(self) -> None:
        last_flush: float = monotonic()
        while True:
            if not self._buffer:
                await self._wakeup.wait()
                self._wakeup.clear()
                continue

            if len(self._buffer) < self._batch_size:
                remaining: float = (
                    self._flush_interval - (monotonic() - last_flush)
                )
                if remaining > 0:
                    try:
                        await asyncio.wait_for(
                            self._wakeup.wait(), remaining
                        )
                    except TimeoutError:
                        pass
                    self._wakeup.clear()
                    continue

            await self._flush_batch()
            last_flush = monotonic()

    async def _flush_batch(self) -> None:
        snapshot: list[tuple[dict[str, Any], int]] = list(
            islice(self._buffer, 0, self._batch_size)
        )
        if not snapshot:
            return

        rows: list[Any] = []
        for event, receive_ms in snapshot:
            publish_type: Any = event.get('publish_type')
            if publish_type == 'delete':
                if rows:
                    await self._write_rows(rows)
                    rows = []
                video_id: Any = event.get('platform_content_id')
                try:
                    decode_video_id(video_id)
                except (InvalidVideoId, TypeError):
                    # Retrying could never succeed and would block the
                    # stream: count it and move on
                    SCRAPE_STREAM_REJECTED.labels(
                        cause=RejectCause.INVALID_VIDEO_ID.value
                    ).inc()
                    continue

                async def delete(
                    video_id: Any = video_id, receive_ms: int = receive_ms
                ) -> None:
                    await self._writer.delete_scrape(video_id, receive_ms)

                await self._retry('delete_scrape', delete)
                continue

            inner: Any = event.get('data')
            if inner is None:
                SCRAPE_STREAM_REJECTED.labels(
                    cause=RejectCause.MISSING_FIELD.value
                ).inc()
                continue

            try:
                row = await payload_to_row(
                    inner, self._categories, receive_ms
                )
            except RejectedPayload as exc:
                SCRAPE_STREAM_REJECTED.labels(
                    cause=exc.cause.value
                ).inc()
                continue

            rows.append(row)
            if len(rows) >= self._batch_size:
                await self._write_rows(rows)
                rows = []

        if rows:
            await self._write_rows(rows)

        for _ in range(len(snapshot)):
            self._buffer.popleft()

    async def _write_rows(self, rows: list[Any]) -> None:
        async def upsert() -> None:
            await self._writer.upsert_scrape(rows)

        await self._retry('upsert_scrape', upsert)

    async def _retry(
        self,
        action_name: str,
        action: Callable[[], Awaitable[None]],
    ) -> None:
        while True:
            try:
                await action()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.exception(
                    'scrape.exchange writer call failed',
                    extra={
                        'action': action_name,
                        'exception': str(exc),
                    },
                )
                await asyncio.sleep(1.0)
