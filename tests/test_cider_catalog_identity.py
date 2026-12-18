import unittest
from roomsync.cider import CiderClient

class TestCatalogIdentity(unittest.TestCase):
    def test_cider_play_params_catalog_id(self):
        track = CiderClient._parse_playback_payload({'data': {'state': 'paused',
            'time': {'currentTime': 0}, 'nowPlaying': {'name': 'Pimple',
            'artistName': 'ILLIT', 'durationInMillis': 160048,
            'playParams': {'id': '1772790102', 'kind': 'song',
                           'libraryId': 'i.library-only'}}}})
        self.assertEqual(track.track_id, '1772790102')
        self.assertEqual(track.duration_ms, 160048)
        self.assertEqual(track.current_time_s, 0)

    def test_library_id_is_not_catalog_identity(self):
        track = CiderClient._parse_playback_payload({'data': {'nowPlaying': {
            'name': 'Test', 'playParams': {'libraryId': 'i.library-only'}}}})
        self.assertIsNone(track.track_id)
