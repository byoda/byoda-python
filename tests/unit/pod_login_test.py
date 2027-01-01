'''
Test cases for the login with the password of the pod account

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import os
import unittest

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport
from httpx import AsyncClient
from httpx import Response

from byoda import config
from byoda.datamodel.account import Account
from byoda.datatypes import IdType
from byoda.limits import LOGIN_FAILURE_WINDOW
from byoda.limits import MAX_LOGIN_FAILURES
from byoda.limits import MAX_LOGIN_FAILURES_PER_CLIENT
from byoda.util.password import PASSWORD_CONTEXT
from byoda.util.password import get_password_hash
from byoda.util.proxy_auth import PROXY_SECRET_HEADER
from byoda.util.proxy_auth import ProxyAuthMiddleware

from podserver.dependencies.login_limiter import LoginLimiter
from podserver.routers import authtoken

PASSWORD: str = 'correct horse'
PASSWORD_HASH: str = PASSWORD_CONTEXT.hash(PASSWORD)
PROXY_SECRET: str = 'p' * 32
CLIENT: str = '192.0.2.1'
MODULE: str = 'podserver.dependencies.login_limiter'


class PodLoginTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Use the real property without creating the secrets of an account
        self.account: Account = Account.__new__(Account)
        self.account.account_id = uuid4()
        self.account.password = PASSWORD
        self.username: str = str(self.account.account_id)[:8]

        self.enterContext(
            patch.object(Account, 'create_jwt', return_value=SimpleNamespace(
                encoded='token'
            ))
        )
        self.get_membership: AsyncMock = self.enterContext(
            patch.object(Account, 'get_membership', return_value=None)
        )
        self.enterContext(
            patch.object(config, 'server', SimpleNamespace(
                account=self.account
            ))
        )
        self.enterContext(
            patch.object(authtoken, 'login_limiter', LoginLimiter())
        )
        self.clock = self.enterContext(
            patch(f'{MODULE}.monotonic', return_value=1000.0)
        )
        environ: dict[str, str] = dict(os.environ)
        environ.pop('ACCOUNT_USERNAME', None)
        self.enterContext(patch.dict(os.environ, environ, clear=True))

        app = FastAPI()
        app.add_middleware(ProxyAuthMiddleware, secrets=[PROXY_SECRET])
        app.include_router(authtoken.router)
        self.client: AsyncClient = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url='http://pod'
        ))

    async def login(self, password: str = PASSWORD, address: str = CLIENT,
                    proxy_secret: str = PROXY_SECRET, **data) -> Response:
        return await self.client.post(
            '/api/v1/pod/authtoken',
            json={
                'username': self.username, 'password': password,
                'target_type': IdType.ACCOUNT.value
            } | data,
            headers={
                'X-Real-IP': address, PROXY_SECRET_HEADER: proxy_secret
            }
        )

    async def assert_status(self, status: int, *args, **kwargs) -> Response:
        response: Response = await self.login(*args, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response

    async def fill(self, address: str = CLIENT,
                   count: int = MAX_LOGIN_FAILURES_PER_CLIENT) -> None:
        for _ in range(count):
            await self.assert_status(401, 'wrong', address)

    async def test_configured_password_or_hash(self) -> None:
        for secret in PASSWORD, PASSWORD_HASH:
            with self.subTest(secret):
                self.account.password = secret
                self.assertNotEqual(self.account.password, PASSWORD)
                response: Response = await self.assert_status(200)
                self.assertEqual(response.json()['auth_token'], 'token')

                # Neither the configured hash nor the one that we derived
                await self.assert_status(401, self.account.password)
                await self.assert_status(401, 'wrong')
                await self.assert_status(401, '')

    async def test_no_password(self) -> None:
        for secret in None, '':
            with self.subTest(secret):
                self.account.password = secret
                await self.assert_status(403, '')

    def test_invalid_hash(self) -> None:
        for secret in '$argon2id$', PASSWORD_HASH[:-60], PASSWORD_HASH + '$x':
            with self.subTest(secret), self.assertRaises(ValueError) as exc:
                get_password_hash(secret)
            self.assertNotIn(secret, str(exc.exception))

    async def test_username_and_membership(self) -> None:
        await self.assert_status(401, username='other')
        await self.assert_status(401, service_id=1)
        await self.assert_status(401, service_id=1, username='None')
        await self.assert_status(401, service_id=1, username='')

    async def test_password_limits(self) -> None:
        await self.assert_status(422, 'x' * 4097)
        await self.assert_status(401, 'x' * 4096)
        await self.assert_status(401, 'x\0y')

    async def test_limit_per_client(self) -> None:
        await self.fill()

        # Refused before the password is checked, so this reveals nothing
        with patch.object(authtoken, 'verify_password') as verify:
            response: Response = await self.assert_status(429)
            verify.assert_not_called()
        self.assertEqual(
            response.headers['Retry-After'], str(LOGIN_FAILURE_WINDOW)
        )
        await self.assert_status(200, address='192.0.2.2')

        self.clock.return_value += LOGIN_FAILURE_WINDOW - 1
        await self.assert_status(429)
        self.clock.return_value += 1
        await self.assert_status(200)

    async def test_success_is_not_counted(self) -> None:
        for _ in range(MAX_LOGIN_FAILURES_PER_CLIENT + 1):
            await self.assert_status(200)

        # Nor does it give more attempts to others that share the address
        await self.fill(count=MAX_LOGIN_FAILURES_PER_CLIENT - 1)
        await self.assert_status(200)
        await self.fill(count=1)
        await self.assert_status(429)

    async def test_parallel_attempts(self) -> None:
        responses: list[Response] = await asyncio.gather(*[
            self.login('wrong')
            for _ in range(MAX_LOGIN_FAILURES_PER_CLIENT + 5)
        ])
        statuses: list[int] = [resp.status_code for resp in responses]
        self.assertEqual(
            statuses.count(401), MAX_LOGIN_FAILURES_PER_CLIENT
        )
        self.assertEqual(statuses.count(429), 5)

    async def test_ipv6_network(self) -> None:
        for host in range(MAX_LOGIN_FAILURES_PER_CLIENT):
            await self.assert_status(401, 'wrong', f'2001:db8::{host:x}')
        await self.assert_status(429, address='2001:db8::ffff')
        await self.assert_status(200, address='2001:db8:0:1::1')

    async def test_limit_for_all_clients(self) -> None:
        with patch.object(authtoken, 'verify_password', return_value=False):
            for number in range(MAX_LOGIN_FAILURES):
                await self.assert_status(401, address=f'198.51.100.{number}')
        await self.assert_status(429)
        self.assertEqual(
            len(authtoken.login_limiter.failures), MAX_LOGIN_FAILURES
        )

    async def test_forged_address(self) -> None:
        # Without the secret of the reverse proxy, the header is not used
        for number in range(MAX_LOGIN_FAILURES_PER_CLIENT):
            await self.assert_status(
                401, 'wrong', f'198.51.100.{number}', proxy_secret='no'
            )
        await self.assert_status(429, address=CLIENT, proxy_secret='no')
        await self.assert_status(200)


if __name__ == '__main__':
    unittest.main()
