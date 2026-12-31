#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube pod workers.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import re
import unittest

from contextlib import ExitStack
from datetime import datetime
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch
from uuid import UUID

from byoda import config
from byoda.datatypes import IdType
from byoda.models.data_api_models import Asset
from byoda.models.data_api_models import Channel
from byoda.util.updates_listener import UpdateListenerMember
from byoda.util.updates_listener import UpdateListenerService

from byotubesvr import channel_refresh_worker
from byotubesvr import refresh_worker
from byotubesvr import updates_worker
from byotubesvr.catalogue.detail import DetailUnavailable
from byotubesvr.catalogue.detail import pod_channel_cache_key
from byotubesvr.catalogue.identity import pod_doc_id
from byotubesvr.catalogue.identity import pod_source_key
from byotubesvr.catalogue.pod_mapper import pod_node_to_row
from byotubesvr.catalogue.row import IndexRow
from byotubesvr.catalogue.row import SourceTable
from byotubesvr.catalogue.write_queue import WriteOp
from byotubesvr.catalogue.write_queue import WriteRequest

MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
ASSET_A: UUID = UUID('22222222-2222-2222-2222-222222222222')
ASSET_B: UUID = UUID('33333333-3333-3333-3333-333333333333')
ASSET_C: UUID = UUID('44444444-4444-4444-4444-444444444444')
CHANNEL_ID: UUID = UUID('55555555-5555-5555-5555-555555555555')
CHANNEL_ID_B: UUID = UUID('66666666-6666-6666-6666-666666666666')
CHANNEL_ID_C: UUID = UUID('77777777-7777-7777-7777-777777777777')
VIDEO_ID: str = 'dQw4w9WgXcQ'

_METRICS: dict = {}


def make_node(
    asset_id: UUID = ASSET_A,
    ingest_status: str = 'published',
) -> dict:
    return {
        'asset_id': str(asset_id),
        'asset_type': 'video',
        'created_timestamp': '2024-01-01T00:00:00Z',
        'published_timestamp': '2024-01-02T03:04:05Z',
        'title': 'Pod video',
        'publisher_channel': 'Pod channel',
        'publisher_asset_id': VIDEO_ID,
        'channel_id': str(CHANNEL_ID),
        'publisher_channel_id': 'UC22BdTgxefuvUivrjesETjg',
        'publisher_views': 42,
        'publisher_likes': 7,
        'duration': 63.5,
        'categories': ['Music', 'News'],
        'locale': 'en',
        'is_family_safe': True,
        'age_restricted': False,
        'screen_orientation_horizontal': False,
        'video_thumbnails': [
            {'url': 'https://cdn/a.jpg', 'width': 120, 'height': 90},
            {'url': 'https://cdn/b.jpg', 'width': 640, 'height': 360},
        ],
        'asset_url': 'https://pod.example/asset.mp4',
        'ingest_status': ingest_status,
    }


def make_service():
    queue = Mock()
    queue.put = AsyncMock()
    categories = Mock()
    categories.ids_for = AsyncMock(return_value=[3, 7])
    service = UpdateListenerService(
        'public_assets', 16384, MEMBER_ID, 'byoda.net',
        tls_secret=Mock(), queue=queue, categories=categories,
    )
    return service, queue, categories


def make_edge(node: dict):
    return SimpleNamespace(
        node=node, origin_id=str(MEMBER_ID), origin_id_type=IdType.MEMBER,
        cursor='c0'
    )


class ReadOnlyMemberDb:
    def __init__(self, members: list[UUID]) -> None:
        self.members = members
        self.calls: list[str] = []

    async def get_members(self) -> list[UUID]:
        self.calls.append('get_members')
        return list(self.members)

    async def get_next(self, *args, **kwargs):
        raise AssertionError('get_next must not be called')

    async def add_member(self, *args, **kwargs):
        raise AssertionError('add_member must not be called')

    async def add_meta(self, *args, **kwargs):
        raise AssertionError('add_meta must not be called')

    async def get_meta(self, *args, **kwargs):
        raise AssertionError('get_meta must not be called')

    async def set_data(self, *args, **kwargs):
        raise AssertionError('set_data must not be called')

    async def delete_meta(self, *args, **kwargs):
        raise AssertionError('delete_meta must not be called')


class TrackingDict(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.accessed: list[str] = []

    def __getitem__(self, key):
        self.accessed.append(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.accessed.append(key)
        return super().get(key, default)


class FakeCache:
    def __init__(self) -> None:
        self.set_calls: list[tuple[str, object, int | None]] = []

    async def set(self, key, value, ex=None):
        self.set_calls.append((key, value, ex))
        return True

    async def delete(self, *args, **kwargs):
        raise AssertionError('delete must not be called')


class ByotubePodWorkersTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        config.metrics = _METRICS
        updates_worker.setup_exporter_metrics()

    def setUp(self) -> None:
        config.metrics = _METRICS

    async def test_service_listener_without_creator(self) -> None:
        service, queue, _ = make_service()
        node = make_node()
        self.assertNotIn('creator', node)
        self.assertTrue(service._should_store_update(node))

        result = await service._process_asset_edge(
            make_edge(node), {}, {}
        )

        self.assertTrue(result)
        queue.put.assert_awaited_once()
        request: WriteRequest = queue.put.await_args.args[0]
        self.assertEqual(request.op, WriteOp.POD_UPSERT)
        self.assertIsNotNone(request.row)
        row: IndexRow = request.row
        self.assertEqual(row.asset_id, str(ASSET_A))
        self.assertEqual(row.source_key, pod_source_key(MEMBER_ID, ASSET_A))
        self.assertEqual(row.origin, str(MEMBER_ID))
        self.assertEqual(row.title, 'Pod video')
        self.assertEqual(row.is_short, True)
        self.assertEqual(row.view_count, 42)

    async def test_service_listener_unavailable_enqueued(self) -> None:
        service, queue, _ = make_service()
        node = make_node(ingest_status='unavailable')
        self.assertTrue(service._should_store_update(node))

        result = await service._process_asset_edge(
            make_edge(node), {}, {}
        )

        self.assertTrue(result)
        queue.put.assert_awaited_once()
        request: WriteRequest = queue.put.await_args.args[0]
        self.assertEqual(request.op, WriteOp.POD_UNAVAILABLE)
        self.assertEqual(request.member_id, MEMBER_ID)
        self.assertEqual(request.asset_id, ASSET_A)
        self.assertIsNotNone(request.version_ts)
        self.assertGreater(request.version_ts, 0)
        self.assertIsNone(request.row)

    async def test_member_listener_unchanged(self) -> None:
        listener = object.__new__(UpdateListenerMember)
        listener.annotations = []
        listener.remote_member_id = MEMBER_ID
        listener.log_extra = {'remote_member_id': MEMBER_ID}
        listener.max_asset_age = 0
        listener.store_asset_in_cache = AsyncMock()

        node = {'creator': 'a creator', 'ingest_status': 'unavailable'}
        self.assertFalse(listener._should_store_update(node))

        result = await listener._process_asset_edge(
            make_edge(node), {}, {}
        )

        self.assertFalse(result)
        listener.store_asset_in_cache.assert_not_awaited()

    async def test_discovery_read_only(self) -> None:
        member_db = ReadOnlyMemberDb([MEMBER_ID])
        queue = Mock()
        categories = Mock()
        service = Mock()
        service.service_id = 16384
        service.network = Mock()
        service.network.name = 'byoda.net'
        service.tls_secret = Mock()
        task_group = Mock()

        listener = Mock()
        listener.get_all_data = AsyncMock(return_value=0)
        fake_listener_cls = Mock()
        fake_listener_cls.setup = AsyncMock(return_value=listener)

        with patch.object(
            updates_worker, 'UpdateListenerService', fake_listener_cls
        ):
            await updates_worker.reconcile_member_listeners(
                member_db, {}, service, 'public_assets',
                queue, categories, task_group, {}
            )

        self.assertEqual(member_db.calls, ['get_members'])
        fake_listener_cls.setup.assert_awaited_once()
        # The initial sync runs in the listener's own task
        listener.get_all_data.assert_not_awaited()
        task_group.start_soon.assert_called_once()

    async def test_failing_pod_listener_is_contained(self) -> None:
        listener = Mock()
        listener.get_all_data = AsyncMock(
            side_effect=RuntimeError('pod down')
        )
        listener.get_updates = AsyncMock()
        scope = updates_worker.CancelScope()
        members_seen: dict = {MEMBER_ID: listener}
        cancel_scopes: dict = {MEMBER_ID: scope}

        await updates_worker._run_listener(
            listener, scope, MEMBER_ID, members_seen, cancel_scopes
        )

        listener.get_updates.assert_not_awaited()
        self.assertEqual(members_seen, {})
        self.assertEqual(cancel_scopes, {})

    async def test_workers_never_write_manticore(self) -> None:
        with patch(
            'byotubesvr.catalogue.writer.CatalogueWriter.__init__',
            side_effect=AssertionError('writer constructed'),
        ):
            member_db = ReadOnlyMemberDb([])
            service = Mock()
            service.service_id = 16384
            await updates_worker.reconcile_member_listeners(
                member_db, {}, service, 'public_assets',
                Mock(), Mock(), Mock(), {}
            )

            queue = Mock()
            queue.put = AsyncMock()
            with patch.object(
                refresh_worker,
                'due_pod_rows_query',
                AsyncMock(return_value=[]),
            ):
                await refresh_worker.refresh_cycle(
                    Mock(), queue, Mock(), Mock(), {}
                )

            mc = SimpleNamespace(
                sql=AsyncMock(return_value=[{'data': []}])
            )
            cache = Mock()
            cache.set = AsyncMock()
            await channel_refresh_worker.channel_refresh_cycle(
                mc, cache, Mock()
            )

        root: Path = Path(__file__).resolve().parents[2] / 'byotubesvr'
        pattern = re.compile(
            r'CatalogueWriter|\.replace\(|update_flags'
        )
        for path in sorted(root.glob('*_worker.py')):
            match = pattern.search(path.read_text())
            self.assertIsNone(match, f'{path.name} matched {match}')

    async def _check_setup_without_old_keys(self, module) -> None:
        keys = TrackingDict({
            'root_dir': '/tmp/byoda-no-such-dir',
            'private_key_password': 'password',
            'service_id': 16384,
            'member_cache': 'redis://127.0.0.1:1/0',
            'dragonfly_store_url': 'redis://127.0.0.1:1/0',
            'dragonfly_cache_url': 'redis://127.0.0.1:1/0',
            'manticore_url': 'http://127.0.0.1:1',
            'archive_dir': '/tmp/no-such-archive',
        })
        fake_config = SimpleNamespace(
            server_config=keys,
            app_config={'debug': False},
            debug=False,
            loglevel='INFO',
            logfile=None,
            listen_port=None,
        )
        fake_service = Mock()
        fake_service.service_id = 16384
        fake_service.network = Mock()
        fake_service.network.name = 'byoda.net'
        fake_service.tls_secret = Mock()
        fake_service.paths = Mock()
        fake_service.paths.service_file_exists = AsyncMock(
            return_value=True
        )
        fake_service.schema = Mock()
        fake_service.download_schema = AsyncMock()

        fake_server = Mock()
        fake_server.service = fake_service
        fake_server.member_db = Mock()
        fake_server.load_network_secrets = AsyncMock()
        fake_server.load_secrets = AsyncMock()
        fake_server.load_schema = AsyncMock()

        queue = Mock()
        categories = Mock()
        manticore = Mock()
        cache = Mock()

        fake_wq_cls = SimpleNamespace(
            setup=AsyncMock(return_value=queue)
        )
        fake_cat_cls = SimpleNamespace(
            setup=AsyncMock(return_value=categories)
        )
        fake_mc_cls = SimpleNamespace(
            setup=AsyncMock(return_value=manticore)
        )
        fake_ss_cls = SimpleNamespace(
            setup=AsyncMock(return_value=fake_server)
        )
        fake_redis_cls = SimpleNamespace(
            from_url=Mock(return_value=cache)
        )
        fake_logger_cls = SimpleNamespace(
            getLogger=Mock(return_value=Mock())
        )

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    module, 'ServerConfig', return_value=fake_config
                )
            )
            stack.enter_context(
                patch.object(module, 'Network', return_value=Mock())
            )
            stack.enter_context(
                patch.object(module, 'Paths', return_value=Mock())
            )
            stack.enter_context(
                patch.object(module, 'ServiceServer', fake_ss_cls)
            )
            stack.enter_context(
                patch.object(module, 'FileStorage', return_value=Mock())
            )
            stack.enter_context(
                patch.object(module, 'ByodaLogger', fake_logger_cls)
            )
            stack.enter_context(
                patch.object(module, 'start_http_server')
            )
            stack.enter_context(
                patch.object(module, 'setup_exporter_metrics')
            )
            if hasattr(module, 'WriteQueue'):
                stack.enter_context(
                    patch.object(module, 'WriteQueue', fake_wq_cls)
                )
            if hasattr(module, 'CategoryDictionary'):
                stack.enter_context(
                    patch.object(
                        module, 'CategoryDictionary', fake_cat_cls
                    )
                )
            if hasattr(module, 'ManticoreClient'):
                stack.enter_context(
                    patch.object(module, 'ManticoreClient', fake_mc_cls)
                )
            if hasattr(module, 'Redis'):
                stack.enter_context(
                    patch.object(module, 'Redis', fake_redis_cls)
                )
            result = await module.setup_server()

        if isinstance(result, tuple):
            _, server = result
        else:
            server = result

        old_prefixes = ('asset_cache', 'channel_cache', 'lite_store')
        bad_keys = [
            key for key in keys.accessed
            if key.startswith(old_prefixes)
        ]
        self.assertEqual(bad_keys, [])
        if hasattr(module, 'WriteQueue'):
            self.assertIs(server.write_queue, queue)
            self.assertIs(server.category_dictionary, categories)
        if hasattr(module, 'ManticoreClient'):
            self.assertIs(server.manticore, manticore)
        if hasattr(module, 'Redis'):
            self.assertIs(server.cache, cache)

    async def test_workers_start_without_old_keys(self) -> None:
        for module in (
            updates_worker, refresh_worker, channel_refresh_worker
        ):
            await self._check_setup_without_old_keys(module)

    async def test_refresh_outcomes(self) -> None:
        rows: list[IndexRow] = [
            IndexRow(
                doc_id=1, origin=str(MEMBER_ID),
                asset_id=str(ASSET_A), source_table='pod',
            ),
            IndexRow(
                doc_id=2, origin=str(MEMBER_ID),
                asset_id=str(ASSET_B), source_table='pod',
            ),
            IndexRow(
                doc_id=3, origin=str(MEMBER_ID),
                asset_id=str(ASSET_C), source_table='pod',
            ),
        ]
        asset = Asset(
            created_timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            asset_id=ASSET_A,
            asset_type='video',
            title='Pod video',
            publisher_channel='Pod channel',
            publisher_asset_id=VIDEO_ID,
            channel_id=CHANNEL_ID,
            published_timestamp=datetime(
                2024, 1, 2, tzinfo=timezone.utc
            ),
            publisher_views=10,
        )
        queue = Mock()
        queue.put = AsyncMock()
        categories = Mock()
        categories.ids_for = AsyncMock(return_value=[])
        fixed_ms: int = 1_700_000_000_000

        with patch.object(
            refresh_worker,
            'due_pod_rows_query',
            AsyncMock(return_value=rows),
        ) as due_mock, patch.object(
            refresh_worker,
            'query_pod_asset',
            AsyncMock(
                side_effect=[asset, None, DetailUnavailable('down')]
            ),
        ), patch.object(
            refresh_worker, '_now_ms', return_value=fixed_ms
        ):
            sent: int = await refresh_worker.refresh_cycle(
                Mock(), queue, categories, Mock(), {}
            )

        self.assertEqual(sent, 3)
        due_mock.assert_awaited_once()
        requests = [
            call.args[0] for call in queue.put.await_args_list
        ]
        self.assertEqual(
            [req.op for req in requests],
            [
                WriteOp.POD_REFRESH_OK,
                WriteOp.POD_REMOVED,
                WriteOp.POD_REFRESH_FAILED,
            ],
        )
        self.assertEqual(requests[0].member_id, MEMBER_ID)
        self.assertEqual(requests[0].asset_id, ASSET_A)
        self.assertEqual(requests[0].row.version_ts, fixed_ms)
        self.assertEqual(requests[1].asset_id, ASSET_B)
        self.assertEqual(requests[2].asset_id, ASSET_C)

    async def test_pod_node_to_row(self) -> None:
        categories = Mock()
        categories.ids_for = AsyncMock(return_value=[5])
        node = make_node()
        now_ms: int = 1_234_567

        row: IndexRow = await pod_node_to_row(
            MEMBER_ID, node, categories, now_ms
        )

        self.assertEqual(
            row.doc_id, pod_doc_id(MEMBER_ID, ASSET_A, 0)
        )
        self.assertEqual(row.source_table, SourceTable.POD.value)
        self.assertEqual(
            row.source_key, pod_source_key(MEMBER_ID, ASSET_A)
        )
        self.assertEqual(row.asset_id, str(ASSET_A))
        self.assertEqual(row.origin, str(MEMBER_ID))
        self.assertEqual(row.publisher_asset_id, VIDEO_ID)
        self.assertEqual(row.channel_name, 'Pod channel')
        self.assertEqual(row.title, 'Pod video')
        self.assertEqual(row.publisher_channel_id,
                         'UC22BdTgxefuvUivrjesETjg')
        self.assertEqual(row.channel_id, str(CHANNEL_ID))
        self.assertEqual(row.view_count, 42)
        self.assertEqual(row.like_count, 7)
        self.assertAlmostEqual(row.duration, 63.5)
        self.assertTrue(row.is_short)
        self.assertEqual(row.category_ids, [5])
        self.assertEqual(row.locale, 'en')
        self.assertEqual(row.is_family_safe, 1)
        self.assertEqual(row.age_restricted, 0)
        self.assertEqual(row.thumbnail_url, 'https://cdn/b.jpg')
        self.assertEqual(row.asset_url, 'https://pod.example/asset.mp4')
        self.assertEqual(row.ingest_status, 'published')
        self.assertEqual(row.ingested_ts, now_ms)
        self.assertEqual(row.version_ts, now_ms)
        self.assertEqual(
            row.published_ts,
            int(datetime(
                2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc
            ).timestamp() * 1000),
        )
        categories.ids_for.assert_awaited_once_with(['Music', 'News'])

        # Fallback to created_timestamp, missing orientation is not short
        minimal: dict = {
            'asset_id': str(ASSET_B),
            'created_timestamp': datetime(
                2024, 1, 3, tzinfo=timezone.utc
            ),
            'title': 'Minimal',
        }
        minimal_row = await pod_node_to_row(
            MEMBER_ID, minimal, categories, now_ms
        )
        self.assertFalse(minimal_row.is_short)
        self.assertEqual(
            minimal_row.published_ts,
            int(datetime(
                2024, 1, 3, tzinfo=timezone.utc
            ).timestamp() * 1000),
        )
        self.assertEqual(minimal_row.is_family_safe, -1)
        self.assertEqual(minimal_row.age_restricted, -1)
        self.assertEqual(minimal_row.thumbnail_url, '')
        self.assertEqual(minimal_row.channel_id, '')
        self.assertEqual(minimal_row.origin, str(MEMBER_ID))

    async def test_channel_refresh_writes_cache_only(self) -> None:
        channel = Channel(
            channel_id=CHANNEL_ID,
            title='Pod channel',
            publisher_channel_id='UC22BdTgxefuvUivrjesETjg',
        )
        rows = [
            {'origin': str(MEMBER_ID), 'channel_id': str(CHANNEL_ID)},
            {'origin': str(MEMBER_ID), 'channel_id': str(CHANNEL_ID)},
            {'origin': str(MEMBER_ID), 'channel_id': str(CHANNEL_ID_B)},
            {'origin': str(MEMBER_ID), 'channel_id': str(CHANNEL_ID_C)},
            {'origin': str(MEMBER_ID), 'channel_id': ''},
            {'origin': 'not-a-uuid', 'channel_id': 'not-a-uuid'},
        ]
        mc = SimpleNamespace(
            sql=AsyncMock(return_value=[{'data': rows}])
        )
        cache = FakeCache()
        tls_secret = Mock()

        with patch.object(
            channel_refresh_worker,
            'query_pod_channel',
            AsyncMock(
                side_effect=[
                    channel,
                    DetailUnavailable('down'),
                    None,
                ]
            ),
        ) as query_mock:
            refreshed = (
                await channel_refresh_worker.channel_refresh_cycle(
                    mc, cache, tls_secret
                )
            )

        self.assertEqual(refreshed, 1)
        mc.sql.assert_awaited_once()
        query: str = mc.sql.await_args.args[0]
        self.assertTrue(query.startswith('SELECT origin, channel_id'))
        self.assertIn('FROM pod_videos WHERE deleted=0', query)
        self.assertIn('LIMIT 10000', query)
        self.assertIn('OPTION max_matches=10000', query)
        self.assertEqual(
            query_mock.await_args_list[0].args,
            (MEMBER_ID, CHANNEL_ID, tls_secret),
        )
        self.assertEqual(query_mock.await_count, 3)
        self.assertEqual(
            cache.set_calls,
            [(
                pod_channel_cache_key(MEMBER_ID, CHANNEL_ID),
                channel.model_dump_json(),
                3600,
            )],
        )

    async def test_pod_version_ts_is_observe_time(self) -> None:
        fixed_ms: int = 1_700_000_000_000
        service, queue, _ = make_service()
        with patch(
            'byoda.util.updates_listener._now_ms',
            return_value=fixed_ms,
        ):
            await service.store_asset_in_cache(
                make_node(), str(MEMBER_ID), 'c0'
            )
            request: WriteRequest = queue.put.await_args.args[0]
            self.assertEqual(request.row.version_ts, fixed_ms)
            self.assertEqual(request.row.ingested_ts, fixed_ms)

            unavailable_node = make_node(ingest_status='unavailable')
            await service.store_asset_in_cache(
                unavailable_node, str(MEMBER_ID), 'c1'
            )
            unavailable_request = queue.put.await_args.args[0]
            self.assertEqual(
                unavailable_request.version_ts, fixed_ms
            )

        asset = Asset(
            created_timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            asset_id=ASSET_A,
            asset_type='video',
            title='Pod video',
        )
        row = IndexRow(
            doc_id=1, origin=str(MEMBER_ID),
            asset_id=str(ASSET_A), source_table='pod',
        )
        queue2 = Mock()
        queue2.put = AsyncMock()
        categories = Mock()
        categories.ids_for = AsyncMock(return_value=[])
        with patch.object(
            refresh_worker,
            'due_pod_rows_query',
            AsyncMock(return_value=[row]),
        ), patch.object(
            refresh_worker,
            'query_pod_asset',
            AsyncMock(return_value=asset),
        ), patch.object(
            refresh_worker, '_now_ms', return_value=fixed_ms
        ):
            await refresh_worker.refresh_cycle(
                Mock(), queue2, categories, Mock(), {}
            )
        refresh_request: WriteRequest = queue2.put.await_args.args[0]
        self.assertEqual(refresh_request.op, WriteOp.POD_REFRESH_OK)
        self.assertEqual(refresh_request.row.version_ts, fixed_ms)


if __name__ == '__main__':
    unittest.main()
