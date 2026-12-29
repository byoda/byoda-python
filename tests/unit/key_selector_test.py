"""Selector validation and the array storage compatibility path."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import orjson

from byoda.datamodel.dataaccessright import ServiceDataAccessRight
from byoda.datamodel.datafilter import DataFilterSet
from byoda.datamodel.origin import Origin
from byoda.datamodel.schema import Schema
from byoda.datamodel.selector import Selector, SelectorKind
from byoda.datamodel.sqltable import ArraySqlTable
from byoda.datatypes import DataOperationType, IdType
from byoda.storage.sqlite import SqliteStorage
from byoda.util.paths import Paths


class TestKeySelector(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        contract = orjson.loads(
            Path('tests/collateral/upsert-test.json').read_bytes()
        )
        self.classes = Schema(contract, verify_signatures=False).get_data_classes(
            with_pubsub=False
        )
        self.key = {'target_type': 'member', 'target_id': str(uuid4())}

    async def test_service_right_requires_service_id_type(self) -> None:
        service_id = 16384
        membership = SimpleNamespace(service_id=service_id)
        account = SimpleNamespace(get_membership=AsyncMock(return_value=membership))
        right = ServiceDataAccessRight('update')
        with patch('byoda.config.server', SimpleNamespace(account=account)):
            for id_type, expected in ((IdType.MEMBER, False), (IdType.SERVICE, True)):
                with self.subTest(id_type=id_type):
                    auth = SimpleNamespace(id_type=id_type, service_id=service_id)
                    allowed = await right.authorize(
                        auth, service_id, DataOperationType.UPDATE, 0
                    )
                    self.assertIs(allowed, expected)

    def test_key_selector_validation(self) -> None:
        votes = self.classes['test_votes_received']
        uppercase = self.key | {'target_id': self.key['target_id'].upper()}
        selector = Selector.from_key(votes, uppercase, caller_is_member=False)
        self.assertEqual(selector.kind, SelectorKind.KEY)
        self.assertEqual(selector.key, self.key)
        self.assertIsNone(selector.key_origin)

        origin = {'id_type': IdType.SERVICE.value, 'id': '0016384'}
        selector = Selector.from_key(votes, uppercase | origin, caller_is_member=True)
        self.assertEqual(selector.key, self.key)
        self.assertEqual(selector.key_origin, Origin(IdType.SERVICE, '16384'))

        for key, is_member in (
            ({'target_id': self.key['target_id']}, False),
            (self.key | {'score': 1}, False),
            (self.key | {'target_id': None}, False),
            (self.key | origin, False),
            (self.key, True),
            (self.key | origin | {'id': None}, True),
        ):
            with self.subTest(key=key, caller_is_member=is_member):
                with self.assertRaises(ValueError):
                    Selector.from_key(votes, key, caller_is_member=is_member)

        with self.assertRaises(ValueError):
            Selector.from_key(self.classes['network_invites'], self.key, True)
        with self.assertRaises(ValueError):
            Selector.from_key(self.classes['test_votes'], self.key | origin, True)

    async def test_bare_filter_set_still_accepted(self) -> None:
        root = self.enterContext(TemporaryDirectory(prefix='byoda-key-selector-'))
        store = SqliteStorage(
            Paths(root_directory=root, network='test.net', account='pod')
        )
        member_id = uuid4()
        store.member_db_files[member_id] = f'{root}/member.db'
        table = ArraySqlTable(self.classes['test_votes'], store, member_id)
        await table.create()
        data = self.key | {'voter': str(member_id), 'relation': 'like', 'score': 1}
        appended = await table.append(data, 'before', member_id, IdType.MEMBER, None)
        filters = DataFilterSet({'relation': {'eq': 'like'}})
        changes = await table.update(
            {'target_id': str(uuid4()), 'score': None, 'relation': 'dislike'},
            filters,
        )
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].old, appended.new)
        self.assertEqual(changes[0].new, data | {'relation': 'dislike'})
        self.assertEqual(changes[0].rowid, appended.rowid)
        self.assertEqual(changes[0].old_meta, appended.new_meta)
        self.assertEqual(changes[0].new_meta.origin, appended.new_meta.origin)
        self.assertEqual(await table.delete(filters), [])
        deleted = await table.delete(DataFilterSet({'relation': {'eq': 'dislike'}}))
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0].old, changes[0].new)
        self.assertEqual(deleted[0].old_meta, changes[0].new_meta)
        self.assertIsNone(deleted[0].new)
        self.assertIsNone(deleted[0].new_meta)
