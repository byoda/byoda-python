# Compound primary keys and upsert for pod arrays: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

Revised 2026-12-29 after plan review rounds 1, 2 and 3.

**Goal:** Pods get an `upsert` Data API for arrays of objects. It is keyed on
a compound primary key declared in the service schema, and scoped to the
writer's authenticated origin on arrays that others can write to.

**Architecture:**
- Schema parsing collects every field marked `primary_key` and the
  array-level `x-byoda-origin-key` marker.
- `ArraySqlTable` turns them into a `NOT NULL` unique index.
- The SQL stores get a transaction API.
- `append`, `upsert`, `update` and `delete` on array tables run in one
  transaction each, and return per-row old and new values (`RowChange`).
- `MemberData` uses the row changes for permission checks (`append`
  versus `update`), counters and notifications. The REST responses keep
  returning counts.

**Tech Stack:** Python 3.12, FastAPI with Jinja-generated endpoints,
psycopg 3 against PostgreSQL 17, aiosqlite, Redis, unittest.

**Spec:** `docs/superpowers/specs/2026-12-28-unique-keys-upsert-design.md`

## Global Constraints

- Work on branch `feature/pod-upsert`, created from `main`. Commit the spec
  and this plan as the first commit.
- **Canonical IDs.** Store them as text, through one type-aware function,
  `canonical_target_id`, everywhere an ID is written, matched or selected:
  - member and app IDs: lowercase hyphenated UUIDs;
  - service IDs: decimal strings;
  - the network: its lowercase domain name.
- **Key fields.** `primary_key` fields may be any scalar type except float.
  They are required and `NOT NULL`, and the pod checks them before any SQL
  runs.
- **Key and index names.** The logical key name is the `primary_key` field
  names, sorted alphabetically and joined with `_`. The SQL index is named
  `BYODA_PK_<table>_<key name>`. If that is longer than 63 bytes, the name
  is `<prefix>_<h>`:
  - `h` is the first 12 hex characters of `sha256(<full name>)`;
  - `prefix` is `BYODA_PK_<table>`, cut so the whole name is at most 63
    bytes.

  The hash is never cut. The index columns are the key fields' storage
  names in schema field order, followed by `id_type` and `id` on marked
  arrays.
- **The origin marker rule.** A schema is rejected when an array, at the
  root or in `$defs`, lacks `"x-byoda-origin-key": true` and grants
  `append`, `update` or `delete` to any entity other than `member`.
- **Permissions.** There is no `upsert` permission. An upsert that inserts
  needs `append`; one that updates needs `update`. Otherwise the pod
  returns 403 and writes nothing.
- **Patch semantics.** Only the non-key fields in the request change.
  `null` counts as absent, and key fields never change.
- **Stored origins never change.** On every array, not only marked ones,
  an update or upsert of an existing row keeps its stored `id`, `id_type`
  and `origin_class_name`. The origin is written only when a row is
  inserted. (The spec states this for marked arrays; applying it
  everywhere is a deliberate tightening, so moderation and cache-only rows
  keep their writer.)
- **Errors in generated routes.** Update, delete, upsert and counter routes
  map `ByodaValueError` and `ValueError` from `MemberData` to 400, as
  append and query do today.
- **Reads stay public.** Queries, subscriptions and counters are not
  filtered by origin.
- **Counters are best effort.** Counter keys expire after
  `COUNTER_EXPIRATION = 3600` seconds and are then recounted from the
  database, so any drift caused by a race heals within an hour. A
  subscriber may miss an intermediate value.
- **Schema signatures.** The `signatures` objects of
  `tests/collateral/byotube.json` and `addressbook.json` are empty, and
  test setup accepts unsigned local contracts through
  `LOCAL_SERVICE_CONTRACT`. Signing happens only when a contract is
  published, by the user, and isn't part of this plan. Implementers must
  not touch the `signatures` key.
- **Tests:**
  - Unit tests:
    `UV_PROJECT_ENVIRONMENT=$PWD/.venv uv run --no-sync python -m unittest <file>`.
  - Functional tests run the same way on `tests/func/<file>`. They need
    Docker for PostgreSQL 17 and Redis (`tests/lib/postgres_server.py`,
    `tests/lib/redis_server.py`).
  - Today's baseline is 4 errors in `tests/unit` (apiproxy
    `test_string_filter`, auth_test `test_cert` and `test_jwt`, querycache
    `test_query_cache`).
  - `pubsub_test.py` can hang; run it alone with `timeout 180`.
- **Legacy functional suites.** The older `tests/func/pod_rest_*`,
  `pod_counters_test.py` and `memberdb_test.py` suites need a directory
  server at `dir.test.net` and don't run locally. Where a task says to
  rerun or update one of them, make the code change, but verify the
  behaviour with the `setup_upsert_pod` suites instead, and note in the
  results that the legacy suite wasn't run. (Decision, 2026-12-29.)
- **Functional fixture.** Tasks 3 to 11 run against the fixture contract
  from Task 3, `tests/collateral/upsert-test.json`, never against the
  reaction classes that Task 12 introduces.

## Review Focus

1. **Two writers, the same key fields:** a remote pod's partial-filter
   update or delete on a marked array must never touch another origin's
   row. Tests in Task 6, over REST.
2. **Concurrent first upserts of one key with different values:** exactly
   one row, one creation, one change, one `APPEND` and one `MUTATE`, and the
   right buckets. Tests in Tasks 5, 8 and 9.
3. **A key-only upsert that would insert a row with missing required
   fields:** 400, and nothing is written. Test in Task 7.
4. **A service identity (a numeric ID) as origin and as `target_id`:** it
   survives append, upsert, query and the WebSocket. Tests in Tasks 2, 8
   and 10.
5. **Shipped schemas:** byotube and addressbook load after every task.
   `test_shipped_schemas_load` from Task 1 runs in every later task.

---

### Task 1: Compound primary key and origin marker in the schema

**Files:**
- Modify: `byoda/datatypes.py`: add `MARKER_ORIGIN_KEY: str = 'x-byoda-origin-key'`.
- Modify: `byoda/datamodel/dataclass.py`: `SchemaDataItem` (around line 176),
  the UUID check (around line 465), `SchemaDataObject` (around line 573) and
  `SchemaDataArray.__init__` (around line 699).
- Modify: `tests/collateral/byotube.json`: add `"x-byoda-origin-key": true`
  to the root arrays `network_invites`, `network_links_inbound`,
  `asset_reactions_received` and `messages`.
- Modify: `tests/collateral/addressbook.json`: add the marker to the same
  root arrays, and to the `messages` array in `$defs`, which grants
  `network: append`.
- Modify: `docs/infrastructure/create_a_service.md`, line 123: several
  fields may have `primary_key`, and it defines the upsert key. Also
  document `x-byoda-origin-key` and the rule that requires it.
- Create: `tests/collateral/schema-keys-test.json`. It's a minimal
  synthetic contract: service ID 4294900001, empty signatures, and only
  the classes these tests need, so the tests don't break when Task 12
  changes the reaction classes.
- Test: `tests/unit/schema_primary_key_test.py` (new).

**Interfaces:**
- Produces:
  - `SchemaDataObject.primary_keys: list[str]`: the field names in schema
    order. It replaces the unused `primary_key: str | None`.
  - `SchemaDataObject.primary_key_name: str | None`.
  - `SchemaDataArray.origin_key: bool`.
  - `SchemaDataArray.key_fields: list[str]`.
  - Schema errors raise `ValueError`.

The synthetic contract defines these:
- the item class `vote` with the fields `voter`, `target_id` and
  `relation` (string), plus `score` (number);
- the root arrays `votes` (member-only) and `votes_received`
  (`any_member`: `read`, `append`; marked);
- a `$defs` array `inbox`, with `network: append` and the marker.

- [ ] **Step 1: Write failing tests.** Load the synthetic contract with
  `orjson`, change a deep copy through the helpers `add_pk`,
  `drop_marker`, `set_marker` and `add_field`, and build it with
  `Schema(contract, verify_signatures=False).get_data_classes(with_pubsub=False)`.
  - `test_compound_key`: `primary_key` on `target_id` and `relation`
    gives `primary_keys == ['target_id', 'relation']`,
    `primary_key_name == 'relation_target_id'`, and
    `classes['votes'].key_fields` equal to the same list.
  - `test_key_fields_required`: both names are in `required_fields`.
  - `test_string_primary_key_allowed`, and `test_float_primary_key_rejected`
    for `score`.
  - `test_marker_required_for_external_writers`: dropping it from
    `votes_received` raises `ValueError`.
  - `test_marker_required_in_defs`: dropping it from `inbox` raises.
  - `test_marker_false_rejected_for_external_writers`.
  - `test_marker_optional_for_member_only`: `votes` with the marker gives
    `origin_key is True`, and without it `False`.
  - `test_field_named_like_meta_column_rejected_on_marked_array`: a field
    `id_type` in `vote` raises.
  - `test_shipped_schemas_load`: byotube.json and addressbook.json load.
- [ ] **Step 2:** run the tests and check they fail.
- [ ] **Step 3: Implement.**
  - Drop the UUID-only rule. Reject `DataType.NUMBER` and non-scalars.
  - Add key fields to `required_fields`.
  - In `SchemaDataArray`, read `MARKER_ORIGIN_KEY` and check it against
    `self.access_rights`: for entity types other than
    `RightsEntityType.MEMBER`, look for `DataOperationType.APPEND`,
    `UPDATE` or `DELETE`.
  - Compare the raw schema field names (not their `_`-prefixed storage
    names) with the keys of `META_COLUMNS` in `byoda/datamodel/table.py`,
    and reject a match on a marked array.
  - Add `primary_keys` and `primary_key_name` to `SchemaDataObject.__slots__`
    (around line 513), and `origin_key` and `key_fields` to
    `SchemaDataArray.__slots__` (around line 684).
  - Then add the markers to the shipped schemas, and update the doc.
- [ ] **Step 4:** run the tests and check they pass. Also run
  `tests/unit/byotube_contract_test.py`.
- [ ] **Step 5: Commit** with the message "Add compound primary keys and the origin-key marker".

### Task 2: Canonical identities

**Files:**
- Create: `byoda/datamodel/origin.py`.
- Test: `tests/unit/origin_test.py`.

**Interfaces:**
- Produces:
  - `canonical_id(value: UUID | int | str) -> str`, for UUIDs and numeric
    service IDs.
  - `canonical_target_id(target_type: str, value: str | UUID | int) -> str`:
    for `member` and `app` a UUID, for `service` a decimal string, for
    `network` a lowercase domain. Anything else raises `ValueError`.
  - `@dataclass(frozen=True) class Origin: id_type: IdType; id: str`.
  - `Origin.from_auth(auth: RequestAuth) -> Origin`.
  - `Origin.from_columns(id_type: str, id: str) -> Origin`.
  - `TARGET_TYPE_TO_ID_TYPE: dict[str, IdType]`, mapping `member`,
    `service` and `app` to `IdType.MEMBER`, `IdType.SERVICE` and
    `IdType.APP`. `network` has no `IdType` and isn't in the map: a network
    target is never compared with an origin.
  - `canonicalise_key_values(data_class: SchemaDataArray, data: dict) -> dict`:
    applies `canonical_target_id` to `target_id` when the item class has
    `target_type`, and `canonical_id` to UUID-typed key fields. Every later
    write, conflict lookup and key selector uses it.

- [ ] **Step 1: Write failing tests.**
  - `test_canonical_uuid`: upper-case and `UUID` inputs give lowercase.
  - `test_canonical_service_id`: `16384` and `'16384'` both give
    `'16384'`.
  - `test_target_ids`: one case per target type, and garbage raises
    `ValueError`.
  - `test_from_auth_service`:
    `SimpleNamespace(id=16384, id_type=IdType.SERVICE)` gives
    `Origin(IdType.SERVICE, '16384')`.
  - `test_canonicalise_key_values`: two spellings give equal dicts.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass.
- [ ] **Step 5: Commit** with the message "Add canonical origin and target identities".

### Task 3: Key columns, unique indexes and the functional fixture

**Files:**
- Create: `tests/collateral/upsert-test.json`: a copy of
  `tests/collateral/byotube.json` (service ID 16384) with these test
  arrays added, using the `vote` item class from Task 1 with `target_type`
  added:

  | Array | Key | Marked | Non-member rights |
  |---|---|---|---|
  | `test_votes` | `target_type`, `target_id` | no | none |
  | `test_votes_received` | `target_type`, `target_id` | yes | `any_member` and `service`: `read`, `append`, `update`, `delete`, `subscribe` |
  | `test_append_only` | `target_type`, `target_id` | yes | `any_member`: `read`, `append` |
  | `test_update_only` | `target_type`, `target_id` | yes | `any_member`: `read`, `update` |
  | `test_feed` | `target_type`, `target_id` | yes | `any_member`: `read`, `append`, `update`; cache-only (`"x-byoda-properties": ["cache_only:1w"]` on the array, as the existing cache-only arrays in byotube.json declare it) |

  In all five arrays, `relation` (`like` or `dislike`) is **required**, and
  `relation` and `target_id` are counter fields (`x-byoda-properties`
  includes `counter`); `relation` isn't a key field. "Required" means
  present and not `None`.

- Create: `tests/lib/fixtures.py`:
  - `setup_upsert_pod(test_dir, store_type, pubsub: bool) -> tuple[Account, FastAPI]`,
    wrapping `setup_network`, `setup_account(local_service_contract=...)`
    and `setup_api` as `tests/func/pod_rest_data_apis_arrays_test.py`
    does;
  - constants `REMOTE_MEMBER_ID: UUID` (a fixed UUID that isn't the pod's
    member) and `SERVICE_ID = 16384`: the external writers;
  - `as_caller(app, id_type: IdType, id: UUID | int)`: a context manager
    that sets `app.dependency_overrides[PodApiRequestAuth]` (and the
    WebSocket auth dependency, `AuthWsDep`'s callable) to a factory
    returning a real `PodApiRequestAuth` instance whose identity fields
    (`id`, `id_type`, `member_id` or `service_id`, `is_authenticated`) are
    set directly, without TLS or JWT. `review_data_request` and the
    access-right checks stay real. The override is removed on exit.
    Remote pods have no certificates in the test network, so this is how
    every functional test acts as a remote member or a service. Rows are
    seeded inside `as_caller` for their writer, so their origin matches
    later writes by the same caller.
- Modify: `byoda/datamodel/sqltable.py`:
  - `ArraySqlTable` setup creates key columns and, on marked arrays, `id`
    and `id_type` as `NOT NULL`;
  - it creates the unique index;
  - `reconcile_meta_columns` (around line 254) executes the meta-column
    `CREATE INDEX` it builds today but never runs;
  - `ArraySqlTable` applies `canonicalise_key_values` before it builds its
    insert values. The base `SqlTable.sql_insert_values_clause` stays
    unchanged, because `ObjectSqlTable.mutate` uses it with object classes.
- Modify: `byoda/datamodel/memberdata.py`: in `append_data` (around line
  1027), check key fields before any SQL and reject a missing or null key
  field with `ByodaValueError`. On a marked array, a write without an
  origin is rejected, keyless arrays included.
- Test: `tests/func/sql_keys_test.py`, parameterised over
  `DataStoreType.POSTGRES` and `DataStoreType.SQLITE`.

**Interfaces:**
- Consumes: `key_fields` and `origin_key` (Task 1), and
  `canonicalise_key_values` and `canonical_id` (Task 2).
- Produces:
  - `ArraySqlTable.key_columns: list[str]`.
  - `ArraySqlTable.key_index_name: str | None`.
  - The fixture contract and helpers that Tasks 4 to 11 use.

- [ ] **Step 1: Write failing tests.**
  - `test_unique_index_created`: the index is in `pg_indexes` (or
    `sqlite_master`) with the expected columns.
  - `test_long_index_name_shortened`: a long table and key name give a
    name of at most 63 bytes that ends in `_` plus the 12-character hash
    of the full name. A short name is unchanged.
  - `test_duplicate_key_rejected`: a second `append` with the same key
    raises.
  - `test_same_key_two_origins`: on `test_votes_received`, both rows are
    stored.
  - `test_missing_key_rejected_before_sql` and
    `test_null_key_rejected_before_sql`: `ByodaValueError` is raised, and
    the store's `execute` is not called (patched).
  - `test_missing_origin_rejected_on_marked_keyless_array`.
  - `test_target_id_spellings_collide`.
  - `test_meta_indexes_exist`.
  - `test_as_caller_service_identity`: inside
    `as_caller(app, IdType.SERVICE, SERVICE_ID)`, an append to
    `test_votes_received` succeeds and the stored row has `id_type`
    `service-` and `id` `'16384'`; an append to `test_votes` (member-only)
    is refused.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass.
- [ ] **Step 5: Commit** with the message "Create key columns, unique indexes and the upsert test fixture".

### Task 4: Store transactions and a typed duplicate-key error

**Files:**
- Modify: `byoda/exceptions.py`: add `class ByodaDuplicateKeyError(ByodaValueError)`.
- Modify: `byoda/storage/sqlstorage.py`: declare the abstract
  `transaction(member_id)`.
- Modify: `byoda/storage/postgres.py`:
  - `execute` (around line 310) maps `UniqueViolation` to
    `ByodaDuplicateKeyError`;
  - add `transaction`.
- Modify: `byoda/storage/sqlite.py`:
  - `execute` (around line 118) doesn't retry `aiosqlite.IntegrityError`,
    and maps UNIQUE violations to `ByodaDuplicateKeyError`;
  - add `transaction`.
- Test: `tests/func/sql_transaction_test.py`.

**Interfaces:**
- Produces:
  - `Sql.transaction(member_id: UUID) -> AsyncContextManager[SqlTransaction]`,
    on PostgreSQL one pooled connection plus `conn.transaction()`, on
    SQLite one connection with `BEGIN IMMEDIATE`. An exception rolls back.
  - `SqlTransaction.execute(command, data=None, fetchall: bool | None = None)`
    behaves the same on both engines:
    - `None` returns the row count;
    - `False` returns one row as a `dict`, or `None`;
    - `True` returns a `list[dict]`.
  - Rows are plain dicts keyed by column name. On SQLite, `rowid` must be
    selected or returned explicitly; it isn't part of `*`.

- [ ] **Step 1: Write failing tests** for both stores:
  - `test_commit`;
  - `test_rollback_on_exception`;
  - `test_result_modes`: each of the three modes returns the type above;
  - `test_rowid_returned`: `INSERT ... RETURNING rowid, *` gives an `int`
    rowid on both engines;
  - `test_duplicate_raises_typed_error`;
  - `test_sqlite_integrity_not_retried`: one attempt, checked with a
    patched connection.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass.
- [ ] **Step 5: Commit** with the message "Add store transactions and ByodaDuplicateKeyError".

### Task 5: Row-returning append and upsert in the table

**Files:**
- Modify: `byoda/datamodel/table.py`: `RowChange`, the exceptions, and
  `row_to_change_side`.
- Modify: `byoda/datamodel/sqltable.py`:
  - `ArraySqlTable.append` (around line 1004) runs in a transaction with
    `RETURNING rowid, *` and returns a `RowChange`;
  - add `ArraySqlTable.upsert`.
- Modify: `byoda/storage/sqlstorage.py`, `byoda/datastore/data_store.py`
  and `byoda/datastore/cache_store.py`:
  - `append_row` and `upsert` return `RowChange`;
  - the existing `append` keeps returning `int`, as `len([change])`, for
    current callers.
- Test: `tests/func/sql_upsert_test.py`.

**Interfaces:**
- Consumes: Tasks 2, 3 and 4.
- Produces:
  - `RowChange`:

```python
@dataclass
class RowChange:
    rowid: int
    old: dict | None        # schema field names -> values, or None
    new: dict | None
    old_meta: RowMeta | None
    new_meta: RowMeta | None
    @property
    def created(self) -> bool: return self.old is None and self.new is not None
```

  - `@dataclass class RowMeta: origin: Origin | None; cursor: str; origin_class_name: str | None`.
  - `row_to_change_side(table: ArraySqlTable, row: dict) -> tuple[dict, RowMeta]`:
    splits the meta columns from the data columns and turns storage names
    into field names with `SqlTable.get_field_name`.
  - `class UpsertDenied(ByodaException)` with `.action: DataOperationType`.
  - `class UpsertIncomplete(ByodaValueError)`.
  - `ArraySqlTable.upsert(data: dict, origin: Origin, origin_class_name: str | None, allow_insert: bool, allow_update: bool, required_fields: set[str]) -> RowChange`.

  The upsert computes each row's cursor itself, from the merged complete
  row, with `Table.get_cursor_hash` (whose new form is in Task 10). Until
  then it uses the current function on the merged row.

  The algorithm, in one transaction (`canonicalise_key_values` first, and
  the key fields are checked as in Task 3):
  1. If `allow_insert`, and every name in `required_fields` is present,
     run `INSERT ... ON CONFLICT (<key_columns>) DO NOTHING RETURNING rowid, *`.
     A returned row means it was created: return
     `RowChange(rowid, None, new, None, new_meta)`.
  2. `SELECT rowid, * FROM ... WHERE <full key incl. origin> FOR UPDATE`.
     PostgreSQL only uses `FOR UPDATE`; on SQLite, `BEGIN IMMEDIATE`
     already holds the lock.
  3. If no row is found:
     - if step 1 was skipped, raise `UpsertDenied(APPEND)` when
       `not allow_insert`, or `UpsertIncomplete` otherwise;
     - otherwise retry from step 1, at most 3 times, then raise
       `ByodaRuntimeError`, without publishing anything.
  4. If a row is found and `not allow_update`, raise `UpsertDenied(UPDATE)`.
  5. Merge the supplied non-key, non-None fields into the old row and
     compute the cursor. Then run
     `UPDATE ... SET <those columns>, cursor[, expires] WHERE rowid = :rowid RETURNING rowid, *`,
     and return `RowChange(rowid, old, new, old_meta, new_meta)`.

  The origin columns are written from `origin` only when step 1 inserts. An
  update never writes `id`, `id_type` or `origin_class_name`.

- [ ] **Step 1: Write failing tests** for both stores, on `test_votes`
  and `test_votes_received`:
  - `test_append_returns_row_change`: `created` is true and `new_meta` has
    the origin;
  - `test_insert_then_patch`: `created` is false, `old.relation == 'like'`
    and `new.relation == 'dislike'`;
  - `test_null_is_absent`;
  - `test_key_never_changes`;
  - `test_denied_insert` and `test_denied_update`: the table is unchanged
    afterwards;
  - `test_incomplete_insert_writes_nothing`;
  - `test_cursor_from_merged_row`: the cursor equals
    `get_cursor_hash(merged row)`;
  - `test_concurrent_first_upserts`:
    `asyncio.gather(upsert(relation='like'), upsert(relation='dislike'))`
    leaves one row, and exactly one result has `created` true, while the
    other has `old.relation` equal to the first one's value;
  - `test_cache_only_expiry_reset`.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass. Rerun
  `tests/func/pod_rest_data_apis_arrays_test.py`.
- [ ] **Step 5: Commit** with the message "Return row changes from append and add transactional upsert".

### Task 6: Updates and deletes with captured rows, origin isolation and key selectors, end to end

**Files:**
- Create: `byoda/datamodel/selector.py`: the `Selector` dataclass (see
  Interfaces).
- Modify: `byoda/datamodel/sqltable.py`: `update` and `delete` (around
  lines 1058 and 1111) take `selector: Selector | DataFilterSet` plus
  `origin_scope: Origin | None` and return `list[RowChange]`. A bare
  `DataFilterSet` is wrapped with `Selector.from_filter`, so existing
  callers keep working. `ArraySqlTable` builds the WHERE clause itself
  from the selector, the origin scope and the store's named placeholders.
- Migrate the direct callers that pass filters positionally:
  `byoda/data_import/youtube_channel.py` (around line 355) and
  `tests/unit/nested_filters_test.py` (around line 337).
- Modify: `byoda/storage/sqlstorage.py` (around lines 297 and 359),
  `byoda/datastore/data_store.py` and `byoda/datastore/cache_store.py`:
  - pass the new arguments by keyword. Today `Sql.delete` passes the
    placeholder callable positionally;
  - return `list[RowChange]`.
- Modify: `byoda/datamodel/memberdata.py`:
  - `update`, `update_data`, `delete` and `delete_data` (around lines 1130,
    1206, 1293 and 1352) accept `key` or `filter`;
  - `require_single()` (around lines 1228 and 1369) applies only to
    `filter`. The table-level calls in `ArraySqlTable.update` and `delete`
    (`sqltable.py`, around lines 1077 and 1119) get the same condition, so
    a multi-component key selector is accepted;
  - compute `origin_scope`;
  - return `len(changes)` to the REST layer.
- Modify: `byoda/models/data_api_models.py` (around line 329):
  - `UpdateModel` and `DeleteModel` gain
    `key: dict[str, AnyScalarType] | None`, and exactly one of `filter` and
    `key` must be set;
  - `UpdateModel` stays generic (`UpdateModel[TypeX]`).
- Modify: `podserver/templates/pydantic-model-object.py.jinja`: generate
  `<class>_update_input`, with every field optional, no key fields, and
  `model_config = ConfigDict(extra='forbid')`, so a request that tries to
  change a key field gets 422.
- Modify the tests that send key fields in update data today:
  `tests/func/pod_rest_datacache_api_test.py` (around lines 232–258) and
  `tests/func/pod_rest_data_api_websocket_test.py` (around lines
  275–288). Send only non-key fields.
- Modify: `byoda/datastore/cache_store.py` (around lines 410–421): its
  update path calls the new table `update` with a `Selector`; the update
  SQL sets `expires` for cache-only rows in the same statement.
- Modify: `podserver/templates/pydantic-model-rest-apis.py.jinja`:
  - import `<class>_update_input` next to `object_class` (around lines
    57–65);
  - annotate the update route as `UpdateModel[<class>_update_input]`
    (around line 250);
  - pass `key` through to `MemberData` (around lines 274 and 310);
  - wrap the `MemberData.update` and `MemberData.delete` calls so that
    `ByodaValueError` and `ValueError` return 400.
- Modify: `byoda/datamodel/dataaccessright.py`:
  `ServiceDataAccessRight.authorize` (around line 396) also requires
  `auth.id_type == IdType.SERVICE`.
- Modify: `tests/func/pod_rest_data_apis_arrays_test.py`:
  `test_pod_rest_data_api_update_jwt` (around line 185) patches
  `asset_type` instead of replacing `asset_id`. Add
  `test_update_rejects_key_change`.
- Test: `tests/func/pod_rest_isolation_test.py` (REST, through the
  fixture) and `tests/unit/key_selector_test.py`.

**Interfaces:**
- Produces:
  - In `byoda/datamodel/selector.py`:

    ```python
    class SelectorKind(StrEnum): FILTER = 'filter'; KEY = 'key'

    @dataclass(frozen=True)
    class Selector:
        kind: SelectorKind
        filter: DataFilterSet | None = None
        key: dict[str, AnyScalarType] | None = None   # canonical field values
        key_origin: Origin | None = None              # member selectors on marked arrays

        @classmethod
        def from_filter(cls, filter: DataFilterSet) -> 'Selector': ...
        @classmethod
        def from_key(cls, data_class: SchemaDataArray, key: dict,
                     caller_is_member: bool) -> 'Selector': ...
    ```

    `from_key` raises `ValueError` when the array has no key fields, or on
    a missing, extra or null component. It canonicalises the values with
    `canonicalise_key_values`. On a marked array, a member's key must
    contain `id_type` and `id` (moved into `key_origin`), and an external
    caller's key must not.
  - `origin_scope` is passed separately from the selector:
    `Origin.from_auth(auth)` for any caller other than the pod's member on
    a marked array, and `None` otherwise.
  - Each operation is one transaction:
    1. `SELECT rowid, * ... WHERE <selector> [AND id_type = :t AND id = :i] FOR UPDATE`;
    2. delete: one `DELETE ... WHERE rowid IN (<captured>) RETURNING rowid, *`;
    3. update: for each captured row, merge the patch into that row,
       compute its cursor, and run
       `UPDATE ... SET <patched columns>, cursor = :cursor WHERE rowid = :rowid RETURNING rowid, *`.
       That's one statement per row, inside the same transaction.

    `update` never writes `id`, `id_type`, `origin_class_name` or key
    fields.

- [ ] **Step 1: Write failing tests.**
  - REST: `test_partial_filter_cannot_reach_other_origin`: a remote
    member and a service each write one row to `test_votes_received`; the
    remote member's update by `relation` changes only its own row.
  - REST: `test_delete_scoped`.
  - REST: `test_key_only_delete_by_remote`.
  - REST: `test_update_keeps_origin`.
  - REST: `test_member_moderates_one_of_two` (the key plus the origin).
  - REST: `test_member_key_without_origin_rejected`.
  - REST: `test_external_key_with_origin_rejected`.
  - REST: `test_withdraw_own_vote_not_other`.
  - Func (PostgreSQL): `test_capture_excludes_late_match`. Transaction A
    captures, then signals an `asyncio.Event`; transaction B then inserts a
    matching row and commits; A then updates. B's row is unchanged.
  - Unit: `test_service_right_requires_service_id_type`.
  - Unit: `test_key_selector_validation`, including a key selector on a
    keyless array (`network_invites`) raising `ValueError`.
  - Unit: `test_bare_filter_set_still_accepted`.
  - REST: `test_update_with_key_field_422`.
  - REST: `test_invalid_key_selector_400`: a missing component gives 400,
    not 500.
  - REST: `test_multi_row_update_cursors_differ`: two captured rows with
    different content get different cursors.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass. Rerun
  `tests/func/pod_rest_data_apis_arrays_test.py`.
- [ ] **Step 5: Commit** with the message "Scope updates and deletes by origin and add key selectors".

### Task 7: The upsert Data API, including proxying

**Files:**
- Modify: `byoda/datatypes.py`: add `DataRequestType.UPSERT = 'upsert'`.
- Modify: `byoda/util/api_client/data_api_client.py` (around line 40): add
  `UPSERT` to `SUPPORTED_REQUEST_TYPES`.
- Modify: `byoda/models/data_api_models.py`:
  - `UpsertModel[TypeX]`: `data: TypeX`, `query_id`, `depth` and
    `remote_member_id`;
  - `UpsertResponse`: `count: int` and `created: bool`.
- Modify: `podserver/templates/pydantic-model-object.py.jinja`: generate
  `<class>_upsert_input`, with every field optional except the key fields.
  The REST template imports it and annotates the route as
  `UpsertModel[<class>_upsert_input]`.
- Modify: `podserver/templates/pydantic-model-rest-apis.py.jinja`:
  - an `/upsert` route for every array class. When `data_class.key_fields`
    is empty, it returns 400 with "upsert requires a primary key";
  - the append route maps `ByodaDuplicateKeyError` to 409;
  - denials on append, update, delete and upsert return 403 instead of
    400;
  - the upsert route evaluates `APPEND` and `UPDATE` separately, through
    the authorization methods in
    `podserver/dependencies/pod_api_request_auth.py` (around lines 164
    and 342), and returns 403 only when neither is allowed.
- Modify: `byoda/datamodel/memberdata.py`:
  - add `MemberData.upsert` and `upsert_data`;
  - map `UpsertDenied` to 403, `UpsertIncomplete` to 400 and
    `ByodaDuplicateKeyError` to 409;
  - `MemberData.upsert` handles only local upserts. It returns
    `UpsertResponse`.
- Modify: `byoda/datamodel/data_proxy.py` (around lines 246 and 277):
  - add `proxy_write(action: DataRequestType, ...) -> tuple[int, dict | int]`;
  - keep `proxy_append_request` with its current signature and behaviour,
    as a thin wrapper around `proxy_write(DataRequestType.APPEND, ...)`,
    until Task 11 removes it; the append path doesn't change in this task;
  - call `ApiClient.call` with error raising off (see
    `byoda/util/api_client/api_client.py`, around lines 294 and 463), so
    it can return the destination's status and its parsed body;
  - **The proxy branch lives in the generated route, not in `MemberData`.**
    The upsert route proxies only when `remote_member_id` is set and isn't
    this pod's member ID. It then calls
    `DataProxy.proxy_write(DataRequestType.UPSERT, ...)` and returns
    `JSONResponse(status_code=status, content=body)` unchanged, not wrapped
    in `HTTPException(detail=...)`. Otherwise it calls `MemberData.upsert`.
    Upsert doesn't fan out over the network, so `depth` doesn't trigger
    proxying.
- Modify: `tests/lib/util.py`: add
  `call_data_api_raw(...) -> HttpResponse`, which returns the status and
  body without raising, for the 400, 403 and 409 assertions.
- Test: `tests/func/pod_rest_data_apis_upsert_test.py`, and
  `tests/unit/data_proxy_v3_test.py` (extend).

**Interfaces:**
- Consumes: Tasks 5 and 6.
- Produces:
  - `POST .../<class>/upsert` returns `UpsertResponse`.
  - `MemberData.upsert_data(server, member, data_class, data, origin: Origin, allow_insert: bool, allow_update: bool, log_data) -> RowChange`.
  - `DataProxy.proxy_write`.

- [ ] **Step 1: Write failing tests.**
  - REST: `test_upsert_creates_then_patches`: the responses are
    `created` true, then false, and a query shows the patched field.
  - REST: `test_append_duplicate_409`.
  - REST: `test_upsert_on_keyless_array_400`, using `network_invites`.
  - REST: `test_key_only_upsert_missing_required_400`: a query afterwards
    finds no row.
  - REST: `test_append_only_caller`, on `test_append_only` inside
    `as_caller` for `REMOTE_MEMBER_ID`: a new key gives 200, and the
    existing key gives 403 with the row unchanged.
  - REST: `test_update_only_caller`, on `test_update_only` inside
    `as_caller` for `REMOTE_MEMBER_ID`. A new key gives 403 with no row
    created. For an existing key, the
    row is first seeded under the remote member's origin, by a direct
    `ArraySqlTable.upsert` call in the test with that `Origin` and
    `allow_insert=True`; the caller's upsert then gives 200.
  - REST: `test_service_upsert_round_trip`: inside
    `as_caller(app, IdType.SERVICE, SERVICE_ID)`, a service upserts into
    `test_votes_received`. The test reads the stored row through
    `ArraySqlTable` and asserts `id_type == 'service-'` and
    `id == '16384'`. (The query response gets typed origins only in Task
    10, which asserts them on the wire.)
  - REST: `test_remote_reads_all_rows`.
  - Unit: `test_proxied_upsert_409_passed_through` and
    `test_proxied_upsert_returns_created_flag`, with a mocked transport
    returning 409 and 200, checking the outgoing route's `JSONResponse`.
  - Unit: `test_proxied_upsert_envelope`: the request the mocked transport
    receives has the destination pod's URL, `/upsert` path, the
    `UpsertModel` body with `remote_member_id` cleared, and this pod's
    credentials.
  - Unit: `test_upsert_to_self_not_proxied`: `remote_member_id` equal to
    this pod's member ID is handled locally.
  - Unit: `test_proxy_append_request_unchanged`: the existing append
    proxy tests in `tests/unit/data_proxy_v3_test.py` still pass.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass.
- [ ] **Step 5: Commit** with the message "Add the upsert Data API with proxy pass-through".

### Task 8: Notifications from row changes, with typed origins in PubSub

**Files:**
- Modify: `byoda/datamodel/pubsub_message.py`:
  - `PubSubDataMutateMessage.create` (around line 351) stores the payload
    under `node`;
  - every data message carries `origin: Origin`, `key: dict | None` and
    `old_counters: dict | None`;
  - the delete message carries the deleted row;
  - parsing (around line 169) reads `origin_id` as a string through
    `Origin.from_columns`, not `UUID()`.
- Modify: `byoda/datamodel/memberdata.py`:
  - `append_data`, `upsert_data`, `update_data` and `delete_data` publish
    one message per `RowChange`, after the transaction returns and after
    counters are updated (Task 9 inserts its step before publishing);
  - `MemberData.updates` (around line 733) sends `action`;
  - a moderation change publishes the row's stored origin.
- Modify: `byoda/models/data_api_models.py`: `UpdatesResponseModel`
  (around line 421) gets `origin_id: str`, `action`, `key` and
  `old_counters`.
- Test: `tests/unit/pubsub_message_test.py` (new), and an extension to
  `tests/func/pod_rest_data_api_websocket_test.py`, using
  `setup_upsert_pod(pubsub=True)` on both stores.

**Interfaces:**
- Consumes: `RowChange` and `RowMeta` (Task 5), and `list[RowChange]`
  (Task 6).
- Produces:
  - `PubSubDataMessage.from_change(change: RowChange, data_class: SchemaDataArray) -> PubSubDataMessage`.
    It takes the origin, the cursor and `origin_class_name` from
    `change.new_meta`, or from `old_meta` for a delete. It takes the key
    from `data_class.key_fields`, and `old_counters` from **every** counter
    field of `change.old` (for the fixture, `target_id` and `relation`).
  - The outgoing WebSocket JSON has the keys `action`, `node`, `cursor`,
    `origin_id`, `origin_id_type`, `origin_class_name`, `key`,
    `old_counters`, `query_id` and `hops`.

- [ ] **Step 1: Write failing tests.**
  - Unit: `test_mutate_node_round_trip`.
  - Unit: `test_from_change_actions`, covering append, mutate and delete.
  - Unit: `test_service_origin_parses`.
  - Unit: `test_old_counters_carried`.
  - Func: `test_vote_change_event`: the subscriber gets
    `action == 'mutate'` with
    `old_counters == {'target_id': <target>, 'relation': 'like'}`.
  - Update the assertions in `tests/func/pod_rest_data_api_websocket_test.py`
    (around lines 126–139) for the new message keys.
  - Func: `test_concurrent_first_upserts_events`: exactly one `append`
    and one `mutate` message.
  - Func: `test_rollback_is_silent`: a denied upsert produces no message
    within 2 seconds.
  - Func: `test_moderation_update_per_row`: two rows give two messages,
    each with its stored origin.
  - Func: `test_service_origin_in_ws_event`.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass. Run `pubsub_test.py` with `timeout 180`.
- [ ] **Step 5: Commit** with the message "Publish per-row notifications with action, origin and old counter values".

### Task 9: Counters from row differences

**Files:**
- Modify: `byoda/datamodel/memberdata.py`:
  - new `_apply_counter_changes(changes: list[RowChange], data_class, counter_cache, table) -> set[str]`,
    which returns the keys it changed;
  - it replaces the counter code in `append_data`, `update_data` and
    `delete_data`, and the bucket-less cold-cache call around line 1109;
  - it runs before publishing.
- Modify: `MemberData.counter` (around lines 839–865):
  - match a message against the subscription's filter using both `node`
    and `old_counters`, so the bucket a row left is notified too;
  - reread through `CounterCache.get(..., table=table)`, so a cold bucket
    is recounted;
  - move the baseline forward after each delivery.
- Modify: `byoda/datacache/kv_cache.py`: declare the abstract async
  methods `incr_existing(key, delta) -> int | None` and
  `set_if_missing(key, value, expiration) -> bool`.
- Modify: `byoda/datacache/kv_sqlite.py`. The table is `STRICT`, with
  `data TEXT` holding JSON and `expires INTEGER` holding epoch seconds.
  - `incr_existing` is one statement:

    ```sql
    UPDATE <table>
    SET data = CAST(MAX(0, CAST(data AS INTEGER) + :delta) AS TEXT)
    WHERE key = :key AND expires > :now
    RETURNING CAST(data AS INTEGER)
    ```

    `:now` is `int(time.time())`. It returns the `int`, or `None` when no
    row matched.
  - `set_if_missing` is
    `INSERT INTO <table>(key, data, expires) VALUES (:key, :data, :expires) ON CONFLICT(key) DO NOTHING`,
    with `data = str(value)`, after deleting an expired row for that key in
    the same connection.
  - `get` adds `AND expires > :now` to its query, so an expired key reads
    as missing even before it is purged.
- Modify: `byoda/datacache/kv_redis.py`: both new methods apply
  `self.get_annotated_key(key)` first.
  - `incr_existing` is a Lua script that runs `INCRBY` only if `EXISTS`.
  - `set_if_missing` is `SET NX EX`.
  - Today `incr` (around line 339) creates missing keys; it stays for its
    current callers.
- Modify: `byoda/datacache/counter_cache.py`:
  - add `COUNTER_EXPIRATION = 3600`;
  - `update(key, delta)` calls `incr_existing` and never creates a key;
  - `get(..., table)` counts from the table and calls `set_if_missing`
    with `COUNTER_EXPIRATION` when the key is missing.
- Modify: `byoda/datamodel/filter_expression.py`: `validate_counter_filter`
  (around line 103) accepts an AND of equalities. Add
  `flatten_counter_filter(raw) -> dict[str, AnyScalarType]` to turn an
  `$and` group of `eq` comparisons into the field-to-value dict that
  `CounterCache` uses.
- Modify: `byoda/models/data_api_models.py`: `CounterFilterInput` becomes
  `Annotated[DataFilterType, BeforeValidator(validate_counter_filter)]`,
  so both the flat form and an `$and` group validate.
- Modify: `byoda/datamodel/memberdata.py`: `MemberData.counter` (around
  lines 794–802) turns the request's filter into a dict with
  `flatten_counter_filter` instead of reading it as flat.
- Modify: `podserver/templates/pydantic-model-rest-apis.py.jinja`: in the
  counter route (around lines 326–367) the request arrives only after
  `websocket.accept()`, so the route accepts, receives the request,
  validates it, and checks that every field in the flattened filter has
  `is_counter`. If validation fails, it calls `websocket.close(code=1008)`
  before sending any count.
- Modify: `byoda/datamodel/memberdata.py`:
  `_get_counter_key_permutations` (around lines 1500–1528) builds each key
  with the fields sorted alphabetically, matching
  `CounterCache.get_key_name` (`counter_cache.py`, around line 87).
- Modify: `byoda/datamodel/sqltable.py`: `ArraySqlTable.count` (around
  line 840) joins its conditions with `AND` and uses
  `self.sql_store.get_named_placeholder`.
- Test: extend `tests/unit/kv_sqlite_test.py`, `tests/unit/memberdata_test.py`
  and `tests/func/kvcache_test.py` (Redis), and add
  `tests/func/pod_counters_upsert_test.py` with
  `setup_upsert_pod(pubsub=True)`.

**Interfaces:**
- Consumes: `RowChange` (Task 5) and the message fields from Task 8.
- Produces:
  - Counter keys for a change are the permutation keys of `change.old`,
    each `-1`, and of `change.new`, each `+1`, combined so that equal keys
    cancel out.
  - A missing key is never created by a delta.
  - Drift from the two remaining races (a write that commits between the
    count and its installation, or before the count and then applies its
    delta) is healed when the key expires. Tests force the expiry.

- [ ] **Step 1: Write failing tests.**
  - Unit: `test_counter_keys_diff_like_to_dislike`: `-1` for
    `test_votes_relation=like`, `+1` for `..._relation=dislike`, and no
    entry for the total.
  - Unit: `test_incr_existing_atomic`: 50 concurrent `+1` calls end at 50,
    on SQLite and on Redis.
  - Unit: `test_incr_existing_missing_returns_none`.
  - Unit: `test_set_if_missing`.
  - Func: `test_vote_change_moves_bucket`, `test_delete_lowers_bucket` and
    `test_cold_cache_loads_bucket_not_total`.
  - Func: `test_listen_both_buckets`: subscriptions on `relation=like` and
    `relation=dislike` both get a delivery when a like becomes a dislike.
  - Func: `test_two_field_counter_filter`: `target_id=X AND relation=like`
    counts one target, on both stores.
  - Func: `test_non_counter_field_filter_rejected`: a counter WebSocket
    whose request filters on a field without `counter` is closed with code
    1008 (`WebSocketDisconnect.code == 1008` on the test client's next
    receive), and no count is sent.
  - Unit: `test_kv_sqlite_get_respects_expiry`: with `time.time` patched
    past the key's expiry, `get` returns `None` without the key having
    been purged.
  - Update `tests/func/pod_counters_test.py` (around lines 133–189) for
    the cold-cache policy: a delta never creates a key, so the test reads
    through `CounterCache.get(..., table=...)` before expecting a value.
  - Unit: `test_counter_keys_sorted`: `_get_counter_key_permutations` and
    `CounterCache.get_key_name` give the same key for
    `{'target_id': X, 'relation': 'like'}`.
  - Func: `test_concurrent_first_upserts_counts`: the total is 1 and
    exactly one bucket is 1.
  - Func: `test_remote_counts_unscoped`: a remote subscriber counts rows
    from all origins.
  - Unit: `test_drift_heals_after_expiry`, deterministic. Simulate both
    interleavings by calling `count`, `incr_existing` and `set_if_missing`
    in each bad order, check the count is off, patch `time.time` past the
    key's expiry (don't delete the key), `get` again, and check the count
    is right.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass.
- [ ] **Step 5: Commit** with the message "Derive counter changes from row differences".

### Task 10: Typed origins in query results, and row-ID pagination

**Files:**
- Modify: `byoda/datatypes.py`: add
  `class PagingMode(StrEnum): CURSOR = 'cursor'; ROWID = 'rowid'`.
- Modify: `byoda/models/data_api_models.py`:
  - `QueryModel` gets `after_rowid: int | None = None`. `after` keeps its
    meaning (a content cursor), so existing clients keep working;
  - `EdgeResponse` (around line 285): add `rowid: int | None`,
    `origin_id: str`, `origin_id_type: IdType` and `host_member_id: UUID`,
    replacing `origin: UUID`. `host_member_id` is the pod that served the
    row; the origin is the writer;
  - `PageInfoResponse` keeps `end_cursor` and gets `end_rowid: int | None`,
    set only for single-pod queries;
  - the cursor fields (around lines 109, 178 and 273): drop the
    eight-character limit.
- Modify the query chain to carry `paging: PagingMode` and
  `after_rowid: int | None`: `MemberData.get` → `DataStore.query` and
  `CacheStore.query` → `Sql.query` (`byoda/storage/sqlstorage.py`) →
  `ArraySqlTable.query`. Defaults are `PagingMode.CURSOR` and `None`, so
  other callers are unchanged.
- Modify: `byoda/datamodel/sqltable.py`:
  - `ArraySqlTable.query` and `_add_cursor_to_query` (around line 956)
    page with `rowid > :after_rowid ORDER BY rowid` when
    `paging == PagingMode.ROWID`, and as today otherwise;
  - every query selects `rowid`, and a field projection (around line 888)
    always also selects `id`, `id_type` and `cursor`.
- Modify: `byoda/datamodel/memberdata.py`: in `get` (around lines 548–613):
  - compute `paging` **before** `depth` is changed (around line 493, where
    an expired recursive signature forces it to 0). It is `ROWID` only when
    the request's `depth == 0` and `origin_member_id` is unset or equal to
    this pod's member ID; otherwise it is `CURSOR`;
  - `after_rowid` on a recursive query (`depth > 0`, or a foreign
    `origin_member_id`) raises `ByodaValueError`, which the route maps
    to 400;
  - keep `rowid`, `origin_id`, `origin_id_type`, `host_member_id` and the
    cursor for local, projected and recursive results.
- Modify: `podserver/templates/pydantic-model-rest-apis.py.jinja` (around
  line 140): after the page is trimmed to `first`, set
  `page_info.end_rowid` from the last returned edge's `rowid` when the
  query was single-pod.
- Modify: `byoda/datamodel/table.py`: build `get_cursor_hash` (around line
  138) from the complete row with framed values (length-prefixed fields)
  and the origin.
- Modify the consumers of `EdgeResponse.origin`. Find them with
  `grep -rnE "\.origin\b|\['origin'\]|origin=" byoda podserver byotubesvr tests`,
  which includes `byotubesvr/routers/data.py` (around lines 115, 189 and
  261).
- Test: extend `tests/func/pod_rest_data_apis_arrays_test.py`
  and `tests/func/pod_rest_data_recursive_apis_test.py`.

**Interfaces:**
- Produces:
  - `PagingMode`, `QueryModel.after_rowid`, `EdgeResponse.rowid`,
    `PageInfoResponse.end_rowid`;
  - edges carry `origin_id`, `origin_id_type` and `host_member_id`;
  - a client pages a single pod by passing `page_info.end_rowid` back as
    `after_rowid`; `after` and `end_cursor` work as before.

- [ ] **Step 1: Write failing tests.**
  - `test_pagination_identical_payloads_two_origins`.
  - `test_pagination_identical_invites_same_origin` across a page
    boundary, also after a multi-row update.
  - `test_service_origin_round_trip`: append and upsert through a service,
    then a query shows `origin_id == '16384'`.
  - `test_projection_keeps_origin`.
  - `test_cursor_after_partial_update`: the cursor changes, and equals the
    hash of the merged row.
  - Recursive: `test_recursive_edges_keep_origin_and_host`,
    `test_recursive_pagination_unchanged`, and
    `test_forwarded_subrequest_not_rowid_paged`: a query with depth 0 and a
    foreign `origin_member_id` uses cursor pagination.
  - `test_after_rowid_on_recursive_query_400`.
  - `test_expired_signature_keeps_cursor_paging`: a recursive query whose
    signature has expired (so `depth` is forced to 0) still pages by
    cursor.
  - `test_end_rowid_after_trim`: with `first=2` and 3 rows, `end_rowid`
    is the second row's `rowid`.
  - `test_after_cursor_still_works`: an existing client paging with
    `after`/`end_cursor` gets the same pages as before.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass. Rerun `tests/func/pod_rest_data_*`, and the
  byotubesvr unit tests that build `EdgeResponse`.
- [ ] **Step 5: Commit** with the message "Send typed origins and the host, and page by row ID on a single pod".

### Task 11: Proxied append passes back the destination's result

Update and delete don't proxy to remote pods today, and this plan doesn't
add that.

**Files:**
- Modify: `podserver/templates/pydantic-model-rest-apis.py.jinja`: the
  append route handles `depth > 0` and `remote_member_id` itself, as the
  upsert route from Task 7 does. It calls
  `DataProxy.proxy_write(DataRequestType.APPEND, ...)` and returns
  `JSONResponse(status_code=status, content=body)`.
  As in Task 7, it proxies only when `remote_member_id` is set and isn't
  this pod's member ID.
- Modify: `byoda/datamodel/memberdata.py`: remove the proxy branch from
  `append` (around line 999), which now handles only local appends.
- Modify: `byoda/datamodel/data_proxy.py`: remove the
  `proxy_append_request` wrapper from Task 7, and its callers.
- Test: extend `tests/unit/data_proxy_v3_test.py`.

**Interfaces:**
- Consumes: `DataProxy.proxy_write` (Task 7).

- [ ] **Step 1: Write failing tests.**
  - `test_proxied_append_409_passed_through` and
    `test_proxied_append_403_passed_through`: the mocked transport returns
    409 or 403, and the route's response has the same status and body.
  - `test_proxied_append_success_returns_count`.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass.
- [ ] **Step 5: Commit** with the message "Pass through the destination status for proxied writes".

### Task 12: Split reactions in the byotube schema

**Files:**
- Modify: `tests/collateral/byotube.json`. In `$defs`, replace
  `asset_reaction` with `asset_vote`, `asset_bookmark` and
  `asset_list_entry`, with the fields listed in the spec's "Item fields"
  table.
  - **Key fields:** `target_type`, `target_id`, `object_type` and
    `asset_id` have `primary_key`; `asset_list_entry` adds `list_name`.
  - **Counters:** `asset_id` and `relation` have `counter`.
  - **Enums:** `relation` has `like` or `dislike`, and `target_type` has
    `member`, `service`, `app` or `network`.
  - **Arrays:** replace `asset_reactions` and `asset_reactions_received`
    with `asset_votes`, `asset_votes_received` (marked), `asset_bookmarks`
    and `asset_lists`.
  - **Permissions:** `any_member` and `service` get `read`, `append`,
    `update`, `delete` and `subscribe` on `asset_votes_received` and
    `network_links_inbound`.
  - **Other keys:** set `primary_key` on `network_link.member_id` and
    `.relation`, `network_link_inbound.relation` and `channel.channel_id`;
    `message.message_id` and `asset.asset_id` keep theirs.
- Modify: `podserver/templates/pydantic-model-object.py.jinja` (line 2):
  render a JSON Schema `enum` as `Literal[...]` in the generated models, so
  invalid values are rejected at the request boundary.
- Modify: `podserver/templates/pydantic_data_model_header.py` (around lines
  11–18): add `from typing import Literal`.
- Modify: pod-side consumers of `asset_reactions`, found with
  `grep -rn "asset_reactions" byoda podserver tests/func`.
  `tests/unit/asset_reactions_test.py` tests the byotubesvr lite store,
  which the spec keeps, so leave it unchanged.
- Test: extend `tests/unit/byotube_contract_test.py`. Add
  `tests/func/pod_rest_byotube_votes_test.py`, with its own setup calling
  `setup_upsert_pod` with
  `local_service_contract='tests/collateral/byotube.json'`. Add that
  parameter to the helper in this task.

**Interfaces:**
- Consumes: everything above.
- Produces: the byotube contract v3 reaction classes named above.

- [ ] **Step 1: Write failing tests.**
  - `test_reaction_classes_split`: the new classes exist, the old ones
    don't, and `key_fields` match the spec.
  - `test_received_votes_marked_and_withdrawable`.
  - REST: `test_vote_relation_enum_rejected`: `relation='meh'` gives 422.
  - REST: `test_upsert_vote_end_to_end` on `asset_votes_received`, inside
    `as_caller` for `REMOTE_MEMBER_ID`: create, change to a dislike, then
    withdraw.
  - REST: `test_inbound_link_withdrawal` on `network_links_inbound`, with
    two remote origins (`REMOTE_MEMBER_ID` and a second UUID) each holding
    a link with the same `relation`: the first one's key-only delete
    removes only its own link.
- [ ] **Steps 2–4:** run the tests and see them fail, implement, then run
  them and see them pass. Rerun `tests/unit/schema_primary_key_test.py`,
  which doesn't depend on these classes, and the functional suites from
  Tasks 3 to 11.
- [ ] **Step 5: Commit** with the message "Split asset reactions into votes, bookmarks and lists".
