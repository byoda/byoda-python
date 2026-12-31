'''
Pydantic model used for REST Data API queries

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2023, 2024, 2025, 2026
:license    : GPLv3
'''


from uuid import UUID
from typing import Generic
from typing import TypeVar

from logging import Logger
from logging import getLogger
from datetime import datetime
from datetime import timezone
from typing_extensions import Annotated

from opentelemetry.trace import get_tracer
from opentelemetry.sdk.trace import Tracer

from pydantic import Field
from pydantic import FieldValidationInfo
from pydantic.functional_validators import AfterValidator
from pydantic.functional_validators import BeforeValidator
from pydantic import BaseModel as PydanticBaseModel
from pydantic import model_validator

from byoda.datatypes import IdType, PubSubMessageAction
from byoda.datatypes import Currency
from byoda.datatypes import AnyScalarType, DataFilterType, FlatDataFilterType
from byoda.datamodel.filter_expression import (
    validate_filter_structure,
    validate_single_filter,
    validate_required_single_filter,
    validate_counter_filter,
    validate_updates_filter,
)
from byoda.datatypes import MonetizationType

from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable

from byoda.limits import MAX_FIELD_NAME_LENGTH
from byoda.limits import MAX_OBJECT_FIELD_COUNT
from byoda.limits import MAX_PAGE_LENGTH
from byoda.limits import MAX_RELATIONS_QUERY_COUNT
from byoda.limits import MAX_RELATIONS_QUERY_LEN

_LOGGER: Logger = getLogger(__name__)
TRACER: Tracer = get_tracer(__name__)

ReadFilter = Annotated[
    DataFilterType, BeforeValidator(validate_filter_structure)
]
SingleFilter = Annotated[
    FlatDataFilterType, BeforeValidator(validate_single_filter)
]
UpdatesFilter = Annotated[
    FlatDataFilterType, BeforeValidator(validate_updates_filter)
]
RequiredSingleFilter = Annotated[
    FlatDataFilterType, BeforeValidator(validate_required_single_filter)
]
CounterFilterInput = Annotated[
    DataFilterType, BeforeValidator(validate_counter_filter)
]

DEFAULT_PAGE_LENGTH: int = 20

# Version of the format of the signature of recursive queries
SIGNATURE_FORMAT_VERSION: int = 4


class BaseModel(PydanticBaseModel):
    class Config:
        # Disabled because of potential to cause outage
        # extra: str = 'forbid'
        pass


# This is a generic model for NetworkLink. Service schemas must include
# these three fields and match their definitions but may add additional fields.
class NetworkLink(BaseModel):
    created_timestamp: datetime = Field(
        description='time the network link was created'
    )
    member_id: UUID = Field(description='The UUID of the other member')
    relation: str = Field(
        description='What relation you have with the other member'
    )


def check_positive(v: int) -> FieldValidationInfo:
    assert v >= 0
    return v


def check_page_length(v: int | None) -> int:
    if v is None:
        return DEFAULT_PAGE_LENGTH

    if not 0 <= v <= MAX_PAGE_LENGTH:
        raise ValueError(f'first must be between 0 and {MAX_PAGE_LENGTH}')

    return v


def check_positive_or_none(v: int | None) -> FieldValidationInfo:
    assert v is None or v >= 0
    return v


def check_field_string_length(v: str) -> FieldValidationInfo:
    assert len(v or '') < MAX_FIELD_NAME_LENGTH
    return v


def check_fields(v: set[str]) -> FieldValidationInfo:
    assert len(v or []) <= MAX_OBJECT_FIELD_COUNT
    for field in v or []:
        assert len(field) < MAX_FIELD_NAME_LENGTH
    return v


def check_relations(v: str) -> FieldValidationInfo:
    assert len(v or []) <= MAX_RELATIONS_QUERY_COUNT
    for relation in v or []:
        assert len(relation) < MAX_RELATIONS_QUERY_LEN

    return v


def check_signature_format_version(v: int | None) -> int | None:
    if v is not None and v != SIGNATURE_FORMAT_VERSION:
        raise ValueError('Unsupported signature format version')
    return v


def check_origin_signature_fields(
    origin_signature: str | None,
    origin_pq_signature: str | None,
    signature_format_version: int | None,
) -> None:
    values: tuple[object | None, ...] = (
        origin_signature,
        origin_pq_signature,
        signature_format_version,
    )
    present: list[bool] = [value is not None for value in values]
    if any(present) and not all(present):
        raise ValueError(
            'origin_signature, origin_pq_signature and '
            'signature_format_version must all be present or all absent'
        )
    if (all(present)
            and signature_format_version != SIGNATURE_FORMAT_VERSION):
        raise ValueError('Unsupported signature format version')


def check_signed_request(request: 'QueryModel | RemoteWriteModel') -> None:
    check_origin_signature_fields(
        request.origin_signature,
        request.origin_pq_signature,
        request.signature_format_version,
    )

    if request.origin_signature is None:
        if (request.origin_member_id is not None
                or request.origin_depth is not None):
            raise ValueError(
                'origin_member_id and origin_depth require a signature'
            )
    elif (request.origin_member_id is None or request.origin_depth is None
            or request.query_id is None or request.timestamp is None):
        raise ValueError(
            'A signed request must have values for origin_member_id, '
            'origin_depth, query_id and timestamp'
        )


class QueryModel(BaseModel):
    fields: Annotated[set[str] | None, AfterValidator(check_fields)] = Field(
        default=None,
        description=(
            'Fields that must be included in the returned data. If this list '
            'is empty, data for all fields will be returned. If one or more'
            'fields are specified, the data for these fields will be included '
            'but the response may contain data for additional fields. The '
            'primary use case for this parameter is to leave out fields that '
            'are arrays of objects, which can be very large. Specification of '
            'fields not defined in schema will be ignored.'
        )
    )

    query_id: UUID | None = Field(
        default=None,
        description='query id, required for queries with depth > 0'
    )

    filter: ReadFilter | None = Field(
        default=None,
        description='filter to apply to the results of the query'
    )

    first: Annotated[int | None, AfterValidator(check_page_length)] = \
        Field(
            default=DEFAULT_PAGE_LENGTH,
            description=f'number of records to return, up to {MAX_PAGE_LENGTH}'
        )

    after: str | None = Field(
        default=None, description='cursor to return records after'
    )

    after_rowid: int | None = Field(
        default=None, description='row ID to return records after on one pod'
    )

    depth: Annotated[int, AfterValidator(check_positive)] = Field(
        default=0,
        description='depth of (recursive) query, 0 means no recursion'
    )

    relations: Annotated[list[str] | None, AfterValidator(check_relations)] = \
        Field(
            default=None, description='relations to send recursive query to'
        )

    remote_member_id: UUID | None = Field(
        default=None, description='remote member id to send recursive query to'
    )

    timestamp: datetime | None = Field(
        default_factory=lambda: datetime.now(tz=timezone.utc),
        description=(
            'timestamp of query, used for expiring queries that are too old'
        )
    )

    origin_member_id: UUID | None = Field(
        default=None, description='origin member id of a recursive query'
    )

    origin_depth: Annotated[
        int | None, AfterValidator(check_positive_or_none)
    ] = Field(
        default=None, description=(
            'depth of the recursive query as requested by the originator. '
            'Unlike depth, it does not change when the query is forwarded'
        )
    )

    origin_signature: str | None = Field(
        default=None, description=(
            'signature of a recursive query, '
            'signed by the originater of the query'
        )
    )

    origin_pq_signature: str | None = Field(
        default=None, description=(
            'post-quantum signature of a recursive query, '
            'signed by the originater of the query'
        )
    )

    signature_format_version: Annotated[
        int | None, AfterValidator(
            check_signature_format_version
        )
    ] = Field(default=None, description='signature format version')

    @model_validator(mode='after')
    def check_origin_signatures(self) -> 'QueryModel':
        check_signed_request(self)
        return self


class ProxyQueryModel(BaseModel):
    # Used by BYO.Tube Lite Query proxy. This is a subset of the fields of
    # the QueryModel as BT Lite API proxy does not support recursive queries
    data_class: str = Field(
        description='The class for the data to query'
    )

    fields: Annotated[set[str] | None, AfterValidator(check_fields)] = Field(
        default=None,
        description=(
            'Fields that must be included in the returned data. If this list '
            'is empty, data for all fields will be returned. If one or more'
            'fields are specified, the data for these fields will be included '
            'but the response may contain data for additional fields. The '
            'primary use case for this parameter is to leave out fields that '
            'are arrays of objects, which can be very large. Specification of '
            'fields not defined in schema will be ignored.'
        )
    )

    query_id: UUID | None = Field(
        default=None,
        description='query id, required for queries with depth > 0'
    )

    filter: ReadFilter | None = Field(
        default=None,
        description='filter to apply to the results of the query'
    )

    first: Annotated[int | None, AfterValidator(check_page_length)] = \
        Field(
            default=DEFAULT_PAGE_LENGTH,
            description=f'number of records to return, up to {MAX_PAGE_LENGTH}'
        )

    after: str | None = Field(
        default=None, description='cursor to return records after'
    )

    remote_member_id: UUID | None = Field(
        default=None, description='remote member id to send recursive query to'
    )


TypeX = TypeVar('TypeX')


class EdgeResponse(BaseModel, Generic[TypeX]):
    cursor: str
    origin_id: str
    origin_id_type: IdType
    host_member_id: UUID
    node: TypeX
    rowid: int | None = None
    expires_at: int | None = None


class PageInfoResponse(BaseModel):
    has_next_page: bool
    end_cursor: str | None
    end_rowid: int | None = None


class QueryResponseModel(BaseModel, Generic[TypeX]):
    total_count: int
    edges: list[EdgeResponse[TypeX]]
    page_info: PageInfoResponse


class RemoteWriteModel(BaseModel, Generic[TypeX]):
    '''
    Fields for requests to write data that other pods can forward
    '''

    data: TypeX
    query_id: UUID | None = None
    depth: Annotated[int, AfterValidator(check_positive)] = Field(
        default=0, description=(
            'maximum number of times the request can be forwarded to reach '
            'the remote member'
        )
    )
    relations: Annotated[list[str] | None, AfterValidator(check_relations)] = \
        Field(
            default=None, description=(
                'relations of the members that may be asked to forward the '
                'request to the remote member, for requests with depth > 1'
            )
        )
    remote_member_id: UUID | None = None

    # The remaining fields are set by the pod of the originator, see QueryModel
    timestamp: datetime | None = None
    origin_member_id: UUID | None = None
    origin_depth: Annotated[
        int | None, AfterValidator(check_positive_or_none)
    ] = None
    origin_signature: str | None = None
    origin_pq_signature: str | None = None
    signature_format_version: Annotated[
        int | None, AfterValidator(check_signature_format_version)
    ] = None

    @model_validator(mode='after')
    def check_origin_signatures(self) -> 'RemoteWriteModel':
        check_signed_request(self)
        if self.origin_signature and not self.remote_member_id:
            raise ValueError('A signed write must have a remote_member_id')

        return self


class AppendModel(RemoteWriteModel[TypeX], Generic[TypeX]):
    origin_class_name: str | None = Field(
        default=None, description=(
            'the class from which the data originates, can only be specified '
            'if the member of the request is the member of the pod'
        )
    )


class UpsertModel(RemoteWriteModel[TypeX], Generic[TypeX]):
    pass


class UpsertResponse(BaseModel):
    count: int
    created: bool


class ProxyAppendModel(BaseModel, Generic[TypeX]):
    data: TypeX
    data_class: str
    query_id: UUID | None = None
    remote_member_id: UUID | None = None


class MutateModel(BaseModel, Generic[TypeX]):
    query_id: UUID | None = None
    data: TypeX


class WriteSelectionModel(BaseModel):
    filter: RequiredSingleFilter | None = None
    key: dict[str, AnyScalarType] | None = None
    query_id: UUID | None = None
    depth: int = 0
    remote_member_id: UUID | None = None

    @model_validator(mode='after')
    def require_one_selector(self):
        if (self.filter is None) == (self.key is None):
            raise ValueError('Specify exactly one of filter and key')
        return self


class UpdateModel(WriteSelectionModel, Generic[TypeX]):
    data: TypeX


class DeleteModel(WriteSelectionModel):
    pass


class CounterModel(BaseModel):
    filter: CounterFilterInput | None = Field(
        default=None,
        description='filter to select what data to receive counters for'
    )
    query_id: UUID | None = None
    depth: int = Field(
        default=0,
        description='Placeholder for receiving counters for recursive queries'
    )
    relations: list[str] | None = Field(
        default=None,
        description='Placeholder for receiving counters for recursive queries'
    )


class UpdatesModel(BaseModel):
    filter: UpdatesFilter | None = Field(
        default=None,
        description='filter to select what data to receive counters for'
    )
    query_id: UUID | None = None
    depth: int = Field(
        default=0,
        description='Placeholder for receiving counters for recursive queries'
    )
    relations: list[str] | None = Field(
        default=None,
        description='Placeholder for receiving counters for recursive queries'
    )
    fields: list[str] | None = Field(
        default=None, description='List of fields to receive data for'
    )
    origin_id: UUID | None = Field(
        default=None, description='Origin for the data'
    )
    origin_id_type: UUID | None = Field(
        default=None, description='ID type for the origin ID'
    )
    origin_class_name: UUID | None = Field(
        default=None,
        description=(
            'Name of the "non-cache-only" class from which the data originates'
        )
    )
    origin_signature: str | None = Field(
        default=None, description=(
            'signature of a recursive query, '
            'signed by the originater of the query'
        )
    )
    origin_pq_signature: str | None = Field(
        default=None, description=(
            'post-quantum signature of a recursive query, '
            'signed by the originater of the query'
        )
    )
    signature_format_version: Annotated[
        int | None, AfterValidator(
            check_signature_format_version
        )
    ] = Field(default=None, description='signature format version')

    @model_validator(mode='after')
    def check_origin_signatures(self) -> 'UpdatesModel':
        check_origin_signature_fields(
            self.origin_signature,
            self.origin_pq_signature,
            self.signature_format_version,
        )
        return self


class UpdatesResponseModel(BaseModel):
    node: dict[str, object] = Field(description='The data that was updated')
    cursor: str = Field(description='The cursor of the updated data')
    query_id: UUID | None = Field(
        default=None,
        description='The query ID of the original Updates API request'
    )
    origin_id: str = Field(
        description='The ID of the entity that originated the data'
    )
    origin_id_type: IdType = Field(
        description='The ID type of the entity that originated the data'
    )
    origin_class_name: str | None = Field(
        default=None, description='The class that the data originates from'
    )
    hops: int = Field(
        default=0,
        description='The number of hops the update response has traveled'
    )
    action: PubSubMessageAction = PubSubMessageAction.APPEND
    key: dict | None = None
    old_counters: dict | None = None


# Fixed-configuration class for servers that don't create dataclasses
class Claim(PydanticBaseModel):
    claim_id: UUID
    issuer_id: UUID
    issuer_type: IdType
    object_type: str
    keyfield: str
    keyfield_id: UUID
    object_fields: list[str]
    requester_id: UUID
    requester_type: IdType
    signature: str
    pq_signature: str
    signature_timestamp: datetime
    signature_format_version: int
    signature_url: str
    renewal_url: str
    confirmation_url: str
    cert_fingerprint: str
    cert_expiration: datetime
    claims: list[str] | None = None


# Fixed-configuration class for servers that don't create dataclasses
class VideoThumbnail(PydanticBaseModel):
    thumbnail_id: UUID
    url: str
    width: int
    height: int
    preference: str | None = None
    size: str | None = None
    youtube_url: str | None = None
    display_hint: str | None = None


# Fixed-configuration class for servers that don't create dataclasses
class VideoChapter(PydanticBaseModel):
    chapter_id: UUID
    start: float
    end: float
    title: str | None = None


class VideoCaption(PydanticBaseModel):
    caption_id: UUID
    language_code: str
    url: str
    is_auto_generated: bool | None = None
    extension: str | None = None
    protocol: str | None = None


class VideoHeatmap(PydanticBaseModel):
    start_time: float | None = None
    end_time: float | None = None
    value: float | None = None


class VideoFormat(PydanticBaseModel):
    format_id: str | None = None
    format_note: str | None = None
    ext: str | None = None
    audio_ext: str | None = None
    video_ext: str | None = None
    protocol: str | None = None
    audio_codec: str | None = None
    video_codec: str | None = None
    container: str | None = None
    url: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    quality: float | None = None
    dynamic_range: str | None = None
    has_drm: bool | None = None
    tbr: float | None = None
    abr: float | None = None
    asr: int | None = None
    audio_channels: float | None = None
    rows: int | None = None
    cols: int | None = None
    resolution: str | None = None
    aspect_ratio: float | None = None
    format: str | None = None


class PaymentOption(PydanticBaseModel):
    payment_option_id: UUID
    amount_in_smallest_currency_unit: int
    currency: Currency
    accepted_payment_provider_ids: list[UUID] = []


# Fixed-configuration class for servers that don't create dataclasses
class Monetization(PydanticBaseModel):
    created_timestamp: datetime
    monetization_id: UUID
    monetization_type: MonetizationType
    require_burst_points: bool = False
    network_relations: list[str] = []
    payment_options: list[PaymentOption] = []


# Fixed-configuration class for servers that don't create dataclasses
class Asset(PydanticBaseModel):
    created_timestamp: datetime
    asset_id: UUID
    asset_type: str
    asset_url: str | None = None
    asset_merkle_root_hash: str | None = None
    video_thumbnails: list[VideoThumbnail] | None = None
    video_chapters: list[VideoChapter] | None = None
    video_captions: list[VideoCaption] | None = None
    encoding_profiles: list[str] | None = None
    locale: str | None = None
    default_audio_language: str | None = None
    long_title: str | None = None
    publisher_channel: str | None = None
    channel_url: str | None = None
    channel_country: str | None = None
    channel_is_verified: bool | None = None
    channel_follower_count: int | None = None
    channel_thumbnail: str | None = None
    uploaded_timestamp: datetime | None = None
    published_timestamp: datetime | None = None
    availability: str | None = None
    license: str | None = None
    content_warnings: list[str] | None = None
    claims: list[Claim] | None = None
    copyright_years: list[int] | None = None
    publisher: str | None = None
    publisher_asset_id: str | None = None
    publisher_views: int | None = None
    publisher_likes: int | None = None
    publisher_dislikes: int | None = None
    publisher_comment_count: int | None = None
    title: str | None = None
    subject: str | None = None
    contents: str | None = None
    is_live: bool | None = None
    was_live: bool | None = None
    embed_url: str | None = None
    media_type: str | None = None
    is_tv_film_video: bool | None = None
    embedable: bool | None = None
    aspect_ratio: float | None = None
    available_country_codes: list[str] | None = None
    heatmaps: list[VideoHeatmap] | None = None
    formats: list[VideoFormat] | None = None
    keywords: list[str] | None = None
    tags: list[str] | None = None
    annotations: list[str] | None = None
    categories: list[str] | None = None
    duration: float | None = None
    channel_id: UUID | None = None
    publisher_channel_id: str | None = None
    ingest_status: str | None = None
    screen_orientation_horizontal: bool | None = None
    monetizations: list[Monetization] = []
    is_family_safe: bool | None = None
    age_limit: int | None = None
    age_restricted: bool | None = None
    privacy_status: str | None = None


# Fixed-configuration class for servers that don't create dataclasses
class ExternalLink(BaseModel):
    name: str | None = Field(default=None, description='name of the link')
    priority: int | None = Field(
        default=None, description=(
            'priority of the link, informs in what order '
            'links should be presented'
        )
    )
    url: str | None = Field(default=None, description='URL of the link')


class ChannelCourseVideo(PydanticBaseModel):
    video_id: str | None = None
    title: str | None = None
    duration_label: str | None = None


class ChannelCourse(PydanticBaseModel):
    playlist_id: str | None = None
    title: str | None = None
    video_count: int | None = None
    thumbnail_url: str | None = None
    channel_id: str | None = None
    url: str | None = None
    videos: list[ChannelCourseVideo] | None = None
    created_timestamp: datetime | None = None


class ChannelPlaylist(PydanticBaseModel):
    playlist_id: str | None = None
    title: str | None = None
    video_count: int | None = None
    thumbnail_url: str | None = None
    channel_id: str | None = None
    url: str | None = None
    created_timestamp: datetime | None = None


class ChannelPost(PydanticBaseModel):
    post_id: str | None = None
    content_text: str | None = None
    published_time_text: str | None = None
    vote_count: str | None = None
    attachment_type: str | None = None
    video_id: str | None = None
    image_urls: list[str] | None = None
    poll_choices: list[str] | None = None
    channel_id: str | None = None
    url: str | None = None
    created_timestamp: datetime | None = None


class ChannelProduct(PydanticBaseModel):
    title: str | None = None
    price: str | None = None
    merchant_name: str | None = None
    thumbnail_url: str | None = None
    product_url: str | None = None
    accessibility_title: str | None = None
    channel_id: str | None = None
    created_timestamp: datetime | None = None


class ChannelLink(PydanticBaseModel):
    channel_handle: str | None = None
    subscriber_count: int | None = None


class Channel(PydanticBaseModel):
    created_timestamp: datetime | None = None
    channel_id: UUID | None = None
    channel: str | None = None
    title: str | None = None
    description: str | None = None
    keywords: list[str] | None = None
    categories: list[str] | None = None
    annotations: list[str] | None = None
    is_family_safe: bool | None = None
    country_code: str | None = None
    available_country_codes: list[str] | None = None
    channel_thumbnails: list[VideoThumbnail] | None = None
    banners: list[VideoThumbnail] | None = None
    external_urls: list[ExternalLink] | None = None
    publisher_channel_id: str | None = None
    publisher_joined_date: datetime | None = None
    publisher_rss_url: str | None = None
    publisher_verified: bool | None = None
    publisher_platform_followers: int | None = None
    publisher_platform_videos: int | None = None
    publisher_platform_views: int | None = None
    courses: list[ChannelCourse] | None = None
    playlists: list[ChannelPlaylist] | None = None
    posts: list[ChannelPost] | None = None
    merch: list[ChannelProduct] | None = None
    channel_links: list[ChannelLink] | None = None
    video_ids: list[str] | None = None
    claims: list[Claim] | None = None


class ListingAsset(BaseModel):
    asset_id: UUID
    asset_type: str = 'video'
    created_timestamp: datetime
    title: str
    publisher_channel: str | None = None
    channel_id: UUID | None = None
    publisher_channel_id: str | None = None
    channel_handle: str | None = None
    published_timestamp: datetime | None = None
    publisher_views: int | None = None
    publisher_likes: int | None = None
    duration: float | None = None
    categories: list[str] = []
    locale: str | None = None
    is_family_safe: int = -1
    age_restricted: int = -1
    thumbnail_url: str | None = None
    channel_thumbnail: str | None = None
    embed_url: str | None = None
    asset_url: str | None = None
    source: SourceTable
    origin: UUID

    @classmethod
    def from_row(cls, row: IndexRow,
                 category_names: list[str]) -> 'ListingAsset':
        published_timestamp: datetime | None = None
        if row.published_ts:
            published_timestamp = datetime.fromtimestamp(
                row.published_ts / 1000, tz=timezone.utc
            )

        channel_id: UUID | None = None
        if row.channel_id:
            channel_id = UUID(row.channel_id)

        return cls(
            asset_id=UUID(row.asset_id),
            asset_type='video',
            created_timestamp=datetime.fromtimestamp(
                row.ingested_ts / 1000, tz=timezone.utc
            ),
            title=row.title,
            publisher_channel=row.channel_name or None,
            channel_id=channel_id,
            publisher_channel_id=row.publisher_channel_id or None,
            channel_handle=row.channel_handle or None,
            published_timestamp=published_timestamp,
            publisher_views=row.view_count,
            publisher_likes=row.like_count,
            duration=row.duration,
            categories=list(category_names),
            locale=row.locale or None,
            is_family_safe=row.is_family_safe,
            age_restricted=row.age_restricted,
            thumbnail_url=row.thumbnail_url or None,
            channel_thumbnail=row.channel_thumbnail_url or None,
            embed_url=row.embed_url or None,
            asset_url=row.asset_url or row.watch_url or None,
            source=SourceTable(row.source_table),
            origin=UUID(row.origin),
        )


class AssetDetailResponse(EdgeResponse[Asset]):
    alternative_sources: list[ListingAsset] = []


class ChannelShortcutResponse(PydanticBaseModel):
    source: SourceTable
    origin: UUID
    publisher_channel_id: str | None = None
    channel_id: UUID | None = None


class ChannelShortcutValueResponseModel(PydanticBaseModel):
    shortcut: str
