#!/usr/bin/env python3

'''
Checks on the fields of the BYO.Tube service contract and the mappings
of imported YouTube videos to the fields of the contract

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import unittest

import orjson

from byoda.datamodel.schema import Schema

from byoda.data_import.youtube_video import YouTubeVideo
from byoda.data_import.scrape_exchange_youtube import video_from_payload

BYOTUBE_CONTRACT: str = 'tests/collateral/byotube.json'

# Caption tracks are stored as an array of video_caption objects in the
# 'video_captions' field. The raw per-language dicts from the publisher
# platform are not stored.
RAW_CAPTION_FIELDS: set[str] = {'subtitles', 'automatic_captions'}

# Fields that used to be free-form objects or arrays of untyped objects,
# which the byoda data model does not support, with the class that each
# array now refers to
TYPED_ARRAYS: dict[str, dict[str, str]] = {
    'asset': {
        'heatmaps': 'video_heatmap',
        'formats': 'video_format',
    },
    'channel': {
        'courses': 'channel_course',
        'playlists': 'channel_playlist',
        'posts': 'channel_post',
        'merch': 'channel_product',
        'channel_links': 'channel_link',
    },
}


class TestByoTubeContract(unittest.TestCase):
    def setUp(self) -> None:
        with open(BYOTUBE_CONTRACT, 'rb') as file_desc:
            contract: dict[str, any] = orjson.loads(file_desc.read())

        self.contract: dict[str, any] = contract
        self.defs: dict[str, any] = contract['jsonschema']['$defs']
        self.asset_properties: dict[str, any] = \
            self.defs['asset']['properties']

    def test_raw_caption_fields_not_in_contract(self) -> None:
        for field in RAW_CAPTION_FIELDS:
            self.assertNotIn(field, self.asset_properties)

    def test_captions_are_array_of_video_caption(self) -> None:
        video_captions: dict[str, any] = \
            self.asset_properties['video_captions']
        self.assertEqual(video_captions['type'], 'array')
        self.assertEqual(
            video_captions['items'], {'$ref': '/schemas/video_caption'}
        )

    def test_raw_caption_fields_not_mapped(self) -> None:
        mappings: dict[str, str] = YouTubeVideo.DATASTORE_FIELD_MAPPINGS
        for field in RAW_CAPTION_FIELDS:
            self.assertNotIn(field, mappings)
            self.assertNotIn(field, mappings.values())

    def test_mappings_target_contract_fields(self) -> None:
        mappings: dict[str, str] = YouTubeVideo.DATASTORE_FIELD_MAPPINGS
        missing: set[str] = {
            target for target in mappings.values()
            if target not in self.asset_properties
        }
        self.assertEqual(missing, set())

    def test_no_untyped_objects(self) -> None:
        untyped: list[str] = []
        for class_name, class_def in self.defs.items():
            for field, props in class_def.get('properties', {}).items():
                items: dict[str, any] = props.get('items', {})
                if (props.get('type') == 'object'
                        or items.get('type') == 'object'):
                    untyped.append(f'{class_name}.{field}')
        self.assertEqual(untyped, [])

    def test_typed_arrays_refer_to_defined_classes(self) -> None:
        for class_name, fields in TYPED_ARRAYS.items():
            properties: dict[str, any] = \
                self.defs[class_name]['properties']
            for field, item_class in fields.items():
                self.assertEqual(properties[field]['type'], 'array')
                ref: str = properties[field]['items']['$ref']
                self.assertEqual(ref, f'/schemas/{item_class}')
                self.assertIn(item_class, self.defs)
                self.assertEqual(
                    self.defs[item_class]['$id'], f'/schemas/{item_class}'
                )

    def test_data_classes_can_be_generated(self) -> None:
        schema: Schema = Schema(self.contract)
        data_classes: dict[str, any] = schema.get_data_classes(
            with_pubsub=False
        )
        self.assertIn('asset', data_classes)
        self.assertIn('channel', data_classes)

    def test_formats_imported_as_array(self) -> None:
        payload: dict[str, any] = {
            'video_id': 'abc123',
            'url': 'https://www.youtube.com/watch?v=abc123',
            'title': 'title',
            'formats': {
                '18': {
                    'format_id': '18', 'ext': 'mp4', 'width': 640,
                    'height': 360, 'fragments': [{'url': 'https://x/1'}]
                },
                'sb0': {'ext': 'mhtml'},
            },
        }
        video: YouTubeVideo = video_from_payload(payload)
        self.assertEqual(
            video.formats,
            [
                {'format_id': '18', 'ext': 'mp4', 'width': 640,
                 'height': 360},
                {'format_id': 'sb0', 'ext': 'mhtml'},
            ]
        )


if __name__ == '__main__':
    unittest.main()
