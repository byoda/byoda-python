#!/usr/bin/env python3
'''
Phase 0 benchmark tool for the BYO.Tube catalogue index

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import argparse
import asyncio
import json
import math
import subprocess
import sys
import time

from collections import Counter
from datetime import date
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

_ROOT: Path = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from byotubesvr.catalogue.categories import CategoryDictionary  # noqa: E402
from byotubesvr.catalogue.manticore import ManticoreClient  # noqa: E402
from byotubesvr.catalogue.row import IndexRow  # noqa: E402
from byotubesvr.catalogue.row import SourceTable  # noqa: E402
from byotubesvr.catalogue.scrape_mapper import (  # noqa: E402
    RejectedPayload,
)
from byotubesvr.catalogue.scrape_mapper import (  # noqa: E402
    parquet_record_to_row,
)
from byotubesvr.catalogue.sql import list_sql  # noqa: E402
from byotubesvr.catalogue.sql import quote_sql_string  # noqa: E402
from byotubesvr.catalogue.sql import search_sql  # noqa: E402

DEFAULT_RESULTS: str = 'byotube-benchmark-results.json'
DEFAULT_CONTAINER: str = 'manticore-bench'
DEFAULT_QUERIES: Path = Path(__file__).resolve().parent / (
    'byotube_benchmark_queries.txt'
)
DEFAULT_LOAD_BATCH_SIZE: int = 5000
DEFAULT_PAGE_SIZE: int = 20
DEFAULT_CONCURRENCY: int = 50
DEFAULT_DURATION: float = 300.0
MEMORY_INTERVAL: float = 10.0
SORT_COL: str = 'published_ts'

NEEDED_COLUMNS: tuple[str, ...] = (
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

_YEAR_START_MS: int = int(
    datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000
)
_YEAR_END_MS: int = int(
    datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp() * 1000
)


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
                normalized: str = text.replace('Z', '+00:00')
                parsed = datetime.fromisoformat(normalized)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        if abs(number) >= 1e11:
            return int(number)
        return int(number * 1000)
    return None


def _is_2026(value: object) -> bool:
    timestamp: int | None = _timestamp_ms(value)
    if timestamp is None:
        return False
    return _YEAR_START_MS <= timestamp < _YEAR_END_MS


def _now_ms() -> int:
    return int(time.time() * 1000)


def _read_memory_stat(container: str) -> dict[str, int] | None:
    '''
    Read anon and file memory for a Docker container from its cgroup
    memory.stat file.
    '''

    container_id: str | None = None
    try:
        inspected = subprocess.run(
            [
                'docker', 'inspect', '--format', '{{.Id}}', container
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        container_id = inspected.stdout.strip() or None
    except (OSError, subprocess.CalledProcessError):
        container_id = None

    text: str | None = None
    if container_id:
        stat_path: Path = Path(
            '/sys/fs/cgroup/system.slice/'
            f'docker-{container_id}.scope/memory.stat'
        )
        try:
            text = stat_path.read_text(encoding='utf-8')
        except OSError:
            text = None

    if text is None:
        try:
            result = subprocess.run(
                [
                    'docker', 'exec', container,
                    'cat', '/sys/fs/cgroup/memory.stat',
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            text = result.stdout
        except (OSError, subprocess.CalledProcessError):
            return None

    values: dict[str, int] = {}
    for line in text.splitlines():
        parts: list[str] = line.split()
        if len(parts) < 2 or parts[0] not in ('anon', 'file'):
            continue
        try:
            values[parts[0]] = int(parts[1])
        except ValueError:
            continue

    if 'anon' not in values:
        return None
    values.setdefault('file', 0)
    return values


class MemorySampler:
    '''
    Samples container anon and file memory every MEMORY_INTERVAL seconds.
    '''

    def __init__(
        self, container: str, interval: float = MEMORY_INTERVAL
    ) -> None:
        self.container: str = container
        self.interval: float = interval
        self.samples: list[dict[str, Any]] = []
        self._stop: asyncio.Event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                sample: dict[str, int] | None = _read_memory_stat(
                    self.container
                )
            except Exception:
                sample = None
            if sample is not None:
                entry: dict[str, Any] = dict(sample)
                entry['ts'] = time.time()
                self.samples.append(entry)

            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.interval
                )
            except TimeoutError:
                pass

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task

    def result(self) -> dict[str, Any]:
        anon: list[int] = [
            int(sample['anon']) for sample in self.samples
        ]
        file_values: list[int] = [
            int(sample['file']) for sample in self.samples
        ]
        return {
            'sample_count': len(self.samples),
            'anon_samples': anon,
            'file_samples': file_values,
            'anon_max_bytes': max(anon) if anon else None,
            'file_max_bytes': max(file_values) if file_values else None,
        }


def _load_results(path: str) -> dict[str, Any]:
    try:
        with open(path, 'r', encoding='utf-8') as file_desc:
            data: Any = json.load(file_desc)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _merge_results(path: str, updates: dict[str, Any]) -> None:
    data: dict[str, Any] = _load_results(path)
    for key, value in updates.items():
        if key == 'memory' and isinstance(value, dict):
            existing_memory: Any = data.get('memory')
            memory: dict[str, Any] = (
                existing_memory if isinstance(existing_memory, dict) else {}
            )
            memory.update(value)
            data['memory'] = memory
        elif key == 'sample' and isinstance(value, dict):
            existing_sample: Any = data.get('sample')
            sample: dict[str, Any] = (
                existing_sample if isinstance(existing_sample, dict) else {}
            )
            sample.update(value)
            data['sample'] = sample
        else:
            data[key] = value

    results_path: Path = Path(path)
    if results_path.parent != Path('.'):
        results_path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as file_desc:
        json.dump(data, file_desc, indent=2, ensure_ascii=False)


class SampleState:
    '''
    Category and channel counters shared between load and query in run.
    '''

    def __init__(self) -> None:
        self.category_counts: Counter[int] = Counter()
        self.channel_counts: Counter[str] = Counter()
        self.observed_rows: int = 0
        self.ready: asyncio.Event = asyncio.Event()

    def observe(self, row: IndexRow) -> None:
        for category_id in row.category_ids:
            self.category_counts[int(category_id)] += 1
        if row.publisher_channel_id:
            self.channel_counts[row.publisher_channel_id] += 1
        self.observed_rows += 1

    def mark_ready(self) -> None:
        self.ready.set()

    def snapshot(self) -> dict[str, Any]:
        categories: list[int] = [
            category_id
            for category_id, _ in self.category_counts.most_common(3)
        ]
        channels: list[str] = [
            channel for channel, _ in self.channel_counts.most_common(3)
        ]
        return {
            'top_category_ids': categories,
            'top_channels': channels,
            'observed_rows': self.observed_rows,
        }


def _archive_files(archive: str) -> list[Path]:
    archive_path: Path = Path(archive)
    files: list[Path] = sorted(archive_path.glob('*.parquet'))
    if not files:
        files = sorted(archive_path.rglob('*.parquet'))
    return files


async def _load_core(
    archive: str,
    target_rows: int,
    manticore_url: str,
    store_url: str,
    batch_size: int = DEFAULT_LOAD_BATCH_SIZE,
    state: SampleState | None = None,
) -> dict[str, Any]:
    files: list[Path] = _archive_files(archive)
    if not files:
        raise FileNotFoundError(f'No Parquet files found in {archive}')
    if target_rows <= 0:
        raise ValueError('--rows must be positive')

    sample_state: SampleState = state or SampleState()
    file_infos: list[tuple[Path, Any, int]] = []
    total_rows: int = 0
    total_row_groups: int = 0
    for path in files:
        parquet_file = pq.ParquetFile(path)
        metadata = parquet_file.metadata
        rows: int = metadata.num_rows
        groups: int = metadata.num_row_groups
        total_rows += rows
        total_row_groups += groups
        file_infos.append((path, parquet_file, groups))

    stride: int = 1
    if total_rows > 0:
        stride = max(1, int(round(total_rows / target_rows)))

    rejected_by_cause: Counter[str] = Counter()
    sample_rows_read: int = 0
    sample_rows_2026: int = 0
    rows_written: int = 0
    global_group_index: int = 0
    pending_rows: list[IndexRow] = []
    started: float = time.monotonic()

    mc: ManticoreClient = await ManticoreClient.setup(manticore_url)
    categories: CategoryDictionary = await CategoryDictionary.setup(
        store_url
    )

    async def flush_pending() -> None:
        nonlocal pending_rows, rows_written
        if not pending_rows:
            return
        await mc.replace(SourceTable.SCRAPE, pending_rows)
        rows_written += len(pending_rows)
        pending_rows = []
        sample_state.mark_ready()

    try:
        await mc.ensure_tables()
        for path, parquet_file, groups in file_infos:
            schema_names: set[str] = set(parquet_file.schema_arrow.names)
            columns: list[str] = [
                column for column in NEEDED_COLUMNS
                if column in schema_names
            ]
            for row_group in range(groups):
                selected: bool = global_group_index % stride == 0
                global_group_index += 1
                if not selected:
                    continue

                batches = parquet_file.iter_batches(
                    batch_size=batch_size,
                    row_groups=[row_group],
                    columns=columns,
                )
                for batch in batches:
                    records: list[dict[str, Any]] = batch.to_pylist()
                    now_ms: int = _now_ms()
                    for record in records:
                        sample_rows_read += 1
                        if _is_2026(record.get('published_timestamp')):
                            sample_rows_2026 += 1
                        try:
                            row: IndexRow = await parquet_record_to_row(
                                record, categories, now_ms
                            )
                        except RejectedPayload as exc:
                            rejected_by_cause[str(exc.cause)] += 1
                            continue

                        sample_state.observe(row)
                        pending_rows.append(row)
                        if len(pending_rows) >= batch_size:
                            await flush_pending()

        await flush_pending()
        sample_state.mark_ready()
    finally:
        await categories.close()
        await mc.close()

    elapsed: float = max(time.monotonic() - started, 1e-9)
    rows_rejected: int = sum(rejected_by_cause.values())
    rows_per_second: float = rows_written / elapsed
    estimated_2026: float = (
        (sample_rows_2026 / sample_rows_read) * total_rows
        if sample_rows_read else 0.0
    )
    sample_info: dict[str, Any] = sample_state.snapshot()
    sample_info.update({
        'sample_rows_read': sample_rows_read,
        'sample_rows_2026': sample_rows_2026,
        'archive_total_rows': total_rows,
        'estimated_rows_2026': estimated_2026,
    })

    result: dict[str, Any] = {
        'archive': archive,
        'archive_files': len(files),
        'archive_total_rows': total_rows,
        'archive_total_row_groups': total_row_groups,
        'row_group_stride': stride,
        'sample_rows_read': sample_rows_read,
        'sample_rows_2026': sample_rows_2026,
        'estimated_rows_2026': estimated_2026,
        'rows_written': rows_written,
        'rows_rejected': rows_rejected,
        'rejected_by_cause': dict(rejected_by_cause),
        'rejection_rate': (
            rows_rejected / sample_rows_read if sample_rows_read else 0.0
        ),
        'elapsed_seconds': elapsed,
        'rows_per_second': rows_per_second,
        'sample': sample_info,
    }
    print(
        f'load: {rows_written} rows in {elapsed:.2f}s '
        f'({rows_per_second:.1f} rows/s), '
        f'rejected={rows_rejected} {dict(rejected_by_cause)}, '
        f'sample_rows={sample_rows_read} of {total_rows} '
        f'(stride={stride} row groups)'
    )
    return result


def _sql_rows(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not results:
        return []
    first: Any = results[0]
    if not isinstance(first, dict):
        return []
    data: Any = first.get('data')
    return data if isinstance(data, list) else []


async def _keyset_for_page(
    mc: ManticoreClient,
    where: list[str],
    sort_col: str,
    page: int,
    page_size: int,
) -> tuple[int, str, int] | None:
    keyset: tuple[int, str, int] | None = None
    for _ in range(page - 1):
        rows: list[dict[str, Any]] = _sql_rows(
            await mc.sql(list_sql(where, sort_col, keyset, page_size))
        )
        if not rows:
            break
        page_rows: list[dict[str, Any]] = rows[:page_size]
        last: dict[str, Any] = page_rows[-1]
        try:
            keyset = (
                int(last[sort_col]),
                str(last['source_table']),
                int(last['id']),
            )
        except (KeyError, TypeError, ValueError):
            break
    return keyset


def _row_category_ids(row: dict[str, Any]) -> list[int]:
    value: Any = row.get('category_ids')
    if value is None or value == '':
        return []
    if isinstance(value, str):
        ids: list[int] = []
        for part in value.split(','):
            if not part.strip():
                continue
            try:
                ids.append(int(part))
            except ValueError:
                continue
        return ids
    if isinstance(value, (list, tuple)):
        ids = []
        for part in value:
            try:
                ids.append(int(part))
            except (TypeError, ValueError):
                continue
        return ids
    try:
        return [int(value)]
    except (TypeError, ValueError):
        return []


async def _discover_sample(mc: ManticoreClient) -> dict[str, Any]:
    rows: list[dict[str, Any]] = _sql_rows(
        await mc.sql(list_sql([], SORT_COL, None, 100))
    )
    category_counts: Counter[int] = Counter()
    channel_counts: Counter[str] = Counter()
    for row in rows[:100]:
        for category_id in _row_category_ids(row):
            category_counts[category_id] += 1
        channel: str = str(row.get('publisher_channel_id') or '')
        if channel:
            channel_counts[channel] += 1
    return {
        'top_category_ids': [
            category_id
            for category_id, _ in category_counts.most_common(3)
        ],
        'top_channels': [
            channel for channel, _ in channel_counts.most_common(3)
        ],
    }


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered: list[float] = sorted(values)
    rank: int = max(1, math.ceil(percentile / 100.0 * len(ordered)))
    return ordered[min(len(ordered) - 1, rank - 1)]


def _summarise(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            'count': 0,
            'p50_ms': None,
            'p95_ms': None,
            'mean_ms': None,
            'max_ms': None,
        }
    return {
        'count': len(values),
        'p50_ms': _percentile(values, 50.0),
        'p95_ms': _percentile(values, 95.0),
        'mean_ms': sum(values) / len(values),
        'max_ms': max(values),
    }


def _read_query_terms(queries_path: str) -> list[str]:
    with open(queries_path, 'r', encoding='utf-8') as file_desc:
        return [
            line.strip()
            for line in file_desc
            if line.strip()
        ]


async def _query_core(
    manticore_url: str,
    concurrency: int,
    duration: float,
    queries_path: str = str(DEFAULT_QUERIES),
    sample_info: dict[str, Any] | None = None,
    state: SampleState | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    mc: ManticoreClient = await ManticoreClient.setup(manticore_url)
    try:
        info: dict[str, Any] = dict(sample_info or {})
        if state is not None:
            try:
                await asyncio.wait_for(state.ready.wait(), timeout=120.0)
            except TimeoutError:
                pass
            info = state.snapshot()
        elif not info.get('top_category_ids') and not info.get(
            'top_channels'
        ):
            info = await _discover_sample(mc)

        top_categories: list[int] = [
            int(value) for value in info.get('top_category_ids', [])
        ][:3]
        top_channels: list[str] = [
            str(value) for value in info.get('top_channels', []) if value
        ][:3]

        jobs: list[tuple[str, str, str]] = []

        async def add_list_job(
            job_class: str,
            label: str,
            where: list[str],
            page: int,
        ) -> None:
            keyset: tuple[int, str, int] | None = None
            if page > 1:
                keyset = await _keyset_for_page(
                    mc, where, SORT_COL, page, page_size
                )
            jobs.append((
                job_class,
                label,
                list_sql(where, SORT_COL, keyset, page_size),
            ))

        await add_list_job('recent', 'recent:page1', [], 1)
        await add_list_job('recent', 'recent:page50', [], 50)

        for category_id in top_categories:
            where: list[str] = [f'category_ids = {category_id}']
            await add_list_job(
                'category', f'category:{category_id}:page1', where, 1
            )
            await add_list_job(
                'category', f'category:{category_id}:page20', where, 20
            )

        for channel in top_channels:
            quoted_channel: str = quote_sql_string(channel)
            where = [f'publisher_channel_id = {quoted_channel}']
            await add_list_job(
                'channel', f'channel:{channel}:page1', where, 1
            )
            await add_list_job(
                'channel', f'channel:{channel}:page20', where, 20
            )

        terms: list[str] = _read_query_terms(queries_path)
        for index, term in enumerate(terms):
            jobs.append((
                'search',
                f'search:{index}',
                search_sql(term, 0, page_size),
            ))

        latencies: dict[str, list[float]] = {
            'recent': [],
            'category': [],
            'channel': [],
            'search': [],
        }
        label_latencies: dict[str, list[float]] = {
            label: [] for _, label, _ in jobs
        }
        counter: int = 0
        errors: int = 0
        started: float = time.monotonic()
        deadline: float = started + max(0.0, duration)

        async def worker() -> None:
            nonlocal counter, errors
            while time.monotonic() < deadline:
                index: int = counter
                counter += 1
                job_class, label, sql = jobs[index % len(jobs)]
                job_started: float = time.perf_counter()
                try:
                    await mc.sql(sql)
                except Exception:
                    errors += 1
                    continue
                elapsed_ms: float = (
                    time.perf_counter() - job_started
                ) * 1000.0
                latencies[job_class].append(elapsed_ms)
                label_latencies[label].append(elapsed_ms)

        workers: list[Any] = [
            asyncio.create_task(worker())
            for _ in range(max(1, concurrency))
        ]
        await asyncio.gather(*workers)
    finally:
        await mc.close()

    elapsed = max(time.monotonic() - started, 1e-9)
    class_summary: dict[str, Any] = {
        job_class: _summarise(values)
        for job_class, values in latencies.items()
    }
    label_summary: dict[str, Any] = {
        label: _summarise(values)
        for label, values in label_latencies.items()
        if values
    }
    result: dict[str, Any] = {
        'duration_seconds': elapsed,
        'requested_duration_seconds': duration,
        'concurrency': concurrency,
        'requests': counter,
        'errors': errors,
        'job_count': len(jobs),
        'search_terms': len(terms),
        'top_category_ids': top_categories,
        'top_channels': top_channels,
        'classes': class_summary,
        'queries': label_summary,
    }
    print(
        f'query: {counter} requests, {errors} errors in '
        f'{elapsed:.1f}s (concurrency={concurrency})'
    )
    for job_class in sorted(class_summary):
        summary: dict[str, Any] = class_summary[job_class]
        print(
            f'  {job_class}: count={summary["count"]} '
            f'p50={summary["p50_ms"]}ms p95={summary["p95_ms"]}ms'
        )
    return result


async def _cmd_load(args: argparse.Namespace) -> dict[str, Any]:
    sampler: MemorySampler = MemorySampler(args.container)
    sampler.start()
    try:
        result: dict[str, Any] = await _load_core(
            args.archive,
            args.rows,
            args.manticore,
            args.store,
            batch_size=args.batch_size,
        )
    finally:
        await sampler.stop()

    _merge_results(
        args.results,
        {
            'load': result,
            'sample': result['sample'],
            'memory': {'load': sampler.result()},
        },
    )
    return result


async def _cmd_query(args: argparse.Namespace) -> dict[str, Any]:
    existing: dict[str, Any] = _load_results(args.results)
    sample_info: Any = existing.get('sample')
    sampler: MemorySampler = MemorySampler(args.container)
    sampler.start()
    try:
        result: dict[str, Any] = await _query_core(
            args.manticore,
            args.concurrency,
            args.duration,
            queries_path=args.queries,
            sample_info=(
                sample_info if isinstance(sample_info, dict) else None
            ),
        )
    finally:
        await sampler.stop()

    _merge_results(
        args.results,
        {
            'query': result,
            'memory': {'query': sampler.result()},
        },
    )
    return result


async def _cmd_run(args: argparse.Namespace) -> dict[str, Any]:
    state: SampleState = SampleState()
    sampler: MemorySampler = MemorySampler(args.container)
    sampler.start()
    try:
        load_result, query_result = await asyncio.gather(
            _load_core(
                args.archive,
                args.rows,
                args.manticore,
                args.store,
                batch_size=args.batch_size,
                state=state,
            ),
            _query_core(
                args.manticore,
                args.concurrency,
                args.duration,
                queries_path=args.queries,
                state=state,
            ),
        )
    finally:
        await sampler.stop()

    _merge_results(
        args.results,
        {
            'load': load_result,
            'query': query_result,
            'sample': load_result['sample'],
            'memory': {'run': sampler.result()},
        },
    )
    return {'load': load_result, 'query': query_result}


def _cmd_report(args: argparse.Namespace) -> None:
    results_path: Path = Path(args.results)
    if not results_path.exists():
        raise SystemExit(f'Results file not found: {args.results}')
    data: dict[str, Any] = _load_results(args.results)
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _add_output_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        '--results',
        default=DEFAULT_RESULTS,
        help='JSON results file (default: %(default)s)',
    )
    parser.add_argument(
        '--container',
        default=DEFAULT_CONTAINER,
        help='Manticore container name (default: %(default)s)',
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Phase 0 benchmark for the BYO.Tube catalogue index'
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    load_parser = subparsers.add_parser(
        'load', help='load sampled Parquet rows into scrape_videos'
    )
    load_parser.add_argument('--archive', required=True)
    load_parser.add_argument('--rows', type=int, required=True)
    load_parser.add_argument('--manticore', required=True)
    load_parser.add_argument('--store', required=True)
    load_parser.add_argument(
        '--batch-size', type=int, default=DEFAULT_LOAD_BATCH_SIZE
    )
    _add_output_flags(load_parser)

    query_parser = subparsers.add_parser(
        'query', help='run the fixed list and search query mix'
    )
    query_parser.add_argument('--manticore', required=True)
    query_parser.add_argument(
        '--concurrency', type=int, default=DEFAULT_CONCURRENCY
    )
    query_parser.add_argument(
        '--duration', type=float, default=DEFAULT_DURATION
    )
    query_parser.add_argument(
        '--queries', default=str(DEFAULT_QUERIES)
    )
    _add_output_flags(query_parser)

    run_parser = subparsers.add_parser(
        'run', help='run load and query concurrently'
    )
    run_parser.add_argument('--archive', required=True)
    run_parser.add_argument('--rows', type=int, required=True)
    run_parser.add_argument('--manticore', required=True)
    run_parser.add_argument('--store', required=True)
    run_parser.add_argument(
        '--concurrency', type=int, default=DEFAULT_CONCURRENCY
    )
    run_parser.add_argument(
        '--duration', type=float, default=DEFAULT_DURATION
    )
    run_parser.add_argument(
        '--batch-size', type=int, default=DEFAULT_LOAD_BATCH_SIZE
    )
    run_parser.add_argument(
        '--queries', default=str(DEFAULT_QUERIES)
    )
    _add_output_flags(run_parser)

    report_parser = subparsers.add_parser(
        'report', help='print the JSON results file'
    )
    report_parser.add_argument(
        '--results',
        default=DEFAULT_RESULTS,
        help='JSON results file (default: %(default)s)',
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    parser: argparse.ArgumentParser = _build_parser()
    args: argparse.Namespace = parser.parse_args(argv)
    if args.command == 'report':
        _cmd_report(args)
    elif args.command == 'load':
        asyncio.run(_cmd_load(args))
    elif args.command == 'query':
        asyncio.run(_cmd_query(args))
    elif args.command == 'run':
        asyncio.run(_cmd_run(args))
    else:
        parser.error(f'Unknown command: {args.command}')


if __name__ == '__main__':
    main()
