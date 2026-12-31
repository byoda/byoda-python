'''
API search APIs for both addressbook and byo.tube

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026, 2024
:license    : GPLv3
'''

from logging import Logger
from logging import getLogger
from uuid import UUID

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import ORJSONResponse

from byoda.models.data_api_models import EdgeResponse as Edge
from byoda.models.data_api_models import ListingAsset

from byoda import config

from byotubesvr.catalogue.identity import edge_origin
from byotubesvr.catalogue.queries import search_videos
from byotubesvr.catalogue.row import IndexRow

_LOGGER: Logger = getLogger(__name__)

router = APIRouter(prefix='/api/v1/service', dependencies=[])


@router.get('/search/asset', response_class=ORJSONResponse)
async def get_asset(request: Request, text: str, offset: int = 0,
                    num: int = 10) -> list[Edge[ListingAsset]]:
    '''
    Search the catalogue by title and channel name.

    This API does not require authentication, it needs to be rate
    limited by the reverse proxy (TODO: security)
    '''

    _LOGGER.debug(
        f'GET Search API called for from {request.client.host} with search '
        f'parameter {text}'
    )

    try:
        rows: list[tuple[IndexRow, str]] = await search_videos(
            config.manticore, text, offset, num
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    edges: list[Edge[ListingAsset]] = []
    for row, cursor in rows:
        names: list[str] = await config.category_dictionary.names_for(
            row.category_ids
        )
        edges.append(
            Edge(
                cursor=cursor,
                **edge_origin(UUID(row.origin)),
                node=ListingAsset.from_row(row, names),
            )
        )

    return edges
