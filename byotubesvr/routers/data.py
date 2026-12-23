'''
/service/data API

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2023, 2024, 2025, 2026
:license    : GPLv3
'''

from uuid import UUID
from logging import Logger
from logging import getLogger

from fastapi import APIRouter
from fastapi import Request
from fastapi import HTTPException
from fastapi.responses import ORJSONResponse

from byoda.models.data_api_models import AssetDetailResponse
from byoda.models.data_api_models import Channel
from byoda.models.data_api_models import ListingAsset
from byoda.models.data_api_models import PageInfoResponse
from byoda.models.data_api_models import EdgeResponse
from byoda.models.data_api_models import QueryResponseModel
from byoda.models.data_api_models import ChannelShortcutResponse
from byoda.models.data_api_models import ChannelShortcutValueResponseModel

from byoda.datacache.channel_cache import ChannelCache

from byoda import config

from byotubesvr.catalogue.detail import DetailUnavailable
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.queries import ListSelector
from byotubesvr.catalogue.queries import ListSort
from byotubesvr.catalogue.queries import alternative_sources
from byotubesvr.catalogue.queries import detail_row
from byotubesvr.catalogue.queries import list_videos
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable

_LOGGER: Logger = getLogger(__name__)

router: APIRouter = APIRouter(prefix='/api/v1/service', dependencies=[])

DEFAULT_PAGING_SIZE: int = 20

MAX_PAGE_SIZE: int = 100


async def _to_listing_asset(row: IndexRow) -> ListingAsset:
    names: list[str] = await config.category_dictionary.names_for(
        row.category_ids
    )
    return ListingAsset.from_row(row, names)


@router.get('/data', status_code=200, response_class=ORJSONResponse)
async def get_data(request: Request,
                   sort: str = ListSort.RECENT.value,
                   category: str | None = None,
                   publisher_channel_id: str | None = None,
                   member_id: UUID | None = None,
                   channel_id: UUID | None = None,
                   short: bool | None = None,
                   first: int = DEFAULT_PAGING_SIZE,
                   after: str | None = None
                   ) -> QueryResponseModel[ListingAsset]:
    '''
    Return one page of listed videos for the given selectors.

    This API does not require authentication, it needs to be rate
    limited by the reverse proxy (TODO: security)
    '''

    log_data: dict[str, any] = {
        'remote_addr': request.client.host,
        'api': 'api/v1/service/data',
        'method': 'GET',
        'sort': sort,
        'category': category,
        'publisher_channel_id': publisher_channel_id,
        'member_id': member_id,
        'channel_id': channel_id,
        'short': short,
        'first': first,
        'after': after,
    }
    _LOGGER.debug('Data API request received', extra=log_data)

    try:
        selector: ListSelector = ListSelector(
            sort=ListSort(sort),
            category=category,
            publisher_channel_id=publisher_channel_id,
            member_id=member_id,
            channel_id=channel_id,
            short=short,
        )
        rows, has_next = await list_videos(
            config.manticore,
            config.category_dictionary,
            config.cursor_secret,
            selector,
            first,
            after,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    edges: list[EdgeResponse[ListingAsset]] = []
    for row, cursor in rows:
        edges.append(
            EdgeResponse(
                cursor=cursor,
                origin=UUID(row.origin),
                node=await _to_listing_asset(row),
            )
        )

    end_cursor: str | None = edges[-1].cursor if edges else None
    page = PageInfoResponse(
        has_next_page=has_next, end_cursor=end_cursor
    )

    return QueryResponseModel(
        total_count=len(edges),
        edges=edges,
        page_info=page,
    )


@router.get('/asset', status_code=200, response_class=ORJSONResponse)
async def get_asset(request: Request,
                    asset_id: UUID,
                    member_id: UUID | None = None
                    ) -> AssetDetailResponse:
    '''
    Return the full asset detail for one video.

    This API does not require authentication, it needs to be rate
    limited by the reverse proxy (TODO: security)
    '''

    log_data: dict[str, any] = {
        'remote_addr': request.client.host,
        'api': 'api/v1/service/asset',
        'method': 'GET',
        'asset_id': asset_id,
        'member_id': member_id,
    }
    _LOGGER.debug('Asset API request received', extra=log_data)

    row: IndexRow | None = await detail_row(
        config.manticore, asset_id, member_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail='Asset not found')

    detail_service = config.detail_service
    alternatives: list[ListingAsset] = []

    try:
        if row.source_table == SourceTable.SCRAPE.value:
            asset = await detail_service.scrape_asset(row)
            if asset is None:
                raise HTTPException(
                    status_code=404, detail='Asset not found'
                )
            alt_rows: list[IndexRow] = await alternative_sources(
                config.manticore, row.publisher_asset_id
            )
            for alt_row in alt_rows:
                alternatives.append(await _to_listing_asset(alt_row))
        else:
            asset = await detail_service.pod_asset(row)
            if asset is None:
                raise HTTPException(
                    status_code=404, detail='Asset not found'
                )
    except DetailUnavailable as exc:
        _LOGGER.debug(
            'Asset detail unavailable',
            extra=log_data | {'exception': str(exc)},
        )
        raise HTTPException(status_code=502, detail='Asset unavailable')

    return AssetDetailResponse(
        cursor=str(row.asset_id),
        origin=UUID(row.origin),
        node=asset,
        alternative_sources=alternatives,
    )


@router.get('/channel', status_code=200, response_class=ORJSONResponse)
async def get_channel(request: Request,
                      publisher_channel_id: str | None = None,
                      member_id: UUID | None = None,
                      channel_id: UUID | None = None
                      ) -> EdgeResponse[Channel]:
    '''
    Return one channel, either from scrape.exchange or from a pod.

    This API does not require authentication, it needs to be rate
    limited by the reverse proxy (TODO: security)
    '''

    log_data: dict[str, any] = {
        'remote_addr': request.client.host,
        'api': '/api/v1/service/channel',
        'method': 'GET',
        'publisher_channel_id': publisher_channel_id,
        'member_id': member_id,
        'channel_id': channel_id,
    }
    _LOGGER.debug('Channel API received', extra=log_data)

    has_scrape: bool = bool(publisher_channel_id)
    has_pod: bool = member_id is not None or channel_id is not None
    if has_scrape and has_pod:
        raise HTTPException(
            status_code=400,
            detail='publisher_channel_id and pod selectors cannot be combined',
        )
    if has_pod and (member_id is None or channel_id is None):
        raise HTTPException(
            status_code=400,
            detail='member_id and channel_id must be given together',
        )
    if not has_scrape and not has_pod:
        raise HTTPException(
            status_code=400,
            detail='either publisher_channel_id or member_id and channel_id'
                   ' must be given',
        )

    detail_service = config.detail_service
    try:
        if has_scrape:
            channel: Channel | None = await detail_service.scrape_channel(
                publisher_channel_id
            )
            origin: UUID = ORIGIN_SCRAPE_EXCHANGE
            cursor: str = publisher_channel_id
        else:
            channel = await detail_service.pod_channel(
                member_id, channel_id
            )
            origin = member_id
            cursor = str(channel_id)
    except DetailUnavailable as exc:
        _LOGGER.debug(
            'Channel detail unavailable',
            extra=log_data | {'exception': str(exc)},
        )
        raise HTTPException(status_code=502, detail='Channel unavailable')

    if channel is None:
        raise HTTPException(status_code=404, detail='Channel not found')

    return EdgeResponse(cursor=cursor, origin=origin, node=channel)


@router.get('/channel/shortcut', status_code=200)
async def get_channel_shortcut(request: Request, shortcut: str
                               ) -> ChannelShortcutResponse:
    '''
    Returns the member_id and creator name for the shortcut

    This API does not require authentication, it needs to be rate
    limited by the reverse proxy (TODO: security)
    '''

    log_data: dict[str, str] = {
        'remote_addr': request.client.host,
        'api': '/api/v1/service/channel/shortcut',
        'method': 'GET',
        'shortcut': shortcut,
    }

    channel_cache: ChannelCache = config.channel_cache

    _LOGGER.debug('Channel shortcut API received', extra=log_data)

    try:
        member_id: UUID
        creator: str
        member_id, creator = await channel_cache.get_shortcut(shortcut)
        log_data['member_id'] = member_id
        log_data['creator'] = creator
    except FileNotFoundError:
        _LOGGER.debug('Shortcut does not exist', extra=log_data)
        raise HTTPException(status_code=404, detail='Unknown channel shortcut')
    except ValueError as exc:
        _LOGGER.debug(
            'Invalid shortcut', extra=log_data | {'exception': str(exc)}
        )
        raise HTTPException(status_code=400, detail='Invalid shortcut')
    except Exception as exc:
        _LOGGER.debug(
            'Shortcut lookup failure', extra=log_data | {'exception': str(exc)}
        )

    if not member_id or not creator:
        _LOGGER.debug('No data found for shortcut', extra=log_data)

    return ChannelShortcutResponse(member_id=member_id, creator=creator)


@router.get('/channel/shortcut_by_value', status_code=200)
def get_channel_shortcut_value(request: Request, member_id: UUID, creator: str
                               ) -> ChannelShortcutValueResponseModel:
    '''
    Returns the value of the shortcut for the given member_id and creator

    This API does not require authentication, it needs to be rate
    limited by the reverse proxy (TODO: security)
    '''

    log_data: dict[str, str] = {
        'remote_addr': request.client.host,
        'api': '/api/v1/service/channel/shortcut',
        'method': 'GET',
        'creator': creator,
        'member_id': 'member_id'
    }

    shortcut: str = ChannelCache.get_shortcut_value(member_id, creator)
    log_data['shortcut'] = shortcut
    _LOGGER.debug('Generate shotcut API request received', extra=log_data)
    return {'shortcut': shortcut}
