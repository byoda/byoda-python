#!/usr/bin/python3

'''
Worker that refreshes pod channel details into dragonfly-cache

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import sys

from logging import Logger
from logging import getLogger
from uuid import UUID

from anyio import run
from anyio import sleep

from prometheus_client import start_http_server
from prometheus_client import Counter
from prometheus_client import Gauge

from redis.asyncio import Redis

from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datamodel.config import ServerConfig

from byoda.storage.filestorage import FileStorage

from byoda.util.paths import Paths

from byoda.servers.service_server import ServiceServer

from byoda.util.logger import Logger as ByodaLogger

from byoda import config

from byotubesvr.catalogue.detail import DetailUnavailable
from byotubesvr.catalogue.detail import pod_channel_cache_key
from byotubesvr.catalogue.detail import query_pod_channel
from byotubesvr.catalogue.manticore import ManticoreClient
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.schema import TABLES

PROMETHEUS_EXPORTER_PORT: int = 5000

# How often to refresh every pod channel
REFRESH_INTERVAL_SECONDS: int = 3600

CHANNEL_CACHE_TTL_SECONDS: int = 3600

CHANNEL_QUERY_LIMIT: int = 10000

POD_CHANNELS_SQL: str = (
    f'SELECT origin, channel_id FROM {TABLES[SourceTable.POD]} '
    'WHERE deleted=0 '
    f'LIMIT {CHANNEL_QUERY_LIMIT} '
    f'OPTION max_matches={CHANNEL_QUERY_LIMIT}'
)

_LOGGER: Logger = getLogger(__name__)


async def channel_refresh_cycle(
    mc: ManticoreClient,
    cache: Redis,
    tls_secret: any,
) -> int:
    '''
    Read the pod rows from Manticore, query each distinct pod channel and
    store its detail in dragonfly-cache. Nothing is deleted.
    '''

    results: list[dict[str, any]] = await mc.sql(POD_CHANNELS_SQL)
    raw_rows: list[dict[str, any]] = (
        results[0].get('data', []) if results else []
    )

    pairs: list[tuple[UUID, UUID]] = []
    seen: set[tuple[UUID, UUID]] = set()
    for doc in raw_rows:
        origin_raw: object = doc.get('origin')
        channel_raw: object = doc.get('channel_id')
        if not channel_raw:
            continue
        try:
            member_id: UUID = UUID(str(origin_raw))
            channel_id: UUID = UUID(str(channel_raw))
        except (ValueError, TypeError, AttributeError):
            _LOGGER.debug(
                'Skipping pod channel row with invalid ids',
                extra={
                    'origin': str(origin_raw),
                    'channel_id': str(channel_raw),
                }
            )
            continue
        pair: tuple[UUID, UUID] = (member_id, channel_id)
        if pair in seen:
            continue
        seen.add(pair)
        pairs.append(pair)

    refreshed: int = 0
    for member_id, channel_id in pairs:
        log_data: dict[str, str] = {
            'member_id': str(member_id),
            'channel_id': str(channel_id),
        }
        try:
            channel = await query_pod_channel(
                member_id, channel_id, tls_secret
            )
        except DetailUnavailable as exc:
            _LOGGER.debug(
                'Pod channel unavailable',
                extra=log_data | {'exception': str(exc)}
            )
            continue
        except Exception as exc:
            _LOGGER.debug(
                'Pod channel query failed',
                extra=log_data | {'exception': str(exc)}
            )
            continue

        if channel is None:
            _LOGGER.debug(
                'Pod channel not found', extra=log_data
            )
            continue

        key: str = pod_channel_cache_key(member_id, channel_id)
        await cache.set(
            key,
            channel.model_dump_json(),
            ex=CHANNEL_CACHE_TTL_SECONDS,
        )
        refreshed += 1

    return refreshed


async def main() -> None:
    server: ServiceServer
    service: Service

    server = await setup_server()
    service = server.service

    log_data: dict[str, str | UUID | int | float] = {
        'service_id': service.service_id,
        'network': service.network.name
    }
    _LOGGER.debug('Starting channel refresh worker', extra=log_data)

    while True:
        try:
            await channel_refresh_cycle(
                server.manticore, server.cache, service.tls_secret
            )
        except Exception as exc:
            _LOGGER.debug(
                'Channel refresh cycle failed',
                extra=log_data | {'exception': str(exc)}
            )
        await sleep(REFRESH_INTERVAL_SECONDS)


async def setup_server() -> ServiceServer:
    server_config = ServerConfig('svcserver', is_worker=True)
    server_config.logfile = '/var/log/byoda/worker-16384-refresh-channels.log'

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

    setup_exporter_metrics()

    listen_port: int = os.environ.get(
        'WORKER_METRICS_PORT', PROMETHEUS_EXPORTER_PORT
    )
    start_http_server(listen_port)

    _LOGGER.debug(
        'Setup service server completed, now loading network secrets'
    )

    storage = FileStorage(server_config.server_config['root_dir'])
    await server.load_network_secrets(storage_driver=storage)

    _LOGGER.debug('Now loading service secrets')
    await server.load_secrets(
        password=server_config.server_config['private_key_password']
    )

    keys: dict[str, any] = server_config.server_config
    server.manticore = await ManticoreClient.setup(keys['manticore_url'])
    server.cache = Redis.from_url(
        keys['dragonfly_cache_url'], decode_responses=True
    )

    return server


def setup_exporter_metrics() -> None:
    existing: dict[str, Counter | Gauge] = config.metrics or {}
    if 'svc_channels_channels_refreshed' not in existing:
        existing['svc_channels_channels_refreshed'] = Counter(
            'svc_channels_channels_refreshed',
            'Number of channels fetched from pods'
        )
    if 'svc_channels_channels_fetched' not in existing:
        existing['svc_channels_channels_fetched'] = Counter(
            'svc_channels_channels_fetched',
            'Number of channels fetched from pods'
        )
    config.metrics = existing


if __name__ == '__main__':
    run(main)
