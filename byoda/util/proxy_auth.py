'''
Authentication of the reverse proxy to the pod.

The reverse proxy terminates TLS and tells us, using HTTP headers, which client
certificate was used. Anyone who can connect directly to our HTTP port can set
those headers too, so we only trust them for requests with the secret that we
share with the reverse proxy.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import re

from hmac import compare_digest
from logging import Logger
from logging import getLogger

from starlette.types import ASGIApp
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

_LOGGER: Logger = getLogger(__name__)

# Comma-separated list of secrets. The pod accepts all of them, so that the
# secret can be changed without downtime. The first one is used for the angie
# configuration files that the pod generates
PROXY_SECRETS_ENV: str = 'PROXY_SHARED_SECRETS'

# The characters are safe to use in the configuration of angie
PROXY_SECRET_PATTERN: re.Pattern[str] = re.compile(
    r'[A-Za-z0-9_.~+/=-]{32,256}', re.ASCII
)

PROXY_SECRET_HEADER: str = 'X-Byoda-Proxy-Secret'

# Headers that only the reverse proxy may set
PROXY_HEADER_PREFIXES: tuple[bytes, ...] = (b'x-client-ssl-', b'x-forwarded-')
PROXY_HEADERS: tuple[bytes, ...] = (b'x-real-ip', b'forwarded')


def get_proxy_secrets() -> list[str]:
    '''
    Gets the secrets that the reverse proxy may use from the environment

    :returns: at least one secret
    :raises: ValueError if there is no secret or if a secret is not usable
    '''

    secrets: list[str] = [
        secret.strip()
        for secret in os.environ.get(PROXY_SECRETS_ENV, '').split(',')
        if secret.strip()
    ]
    if not secrets:
        raise ValueError(
            f'Environment variable {PROXY_SECRETS_ENV} must have the secret '
            'that the pod shares with its reverse proxy'
        )

    for index, secret in enumerate(secrets, start=1):
        # Do not include the secret in the error
        if not PROXY_SECRET_PATTERN.fullmatch(secret):
            raise ValueError(
                f'Secret #{index} in {PROXY_SECRETS_ENV} must have 32 to 256 '
                'characters, using only letters, digits and _.~+/=-'
            )

    return secrets


class ProxyAuthMiddleware:
    '''
    ASGI middleware, for HTTP and websockets, that removes the headers that
    only the reverse proxy may set from requests without the shared secret.
    These requests can still be anonymous or authenticate with a JWT, as the
    workers of the pod do.
    '''

    def __init__(self, app: ASGIApp, secrets: list[str]) -> None:
        '''
        :param app: the application
        :param secrets: the secrets that the reverse proxy may use
        '''

        if not secrets or not all(secrets):
            raise ValueError('The secrets for the reverse proxy are required')

        self.app: ASGIApp = app
        self.secrets: list[bytes] = [
            secret.encode('ascii') for secret in secrets
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send
                       ) -> None:
        if scope['type'] in ('http', 'websocket'):
            scope = scope | {'headers': self._review_headers(scope['headers'])}

        await self.app(scope, receive, send)

    def _review_headers(self, headers: list[tuple[bytes, bytes]]
                        ) -> list[tuple[bytes, bytes]]:
        secret_header: bytes = PROXY_SECRET_HEADER.lower().encode('ascii')

        # The reverse proxy may forward names with underscores
        named_headers: list[tuple[bytes, tuple[bytes, bytes]]] = [
            (header[0].lower().replace(b'_', b'-'), header)
            for header in headers
        ]
        provided: list[bytes] = [
            header[1] for name, header in named_headers
            if name == secret_header
        ]

        is_proxy: bool = len(provided) == 1 and any(
            compare_digest(provided[0], secret) for secret in self.secrets
        )
        if provided and not is_proxy:
            _LOGGER.warning('Request with incorrect reverse proxy secret')

        # The secret is always removed so that it does not end up in logs
        return [
            header for name, header in named_headers
            if name != secret_header and (
                is_proxy or not (
                    name.startswith(PROXY_HEADER_PREFIXES)
                    or name in PROXY_HEADERS
                )
            )
        ]
