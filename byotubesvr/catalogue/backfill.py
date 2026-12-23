'''
Parquet backfill and weekly gap fill for the BYO.Tube catalogue

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import argparse
import asyncio
import re
import sys
import time

from dataclasses import dataclass
from dataclasses import field
from datetime import date
from datetime import datetime
from datetime import timezone
from logging import Logger
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import anyio

import pyarrow.parquet as pq

from redis.asyncio import Redis

from byoda.datamodel.config import ServerConfig

from .scrape_mapper import RejectedPayload
from .scrape_mapper import parquet_record_to_row
from .write_queue import BackfillSpec
from .write_queue import WriteOp
from .write_queue import WriteQueue
from .write_queue import WriteRequest

if TYPE_CHECKING:
    from .categories import CategoryDictionary
    from .writer import CatalogueWriter

PARQUET_COLUMNS: tuple[str, ...] = (
    'video_id',
    'title',
    'created_timestamp',
    'published_timestamp',
    'channel_id',
    'channel_name',
    'channel_handle',
    'view_count',
    'like_count',
    'duration',
    'categories',
    'category',
    'thumbnails',
    'channel_thumbnail',
    'aspect_ratio',
    'locale',
    'is_family_safe',
    'age_restricted',
    'url',
    'embed_url',
)

WEEKLY_RUN_NAME: str = 'weekly'
DEFAULT_BATCH_SIZE: int = 5000

DONE_KEY_PREFIX: str = 'backfill:done:'
PROGRESS_KEY_PREFIX: str = 'backfill:progress:'

_WEEKLY_ARCHIVE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}-\d{4}\.parquet$')

_LOGGER: Logger = getLogger(__name__)


@dataclass
class BackfillStats:
    files_done: int = 0
    row_groups: int = 0
    rows_read: int = 0
    rows_filtered: int = 0
    rows_written: int = 0
    rows_stale: int = 0
    rejected: dict[str, int] = field(default_factory=dict)


def done_key(run_name: str) -> str:
    return f'{DONE_KEY_PREFIX}{run_name}'


def progress_key(run_name: str) -> str:
    return f'{PROGRESS_KEY_PREFIX}{run_name}'


def _as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return str(value)


def new_weekly_archives(archive_dir: str, done: set[str]) -> list[str]:
    '''
    Return the sorted dated Parquet archive names that are not done.
    '''

    archive_path: Path = Path(archive_dir)
    names: list[str] = sorted(
        path.name for path in archive_path.glob('*.parquet')
    )
    return [
        name for name in names
        if _WEEKLY_ARCHIVE_RE.match(name) and name not in done
    ]


def _archive_names(archive_dir: str) -> list[str]:
    archive_path: Path = Path(archive_dir)
    return sorted(path.name for path in archive_path.glob('*.parquet'))


def _bound_ms(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _timestamp_ms(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        parsed: datetime = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    if isinstance(value, date):
        parsed = datetime(
            value.year, value.month, value.day, tzinfo=timezone.utc
        )
        return int(parsed.timestamp() * 1000)
    if isinstance(value, (int, float)):
        number: float = float(value)
        if abs(number) >= 1e11:
            return int(number)
        return int(number * 1000)
    if isinstance(value, str):
        text: str = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(
                    text.replace('Z', '+00:00')
                )
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        if abs(number) >= 1e11:
            return int(number)
        return int(number * 1000)
    return None


def _open_parquet(path: Path) -> Any:
    return pq.ParquetFile(path)


def _read_row_group(
    parquet_file: Any, row_group: int, columns: list[str]
) -> list[dict[str, Any]]:
    table = parquet_file.read_row_group(row_group, columns=columns)
    return table.to_pylist()


def _row_group_stats_range(
    parquet_file: Any, row_group: int
) -> tuple[int | None, int | None]:
    '''
    Return the (min, max) published_timestamp of a row group in ms.
    '''

    try:
        group = parquet_file.metadata.row_group(row_group)
    except Exception:
        return None, None

    for index in range(group.num_columns):
        column = group.column(index)
        if column.path_in_schema != 'published_timestamp':
            continue
        statistics = column.statistics
        if statistics is None:
            return None, None
        if not getattr(statistics, 'has_min_max', True):
            return None, None
        try:
            minimum = _timestamp_ms(statistics.min)
            maximum = _timestamp_ms(statistics.max)
        except Exception:
            return None, None
        return minimum, maximum
    return None, None


def _group_cannot_overlap(
    minimum: int | None,
    maximum: int | None,
    from_ms: int | None,
    to_ms: int | None,
) -> bool:
    if from_ms is not None and maximum is not None and maximum < from_ms:
        return True
    if to_ms is not None and minimum is not None and minimum >= to_ms:
        return True
    return False


async def backfill(
    archive_dir: str,
    writer: 'CatalogueWriter',
    categories: 'CategoryDictionary',
    store: Redis,
    *,
    run_name: str,
    published_from: datetime | None = None,
    published_to: datetime | None = None,
    files: list[str] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> BackfillStats:
    '''
    Read Parquet archives row group by row group and version-write the rows.

    Only the archive's own columns are read; the event loop is never
    blocked by Parquet I/O.
    '''

    stats: BackfillStats = BackfillStats()
    done: set[str] = {
        _as_text(name)
        for name in await store.smembers(done_key(run_name))
    }
    progress_map_key: str = progress_key(run_name)

    if files is None:
        names: list[str] = _archive_names(archive_dir)
    else:
        names = sorted(files)

    from_ms: int | None = _bound_ms(published_from)
    to_ms: int | None = _bound_ms(published_to)
    filter_dates: bool = published_from is not None or published_to is not None

    for name in names:
        if name in done:
            continue

        path: Path = Path(archive_dir) / name
        parquet_file: Any = await anyio.to_thread.run_sync(
            _open_parquet, path
        )
        schema_names: set[str] = set(parquet_file.schema_arrow.names)
        columns: list[str] = [
            column for column in PARQUET_COLUMNS
            if column in schema_names
        ]
        num_row_groups: int = parquet_file.metadata.num_row_groups

        progress_value: Any = await store.hget(progress_map_key, name)
        start_group: int = 0
        if progress_value is not None:
            try:
                start_group = max(0, int(_as_text(progress_value)))
            except ValueError:
                start_group = 0

        for row_group in range(start_group, num_row_groups):
            if filter_dates:
                minimum, maximum = _row_group_stats_range(
                    parquet_file, row_group
                )
                if _group_cannot_overlap(
                    minimum, maximum, from_ms, to_ms
                ):
                    await store.hset(
                        progress_map_key, name, str(row_group + 1)
                    )
                    continue

            records: list[dict[str, Any]] = (
                await anyio.to_thread.run_sync(
                    _read_row_group, parquet_file, row_group, columns
                )
            )
            stats.row_groups += 1

            pending_rows: list[Any] = []

            async def flush() -> None:
                nonlocal pending_rows
                if not pending_rows:
                    return
                write_stats = await writer.upsert_scrape(pending_rows)
                stats.rows_written += write_stats.written
                stats.rows_stale += write_stats.stale
                pending_rows = []

            now_ms: int = int(time.time() * 1000)
            for record in records:
                stats.rows_read += 1
                if filter_dates:
                    published_ms: int | None = _timestamp_ms(
                        record.get('published_timestamp')
                    )
                    if (
                        published_ms is None
                        or (from_ms is not None and published_ms < from_ms)
                        or (to_ms is not None and published_ms >= to_ms)
                    ):
                        stats.rows_filtered += 1
                        continue
                try:
                    row = await parquet_record_to_row(
                        record, categories, now_ms
                    )
                except RejectedPayload as exc:
                    cause: str = exc.cause.value
                    stats.rejected[cause] = stats.rejected.get(cause, 0) + 1
                    continue

                pending_rows.append(row)
                if len(pending_rows) >= batch_size:
                    await flush()

            await flush()
            await store.hset(progress_map_key, name, str(row_group + 1))

        await store.sadd(done_key(run_name), name)
        await store.hdel(progress_map_key, name)
        stats.files_done += 1

    return stats


async def weekly_gap_fill(
    archive_dir: str,
    writer: 'CatalogueWriter',
    categories: 'CategoryDictionary',
    store: Redis,
) -> BackfillStats:
    '''
    Ingest every new dated weekly archive in full, whatever its publish
    date.
    '''

    done: set[str] = {
        _as_text(name)
        for name in await store.smembers(done_key(WEEKLY_RUN_NAME))
    }
    files: list[str] = new_weekly_archives(archive_dir, done)
    return await backfill(
        archive_dir,
        writer,
        categories,
        store,
        run_name=WEEKLY_RUN_NAME,
        published_from=None,
        published_to=None,
        files=files,
    )


def _parse_date(value: str) -> datetime:
    try:
        parsed = datetime.strptime(value, '%Y-%m-%d')
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f'Invalid date {value!r}; expected YYYY-MM-DD'
        ) from exc
    return parsed.replace(tzinfo=timezone.utc)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            'Enqueue a Parquet backfill run on the index-writes stream'
        )
    )
    parser.add_argument('--run', dest='run_name', required=True)
    parser.add_argument(
        '--from', dest='published_from', type=_parse_date, default=None
    )
    parser.add_argument(
        '--to', dest='published_to', type=_parse_date, default=None
    )
    parser.add_argument('--files', nargs='+', default=None)
    parser.add_argument('--store-url', dest='store_url', default=None)
    return parser


async def cli_main(argv: list[str]) -> str:
    '''
    Enqueue one BACKFILL_START request and return its stream entry id.
    '''

    args: argparse.Namespace = _build_parser().parse_args(argv)

    store_url: str | None = args.store_url
    if store_url is None:
        server_config: ServerConfig = ServerConfig('svcserver')
        store_url = str(
            server_config.server_config['dragonfly_store_url']
        )

    spec: BackfillSpec = BackfillSpec(
        run_name=args.run_name,
        published_from=args.published_from,
        published_to=args.published_to,
        files=args.files,
    )
    req: WriteRequest = WriteRequest(
        op=WriteOp.BACKFILL_START, backfill=spec
    )

    queue: WriteQueue = await WriteQueue.setup(store_url)
    try:
        entry_id: str = await queue.put(req)
    finally:
        await queue.close()
    return entry_id


def main(argv: list[str] | None = None) -> None:
    if argv is None:
        argv = sys.argv[1:]
    entry_id: str = asyncio.run(cli_main(argv))
    print(entry_id)


if __name__ == '__main__':
    main()
