'''
Test helper for running Dragonfly cache and store Docker containers.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import atexit
import os
import shutil
import socket
import subprocess
import tempfile
import time

from redis import Redis


DRAGONFLY_IMAGE: str = os.getenv(
    'BYODA_TEST_DRAGONFLY_IMAGE',
    'docker.dragonflydb.io/dragonflydb/dragonfly:v2.2.1'
)

# Dragonfly's default JSONPath v2 parser rejects filter expressions such as
# $[?(@.member_id=="x")], which NetworkLinkStore uses. The legacy parser
# supports them. Deployments must use the same flag.
DRAGONFLY_COMMON_ARGS: list[str] = ['--jsonpathv2=false']

_CACHE_CONTAINER_NAME: str = f'byoda-unit-dragonfly-cache-{os.getpid()}'
_STORE_CONTAINER_NAME: str = f'byoda-unit-dragonfly-store-{os.getpid()}'
_CACHE_PORT: int | None = None
_STORE_PORT: int | None = None
_STORE_DATA_DIR: str | None = None
_CLEANUP_REGISTERED: bool = False


def dragonfly_cache_url() -> str:
    '''
    Return the Redis URL for the local Dragonfly cache test container.
    '''

    port: int = ensure_dragonfly_cache()
    return f'redis://127.0.0.1:{port}/0'


def dragonfly_store_url() -> str:
    '''
    Return the Redis URL for the local Dragonfly store test container.
    '''

    port: int = ensure_dragonfly_store()
    return f'redis://127.0.0.1:{port}/0'


def ensure_dragonfly_cache() -> int:
    '''
    Start the Dragonfly cache container if it is not already running for
    this test process.
    '''

    global _CACHE_PORT

    if _CACHE_PORT is not None:
        return _CACHE_PORT

    port: int = _find_free_port()
    _remove_container(_CACHE_CONTAINER_NAME)
    _register_cleanup()
    subprocess.run(
        [
            'docker', 'run', '--detach', '--rm',
            '--name', _CACHE_CONTAINER_NAME,
            '--publish', f'127.0.0.1:{port}:6379',
            '--ulimit', 'memlock=-1',
            DRAGONFLY_IMAGE,
            *DRAGONFLY_COMMON_ARGS,
            '--cache_mode=true',
            '--dbfilename=',
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    _CACHE_PORT = port
    _wait_for_dragonfly(port, _CACHE_CONTAINER_NAME)

    return port


def ensure_dragonfly_store() -> int:
    '''
    Start the Dragonfly store container if it is not already running for
    this test process.
    '''

    global _STORE_PORT
    global _STORE_DATA_DIR

    if _STORE_PORT is not None:
        return _STORE_PORT

    port: int = _find_free_port()
    _remove_container(_STORE_CONTAINER_NAME)
    _STORE_DATA_DIR = tempfile.mkdtemp(prefix='byoda-dragonfly-store-')
    _register_cleanup()
    subprocess.run(
        [
            'docker', 'run', '--detach',
            '--name', _STORE_CONTAINER_NAME,
            '--publish', f'127.0.0.1:{port}:6379',
            '--ulimit', 'memlock=-1',
            '--volume', f'{_STORE_DATA_DIR}:/data',
            DRAGONFLY_IMAGE,
            *DRAGONFLY_COMMON_ARGS,
            '--dir=/data',
            '--dbfilename=dump',
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    _STORE_PORT = port
    _wait_for_dragonfly(port, _STORE_CONTAINER_NAME)

    return port


def restart_dragonfly_store() -> None:
    '''
    Snapshot the Dragonfly store, restart its container on the same port
    and data directory, and wait until it responds again.
    '''

    port: int = ensure_dragonfly_store()

    client: Redis = Redis.from_url(dragonfly_store_url())
    try:
        client.save()
    finally:
        client.close()

    subprocess.run(
        ['docker', 'restart', _STORE_CONTAINER_NAME],
        check=True,
        capture_output=True,
        text=True,
    )
    _wait_for_dragonfly(port, _STORE_CONTAINER_NAME)


def flush_dragonfly() -> None:
    '''
    Flush both the Dragonfly cache and store test containers.
    '''

    for url in (dragonfly_cache_url(), dragonfly_store_url()):
        client: Redis = Redis.from_url(url)
        try:
            client.flushdb()
        finally:
            client.close()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _wait_for_dragonfly(port: int, container_name: str) -> None:
    deadline: float = time.monotonic() + 30
    last_error: Exception | None = None
    url: str = f'redis://127.0.0.1:{port}/0'

    while time.monotonic() < deadline:
        client: Redis = Redis.from_url(url)
        try:
            client.ping()
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.25)
        finally:
            client.close()

    raise RuntimeError(
        f'Dragonfly test container {container_name} did not become ready'
    ) from last_error


def _register_cleanup() -> None:
    global _CLEANUP_REGISTERED

    if not _CLEANUP_REGISTERED:
        atexit.register(_cleanup)
        _CLEANUP_REGISTERED = True


def _remove_container(container_name: str) -> None:
    subprocess.run(
        ['docker', 'rm', '--force', container_name],
        check=False,
        capture_output=True,
        text=True,
    )


def _cleanup() -> None:
    _remove_container(_CACHE_CONTAINER_NAME)
    _remove_container(_STORE_CONTAINER_NAME)
    if _STORE_DATA_DIR is not None:
        shutil.rmtree(_STORE_DATA_DIR, ignore_errors=True)
