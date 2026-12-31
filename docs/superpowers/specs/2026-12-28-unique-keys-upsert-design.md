# Compound primary keys and upsert for pod arrays

Status: final draft, 2026-12-29, after design review rounds 1 to 3

## Why

Pods can't say "insert this record, or update it if it already exists".
Array data classes only have `append`, which is a plain `INSERT`, and
`update`, which is a plain `UPDATE ... WHERE` with exactly one filter. Two
cases need the insert-or-update behaviour:

- **Votes:** a like replaces a dislike, and a dislike replaces a like.
- **Follows:** following someone twice must not create two links.

You can't trust identifiers in a payload to be unique: a bad actor can copy
a `video_id`, a `channel_id` or a UUID from another pod. So for data that
other parties write, uniqueness is scoped to who wrote the record, and that
comes from authentication, not from the payload.

## Goals

- An array's item class can declare a compound primary key.
- The pod enforces the key with a unique index on non-null columns. The
  index includes the writer's origin on arrays marked
  `x-byoda-origin-key`.
- Arrays that others may write to must carry that marker. On those arrays,
  a writer other than the member can only change or delete rows that
  carry its own origin.
- An upsert request inserts the record, or patches the row that matches the
  key, and says which it did.
- Subscribers and counters see a created row as an append and a changed row
  as a change.

## Non-goals

- Migrating existing data. No pods are running and there is no legacy data.
- Unique keys on object classes. Objects already have exactly one row, and
  `mutate` replaces it.
- Uniqueness across pods.
- Writing into pods from the byotube service. Byotube doesn't write assets
  or channels into pods; the pod's own feed worker fills its feed arrays.
- Recording the real publisher as the origin of feed rows (see Known
  limitations).

## Anti-goals

- A key that a caller can satisfy or collide with by forging payload
  fields.
- A write by one external party that changes or deletes another party's
  row.

## Current state

- **Storage.** The pod runs on PostgreSQL for both the data store and the
  cache store (`podserver/main.py`, around line 129). An SQLite store also
  exists in `byoda/storage/sqlite.py`. `PostgreSql.execute` takes a pooled
  connection per call, and turns `UniqueViolation` and `CheckViolation`
  alike into `ValueError` (`byoda/storage/postgres.py`, around line 310).
  The SQLite `execute` opens a new connection per call.
- **Origin.** Every row has two meta columns that record who wrote it: `id`
  and `id_type` (`META_ID_COLUMN` and `META_ID_TYPE_COLUMN` in
  `byoda/datamodel/table.py`; the code passes them around as `origin_id`
  and `origin_id_type`). For a local `append`, `MemberData.append` fills
  them from the authenticated caller, `auth.id` and `auth.id_type`
  (`byoda/datamodel/memberdata.py`, around line 1019). `AppendModel` has no
  origin fields.
- **Identity values.** A member's ID is a UUID. A service's ID is its
  numeric service ID, taken from its certificate's common name
  (`byoda/requestauth/requestauth.py`, around line 458).
- **Update rewrites the origin.** `update` sets the origin columns to the
  caller's identity (`byoda/datamodel/sqltable.py`, around line 479), and a
  filter on any one field may select rows that other parties wrote.
- **Filters.** Update and delete accept exactly one field comparison
  (`SingleFilter` / `RequiredSingleFilter` in
  `byoda/models/data_api_models.py`, around line 55).
- **Nulls.** Table columns are created nullable, and the insert and update
  helpers skip fields whose value is `None`.
- **`primary_key`.** The field-level `x-byoda-properties` marker supports
  `primary_key`, `index`, `counter` and `cache_only`. `primary_key` was
  meant for joining nested objects; `docs/infrastructure/create_a_service.md`
  says only one field per object may have it. Today it only makes the field
  required and forces it to be a UUID. The class's `primary_key` attribute
  is set (`byoda/datamodel/dataclass.py`, around line 574) but never read,
  the field is not added to the class's `required_fields`, and no SQL
  constraint is created.
- **Arrays writable by others.** In the byotube schema, `network_invites`,
  `network_links_inbound`, `asset_reactions_received` and `messages` grant
  `append` to `any_member` and/or `service`.
- **Proxied writes.** `append` with `remote_member_id` makes the pod forward
  the write to another pod with its own member certificate
  (`byoda/datamodel/data_proxy.py`, around line 296). The destination
  authenticates, and records, the forwarding pod as the writer.
- **Notifications.** For `MUTATE`, `PubSubMessage.create` puts the payload
  under `data` while the base class reads `node`, and the message that
  `MemberData.updates` sends to WebSocket subscribers has no `action`
  (`byoda/datamodel/pubsub_message.py`, around line 370;
  `byoda/datamodel/memberdata.py`, around line 750).
- **Cursors.** A row's cursor hashes the hosting member plus the item's
  required fields, so identical records from different origins share a
  cursor (`byoda/datamodel/table.py`, around line 138).
- **Existing bug.** `reconcile_meta_columns` in `sqltable.py` builds a
  `CREATE INDEX` for the origin and cursor columns but never executes it.
  Fix it as part of this work.
- **Reactions.** Like, dislike, bookmark and named lists share one class,
  `asset_reaction`. It names its target with `member_id` and `asset_id`.
- **References.** `claim` already references objects held by another party:
  `issuer_type`/`issuer_id`, `object_type`, `keyfield` and `keyfield_id`.

## Approaches

1. **A filter supplied by the caller.** The pod updates if the filter
   matches one object, inserts if it matches none, and fails if it matches
   several. Rejected:
   - It is only race-free if the check and the write run in one
     transaction.
   - Nothing stops plain `append` from creating the duplicates that later
     make the filter fail.
   - On arrays others write to, the pod would still have to add the
     caller's origin to the filter.
2. **A compound primary key that acts as an implicit filter.** Chosen. A
   unique index guarantees that the key matches at most one object on every
   write path. The upsert runs as one transaction of a few statements,
   built on `INSERT ... ON CONFLICT DO NOTHING` (see the API section).

Separately: one array per kind of reaction (`asset_votes`,
`asset_bookmarks`, ...) instead of one reactions class with `relation` in
the key. "Like replaces dislike, but not a bookmark" then follows from each
array's key.

## Design

### The compound primary key

- `primary_key` in `x-byoda-properties` may be set on several fields of an
  item class. The fields that have it form the class's compound primary
  key.
- The key's name is those field names, sorted alphabetically and joined
  with `_`. For `asset_id`, `object_type`, `target_id`, `target_type` the
  name is `asset_id_object_type_target_id_target_type`. The index is named
  `BYODA_PK_<table>_<key name>`.
- `primary_key` fields may be any scalar type except float. The UUID-only
  rule goes, because key fields such as `relation`, `list_name` and
  `object_type` are strings.
- `primary_key` fields are added to the class's `required_fields`, and their
  columns are created `NOT NULL`. Every write path rejects a write that
  lacks a key field or sets it to null, before it reaches SQL.
- Values are canonicalised before storage: UUIDs as lowercase hyphenated
  text, service IDs as decimal text.
- The index and the `ON CONFLICT` target use the same columns in the same
  order: the key fields' storage names in schema field order, followed by
  `id_type` and `id` when the array has the origin marker. A schema field
  named `id` or `id_type` must not collide with the meta columns; schema
  loading rejects it if it would.
- `docs/infrastructure/create_a_service.md` is updated: several fields may
  have `primary_key`, and it defines the upsert key.

### The origin marker

The origin, meaning both `origin_id` and `origin_id_type`, is part of an
array's key when the array has `"x-byoda-origin-key": true`.

- **Required:** a schema is rejected when an array lacks the marker and its
  `x-byoda-accesscontrol` grants `append`, `update` or `delete`
  to any entity other than `member`.
- **Allowed elsewhere:** the marker may be set on member-only arrays too.
  `feed_assets`, `incoming_assets` and `network_assets` don't get it for
  now (see Known limitations).
- **NOT NULL:** on a marked array, `id` and `id_type` are created
  `NOT NULL`, and a write without an authenticated origin is refused.
- **The origin never comes from the payload.** It is always the
  authenticated caller.

### Origin isolation on marked arrays

For any request on a marked array from a caller other than the pod's
member:

- The pod adds `id_type = <caller type> AND id = <caller id>` to the SQL of
  every update, upsert and delete, whatever selector the caller sent. A
  partial filter therefore can't change or delete another party's rows.
- Reads stay public: queries, subscriptions and counters are not limited
  by origin. Any caller with `read` or `subscribe` sees every row, and
  counts cover all rows. Isolation is about who may change or delete a
  row, not who may see it.
- The caller's selector and the trusted origin predicate are kept
  separate. A caller can't name an origin in its selector.
- `update` and `upsert` never change the origin columns of an existing row.
  (Today `update` rewrites them; that changes for marked arrays.)

**Moderation by the member.** The pod's member may update and delete any
row of a marked array. Because two writers can have rows with the same key
fields, a member's key selector on a marked array must also name the
origin (`id_type` and `id`), so it matches exactly one row; one that
doesn't is rejected. Broad moderation uses an ordinary filter. When the
member upserts into a marked array, the row is written under the member's
own origin.

A service-only permission must also check that the caller's ID type is
`service`. `ServiceDataAccessRight.authorize` compares only the
`service_id` today (`byoda/datamodel/dataaccessright.py`, around line 396).

### Proxied writes

Only a pod's own member can start a proxied append or upsert. Its pod signs the
request, including the data and whether it is an append or upsert. The
destination verifies the signature, applies the access controls to the signer
and records the signer as the origin. A pod that forwards the write is never
the origin, so it can't change or delete the row later.

The pod sends the request to the destination first. It only asks the pods in
its network to forward the request if the destination can't be reached or
refuses access, and the `depth` of the request allows that. The destination
processes a signed request once: copies that arrive through other pods return
a count of 0.

The caller gets the destination's HTTP status and result unchanged, including
a 409 for a duplicate key and the `created` flag of an upsert, or a 502 if no
pod could reach the destination.

Updates and deletes are not proxied. A member that only has access through
another pod can change its row with an upsert, but can't delete it.

### Reaction targets

A reaction names its target with the reference shape that `claim` already
uses (`issuer_type`/`issuer_id`, `object_type`, `keyfield`/`keyfield_id`;
see `byoda/models/content_key.py`):

- `target_type`: the claim enum, one of `member`, `service`, `app` or
  `network`. These labels are not `IdType` values (`mem-`, `service-`); the
  pod maps between them where it compares a target with an origin.
- `target_id`: a string holding the canonical ID. For a member or an app
  that's the lowercase hyphenated UUID; for a service it's the decimal
  service ID; for the network it's the network's domain name in lowercase.
- `object_type`: the name of the array at the target, for example
  `public_assets`.
- `asset_id`: a UUID. It takes the place of `keyfield_id`. These classes
  only ever reference assets, so `keyfield` is always `asset_id` and is not
  stored.

A vote on a pod-hosted video is keyed (member, pod member ID,
`public_assets`, asset ID). A target that a service hosts uses (service,
service ID, `object_type`, asset ID). The two can't collide.

### Data classes (byotube schema)

`asset_reactions` and `asset_reactions_received` are replaced by:

| Array | Item `primary_key` fields | Origin marker |
|---|---|---|
| `asset_votes` (`relation`: `like` or `dislike`) | `target_type`, `target_id`, `object_type`, `asset_id` | no |
| `asset_votes_received` | the same | required (`any_member` and `service` append) |
| `asset_bookmarks` | `target_type`, `target_id`, `object_type`, `asset_id` | no |
| `asset_lists` | `list_name`, `target_type`, `target_id`, `object_type`, `asset_id` | no |

Existing arrays:

| Array | Item `primary_key` fields | Origin marker |
|---|---|---|
| `network_links` | `member_id`, `relation` | no |
| `network_links_inbound` | `relation` | required |
| `network_invites` | none: invites are appended and deleted, never upserted | required |
| `messages` | `message_id` | required |
| `public_assets` | `asset_id` | no |
| `channels` | `channel_id` | no |
| `feed_assets`, `incoming_assets`, `network_assets` | `asset_id` | no, for now |

An array whose item class has no `primary_key` fields, such as
`network_invites`, can't be upserted, but its origin marker still gives it
origin isolation.

The byotube lite API keeps one `list_name` per reaction. With `list_name` in
the `asset_lists` key, an asset can be in several lists, once in each.

`member_id` and similar fields in data that other parties write are stored
as sent. They are display data the pod doesn't check; who wrote a row is
given only by its origin.

**Item fields of the new reaction classes.** The split keeps the fields
`asset_reaction` has today, divided by purpose:

| Class | Fields |
|---|---|
| `asset_vote` | `created_timestamp`, `target_type`, `target_id`, `object_type`, `asset_id`, `asset_url`, `asset_class`, `relation` (enum `like`, `dislike`), `member_id`, `claims` |
| `asset_bookmark` | `created_timestamp`, `target_type`, `target_id`, `object_type`, `asset_id`, `asset_url`, `asset_class`, `bookmark` (the resume position), `member_id`, `claims` |
| `asset_list_entry` | `created_timestamp`, `target_type`, `target_id`, `object_type`, `asset_id`, `asset_url`, `asset_class`, `list_name`, `keywords`, `annotations`, `categories`, `member_id`, `claims` |

In `asset_vote`, both `asset_id` and `relation` have the `counter`
property. The counter cache already keeps a count for every combination of
counter fields (`MemberData._get_counter_key_permutations`), so it holds
the like and dislike counts per asset. The schema validates `relation`
against its enum.

Per-asset counts are meant for `asset_votes_received`, where every target
is the member's own asset, so (`asset_id`, `relation`) identifies the
bucket. In `asset_votes` the same counters exist, but two targets that
happen to share an asset UUID would be counted together; per-asset counts
there aren't promised.

`messages` and `private_messages` share the `message` item class, so both
get `message_id` as their key. Only `messages` gets the origin marker,
because only it is writable by others.

**Permission changes in the byotube schema.** Remote pods may withdraw
their own vote or link:

| Array | `any_member` | `service` |
|---|---|---|
| `asset_votes_received` | `read`, `append`, `update`, `delete`, `subscribe` | the same |
| `network_links_inbound` | `read`, `append`, `update`, `delete`, `subscribe` | the same |

The member keeps all permissions on every array. Origin isolation limits a
remote pod's delete to its own row. The `read` and `subscribe` grants stay
as they are today. `update` is new for these callers, so a remote pod can
upsert, and so change, its own vote or link.

`network_links_inbound` is keyed on (origin, `relation`), so a pod that is
both a follower and a friend has two rows. Changing from one relation to
another is a delete of the old row and an upsert of the new one.

### API: the upsert request

- `upsert` is added to `DataRequestType`. The REST endpoint and the
  generated code follow the same pattern as `append`.
- **No separate permission.** An upsert that inserts a row needs `append`;
  one that changes a row needs `update`. The pod checks inside the upsert
  transaction, once it knows which action applies, and returns 403 and
  writes nothing if the caller lacks that permission. A caller with only
  `append` can create a row but not change it; a caller with only `update`
  can change a row but not create it. Because reads are public, the 403
  doesn't reveal whether a row exists beyond what a query would.
- It is allowed only on arrays whose item class has `primary_key` fields.
  Elsewhere the pod returns 400.
- **Patch semantics.** A new row is inserted with the fields supplied. On a
  conflict, only the non-key fields present in the request are changed;
  fields left out keep their values. A field sent as `null` is treated as
  left out (this matches the existing helpers, which skip `None`). Key
  fields are never changed by an upsert, and ordinary `update` must not
  change key fields either.
- **Validation, per request type:**
  - `append`: every required field of the item, as today.
  - `upsert`: every key field, non-null. Other fields are optional. If the
    upsert turns out to insert a row, the pod then checks the item's other
    required fields and returns 400 if any is missing, without writing.
    The generated request model for `upsert` is therefore a separate,
    mostly optional model, not the full item model.
  - `update`: unchanged partial filters and partial data, except that the
    data may not contain key fields.
- The cursor is recomputed on update, from the complete resulting row. On
  `cache_only` arrays, an update also resets the expiry time.
- **PostgreSQL** (the deployed store; tests default to PostgreSQL 17). All
  steps run in one transaction on one connection:
  1. `INSERT ... ON CONFLICT (<key columns>) DO NOTHING RETURNING *`. If
     a row comes back, it was created; there is no old row.
  2. Otherwise `SELECT ... WHERE <key> FOR UPDATE` reads and locks the
     existing row, which is the old row.
  3. `UPDATE ... WHERE <key> RETURNING *` patches it, which gives the new
     row.
  4. If step 2 finds no row, because it was deleted after step 1, the
     sequence starts again from step 1, at most three times.

  This doesn't rely on `xmax`, whose meaning for upserts PostgreSQL doesn't
  document, and it gives trustworthy old values for counters.
- **SQLite:** the same steps on one connection that holds `BEGIN
  IMMEDIATE` from step 1 to commit.
- **Store interface.** Both stores get a transaction-capable call that runs
  this sequence on one connection and returns `created`, the old row and
  the new row. They raise a distinct duplicate-key error instead of the
  current `ValueError` / `RuntimeError`, so a plain `append` that hits the
  key can return 409 instead of 500. The SQLite store must stop retrying on
  integrity errors.
- The response carries the row count and `created: true|false`.

### Selecting one record by its key

Update and delete take either the existing single filter or a key
selector, never both. A key selector is an equality on every
`primary_key` field of the array, joined with AND. The pod rejects a key
selector with a missing, extra or null component. On marked arrays the
trusted origin predicate is added as described above, and a member's key
selector must name the origin. Unlike, unbookmark and unfollow are deletes
with a key selector.

### Notifications

- Notifications are published only after the transaction commits. They
  aren't guaranteed to arrive in commit order.
- An upsert that created a row publishes `APPEND`; one that changed a row
  publishes `MUTATE`. An upsert that changed nothing still publishes
  `MUTATE`; subscribers must tolerate a repeat.
- Every message carries `action`, the complete resulting row under `node`
  (for a delete, the deleted row), and the row's origin and key. `MUTATE`
  also carries the old values of the row's counter fields. Today `MUTATE`
  puts its payload under `data` and outgoing WebSocket messages carry no
  action; both are fixed.
- Updates and deletes first capture the rows they will change, in the same
  transaction: `SELECT ... FOR UPDATE` on PostgreSQL, under the
  transaction's `BEGIN IMMEDIATE` on SQLite. The update or delete then
  applies only to the captured row IDs, so a broad filter can't take in a
  row that started matching in between. Old and new rows are paired by row
  ID, and the pod publishes one message per row with its old and new
  values. This applies to every array with counter fields, keyed or not,
  including `network_invites`. A key-selector delete of a vote therefore
  still knows the vote's `relation`, and its bucket.
- A moderation change by the member is published with the row's stored
  origin, not the member's.

### Counters

Counters are best effort: the stored counts are always right in the end,
and a notification carries the current count, but a subscriber may miss an
intermediate value.

- Counter changes are worked out from the difference between the old row's
  and the new row's counter values. That covers all three cases the same
  way:
  - a created row has no old row, so its buckets go up;
  - a deleted row has no new row, so its buckets go down;
  - a changed row moves a count between buckets, for example from `like`
    to `dislike`, and leaves the total alone.
- Counter subscriptions are notified with the current count when their
  bucket changes, including the bucket a row left. A subscriber may get
  one notification for several quick changes; for example, 1 → 0 → 1 may
  reach it as a single 1, or not at all.
- The counter cache's update is made atomic: an increment or decrement is
  one operation, not a separate read and write (today in
  `byoda/datacache/kv_sqlite.py`, around line 233).
- A cold counter is initialised from a count in the database. A write that
  lands while the counter is being initialised must not be counted twice:
  the pod sets the counter only if it is still missing, and applies deltas
  only to a counter that exists. A missing counter is recounted on its
  next read.
- **Counter filters with several fields.** A counter subscription or query
  may filter on an AND of equalities, one per counter field, for example
  `asset_id = X AND relation = like`. Every field named must have the
  `counter` property. Today a counter filter allows exactly one equality
  (`byoda/datamodel/filter_expression.py`, around line 103).
- The database count used to initialise a counter joins its conditions
  with `AND` and uses the store's own placeholder style. Today it omits the
  `AND` and uses SQLite-style placeholders on PostgreSQL too
  (`byoda/datamodel/sqltable.py`, around line 854).
- Existing bug: on a cold cache, `append` loads the counter without a
  bucket filter (`byoda/datamodel/memberdata.py`, around line 1109), so it
  can load the array's total as the count for one bucket. Fix it as part of
  this work.

### Origins and cursors on the wire

- An origin is sent as a typed pair of strings, `origin_id_type` (an
  `IdType` value) and `origin_id` (the canonical ID: lowercase UUID or
  decimal service ID). This replaces the UUID-only `origin`/`origin_id`
  fields of `EdgeResponse` and `UpdatesResponseModel`
  (`byoda/models/data_api_models.py`, around lines 285 and 421) and the
  UUID parsing in `PubSubMessage` (`byoda/datamodel/pubsub_message.py`,
  around line 169).
- The hosting member and the writer are separate fields. The writer is the
  origin.
- Projected and recursive queries keep the origin and cursor of every row.
  Today a field projection drops them, and recursive edge reconstruction
  drops extra metadata.
- Pagination on a single pod uses the row ID as the boundary, so it works
  even when two rows have identical content, including keyless invites
  from one origin. The cursor is no longer limited to eight characters
  (`byoda/models/data_api_models.py`, around line 109).
- Recursive queries across several pods keep today's pagination. Row IDs
  are local to each pod, so this design promises nothing for paging across
  pods.
  The content cursor, if kept, is computed from the complete resulting row
  with values framed, not concatenated.

## Known limitations

- **Feed rows carry the member as origin.** The updates listener posts
  incoming assets with the member's JWT, and the `origin_id` it puts in the
  request body is dropped, because `AppendModel` has no origin fields. So
  `incoming_assets` and `feed_assets` rows carry the member as origin. Until
  imports record the authenticated publisher, these arrays get no origin
  marker, and two followed pods that publish the same `asset_id` collide in
  the feed.
- **Feed worker follow check.** The feed worker skips a message whose origin
  isn't a followed pod (`podserver/feed_worker.py`, around line 278).
  Because of the limitation above, that origin is always the member, so
  this check probably drops every message today. This is an existing bug,
  outside this design; it needs verifying.

## Left to the builder

- Test coverage. At minimum:
  - an upsert on a new key creates a row and returns `created: true`;
  - an upsert on an existing key patches only the supplied fields;
  - a key-only upsert that would insert a row with missing required
    fields returns 400 and writes nothing;
  - concurrent first upserts of one key with different vote values, on
    PostgreSQL and on SQLite, give one row, one creation, one change, one
    `APPEND`, one `MUTATE`, the right total and exactly one non-zero
    bucket, and no notification if the transaction rolls back;
  - a duplicate plain `append` through REST returns 409, also through a
    proxy;
  - missing, extra or null key-selector components and key fields are
    rejected, and two spellings of one UUID give one row;
  - a service-origin row survives append, query, upsert and a WebSocket
    round trip with its origin intact;
  - the same `asset_id` under two origins gives two rows in a marked array;
  - an external caller's partial-filter update or delete doesn't touch
    another origin's rows, and can't change a row's origin;
  - a remote pod can delete its own vote and inbound link, but not
    another pod's;
  - an upsert by a caller with only `append` creates a row but gets 403
    when the row exists, and one with only `update` changes a row but gets
    403 when it doesn't, writing nothing in both cases;
  - a remote pod reads and counts every row of a marked array, including
    rows other pods wrote;
  - the member moderates exactly one of two rows with the same key fields,
    and a member key selector without an origin is rejected;
  - a schema is rejected when an array that `any_member` or `service` may
    append to, update, upsert or delete lacks the marker, and the shipped
    byotube and addressbook schemas load with the markers added;
  - a like-to-dislike upsert moves one count between the buckets, keeps the
    total, and notifies subscribers of both buckets; a delete lowers the
    right bucket; a cold cache loads the bucket, not the total;
  - a counter initialised while writes are happening ends at the right
    value, and concurrent increments aren't lost;
  - a counter subscription on `asset_id` and `relation` counts likes for
    one asset only, on PostgreSQL and on SQLite;
  - a broad moderation update reports the old and new values of every row
    it changed, and doesn't change a row that started matching after the
    capture;
  - pagination returns identical payloads from two origins, and two
    identical invites from one origin, across page boundaries, also after
    a multi-row update.

## Open

None.
