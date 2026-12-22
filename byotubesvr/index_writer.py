#!/usr/bin/python3

'''
The single writer process for the BYO.Tube catalogue index.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import logging

from logging import Logger
from logging import getLogger

import anyio

from anyio import create_task_group
from anyio import sleep

from prometheus_client import start_http_server

from redis.asyncio import Redis

from byoda.datamodel.config import ServerConfig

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

        def start_backfill(spec: BackfillSpec) -> None:
            # TODO Task 11b: start the backfill as a task in this
            # process, ignoring a repeated request for a run that is
            # still going.
            _LOGGER.info(
                'Ignoring backfill request',
                extra={'run_name': spec.run_name},
            )

        async def handle(req: WriteRequest) -> None:
            await dispatch(writer, req, start_backfill)

        async with create_task_group() as task_group:
            task_group.start_soon(
                queue.consume, handle, 'index-writer'
            )
            task_group.start_soon(sweep_loop, writer)
            task_group.start_soon(consumer.run)

            # TODO Task 11b: schedule the weekly gap fill and run
            # backfills started by BACKFILL_START in this process.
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
