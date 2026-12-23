#!/usr/bin/python3

'''
The single writer process for the BYO.Tube catalogue index.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import logging

from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from logging import Logger
from logging import getLogger
from typing import Any

import anyio

from anyio import create_task_group
from anyio import sleep

from prometheus_client import start_http_server

from redis.asyncio import Redis

from byoda.datamodel.config import ServerConfig

from .catalogue.backfill import WEEKLY_RUN_NAME
from .catalogue.backfill import backfill
from .catalogue.backfill import weekly_gap_fill
from .catalogue.categories import CategoryDictionary
from .catalogue.manticore import ManticoreClient
from .catalogue.scrape_stream import ScrapeStreamConsumer
from .catalogue.write_queue import BackfillSpec
from .catalogue.write_queue import WriteQueue
from .catalogue.write_queue import WriteRequest
from .catalogue.write_queue import dispatch
from .catalogue.writer import CatalogueWriter

PROMETHEUS_EXPORTER_PORT: int = 5000
SWEEP_INTERVAL_SECONDS: int = 600
WEEKLY_GAP_FILL_HOUR_UTC: int = 4

# Backfill runs that have started and not yet finished, by run name, with
# their BackfillSpec JSON, so a restarted index-writer resumes them
ACTIVE_BACKFILLS_KEY: str = 'backfill:active'

_LOGGER: Logger = getLogger(__name__)


async def sweep_loop(writer: CatalogueWriter) -> None:
    '''
    Reconcile deduplication flags every SWEEP_INTERVAL_SECONDS.
    '''

    while True:
        await sleep(SWEEP_INTERVAL_SECONDS)
        try:
            changed: int = await writer.sweep_dedup()
        except Exception as exc:
            # A failed sweep must not stop the queue consumer
            _LOGGER.exception(
                'Deduplication sweep failed',
                extra={'exception': str(exc)},
            )
            continue
        if changed:
            _LOGGER.info(
                'Deduplication sweep updated rows',
                extra={'changed': changed},
            )


async def weekly_gap_fill_loop(
    archive_dir: str,
    writer: CatalogueWriter,
    categories: CategoryDictionary,
    store: Redis,
    running: set[str],
) -> None:
    '''
    Run the weekly gap fill every day at 04:00 UTC.
    '''

    while True:
        now: datetime = datetime.now(timezone.utc)
        next_run: datetime = now.replace(
            hour=WEEKLY_GAP_FILL_HOUR_UTC,
            minute=0,
            second=0,
            microsecond=0,
        )
        if next_run <= now:
            next_run += timedelta(days=1)
        await sleep((next_run - now).total_seconds())
        if WEEKLY_RUN_NAME in running:
            _LOGGER.info('Weekly gap fill already running, skipping')
            continue
        running.add(WEEKLY_RUN_NAME)
        try:
            stats = await weekly_gap_fill(
                archive_dir, writer, categories, store
            )
        except Exception as exc:
            _LOGGER.exception(
                'Weekly gap fill failed',
                extra={'exception': str(exc)},
            )
            continue
        finally:
            running.discard(WEEKLY_RUN_NAME)
        _LOGGER.info(
            'Weekly gap fill finished',
            extra={
                'files_done': stats.files_done,
                'rows_written': stats.rows_written,
                'rows_stale': stats.rows_stale,
            },
        )


async def _run_backfill(
    spec: BackfillSpec,
    writer: CatalogueWriter,
    categories: CategoryDictionary,
    store: Redis,
    archive_dir: str,
    running: set[str],
) -> None:
    try:
        await store.hset(
            ACTIVE_BACKFILLS_KEY, spec.run_name, spec.model_dump_json()
        )
        stats = await backfill(
            archive_dir,
            writer,
            categories,
            store,
            run_name=spec.run_name,
            published_from=spec.published_from,
            published_to=spec.published_to,
            files=spec.files,
        )
        await store.hdel(ACTIVE_BACKFILLS_KEY, spec.run_name)
        _LOGGER.info(
            'Backfill run finished',
            extra={
                'run_name': spec.run_name,
                'files_done': stats.files_done,
                'rows_written': stats.rows_written,
                'rows_stale': stats.rows_stale,
            },
        )
    except Exception as exc:
        # The run stays in ACTIVE_BACKFILLS_KEY, so the next start of
        # index-writer resumes it from its checkpoints
        _LOGGER.exception(
            'Backfill run failed',
            extra={
                'run_name': spec.run_name,
                'exception': str(exc),
            },
        )
    finally:
        running.discard(spec.run_name)


def start_backfill_task(
    spec: BackfillSpec,
    task_group: Any,
    writer: CatalogueWriter,
    categories: CategoryDictionary,
    store: Redis,
    archive_dir: str,
    running: set[str],
) -> None:
    '''
    Start a backfill as a task in the index-writer task group.
    '''

    if spec.run_name in running:
        _LOGGER.info(
            'Ignoring backfill request for a running run',
            extra={'run_name': spec.run_name},
        )
        return

    running.add(spec.run_name)
    task_group.start_soon(
        _run_backfill,
        spec,
        writer,
        categories,
        store,
        archive_dir,
        running,
    )


async def resume_backfills(
    store: Redis, start_backfill: Callable[[BackfillSpec], None]
) -> int:
    '''
    Restart the backfill runs a previous index-writer left unfinished.
    '''

    active: dict = await store.hgetall(ACTIVE_BACKFILLS_KEY)
    resumed: int = 0
    for run_name, spec_json in sorted(active.items()):
        try:
            spec: BackfillSpec = BackfillSpec.model_validate_json(spec_json)
        except ValueError as exc:
            _LOGGER.error(
                'Dropping unreadable active backfill',
                extra={'run_name': run_name, 'exception': str(exc)},
            )
            await store.hdel(ACTIVE_BACKFILLS_KEY, run_name)
            continue
        _LOGGER.info(
            'Resuming backfill run', extra={'run_name': spec.run_name}
        )
        start_backfill(spec)
        resumed += 1
    return resumed


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )

    server_config: ServerConfig = ServerConfig(
        'svcserver', is_worker=True
    )
    keys: dict = server_config.server_config

    manticore: ManticoreClient = await ManticoreClient.setup(
        keys['manticore_url']
    )
    cache: Redis = Redis.from_url(
        keys['dragonfly_cache_url'], decode_responses=True
    )
    writer: CatalogueWriter = CatalogueWriter(manticore, cache)

    listen_port: int = (
        server_config.listen_port or PROMETHEUS_EXPORTER_PORT
    )
    start_http_server(listen_port)

    queue: WriteQueue | None = None
    store: Redis | None = None
    categories: CategoryDictionary | None = None

    try:
        await manticore.ensure_tables()
        await writer.load_pod_claims()
        store = Redis.from_url(
            keys['dragonfly_store_url'], decode_responses=True
        )
        categories = await CategoryDictionary.setup(
            keys['dragonfly_store_url']
        )
        queue = await WriteQueue.setup(
            keys['dragonfly_store_url']
        )
        consumer: ScrapeStreamConsumer = ScrapeStreamConsumer(
            keys['scrape_exchange_url'], writer, categories, store
        )
        archive_dir: str = keys['archive_dir']
        running_backfills: set[str] = set()

        async with create_task_group() as task_group:
            def start_backfill(spec: BackfillSpec) -> None:
                start_backfill_task(
                    spec,
                    task_group,
                    writer,
                    categories,
                    store,
                    archive_dir,
                    running_backfills,
                )

            async def handle(req: WriteRequest) -> None:
                await dispatch(writer, req, start_backfill)

            task_group.start_soon(
                queue.consume, handle, 'index-writer'
            )
            task_group.start_soon(sweep_loop, writer)
            task_group.start_soon(consumer.run)
            task_group.start_soon(
                weekly_gap_fill_loop,
                archive_dir,
                writer,
                categories,
                store,
                running_backfills,
            )
            await resume_backfills(store, start_backfill)
    finally:
        if queue is not None:
            await queue.close()
        if categories is not None:
            await categories.close()
        if store is not None:
            await store.aclose()
        await manticore.close()
        await cache.aclose()


if __name__ == '__main__':
    anyio.run(main)
