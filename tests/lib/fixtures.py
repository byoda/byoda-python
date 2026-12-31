"""Pod and authenticated caller fixtures for the upsert functional tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import partialmethod
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI, Request, WebSocket
import orjson

from byoda import config
from byoda.datamodel.account import Account
from byoda.datamodel.member import Member
from byoda.datamodel.service import Service
from byoda.datastore.data_store import DataStoreType
from byoda.datatypes import IdType
from byoda.servers.pod_server import PodServer
from byoda.util.fastapi import setup_api
from byoda.util.paths import Paths

from podserver.dependencies.pod_api_request_auth import (
    PodApiRequestAuth, PodApiWebSocketAuth,
)
from podserver.routers import account, accountdata, authtoken, member

from tests.lib.setup import mock_environment_vars, setup_account, setup_network

REMOTE_MEMBER_ID = UUID('f686a109-c1af-453d-8204-eace01b09103')
SERVICE_ID = 16384
SERVICE_CONTRACT = 'tests/collateral/upsert-test.json'


async def setup_upsert_pod(
    test_dir: str, store_type: DataStoreType, pubsub: bool,
    local_service_contract: str = SERVICE_CONTRACT,
) -> tuple[Account, FastAPI]:
    if store_type == DataStoreType.SQLITE:
        # mock_environment_vars normally starts a Postgres container.
        with patch(
            'tests.lib.setup.postgres_connection_string', return_value=''
        ):
            mock_environment_vars(test_dir)
    else:
        mock_environment_vars(test_dir)

    network_data = await setup_network(delete_tmp_dir=True)
    config.test_case = True if pubsub else 'TEST_CLIENT'
    config.disable_pubsub = not pubsub

    contract_version = orjson.loads(
        Path(local_service_contract).read_bytes()
    )['version']

    server = config.server
    if store_type == DataStoreType.SQLITE:
        server.db_connection_string = None

    # Set up local signing authorities so the fixture can join without a
    # running directory or service server.
    network = server.network
    await network.load_secrets()
    service = Service(service_id=SERVICE_ID, network=network)
    service_contract = service.paths.get(Paths.SERVICE_FILE)
    await server.local_storage.write(
        service_contract, Path(local_service_contract).read_bytes()
    )
    await service.examine_servicecontract(service_contract)
    await service.create_secrets(
        network.services_ca, local=True,
        password=network_data['private_key_password'],
    )
    await server.local_storage.write(
        service.paths.get(Paths.SERVICE_CA_CERTCHAIN_FILE),
        service.service_ca.certchain_as_pem().encode(),
    )
    network.services[SERVICE_ID] = service

    join = Account.join

    async def join_locally(account: Account, *args, **kwargs) -> Member:
        return await join(
            account, *args, **kwargs, members_ca=service.members_ca,
            with_reload=False,
        )

    with (
        patch.object(Account, 'join', join_locally),
        patch.object(Account, 'create_account_secret', partialmethod(
            Account.create_account_secret, accounts_ca=network.accounts_ca
        )),
        patch.object(Account, 'create_data_secret', partialmethod(
            Account.create_data_secret, accounts_ca=network.accounts_ca
        )),
        patch.object(Account, 'register'),
        patch.object(PodServer, 'get_registered_services'),
        patch.object(Member, 'update_registration'),
        patch.object(Member, 'create_angie_config'),
        patch('byoda.secrets.account_secret.TEMP_SSL_DIR', f'{test_dir}/ssl'),
        patch('byoda.secrets.member_secret.TEMP_SSL_DIR', f'{test_dir}/ssl'),
    ):
        pod_account = await setup_account(
            network_data, test_dir=test_dir, store_type=store_type,
            local_service_contract=local_service_contract, clean_pubsub=pubsub,
            service_id=SERVICE_ID, version=contract_version,
        )

    app = setup_api(
        'Byoda test pod', 'Server for testing pod APIs', 'v0.0.1',
        [account, member, authtoken, accountdata],
        lifespan=None, trace_server=config.trace_server,
    )
    for membership in pod_account.memberships.values():
        # Both fixture contracts use the same service ID and version.
        # Load the generated models for this pod even after another fixture.
        model_module = (
            f'podserver.codegen.pydantic_service_{membership.service_id}_'
            f'{membership.schema.version}'
        )
        sys.modules.pop(model_module, None)
        await membership.enable_data_apis(
            app, server.data_store, server.cache_store
        )

    return pod_account, app


@contextmanager
def as_caller(
    app: FastAPI, id_type: IdType, id: UUID | int,
) -> Iterator[None]:
    def set_identity[Auth: PodApiRequestAuth](auth: Auth) -> Auth:
        auth.id = id
        auth.id_type = id_type
        auth.service_id = id if id_type == IdType.SERVICE else SERVICE_ID
        if id_type == IdType.MEMBER:
            auth.member_id = id
        auth.is_authenticated = True

        # The fixture supplies the authenticated identity. Request review
        # still calls the real authorization logic.
        async def authenticate_data_request(service_id: int) -> None:
            if service_id != auth.service_id:
                raise ValueError(f'Caller is outside service {service_id}')

        auth.authenticate_data_request = authenticate_data_request
        return auth

    def request_auth(request: Request) -> PodApiRequestAuth:
        return set_identity(PodApiRequestAuth(
            request, None, None, None, None, None
        ))

    def websocket_auth(websocket: WebSocket) -> PodApiWebSocketAuth:
        return set_identity(PodApiWebSocketAuth(
            websocket, None, None, None, None, None
        ))

    overrides = {
        PodApiRequestAuth: request_auth,
        PodApiWebSocketAuth: websocket_auth,
    }
    previous = {
        dependency: app.dependency_overrides[dependency]
        for dependency in overrides
        if dependency in app.dependency_overrides
    }
    app.dependency_overrides.update(overrides)
    try:
        yield
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)
        app.dependency_overrides.update(previous)
