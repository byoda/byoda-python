#!/usr/bin/env python3
'''
Unit tests for the contract v3 asset and channel models.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

import orjson

from byoda.models.data_api_models import Asset
from byoda.models.data_api_models import Channel

BYOTUBE_CONTRACT: str = 'tests/collateral/byotube.json'


class ByotubeModelsV3Test(unittest.TestCase):
    def setUp(self) -> None:
        with open(BYOTUBE_CONTRACT, 'rb') as file_desc:
            contract: dict = orjson.loads(file_desc.read())
        self.defs: dict = contract['jsonschema']['$defs']

    def test_asset_fields_match_contract(self) -> None:
        properties: set[str] = set(
            self.defs['asset']['properties'].keys()
        )
        self.assertEqual(set(Asset.model_fields), properties)

    def test_channel_fields_match_contract(self) -> None:
        properties: set[str] = set(
            self.defs['channel']['properties'].keys()
        )
        self.assertEqual(set(Channel.model_fields), properties)

    def test_old_names_gone(self) -> None:
        old_names: tuple[str, ...] = (
            'creator',
            'creator_thumbnail',
            'thirdparty_platform_followers',
        )
        for model in (Asset, Channel):
            for name in old_names:
                self.assertNotIn(name, model.model_fields)


if __name__ == '__main__':
    unittest.main()
