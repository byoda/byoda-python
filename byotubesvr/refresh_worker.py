#!/usr/bin/python3

'''
Worker that refreshes pod rows that are due for verification

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import sys
import time

from collections.abc import Callable
from logging import Logger
from logging import getLogger
from uuid import UUID

from anyio import run
from anyio import sleep

from prometheus_client import start_http_server
from prometheus_client import Counter
from prometheus_client import Gauge

from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datamodel.schema import Schema
from byoda.datamodel.config import ServerConfig

from byoda.storage.filestorage import FileStorage

from byoda.util.paths import Paths

from byoda.servers.service_server import ServiceServer

from byoda.util.logger import Logger as ByodaLogger

from byoda import config

from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.detail import DetailUnavailable
from byotubesvr.catalogue.detail import query_pod_asset
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.pod_mapper import pod_node_to_row
from byotubesvr.catalogue.queries import due_pod_rows_query
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.write_queue import WriteOp
from byotubesvr.catalogue.write_queue import WriteQueue
from byotubesvr.catalogue.write_queue import WriteRequest

ASSET_CLASS: str = 'public_assets'

PROMETHEUS_EXPORTER_PORT: int = 5010

REFRESH_BATCH_SIZE: int = 100

# Do not re-send a row whose bookkeeping has not been advanced yet
REFRESH_SKIP_SECONDS: int = 300

IDLE_SLEEP_SECONDS: int = 30

_LOGGER: Logger = getLogger(__name__)


def _now_ms() -> int:
    '''
    Return the current time in milliseconds since the epoch.
    '''

    return int(time.time() * 1000)


async def refresh_cycle(
    mc: ManticoreClient,
    queue: WriteQueue,
    categories: CategoryDictionary,
    tls_secret: any,
    recently_sent: dict[int, float] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    '''
    Run one refresh pass: query due pod rows, re-query each pod and put
    the outcome on the index-writes queue.
    '''

    if recently_sent is None:
        recently_sent = {}

    rows: list[IndexRow] = await due_pod_rows_query(
        mc, _now_ms(), REFRESH_BATCH_SIZE
    )

    now_seconds: float = clock()
    for doc_id, sent_at in list(recently_sent.items()):
        if now_seconds - sent_at >= REFRESH_SKIP_SECONDS:
            del recently_sent[doc_id]

    sent: int = 0
    for row in rows:
        if row.doc_id in recently_sent:
            continue

        member_id: UUID = UUID(row.origin)
        asset_id: UUID = UUID(row.asset_id)
        log_data: dict[str, any] = {
            'member_id': str(member_id),
            'asset_id': str(asset_id),
            'doc_id': row.doc_id,
        }

        request: WriteRequest
        try:
            asset = await query_pod_asset(
                member_id, asset_id, ASSET_CLASS, tls_secret
            )
        except DetailUnavailable as exc:
            _LOGGER.debug(
                'Pod asset refresh failed',
                extra=log_data | {'exception': str(exc)}
            )
            request = WriteRequest(
                op=WriteOp.POD_REFRESH_FAILED,
                member_id=member_id,
                asset_id=asset_id,
            )
        except Exception as exc:
            _LOGGER.debug(
                'Pod asset refresh failed',
                extra=log_data | {'exception': str(exc)}
            )
            request = WriteRequest(
                op=WriteOp.POD_REFRESH_FAILED,
                member_id=member_id,
                asset_id=asset_id,
            )
        else:
            if asset is None:
                _LOGGER.debug(
                    'Pod asset no longer present', extra=log_data
                )
                request = WriteRequest(
                    op=WriteOp.POD_REMOVED,
                    member_id=member_id,
                    asset_id=asset_id,
                )
            else:
                observed_ms: int = _now_ms()
                try:
                    mapped: IndexRow = await pod_node_to_row(
                        member_id,
                        asset.model_dump(mode='json'),
                        categories,
                        observed_ms,
                    )
                except Exception as exc:
                    _LOGGER.debug(
                        'Pod asset mapping failed',
                        extra=log_data | {'exception': str(exc)}
                    )
                    request = WriteRequest(
                        op=WriteOp.POD_REFRESH_FAILED,
                        member_id=member_id,
                        asset_id=asset_id,
                    )
                else:
                    request = WriteRequest(
                        op=WriteOp.POD_REFRESH_OK,
                        member_id=member_id,
                        asset_id=asset_id,
                        row=mapped,
                    )

        try:
            await queue.put(request)
        except Exception as exc:
            _LOGGER.debug(
                'Failed to enqueue refresh result',
                extra=log_data | {'exception': str(exc)}
            )
            continue

        recently_sent[row.doc_id] = now_seconds
        sent += 1

    return sent


async def main() -> None:
    '''
    Refresh pod rows that are due for verification.
    '''

    service: Service
    server: ServiceServer

    service, server = await setup_server()

    log_data: dict[str, any] = {
        'service_id': service.service_id,
    }
    _LOGGER.debug('Starting service refresh worker', extra=log_data)

    recently_sent: dict[int, float] = {}
    while True:
        sent: int = 0
        try:
            sent = await refresh_cycle(
                server.manticore,
                server.write_queue,
                server.category_dictionary,
                service.tls_secret,
                recently_sent,
            )
        except Exception as exc:
            _LOGGER.debug(
                'Refresh cycle failed',
                extra=log_data | {'exception': str(exc)}
            )

        if not sent:
            _LOGGER.debug('No pod rows due for refresh', extra=log_data)
            await sleep(IDLE_SLEEP_SECONDS)


async def setup_server() -> tuple[Service, ServiceServer]:
    server_config = ServerConfig('svcserver', is_worker=True)
    # HACK: hardcoded location of logfile
    server_config.logfile = '/var/log/byoda/worker-16384-refresh-assets.log'
    verbose: bool = \
        not server_config.debug and server_config.loglevel == 'INFO'

    global _LOGGER
    _LOGGER = ByodaLogger.getLogger(
        sys.argv[0], json_out=True,
        debug=server_config.debug, verbose=verbose,
        logfile=server_config.logfile, loglevel=server_config.loglevel
    )

    network = Network(
        server_config.server_config, server_config.app_config
    )
    network.paths = Paths(
        network=network.name,
        root_directory=server_config.server_config['root_dir']
    )
    server: ServiceServer = await ServiceServer.setup(network, server_config)
    config.server = server

    listen_port: int = os.environ.get(
        'WORKER_METRICS_PORT', PROMETHEUS_EXPORTER_PORT
    )
    setup_exporter_metrics()
    start_http_server(listen_port)

    _LOGGER.debug(
        'Setup refresh worker completed, now loading network secrets'
    )

    storage = FileStorage(server_config.server_config['root_dir'])
    await server.load_network_secrets(storage_driver=storage)

    _LOGGER.debug('Now loading service secrets')
    await server.load_secrets(
        password=server_config.server_config['private_key_password']
    )

    service: Service = server.service

    if not await service.paths.service_file_exists(service.service_id):
        await service.download_schema(save=True)

    await server.load_schema(verify_contract_signatures=False)
    schema: Schema = service.schema
    schema.get_data_classes(with_pubsub=False)
    schema.generate_data_models('svcserver/codegen', datamodels_only=True)

    keys: dict[str, any] = server_config.server_config
    server.manticore = await ManticoreClient.setup(keys['manticore_url'])
    server.write_queue = await WriteQueue.setup(
        keys['dragonfly_store_url']
    )
    server.category_dictionary = await CategoryDictionary.setup(
        keys['dragonfly_store_url']
    )

    return service, server


def setup_exporter_metrics() -> None:
    existing: dict[str, Counter | Gauge] = config.metrics or {}
    if 'svc_refresh_assets_runs' not in existing:
        existing['svc_refresh_assets_runs'] = Counter(
            'svc_refresh_assets_runs',
            'number of times the refresh asset procedure has run'
        )
    if 'svc_refresh_assets_failures' not in existing:
        existing['svc_refresh_assets_failures'] = Counter(
            'svc_refresh_assets_failures',
            'Number of times we failed to refresh an asset',
            ['member_id']
        )
    config.metrics = existing


if __name__ == '__main__':
    run(main)
