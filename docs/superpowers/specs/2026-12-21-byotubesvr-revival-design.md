# byotubesvr revival: scrape.exchange catalogue and Manticore index

## Intent

byotubesvr (the BYO.Tube app server behind `api.byo.tube`) has not run for
months and no longer matches the rest of the system:

- Most of the BYO.Tube catalogue now comes from scrape.exchange, which holds
  roughly 2.4 billion YouTube video uploads and 34 million channels. A
  smaller part still comes from byoda pods that joined service 16384.
- The BYO.Tube data model changed. Service contract v3
  (`tests/collateral/byotube.json`) renamed and added asset and channel
  fields, but the pydantic `Asset` and `Channel` models in
  `byoda/models/data_api_models.py` still have the old fields (`creator`,
  `creator_thumbnail`, `thirdparty_platform_*`, ...).
- Its storage (Redis with RedisJSON and RediSearch, a Postgres lite database)
  is replaced. Nothing is migrated: BYO.Tube starts with an empty catalogue, no lite accounts and no lite data.

The goal is to bring byotubesvr back so BYO.Tube can browse and search the
scrape.exchange YouTube catalogue together with pod content, without
byotubesvr keeping a second copy of what scrape.exchange already stores.

## Goals

- byotubesvr serves a catalogue made of scrape.exchange YouTube videos and
  pod videos through one index, with one cursor per list.
- byotubesvr stores, per video, only what it needs to list, sort, filter and
  search: identifiers, title, channel, timestamps, counts, categories,
  duration, orientation and thumbnail URLs. The full metadata stays in
  scrape.exchange or in the pod and is fetched when a viewer opens a video,
  then cached for a short time.
- Title search is a BYO.Tube feature, served by a byotubesvr endpoint backed
  by Manticore Search.
- The asset and channel models match service contract v3.
- Every byotubesvr component runs on one Docker host.

## Non-goals

- No changes to scrape.exchange: no new search API, no schema markers, no new
  fields. byotubesvr uses only its existing public APIs, its message stream
  and its published Parquet archives.
- No search over the whole scrape.exchange history at launch. The index
  starts with newly ingested videos plus videos published in 2026. Older
  years can be added later with the same backfill job.
- No video media from scrape.exchange. Scrape.exchange videos play through
  YouTube's embed (`embed_url`); pod videos keep playing from the pod or CDN
  (`asset_url`).
- No change to how pods import from scrape.exchange
  (`byoda/data_import/scrape_exchange_youtube.py`).
- No changes to the pod-facing service server (svcserver) or the directory
  server.
- No changes to byotube-web. It is not live and will be refactored against
  the new byotubesvr API afterwards, so byotubesvr does not keep the field
  names or behaviour the current web app depends on.
- No data migration. Lite accounts, network links,
  reactions, settings, channel shortcuts and the old `AssetCache` start empty.
- No scrape.exchange content from uploaders other than `drand`.

## Anti-goals

- byotubesvr must not become a mirror of scrape.exchange. A design that
  stores full video payloads (descriptions, formats, captions, heatmaps) for
  scrape.exchange videos in byotubesvr fails this project even if it works.
- byotubesvr must not depend on a live scrape.exchange call to render a list
  or search page. Lists and search are served from the index alone; only the
  video detail view calls out.

## Constraints

- **Host:** byotubesvr may share its host with other services, so it must keep
  its memory bounded.
- **Key-value store:** Dragonfly instead of Redis for everything that stays
  in a key-value store.
- **Search engine:** Manticore Search. Typesense was ruled out because it
  keeps the whole index in RAM, which is too much for 1–2 billion titles.
  Meilisearch's indexing throughput at this size is its weak spot.
- **scrape.exchange message stream** (`wss://…/api/v1/messages`, see
  `scrape-api/docs/message-streams.md`):
  - Payload events carry the full asset `data`, so new videos need no extra
    fetch.
  - There is no replay after a reconnect.
  - A connection is closed (code 1013) if the client lets more than 128
    messages or 4 MiB queue up, or a send takes longer than 10 seconds. The
    consumer must read fast and batch its writes.
- **scrape.exchange Parquet archives** are readable in the
  directory set by `archive_dir`:
  - One full snapshot plus one dated archive per week.
  - Columns follow the boinko YouTube video schema 0.0.2: `video_id`,
    `title`, `channel_id`, `channel_handle`, `channel_name`,
    `published_timestamp`, `view_count`, `like_count`, `duration`,
    `categories`, `thumbnails`, `aspect_ratio`, `locale`, ...
  - Reading only the needed columns keeps the backfill I/O small.
- **scrape.exchange REST:** `POST /api/v1/filter` and
  `GET /api/v1/data/content/youtube/video/{video_id}` return an envelope with
  a `data_url`; the payload is fetched from that URL. The pod importer already
  validates and maps these payloads; its mapping is the starting point for
  mapping payloads into contract v3 assets.
- **Uploader:** only content uploaded to scrape.exchange by `drand` is used,
  in the live ingest, in the backfill and in detail fetches.
- **svcserver member database:** svcserver keeps its member cache in Redis,
  which may run on another host. The pod workers read it, so it must be
  reachable for them (with authentication, not open to the internet). byotubesvr only reads it: the updates worker no longer
  writes member metadata there. The workers also need the service 16384 secrets that
  svcserver keeps under its `root_dir`; they get a copy.
- **Frontend:** byotube-web is not live and will be refactored after this
  project, against the API this project defines. byotubesvr's responses
  follow contract v3 without compatibility shims. The endpoint paths and the
  `EdgeResponse` envelope (`cursor`, `origin`, `node`, `expires_at`) stay, so
  the refactor has a familiar starting point.

## Approaches considered

**What "not duplicating" allows.** Three options were weighed:

- (a) A thin index of references plus display fields, with full metadata
  fetched on demand and cached briefly.
- (b) Pure pass-through, querying scrape.exchange on every request.
- (c) The frontend calling scrape.exchange directly.

**Picked: (a).** (b) cannot page cleanly across two sources and has no
search, because scrape.exchange removed keyword search from `/filter`. (c)
splits the frontend over two backends and leaves pod and scrape.exchange
content unmixed.

**Where title search lives.** Three options were weighed:

- A new scrape.exchange search API, with a title field promoted into MongoDB
  and a text index or external engine.
- A BYO.Tube-side engine.
- Dragonfly `FT.SEARCH`.

**Picked: a BYO.Tube-side engine.** The search engine is Manticore. Adding
search to scrape.exchange needed schema changes and a backfill over about
2 billion stored files. Dragonfly `FT.SEARCH` keeps the whole index in
memory, which does not fit this many titles.

**Where the listing index lives.** Three options were weighed:

- A. Manticore is the single index for browsing and search, covering pod and
  scrape.exchange videos alike. Dragonfly holds only caches and the existing
  lite stores.
- B. The current Dragonfly `AssetCache` lists stay for browsing, extended
  with scrape.exchange references, and Manticore serves only search.
- C. Pod videos stay in Dragonfly, scrape.exchange videos go only into
  Manticore, and the endpoints merge the two.

**Picked: A.** B stores every video in two indexes. Its lists are fixed when
a video is written, so a new sort order or filter means rebuilding the lists.
C makes every list a two-source merge with fragile paging, and pod videos
would not be searchable next to the rest.

"One index" means one query surface. Physically it is two Manticore tables,
`scrape_videos` and `pod_videos`, behind one distributed table, so each source
keeps its own rows and row ids (see "Row identity").

**Which copy shows when a pod and scrape.exchange have the same YouTube
video.** Three options were weighed:

- (a) scrape.exchange wins.
- (b) The pod wins, but only when it is verified as the owner of the YouTube
  channel.
- (c) No deduplication: both copies show.

**Picked: (a) for launch.** byoda has no flow that verifies a pod owns a
YouTube channel. No claim is issued for it, by byoda or byomod. (b) would need
that flow first, and is a later project. Until then, trusting a pod's
`publisher_asset_id` would let any pod hide catalogue entries. (c) shows a
creator who joined through a pod twice.

## Design

### Components

| Component | Role |
|---|---|
| `byotube-api` | The existing FastAPI app (`byotubesvr/main.py`). The asset, channel and search endpoints are reimplemented on Manticore. It never writes to Manticore; lazy tombstones go through the write queue. |
| `manticore` | Manticore Search with two real-time tables, `scrape_videos` and `pod_videos`, which have the same schema. A distributed table, `videos`, sits over both. Data lives in a bind-mounted directory. |
| `index-writer` | New. **The only process that writes to Manticore.** It runs the scrape.exchange stream consumer, the backfill and gap-fill jobs, the consumer of the `index-writes` queue (for pod workers and the API) and the deduplication sweep, all as tasks of one process. Every write passes through one serialized write path, which applies versioning and deduplication in one place. |
| `dragonfly-cache` | Disposable data: the asset and channel detail caches and rate limits. It evicts under memory pressure (LRU) and takes no snapshots. |
| `dragonfly-store` | Durable data: channel shortcuts, network links, reactions, settings, the email queue, the category dictionary, ingest checkpoints and the `index-writes` stream. It never evicts, and its snapshots are backed up. |
| `postgres` (lite DB) | The lite account database (`LiteAccountSqlModel`). It starts empty and is backed up. |
| `pod-updates-worker` | The existing `updates_worker.py`, changed as described under "Pods". It turns pod events into requests on the `index-writes` queue. |
| `pod-refresh-worker` | The existing `refresh_worker.py`. It picks the pod rows due for a refresh by `next_refresh_ts`, queries the pod, and sends the result to `index-writes`. |
| `channel-refresh-worker` | The existing worker. Every hour it reads the distinct pod channels (`origin`, `channel_id`) from Manticore, queries each pod, and writes the channel details to `dragonfly-cache` under the key the channel detail endpoint uses. It writes nothing else. |
| `email-worker` | Unchanged, apart from reading its queue from `dragonfly-store`. |
| reverse proxy | Routes for the API hostname, proxying to `byotube-api`. |

The existing Dockerfiles (`Dockerfile-byotube-service`,
`Dockerfile-service-*-worker`) and `docker-build.sh` are reused. There is one
new image or entry point, for `index-writer`. A compose file starts all
components.

### Row identity

- **Asset UUID (`asset_id`):**
  - A scrape.exchange video gets
    `uuid5(NS_BYOTUBE_VIDEO, 'youtube:' + video_id)`.
  - A pod video keeps the pod's own `asset_id`.
- **Origin (`origin`):**
  - A scrape.exchange video has `ORIGIN_SCRAPE_EXCHANGE`, a fixed, well-known
    UUID. It is used in `EdgeResponse.origin` and wherever a `member_id` is
    needed for a scrape.exchange video.
  - A pod video has the pod's `member_id`.
- **Channel UUID (`channel_id`):**
  - A scrape.exchange channel gets
    `uuid5(NS_BYOTUBE_CHANNEL, 'youtube-channel:' + youtube_channel_id)`.
  - The YouTube id goes in `publisher_channel_id`, as contract v3 defines
    it, and scrape.exchange channel lookups use `publisher_channel_id`.
  - Pod channels keep their own `channel_id`.
- **Document id in `scrape_videos`:**
  - It is the YouTube video id decoded to 64 bits with no loss. An id is 11
    base64url characters, and the last one carries only 4 bits:
    10 × 6 + 4 = 64.
  - This is the only id scheme in the table. The decoder rejects any id it
    cannot decode exactly (wrong length, a last character outside the 16
    allowed values, or a result of 0). Rejected ids are counted and not
    indexed.
  - Phase 0 measures the rejection rate on the archive. If it is not
    negligible, the table switches as a whole to a hashed scheme with
    explicit collision entries (see "Left to the builder"). The two schemes
    are never mixed in one table.
  - About half the decoded ids are 2^63 or above. Inserts go through
    Manticore's JSON API, which accepts the full unsigned range. In SQL,
    such ids show as negative numbers. Ids bound into SQL are converted to
    that signed form, ids leaving the catalogue are converted back to
    unsigned, and cursors carry the signed id as SQL returned it, so keyset
    comparisons and `ORDER BY id` both follow Manticore's own ordering.
- **Document id in `pod_videos`:**
  - It is a 64-bit hash of `member_id:asset_id`. Pod rows are few, and the
    table only ever uses this scheme.
  - A collision is detected inside the serialized write path in
    `index-writer`: the stored `source_key` differs from the incoming one.
    The incoming row is then stored under the next free id
    (hash + 1, + 2, …), and the probe is logged. No pod video is dropped.
- **Source key:** every row also stores its canonical `source_key` and a
  `source_table` attribute (`scrape` or `pod`). Cursors and results carry
  `source_table`, so the two tables' id spaces never mix.

### Index fields

Both tables have **exactly the same schema**. A field that does not apply to a
table's source is stored with its default value. Defaults are 0, an empty
string, or −1 for the three-state flags. Full-text fields are also stored.

| Field | Type | scrape.exchange source | Pod source |
|---|---|---|---|
| `title` | full-text (highest weight) | `title` | `title` |
| `channel_name` | full-text | `channel_name` | the asset's channel name |
| `source_table` | string | `scrape` | `pod` |
| `source_key` | string | `youtube:<video_id>` | `pod:<member_id>:<asset_id>` |
| `asset_id` | string (UUID) | uuid5, see above | `asset_id` |
| `origin` | string (UUID) | `ORIGIN_SCRAPE_EXCHANGE` | `member_id` |
| `publisher_asset_id` | string | `video_id` | `publisher_asset_id`, if any |
| `channel_id` | string (UUID) | uuid5 of the YouTube channel id | `channel_id` |
| `publisher_channel_id` | string | `channel_id` | `publisher_channel_id`, if any |
| `channel_handle` | string | `channel_handle` | — |
| `published_ts` | bigint, ms since epoch | `published_timestamp` | `published_timestamp` |
| `ingested_ts` | bigint, ms | when the row was first written | same |
| `version_ts` | bigint, ms | the payload's `created_timestamp` (scrape time). The Parquet archive has this column too: the converter writes every schema property except `raw_item` and `formats`. Phase 0 confirms it. | the time the pod worker observed the asset, in ms: the v3 asset has no update timestamp, and `created_timestamp` doesn't change on edits. Each pod's events reach the single writer in order. |
| `view_count`, `like_count` | bigint | `view_count`, `like_count` | `publisher_views`, `publisher_likes` |
| `duration` | float, seconds | `duration` | `duration` |
| `is_short` | bool | `aspect_ratio` < 1 | `screen_orientation_horizontal` is false |
| `category_ids` | multi64 | `categories`, through the dictionary | `categories`, through the dictionary |
| `locale` | string | `locale` | `locale` |
| `is_family_safe`, `age_restricted` | bigint (Manticore's int is unsigned): −1 unknown, 0 false, 1 true | same fields | same fields |
| `thumbnail_url`, `channel_thumbnail_url` | string | best thumbnail, `channel_thumbnail` | the asset's thumbnails |
| `embed_url`, `watch_url` | string | `embed_url`, `url` | — |
| `asset_url` | string | — | `asset_url` |
| `ingest_status` | string | — | `ingest_status` |
| `deleted` | bool | tombstone | tombstone |
| `lazy_deleted` | bool | tombstone from a detail-view 404 (see below) | — |
| `hidden_dedup` | bool | — | a scrape.exchange row has the same video |
| `unhealthy` | bool | — | the refresh grace period has passed |
| `last_verified_ts`, `next_refresh_ts` | bigint, ms | — | refresh bookkeeping |
| `refresh_failures` | int | — | consecutive failed refreshes |

**Storage engine:**

- Both tables use the columnar engine (`engine='columnar'`). Manticore
  supports it for real-time tables.
- The flags and bookkeeping fields that change in place are declared
  row-wise: `deleted`, `lazy_deleted`, `hidden_dedup`, `unhealthy`,
  `last_verified_ts`, `next_refresh_ts` and `refresh_failures`. That way an
  `UPDATE` can change them without a `REPLACE`.
- Writes to the content of a row are `REPLACE`s of the whole document.
- Phase 0 confirms that the installed version supports these attribute types
  in columnar storage, and supports the row-wise exceptions.

**Category dictionary:**

- It maps a normalized category string (trimmed and lowercased) to a stable
  integer, and lives in `dragonfly-store`.
- New categories get the next integer. Integers are never reused or
  renumbered.
- Ingest, backfill, filtering and response serialization all use it.
- Responses return the original category string kept for each integer.

**Missing values** are stored as the default and returned as absent (null).
The three-state safety flags are the exception: they return −1 as unknown.

**Text settings** must handle multilingual titles, including CJK, and support
prefix matching for search as you type. The settings themselves are left to
the builder and fixed by the phase 0 benchmark.

### Visibility

A row's visibility is derived from its flags. No single flag stores it:

- **Listable:** `deleted = 0 AND lazy_deleted = 0 AND hidden_dedup = 0 AND
  unhealthy = 0`.
- **List and search queries** return only listable rows. They are the only
  queries with this filter.
- **The detail endpoint** looks a row up by identity and returns it unless
  `deleted = 1` or `lazy_deleted = 1`. That includes pod rows that are hidden
  by deduplication or unhealthy. The alternative sources it lists for a
  scrape.exchange video include the matching pod rows that are hidden by
  deduplication but healthy.
- **The refresh worker** selects pod rows by `next_refresh_ts`, whatever
  their `hidden_dedup` or `unhealthy` value. It skips only pod rows with
  `deleted = 1`.
- **Each lifecycle step changes only its own flag.** Deduplication sets and
  clears `hidden_dedup`. Refresh sets and clears `unhealthy`. Deletion sets
  `deleted` or `lazy_deleted`.

### Catalogue lifecycle

All writes go through the serialized write path in `index-writer`. Inside
that path, the steps for one `publisher_asset_id` (the YouTube video id) never
interleave. A scrape.exchange row and the pod rows that copy it are therefore
always updated in a consistent order.

**scrape.exchange rows**

- **Create or update:**
  - The content of a row is replaced only when no row exists, or when the
    incoming `version_ts` is strictly newer than the stored one.
  - Duplicate events, and events that arrive out of order, therefore end up
    as the newest version.
  - A newer record also clears a `lazy_deleted` tombstone (see "Lazy
    delete").
- **Delete (stream event):**
  - A DELETE payload event (`data: null`) turns the row into a tombstone:
    `deleted = 1`, and `version_ts` = max(the stored version + 1 ms, the
    time the event was received). The event carries no timestamp of its
    own.
  - A tombstone keeps its identity and version fields: the id,
    `source_table`, `source_key`, `asset_id`, `origin`, `publisher_asset_id`,
    `version_ts` and `deleted`. The display and listing fields are cleared.
  - Its `dragonfly-cache` detail entry is deleted.
  - A tombstone is replaced only by a record with a newer `version_ts`, so a
    backfill cannot bring the video back.
  - If no row exists, the tombstone is still written. That stops a later
    backfill of an older version.
- **Lazy delete (detail-view 404):**
  - A delete that happened while the stream was down is not in the Parquet
    archives.
  - When the detail endpoint gets a 404 from scrape.exchange for an indexed
    row, it records the time of the miss in `dragonfly-store` (so eviction
    cannot lose it) but writes nothing to the index.
  - On the next detail miss for that video, the API sends a lazy-delete
    request to `index-writes` if two conditions hold:
    - at least an hour has passed since the first 404;
    - the second fetch also returns 404.
  - `index-writer` then sets `lazy_deleted = 1` with
    `version_ts` = the stored version + 1 ms, never the wall-clock time. It
    also drops the detail-cache entry.
  - Any later stream or archive record whose scrape time is newer clears the
    flag.
  - The API never writes a tombstone for an id that is not indexed.
- **Gap fill:**
  - The stream has no replay, so the stream consumer records each outage in
    `dragonfly-store` and in a metric.
  - A weekly job ingests each new weekly Parquet archive in full, whatever
    the publish date, as versioned writes. It covers videos ingested during
    an outage, including old ones.
  - It does not cover deletions; the lazy delete does.
  - The archives lag. On 2026-12-21 the newest one was dated 2026-11-22, so a
    gap can stay unfilled for several weeks.
- **2026 backfill:**
  - A one-off run over all archives keeps the rows whose
    `published_timestamp` is in 2026, as versioned writes. It runs as a task
    inside `index-writer`, started by a request on `index-writes`, so it
    shares the single serialized write path.
  - It records which archive files it has finished in `dragonfly-store`, so
    a restart continues where it stopped and produces the same catalogue.

**Pod rows**

- **Create or update:**
  - Sources: listener events, the initial sync for each pod, and refresh
    results.
  - The content fields are versioned like scrape.exchange rows: they are
    replaced only when the incoming `version_ts` is strictly newer.
  - The refresh bookkeeping is not versioned. A refresh that succeeds
    always sets `last_verified_ts` to now and `next_refresh_ts` to now plus
    the interval, resets `refresh_failures` and clears `unhealthy`, even
    when the content version is the same.
- **Unavailable:**
  - An update with `ingest_status = unavailable` and a newer `version_ts`
    turns the pod row into a tombstone. The fields kept and cleared are the
    same as for a scrape.exchange tombstone, and the detail-cache entry is
    dropped.
  - A later record with a newer `version_ts` brings the row back.
  - A delayed older event, or an initial sync carrying an older version,
    is rejected against the tombstone.
- **Removed:**
  - Pods do not send usable delete events today. A delete is published as
    `node: None`, which the updates stream runs through filters that expect
    a dict, and `UpdatesResponseModel.node` requires a dict.
  - Changing that protocol would change pods, which is out of scope.
  - Removal is detected by refresh instead. When the pod answers that the
    asset does not exist, the row becomes a tombstone with
    `version_ts` = the stored version + 1 ms.
  - A removed video stays listed until its next refresh. The refresh
    interval bounds that delay.
- **Refresh failure:**
  - Each failed refresh increments `refresh_failures` and backs off.
  - After N consecutive failures (a grace period of about a day), the row
    gets `unhealthy = 1`.
  - The next successful refresh clears it.

**Deduplication: scrape.exchange wins.** A pod row is hidden when a listable
scrape.exchange row has the same YouTube video id.

- When a pod row is written, the writer looks up a listable scrape.exchange
  row with the same `publisher_asset_id` and sets `hidden_dedup` to match.
- When a scrape.exchange row becomes listable, the writer sets
  `hidden_dedup = 1` on the pod rows with that `publisher_asset_id`.
- When a scrape.exchange row stops being listable (`deleted` or
  `lazy_deleted`), the writer sets `hidden_dedup = 0` on those pod rows.
  Their `unhealthy` flag is left as it is.
- These steps run inside the serialized write path, keyed by
  `publisher_asset_id`, so a pod write and a scrape.exchange write for the
  same video cannot interleave.
- As a backstop, `index-writer` runs a sweep every 10 minutes over every pod
  row that has a `publisher_asset_id`, and recomputes `hidden_dedup`. Pod rows
  are few, so the sweep is cheap.

**Type-ahead search:** the search endpoint matches a prefix of the last
term the user typed (at least 2 characters), so partial words find titles
as the user types. Earlier terms match whole words.

### Endpoints

The endpoint paths stay. Their parameters and response bodies follow contract
v3 and are new: byotube-web will be refactored against them. Lists and search
read only Manticore, so they keep working when scrape.exchange is unreachable.

**`GET /api/v1/service/data`** replaces the old `list_name` permutations with
explicit selectors:

| Parameter | Meaning |
|---|---|
| `sort` | `recent` (by `published_ts`, the default) or `views` (by `view_count`) |
| `category` | a category string, matched through the dictionary |
| `publisher_channel_id` | a scrape.exchange channel's YouTube id |
| `member_id` + `channel_id` | a pod channel (`origin` + `channel_id`) |
| `short` | `true` or `false` filters on `is_short`; absent means both |
| `first`, `after` | page size (at most 100) and the cursor |

- `publisher_channel_id` and `member_id` + `channel_id` cannot be combined.
- The response is `QueryResponseModel` with listing-model nodes.
- The cursor is opaque and encodes (sort value, `source_table`, document id).
  The next page is the keyset condition
  `sort < v OR (sort = v AND (source_table < t OR (source_table = t AND id < i)))`,
  ordered by the same three keys and sent to the distributed table with
  `LIMIT first + 1`.
- Ties on equal sort values are broken by table and id, so no row is
  duplicated or skipped across pages or across the two tables.
- `max_matches` is set to at least `first + 1`. Keyset paging never needs a
  deep offset.

**`GET /api/v1/service/asset`** (`asset_id`, or `member_id` + `asset_id` for a
pod video) is the detail view.

- It looks up the row under the detail rule in "Visibility", then serves the
  full contract v3 `Asset` from `dragonfly-cache`.
- On a cache miss:
  - For a scrape.exchange video, it calls
    `/api/v1/data/content/youtube/video/{video_id}`, picks the `drand`
    record, fetches its `data_url` and maps the payload. A 404 follows the
    lazy-delete rule.
  - For a pod video, it queries the pod, as `refresh_asset` does today.
- The result is cached with a TTL.
- A scrape.exchange video's response lists the healthy pod copies that are
  hidden by deduplication as alternative sources.

**`GET /api/v1/service/search/asset`** (`text`, `offset`, `num`):

- It runs a Manticore full-text query on `title` and `channel_name`, over
  listable rows only, and returns listing-model nodes.
- `offset + num` is capped at the configured search `max_matches` (1000 by
  default). The API rejects requests beyond the cap, and documents the cap.

**`GET /api/v1/service/channel`** (`publisher_channel_id`, or `member_id` +
`channel_id`):

- For a scrape.exchange channel, the detail is fetched through `/filter` on
  `entity=channel`, mapped to a contract v3 `Channel` and cached in
  `dragonfly-cache`.
- Pod channels keep their pod lookup.

**Channel shortcuts:**

- The shortcut value and its storage gain a source prefix:
  - `s:<publisher_channel_id>` for a scrape.exchange channel.
  - `p:<member_id>:<channel_id>` for a pod channel.
- The response becomes a model with `source` and `origin`, plus either
  `publisher_channel_id` or `channel_id`. It replaces
  `ChannelShortcutResponse` (`member_id` + `creator`).
- `ChannelCache`'s old `<uuid>_<creator>` encoding is not kept: no data is
  migrated.

**Reactions** (the `asset_reaction` router):

- For a scrape.exchange video:
  - `member_id` is `ORIGIN_SCRAPE_EXCHANGE`.
  - `asset_id` is the video's uuid5.
  - `asset_url` is the YouTube watch URL.
  - `asset_class` is `public_assets`.
- A reaction stays attached to the row it was made on. Deduplication changes
  visibility, not identity.

**Other routers:** `account`, `settings`, `network_link`, `support` and
`proxy` are kept, on `dragonfly-store` and the lite Postgres.

### Data model

- **`Asset` and `Channel`:** the models in `byoda/models/data_api_models.py`
  are brought in line with contract v3, including the nested types
  (thumbnails, chapters, captions, formats, heatmaps, external links). The
  detail endpoint returns these.
- **Listing model:** a new model, returned by lists and search. It holds the
  contract's required fields plus the fields in the index table, so clients
  know which fields a list entry carries:
  - `asset_id`;
  - `asset_type`, which is always `video`;
  - `created_timestamp`, set to `ingested_ts`: when the video entered the
    BYO.Tube index.
- **Old field names:** code that still uses `creator`, `creator_thumbnail`
  or `thirdparty_platform_*` is updated.
- **Payload mapper:** a mapper turns a boinko YouTube video payload (schema
  0.0.2) into a contract v3 `Asset` and an index row, and a channel payload
  into a `Channel`.
  - It reuses the validation and field logic in
    `byoda/data_import/scrape_exchange_youtube.py` where it can.
  - For index rows, the field table above is the mapping.

### Pods

- **Member discovery:**
  - The pod workers read members from svcserver's member database with
    `MemberDb.get_members()` only.
  - They never call `get_next()` or `add_member()`, so byotubesvr never
    writes to svcserver's state.
  - Which members have a listener is tracked locally in the worker.
- **Initial sync:**
  - When a listener starts for a member, the existing `get_all_data()` sync
    runs, bounded by `MAX_ASSET_AGE`. Its results go to `index-writes` as
    versioned writes.
  - This is a sync from pods, not a migration of old data.
- **Listener changes** (`byoda/util/updates_listener.py`):
  - `UpdateListenerService` must pass `unavailable` assets on to the
    worker. Today it drops them in three places:
    - `_process_asset_edge`;
    - the `ingest_status` check in `get_updates`;
    - the PUBLISHED/EXTERNAL gate in `store_asset_in_cache`.
  - It must stop reading `edge.node['creator']`; the contract v3
    channel/publisher fields replace it.
  - `UpdatesListener` is shared with pods (`UpdateListenerMember`) and with
    `tests/integration/updates_listener.py`. These changes go in the
    service subclass, and pod-side behaviour does not change.
- **Access to svcserver's data:**
  - The member database must be reachable for the pod workers, with
    authentication, and not exposed to the internet.
  - The pod workers get a copy of the service 16384 secrets they
    load.

### Capacity

- **Working budget:** at most 16 GB RAM and 1 TB of disk for Manticore. Dragonfly is bounded separately:
  `dragonfly-cache` by its memory limit and eviction.
- **Storage:**
  - Columnar attributes keep per-row data on disk.
  - The real-time tables' RAM chunks (`rt_mem_limit`) are sized inside the
    budget.
  - Full-text indexes are memory-mapped. Their hot parts sit in the
    operating system page cache, which falls outside the cap.
- **Phase 0 benchmark:** load 10–20 million rows from the Parquet archive
  into `scrape_videos` before the 2026 backfill.
  - First confirm:
    - columnar real-time tables with these attribute types work;
    - the row-wise exceptions work;
    - JSON inserts with ids of 2^63 and above work;
    - the archive has `created_timestamp`;
    - the decoder's rejection rate on the archive.
  - Then measure:
    - disk bytes per row;
    - resident memory under concurrent browsing and search;
    - sustained ingest throughput;
    - temporary disk used during compaction;
    - p95 latency of page 1 and of deep keyset pages for `recent`,
      per-category and per-channel lists, across both tables, while a
      backfill runs;
    - the effect on other services on the same host.
  - Prefix matching, CJK tokenization and stored URLs all change these
    numbers.
- **If the results don't fit:** when the extrapolation to the 2026 row count
  does not fit the budget, or deep list pages are too slow, the builder
  reports before running the backfill. The options are:
  - fewer stored fields or different prefix settings;
  - tables partitioned by publish period behind the distributed table;
  - a narrower backfill.

### What leaves the codebase

- The list-permutation logic in `AssetCache` (category × keyword × annotation
  lists), `get_oldest_expired_item()`, and the RediSearch index in
  `SearchableCache`, as far as only byotubesvr uses them.
- `byotubesvr/redis.lua`, unless a remaining store needs it.
- `updates_worker.py`'s use of `get_next()` and `add_member()`.

The builder checks whether pods or svcserver still use these before removing
anything.

## Acceptance tests

| Area | Test |
|---|---|
| Ingestion | Duplicate and out-of-order events for one video end up as the newest version. |
| Backfill | Restarting a partly finished backfill produces the same catalogue as an uninterrupted run. |
| Deletion | A backfill of an older version cannot bring back a tombstoned video. A tombstone keeps its identity fields and drops the detail-cache entry. |
| Lazy delete | A single 404 writes nothing. Two 404s at least an hour apart set `lazy_deleted`. A newer stream or archive record clears it. A 404 for an id that is not indexed writes nothing. |
| Deduplication | Writing the pod row first and writing the scrape.exchange row first end in the same visibility. Concurrent pod and scrape.exchange writes for one video end in the right visibility. A tombstoned scrape.exchange row makes a healthy matching pod row listable again, and leaves an unhealthy one hidden. The sweep repairs a `hidden_dedup` value that was set wrong on purpose. |
| Pod lifecycle | An unavailable update tombstones the row. A delayed older event and a re-run initial sync do not bring it back. A refresh that finds the asset gone tombstones it. |
| Pod refresh | A refresh with an unchanged version still advances `next_refresh_ts` and resets the failures. A pod that fails past the grace period becomes `unhealthy`. A later success clears that. Rows hidden by deduplication or unhealthy are still selected for refresh. |
| Visibility | Lists and search return only listable rows. The detail endpoint returns pod rows that are hidden by deduplication or unhealthy. |
| Pod discovery | The pod workers make no writes to svcserver's member database. The pod-side listener behaviour is unchanged (the existing listener tests pass). |
| Pagination | Rows with equal sort values are neither duplicated nor skipped across pages, including across the two tables and on deep pages. |
| Independence | Lists and search work while scrape.exchange is unreachable. |
| Contract | Listing and detail responses validate against their models. Detail responses validate against contract v3. |
| Identity | The video-id decoder round-trips, including ids of 2^63 and above. Ids that don't fit are rejected and counted. A forced pod hash collision stores both rows. The uuid5 values for videos and channels are stable across releases. |
| Single writer | No process other than `index-writer` writes to Manticore. |
| Persistence | Restarting `dragonfly-store` keeps shortcuts, links, reactions, settings, queued emails, the category dictionary, the checkpoints and unconsumed `index-writes` entries. |
| Deployment | A clean deployment starts on an empty Docker host. |

## Left to the builder

- Manticore table settings: charset and n-gram setup for CJK, morphology,
  `min_prefix_len`, ranking expression and field weights. The phase 0
  benchmark confirms them.
- Batch size and flush interval for `index-writer`, and how it keeps writes
  serialized per `publisher_asset_id` while still batching.
- TTLs for the detail caches, the refresh interval and the exact grace
  period for pods.
- The exact cursor encoding.
- If phase 0 finds too many video ids that can't be decoded: a hashed
  scheme for `scrape_videos` that stores collision entries instead of
  dropping videos. It is designed and then brought back for review.
- Compose layout, volume paths, memory limits and the backup method for
  `dragonfly-store` and Postgres.
- Metrics and alerts. Follow the existing Prometheus patterns.
- Checking Dragonfly's support for the JSONPath operations in
  `NetworkLinkStore` and the other lite stores, and for any Lua that stays.
  Fall back to plain values where it falls short.
- The order of work.

## Calls made in this design (to confirm)

- **Pod sync:** the existing initial sync from pods (`get_all_data()`)
  stays. "Start empty" is read as "migrate nothing", not "ignore
  content pods already hold".
- **Channels:** they are not indexed in Manticore at launch. Channel detail
  is fetched from scrape.exchange on demand.
- **Fixed constants:** `NS_BYOTUBE_VIDEO`, `NS_BYOTUBE_CHANNEL` and
  `ORIGIN_SCRAPE_EXCHANGE` are frozen once released.
- **Missed deletions:** deletions missed during stream outages are caught
  lazily, by two detail-view 404s at least an hour apart. There is no
  scheduled sweep.
- **Pod removals:** they are detected by refresh, not by delete events.
  Pod delete events would need a change to the pod protocol.
- **Search depth:** search results are capped at `max_matches` (1000 by
  default).
