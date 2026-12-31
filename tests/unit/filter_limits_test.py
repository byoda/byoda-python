#!/usr/bin/env python3

'''
Test cases for the limits on filters and page sizes, which stop callers of
the Data APIs from keeping the pod busy

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import re
import unittest

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import product
from time import perf_counter
from typing import Self
from uuid import UUID

from pydantic import ValidationError

from byoda.datamodel.datafilter import DataFilter
from byoda.datamodel.datafilter import DataFilterSet
from byoda.datamodel.selector import Selector
from byoda.datamodel.sqltable import ArraySqlTable

from byoda.limits import MAX_PAGE_LENGTH
from byoda.limits import MAX_PATTERN_LENGTH
from byoda.limits import MAX_REGEX_QUERY_TIME

from byoda.models.data_api_models import DEFAULT_PAGE_LENGTH
from byoda.models.data_api_models import QueryModel
from byoda.models.data_api_models import UpdatesModel


def glob(pattern: str, data: str) -> bool:
    return DataFilter.create(
        'test', operator='glob', value=pattern
    ).compare(data)


class FakeStore:
    def __init__(self) -> None:
        self.timeouts: list[float | None] = []

    @staticmethod
    def get_named_placeholder(variable: str) -> str:
        return f':{variable}'

    @staticmethod
    def has_rowid() -> bool:
        return False

    async def execute(self, *_: object, timeout: float | None = None,
                      **kwargs: object) -> list:
        self.timeouts.append(timeout)
        return []

    @asynccontextmanager
    async def transaction(self, _: UUID) -> AsyncIterator[Self]:
        yield self


class TestGlob(unittest.TestCase):
    def test_many_wildcards_are_fast(self) -> None:
        start: float = perf_counter()
        self.assertFalse(glob('*a' * 100 + '*b', 'a' * 5000))
        self.assertTrue(glob('*a' * 100 + '*', 'a' * 5000))
        self.assertLess(perf_counter() - start, 1)

    def test_same_results_as_backtracking(self) -> None:
        texts: list[str] = [
            ''.join(chars) for size in range(6)
            for chars in product('ab', repeat=size)
        ]
        for size in range(5):
            for chars in product('ab*?', repeat=size):
                pattern: str = ''.join(chars)
                expected: re.Pattern = re.compile(
                    pattern.replace('*', '.*').replace('?', '.')
                )
                for text in texts:
                    self.assertEqual(
                        glob(pattern, text), bool(expected.fullmatch(text)),
                        (pattern, text)
                    )

    def test_special_characters(self) -> None:
        self.assertTrue(glob('a.b*(c)', 'a.b\n(c)'))
        self.assertFalse(glob('a.b', 'axb'))


class TestModels(unittest.TestCase):
    def test_pattern_length(self) -> None:
        for operator in ('regex', 'glob'):
            QueryModel(filter={'title': {operator: 'a' * MAX_PATTERN_LENGTH}})
            with self.assertRaises(ValidationError):
                QueryModel(filter={'$not': {
                    'title': {operator: 'a' * (MAX_PATTERN_LENGTH + 1)}
                }})

        # Limit is only for patterns
        QueryModel(filter={'title': {'eq': 'a' * (MAX_PATTERN_LENGTH + 1)}})

    def test_updates_filter(self) -> None:
        UpdatesModel(filter={'title': {'glob': 'a*'}})
        UpdatesModel(filter={'regex': {'eq': 'a'}})
        UpdatesModel()
        with self.assertRaises(ValidationError):
            UpdatesModel(filter={'title': {'regex': '(a+)+$'}})

    def test_page_length(self) -> None:
        self.assertEqual(QueryModel().first, DEFAULT_PAGE_LENGTH)
        self.assertEqual(QueryModel(first=None).first, DEFAULT_PAGE_LENGTH)
        self.assertEqual(
            QueryModel(first=MAX_PAGE_LENGTH).first, MAX_PAGE_LENGTH
        )
        for first in (-1, MAX_PAGE_LENGTH + 1):
            with self.assertRaises(ValidationError):
                QueryModel(first=first)


class TestSqlTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_only_for_regex(self) -> None:
        table: ArraySqlTable = object.__new__(ArraySqlTable)
        table.sql_store = FakeStore()
        table.storage_table_name = 'items'
        table.member_id = UUID(int=1)
        table.columns = {}
        table.key_columns = []
        table.cache_only = False

        regex: dict = {'title': {'regex': 'a'}}
        nested: dict = {'$and': [{'title': {'eq': 'a'}}, {'$not': regex}]}

        await table.query(DataFilterSet({'title': {'eq': 'a'}}), first=1)
        await table.query(first=1)
        await table.query(DataFilterSet(nested), first=1)
        await table.delete(DataFilterSet(regex))
        await table.update({}, Selector.from_filter(DataFilterSet(regex)))
        await table.delete(DataFilterSet({'title': {'eq': 'a'}}))

        self.assertEqual(
            table.sql_store.timeouts,
            [None, None] + 3 * [MAX_REGEX_QUERY_TIME] + [None]
        )


if __name__ == '__main__':
    unittest.main()
