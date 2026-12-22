'''
Test helper for running Manticore Search in a local Docker container.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import atexit
import os
import socket
import subprocess
import time

import httpx


MANTICORE_IMAGE: str = os.getenv(
    'BYODA_TEST_MANTICORE_IMAGE', 'manticoresearch/manticore:32.1.3'
)

_CONTAINER_NAME: str = f'byoda-unit-manticore-{os.getpid()}'
_MANTICORE_PORT: int | None = None


def manticore_url() -> str:
    '''
    Return the HTTP URL for the local Manticore test container.
    '''

    port: int = ensure_manticore_server()
    return f'http://127.0.0.1:{port}'


def ensure_manticore_server() -> int:
    '''
    Start Manticore if it is not already running for this test process.
    '''

    global _MANTICORE_PORT

    if _MANTICORE_PORT is not None:
        return _MANTICORE_PORT

    port: int = _find_free_port()
    _remove_container()
    subprocess.run(
        [
            'docker', 'run', '--detach', '--rm',
            '--name', _CONTAINER_NAME,
            '--publish', f'127.0.0.1:{port}:9308',
            MANTICORE_IMAGE,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    _MANTICORE_PORT = port
    atexit.register(_remove_container)
    _wait_for_manticore(port)

    return port


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _wait_for_manticore(port: int) -> None:
    deadline: float = time.monotonic() + 60
    last_error: Exception | None = None
    url: str = (
        f'http://127.0.0.1:{port}/sql?mode=raw&query=SHOW%20STATUS'
    )

    while time.monotonic() < deadline:
        try:
            response: httpx.Response = httpx.get(url, timeout=5.0)
            if response.status_code == 200:
                return
            last_error = RuntimeError(
                f'Manticore returned HTTP {response.status_code}'
            )
        except Exception as exc:
            last_error = exc
        time.sleep(0.25)

    raise RuntimeError(
        f'Manticore test container {_CONTAINER_NAME} did not become ready'
    ) from last_error


def _remove_container() -> None:
    subprocess.run(
        ['docker', 'rm', '--force', _CONTAINER_NAME],
        check=False,
        capture_output=True,
        text=True,
    )
