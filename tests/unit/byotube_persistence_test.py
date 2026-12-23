#!/usr/bin/env python3
'''
Persistence test for the durable data classes in dragonfly-store.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import asyncio
import unittest

from contextlib import suppress
from uuid import UUID

from redis.asyncio import Redis

from byoda.storage.message_queue import Queue
from byoda.storage.message_queue import QueueMessage
from byotubesvr.catalogue.backfill import done_key
from byotubesvr.catalogue.backfill import progress_key
from byotubesvr.catalogue.identity import ORIGIN_SCRAPE_EXCHANGE
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.categories import CategoryDictionary
from byotubesvr.catalogue.shortcuts import ChannelShortcuts
from byotubesvr.catalogue.shortcuts import shortcut_value_scrape
from byotubesvr.catalogue.write_queue import WriteOp
from byotubesvr.catalogue.write_queue import WriteQueue
from byotubesvr.catalogue.write_queue import WriteRequest
from byotubesvr.database.asset_reaction_store import AssetReactionStore
from byotubesvr.database.network_link_store import NetworkLinkStore
from byotubesvr.database.settings_store import SettingsStore
from byotubesvr.models.lite_api_models import AssetReactionRequestModel

from tests.lib.dragonfly_server import dragonfly_store_url
from tests.lib.dragonfly_server import flush_dragonfly
from tests.lib.dragonfly_server import restart_dragonfly_store

LITE_ID: UUID = UUID('66666666-6666-6666-6666-666666666666')
MEMBER_ID: UUID = UUID('11111111-1111-1111-1111-111111111111')
REMOTE_MEMBER_ID: UUID = UUID('22222222-2222-2222-2222-222222222222')
ASSET_ID: UUID = UUID('33333333-3333-3333-3333-333333333333')
EMAIL_QUEUE: str = 'persistence-emails'
RUN_NAME: str = 'persistence-run'
ARCHIVE_NAME: str = 'archive.parquet'
DONE_ARCHIVE: str = 'done.parquet'


class ByotubePersistenceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        flush_dragonfly()

    async def test_store_restart_keeps_everything(self) -> None:
        url: str = dragonfly_store_url()

        store: Redis = Redis.from_url(url, decode_responses=True)
        shortcuts: ChannelShortcuts = ChannelShortcuts(store)
        shortcut_value: str = shortcut_value_scrape('UCpersist123')
        shortcut: str = await shortcuts.set(shortcut_value)

        link_store: NetworkLinkStore = NetworkLinkStore(url)
        network_link_id = await link_store.add_link(
            LITE_ID, REMOTE_MEMBER_ID, 'friend', {'channel-1'}
        )
        await link_store.close()

        reaction_store: AssetReactionStore = AssetReactionStore(url)
        reaction = AssetReactionRequestModel(
            member_id=ORIGIN_SCRAPE_EXCHANGE,
            asset_id=video_asset_id('dQw4w9WgXcQ'),
            asset_url='https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            asset_class='public_assets',
            relation='like',
        )
        await reaction_store.add_reaction(LITE_ID, reaction)
        await reaction_store.close()

        settings_store: SettingsStore = SettingsStore(url)
        await settings_store.set_member(
            LITE_ID, {'nick': 'persistent', 'show_external_assets': True}
        )
        await settings_store.close()

        email_queue: Queue = await Queue.setup(url)
        email: QueueMessage = QueueMessage(
            version=1,
            sender='svcserver',
            contents={'to': 'user@example.com', 'subject': 'welcome'},
        )
        await email_queue.push(EMAIL_QUEUE, email)
        await email_queue.close()

        categories: CategoryDictionary = await CategoryDictionary.setup(url)
        category_ids: list[int] = await categories.ids_for(['Music & More'])
        await categories.close()

        backfill_done: str = done_key(RUN_NAME)
        backfill_progress: str = progress_key(RUN_NAME)
        await store.sadd(backfill_done, DONE_ARCHIVE)
        await store.hset(backfill_progress, ARCHIVE_NAME, '4')

        write_queue: WriteQueue = await WriteQueue.setup(url)
        write_request: WriteRequest = WriteRequest(
            op=WriteOp.SCRAPE_LAZY_DELETE, video_id='dQw4w9WgXcQ'
        )
        await write_queue.put(write_request)
        await write_queue.close()
        await store.aclose()

        restart_dragonfly_store()

        store = Redis.from_url(url, decode_responses=True)
        link_store = NetworkLinkStore(url)
        reaction_store = AssetReactionStore(url)
        settings_store = SettingsStore(url)
        email_queue = await Queue.setup(url)
        categories = await CategoryDictionary.setup(url)
        write_queue = await WriteQueue.setup(url)

        try:
            shortcut_response = await ChannelShortcuts(store).get(shortcut)
            self.assertEqual(
                shortcut_response.publisher_channel_id, 'UCpersist123'
            )
            self.assertEqual(
                shortcut_response.origin, ORIGIN_SCRAPE_EXCHANGE
            )

            links = await link_store.get_links(
                LITE_ID, remote_member_id=REMOTE_MEMBER_ID
            )
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].network_link_id, network_link_id)
            self.assertEqual(links[0].relation, 'friend')
            self.assertEqual(links[0].annotations, {'channel-1'})

            stored_reaction = await reaction_store.get_reaction(
                LITE_ID, reaction.member_id, reaction.asset_id
            )
            self.assertEqual(stored_reaction.relation, 'like')
            self.assertEqual(
                stored_reaction.asset_id, reaction.asset_id
            )

            settings = await settings_store.get_member(LITE_ID)
            self.assertEqual(settings['nick'], 'persistent')
            self.assertEqual(int(settings['show_external_assets']), 1)

            stored_email: QueueMessage = await asyncio.wait_for(
                email_queue.bpop(EMAIL_QUEUE), timeout=2.0
            )
            self.assertEqual(stored_email.version, email.version)
            self.assertEqual(stored_email.sender, email.sender)
            self.assertEqual(stored_email.contents, email.contents)

            category_names = await categories.names_for(category_ids)
            self.assertEqual(category_names, ['Music & More'])
            self.assertEqual(
                await categories.id_for('music & more'), category_ids[0]
            )

            done_members = await store.smembers(backfill_done)
            self.assertEqual(set(done_members), {DONE_ARCHIVE})
            progress = await store.hget(backfill_progress, ARCHIVE_NAME)
            self.assertEqual(progress, '4')

            received: list[WriteRequest] = []
            handled: asyncio.Event = asyncio.Event()

            async def handler(req: WriteRequest) -> None:
                received.append(req)
                handled.set()

            task = asyncio.create_task(
                write_queue.consume(handler, 'persistence-consumer')
            )
            try:
                await asyncio.wait_for(handled.wait(), timeout=2.0)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

            self.assertEqual(len(received), 1)
            self.assertEqual(received[0], write_request)
        finally:
            await store.aclose()
            await link_store.close()
            await reaction_store.close()
            await settings_store.close()
            await email_queue.close()
            await categories.close()
            await write_queue.close()


class SettingsStoreDecodeTest(unittest.IsolatedAsyncioTestCase):
    async def test_settings_are_str_and_unchanged_detected(self) -> None:
        flush_dragonfly()
        store: SettingsStore = SettingsStore(dragonfly_store_url())
        try:
            self.assertTrue(
                await store.set_member(LITE_ID, {'nick': 'a'})
            )
            # Writing the same value again is not a change
            self.assertFalse(
                await store.set_member(LITE_ID, {'nick': 'a'})
            )
            settings: dict = await store.get_member(LITE_ID)
            self.assertEqual(settings, {'nick': 'a'})
        finally:
            await store.close()


if __name__ == '__main__':
    unittest.main()
