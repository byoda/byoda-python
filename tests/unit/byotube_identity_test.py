#!/usr/bin/env python3
'''
Unit tests for the BYO.Tube catalogue identity helpers.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from uuid import UUID
from uuid import uuid5

from byotubesvr.catalogue.identity import NS_BYOTUBE_VIDEO
from byotubesvr.catalogue.identity import NS_BYOTUBE_CHANNEL
from byotubesvr.catalogue.identity import InvalidVideoId
from byotubesvr.catalogue.identity import decode_video_id
from byotubesvr.catalogue.identity import encode_video_id
from byotubesvr.catalogue.identity import video_asset_id
from byotubesvr.catalogue.identity import channel_uuid
from byotubesvr.catalogue.identity import pod_doc_id
from byotubesvr.catalogue.identity import to_unsigned
from byotubesvr.catalogue.identity import to_signed


class TestIdentity(unittest.TestCase):
    def test_decode_known_ids(self):
        self.assertEqual(decode_video_id('dQw4w9WgXcQ'), 8434178615911931332)
        self.assertEqual(decode_video_id('jNQXAC9IVRw'), 10147761149933278492)

    def test_round_trip(self):
        for vid in ('dQw4w9WgXcQ', 'jNQXAC9IVRw', '-_AbCdEfGhA'):
            self.assertEqual(encode_video_id(decode_video_id(vid)), vid)

    def test_noncanonical_rejected(self):
        # bad last char, length, length, zero id, non-base64url
        for vid in ('dQw4w9WgXcR', 'short', 'dQw4w9WgXcQQ', 'AAAAAAAAAAA',
                    'dQw4w9Wg+cQ'):
            with self.assertRaises(InvalidVideoId):
                decode_video_id(vid)

    def test_uuid5_stable(self):
        self.assertEqual(video_asset_id('dQw4w9WgXcQ'),
                         uuid5(NS_BYOTUBE_VIDEO, 'youtube:dQw4w9WgXcQ'))
        self.assertEqual(
            channel_uuid('UC22BdTgxefuvUivrjesETjg'),
            uuid5(NS_BYOTUBE_CHANNEL,
                  'youtube-channel:UC22BdTgxefuvUivrjesETjg')
        )

    def test_pod_doc_id_exact(self):
        m = UUID('11111111-1111-1111-1111-111111111111')
        a = UUID('22222222-2222-2222-2222-222222222222')
        self.assertEqual(pod_doc_id(m, a, 0), 5469268480801338497)
        self.assertEqual(pod_doc_id(m, a, 1), 5469268480801338498)

    def test_signed_unsigned(self):
        high: int = 10147761149933278492
        self.assertEqual(to_unsigned(high - 2**64), high)
        self.assertEqual(to_signed(high), high - 2**64)
        self.assertEqual(to_signed(8434178615911931332), 8434178615911931332)
        self.assertEqual(to_unsigned(to_signed(2**64 - 1)), 2**64 - 1)


if __name__ == '__main__':
    unittest.main()
