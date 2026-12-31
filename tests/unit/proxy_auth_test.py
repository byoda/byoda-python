#!/usr/bin/env python3

'''
Test cases for the secret that the pod shares with its reverse proxy

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import os
import re
import stat
import tempfile
import unittest

from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi import Request
from fastapi import WebSocket
from fastapi.testclient import TestClient

from byoda.util.angieconfig import AngieConfig
from byoda.util.proxy_auth import PROXY_SECRET_HEADER
from byoda.util.proxy_auth import PROXY_SECRETS_ENV
from byoda.util.proxy_auth import ProxyAuthMiddleware
from byoda.util.proxy_auth import get_proxy_secrets

SECRET: str = 'ab' * 32
OTHER_SECRET: str = 'cd' * 32
PROXY_HEADERS: dict[str, str] = {
    'X-Client-SSL-Verify': 'SUCCESS',
    'X-Client-SSL-Subject': 'CN=owner',
    'X-Client-SSL-Issuing-CA': 'CN=ca',
    'X-Client-SSL-Cert': 'cert',
    'X_Client_SSL_Verify': 'SUCCESS',
    'X-Forwarded-For': '10.0.0.1',
    'X-Real-IP': '10.0.0.1',
}


class TestProxyAuth(unittest.TestCase):
    def _client(self, secrets: list[str]) -> TestClient:
        app = FastAPI()

        @app.get('/')
        async def get(request: Request) -> list[str]:
            return [name.decode() for name, _ in request.headers.raw]

        @app.websocket('/ws')
        async def websocket(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_json(
                [name.decode() for name, _ in websocket.headers.raw]
            )
            await websocket.close()

        return TestClient(
            ProxyAuthMiddleware(app, secrets=secrets)
        )

    def _received(self, secrets: list[str],
                  headers: list[tuple[str, str]]) -> list[set[str]]:
        '''
        Gets the names of headers received by the HTTP and websocket APIs
        '''

        client: TestClient = self._client(secrets)
        http: list[str] = client.get('/', headers=headers).json()
        with client.websocket_connect('/ws', headers=dict(headers)) as socket:
            ws: list[str] = socket.receive_json()
        return [set(http), set(ws)]

    def test_trusted(self) -> None:
        # Each secret in the list is accepted
        for secret in (SECRET, OTHER_SECRET):
            headers = [*PROXY_HEADERS.items(), (PROXY_SECRET_HEADER, secret)]
            for received in self._received([SECRET, OTHER_SECRET], headers):
                with self.subTest(secret=secret):
                    for name in PROXY_HEADERS:
                        self.assertIn(name.lower(), received)
                    self.assertNotIn(PROXY_SECRET_HEADER.lower(), received)

    def test_not_trusted(self) -> None:
        secrets: list[str] = [SECRET, OTHER_SECRET]
        cases: dict[str, str | None] = {
            'no secret': None, 'wrong': 'ef' * 32, 'empty': '',
            'not ascii': 'é', 'part of secret': SECRET[:-1],
            'the whole list': ','.join(secrets),
        }
        for name, provided in cases.items():
            headers: list[tuple[str, str]] = [
                *PROXY_HEADERS.items(), ('Authorization', 'bearer abc')
            ]
            if provided is not None:
                headers.append(
                    (PROXY_SECRET_HEADER, provided.encode('latin-1'))
                )
            for received in self._received(secrets, headers):
                with self.subTest(name):
                    for header in (*PROXY_HEADERS, PROXY_SECRET_HEADER):
                        self.assertNotIn(header.lower(), received)
                    # JWTs still work, for the workers of the pod
                    self.assertIn('authorization', received)

    def test_multiple_secrets(self) -> None:
        response = self._client([SECRET]).get('/', headers=[
            *PROXY_HEADERS.items(), (PROXY_SECRET_HEADER, 'guess'),
            (PROXY_SECRET_HEADER, SECRET),
        ])
        self.assertNotIn('x-client-ssl-verify', response.json())

    def test_environment(self) -> None:
        for value, expected in (
            (SECRET, [SECRET]),
            (f' {SECRET} ,{OTHER_SECRET},', [SECRET, OTHER_SECRET]),
        ):
            with patch.dict(os.environ, {PROXY_SECRETS_ENV: value}):
                self.assertEqual(get_proxy_secrets(), expected)

        for value in (
            '', ' , ', 'short', f'{SECRET},short', 'a' * 32 + '";',
            'a' * 32 + '\n}', 'a' * 32 + '$host',
        ):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {PROXY_SECRETS_ENV: value}),
                self.assertRaises(ValueError) as context
            ):
                get_proxy_secrets()
            if value.strip(' ,'):
                self.assertNotIn(value, str(context.exception))

        with patch.dict(os.environ):
            os.environ.pop(PROXY_SECRETS_ENV, None)
            with self.assertRaises(ValueError):
                get_proxy_secrets()

        for secrets in ([], ['']):
            with self.assertRaises(ValueError):
                ProxyAuthMiddleware(FastAPI(), secrets=secrets)

    def test_angie_config(self) -> None:
        for subdomain in ('accounts', 'members-16384'):
            with (self.subTest(subdomain),
                    tempfile.TemporaryDirectory() as directory):
                angie = AngieConfig(
                    directory, 'virtualserver.conf', uuid4(), subdomain,
                    '/byoda/cert.pem', '/byoda/key.pem', 'pod', 'byoda.net',
                    '', '', '', cloud='LOCAL', port=8000, service_id=16384,
                    proxy_secret=SECRET
                )
                # An existing file that others can read
                with open(angie.config_filepath, 'w'):
                    os.chmod(angie.config_filepath, 0o644)
                angie.create()

                mode: int = os.stat(angie.config_filepath).st_mode
                self.assertEqual(stat.S_IMODE(mode), 0o600)

                with open(angie.config_filepath) as file_desc:
                    config: str = file_desc.read()

                # Each location that sets the headers must have the secret
                locations: list[str] = [
                    location for location in re.split(r'\n    location ',
                                                      config)
                    if 'X-Client-SSL-Verify' in location
                ]
                self.assertEqual(len(locations), 4)
                for location in locations:
                    self.assertIn(
                        f'proxy_set_header {PROXY_SECRET_HEADER} "{SECRET}";',
                        location
                    )


if __name__ == '__main__':
    unittest.main()
