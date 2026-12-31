#!/usr/bin/python3

'''
Worker that discovers service members and enqueues their pod updates

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import os
import sys

from uuid import UUID
from random import shuffle
from logging import Logger
from logging import getLogger

from anyio import run
from anyio import sleep
from anyio import create_task_group
from anyio import CancelScope
from anyio.abc import TaskGroup

from prometheus_client import start_http_server
from prometheus_client import Counter
from prometheus_client import Gauge

from byoda.datamodel.network import Network
from byoda.datamodel.service import Service
from byoda.datamodel.schema import Schema
from byoda.datamodel.config import ServerConfig

from byoda.datastore.memberdb import MemberDb

from byoda.storage.filestorage import FileStorage

from byoda.util.updates_listener import UpdateListenerService

from byoda.util.paths import Paths

from byoda.servers.service_server import ServiceServer

from byoda.util.test_tooling import is_test_uuid

from byoda.util.logger import Logger as ByodaLogger

from byoda import config

from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.write_queue import WriteQueue

ASSET_CLASS: str = 'public_assets'

PROMETHEUS_EXPORTER_PORT: int = 5000

# Only assets newer than this will be stored in the index
MAX_ASSET_AGE: int = 2 * 365 * 24 * 60 * 60

# How often to discover the current list of service members
DISCOVERY_INTERVAL_SECONDS: int = 60

_LOGGER: Logger = getLogger(__name__)


async def _run_listener(
    listener: UpdateListenerService, cancel_scope: CancelScope,
    member_id: UUID, members_seen: dict[UUID, UpdateListenerService],
    cancel_scopes: dict[UUID, CancelScope]
) -> None:
    '''
    Sync a member's assets, then listen for updates, under the member's
    own cancel scope. A failing pod only ends its own listener; the member
    is forgotten so the next discovery cycle retries it.
    '''

    try:
        with cancel_scope:
            await listener.get_all_data()
            await listener.get_updates()
    except Exception as exc:
        _LOGGER.info(
            'Listener for member ended',
            extra={'remote_member_id': member_id, 'exception': str(exc)}
        )
    finally:
        if cancel_scopes.get(member_id) is cancel_scope:
            cancel_scopes.pop(member_id, None)
            members_seen.pop(member_id, None)


async def main() -> None:
    service: Service
    server: ServiceServer

    service, server = await setup_server()

    log_data: dict[str, any] = {'service_id': service.service_id}

    _LOGGER.debug('Starting service worker for service ID', extra=log_data)

    member_db: MemberDb = server.member_db
    queue: WriteQueue = server.write_queue
    categories: CategoryDictionary = server.category_dictionary
    members_seen: dict[UUID, UpdateListenerService] = {}
    cancel_scopes: dict[UUID, CancelScope] = {}

    async with create_task_group() as task_group:
        while True:
            log_data['members_seen'] = len(members_seen)
            _LOGGER.debug('Discovering members', extra=log_data)
            try:
                await reconcile_member_listeners(
                    member_db, members_seen, service, ASSET_CLASS,
                    queue, categories, task_group, cancel_scopes
                )
            except Exception as exc:
                _LOGGER.debug(
                    'Got exception', extra=log_data | {
                        'exception': str(exc)
                    }
                )

            _LOGGER.debug(
                'Sleeping', extra=log_data | {
                    'wait_time': DISCOVERY_INTERVAL_SECONDS
                }
            )
            await sleep(DISCOVERY_INTERVAL_SECONDS)


async def reconcile_member_listeners(
        member_db: MemberDb, members_seen: dict[UUID, UpdateListenerService],
        service: Service, asset_class_name: str, queue: WriteQueue,
        categories: CategoryDictionary, task_group: TaskGroup,
        cancel_scopes: dict[UUID, CancelScope] | None = None) -> None:
    '''
    Sets up asset sync and listener for members not seen before and
    cancels listeners of members that are no longer returned.

    This function updates the 'members_seen' parameter

    :param member_db: read-only member database
    :param members_seen: members that we are already listening to
    :param service: the service for which to listen to updates to
    :param asset_class_name: the data class to listen for updates to
    :param queue: the index-writes queue
    :param categories: the category dictionary
    :param task_group: the anyio task group to use for the listeners
    :param cancel_scopes: cancel scopes for the running listeners
    :return: (none)
    '''

    if cancel_scopes is None:
        cancel_scopes = {}

    member_ids: list[UUID] = await member_db.get_members()

    log_data: dict[str, any] = {
        'asset_class': asset_class_name,
        'service_id': service.service_id,
        'member_count': len(member_ids),
        'members_seen': len(members_seen)
    }

    _LOGGER.debug('Reconciling member listeners', extra=log_data)

    metrics: dict[str, Counter | Gauge] = config.metrics or {}
    if 'svc_updates_total_members' in metrics:
        metrics['svc_updates_total_members'].set(len(member_ids))

    active_members: set[UUID] = set(member_ids)
    stale_members: list[UUID] = [
        m_id for m_id in members_seen if m_id not in active_members
    ]
    for stale_id in stale_members:
        members_seen.pop(stale_id, None)
        scope: CancelScope | None = cancel_scopes.pop(stale_id, None)
        if scope is not None:
            scope.cancel()
        _LOGGER.debug(
            'Cancelled listener for member no longer returned',
            extra=log_data | {'remote_member_id': stale_id}
        )

    unseen_members: list[UUID] = [
        m_id for m_id in member_ids
        if m_id not in members_seen and not is_test_uuid(m_id)
    ]
    shuffle(unseen_members)
    log_data['members_not_yet_seen'] = len(unseen_members)

    if 'svc_updates_unseen_members' in metrics:
        metrics['svc_updates_unseen_members'].set(len(unseen_members))

    network: Network = service.network
    member_id: UUID
    for member_id in unseen_members:
        log_data['remote_member_id'] = member_id
        _LOGGER.debug('Adding new member to list of members', extra=log_data)

        listener: UpdateListenerService = await UpdateListenerService.setup(
            asset_class_name, service.service_id, member_id,
            network.name, service.tls_secret, queue, categories,
            max_asset_age=MAX_ASSET_AGE
        )

        _LOGGER.debug(
            'Initiating sync and listener for member', extra=log_data
        )
        scope = CancelScope()
        members_seen[member_id] = listener
        cancel_scopes[member_id] = scope
        task_group.start_soon(
            _run_listener, listener, scope, member_id, members_seen,
            cancel_scopes
        )
        if 'svc_updates_total_members' in metrics:
            metrics['svc_updates_total_members'].inc()


async def setup_server() -> tuple[Service, ServiceServer]:
    server_config = ServerConfig('svcserver', is_worker=True)
    server_config.logfile = '/var/log/byoda/worker-16384-assets-updates.log'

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

    service: Service = server.service

    if not await service.paths.service_file_exists(service.service_id):
        await service.download_schema(save=True)

    await server.load_schema(verify_contract_signatures=False)
    schema: Schema = service.schema
    schema.get_data_classes(with_pubsub=False)
    schema.generate_data_models('svcserver/codegen', datamodels_only=True)

    keys: dict[str, any] = server_config.server_config
    server.write_queue = await WriteQueue.setup(
        keys['dragonfly_store_url']
    )
    server.category_dictionary = await CategoryDictionary.setup(
        keys['dragonfly_store_url']
    )

    return service, server


def setup_exporter_metrics() -> None:
    existing: dict[str, Counter | Gauge] = config.metrics or {}
    if 'svc_updates_total_members' not in existing:
        existing['svc_updates_total_members'] = Gauge(
            'svc_updates_total_members', 'Number of members in MemberDB'
        )
    if 'svc_updates_unseen_members' not in existing:
        existing['svc_updates_unseen_members'] = Gauge(
            'svc_updates_unseen_members', 'Number of unseen members'
        )
    config.metrics = existing


if __name__ == '__main__':
    run(main)
