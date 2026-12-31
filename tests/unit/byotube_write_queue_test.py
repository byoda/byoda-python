#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube catalogue write queue and dispatch.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import unittest

from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch
from uuid import UUID
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import TimeoutError as RedisTimeoutError

from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import scrape_source_key
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.write_queue import REFRESH_BACKOFF_MS
from byotubesvr.catalogue.write_queue import REFRESH_INTERVAL_MS
from byotubesvr.catalogue.write_queue import REFRESH_MAX_FAILURES
from byotubesvr.catalogue.write_queue import BackfillSpec
from byotubesvr.catalogue.write_queue import WriteOp
from byotubesvr.catalogue.write_queue import WriteQueue
from byotubesvr.catalogue.write_queue import WriteRequest
from byotubesvr.catalogue.write_queue import dispatch

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import restart_dragonfly_store


VIDEO_ID: str = 'dQw4w9WgXcQ'
MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
ASSET_ID: UUID = UUID('22222222-2222-2222-2222-222222222222')


def make_row() -> IndexRow:
    return IndexRow(
        doc_id=decode_video_id(VIDEO_ID),
        title='a title',
        source_table=SourceTable.SCRAPE.value,
        source_key=scrape_source_key(VIDEO_ID),
        asset_id=str(video_asset_id(VIDEO_ID)),
        origin=str(ORIGIN_SCRAPE_EXCHANGE),
        publisher_asset_id=VIDEO_ID,
        version_ts=100,
    )


async def wait_until(predicate, timeout: float = 2.0) -> None:
    deadline: float = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError('condition not met within timeout')
        await asyncio.sleep(0.02)


class ByotubeWriteQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix: str = uuid4().hex
        self.stream: str = f'test:index-writes:{suffix}'
        self.group: str = f'test-index-writer-{suffix}'
        self.queue: WriteQueue | None = None
        self.raw: Redis | None = None
        self.tasks: list[asyncio.Task] = []

    async def _setup_queue(self) -> None:
        self.queue = await WriteQueue.setup(
            dragonfly_store_url(), stream=self.stream, group=self.group
        )
        self.raw = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )

    async def asyncTearDown(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.queue is not None:
            await self.queue.close()
        if self.raw is not None:
            await self.raw.aclose()

    async def test_put_consume_ack(self) -> None:
        await self._setup_queue()
        received: list[WriteRequest] = []
        handled = asyncio.Event()

        async def handler(req: WriteRequest) -> None:
            received.append(req)
            handled.set()

        req = WriteRequest(op=WriteOp.SCRAPE_LAZY_DELETE, video_id=VIDEO_ID)
        await self.queue.put(req)

        self.tasks.append(asyncio.create_task(
            self.queue.consume(handler, 'test-consumer')
        ))

        await asyncio.wait_for(handled.wait(), timeout=2.0)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].op, WriteOp.SCRAPE_LAZY_DELETE)
        self.assertEqual(received[0].video_id, VIDEO_ID)

        async def acked() -> bool:
            pending: dict[str, Any] = await self.raw.xpending(
                self.stream, self.group
            )
            return pending['pending'] == 0

        await wait_until(acked)

    async def test_handler_failure_not_acked(self) -> None:
        await self._setup_queue()
        deliveries: list[WriteRequest] = []
        first_failed = asyncio.Event()
        second_delivered = asyncio.Event()
        pending_ids: list[str] = []

        async def handler(req: WriteRequest) -> None:
            deliveries.append(req)
            if len(deliveries) == 1:
                first_failed.set()
                raise RuntimeError('transient failure')
            pending_ids.extend(
                await self.raw.xpending_range(
                    self.stream, self.group, '-', '+', 10
                )
            )
            second_delivered.set()

        req = WriteRequest(op=WriteOp.SCRAPE_LAZY_DELETE, video_id=VIDEO_ID)
        await self.queue.put(req)

        self.tasks.append(asyncio.create_task(
            self.queue.consume(
                handler, 'test-consumer', reclaim_idle_ms=200
            )
        ))

        await asyncio.wait_for(first_failed.wait(), timeout=2.0)

        async def first_pending() -> list[Any]:
            return await self.raw.xpending_range(
                self.stream, self.group, '-', '+', 10
            )

        await wait_until(
            lambda: self._nonempty(first_pending)
        )
        first_ids: list[dict] = await first_pending()
        self.assertEqual(len(first_ids), 1)
        original_id: str = first_ids[0]['message_id']

        # The same entry is redelivered and then acked within 2 s
        await asyncio.wait_for(second_delivered.wait(), timeout=2.0)
        self.assertEqual(len(deliveries), 2)
        self.assertEqual(deliveries[0].video_id, VIDEO_ID)
        self.assertEqual(deliveries[1].video_id, VIDEO_ID)
        self.assertEqual(len(pending_ids), 1)
        self.assertEqual(pending_ids[0]['message_id'], original_id)
        self.assertEqual(await self.raw.xlen(self.stream), 1)

        async def acked() -> bool:
            pending: dict[str, Any] = await self.raw.xpending(
                self.stream, self.group
            )
            return pending['pending'] == 0

        await wait_until(acked)

    async def test_permanent_failure_dropped(self) -> None:
        await self._setup_queue()
        handled: list[WriteRequest] = []
        good_handled = asyncio.Event()

        async def handler(req: WriteRequest) -> None:
            if req.video_id == 'bad':
                raise ValueError('can never succeed')
            handled.append(req)
            good_handled.set()

        # A malformed entry, one the handler rejects permanently, then a
        # good one: the first two are acked and dropped, the third runs
        await self.raw.xadd(self.stream, {'req': '{"op": "nope"}'})
        await self.queue.put(
            WriteRequest(op=WriteOp.SCRAPE_LAZY_DELETE, video_id='bad')
        )
        await self.queue.put(
            WriteRequest(op=WriteOp.SCRAPE_LAZY_DELETE, video_id=VIDEO_ID)
        )

        self.tasks.append(asyncio.create_task(
            self.queue.consume(
                handler, 'test-consumer', reclaim_idle_ms=200
            )
        ))

        await asyncio.wait_for(good_handled.wait(), timeout=2.0)

        async def acked() -> bool:
            pending: dict[str, Any] = await self.raw.xpending(
                self.stream, self.group
            )
            return pending['pending'] == 0

        await wait_until(acked)
        await asyncio.sleep(0.5)
        self.assertEqual([r.video_id for r in handled], [VIDEO_ID])

    async def test_dispatch_routes_each_op(self) -> None:
        writer = Mock()
        writer.upsert_pod = AsyncMock()
        writer.pod_unavailable = AsyncMock()
        writer.pod_removed = AsyncMock()
        writer.pod_refresh_ok = AsyncMock()
        writer.pod_refresh_failed = AsyncMock()
        writer.lazy_delete_scrape = AsyncMock()
        start_backfill = Mock()

        row = make_row()

        await dispatch(
            writer,
            WriteRequest(op=WriteOp.POD_UPSERT, row=row),
            start_backfill,
        )
        writer.upsert_pod.assert_awaited_once_with(row)

        await dispatch(
            writer,
            WriteRequest(
                op=WriteOp.POD_UNAVAILABLE,
                member_id=MEMBER_ID,
                asset_id=ASSET_ID,
                version_ts=150,
            ),
            start_backfill,
        )
        writer.pod_unavailable.assert_awaited_once_with(
            MEMBER_ID, ASSET_ID, 150
        )

        await dispatch(
            writer,
            WriteRequest(
                op=WriteOp.POD_REMOVED,
                member_id=MEMBER_ID,
                asset_id=ASSET_ID,
            ),
            start_backfill,
        )
        writer.pod_removed.assert_awaited_once_with(MEMBER_ID, ASSET_ID)

        await dispatch(
            writer,
            WriteRequest(
                op=WriteOp.POD_REFRESH_OK,
                member_id=MEMBER_ID,
                asset_id=ASSET_ID,
                row=row,
            ),
            start_backfill,
        )
        writer.pod_refresh_ok.assert_awaited_once_with(
            MEMBER_ID, ASSET_ID, row, REFRESH_INTERVAL_MS
        )

        await dispatch(
            writer,
            WriteRequest(
                op=WriteOp.POD_REFRESH_FAILED,
                member_id=MEMBER_ID,
                asset_id=ASSET_ID,
            ),
            start_backfill,
        )
        writer.pod_refresh_failed.assert_awaited_once_with(
            MEMBER_ID,
            ASSET_ID,
            REFRESH_MAX_FAILURES,
            REFRESH_BACKOFF_MS,
        )
        self.assertEqual(REFRESH_INTERVAL_MS, 3_600_000)
        self.assertEqual(REFRESH_MAX_FAILURES, 24)
        self.assertEqual(REFRESH_BACKOFF_MS, 3_600_000)

        await dispatch(
            writer,
            WriteRequest(
                op=WriteOp.SCRAPE_LAZY_DELETE, video_id=VIDEO_ID
            ),
            start_backfill,
        )
        writer.lazy_delete_scrape.assert_awaited_once_with(VIDEO_ID)

        spec = BackfillSpec(run_name='2026')
        await dispatch(
            writer,
            WriteRequest(op=WriteOp.BACKFILL_START, backfill=spec),
            start_backfill,
        )
        start_backfill.assert_called_once_with(spec)

        with self.assertRaises(ValueError):
            await dispatch(
                writer,
                WriteRequest(
                    op=WriteOp.POD_UNAVAILABLE, member_id=MEMBER_ID
                ),
                start_backfill,
            )

    async def test_queue_survives_restart(self) -> None:
        await self._setup_queue()
        req = WriteRequest(
            op=WriteOp.SCRAPE_LAZY_DELETE, video_id=VIDEO_ID
        )
        await self.queue.put(req)
        await self.queue.close()

        restart_dragonfly_store()

        self.queue = await WriteQueue.setup(
            dragonfly_store_url(), stream=self.stream, group=self.group
        )
        received: list[WriteRequest] = []
        handled = asyncio.Event()

        async def handler(request: WriteRequest) -> None:
            received.append(request)
            handled.set()

        self.tasks.append(asyncio.create_task(
            self.queue.consume(handler, 'test-consumer')
        ))

        await asyncio.wait_for(handled.wait(), timeout=2.0)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].op, WriteOp.SCRAPE_LAZY_DELETE)
        self.assertEqual(received[0].video_id, VIDEO_ID)

        async def acked() -> bool:
            pending: dict[str, Any] = await self.raw.xpending(
                self.stream, self.group
            )
            return pending['pending'] == 0

        await wait_until(acked)

    async def test_read_timeouts_back_off(self) -> None:
        await self._setup_queue()
        real_xreadgroup = self.queue._client.xreadgroup
        calls: list[int] = []
        # Reads 1-7 time out, read 8 succeeds, reads 9 and 10 time out
        failing_calls: set[int] = {1, 2, 3, 4, 5, 6, 7, 9, 10}

        async def flaky_xreadgroup(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) in failing_calls:
                raise RedisTimeoutError(
                    'Timeout reading from dragonfly-store:6379'
                )
            return await real_xreadgroup(*args, **kwargs)

        self.queue._client.xreadgroup = flaky_xreadgroup
        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)
            await asyncio.sleep(0)

        received: list[WriteRequest] = []
        handled = asyncio.Event()

        async def handler(request: WriteRequest) -> None:
            received.append(request)
            handled.set()

        await self.queue.put(WriteRequest(
            op=WriteOp.SCRAPE_LAZY_DELETE, video_id=VIDEO_ID
        ))
        with patch('byotubesvr.catalogue.write_queue.sleep', fake_sleep):
            self.tasks.append(asyncio.create_task(
                self.queue.consume(handler, 'test-consumer')
            ))
            await asyncio.wait_for(handled.wait(), timeout=2.0)

            async def all_failures_seen() -> bool:
                return len(waits) >= 9

            await wait_until(all_failures_seen, timeout=5.0)

        self.assertEqual(waits, [1, 2, 4, 8, 16, 30, 30, 1, 2])
        self.assertEqual(received[0].video_id, VIDEO_ID)

    @staticmethod
    async def _nonempty(fetcher) -> bool:
        return len(await fetcher()) > 0


class IndexWriterSweepTest(unittest.IsolatedAsyncioTestCase):
    async def test_sweep_failure_keeps_looping(self) -> None:
        from byotubesvr import index_writer

        writer = Mock()
        writer.sweep_dedup = AsyncMock(
            side_effect=[RuntimeError('boom'), 1, asyncio.CancelledError]
        )
        original: int = index_writer.SWEEP_INTERVAL_SECONDS
        index_writer.SWEEP_INTERVAL_SECONDS = 0
        try:
            with self.assertRaises(asyncio.CancelledError):
                await index_writer.sweep_loop(writer)
        finally:
            index_writer.SWEEP_INTERVAL_SECONDS = original
        self.assertEqual(writer.sweep_dedup.await_count, 3)


if __name__ == '__main__':
    unittest.main()
