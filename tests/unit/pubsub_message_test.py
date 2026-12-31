"""Round-trip the PubSub wire format for committed row changes."""

from pathlib import Path
import unittest
from uuid import uuid4

import orjson

from byoda.datamodel.origin import Origin
from byoda.datamodel.pubsub_message import (
    PubSubDataAppendMessage, PubSubDataDeleteMessage, PubSubDataMessage,
    PubSubDataMutateMessage, PubSubMessage,
)
from byoda.datamodel.schema import Schema
from byoda.datamodel.table import RowChange, RowMeta
from byoda.datatypes import IdType, PubSubMessageAction


class TestPubSubMessage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        contract = orjson.loads(
            Path('tests/collateral/upsert-test.json').read_bytes()
        )
        cls.schema = Schema(contract, verify_signatures=False)
        cls.data_class = cls.schema.get_data_classes(
            with_pubsub=False
        )['test_votes_received']

    def setUp(self):
        self.target = str(uuid4())
        self.origin = Origin(IdType.MEMBER, str(uuid4()))
        self.old = {
            'target_type': 'member', 'target_id': self.target,
            'voter': self.origin.id, 'relation': 'like', 'score': 1,
        }
        self.new = self.old | {'relation': 'dislike', 'score': 2}
        self.old_meta = RowMeta(self.origin, 'old', 'source_votes')
        self.new_meta = RowMeta(self.origin, 'new', 'source_votes')

    def test_mutate_node_round_trip(self):
        message = PubSubDataMutateMessage.create(
            self.new, self.data_class, None, self.origin.id,
            self.origin.id_type, cursor='new',
        )
        wire = message.to_bytes()
        self.assertEqual(orjson.loads(wire)['node'], self.new)
        parsed = PubSubMessage.parse(wire, self.schema)
        self.assertIsInstance(parsed, PubSubDataMutateMessage)
        self.assertEqual(parsed.class_name, self.data_class.name)
        self.assertEqual(parsed.node['score'], 2)

    def test_from_change_actions(self):
        key = {'target_type': 'member', 'target_id': self.target}
        cases = (
            (RowChange(1, None, self.new, None, self.new_meta),
             PubSubDataAppendMessage, PubSubMessageAction.APPEND, self.new,
             self.new_meta),
            (RowChange(1, self.old, self.new, self.old_meta, self.new_meta),
             PubSubDataMutateMessage, PubSubMessageAction.MUTATE, self.new,
             self.new_meta),
            (RowChange(1, self.old, None, self.old_meta, None),
             PubSubDataDeleteMessage, PubSubMessageAction.DELETE, self.old,
             self.old_meta),
        )
        for change, message_type, action, node, meta in cases:
            with self.subTest(action=action):
                message = PubSubDataMessage.from_change(
                    change, self.data_class
                )
                self.assertIsInstance(message, message_type)
                wire = message.to_bytes()
                self.assertEqual(orjson.loads(wire)['node'], node)
                parsed = PubSubMessage.parse(wire, self.schema)
                self.assertEqual(parsed.action, action)
                self.assertEqual(parsed.origin, meta.origin)
                self.assertEqual(parsed.cursor, meta.cursor)
                self.assertEqual(
                    parsed.origin_class_name, meta.origin_class_name
                )
                self.assertEqual(parsed.key, key)
                self.assertEqual(parsed.node['relation'], node['relation'])
                if change.created:
                    self.assertIsNone(parsed.old_counters)

    def test_service_origin_parses(self):
        origin = Origin(IdType.SERVICE, '16384')
        data = self.new | {'target_type': 'service', 'target_id': '16384'}
        message = PubSubDataMessage.from_change(
            RowChange(1, None, data, None, RowMeta(origin, 'new', None)),
            self.data_class,
        )
        parsed = PubSubMessage.parse(message.to_bytes(), self.schema)
        self.assertEqual(parsed.origin, origin)
        self.assertEqual(parsed.origin_id, '16384')
        self.assertEqual(parsed.node['target_id'], '16384')

    def test_old_counters_carried(self):
        for new, new_meta in ((self.new, self.new_meta), (None, None)):
            with self.subTest(new=new):
                message = PubSubDataMessage.from_change(
                    RowChange(1, self.old, new, self.old_meta, new_meta),
                    self.data_class,
                )
                parsed = PubSubMessage.parse(message.to_bytes(), self.schema)
                self.assertEqual(
                    parsed.old_counters,
                    {'target_id': self.target, 'relation': 'like'},
                )
