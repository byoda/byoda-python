# BYO.Tube index benchmark

Use this benchmark to check whether a host can hold and serve the BYO.Tube
catalogue index, before running a backfill. It loads rows from the
scrape.exchange Parquet archive into a temporary Manticore container and
measures queries during and after the load.

Set these for your host:

```bash
BENCH_DIR=<directory with enough free disk space>
ARCHIVE_DIR=<directory with the Parquet archives>
```

The Manticore container uses up to 16 GB of RAM.

## Start temporary containers

```bash
mkdir -p $BENCH_DIR/manticore $BENCH_DIR/dragonfly

docker run --detach --rm \
  --name manticore-bench \
  --memory=16g --memory-swap=16g \
  --ulimit nofile=1048576:1048576 \
  --publish 127.0.0.1:9308:9308 \
  --volume $BENCH_DIR/manticore:/var/lib/manticore \
  manticoresearch/manticore:32.1.3

docker run --detach --rm \
  --name dragonfly-bench \
  --publish 127.0.0.1:6380:6379 \
  --ulimit memlock=-1 \
  --volume $BENCH_DIR/dragonfly:/data \
  docker.dragonflydb.io/dragonflydb/dragonfly:v2.2.1 \
  --jsonpathv2=false --proactor_threads=8 --dir=/data --dbfilename=dump
```

Wait for both services:

```bash
curl -fsS 'http://127.0.0.1:9308/sql?mode=raw' \
  --data-urlencode 'query=SHOW STATUS'
redis-cli -p 6380 PING
```

Sample the disk use and compaction in the background:

```bash
while true; do
  date -u +%FT%TZ
  du -sb $BENCH_DIR/manticore
  curl -s 'http://127.0.0.1:9308/sql?mode=raw' \
    --data-urlencode 'query=SHOW TABLE scrape_videos STATUS'
  sleep 10
done | tee /tmp/byotube-bench-disk-and-status.log
```

If the host runs other services, record their latency before and during the
run as well.

## Run the benchmark

Queries during the load:

```bash
uv run python tools/byotube_index_benchmark.py run \
  --archive $ARCHIVE_DIR \
  --rows 20000000 \
  --manticore http://127.0.0.1:9308 \
  --store redis://127.0.0.1:6380/0 \
  --concurrency 50 \
  --container manticore-bench
```

Queries after the load:

```bash
uv run python tools/byotube_index_benchmark.py query \
  --manticore http://127.0.0.1:9308 \
  --concurrency 50 \
  --duration 300 \
  --container manticore-bench
```

Collect the results:

```bash
uv run python tools/byotube_index_benchmark.py report \
  --results byotube-benchmark-results.json \
  | tee /tmp/byotube-benchmark-report.json
du -sb $BENCH_DIR/manticore
docker stats --no-stream manticore-bench
```

Then stop the background sampling and remove the containers and their data:

```bash
docker stop manticore-bench dragonfly-bench
rm -rf $BENCH_DIR/manticore $BENCH_DIR/dragonfly
```

## What to look for

| Gate | Threshold |
|---|---|
| Anonymous memory of Manticore (all samples) | below its 16 GB cap |
| Projected disk use for the rows you plan to load | below your disk budget |
| Rejections, all causes together | below 0.05% of the sampled rows |
| p95 latency of deep pages, during and after the load | acceptable for your use |

## Findings for the configuration

- **Open files:** with Docker's default limit of 1024, merges fail with "Too
  many open files" and searchd refuses connections. Set the limit to 1048576.
- **Chunks:** every query visits every disk chunk, so many unmerged chunks
  make queries several times slower. `optimize_cutoff` defaults to twice the
  number of cores, which is too high on large hosts; index-writer sets it to 4.
- **Disk:** about 1 KB per row after merging.
- **Memory:** use after a load or merge is mostly memory that the process
  keeps, not memory that it needs. It drops after a restart.

## Findings for the mapper

- `aspect_ratio` is 0.0 (unknown) in 85% of rows; `media_type`
  (`short`/`video`) is set in 13%. A short is `media_type == 'short'`, or,
  without `media_type`, `0 < aspect_ratio < 1`.
- `channel_name` is empty in every row, and `channel_handle` is
  percent-encoded; the handle is decoded and used as the name.
- `published_timestamp` is missing in 17% of rows; those rows are not in a
  backfill of a year and sort last by recency.
