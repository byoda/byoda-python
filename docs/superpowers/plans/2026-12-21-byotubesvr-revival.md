# byotubesvr revival Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Revive byotubesvr. It serves a catalogue of scrape.exchange YouTube videos (uploader `drand`) and pod videos from one Manticore index, with title search, contract v3 models, and Dragonfly for caches and durable lite data.

**Architecture:**
- **Index:** two Manticore real-time tables, `scrape_videos` and `pod_videos`, with identical columnar schemas behind one distributed table, `videos`. They hold listing fields only.
- **Writer:** a single `index-writer` process is the only Manticore writer. It applies versioning, tombstones and deduplication in one serialized path. Its inputs are:
  - the scrape.exchange message stream;
  - the Parquet backfill and weekly gap fill, which run as tasks inside `index-writer` (never as a separate process);
  - a durable `index-writes` queue in Dragonfly, fed by the pod workers and the API.
- **API:** the API reads Manticore for lists and search, and fetches full details on demand into `dragonfly-cache`.

**Tech Stack:**
- Python 3.14, FastAPI.
- Manticore Search through its HTTP JSON API, using the existing `httpx`.
- Dragonfly through `redis[hiredis]`.
- `websockets` and `pyarrow` (new dependency).
- `unittest` tests, run with `uv run python -m unittest`.
- Docker test containers in `tests/lib/`.

**Spec:** `docs/superpowers/specs/2026-12-21-byotubesvr-revival-design.md`

## Global Constraints

- **Uploader:** only scrape.exchange content uploaded by `drand` is used: stream subscription `username=drand`, the `~drand` Parquet archive, and the `drand` record in detail fetches.
- **Schema:** scrape.exchange payloads are validated against the boinko YouTube video schema `0.0.2`. Invalid payloads are dropped and counted.
- **Frozen constants:**
  - `NS_BYOTUBE_VIDEO = UUID('a0124d85-72fa-4227-9d18-4f7bc906e6ea')`
  - `NS_BYOTUBE_CHANNEL = UUID('375eb403-8cec-48c1-9b53-d9f6c02ad77b')`
  - `ORIGIN_SCRAPE_EXCHANGE = UUID('ed2279da-4ee7-4b00-9029-753dadf8a7f9')`

  None of these change once released.
- **Single writer:** only `index-writer` writes to Manticore. The API, the pod workers and the backfill CLI send `WriteRequest`s to the `index-writes` stream in `dragonfly-store`. Nothing else constructs a `CatalogueWriter`.
- **svcserver state is read-only:** byotubesvr never writes to svcserver's member database. Member discovery uses `MemberDb.get_members()` only.
- **Manticore budget:** at most 16 GB RAM and 1 TB disk. Tables use `engine='columnar'`. These flags are row-wise: `deleted`, `lazy_deleted`, `hidden_dedup`, `unhealthy`, `last_verified_ts`, `next_refresh_ts` and `refresh_failures`.
- **Document ids:** inserts go through the JSON API, because ids of 2^63 and above show as negative numbers in SQL.
  - Every id bound into SQL goes through `to_signed`; every id read from SQL that leaves the catalogue package (asset ids, video ids) goes through `to_unsigned`.
  - Cursors carry the id exactly as SQL returned it (signed), so the keyset comparison and `ORDER BY id` both use Manticore's own ordering, whatever it is.
- **Manticore SQL:** every SELECT sets an explicit `LIMIT n` and `OPTION max_matches=n`; without them Manticore returns at most 20 rows. Signed values (the safety flags) use `bigint`, because `int` is unsigned 32-bit. A multi-value attribute comes back from SQL as a string such as `'3,7'` (verified in Tasks 2 and 3). Full-text fields are declared `text indexed stored`: `text stored` alone is not indexed and `MATCH` finds nothing. With `min_prefix_len`, a prefix only matches when the query term ends in `*` (verified in Task 6). A distributed table (`videos`) leaves the document with id −2^63 (unsigned 2^63) out of its results, although the local table stores it; one id in 2^64, accepted (verified in Task 12).
- **Config:** every byotubesvr key lives under the `svcserver:` section of `CONFIG_FILE` (Task 14 lists them). The API, `index-writer` and the workers read the same keys.
- **Dragonfly:** two instances, both started with `--jsonpathv2=false`. The default JSONPath v2 parser in Dragonfly v2.2.1 rejects the filter expressions (`$[?(@.member_id=="x")]`) that `NetworkLinkStore` uses; the legacy parser supports them (verified in Task 2).
  - `dragonfly-cache`: `--cache_mode=true`, no snapshots.
  - `dragonfly-store`: no eviction, snapshots every 5 minutes. It holds lite data, shortcuts, the category dictionary, checkpoints and `index-writes`.
- **No migration:** nothing is migrated from an earlier deployment.
- **No changes to scrape.exchange, svcserver, the directory server or byotube-web.**
- **No pod-side behaviour change:** `UpdatesListener` changes go in `UpdateListenerService` only.
- **Tests:** `uv run python -m unittest tests/unit/<file>_test.py`. Container-backed tests use helpers in `tests/lib/`.
- **Branch:** `feature/byotubesvr-revival`.

## Review Focus

1. **Duplicate and out-of-order stream events:** a reconnect re-delivers older payloads. The stored row keeps the newest `version_ts`. Covered by `test_older_version_rejected` (Task 7).
2. **Malformed or partial payloads:** a payload with no `title` or `published_timestamp`, or a non-canonical video id. It is dropped and counted, and nothing is half-written. Covered by `test_payload_without_title_rejected` and `test_noncanonical_video_id_rejected` (Task 5).
3. **Search text with Manticore query syntax:** quotes, `@`, `|`, `-`, `(`. These must be escaped, never parsed as operators, and never cause a 500. Covered by `test_search_escapes_operators` (Task 12).
4. **Tampered or stale cursors:** a cursor from another sort, or garbage. The API returns 400, not 500 or a silent restart from page 1. Covered by `test_invalid_cursor_returns_400` (Task 12).
5. **Pod events with v3 fields only:** no `creator` key. They must not raise `KeyError` in the listener. Covered by `test_service_listener_without_creator` (Task 15).

---

## File Structure

New package `byotubesvr/catalogue/`. Each module has one responsibility:

| File | Responsibility |
|---|---|
| `identity.py` | Frozen constants, video-id decode and encode, uuid5 helpers, pod document-id hash |
| `row.py` | `IndexRow` model, field defaults, listable predicate, Manticore document conversion |
| `schema.py` | `CREATE TABLE` statements for `scrape_videos`, `pod_videos` and `videos` |
| `manticore.py` | `ManticoreClient`, an async HTTP JSON and SQL client |
| `categories.py` | `CategoryDictionary` on `dragonfly-store` |
| `scrape_mapper.py` | boinko 0.0.2 payload or Parquet row to `IndexRow`; payload to contract v3 `Asset` or `Channel` |
| `write_queue.py` | `WriteRequest` model, `WriteQueue` on a Dragonfly stream |
| `writer.py` | `CatalogueWriter`: versioning, tombstones, pod lifecycle, deduplication, sweep |
| `scrape_stream.py` | scrape.exchange `/api/v1/messages` consumer |
| `backfill.py` | Parquet backfill and weekly gap fill with checkpoints |
| `sql.py` | Pure SQL builders for lists and search, and query escaping (shared by the benchmark and `queries.py`) |
| `queries.py` | Executes list, search, detail-row and due-refresh queries; cursor encoding |
| `detail.py` | Detail cache, scrape.exchange detail fetch, lazy-delete bookkeeping |

New entry points:
- `byotubesvr/index_writer.py`
- `tools/byotube_index_benchmark.py`

New test helpers:
- `tests/lib/manticore_server.py`
- `tests/lib/dragonfly_server.py`

---

### Task 1: Identity

**Files:**
- Create: `byotubesvr/catalogue/__init__.py`, `byotubesvr/catalogue/identity.py`
- Test: `tests/unit/byotube_identity_test.py`

**Interfaces:**
- Produces:
  - `NS_BYOTUBE_VIDEO`, `NS_BYOTUBE_CHANNEL`, `ORIGIN_SCRAPE_EXCHANGE: UUID`
  - `decode_video_id(video_id: str) -> int`: raises `InvalidVideoId(ValueError)`
  - `encode_video_id(doc_id: int) -> str`
  - `video_asset_id(video_id: str) -> UUID`
  - `channel_uuid(youtube_channel_id: str) -> UUID`
  - `pod_doc_id(member_id: UUID, asset_id: UUID, probe: int = 0) -> int`
  - `scrape_source_key(video_id: str) -> str`: `'youtube:<id>'`
  - `pod_source_key(member_id: UUID, asset_id: UUID) -> str`: `'pod:<member_id>:<asset_id>'`
  - `to_unsigned(doc_id: int) -> int`: maps negative SQL ids back
  - `to_signed(doc_id: int) -> int`: maps ids of 2^63 and above to `doc_id - 2**64`, for SQL binds

- [ ] **Step 1: Write the failing tests**

```python
def test_decode_known_ids(self):
    self.assertEqual(decode_video_id('dQw4w9WgXcQ'), 8434178615911931332)
    self.assertEqual(decode_video_id('jNQXAC9IVRw'), 10147761149933278492)

def test_round_trip(self):
    for vid in ('dQw4w9WgXcQ', 'jNQXAC9IVRw', '-_AbCdEfGhA'):
        self.assertEqual(encode_video_id(decode_video_id(vid)), vid)

def test_noncanonical_rejected(self):
    for vid in ('dQw4w9WgXcR', 'short', 'dQw4w9WgXcQQ', 'AAAAAAAAAAA', 'dQw4w9Wg+cQ'):
        with self.assertRaises(InvalidVideoId):
            decode_video_id(vid)   # bad last char, length, zero id, non-base64url

def test_uuid5_stable(self):
    self.assertEqual(video_asset_id('dQw4w9WgXcQ'),
                     uuid5(NS_BYOTUBE_VIDEO, 'youtube:dQw4w9WgXcQ'))
    self.assertEqual(channel_uuid('UC22BdTgxefuvUivrjesETjg'),
                     uuid5(NS_BYOTUBE_CHANNEL, 'youtube-channel:UC22BdTgxefuvUivrjesETjg'))

def test_pod_doc_id_exact(self):
    m = UUID('11111111-1111-1111-1111-111111111111')
    a = UUID('22222222-2222-2222-2222-222222222222')
    self.assertEqual(pod_doc_id(m, a, 0), 5469268480801338497)
    self.assertEqual(pod_doc_id(m, a, 1), 5469268480801338498)

def test_signed_unsigned(self):
    self.assertEqual(to_unsigned(10147761149933278492 - 2**64), 10147761149933278492)
    self.assertEqual(to_signed(10147761149933278492), 10147761149933278492 - 2**64)
    self.assertEqual(to_signed(8434178615911931332), 8434178615911931332)
    self.assertEqual(to_unsigned(to_signed(2**64 - 1)), 2**64 - 1)
```

- [ ] **Step 2: Run the tests and make sure they fail**

Run: `uv run python -m unittest tests/unit/byotube_identity_test.py`

Expected: ImportError.

- [ ] **Step 3: Implement `identity.py`**
  - Decode the 11 base64url characters as 64 bits, big-endian. The last character must be one of `AEIMQUYcgkosw048`, and a result of 0 is rejected.
  - `pod_doc_id(m, a, probe) = (int.from_bytes(blake2b(f'{m}:{a}'.encode(), digest_size=8).digest(), 'big') + probe) % 2**64`, and a result of 0 becomes 1. Probing is arithmetic addition, not part of the hash input.

- [ ] **Step 4: Run the tests and make sure they pass**

Same command. Expected: OK.

- [ ] **Step 5: Commit**

`git commit -m "Add BYO.Tube catalogue identity helpers"`

---

### Task 2: Test containers for Manticore and Dragonfly

**Files:**
- Create: `tests/lib/manticore_server.py`, `tests/lib/dragonfly_server.py`
- Test: `tests/unit/byotube_test_containers_test.py`

**Interfaces:**
- Produces:
  - `ensure_manticore_server() -> int`: HTTP port
  - `manticore_url() -> str`
  - `ensure_dragonfly_cache() -> int`: container started with `--cache_mode=true --dbfilename=`
  - `ensure_dragonfly_store() -> int`: container started with `--dir=<tempdir> --dbfilename=dump`, no eviction
  - `dragonfly_cache_url() -> str`, `dragonfly_store_url() -> str`
  - `restart_dragonfly_store() -> None`: sends `SAVE`, then `docker restart`s the store container (same data dir and port) and waits for it
  - `flush_dragonfly() -> None`: flushes both

Follow `tests/lib/redis_server.py`: start a `docker run --rm` container on a free port, wait for it, and remove it at exit. Pin the images in module constants:
- `MANTICORE_IMAGE = 'manticoresearch/manticore:<latest 2026 stable tag>'`
- `DRAGONFLY_IMAGE = 'docker.dragonflydb.io/dragonflydb/dragonfly:<latest stable tag>'`

- [ ] **Step 1: Write the failing tests**
  - `test_manticore_columnar_rt_table`: create a real-time table with `engine='columnar'`, one row-wise `bool` attribute, one `multi64` and one `string`. Insert id `10147761149933278492` through `POST /insert`, `UPDATE` the row-wise bool, and read the row back with the same id.
  - `test_dragonfly_streams_and_json`: on the store, XADD, XREADGROUP and XACK round-trip; XAUTOCLAIM returns a pending entry.
  - `test_dragonfly_jsonpath_ops`: the operations the lite stores use: `json().set(key, '$', [])`, `json().arrappend(key, '$', {...})` twice, `json().get(key, "$[?(@.remote_member_id=='x')]")` returns one match, and `json().delete(key, <same selector>)` returns 1.
  - `test_dragonfly_store_restart_keeps_keys`: SET a key, `restart_dragonfly_store()`, GET returns it.
- [ ] **Step 2: Run the tests and make sure they fail**

Run: `uv run python -m unittest tests/unit/byotube_test_containers_test.py`

Expected: ImportError.
- [ ] **Step 3: Implement both helpers**
- [ ] **Step 4: Run the tests and make sure they pass**

The tests pass and confirm that the installed Manticore supports columnar real-time tables, row-wise `UPDATE` and high ids. If either assumption fails, stop and report: the design's storage assumption is wrong.
- [ ] **Step 5: Commit**

---

### Task 3: Index row, schema and Manticore client

**Files:**
- Create: `byotubesvr/catalogue/row.py`, `byotubesvr/catalogue/schema.py`, `byotubesvr/catalogue/manticore.py`
- Test: `tests/unit/byotube_manticore_test.py`

**Interfaces:**
- Consumes: Task 1 identity helpers and Task 2 containers.
- Produces:
  - `class SourceTable(StrEnum): SCRAPE='scrape'; POD='pod'`
  - `class IndexRow(BaseModel)`: every field in the spec's "Index fields" table, with the spec's defaults (0, `''`, −1 for `is_family_safe`/`age_restricted`), plus `doc_id: int`.
    - `def listable(self) -> bool`
    - `def to_document(self) -> dict`
    - `@classmethod from_document(cls, table: SourceTable, doc: dict) -> IndexRow`
  - `TABLES: dict[SourceTable, str] = {SCRAPE: 'scrape_videos', POD: 'pod_videos'}`, `DISTRIBUTED_TABLE = 'videos'`
  - `def create_statements() -> list[str]`
  - `LISTABLE_SQL = 'deleted=0 AND lazy_deleted=0 AND hidden_dedup=0 AND unhealthy=0'`
  - `class ManticoreClient`:
    - `async setup(url: str) -> ManticoreClient`
    - `async ensure_tables()`
    - `async sql(query: str) -> list[dict]`
    - `async replace(table: SourceTable, rows: list[IndexRow])`: `POST /bulk` with `replace` operations
    - `async update_flags(table: SourceTable, doc_id: int, **flags)`
    - `async get(table: SourceTable, doc_ids: list[int]) -> dict[int, IndexRow]`: binds ids with `to_signed`; keys of the result are unsigned
    - `async find_by_publisher_asset_id(table: SourceTable, video_id: str) -> list[IndexRow]`
    - `IndexRow.doc_id` is always unsigned; `IndexRow.sql_id` (property) is `to_signed(doc_id)`
    - `async close()`

- [ ] **Step 1: Write the failing tests**
  - `test_schemas_identical`: the attribute lists of `scrape_videos` and `pod_videos` (from `DESCRIBE`) are equal.
  - `test_replace_and_get_high_id`: replace a row with `doc_id=10147761149933278492`. `get([10147761149933278492])` returns it with `title`, `category_ids=[3, 7]` and `is_family_safe=-1` unchanged, keyed by the unsigned id.
  - `test_update_flags_rowwise`: `update_flags(..., hidden_dedup=1)`. Then `get().listable()` is False.
  - `test_distributed_query_both_tables`: one row in each table. `SELECT source_table FROM videos WHERE <LISTABLE_SQL>` returns both.
  - `test_listable_predicate`: each of the four flags set alone makes `listable()` False.
- [ ] **Step 2: Run the tests and make sure they fail**

Run: `uv run python -m unittest tests/unit/byotube_manticore_test.py`

Expected: ImportError.
- [ ] **Step 3: Implement**
  - `schema.py` declares the full-text fields `title` (stored) and `channel_name` (stored), and the attributes with the spec's types.
  - The table options are `engine='columnar'`, `min_prefix_len='2'`, `charset_table='non_cont'` and `ngram_len='1'` with CJK `ngram_chars`. Phase 0 tunes them.
  - The seven mutable flags carry `engine='rowwise'`.
  - `videos` is `type='distributed' local='scrape_videos' local='pod_videos'`.
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 4: Category dictionary

**Files:**
- Create: `byotubesvr/catalogue/categories.py`
- Test: `tests/unit/byotube_categories_test.py`

**Interfaces:**
- Produces `class CategoryDictionary`:
  - `async setup(store_url: str) -> CategoryDictionary`
  - `async ids_for(names: list[str]) -> list[int]`: assigns new ids atomically (`HSETNX` + `INCR`)
  - `async names_for(ids: list[int]) -> list[str]`: returns the original spelling first seen
  - `async id_for(name: str) -> int | None`: lookup only, used by filters
  - Keys: `catdict:by_name` (hash), `catdict:by_id` (hash), `catdict:next` (counter).

- [ ] **Step 1: Write the failing tests**
  - `test_normalized_same_id`: `ids_for([' Music', 'music'])` returns the same id twice.
  - `test_ids_stable_across_instances`: a second `CategoryDictionary` on the same store returns the same ids.
  - `test_names_round_trip`: `names_for(ids_for(['News & Politics']))` returns `['News & Politics']`.
  - `test_unknown_name_lookup_none`: `id_for('nope')` is None, and no id is allocated.
  - `test_concurrent_allocation_unique`: 50 concurrent `ids_for` calls on distinct names produce 50 distinct ids.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 5: Contract v3 models and scrape.exchange mapper

**Files:**
- Modify: `byoda/models/data_api_models.py:503-611`. Replace `Asset` and `Channel`, and add `ListingAsset`. Make `QueryResponseModel` `Generic[TypeX]` (existing unsubscripted uses keep working).
- Create: `byotubesvr/catalogue/scrape_mapper.py`
- Test: `tests/unit/byotube_models_v3_test.py`, `tests/unit/byotube_scrape_mapper_test.py`

**Interfaces:**
- Consumes:
  - `validate_payload` and `video_from_payload` from `byoda/data_import/scrape_exchange_youtube.py`.
  - `YouTubeVideo.DATASTORE_FIELD_MAPPINGS`.
  - Task 1 and Task 3.
- Produces:
  - `Asset` and `Channel` pydantic models matching the `asset` and `channel` definitions in `tests/collateral/byotube.json`, nested types included. Only `created_timestamp`, `asset_id` and `asset_type` are required.
  - `class ListingAsset(BaseModel)`:
    - the required asset fields: `asset_type` is always `'video'`, and `created_timestamp` comes from `ingested_ts`;
    - plus `title`, `publisher_channel`, `channel_id`, `publisher_channel_id`, `channel_handle`, `published_timestamp`, `publisher_views`, `publisher_likes`, `duration`, `categories`, `locale`, `is_family_safe`, `age_restricted`, `thumbnail_url`, `channel_thumbnail`, `embed_url`, `asset_url`, `source: SourceTable`, `origin: UUID`.
    - `@classmethod from_row(cls, row: IndexRow, category_names: list[str]) -> ListingAsset`
  - `class RejectCause(StrEnum)`: `MISSING_FIELD`, `INVALID_VIDEO_ID`, `SCHEMA`
  - `class RejectedPayload(ValueError)` with attribute `cause: RejectCause`
  - `async payload_to_row(payload: dict, categories: CategoryDictionary, now_ms: int) -> IndexRow`
  - `async parquet_record_to_row(record: dict, categories: CategoryDictionary, now_ms: int) -> IndexRow`. It uses the same field rules as `payload_to_row`, on the archive's columns.
  - `def payload_to_asset(payload: dict) -> Asset`:
    1. Reject a payload without `created_timestamp` first (`video_from_payload` would default it to now).
    2. `video = video_from_payload(payload)`.
    3. Build the dict exactly as `YouTubeVideo` does at `byoda/data_import/youtube_video.py:470-509`, without the claim and member parts: the `DATASTORE_FIELD_MAPPINGS` loop (Enum to value, set to list), then `video_thumbnails`, `video_chapters`, `encoding_profiles` and `video_captions`.
    4. Override `asset_id = video_asset_id(video_id)`, `channel_id = channel_uuid(<payload channel_id>)`, `publisher_channel_id = <payload channel_id>`, `asset_type = 'video'`.
    5. Return `Asset.model_validate(...)`.
  - `def channel_payload_to_channel(payload: dict) -> Channel`

**Field rules** (from the spec's index table):
- `version_ts` comes from `created_timestamp`, in milliseconds.
- `is_short` is `aspect_ratio is not None and aspect_ratio < 1`. A missing `aspect_ratio` is never a short.
- `thumbnail_url` is the largest thumbnail by width.
- `watch_url` comes from `url`.
- Missing optional values take the defaults.

**Rejection rules:** a missing `video_id`, `title` or `created_timestamp` raises `RejectedPayload(cause=MISSING_FIELD)`; an `InvalidVideoId` raises `cause=INVALID_VIDEO_ID`; a `validate_payload` failure raises `cause=SCHEMA`.

- [ ] **Step 1: Write the failing tests**
  - Models: `test_asset_fields_match_contract`. The field names of `Asset` equal the property names of `$defs.asset` in `byotube.json`, and the same holds for `Channel` against `$defs.channel`.
  - Models: `test_old_names_gone`. `creator`, `creator_thumbnail` and `thirdparty_platform_followers` are not model fields.
  - Mapper: `test_payload_to_row_fields`. Using `video_payload()` from `tests/unit/scrape_exchange_youtube_test.py` (import it), assert:
    - `doc_id == decode_video_id(...)`;
    - `source_key == 'youtube:…'`;
    - `origin == str(ORIGIN_SCRAPE_EXCHANGE)`;
    - `publisher_channel_id` equals the payload's `channel_id`;
    - `channel_id == str(channel_uuid(...))`;
    - `version_ts` equals `created_timestamp` in ms.
  - Mapper: `test_payload_without_title_rejected`: `video_payload()` with `title` deleted raises `RejectedPayload` with `cause == MISSING_FIELD` (Review Focus 2).
  - Mapper: `test_noncanonical_video_id_rejected`: `video_payload()` with `video_id='dQw4w9WgXcR'` raises with `cause == INVALID_VIDEO_ID`.
  - Mapper: `test_missing_aspect_ratio_not_short`: `aspect_ratio` deleted gives `is_short == 0`; `aspect_ratio=0.5625` gives 1; `1.7778` gives 0.
  - Mapper: `test_parquet_record_matches_payload`. The same video as a payload and as a flat Parquet record produces equal `IndexRow`s, apart from `ingested_ts`.
  - Mapper: `test_payload_to_asset_fields`: for `video_payload()`, assert `title`, `publisher_asset_id`, `publisher_channel_id`, `asset_id == video_asset_id(...)`, `channel_id == channel_uuid(...)`, `created_timestamp` equal to the payload's, a non-empty `video_thumbnails` whose largest width matches the payload, and `video_chapters`/`video_captions` lengths equal to the payload's.
  - Mapper: `test_payload_to_asset_matches_contract` (acceptance test "Detail responses validate against contract v3"): every key of `asset.model_dump(exclude_none=True)` is a property of `$defs.asset` in `tests/collateral/byotube.json`, every key of each `video_thumbnails`, `video_chapters` and `video_captions` item is a property of its `$defs` class, and the three required fields are present. The project has no `jsonschema` dependency; don't add one.
  - Mapper: `test_payload_without_created_timestamp_rejected`: `payload_to_asset` raises `RejectedPayload(cause=MISSING_FIELD)`.
- [ ] **Step 2: Run the tests and make sure they fail**

Run: `uv run python -m unittest tests/unit/byotube_models_v3_test.py tests/unit/byotube_scrape_mapper_test.py`
- [ ] **Step 3: Update the models, then fix the call sites of the old names**
  - Find them with `grep -rn "creator_thumbnail\|thirdparty_platform\|\.creator\b\|\['creator'\]" byoda byotubesvr svcserver podserver tools tests`.
  - Fix only uses of the pydantic `Asset`/`Channel` models. Hits in `byoda/datacache/channel_cache.py` and `byotubesvr/routers/data.py` that Task 14 rewrites may be left with a `# Task 14` comment if they don't break imports or tests.
  - Leave `byoda/data_import` alone, apart from the imports it needs.
- [ ] **Step 4: Implement `scrape_mapper.py`**
- [ ] **Step 5: Run the whole unit suite and make sure nothing new fails**

Run: `uv run python -m unittest discover -s tests/unit -p '*_test.py'`

Expected: OK, apart from failures that also fail on the base commit (run the same command there to compare and list them in the commit message).
- [ ] **Step 6: Commit**

---

### Task 6: Phase 0 benchmark (gate)

**Files:**
- Modify: `pyproject.toml` (add `pyarrow`), `uv.lock`
- Create: `byotubesvr/catalogue/sql.py`, `tools/byotube_index_benchmark.py`, `docs/byotube-index-benchmark.md` (results)
- Test: `tests/unit/byotube_sql_test.py`

**Interfaces:**
- Consumes: `parquet_record_to_row` (Task 5), `ManticoreClient` (Task 3), `CategoryDictionary` (Task 4).
- Produces, in `sql.py` (Task 12 executes these; it must not write its own list or search SQL):
  - `def escape_query(text: str) -> str`: escapes every Manticore full-text operator character (`\ ( ) | - ! @ ~ " & / ^ $ = < > [ ] * ? '`) with a backslash, so the text is matched literally
  - `def list_sql(where: list[str], sort_col: str, keyset: tuple[int, str, int] | None, first: int) -> str`: `SELECT ... FROM videos WHERE <LISTABLE_SQL> AND <where...> [AND <keyset>] ORDER BY <sort_col> DESC, source_table DESC, id DESC LIMIT <first+1> OPTION max_matches=<first+1>`. The keyset tuple is `(value, table, sql_id)` and is bound verbatim (the id is already signed).
  - `def search_sql(text: str, offset: int, num: int) -> str`: `MATCH('<escape_query(text)>')` on `videos` with `LISTABLE_SQL`, ordered by `weight() DESC, published_ts DESC`, `LIMIT offset, num OPTION max_matches=1000`. Raises `ValueError` when `offset + num > 1000`.
  - Strings are quoted with a single helper that escapes `'` and `\\`.

**The tool's CLI:**

```
tools/byotube_index_benchmark.py load   --archive DIR --rows N --manticore URL --store URL
tools/byotube_index_benchmark.py query  --manticore URL --concurrency 50 --duration 300
tools/byotube_index_benchmark.py report
```

```
tools/byotube_index_benchmark.py run    --archive DIR --rows N --manticore URL --store URL --concurrency 50
```

- `load` reads only the needed columns with `pyarrow.parquet.ParquetFile.iter_batches(columns=[...])`. It upserts with `ManticoreClient.replace` in batches of 5,000 and prints rows per second. It counts `RejectedPayload` by `cause`.
- **Sampling:** `load` takes every k-th row group across all archive files, with k chosen from the files' metadata so that about N rows are read. The denominator for every ratio is the total row count from the Parquet metadata of all files. The 2026 count is (2026 `published_timestamp` rows in the sample / sample rows) × total rows.
- `query` runs a fixed mix through `sql.py`, reporting p50 and p95 per class:
  - `recent`: page 1 and page 50;
  - 3 categories: page 1 and page 20 each;
  - 3 channels (the 3 largest in the sample): page 1 and page 20 each;
  - 50 search terms from `tools/byotube_benchmark_queries.txt`, which you create with Latin, CJK, Arabic and misspelled terms.
- `run` does `load` and `query` concurrently, so latency is measured during ingest.
- **Memory metric:** anonymous memory of the Manticore container, from `anon` in its cgroup `memory.stat`, sampled every 10 s; page cache is reported separately and not counted against the 16 GB cap.

- [ ] **Step 1: Write the failing SQL builder tests**
  - `test_escape_query_operators`: `escape_query('x@y|z -(w) "q"')` returns `'x\\@y\\|z \\-\\(w\\) \\"q\\"'`.
  - `test_list_sql_keyset`: `list_sql(['category_ids = 3'], 'published_ts', (100, 'scrape', -5), 20)` contains `published_ts < 100 OR (published_ts = 100 AND (source_table < 'scrape' OR (source_table = 'scrape' AND id < -5)))`, `LIMIT 21` and `max_matches=21`.
  - `test_list_sql_quotes_strings`: a `where` value with `'` built through the quote helper cannot close the string.
  - `test_search_sql_window`: `search_sql('a', 990, 10)` works; `search_sql('a', 990, 20)` raises `ValueError`.

Run: `uv run python -m unittest tests/unit/byotube_sql_test.py`. Expected: ImportError.
- [ ] **Step 2: Implement `sql.py` and run the tests until they pass**
- [ ] **Step 3: Add the dependency**

Run: `uv add pyarrow`

Expected: the lockfile updates.
- [ ] **Step 4: Implement the tool** (no unit tests beyond `sql.py`: this is a one-off measurement tool)
- [ ] **Step 5: Run a smoke test locally**

Load 100,000 rows from one local Parquet sample into the test container and run `query` for 30 seconds. It completes with no errors.
- [ ] **Step 6: Ask the user before any remote write**

Write the benchmark commands into `docs/byotube-index-benchmark.md`:
- start a temporary `manticore-bench` container, capped at 16 GB;
- run `run` for 20,000,000 rows from the Parquet archive, then `query` alone for 300 s on the loaded table;
- record the anon-memory samples, `du`, compaction peaks, and the latency of other services on the host before and during the run.

Then ask for permission to run them.
- [ ] **Step 7: Record the results and the extrapolation in the doc**
  - Extrapolate disk and memory to the 2026 row count defined under "Sampling".
  - Gate: anon memory stays under 16 GB, the projected disk stays under 1 TB, rejections of every cause together are below 0.05% of sampled rows, and the p95 for deep pages (during and after load) is acceptable to the user.
  - If any gate fails, stop and report with the spec's options. Don't continue to Task 7.
- [ ] **Step 8: Remove the benchmark container (after asking), then commit `sql.py`, its test, the tool and the doc**

---

### Task 7: Writer, scrape.exchange rows

**Files:**
- Create: `byotubesvr/catalogue/writer.py`
- Test: `tests/unit/byotube_writer_scrape_test.py`

**Interfaces:**
- Consumes: Tasks 1, 3 and 4.
- Produces `class CatalogueWriter`:
  - `__init__(self, manticore: ManticoreClient, cache: Redis)`. `cache` is `dragonfly-cache`, used for detail-entry invalidation.
  - `async load_pod_claims(self) -> None`: fills `self._pod_claimed: set[str]` with every non-empty `publisher_asset_id` in `pod_videos` (deleted rows included). `index-writer` calls it once at start-up. Single writer means the set stays exact.
  - `async upsert_scrape(self, rows: list[IndexRow]) -> WriteStats`
  - `async delete_scrape(self, video_id: str, event_ts_ms: int) -> None`
  - `async lazy_delete_scrape(self, video_id: str) -> None`
  - `detail_cache_key(asset_id: UUID) -> str`: `'detail:asset:<asset_id>'`. Shared with Task 11.
  - `@dataclass WriteStats(written: int, stale: int, revived: int)`
  - Serialization: `self._locks = KeyedLocks()`, a dict of `asyncio.Lock` with a holder-and-waiter refcount per key. `async with self._locks(key):` creates the entry on demand and deletes it when the count drops to 0, so a held or awaited lock is never removed. The key is the `publisher_asset_id` (the video id); a pod row without one is keyed by its `source_key`. Batches group rows by key.
  - **Lock rule:** public writer methods take the lock; private methods ending in `_locked` assume it is held and never take it. Locks are not re-entrant.

**Rules** (from the spec's "Catalogue lifecycle"):
- Content is replaced only when there is no stored row, or the incoming `version_ts` is greater than the stored one.
- A stream delete creates a tombstone with `version_ts = max(stored + 1, event_ts)`. It keeps the id, `source_table`, `source_key`, `asset_id`, `origin`, `publisher_asset_id`, `version_ts` and `deleted`, clears the other fields, and deletes the detail-cache key. If no row exists, the tombstone is still written.
- A lazy delete applies only to an existing row. It sets `lazy_deleted=1` with `version_ts = stored + 1` and invalidates the cache.
- A newer upsert clears `deleted` and `lazy_deleted`.
- Every step that changes listability calls `_reconcile_dedup_locked(video_id)` while holding the lock. It returns immediately when `video_id not in self._pod_claimed`, so scrape.exchange writes for videos no pod claims cost no extra query. It is otherwise a no-op until Task 9.

- [ ] **Step 1: Write the failing tests**
  - `test_insert_new`
  - `test_keyed_locks_released`: after 100 concurrent upserts on 10 keys finish, `len(writer._locks) == 0`.
  - `test_unclaimed_video_no_pod_query`: with `_pod_claimed` empty, `upsert_scrape` of 10 rows issues no query against `pod_videos` (count calls on a spy `ManticoreClient`).
  - `test_older_version_rejected`: v2, then v1. The stored title is v2's, and `stale == 1`.
  - `test_equal_version_rejected`
  - `test_delete_tombstone_keeps_identity`: the identity fields are kept, `title == ''` and `listable()` is False.
  - `test_delete_invalidates_detail_cache`
  - `test_backfill_cannot_resurrect`: delete at t=100, then upsert with v=50. It stays deleted.
  - `test_delete_without_row_writes_tombstone`
  - `test_lazy_delete_uses_stored_version`: stored v=100, then lazy delete. `version_ts == 101`. An upsert with v=100 is rejected; an upsert with v=150 clears `lazy_deleted`.
  - `test_lazy_delete_unknown_id_noop`
  - `test_concurrent_versions_converge`: `asyncio.gather` over 20 upserts with shuffled versions. The stored version is the maximum.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 8: Writer, pod rows

**Files:**
- Modify: `byotubesvr/catalogue/writer.py`
- Test: `tests/unit/byotube_writer_pod_test.py`

**Interfaces:**
- Produces, on `CatalogueWriter`:
  - `async _find_pod_doc(self, member_id: UUID, asset_id: UUID) -> tuple[int, IndexRow | None]`: probes `pod_doc_id(m, a, 0)`, `1`, `2`… and returns the first id whose stored `source_key == pod_source_key(m, a)`, or the first empty id with `None`. Every `pod_*` method resolves its row through it.
  - `async upsert_pod(self, row: IndexRow) -> None`: content is version-gated; the doc id comes from `_find_pod_doc`. Adds `row.publisher_asset_id` to `_pod_claimed`.
  - `async pod_unavailable(self, member_id: UUID, asset_id: UUID, version_ts: int) -> None`: tombstones only when `version_ts` is greater than the stored one.
  - `async pod_removed(self, member_id: UUID, asset_id: UUID) -> None`: tombstone with `version_ts = stored + 1`.
  - Pod tombstones keep the same fields as scrape.exchange tombstones and delete the detail-cache key.
  - `async pod_refresh_ok(self, member_id: UUID, asset_id: UUID, row: IndexRow | None, interval_ms: int) -> None`: bookkeeping always applies; content applies only when `row.version_ts` is newer.
  - `async pod_refresh_failed(self, member_id: UUID, asset_id: UUID, max_failures: int, backoff_ms: int) -> None`
- Produces, in a new `byotubesvr/catalogue/queries.py` (Task 12 extends this module):
  - `async due_pod_rows_query(mc: ManticoreClient, now_ms: int, limit: int) -> list[IndexRow]`: `pod_videos` rows with `next_refresh_ts < now_ms AND deleted = 0`, whatever `hidden_dedup` and `unhealthy` are, ordered by `next_refresh_ts ASC`. The writer has no copy of this predicate.

- [ ] **Step 1: Write the failing tests**
  - `test_pod_unavailable_tombstone_blocks_older`: after `pod_unavailable(v=10)`, `upsert_pod(v=5)` stays deleted, and `upsert_pod(v=20)` revives the row.
  - `test_older_unavailable_ignored`: stored v=20, then `pod_unavailable(v=10)`. The row stays listable.
  - `test_pod_tombstone_invalidates_cache`: `pod_removed` and `pod_unavailable` both delete `detail:asset:<asset_id>` from the cache.
  - `test_pod_removed_blocks_resync`: `pod_removed`, then re-running the same `upsert_pod` (the initial sync) stays deleted.
  - `test_refresh_same_version_updates_bookkeeping`: `next_refresh_ts` advances, `refresh_failures` resets to 0, and the content is unchanged.
  - `test_refresh_failures_mark_unhealthy`: `max_failures=3`. After 3 failures `unhealthy=1`. The next `pod_refresh_ok` clears it.
  - `test_unhealthy_and_dedup_rows_still_due`: rows with `hidden_dedup=1` and with `unhealthy=1` and a past `next_refresh_ts` are returned by `due_pod_rows_query`; a `deleted=1` row and a future one are not.
  - `test_pod_hash_collision_probes`: patch `pod_doc_id` so two assets share probe 0. Both rows are stored with distinct ids and correct `source_key`s.
  - `test_collided_row_lifecycle`: with the same patch, `pod_refresh_ok`, `pod_refresh_failed` and `pod_removed` on the second asset change only the second row; the first row is byte-for-byte unchanged.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 9: Deduplication and sweep

**Files:**
- Modify: `byotubesvr/catalogue/writer.py`
- Test: `tests/unit/byotube_writer_dedup_test.py`

**Interfaces:**
- Produces:
  - `async _reconcile_dedup_locked(self, video_id: str) -> None` (lock already held; replaces Task 7's stub): if `video_id in _pod_claimed`, sets `hidden_dedup` on every pod row with `publisher_asset_id == video_id` to whether a listable scrape.exchange row exists. It touches only `hidden_dedup`.
  - `async sweep_dedup(self) -> int`: for each claimed video id, takes its lock and calls `_reconcile_dedup_locked`; returns the number of rows changed.
  - `upsert_pod` takes the same `video_id` lock as the scrape.exchange writes.

- [ ] **Step 1: Write the failing tests**
  - Each test asserts both rows: the scrape row's `listable()` and the pod row's `hidden_dedup` and `listable()`.
  - `test_pod_first_then_scrape_hides_pod`: pod row alone has `hidden_dedup=0`; after the scrape upsert, pod `hidden_dedup=1`, scrape listable.
  - `test_scrape_first_then_pod_hidden`: same end state, written in the other order.
  - `test_scrape_tombstone_unhides_healthy_pod`: after `delete_scrape`, pod `hidden_dedup=0` and listable.
  - `test_scrape_tombstone_keeps_unhealthy_pod_hidden`: `hidden_dedup=0`, `unhealthy=1`, not listable.
  - `test_lazy_delete_unhides_pod`: after `lazy_delete_scrape`, pod `hidden_dedup=0` and listable.
  - `test_concurrent_pod_and_scrape_writes`: `gather(upsert_pod, upsert_scrape)` 100 times in random order. It always ends with `hidden_dedup=1`.
  - `test_sweep_repairs_flag`: force `hidden_dedup=0` with `update_flags` while a listable scrape row exists. `sweep_dedup() == 1`, and the flag is back to 1.
  - `test_sweep_clears_flag`: force `hidden_dedup=1` on a pod row whose scrape row is tombstoned, and on one with no scrape row. `sweep_dedup() == 2`, and both flags are 0.
  - `test_sweep_ignores_unclaimed`: a pod row with empty `publisher_asset_id` and `hidden_dedup` forced to 1 is untouched by the sweep.
  - `test_pod_without_youtube_id_never_hidden`
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 10: Write queue and index-writer process

**Files:**
- Create: `byotubesvr/catalogue/write_queue.py`, `byotubesvr/index_writer.py`
- Test: `tests/unit/byotube_write_queue_test.py`

**Interfaces:**
- Produces:
  - `class WriteOp(StrEnum)`: `POD_UPSERT`, `POD_UNAVAILABLE`, `POD_REMOVED`, `POD_REFRESH_OK`, `POD_REFRESH_FAILED`, `SCRAPE_LAZY_DELETE`, `BACKFILL_START`
  - `class WriteRequest(BaseModel)`: `op`, `member_id: UUID | None`, `asset_id: UUID | None`, `video_id: str | None`, `version_ts: int | None`, `row: IndexRow | None`, `backfill: BackfillSpec | None`
  - `class BackfillSpec(BaseModel)`: `run_name: str`, `published_from: datetime | None`, `published_to: datetime | None`, `files: list[str] | None`
  - Refresh policy constants in `write_queue.py`, used only by `dispatch`: `REFRESH_INTERVAL_MS = 3_600_000`, `REFRESH_MAX_FAILURES = 24`, `REFRESH_BACKOFF_MS = 3_600_000`. The workers don't send them.
  - `class WriteQueue`:
    - `async setup(store_url: str, stream: str = 'index-writes', group: str = 'index-writer')`
    - `async put(req: WriteRequest) -> str`
    - `async consume(handler: Callable[[WriteRequest], Awaitable[None]], consumer: str, reclaim_idle_ms: int = 60_000) -> None`: XREADGROUP; XACK only after the handler succeeds; a pending entry idle longer than `reclaim_idle_ms` is reclaimed with XAUTOCLAIM.
  - `async dispatch(writer: CatalogueWriter, req: WriteRequest, start_backfill: Callable[[BackfillSpec], None]) -> None`: maps each op to its writer method, passing the refresh constants to `pod_refresh_ok(member_id, asset_id, row, REFRESH_INTERVAL_MS)` and `pod_refresh_failed(member_id, asset_id, REFRESH_MAX_FAILURES, REFRESH_BACKOFF_MS)`. `BACKFILL_START` calls `start_backfill(spec)`, which starts the backfill as a task inside `index-writer` (Task 11b) and returns at once; a second request for a run that is still going is ignored.
  - `byotubesvr/index_writer.py` runs these tasks under an anyio task group:
    - `writer.load_pod_claims()` once, before anything else;
    - `queue.consume(dispatch)`;
    - `sweep_dedup` every 600 s;
    - the scrape.exchange stream (Task 11a);
    - the weekly gap-fill scheduler (Task 11b);
    - backfill runs started by `BACKFILL_START`.

    All of them share one `CatalogueWriter`, so its locks serialize every write. Its config comes from `CONFIG_FILE`, keys `svcserver.manticore_url`, `svcserver.dragonfly_cache_url`, `svcserver.dragonfly_store_url`, `svcserver.scrape_exchange_url` and `svcserver.archive_dir` (Task 14 lists them all). It exposes Prometheus metrics on port `5000`, like the existing workers.

- [ ] **Step 1: Write the failing tests**
  - `test_put_consume_ack`: after the handler returns, `XPENDING` for the group is 0.
  - `test_handler_failure_not_acked`: with `reclaim_idle_ms=200`, the handler raises on the first delivery; the same entry id is delivered again within 2 s and then acked.
  - `test_dispatch_routes_each_op`: with a `Mock` writer, assert the exact call and arguments for every `WriteOp`, e.g. `POD_REFRESH_FAILED` calls `pod_refresh_failed(m, a, 24, 3_600_000)` and `BACKFILL_START` calls `start_backfill(spec)`.
  - `test_queue_survives_restart`: put an entry, `restart_dragonfly_store()`, set up a new `WriteQueue` and consume it.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 11a: scrape.exchange stream consumer

**Files:**
- Create: `byotubesvr/catalogue/scrape_stream.py`
- Test: `tests/unit/byotube_scrape_stream_test.py`

**Interfaces:**
- Consumes: `payload_to_row`, `CatalogueWriter.upsert_scrape` and `delete_scrape`.
- Produces `class ScrapeStreamConsumer`:
  - `__init__(url: str, writer: CatalogueWriter, categories: CategoryDictionary, store: Redis, batch_size: int = 500, flush_interval: float = 1.0)`
  - `async run(self) -> None`

**Behaviour:**
- **Wire contract** (copied from the scrape-api `server/models/messages.py` and `server/message_contract.py`; that repo is not in this checkout).
  - Connect to `wss://scrape.exchange/api/v1/messages` (from `svcserver.scrape_exchange_url`) and send this subscribe message:

    ```json
    {"request_id": "<uuid4>", "command": "subscribe", "subscription_type": "payload",
     "username": "drand", "platform": "youtube", "entity": "video"}
    ```

    The server answers `{"request_id", "success": true, "command": "subscribe", "channel", "message"}`. `success: false` is logged and retried with the reconnect backoff.
  - Each event arrives as:

    ```json
    {"request_id": "<uuid>", "channel": "publish_payload:drand;youtube;video;<creator>;<topic>;<video_id>",
     "subscription_type": "payload",
     "data": {"username": "drand", "platform": "youtube", "entity": "video",
              "platform_creator_id": "<channel id or null>", "platform_topic_id": null,
              "platform_content_id": "<video_id>", "item_id": "<uuid>",
              "publish_type": "create" | "update" | "delete",
              "data_url": "<url or null>", "data": {<boinko 0.0.2 payload>} | null}}
    ```

  - The outer `data` is the `PayloadEvent`; the inner `data` is the video payload.
- A receive task appends events to an in-memory buffer. A flush task writes a batch when it has `batch_size` events or `flush_interval` has passed. The receive loop never awaits a Manticore write.
- `publish_type == 'delete'` (inner `data` is null) calls `delete_scrape(platform_content_id, event_ts_ms)`. `PayloadEvent` carries no timestamp, so `event_ts_ms` is the receive time in ms. A non-delete event with `data: null` is counted as `RejectedPayload(cause=MISSING_FIELD)`.
- A `RejectedPayload` increments `scrape_stream_rejected_total{cause=...}`. An event whose `username` is not `drand` is dropped and counted as `scrape_stream_foreign_total`.
- On disconnect, reconnect with exponential backoff (1 s to 60 s), resubscribe, and append the outage `{start_ms, end_ms}` to the list `ingest:outages` in `dragonfly-store`.

- [ ] **Step 1: Write the failing tests**
  - Run them against a local `websockets.serve` fake. The fake enforces the server's limits: it queues at most 128 messages or 4 MiB per connection and closes with code 1013 when the client has not read a message for 10 s.
  - `test_subscribes_with_drand_filter`: the first message the fake receives equals the subscribe JSON above (apart from `request_id`).
  - `test_payload_events_batched`: 1,200 events give 3 `upsert_scrape` calls with batch size 500.
  - `test_delete_event_calls_delete_scrape`: a `publish_type='delete'` event for `dQw4w9WgXcQ` calls `delete_scrape('dQw4w9WgXcQ', ts)` with `ts` within 1 s of now.
  - `test_foreign_uploader_dropped`: an event with `username='other'` writes nothing.
  - `test_rejected_payload_counted_not_fatal`
  - `test_reconnect_records_outage`: the fake closes, then accepts again. One outage is recorded, and the second subscription is sent.
  - `test_slow_writer_does_not_block_receive`: the writer sleeps 2 s, while the fake sends 300 events in 0.5 s. All 300 are received with no close code 1013.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 11b: Parquet backfill and weekly gap fill

**Files:**
- Create: `byotubesvr/catalogue/backfill.py`
- Modify: `byotubesvr/index_writer.py` (pass `start_backfill` to `dispatch`, schedule `weekly_gap_fill`)
- Test: `tests/unit/byotube_backfill_test.py`

**Interfaces:**
- Produces:
  - `async backfill(archive_dir: str, writer: CatalogueWriter, categories: CategoryDictionary, store: Redis, published_from: datetime | None, published_to: datetime | None, files: list[str] | None = None, batch_size: int = 5000) -> BackfillStats`: when both dates are None, every row is included (gap-fill mode).
  - `backfill` takes a `run_name: str` argument, and its writer is the shared `CatalogueWriter` of `index-writer`; it is only ever called from inside `index-writer`.
  - `def new_weekly_archives(archive_dir: str, done: set[str]) -> list[str]`: the dated `*.parquet` files not in `done`.
  - `async weekly_gap_fill(archive_dir, writer, categories, store) -> BackfillStats`: reads `done` from `backfill:done:weekly` and calls `backfill(run_name='weekly', files=new_weekly_archives(...), published_from=None, published_to=None)`. Scheduled daily at 04:00 by `index-writer`.
  - Checkpoints, for every run including `weekly`: the set `backfill:done:<run_name>` holds finished file names, and the hash `backfill:progress:<run_name>` holds `{file: row_group_index}` (the next row group to read).
  - CLI: `python -m byotubesvr.catalogue.backfill --run 2026 --from 2026-01-01 --to 2027-01-01 [--files ...]`. It does not touch Manticore: it puts `WriteRequest(op=BACKFILL_START, backfill=BackfillSpec(...))` on `index-writes` and exits.

- [ ] **Step 1: Write the failing tests**
  - Use 3 small Parquet files written by the test with `pyarrow`.
  - `test_date_filter`: only 2026 `published_timestamp` rows are written.
  - `test_restart_same_catalogue`: kill the run after file 1 by raising from a patched writer. The re-run's final rows equal an uninterrupted run.
  - `test_gap_fill_ignores_publish_date`: rows from 2015 are written in gap-fill mode.
  - `test_new_weekly_archives_skips_done`
  - `test_older_archive_does_not_overwrite_stream`: a stream row with v=200, then an archive row with v=100. The stream row is kept.
  - `test_backfill_and_stream_serialized`: run `backfill` and 200 `upsert_scrape` calls for the same video ids concurrently on one `CatalogueWriter`; every stored row has the maximum `version_ts` of its inputs.
  - `test_cli_enqueues_only`: the CLI puts one `BACKFILL_START` request with the given spec and creates no `ManticoreClient` (patch `ManticoreClient.setup` to raise).
  - `test_weekly_checkpoint_keys`: `weekly_gap_fill` records finished files in `backfill:done:weekly` and skips them on the next call.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 12: Queries and cursors

**Files:**
- Modify: `byotubesvr/catalogue/queries.py` (created in Task 8)
- Test: `tests/unit/byotube_queries_test.py`

**Interfaces:**
- Produces:
  - `class ListSort(StrEnum)`: `RECENT='recent'` (on `published_ts`), `VIEWS='views'` (on `view_count`)
  - `@dataclass ListSelector`: `sort: ListSort`, `category: str | None`, `publisher_channel_id: str | None`, `member_id: UUID | None`, `channel_id: UUID | None`, `short: bool | None`. `validate()` raises `ValueError` when the scrape.exchange channel and the pod channel selectors are combined, or `member_id` is given without `channel_id`.
  - `encode_cursor(secret: bytes, sort: ListSort, value: int, table: SourceTable, sql_id: int) -> str` and `decode_cursor(secret: bytes, cursor: str, sort: ListSort) -> tuple[int, str, int]`: urlsafe base64 of JSON plus an HMAC-SHA256 tag. `sql_id` is the signed id as SQL returned it. `decode_cursor` raises `InvalidCursor` on bad base64 or JSON, a bad tag, or a sort mismatch. The API passes `svcserver.cursor_secret` encoded as UTF-8; tests pass `b'test-secret'`.
  - `async list_videos(mc, cats, secret: bytes, sel: ListSelector, first: int, after: str | None) -> tuple[list[tuple[IndexRow, str]], bool]`: the rows with their cursors, and `has_next`. `first` is capped at 100. SQL comes from `sql.list_sql`.
  - **Type-ahead (user decision):** search matches prefixes of the last term. `sql.search_sql` gains `prefix_last: bool = True`: after `escape_query`, a `*` is appended to the last whitespace-separated term when that term has at least `min_prefix_len` (2) characters. Earlier terms match whole words. Test: `test_search_prefix_last_term`: a title `hello world` is found by `hel`, `hello wor` and `hello world`, and not by `hel wor`.
  - `async search_videos(mc, text: str, offset: int, num: int) -> list[tuple[IndexRow, str]]`: SQL from `sql.search_sql`; each row's cursor is `str(offset + index)`, its absolute position in the result window. Raises `ValueError` when `offset + num > 1000`.
  - `async detail_row(mc, asset_id: UUID, member_id: UUID | None) -> IndexRow | None`: excludes only `deleted` and `lazy_deleted`.
  - `async alternative_sources(mc, video_id: str) -> list[IndexRow]`: pod rows with `hidden_dedup=1`, `unhealthy=0` and `deleted=0`.

**Query rules:**
- List and search queries query `videos` with `LISTABLE_SQL`.
- Keyset condition:

  ```
  sort < v OR (sort = v AND (source_table < t OR (source_table = t AND id < i)))
  ```

  Order by `sort DESC, source_table DESC, id DESC`, with `LIMIT first + 1` and `OPTION max_matches = first + 1`.
- `IndexRow.doc_id` is unsigned; cursors and keyset binds use the signed SQL id (Global Constraints).

- [ ] **Step 1: Write the failing tests**
  - `test_equal_timestamps_no_dupes_or_gaps`: 60 rows over both tables share 3 timestamps. Paging 7 at a time yields every row exactly once, in order.
  - `test_high_ids_paginate`: 40 scrape rows share one `published_ts`; 20 have ids below 2^63 and 20 above (e.g. decoded from video ids ending in `Q` and in `w` respectively). Paging 3 at a time yields all 40 exactly once, and the order matches a single unpaged `ORDER BY id DESC` query.
  - `test_deep_page`: 5,000 rows, walk to page 100. Page 100 matches the slice of a full sort.
  - Seed for the four filter tests: 30 rows. 10 have category `Music`, 10 `News`, 10 none; ids 1–15 are shorts; rows 1–10 have `publisher_channel_id='UCa'`; pod rows 21–30 have `member_id=M`, `channel_id=C`.
  - `test_category_filter`: `category='Music'` returns exactly the 10 `Music` ids. An unknown category returns 0 rows, not an error.
  - `test_short_filter`: `short=True` returns ids 1–15; `short=False` returns 16–30.
  - `test_scrape_channel_filter`: `publisher_channel_id='UCa'` returns ids 1–10.
  - `test_pod_channel_filter`: `member_id=M, channel_id=C` returns ids 21–30.
  - `test_hidden_rows_excluded_from_lists_and_search`
  - `test_detail_row_includes_hidden_pod`
  - `test_invalid_cursor_rejected`: a tampered tag, a sort mismatch, a cursor signed with another secret and the string `'garbage'` all raise `InvalidCursor`.
  - `test_search_cursors`: `search_videos(mc, 'a', 10, 5)` returns cursors `'10'`…`'14'`.
  - `test_search_escapes_operators` (Review Focus 3): titles `a "b" c` and `x@y|z -(w)` are found by searching for those exact strings, and nothing raises.
  - `test_search_window_cap`: `offset=990, num=10` succeeds; `offset=990, num=20` raises `ValueError`.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 13: Detail fetch and lazy delete

**Files:**
- Create: `byotubesvr/catalogue/detail.py`
- Modify: `byoda/data_import/scrape_exchange_youtube.py` (two additions below; existing methods unchanged)
- Test: `tests/unit/byotube_detail_test.py`, and the existing `tests/unit/scrape_exchange_youtube_test.py` still passes

**Interfaces:**
- Consumes:
  - `payload_to_asset`, `channel_payload_to_channel`;
  - `ScrapeExchangeYouTubeClient.fetch_payload` from `byoda/data_import/scrape_exchange_youtube.py`;
  - `WriteQueue`, `detail_cache_key`.
- Produces, on `ScrapeExchangeYouTubeClient`:
  - `async content_records(self, entity: str, platform_content_id: str) -> list[dict]`: `GET /api/v1/data/content/youtube/{entity}/{platform_content_id}` and returns the `node`s of the response's `edges`. The response is `{"total_count": int, "edges": [{"cursor": str, "node": {...}}], "page_info": {"has_next_page": bool, "end_cursor": str | null}}`; each node has `item_id`, `username`, `schema_username`, `platform`, `entity`, `version`, `platform_content_id`, `platform_creator_id`, `data_url`, `created_timestamp` and `last_modified_timestamp`. A 404 raises `ScrapeExchangeNotFound`; other non-2xx statuses raise `ScrapeExchangeUnavailable`.
  - `filter(...)` gains an optional `username: str | None = None`, sent in the `/api/v1/filter` body when set (the server's `PostFilterRequestModel` accepts it).
  - `data_url` fetches stay rate-limited to 10 per second per process by the existing `_rate_limit_data_url_fetch`, which is enough for detail views.
- Produces `class DetailService`:
  - `__init__(scrape_client, cache: Redis, store: Redis, queue: WriteQueue, ttl: int = 3600, lazy_delete_after: int = 3600, clock: Callable[[], float] = time.time)`
  - `async scrape_asset(self, row: IndexRow) -> Asset | None`:
    1. Check the cache.
    2. On a miss, call `content_records('video', video_id)` and pick the node with `username == 'drand'` and `schema_username == 'boinko'`, newest `last_modified_timestamp` first. No such node counts as a 404.
    3. Fetch its `data_url`, map it with `payload_to_asset` and cache it.
  - `async pod_asset(self, row: IndexRow) -> Asset | None`: uses the existing `AssetCache._asset_query` logic, moved here as `query_pod_asset(member_id, asset_id)`.
  - `async scrape_channel(self, publisher_channel_id: str) -> Channel | None`: `filter(entity='channel', platform_content_id=<id>, username='drand')` with `schema_username=boinko`, version `0.0.2`, then `fetch_payload` on the first edge's `data_url`. Cached under `detail:channel:<id>`.

**Lazy delete:**
- The marker lives in `dragonfly-store` (`store`), not the evicting cache. On a 404, set `lazy404:<video_id> = clock()` with `NX` and a TTL of 7 days, and return None.
- On a later 404 at least `lazy_delete_after` seconds after the stored time, `put(WriteRequest(op=SCRAPE_LAZY_DELETE, video_id=…))`.
- Any non-404 failure (5xx, 429, timeout) raises `DetailUnavailable` and never counts as a 404.

- [ ] **Step 1: Write the failing tests**
  - Use a fake HTTP client in the style of `FakeHttpClient` in `tests/unit/scrape_exchange_youtube_test.py`, and a `clock` that the test advances.
  - `test_cache_hit_no_fetch`
  - `test_picks_drand_record`: the content endpoint returns two nodes, `username='other'` with `data_url=A` and `username='drand'` with `data_url=B`. Only B is fetched, and the asset's title is B's.
  - `test_single_404_no_lazy_delete`: one 404 sets `lazy404:<id>` in the store and enqueues nothing.
  - `test_second_404_after_window_enqueues`: 404, advance the clock 3,601 s, 404 again. Exactly one `SCRAPE_LAZY_DELETE` for the id is queued.
  - `test_second_404_inside_window_no_enqueue`: 404, advance 1,800 s, 404. Nothing is queued.
  - `test_no_drand_node_counts_as_404`: only `username='other'` nodes. Same as a 404.
  - `test_429_and_5xx_not_counted_as_404`
  - `test_channel_fetch_cached`: the filter body contains `"username": "drand"`; a second call makes no HTTP request.
  - Client: `test_content_records_parses_edges` and `test_filter_sends_username` in `tests/unit/scrape_exchange_youtube_test.py`.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 14: API wiring, routers and shortcuts

**Files:**
- Modify: `byotubesvr/main.py`, `byotubesvr/routers/data.py`, `byotubesvr/routers/search.py`, `byotubesvr/routers/asset_reaction.py`, `byotubesvr/models/lite_api_models.py`, `byotubesvr/database/asset_reaction_store.py`, `byoda/datacache/channel_cache.py`, `byoda/models/data_api_models.py` (shortcut and detail response models), `config.yml-byotube` (local, untracked), `config-sample.yml`
- Test: `tests/unit/byotube_api_test.py`, `tests/unit/byotube_persistence_test.py`, plus the existing `tests/unit/asset_reactions_test.py` and `tests/unit/lite_store_test.py`

**Interfaces:**
- **Config keys** under `svcserver:`:
  - `manticore_url`
  - `dragonfly_cache_url`
  - `dragonfly_store_url`
  - `cursor_secret`
  - `scrape_exchange_url` (default `https://scrape.exchange`)
  - `member_cache`: svcserver's member database, read-only
  - `lite_db`: the lite Postgres
  - `archive_dir`, the directory with the Parquet archives, read by `index-writer`

  This is the only list of byotubesvr keys; every process reads them from `svcserver:`. Add them to `config-sample.yml` with placeholder values. The API stops reading `asset_cache*`, `channel_cache*` and `lite_store`, but the keys stay in the config until Task 15, because the workers still read them.
- **Lifespan:**
  - `config.manticore`, `config.category_dictionary`, `config.write_queue`, `config.detail_service`.
  - `config.cache` is `dragonfly-cache` and `config.store` is `dragonfly-store`.
  - The lite stores (`NetworkLinkStore`, `AssetReactionStore`, `SettingsStore`), the channel shortcuts and the email `Queue` use `dragonfly_store_url`.
  - `FastAPILimiter` uses `dragonfly_cache_url`.
- **Endpoints**, as in the spec's "Endpoints" section:
  - `GET /api/v1/service/data?sort&category&publisher_channel_id&member_id&channel_id&short&first&after` returns `QueryResponseModel[ListingAsset]`, with `EdgeResponse.origin = row.origin`. A `ValueError` or `InvalidCursor` gives 400.
  - `GET /api/v1/service/asset?asset_id&member_id` returns `AssetDetailResponse`, defined in `data_api_models.py` as `class AssetDetailResponse(EdgeResponse[Asset]): alternative_sources: list[ListingAsset] = []`. `alternative_sources` sits on the edge, next to `node`, and is filled only for a scrape.exchange asset. No row gives 404, and `DetailUnavailable` gives 502.
  - `GET /api/v1/service/search/asset?text&offset&num` returns `list[EdgeResponse[ListingAsset]]`, each edge with `origin = row.origin` and `cursor` from `search_videos`. Going past the window gives 400.
  - `GET /api/v1/service/channel?publisher_channel_id` or `?member_id&channel_id` returns `EdgeResponse[Channel]`.
  - Shortcuts: `ChannelShortcutResponse` becomes `{source: SourceTable, origin: UUID, publisher_channel_id: str | None, channel_id: UUID | None}`.
    - The shortcut values are `s:<publisher_channel_id>` and `p:<member_id>:<channel_id>`.
    - `ChannelCache.get_shortcut_value`, `set_shortcut` and `get_shortcut` are rewritten for these values and stored in `dragonfly-store`.
    - `get_channel_shortcut_value` takes either selector.
  - Reactions: `AssetReactionRequestModel` (in `lite_api_models.py`) accepts `member_id == ORIGIN_SCRAPE_EXCHANGE`. A pydantic `model_validator` on that model enforces, for such reactions, `asset_class == 'public_assets'` and an `asset_url` matching `^https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}$`; a violation is a 422. `AssetReactionStore` keeps its existing checks unchanged.

- [ ] **Step 1: Write the failing tests**
  - Use FastAPI `TestClient` with the Task 2 containers and seeded rows.
  - **No network:** after the lifespan starts, the test replaces `config.detail_service.scrape_client` with a client on the `FakeHttpClient` from `tests/unit/scrape_exchange_youtube_test.py`, and patches `byotubesvr.catalogue.detail.query_pod_asset` with an `AsyncMock` returning a fixed `Asset`. No test reaches scrape.exchange or a pod.
  - `test_data_recent_first_page`
  - `test_invalid_cursor_returns_400` (Review Focus 4)
  - `test_conflicting_selectors_400`
  - `test_lists_work_when_scrape_exchange_down`: point `scrape_exchange_url` at a closed port. Lists and search return 200.
  - `test_asset_detail_scrape_with_alternatives`
  - `test_asset_detail_hidden_pod_row_200`
  - `test_search_returns_listing_assets`
  - `test_shortcut_scrape_round_trip` and `test_shortcut_pod_round_trip`
  - `test_reaction_on_scrape_video`: a scrape reaction with a valid watch URL returns 200; `asset_class='private_assets'` returns 422; `asset_url='https://example.com/x'` returns 422.
  - `test_search_returns_listing_assets` also asserts every edge has `origin` and `cursor`.
  - `byotube_persistence_test.py`, `test_store_restart_keeps_everything` (acceptance test "Persistence"): write one item of each of the eight durable classes (a shortcut, a network link, a reaction, a setting, a queued email, a category dictionary entry, a backfill checkpoint, an unconsumed `index-writes` entry), call `restart_dragonfly_store()`, and read all eight back through their own classes.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement the lifespan and routers**

Delete the `AssetCache` and `ChannelCache` list usage from byotubesvr.
- [ ] **Step 4: Run the new tests and the whole unit suite, and make sure nothing new fails**

Run: `uv run python -m unittest discover -s tests/unit -p '*_test.py'`
- [ ] **Step 5: Commit**

---

### Task 15: Pod workers

**Files:**
- Modify: `byoda/util/updates_listener.py` (the `UpdateListenerService` subclass only), `byotubesvr/updates_worker.py`, `byotubesvr/refresh_worker.py`, `byotubesvr/channel_refresh_worker.py`
- Modify: `config-sample.yml` (remove `asset_cache*`, `channel_cache*`, `lite_store`); each worker's `setup_server()` lives in its own worker file listed above
- Create: `byotubesvr/catalogue/pod_mapper.py`: `async def pod_node_to_row(member_id: UUID, node: dict, categories: CategoryDictionary, now_ms: int) -> IndexRow` (async because `CategoryDictionary.ids_for` is)
- Test: `tests/unit/byotube_pod_workers_test.py`; the existing `tests/integration/updates_listener.py` must still pass if it can run locally.

**Interfaces:**
- Consumes: `WriteQueue`, `WriteRequest`, `pod_node_to_row`, `due_pod_rows_query(mc, now_ms, limit)` (Task 8), `query_pod_asset` (Task 13).
- Produces: `UpdateListenerService.setup(...)` takes `queue: WriteQueue` and `categories: CategoryDictionary` in place of `asset_cache` and `channel_cache`. Its other parameters are unchanged.
- **Worker setup:** each worker's `setup_server()` stops calling `server.setup_asset_cache()` and `setup_channel_cache()` and instead creates a `WriteQueue`, a `CategoryDictionary` and (refresh worker) a `ManticoreClient` for reads, from the `svcserver:` keys. Then the old keys are removed from `config-sample.yml`.
- **`UpdateListenerService`:**
  - It overrides the three gates so that `ingest_status == 'unavailable'` produces `WriteRequest(op=POD_UNAVAILABLE)`.
  - It reads the channel from the v3 field `publisher_channel` (and annotations from `annotations`), never `node['creator']`.
  - It writes through `WriteQueue.put` instead of the asset cache. `UpdatesListener` and `UpdateListenerMember` are unchanged.
- **`updates_worker.py`:**
  - Every 60 s, run `members = await member_db.get_members()` and start listeners for new members. Listener state lives in a local dict.
  - Each new listener runs `get_all_data()` (bounded by `MAX_ASSET_AGE`), turning each asset into `POD_UPSERT`.
  - Delete every `get_next` and `add_member` call.
- **`refresh_worker.py`:**
  - Loop on `due_pod_rows_query`, re-query each pod (`query_pod_asset`) and put the result:
    - success: `POD_REFRESH_OK` with the row;
    - not found: `POD_REMOVED`;
    - error: `POD_REFRESH_FAILED`.
  - The failure policy (24 hourly attempts, about a day) lives in `write_queue.py` (Task 10); the worker sends only the outcome.
- **`channel-refresh-worker`:** writes channel details to `dragonfly-cache` only.

- [ ] **Step 1: Write the failing tests**
  - `test_service_listener_without_creator` (Review Focus 5): a v3 node with no `creator` produces a `POD_UPSERT`.
  - `test_service_listener_unavailable_enqueued`
  - `test_member_listener_unchanged`: `UpdateListenerMember` still skips unavailable assets.
  - `test_discovery_read_only`: a fake `MemberDb` whose `get_next`, `add_member` and every other write method raise `AssertionError`. A discovery cycle calls only `get_members` and completes.
  - `test_workers_never_write_manticore`: patch `CatalogueWriter.__init__` to raise, then run one cycle of each worker's loop; nothing raises. `grep -n "CatalogueWriter\|\.replace(\|update_flags" byotubesvr/*_worker.py` finds nothing.
  - `test_workers_start_without_old_keys`: each worker's `setup_server()` succeeds with a config that has no `asset_cache*` or `channel_cache*` keys.
  - `test_refresh_outcomes`: pod ok, missing and erroring give `POD_REFRESH_OK`, `POD_REMOVED` and `POD_REFRESH_FAILED`.
  - `test_pod_node_to_row`: maps `publisher_views`, `screen_orientation_horizontal=False` to `is_short=True`, `publisher_asset_id`, and `origin=member_id`. A node without `screen_orientation_horizontal` gives `is_short=False`.
- [ ] **Step 2: Run the tests and make sure they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run the tests and make sure they pass**
- [ ] **Step 5: Commit**

---

### Task 16: Remove superseded code

**Files:**
- Modify or delete what `grep -rn "AssetCache\|SearchableCache\|get_list_permutations\|get_oldest_expired_item\|redis.lua" byoda byotubesvr svcserver podserver tests` shows is used only by byotubesvr.

- [ ] **Step 1: List each hit and decide keep or remove**

A hit in `svcserver`, `podserver` or a test outside byotubesvr means keep. Put the list in the commit message.
- [ ] **Step 2: Remove the byotubesvr-only code**

Delete `byotubesvr/redis.lua` if nothing loads it.
- [ ] **Step 3: Run the whole unit suite**

Run: `uv run python -m unittest discover -s tests/unit -p '*_test.py'`

Expected: OK, with only failures that also fail on `main`. Compare by running the same command on `main`.
- [ ] **Step 4: Commit**

---

### Task 17: Deployment

**Files:**
- Create: `docs/infrastructure/byotube-compose.yml`, `docs/infrastructure/byotube-server.md` (runbook), `Dockerfile-byotube-index-writer`
- Modify: `docker-build.sh`. Add target `iw` for the index-writer image (tagged `latest` on main), following the existing service-target pattern.

**Compose services:**
- `manticore`: memory limit 16g, data in a bind mount, `ulimit nofile=1048576:1048576` (with the default 1024 the benchmark failed merges and refused connections), `rt_mem_limit='1G'` on `scrape_videos` to keep the chunk count low, and searchd `optimize_cutoff` set to 4 (the default is twice the core count, and every query visits every chunk). See `docs/byotube-index-benchmark.md`.
- `dragonfly-cache`: `--jsonpathv2=false --cache_mode=true --maxmemory=8gb --dbfilename=`.
- `dragonfly-store`: `--jsonpathv2=false --maxmemory=4gb --snapshot_cron='*/5 * * * *' --dir=/data`.
- `postgres`: lite DB in a bind mount.
- `byotube-api` (port 8020).
- `index-writer`: mounts the Parquet archive read-only at the path in `svcserver.archive_dir`.
- `pod-updates-worker`, `pod-refresh-worker`, `channel-refresh-worker`, `email-worker`.

They all share one network. Only `byotube-api` publishes a port, for the reverse proxy.

**Runbook sections:**
1. Prerequisites:
   - svcserver's member database is reachable from the host, with a password, and closed to other hosts.
   - Copy the secrets of the service to the host.
2. Bring-up order:
   - `ensure_tables` (index-writer start-up);
   - api;
   - workers;
   - the reverse proxy route for the API.
3. The 2026 backfill: run the Task 11b CLI (`docker compose run --rm index-writer python -m byotubesvr.catalogue.backfill --run 2026 ...`). It only enqueues `BACKFILL_START`; the backfill runs inside `index-writer`. Progress is in `backfill:progress:2026`.
4. Backups: the `dragonfly-store` snapshot directory and `pg_dump`, daily.
5. Verification, after the stream has run for 10 minutes: `curl https://<api-hostname>/api/v1/service/data?first=5` returns at least 1 row, and the metric `scrape_stream_rejected_total` is visible. After the 2026 backfill it returns 5.

- [ ] **Step 1: Write the compose file, the Dockerfile, the `docker-build.sh` target and the runbook**
- [ ] **Step 2: Build all images locally**

Run: `./docker-build.sh iw` and the existing byotube targets.

Expected: the builds succeed.
- [ ] **Step 3: Run `docker compose -f docs/infrastructure/byotube-compose.yml config`**

Expected: valid.
- [ ] **Step 4: Commit**
- [ ] **Step 5: Ask the user before every remote write**

These steps change the hosts:
- the exposure of the member database;
- copying the secrets;
- `docker compose up`;
- the reverse proxy config;
- the 2026 backfill run.

Execute them one at a time with the user's approval, and record the outputs outside this repo.

---

## Spec coverage check

| Spec section | Tasks |
|---|---|
| Row identity | 1, 3, 8 |
| Index fields, storage engine, category dictionary | 3, 4, 5 |
| Visibility | 3, 9, 12 |
| Catalogue lifecycle (scrape rows, lazy delete, gap fill, backfill) | 7, 11a, 11b, 13 |
| Pod rows and deduplication | 8, 9, 15 |
| Endpoints, shortcuts, reactions | 12, 13, 14 |
| Data model | 5 |
| Pods (discovery, initial sync, listener changes, member database access) | 15, 17 |
| Capacity and phase 0 | 2, 6 |
| What leaves the codebase | 16 |
| Components | 10, 17 |
| Acceptance tests | ingestion 7, 11a; backfill 11b; deletion 7, 8; deduplication 9; pod lifecycle and refresh 8, 15; pagination 12; independence 14; contract 5, 14; identity 1, 8; persistence 2, 10, 14 (`test_store_restart_keeps_everything`); deployment 17 |
