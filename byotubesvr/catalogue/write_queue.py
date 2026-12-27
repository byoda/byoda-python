'''
Durable write queue for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from collections.abc import Awaitable
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from logging import Logger
from logging import getLogger
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from pydantic import ValidationError

from anyio import sleep

from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from .row import IndexRow
from .writer import CatalogueWriter

_LOGGER: Logger = getLogger(__name__)

REFRESH_INTERVAL_MS: int = 3_600_000
REFRESH_MAX_FAILURES: int = 24
REFRESH_BACKOFF_MS: int = 3_600_000

# How long XREADGROUP blocks before the loop checks for reclaimable entries
READ_BLOCK_MS: int = 500

# How long consume() waits before reading again after dragonfly-store did
# not answer in time or dropped the connection. The wait doubles with each
# failure in a row up to READ_RETRY_MAX_SECONDS, and resets after a read
# succeeds.
READ_RETRY_SECONDS: float = 1.0
READ_RETRY_MAX_SECONDS: float = 30.0
READ_COUNT: int = 100
CLAIM_COUNT: int = 100


class WriteOp(StrEnum):
    POD_UPSERT = 'pod_upsert'
    POD_UNAVAILABLE = 'pod_unavailable'
    POD_REMOVED = 'pod_removed'
    POD_REFRESH_OK = 'pod_refresh_ok'
    POD_REFRESH_FAILED = 'pod_refresh_failed'
    SCRAPE_LAZY_DELETE = 'scrape_lazy_delete'
    BACKFILL_START = 'backfill_start'


class BackfillSpec(BaseModel):
    run_name: str
    published_from: datetime | None = None
    published_to: datetime | None = None
    files: list[str] | None = None


class WriteRequest(BaseModel):
    op: WriteOp
    member_id: UUID | None = None
    asset_id: UUID | None = None
    video_id: str | None = None
    version_ts: int | None = None
    row: IndexRow | None = None
    backfill: BackfillSpec | None = None


class _PermanentError(Exception):
    '''
    An entry that can never be handled, whatever the retry.
    '''


def _require(value: Any, op: WriteOp, field: str) -> Any:
    if value is None:
        raise ValueError(f'{op.value} requires {field}')
    return value


class WriteQueue:
    '''
    A durable stream-backed queue in Dragonfly.

    Entries carry one field, req, holding the WriteRequest JSON. Entries
    stay pending until the consumer handles them successfully and acks
    them; a pending entry idle longer than reclaim_idle_ms is reclaimed
    and retried.
    '''

    def __init__(self, client: Redis, stream: str, group: str) -> None:
        self._client: Redis = client
        self._stream: str = stream
        self._group: str = group

    @classmethod
    async def setup(
        cls,
        store_url: str,
        stream: str = 'index-writes',
        group: str = 'index-writer',
    ) -> 'WriteQueue':
        client: Redis = Redis.from_url(
            store_url, decode_responses=True
        )
        try:
            await client.xgroup_create(
                stream, group, id='0', mkstream=True
            )
        except ResponseError as exc:
            if 'BUSYGROUP' not in str(exc):
                raise

        return cls(client, stream, group)

    async def close(self) -> None:
        await self._client.aclose()

    async def put(self, req: WriteRequest) -> str:
        entry_id: str = await self._client.xadd(
            self._stream, {'req': req.model_dump_json()}
        )
        return entry_id

    async def consume(
        self,
        handler: Callable[[WriteRequest], Awaitable[None]],
        consumer: str,
        reclaim_idle_ms: int = 60_000,
    ) -> None:
        retry_seconds: float = READ_RETRY_SECONDS
        while True:
            try:
                await self._reclaim(consumer, reclaim_idle_ms, handler)

                messages: list[Any] | None = (
                    await self._client.xreadgroup(
                        self._group,
                        consumer,
                        {self._stream: '>'},
                        count=READ_COUNT,
                        block=READ_BLOCK_MS,
                    )
                )
            except (RedisTimeoutError, RedisConnectionError) as exc:
                # Unacked entries stay pending and are read again
                _LOGGER.warning(
                    'Reading the index-writes stream failed, retrying',
                    extra={
                        'exception': str(exc),
                        'retry_seconds': retry_seconds,
                    },
                )
                await sleep(retry_seconds)
                retry_seconds = min(
                    retry_seconds * 2, READ_RETRY_MAX_SECONDS
                )
                continue

            retry_seconds = READ_RETRY_SECONDS

            if not messages:
                continue

            for _, entries in messages:
                for entry_id, fields in entries:
                    await self._process(entry_id, fields, handler)

    async def _reclaim(
        self,
        consumer: str,
        reclaim_idle_ms: int,
        handler: Callable[[WriteRequest], Awaitable[None]],
    ) -> None:
        cursor: str = '0-0'
        while True:
            result: list[Any] = await self._client.xautoclaim(
                self._stream,
                self._group,
                consumer,
                min_idle_time=reclaim_idle_ms,
                start_id=cursor,
                count=CLAIM_COUNT,
            )
            cursor = result[0]
            entries = result[1]
            for entry_id, fields in entries:
                if fields is None:
                    continue
                await self._process(entry_id, fields, handler)

            if cursor in ('0-0', b'0-0'):
                break

    async def _process(
        self,
        entry_id: str,
        fields: dict[str, Any] | None,
        handler: Callable[[WriteRequest], Awaitable[None]],
    ) -> None:
        try:
            if not fields:
                raise _PermanentError('entry has no fields')
            req_json: str | None = fields.get('req')
            if req_json is None:
                req_json = fields.get(b'req')  # type: ignore[assignment]
            if req_json is None:
                raise _PermanentError('entry has no req field')

            req: WriteRequest = WriteRequest.model_validate_json(req_json)
            await handler(req)
        except (_PermanentError, ValidationError, ValueError) as exc:
            # Retrying can never succeed: drop the entry so it does not
            # come back every reclaim_idle_ms forever
            _LOGGER.error(
                'Dropping write entry that can never succeed',
                extra={'entry_id': entry_id, 'exception': str(exc)},
            )
        except Exception as exc:
            _LOGGER.warning(
                'Failed to handle write entry; leaving it pending',
                extra={'entry_id': entry_id, 'exception': str(exc)},
            )
            return

        # Ack only after the handler returned successfully
        await self._client.xack(self._stream, self._group, entry_id)


async def dispatch(
    writer: CatalogueWriter,
    req: WriteRequest,
    start_backfill: Callable[[BackfillSpec], None],
) -> None:
    '''
    Route a WriteRequest to the writer or backfill starter.
    '''

    if req.op == WriteOp.POD_UPSERT:
        row: IndexRow = _require(req.row, req.op, 'row')
        await writer.upsert_pod(row)
    elif req.op == WriteOp.POD_UNAVAILABLE:
        member_id: UUID = _require(req.member_id, req.op, 'member_id')
        asset_id: UUID = _require(req.asset_id, req.op, 'asset_id')
        version_ts: int = _require(req.version_ts, req.op, 'version_ts')
        await writer.pod_unavailable(member_id, asset_id, version_ts)
    elif req.op == WriteOp.POD_REMOVED:
        member_id = _require(req.member_id, req.op, 'member_id')
        asset_id = _require(req.asset_id, req.op, 'asset_id')
        await writer.pod_removed(member_id, asset_id)
    elif req.op == WriteOp.POD_REFRESH_OK:
        member_id = _require(req.member_id, req.op, 'member_id')
        asset_id = _require(req.asset_id, req.op, 'asset_id')
        await writer.pod_refresh_ok(
            member_id, asset_id, req.row, REFRESH_INTERVAL_MS
        )
    elif req.op == WriteOp.POD_REFRESH_FAILED:
        member_id = _require(req.member_id, req.op, 'member_id')
        asset_id = _require(req.asset_id, req.op, 'asset_id')
        await writer.pod_refresh_failed(
            member_id, asset_id, REFRESH_MAX_FAILURES, REFRESH_BACKOFF_MS
        )
    elif req.op == WriteOp.SCRAPE_LAZY_DELETE:
        video_id: str = _require(req.video_id, req.op, 'video_id')
        await writer.lazy_delete_scrape(video_id)
    elif req.op == WriteOp.BACKFILL_START:
        spec: BackfillSpec = _require(req.backfill, req.op, 'backfill')
        start_backfill(spec)
    else:
        raise ValueError(f'Unknown op: {req.op}')
