'''
Map pod asset nodes to catalogue index rows

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from typing import Any
from uuid import UUID

from .categories import CategoryDictionary
from .identity import pod_doc_id
from .identity import pod_source_key
from .row import IndexRow
from .row import SourceTable
from .scrape_mapper import _as_float
from .scrape_mapper import _as_int
from .scrape_mapper import _as_str
from .scrape_mapper import _category_names
from .scrape_mapper import _parse_timestamp_ms
from .scrape_mapper import _tri_state
from .scrape_mapper import _widest_thumbnail_url


def _first_timestamp_ms(node: dict[str, Any]) -> int:
    '''
    Return published_timestamp in ms, falling back to created_timestamp.
    '''

    published: int | None = _parse_timestamp_ms(
        node.get('published_timestamp')
    )
    if published is not None:
        return published

    created: int | None = _parse_timestamp_ms(
        node.get('created_timestamp')
    )
    return created if created is not None else 0


def _thumbnail_value(node: dict[str, Any]) -> object:
    thumbnails: object = node.get('video_thumbnails')
    if thumbnails is None:
        thumbnails = node.get('thumbnails')
    return thumbnails


async def pod_node_to_row(
    member_id: UUID,
    node: dict,
    categories: CategoryDictionary,
    now_ms: int,
) -> IndexRow:
    '''
    Map a pod's contract v3 asset node to an IndexRow.

    The pod asset has no update timestamp, so the observation time in ms is
    used as the row's version_ts.
    '''

    asset_id: UUID = UUID(str(node['asset_id']))

    channel_id_raw: object = node.get('channel_id')
    channel_id: str = (
        str(channel_id_raw) if channel_id_raw else ''
    )

    category_ids: list[int] = await categories.ids_for(
        _category_names(node.get('categories'))
    )

    return IndexRow(
        doc_id=pod_doc_id(member_id, asset_id, 0),
        title=_as_str(node.get('title')),
        channel_name=_as_str(node.get('publisher_channel')),
        source_table=SourceTable.POD.value,
        source_key=pod_source_key(member_id, asset_id),
        asset_id=str(asset_id),
        origin=str(member_id),
        publisher_asset_id=_as_str(node.get('publisher_asset_id')),
        channel_id=channel_id,
        publisher_channel_id=_as_str(node.get('publisher_channel_id')),
        published_ts=_first_timestamp_ms(node),
        ingested_ts=now_ms,
        version_ts=now_ms,
        view_count=_as_int(node.get('publisher_views')),
        like_count=_as_int(node.get('publisher_likes')),
        duration=_as_float(node.get('duration')),
        is_short=node.get('screen_orientation_horizontal') is False,
        category_ids=category_ids,
        locale=_as_str(node.get('locale')),
        is_family_safe=_tri_state(node.get('is_family_safe')),
        age_restricted=_tri_state(node.get('age_restricted')),
        thumbnail_url=_widest_thumbnail_url(_thumbnail_value(node)),
        asset_url=_as_str(node.get('asset_url')),
        ingest_status=_as_str(node.get('ingest_status')),
    )
