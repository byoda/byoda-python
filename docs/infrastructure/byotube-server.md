# Deploying the BYO.Tube app server

This runbook brings up the BYO.Tube app server on a Docker host with
[byotube-compose.yml](byotube-compose.yml). The design is in
`docs/superpowers/specs/2026-12-21-byotubesvr-revival-design.md`.

Replace the values between `<` and `>` with your own. Keep notes about your
actual hosts, addresses and deployments outside this public repo.

## Components

| Container | Role |
|---|---|
| `manticore` | The catalogue index, with a 16 GB RAM cap |
| `dragonfly-cache` | Detail caches and rate limits; evicts, no snapshots |
| `dragonfly-store` | Durable data, snapshots every 5 minutes |
| `byotube-postgres` | The lite account database |
| `byotube-index-writer` | The only Manticore writer: the scrape.exchange stream, the backfill and gap fill, the `index-writes` queue and the deduplication sweep |
| `byotube-api` | The API, on port 8020, behind a reverse proxy |
| `byotube-pod-updates-worker`, `byotube-pod-refresh-worker`, `byotube-channel-refresh-worker` | Pod ingest; they write only to the `index-writes` queue and `dragonfly-cache` |
| `byotube-email-worker` | Sends the emails the API queues in `dragonfly-store` |

## 1. Prerequisites

1. **The member database.** The Redis server that the service server uses as
   `member_cache` must be reachable from this host. Give it a password and
   persistent storage, and only allow connections from this host. byotubesvr
   only reads it.
2. **The service secrets.** Copy the `root_dir` of the service server to
   `/opt/byoda/service-<service-id>`, keeping the layout (the network
   directory and `private/`) and the file permissions. Leave out the private
   key of the service CA: byotubesvr only needs its certificate.
3. **Directories.** Create a data directory with the subdirectories
   `manticore`, `dragonfly-store` and `byotube-postgres`, and
   `/opt/byoda/byotube/.secrets` with mode 0700.
4. **The archive.** The directory with the scrape.exchange Parquet archives,
   readable on this host.
5. **The images.** Build and push from a checkout of the branch to deploy:
   `./docker-build.sh t`, `iw`, `u`, `r`, `c` and `e`. Use `NOPUSH=1` to
   build without pushing.

## 2. Configuration

Set these variables in `/opt/byoda/byotube/.env`, next to a copy of
`byotube-compose.yml`:

| Variable | Value |
|---|---|
| `SERVICE_ID` | the ID of the service, 16384 by default |
| `BYOTUBE_DATA_DIR` | the data directory from step 1 |
| `BYOTUBE_ARCHIVE_DIR` | the directory with the Parquet archives |
| `BYOTUBE_API_BIND` | the address the API listens on, `127.0.0.1` by default |
| `DRAGONFLY_THREADS` | the number of threads of each Dragonfly server, 8 by default |

`/opt/byoda/byotube/config.yml` holds the `application:` and `svcserver:`
sections that every process reads. It contains secrets: mode 0600, never in
git or an image (`.dockerignore` excludes local config files). Start from
`config-sample.yml` and set these `svcserver:` keys:

| Key | Value |
|---|---|
| `root_dir` | `/opt/byoda/service-<service-id>` |
| `manticore_url` | `http://manticore:9308` |
| `dragonfly_cache_url` | `redis://dragonfly-cache:6379/0` |
| `dragonfly_store_url` | `redis://dragonfly-store:6379/0` |
| `cursor_secret` | a new random secret (for example `openssl rand -hex 32`) |
| `scrape_exchange_url` | `https://scrape.exchange` |
| `member_cache` | the URL of the member database, with its password |
| `lite_db` | `postgresql://postgres:<password>@byotube-postgres:5432/byotube` |
| `archive_dir` | `/archive`, where the compose file mounts the archives |

`private_key_password`, `jwt_asym_secrets[].passphrase` and
`proxy_service_secret.passphrase` must be the current passwords of the
service keys you copied. Put the Postgres password in
`/opt/byoda/byotube/.secrets/postgres.password`.

The email worker sends through Azure Communication Services
(`azure_emailcs_endpoint`, `azure_emailcs_access_key`).

## 3. Bring-up order

```sh
cd /opt/byoda/byotube
docker compose -f byotube-compose.yml up -d manticore dragonfly-cache dragonfly-store postgres
docker compose -f byotube-compose.yml up -d index-writer   # creates the tables
docker compose -f byotube-compose.yml logs index-writer | grep -i -E "error|subscri"
docker compose -f byotube-compose.yml up -d byotube-api
curl -s http://127.0.0.1:8020/api/v1/status
docker compose -f byotube-compose.yml up -d pod-updates-worker pod-refresh-worker channel-refresh-worker email-worker
```

Then add a route for the API to the reverse proxy, test its config and reload
it. Set `BYOTUBE_API_BIND` if the proxy runs on another host.

The scrape.exchange stream can add tens of millions of rows a day, at roughly
1 to 1.5 KB of disk per row. Check that the data directory has room for that,
and monitor it, before you leave `index-writer` running.

## 4. The backfill

The CLI only puts a `BACKFILL_START` request on `index-writes`; the backfill
runs inside `index-writer`, which resumes it after a restart.

```sh
docker compose -f byotube-compose.yml run --rm index-writer \
    uv run --no-sync python3 -m byotubesvr.catalogue.backfill \
    --run 2026 --from 2026-01-01 --to 2027-01-01
```

Progress: `HGETALL backfill:progress:2026` and `SMEMBERS backfill:done:2026`
in `dragonfly-store`; a run in progress is listed in `backfill:active`. The
backfill skips row groups whose `published_timestamp` statistics fall outside
the window, so only rows of that year are read. Measure the speed on your
host with [byotube-index-benchmark.md](../byotube-index-benchmark.md). The
weekly gap fill runs daily at 04:00 UTC on its own.

## 5. Backups

Daily:

- the snapshot directory of `dragonfly-store`;
- `docker exec byotube-postgres pg_dump -U postgres byotube`.

Manticore and `dragonfly-cache` are rebuilt from scrape.exchange and the pods,
so they are not backed up.

## 6. Verification

After the stream has run for 10 minutes:

- `curl -s 'https://<api-hostname>/api/v1/service/data?first=5'` returns at
  least 1 row;
- the index-writer metrics (port 5000 inside the container) include
  `scrape_stream_rejected_total`.

After the backfill, the same request returns 5 rows.

## Troubleshooting

- **Dragonfly doesn't start.** It runs one thread per core and needs 256 MB
  per thread. On a host with many cores, set `DRAGONFLY_THREADS` so that this
  fits in its memory limit.
- **Manticore refuses connections or merges fail** with "Too many open
  files". Keep the open-files limit from the compose file.
- **The disk fills up.** Stop `index-writer`. The API keeps answering from the
  existing index.
