'''
Limit on the number of failed logins with the password of the pod account

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from ipaddress import IPv4Address
from ipaddress import IPv6Address
from ipaddress import ip_address
from ipaddress import ip_network
from logging import Logger
from logging import getLogger
from math import ceil
from time import monotonic

from fastapi import HTTPException
from fastapi import Request

from byoda.limits import LOGIN_FAILURE_WINDOW
from byoda.limits import MAX_LOGIN_FAILURES
from byoda.limits import MAX_LOGIN_FAILURES_PER_CLIENT

_LOGGER: Logger = getLogger(__name__)


class LoginLimiter:
    '''
    Keeps the recent failed logins in memory. The pod by default runs one web
    server process. With more processes, each of them has its own limit.
    '''

    def __init__(self) -> None:
        # The time and client of each failure, oldest first. The limit for all
        # clients together also limits the length
        self.failures: deque[tuple[float, str]] = deque()

    @contextmanager
    def attempt(self, client: str) -> Generator[None]:
        '''
        Context manager for checking a password. The attempt counts as a
        failure unless the body completes, also while the body is running so
        that parallel requests can not exceed the limit.

        :raises: HTTPException 429 if there have been too many failures. This
        does not depend on whether the password is correct
        '''

        now: float = monotonic()
        while (self.failures
                and self.failures[0][0] <= now - LOGIN_FAILURE_WINDOW):
            self.failures.popleft()

        from_client: list[float] = [
            failed for failed, failed_client in self.failures
            if failed_client == client
        ]
        oldest: float | None = None
        if len(from_client) >= MAX_LOGIN_FAILURES_PER_CLIENT:
            oldest = from_client[0]
        elif len(self.failures) >= MAX_LOGIN_FAILURES:
            oldest = self.failures[0][0]

        if oldest is not None:
            _LOGGER.warning(f'Too many failed logins, refused {client}')
            raise HTTPException(
                status_code=429, detail='Too many failed logins',
                headers={'Retry-After': str(
                    ceil(oldest + LOGIN_FAILURE_WINDOW - now)
                )}
            )

        entry: tuple[float, str] = (now, client)
        self.failures.append(entry)
        yield

        # Earlier failures remain, as others may share the address
        if entry in self.failures:
            self.failures.remove(entry)


def get_login_client(request: Request) -> str:
    '''
    Gets the client to count failed logins for. The reverse proxy overwrites
    X-Real-IP and we drop that header from requests that did not come from the
    reverse proxy. An IPv6 user typically has a /64 so we count those together.
    '''

    host: str = request.headers.get('x-real-ip') or (
        request.client.host if request.client else ''
    )
    try:
        address: IPv4Address | IPv6Address = ip_address(host)
    except ValueError:
        return 'unknown'

    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ip_network((int(address), 64), strict=False))

    return str(address)


login_limiter: LoginLimiter = LoginLimiter()
