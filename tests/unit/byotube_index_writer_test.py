#!/usr/bin/env python3
'''
Unit tests for index-writer backfill run bookkeeping.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from datetime import datetime
from datetime import timezone
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

from redis.asyncio import Redis

from byotubesvr import index_writer
from byotubesvr.catalogue.backfill import BackfillStats
from byotubesvr.catalogue.write_queue import BackfillSpec

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import flush_dragonfly


SPEC: BackfillSpec = BackfillSpec(
    run_name='2026',
    published_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    published_to=datetime(2027, 1, 1, tzinfo=timezone.utc),
)


class IndexWriterBackfillRunTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        flush_dragonfly()
        self.store: Redis = Redis.from_url(
            dragonfly_store_url(), decode_responses=True
        )

    async def asyncTearDown(self) -> None:
        await self.store.aclose()

    async def _run(self, backfill_mock: AsyncMock) -> set[str]:
        running: set[str] = {SPEC.run_name}
        with patch.object(index_writer, 'backfill', backfill_mock):
            await index_writer._run_backfill(
                SPEC, Mock(), Mock(), self.store, '/archive', running
            )
        return running

    async def test_finished_run_clears_active(self) -> None:
        running: set[str] = await self._run(
            AsyncMock(return_value=BackfillStats())
        )
        self.assertEqual(running, set())
        self.assertIsNone(
            await self.store.hget(
                index_writer.ACTIVE_BACKFILLS_KEY, SPEC.run_name
            )
        )

    async def test_failed_run_resumed_on_restart(self) -> None:
        running: set[str] = await self._run(
            AsyncMock(side_effect=RuntimeError('manticore down'))
        )
        self.assertEqual(running, set())

        start_backfill: Mock = Mock()
        resumed: int = await index_writer.resume_backfills(
            self.store, start_backfill
        )
        self.assertEqual(resumed, 1)
        start_backfill.assert_called_once_with(SPEC)

    async def test_unreadable_active_entry_dropped(self) -> None:
        await self.store.hset(
            index_writer.ACTIVE_BACKFILLS_KEY, 'broken', '{"nope": 1}'
        )
        start_backfill: Mock = Mock()
        resumed: int = await index_writer.resume_backfills(
            self.store, start_backfill
        )
        self.assertEqual(resumed, 0)
        start_backfill.assert_not_called()
        self.assertEqual(
            await self.store.hgetall(index_writer.ACTIVE_BACKFILLS_KEY), {}
        )


if __name__ == '__main__':
    unittest.main()
