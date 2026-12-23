'''
Manticore table schemas for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from .row import SourceTable

TABLES: dict[SourceTable, str] = {
    SourceTable.SCRAPE: 'scrape_videos',
    SourceTable.POD: 'pod_videos',
}
DISTRIBUTED_TABLE: str = 'videos'
LISTABLE_SQL: str = (
    'deleted=0 AND lazy_deleted=0 AND hidden_dedup=0 AND unhealthy=0'
)

SCRAPE_RT_MEM_LIMIT: str = '1G'
# The default is twice the core count
SCRAPE_OPTIMIZE_CUTOFF: int = 4

_TABLE_OPTIONS: str = (
    "engine='columnar' min_prefix_len='2' charset_table='non_cont' "
    "ngram_len='1' ngram_chars='cjk'"
)

# Manticore's int is unsigned 32-bit, so the -1/0/1 safety flags use the
# signed bigint type.
_COLUMNS: str = '''
    title text indexed stored,
    channel_name text indexed stored,
    source_table string,
    source_key string,
    asset_id string,
    origin string,
    publisher_asset_id string,
    channel_id string,
    publisher_channel_id string,
    channel_handle string,
    published_ts bigint,
    ingested_ts bigint,
    version_ts bigint,
    view_count bigint,
    like_count bigint,
    duration float,
    is_short bool,
    category_ids multi64,
    locale string,
    is_family_safe bigint,
    age_restricted bigint,
    thumbnail_url string,
    channel_thumbnail_url string,
    embed_url string,
    watch_url string,
    asset_url string,
    ingest_status string,
    deleted bool engine='rowwise',
    lazy_deleted bool engine='rowwise',
    hidden_dedup bool engine='rowwise',
    unhealthy bool engine='rowwise',
    last_verified_ts bigint engine='rowwise',
    next_refresh_ts bigint engine='rowwise',
    refresh_failures int engine='rowwise'
'''


def create_statements() -> list[str]:
    '''
    Return the CREATE TABLE statements for both source tables and the
    distributed table over them.
    '''

    statements: list[str] = []
    for table, table_name in TABLES.items():
        options: str = _TABLE_OPTIONS
        if table == SourceTable.SCRAPE:
            # Bigger RAM chunks keep the disk chunk count, which every
            # query visits, low (docs/byotube-index-benchmark.md)
            options += (
                f" rt_mem_limit='{SCRAPE_RT_MEM_LIMIT}'"
                f" optimize_cutoff='{SCRAPE_OPTIMIZE_CUTOFF}'"
            )
        statements.append(
            f'CREATE TABLE IF NOT EXISTS {table_name} ({_COLUMNS}) '
            f'{options}'
        )
    statements.append(
        f'CREATE TABLE IF NOT EXISTS {DISTRIBUTED_TABLE} '
        "type='distributed' local='scrape_videos' local='pod_videos'"
    )

    return statements
