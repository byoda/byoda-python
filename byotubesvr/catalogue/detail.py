'''
Detail cache, scrape.exchange detail fetch and lazy-delete bookkeeping

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import time

from collections.abc import Callable
from logging import Logger
from logging import getLogger
from typing import Any
from uuid import UUID

from redis.asyncio import Redis

from byoda.data_import.scrape_exchange_youtube import CHANNEL_ENTITY
from byoda.data_import.scrape_exchange_youtube import VIDEO_ENTITY
from byoda.data_import.scrape_exchange_youtube import (
    ScrapeExchangeNotFound,
)
from byoda.data_import.scrape_exchange_youtube import (
    ScrapeExchangeYouTubeClient,
)
from byoda.datatypes import DataRequestType
from byoda.models.data_api_models import Asset
from byoda.models.data_api_models import Channel
from byoda.util.api_client.data_api_client import DataApiClient

from .row import IndexRow
from .scrape_mapper import channel_payload_to_channel
from .scrape_mapper import payload_to_asset
from .write_queue import WriteOp
from .write_queue import WriteQueue
from .write_queue import WriteRequest
from .writer import detail_cache_key

_LOGGER: Logger = getLogger(__name__)

LAZY404_PREFIX: str = 'lazy404:'
LAZY404_TTL: int = 604800
CHANNEL_CACHE_PREFIX: str = 'detail:channel:'
DRAND_USERNAME: str = 'drand'
BOINKO_SCHEMA_USERNAME: str = 'boinko'


def pod_channel_cache_key(member_id: UUID, channel_id: UUID) -> str:
    '''
    Return the dragonfly-cache key for a pod's channel detail.
    '''

    return f'detail:pod_channel:{member_id}:{channel_id}'


class DetailUnavailable(Exception):
    '''
    Raised when a detail cannot be fetched because of a non-404 failure.
    '''


async def query_pod_asset(
    member_id: UUID,
    asset_id: UUID,
    asset_class_name: str,
    tls_secret: Any,
) -> Asset | None:
    '''
    Query a pod's data API for one asset.
    '''

    data_filter: dict[str, dict[str, object]] = {
        'asset_id': {'eq': asset_id}
    }
    try:
        resp: Any = await DataApiClient.call(
            tls_secret.service_id,
            asset_class_name,
            action=DataRequestType.QUERY,
            secret=tls_secret,
            network=tls_secret.network,
            member_id=member_id,
            data_filter=data_filter,
            first=1,
        )
    except Exception as exc:
        # A pod that is down or slow is not a missing asset
        raise DetailUnavailable(
            f'Data API call to member {member_id} failed: {exc}'
        ) from exc

    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise DetailUnavailable(
            f'Data API of member {member_id} returned {resp.status_code}'
        )

    try:
        data: dict[str, Any] = resp.json()
    except Exception as exc:
        raise DetailUnavailable(
            f'Data API of member {member_id} returned invalid JSON'
        ) from exc

    if not data:
        return None

    edges: list[Any] = data.get('edges') or []
    if not edges:
        return None

    first_edge: Any = edges[0]
    node: Any = (
        first_edge.get('node') if isinstance(first_edge, dict) else None
    )
    if not isinstance(node, dict):
        return None

    return Asset.model_validate(node)


async def query_pod_channel(
    member_id: UUID,
    channel_id: UUID,
    tls_secret: Any,
) -> Channel | None:
    '''
    Query a pod's data API for one channel.
    '''

    data_filter: dict[str, dict[str, object]] = {
        'channel_id': {'eq': channel_id}
    }
    try:
        resp: Any = await DataApiClient.call(
            tls_secret.service_id,
            'channels',
            action=DataRequestType.QUERY,
            secret=tls_secret,
            network=tls_secret.network,
            member_id=member_id,
            data_filter=data_filter,
            first=1,
        )
    except Exception as exc:
        raise DetailUnavailable(
            f'Data API call to member {member_id} failed: {exc}'
        ) from exc

    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise DetailUnavailable(
            f'Data API of member {member_id} returned {resp.status_code}'
        )

    try:
        data: dict[str, Any] = resp.json()
    except Exception as exc:
        raise DetailUnavailable(
            f'Data API of member {member_id} returned invalid JSON'
        ) from exc

    if not data:
        return None

    edges: list[Any] = data.get('edges') or []
    if not edges:
        return None

    first_edge: Any = edges[0]
    node: Any = (
        first_edge.get('node') if isinstance(first_edge, dict) else None
    )
    if not isinstance(node, dict):
        return None

    return Channel.model_validate(node)


def _timestamp_key(node: dict[str, Any]) -> tuple[int, int, Any]:
    value: Any = node.get('last_modified_timestamp')
    if value is None or value == '' or isinstance(value, bool):
        return (0, 0, 0)
    if isinstance(value, (int, float)):
        return (1, 0, float(value))
    return (1, 1, str(value))


def _pick_drand_node(nodes: list[dict]) -> dict | None:
    candidates: list[dict] = [
        node for node in nodes
        if isinstance(node, dict)
        and node.get('username') == DRAND_USERNAME
        and node.get('schema_username') == BOINKO_SCHEMA_USERNAME
    ]
    if not candidates:
        return None
    return max(candidates, key=_timestamp_key)


class DetailService:
    '''
    Fetches and caches detail records and applies the lazy-delete rule.
    '''

    def __init__(
        self,
        scrape_client: ScrapeExchangeYouTubeClient,
        cache: Redis,
        store: Redis,
        queue: WriteQueue,
        ttl: int = 3600,
        lazy_delete_after: int = 3600,
        clock: Callable[[], float] = time.time,
        *,
        pod_secret: Any = None,
        asset_class_name: str = 'public_assets',
    ) -> None:
        self.scrape_client: ScrapeExchangeYouTubeClient = scrape_client
        self.cache: Redis = cache
        self.store: Redis = store
        self.queue: WriteQueue = queue
        self.ttl: int = ttl
        self.lazy_delete_after: int = lazy_delete_after
        self.clock: Callable[[], float] = clock
        self.pod_secret: Any = pod_secret
        self.asset_class_name: str = asset_class_name

    async def _get_cached(self, key: str) -> str | None:
        value: Any = await self.cache.get(key)
        if value is None:
            return None
        if isinstance(value, (bytes, bytearray)):
            return value.decode()
        return value

    async def scrape_asset(self, row: IndexRow) -> Asset | None:
        video_id: str = row.publisher_asset_id
        key: str = detail_cache_key(UUID(row.asset_id))

        cached: str | None = await self._get_cached(key)
        if cached is not None:
            return Asset.model_validate_json(cached)

        try:
            nodes: list[dict] = await self.scrape_client.content_records(
                VIDEO_ENTITY, video_id
            )
        except ScrapeExchangeNotFound:
            return await self._handle_404(video_id)
        except Exception as exc:
            raise DetailUnavailable(
                f'Scrape.Exchange content fetch failed for {video_id}: {exc}'
            ) from exc

        node: dict | None = _pick_drand_node(nodes)
        data_url: str | None = (
            node.get('data_url') if isinstance(node, dict) else None
        )
        if not node or not data_url:
            return await self._handle_404(video_id)

        try:
            payload: dict[str, object] = await self.scrape_client\
                .fetch_payload(data_url)
            asset: Asset = payload_to_asset(payload)
        except Exception as exc:
            raise DetailUnavailable(
                f'Scrape.Exchange payload fetch failed for {video_id}: {exc}'
            ) from exc

        await self.store.delete(f'{LAZY404_PREFIX}{video_id}')
        await self.cache.set(key, asset.model_dump_json(), ex=self.ttl)
        return asset

    async def pod_asset(self, row: IndexRow) -> Asset | None:
        asset_id: UUID = UUID(row.asset_id)
        key: str = detail_cache_key(asset_id)

        cached: str | None = await self._get_cached(key)
        if cached is not None:
            return Asset.model_validate_json(cached)

        if self.pod_secret is None:
            raise DetailUnavailable('No secret configured for pod calls')

        try:
            asset: Asset | None = await query_pod_asset(
                UUID(row.origin),
                asset_id,
                self.asset_class_name,
                self.pod_secret,
            )
        except DetailUnavailable:
            raise
        except Exception as exc:
            raise DetailUnavailable(
                f'Pod asset query failed for {asset_id}: {exc}'
            ) from exc

        if asset is None:
            return None

        await self.cache.set(key, asset.model_dump_json(), ex=self.ttl)
        return asset

    async def scrape_channel(
        self, publisher_channel_id: str,
    ) -> Channel | None:
        key: str = f'{CHANNEL_CACHE_PREFIX}{publisher_channel_id}'

        cached: str | None = await self._get_cached(key)
        if cached is not None:
            return Channel.model_validate_json(cached)

        try:
            page: dict[str, Any] = await self.scrape_client.filter(
                CHANNEL_ENTITY,
                platform_content_id=publisher_channel_id,
                username=DRAND_USERNAME,
            )
        except Exception as exc:
            raise DetailUnavailable(
                f'Scrape.Exchange channel filter failed for '
                f'{publisher_channel_id}: {exc}'
            ) from exc

        edges: list[Any] = (
            page.get('edges') or [] if isinstance(page, dict) else []
        )
        if not edges:
            return None

        first_edge: Any = edges[0]
        node: Any = (
            first_edge.get('node') if isinstance(first_edge, dict) else None
        )
        data_url: str | None = (
            node.get('data_url') if isinstance(node, dict) else None
        )
        if not data_url:
            return None

        try:
            payload: dict[str, object] = await self.scrape_client\
                .fetch_payload(data_url)
            channel: Channel = channel_payload_to_channel(payload)
        except Exception as exc:
            raise DetailUnavailable(
                f'Scrape.Exchange channel fetch failed for '
                f'{publisher_channel_id}: {exc}'
            ) from exc

        await self.cache.set(key, channel.model_dump_json(), ex=self.ttl)
        return channel

    async def pod_channel(
        self, member_id: UUID, channel_id: UUID
    ) -> Channel | None:
        key: str = pod_channel_cache_key(member_id, channel_id)

        cached: str | None = await self._get_cached(key)
        if cached is not None:
            return Channel.model_validate_json(cached)

        if self.pod_secret is None:
            raise DetailUnavailable('No secret configured for pod calls')

        try:
            channel: Channel | None = await query_pod_channel(
                member_id, channel_id, self.pod_secret
            )
        except DetailUnavailable:
            raise
        except Exception as exc:
            raise DetailUnavailable(
                f'Pod channel query failed for {channel_id}: {exc}'
            ) from exc

        if channel is None:
            return None

        await self.cache.set(key, channel.model_dump_json(), ex=self.ttl)
        return channel

    async def _handle_404(self, video_id: str) -> None:
        marker_key: str = f'{LAZY404_PREFIX}{video_id}'
        now: float = self.clock()

        created: Any = await self.store.set(
            marker_key, now, nx=True, ex=LAZY404_TTL
        )
        if created:
            return None

        existing: Any = await self.store.get(marker_key)
        if existing is None:
            await self.store.set(marker_key, now, nx=True, ex=LAZY404_TTL)
            return None

        try:
            raw: Any = (
                existing.decode()
                if isinstance(existing, (bytes, bytearray))
                else existing
            )
            stored: float = float(raw)
        except (TypeError, ValueError):
            await self.store.set(marker_key, now, ex=LAZY404_TTL)
            return None

        if now - stored >= self.lazy_delete_after:
            await self.queue.put(
                WriteRequest(
                    op=WriteOp.SCRAPE_LAZY_DELETE, video_id=video_id
                )
            )
            await self.store.delete(marker_key)

        return None
