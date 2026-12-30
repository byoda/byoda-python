'''
CounterCache stores best-effort counts for arrays and filtered buckets.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from uuid import UUID
from typing import Self
from typing import TypeVar
from logging import Logger
from logging import getLogger


from byoda.datamodel.table import Table

from byoda.datatypes import CacheTech
from byoda.datatypes import CacheType
from byoda.datatypes import CounterFilter

from byoda.datacache.kv_cache import KVCache

from byoda.util.paths import Paths

_LOGGER: Logger = getLogger(__name__)

Member = TypeVar('Member')
COUNTER_EXPIRATION = 3600


class CounterCache:
    def __init__(self, member: Member, cache_tech: CacheTech) -> None:
        self.member: Member = member
        self.cache_tech: CacheTech = cache_tech

        if cache_tech == CacheTech.SQLITE:
            paths: Paths = member.paths
            self.filepath: str = (
                paths.root_directory + '/' +
                paths.get(paths.MEMBER_DATA_DIR, member_id=member.member_id)
                + '/' +
                paths.get(
                    paths.MEMBER_COUNTER_CACHE_FILE, member_id=member.member_id
                )
            )
        elif cache_tech == CacheTech.POSTGRES:
            raise NotImplementedError('Postgres not yet supported for cache')
        else:
            raise NotImplementedError(
                'CounterCache only implemented for Sqlite'
            )

        self.backend: KVCache | None = None

    @staticmethod
    async def create(member: Member, cache_tech=CacheTech.SQLITE) -> Self:
        '''
        Factory for QueryCache

        :param connection_string: connection string for Redis server or
        path to the file for Sqlite
        :param member_id: the member ID for the membership for which the
        cache is created
        '''

        cache = CounterCache(member, cache_tech=cache_tech)

        _LOGGER.debug(f'Creating counter cache using {cache_tech.value}')
        cache.backend = await KVCache.create(
            cache.filepath, cache_tech=cache_tech, cache_type=CacheType.COUNTER
        )

        return cache

    async def close(self) -> None:
        await self.backend.close()

    @staticmethod
    def get_key_name(class_name: str,
                     counter_filter: CounterFilter | None = None) -> str:
        '''
        Gets the key name for the counter cache, including the field_names
        and values if provided.
        '''

        return class_name + ''.join(
            f'_{name}={value}'
            for name, value in sorted((counter_filter or {}).items())
        )

    async def exists(self, class_name: str) -> bool:
        '''
        Checks whether the query_id exists in the cache
        '''

        return await self.backend.exists(class_name)

    async def get(self, class_name: str,
                  counter_filter: CounterFilter | None = None,
                  table: Table | None = None) -> int | None:
        """Read a counter, recounting a cold bucket when given its table."""
        key = self.get_key_name(class_name, counter_filter)
        counter = await self.backend.get(key)
        if counter is None and table is not None:
            counter = await table.count(counter_filter)
            if not await self.backend.set_if_missing(
                key, counter, COUNTER_EXPIRATION,
            ):
                cached = await self.backend.get(key)
                if cached is not None:
                    counter = cached

        return int(counter) if counter is not None else None

    async def update(self, key: str, delta: int) -> int | None:
        """Apply a delta if the bucket is already cached."""
        return await self.backend.incr_existing(key, delta)

    async def set(self, class_name: str, value: object) -> bool:
        '''
        Sets the query_id in the cache

        :returns: True if the query_id was set, False if it already existed
        '''

        return await self.backend.set(class_name, value)

    async def incr(self, class_name, value: int = 1) -> int:
        '''
        Increments the counter and returns the new value
        '''

        return await self.backend.incr(class_name, value)

    async def decr(self, class_name, value: int = 1) -> None:
        '''
        Increments the counter
        '''

        return await self.backend.decr(class_name, value)

    async def delete(self, class_name: str, field_name: str = None,
                     value: str | UUID = None) -> bool:
        '''
        Deletes the query_id from the cache

        :returns: True if the query_id was deleted, False if it did not exist
        '''

        key: any = CounterCache.get_key_name(class_name, field_name, value)

        return await self.backend.delete(key)

    async def purge(self) -> int:
        '''
        Purges the cache
        '''

        return await self.backend.purge()
