'''
Test cases for Memberdata class

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import sys
import unittest
from unittest.mock import AsyncMock, call
from uuid import uuid4

from logging import Logger
from logging import getLogger

from byoda.datacache.counter_cache import CounterCache
from byoda.datamodel.memberdata import MemberData
from byoda.datamodel.table import RowChange

from byoda.util.logger import Logger as ByodaLogger


TEST_DIR = '/tmp/byoda-tests/kv_sqlite'

_LOGGER: Logger = getLogger(__name__)


class Field:
    def __init__(self, name: str, is_counter: bool) -> None:
        self.name: str = name
        self.is_counter: bool = is_counter


class DataClass:
    def __init__(self, name: str, fields: dict, referenced_class) -> None:
        self.name: str = name
        self.fields: dict = fields
        self.referenced_class: any = referenced_class


class TestAccountManager(unittest.TestCase):

    def test_cache_keys(self) -> None:
        _LOGGER.debug('test_cache_keys')
        test_data: dict[str, int] = {'a': 1, 'b': 2, 'c': 3}
        field_data: dict[str, Field] = {
            'a': Field('a', True),
            'b': Field('b', True),
            'c': Field('c', True),
            'd': Field('d', False)
        }
        referenced_class = DataClass(
            'blah', field_data, None
        )

        filter_data = DataClass(
            'gaap', field_data, referenced_class
        )
        keys: set[str] = MemberData._get_counter_key_permutations(
            filter_data, test_data
        )
        self.assertEqual(
            keys,
            set(
                [
                    'gaap',
                    'gaap_a=1',
                    'gaap_a=1_b=2',
                    'gaap_a=1_c=3',
                    'gaap_a=1_b=2_c=3',
                    'gaap_b=2',
                    'gaap_c=3',
                    'gaap_b=2_c=3',
                ]
            )
        )

        counter_filter: dict[str, int] = {
            'a': 1,
            'b': 2,
        }
        keys = MemberData._get_counter_key_permutations(
            filter_data, counter_filter
        )
        self.assertEqual(
            keys,
            set(
                [
                    'gaap',
                    'gaap_a=1',
                    'gaap_a=1_b=2',
                    'gaap_b=2',
                ]
            )
        )


    def test_counter_keys_sorted(self):
        fields = {
            'target_id': Field('target_id', True),
            'relation': Field('relation', True),
        }
        votes = DataClass('test_votes', {}, DataClass('vote', fields, None))
        data = {'target_id': uuid4(), 'relation': 'like'}

        keys = MemberData._get_counter_key_permutations(votes, data)
        self.assertEqual(keys, {
            'test_votes', 'test_votes_relation=like',
            f"test_votes_target_id={data['target_id']}",
            CounterCache.get_key_name('test_votes', data),
        })


class TestCounterChanges(unittest.IsolatedAsyncioTestCase):
    async def test_counter_keys_diff_like_to_dislike(self):
        fields = {'relation': Field('relation', True)}
        votes = DataClass('test_votes', {}, DataClass('vote', fields, None))
        change = RowChange(1, {'relation': 'like'}, {'relation': 'dislike'},
                           None, None)
        cache = AsyncMock(spec=CounterCache)
        cache.update.return_value = 1

        keys = await MemberData._apply_counter_changes(
            [change], votes, cache, None,
        )
        self.assertEqual(keys, {
            'test_votes_relation=like', 'test_votes_relation=dislike',
        })
        self.assertCountEqual(cache.update.await_args_list, [
            call('test_votes_relation=like', -1),
            call('test_votes_relation=dislike', 1),
        ])


if __name__ == '__main__':
    _LOGGER: Logger = ByodaLogger.getLogger(
        sys.argv[0], debug=True, json_out=False
    )

    unittest.main()
