'''
Catalogue setup and teardown for the BYO.Tube API server

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from typing import Any

from redis.asyncio import Redis

from byoda.data_import.scrape_exchange_youtube import (
    ScrapeExchangeYouTubeClient,
)

from byoda import config

from .categories import CategoryDictionary
from .detail import DetailService
from .manticore import ManticoreClient
from .shortcuts import ChannelShortcuts
from .write_queue import WriteQueue

DEFAULT_SCRAPE_EXCHANGE_URL: str = 'https://scrape.exchange'


async def setup_catalogue(
    svcserver: dict[str, Any], pod_secret: Any = None
) -> None:
    '''
    Set up the catalogue clients on the global config.

    This must not call ensure_tables: only index-writer creates tables.
    It also must not contact scrape.exchange.
    '''

    manticore_url: str = svcserver['manticore_url']
    cache_url: str = svcserver['dragonfly_cache_url']
    store_url: str = svcserver['dragonfly_store_url']
    scrape_url: str = svcserver.get(
        'scrape_exchange_url', DEFAULT_SCRAPE_EXCHANGE_URL
    )

    config.manticore = await ManticoreClient.setup(manticore_url)

    cache: Redis = Redis.from_url(cache_url, decode_responses=True)
    config.cache = cache

    store: Redis = Redis.from_url(store_url, decode_responses=True)
    config.store = store

    config.channel_shortcuts = ChannelShortcuts(store)
    config.category_dictionary = await CategoryDictionary.setup(store_url)
    config.write_queue = await WriteQueue.setup(store_url)
    config.cursor_secret = svcserver['cursor_secret'].encode()

    scrape_client: ScrapeExchangeYouTubeClient = (
        ScrapeExchangeYouTubeClient(api_url=scrape_url)
    )
    config.detail_service = DetailService(
        scrape_client,
        cache,
        store,
        config.write_queue,
        pod_secret=pod_secret,
    )


async def teardown_catalogue() -> None:
    '''
    Close the catalogue clients stored on the global config.
    '''

    detail_service: DetailService | None = getattr(
        config, 'detail_service', None
    )
    if detail_service is not None:
        await detail_service.scrape_client.close()

    write_queue: WriteQueue | None = getattr(config, 'write_queue', None)
    if write_queue is not None:
        await write_queue.close()

    categories: CategoryDictionary | None = getattr(
        config, 'category_dictionary', None
    )
    if categories is not None:
        await categories.close()

    for attr in ('cache', 'store'):
        client: Redis | None = getattr(config, attr, None)
        if client is not None:
            await client.aclose()

    manticore: ManticoreClient | None = getattr(config, 'manticore', None)
    if manticore is not None:
        await manticore.close()
