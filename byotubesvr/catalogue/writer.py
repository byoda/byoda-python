'''
Serialized writer for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio

from contextlib import AsyncExitStack
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis

from .identity import ORIGIN_SCRAPE_EXCHANGE
from .identity import decode_video_id
from .identity import scrape_source_key
from .identity import video_asset_id
from .manticore import ManticoreClient
from .row import IndexRow
from .row import SourceTable

CLAIMS_PAGE_SIZE: int = 1000


@dataclass
class WriteStats:
    written: int = 0
    stale: int = 0
    revived: int = 0


class _LockEntry:
    __slots__ = ('lock', 'refs')

    def __init__(self) -> None:
        self.lock: asyncio.Lock = asyncio.Lock()
        self.refs: int = 0


class _KeyedLockContext:
    def __init__(self, locks: 'KeyedLocks', key: str) -> None:
        self._locks: KeyedLocks = locks
        self._key: str = key

    async def __aenter__(self) -> None:
        entry: _LockEntry = self._locks._acquire_ref(self._key)
        try:
            await entry.lock.acquire()
        except BaseException:
            self._locks._release_ref(self._key)
            raise

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        entry: _LockEntry | None = self._locks._entries.get(self._key)
        if entry is not None:
            entry.lock.release()
        self._locks._release_ref(self._key)


class KeyedLocks:
    '''
    A dictionary of asyncio locks with a holder-and-waiter refcount per
    key. An entry is removed as soon as its refcount drops to zero.
    '''

    def __init__(self) -> None:
        self._entries: dict[str, _LockEntry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def __call__(self, key: str) -> _KeyedLockContext:
        return _KeyedLockContext(self, key)

    def _acquire_ref(self, key: str) -> _LockEntry:
        entry: _LockEntry | None = self._entries.get(key)
        if entry is None:
            entry = _LockEntry()
            self._entries[key] = entry
        entry.refs += 1
        return entry

    def _release_ref(self, key: str) -> None:
        entry: _LockEntry | None = self._entries.get(key)
        if entry is None:
            return
        entry.refs -= 1
        if entry.refs <= 0:
            del self._entries[key]


def detail_cache_key(asset_id: UUID) -> str:
    '''
    Return the dragonfly-cache key for a detail entry.
    '''

    return f'detail:asset:{asset_id}'


class CatalogueWriter:
    '''
    Applies versioning, tombstones and lazy deletes to the catalogue.

    One instance runs inside index-writer. Every method that changes a
    row takes that row's video-id lock; private methods ending in
    _locked assume the caller holds the lock.
    '''

    def __init__(self, manticore: ManticoreClient, cache: Redis) -> None:
        self._manticore: ManticoreClient = manticore
        self._cache: Redis = cache
        self._locks: KeyedLocks = KeyedLocks()
        self._pod_claimed: set[str] = set()

    async def load_pod_claims(self) -> None:
        '''
        Read every non-empty publisher_asset_id from pod_videos,
        including deleted rows.
        '''

        claimed: set[str] = set()
        last_id: int | None = None
        while True:
            where: str = (
                f' WHERE id > {last_id}' if last_id is not None else ''
            )
            results = await self._manticore.sql(
                'SELECT id, publisher_asset_id FROM pod_videos'
                f'{where} ORDER BY id ASC LIMIT {CLAIMS_PAGE_SIZE} '
                f'OPTION max_matches={CLAIMS_PAGE_SIZE}'
            )
            rows: list[dict] = (
                results[0].get('data', []) if results else []
            )
            if not rows:
                break
            for doc in rows:
                publisher_asset_id = doc.get('publisher_asset_id')
                if publisher_asset_id:
                    claimed.add(str(publisher_asset_id))
            last_id = int(rows[-1]['id'])
            if len(rows) < CLAIMS_PAGE_SIZE:
                break

        self._pod_claimed = claimed

    async def upsert_scrape(self, rows: list[IndexRow]) -> WriteStats:
        '''
        Version and write a batch of scrape.exchange rows.
        '''

        stats: WriteStats = WriteStats()
        if not rows:
            return stats

        # Several rows in one batch may share a video id; keep only the
        # highest version_ts per document id before comparing
        latest: dict[int, IndexRow] = {}
        for row in rows:
            current: IndexRow | None = latest.get(row.doc_id)
            if current is None or row.version_ts > current.version_ts:
                latest[row.doc_id] = row

        groups: dict[str, list[IndexRow]] = {}
        for row in latest.values():
            key: str = row.publisher_asset_id or f'doc:{row.doc_id}'
            groups.setdefault(key, []).append(row)

        async with AsyncExitStack() as stack:
            for key in sorted(groups):
                await stack.enter_async_context(self._locks(key))

            doc_ids: list[int] = list(latest)
            stored_rows: dict[int, IndexRow] = await self._manticore.get(
                SourceTable.SCRAPE, doc_ids
            )

            winners: list[IndexRow] = []
            for key in sorted(groups):
                for row in groups[key]:
                    stored: IndexRow | None = stored_rows.get(row.doc_id)
                    if (
                        stored is None
                        or row.version_ts > stored.version_ts
                    ):
                        if stored is not None and (
                            stored.deleted or stored.lazy_deleted
                        ):
                            stats.revived += 1
                        stats.written += 1
                        winners.append(row)
                    else:
                        stats.stale += 1

            if winners:
                await self._manticore.replace(SourceTable.SCRAPE, winners)
                # A cached detail entry of a replaced row is out of date
                stale_keys: list[str] = [
                    detail_cache_key(UUID(stored_rows[w.doc_id].asset_id))
                    for w in winners
                    if w.doc_id in stored_rows
                    and stored_rows[w.doc_id].asset_id
                ]
                if stale_keys:
                    await self._cache.delete(*stale_keys)
                for winner in winners:
                    await self._reconcile_dedup_locked(
                        winner.publisher_asset_id
                    )

        return stats

    async def delete_scrape(
        self, video_id: str, event_ts_ms: int
    ) -> None:
        '''
        Write a tombstone for a stream delete event.
        '''

        doc_id: int = decode_video_id(video_id)
        async with self._locks(video_id):
            stored_rows: dict[int, IndexRow] = await self._manticore.get(
                SourceTable.SCRAPE, [doc_id]
            )
            stored: IndexRow | None = stored_rows.get(doc_id)

            asset_id: str = (
                stored.asset_id if stored and stored.asset_id
                else str(video_asset_id(video_id))
            )
            source_key: str = (
                stored.source_key if stored and stored.source_key
                else scrape_source_key(video_id)
            )
            origin: str = (
                stored.origin if stored and stored.origin
                else str(ORIGIN_SCRAPE_EXCHANGE)
            )
            publisher_asset_id: str = (
                stored.publisher_asset_id
                if stored and stored.publisher_asset_id else video_id
            )
            stored_version: int = stored.version_ts if stored else 0
            version_ts: int = max(stored_version + 1, event_ts_ms)

            tombstone: IndexRow = IndexRow(
                doc_id=doc_id,
                source_table=SourceTable.SCRAPE.value,
                source_key=source_key,
                asset_id=asset_id,
                origin=origin,
                publisher_asset_id=publisher_asset_id,
                version_ts=version_ts,
                deleted=True,
            )
            await self._manticore.replace(
                SourceTable.SCRAPE, [tombstone]
            )
            await self._cache.delete(
                detail_cache_key(UUID(asset_id))
            )
            await self._reconcile_dedup_locked(video_id)

    async def lazy_delete_scrape(self, video_id: str) -> None:
        '''
        Mark an existing, non-deleted row lazy_deleted with stored + 1.
        '''

        doc_id: int = decode_video_id(video_id)
        async with self._locks(video_id):
            stored_rows: dict[int, IndexRow] = await self._manticore.get(
                SourceTable.SCRAPE, [doc_id]
            )
            stored: IndexRow | None = stored_rows.get(doc_id)
            if (
                stored is None
                or stored.deleted
                or stored.lazy_deleted
            ):
                return

            updated: IndexRow = stored.model_copy(
                update={
                    'lazy_deleted': True,
                    'version_ts': stored.version_ts + 1,
                }
            )
            await self._manticore.replace(SourceTable.SCRAPE, [updated])
            asset_id: str = (
                stored.asset_id or str(video_asset_id(video_id))
            )
            await self._cache.delete(
                detail_cache_key(UUID(asset_id))
            )
            await self._reconcile_dedup_locked(video_id)

    async def _reconcile_dedup_locked(self, video_id: str) -> None:
        if video_id not in self._pod_claimed:
            return
        # Task 9 replaces this no-op with deduplication reconciliation
        return
