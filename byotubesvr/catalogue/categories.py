'''
Category dictionary for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from redis.asyncio import Redis


BY_NAME_KEY: str = 'catdict:by_name'
BY_ID_KEY: str = 'catdict:by_id'
NEXT_KEY: str = 'catdict:next'


def _normalize(name: str) -> str:
    '''
    Normalize a category name for lookup in the dictionary.
    '''

    return name.strip().casefold()


class CategoryDictionary:
    '''
    Maps normalized category names to stable integer ids in Dragonfly.

    Use the setup class method to create an instance. Ids never change once
    assigned, so they are also cached in-process.
    '''

    def __init__(self, client: Redis) -> None:
        self.client: Redis = client
        self._ids: dict[str, int] = {}
        self._names: dict[int, str] = {}

    @classmethod
    async def setup(cls, store_url: str) -> 'CategoryDictionary':
        client: Redis = Redis.from_url(
            store_url, decode_responses=True
        )
        return cls(client)

    async def ids_for(self, names: list[str]) -> list[int]:
        '''
        Return the id for each name, assigning ids to new categories.

        Blank names are skipped and do not appear in the result.
        '''

        ids: list[int] = []
        for name in names:
            normalized: str = _normalize(name)
            if not normalized:
                continue

            cat_id: int | None = self._ids.get(normalized)
            if cat_id is None:
                cat_id = await self._lookup_or_allocate(
                    normalized, name.strip()
                )
                self._ids[normalized] = cat_id

            ids.append(cat_id)

        return ids

    async def _lookup_or_allocate(self, normalized: str,
                                  spelling: str) -> int:
        existing: str | None = await self.client.hget(
            BY_NAME_KEY, normalized
        )
        if existing is not None:
            # Repairs the reverse entry if a writer crashed between the
            # two HSETNX calls below; a no-op otherwise
            await self.client.hsetnx(BY_ID_KEY, existing, spelling)
            return int(existing)

        candidate: int = await self.client.incr(NEXT_KEY)
        allocated: int = await self.client.hsetnx(
            BY_NAME_KEY, normalized, str(candidate)
        )
        if allocated:
            await self.client.hsetnx(BY_ID_KEY, str(candidate), spelling)
            return candidate

        # Another writer won the race; its id is the one to use
        winner: str = await self.client.hget(BY_NAME_KEY, normalized)
        return int(winner)

    async def names_for(self, ids: list[int]) -> list[str]:
        '''
        Return the original spelling for each known id, in input order.

        Unknown ids are skipped.
        '''

        missing: list[int] = [
            cat_id for cat_id in ids if cat_id not in self._names
        ]
        if missing:
            values: list[str | None] = await self.client.hmget(
                BY_ID_KEY, [str(cat_id) for cat_id in missing]
            )
            for cat_id, value in zip(missing, values):
                if value is not None:
                    self._names[cat_id] = value

        return [self._names[cat_id] for cat_id in ids if cat_id in self._names]

    async def id_for(self, name: str) -> int | None:
        '''
        Look up the id for a name without allocating a new id.
        '''

        normalized: str = _normalize(name)
        if not normalized:
            return None

        cat_id: int | None = self._ids.get(normalized)
        if cat_id is not None:
            return cat_id

        value: str | None = await self.client.hget(BY_NAME_KEY, normalized)
        if value is None:
            return None

        self._ids[normalized] = int(value)
        return int(value)

    async def close(self) -> None:
        await self.client.aclose()
