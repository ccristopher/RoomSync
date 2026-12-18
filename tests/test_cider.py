"""
tests.test_cider
~~~~~~~~~~~~~~~~
Unit tests for Cider Apple Music client integration, payload parsing,
authentication security, and error handling.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from unittest.mock import patch, MagicMock
import urllib.error

from roomsync.cider import (
    AnimatedArtworkResolver,
    CiderClient,
    CiderTrack,
    CiderAuthError,
    CiderConnectionError,
    extract_single_file_mp4_from_media_m3u8,
    parse_apple_music_album_url,
    select_avc1_variant_urls,
)


class TestCiderTrack(unittest.TestCase):
    def test_track_identifier(self):
        track = CiderTrack(
            title="Starboy",
            artist="The Weeknd",
            album="Starboy",
            state="playing",
        )
        self.assertEqual(track.identifier, "The Weeknd - Starboy [Starboy]")

    def test_track_identifier_with_explicit_id(self):
        track = CiderTrack(
            title="Song",
            artist="Artist",
            album="Album",
            state="playing",
            track_id="apple-music:12345",
        )
        self.assertEqual(track.identifier, "apple-music:12345")

    def test_formatted_artwork_url_expansion(self):
        raw_url = "https://is1-ssl.mzstatic.com/image/thumb/Music/{w}x{h}bb.{f}"
        track = CiderTrack(
            title="Title",
            artist="Artist",
            album="Album",
            state="playing",
            artwork_url=raw_url,
        )
        formatted = track.formatted_artwork_url(width=600, height=600, fmt="png")
        self.assertEqual(
            formatted,
            "https://is1-ssl.mzstatic.com/image/thumb/Music/600x600bb.png",
        )

    def test_formatted_artwork_url_none(self):
        track = CiderTrack(
            title="Title",
            artist="Artist",
            album="Album",
            state="playing",
            artwork_url=None,
        )
        self.assertIsNone(track.formatted_artwork_url())

    def test_playback_states(self):
        track_playing = CiderTrack("T", "A", "Al", state="playing")
        self.assertTrue(track_playing.is_playing())
        self.assertFalse(track_playing.is_paused())

        track_paused = CiderTrack("T", "A", "Al", state="paused")
        self.assertFalse(track_paused.is_playing())
        self.assertTrue(track_paused.is_paused())


class TestCiderAuthSecurity(unittest.TestCase):
    def test_token_masking_in_repr(self):
        secret = "secret_token_1234567890_do_not_leak"
        client = CiderClient(token=secret)
        repr_str = repr(client)

        # Secret token must NEVER appear in repr
        self.assertNotIn(secret, repr_str)
        self.assertIn("[SET", repr_str)

    def test_token_precedence_explicit_over_env(self):
        with patch.dict(os.environ, {"CIDER_API_TOKEN": "env_token"}):
            client = CiderClient(token="explicit_token")
            self.assertEqual(client._token, "explicit_token")

    def test_token_precedence_env_vars(self):
        with patch.dict(os.environ, {"CIDER_API_TOKEN": "token_from_api_env"}, clear=True):
            client = CiderClient()
            self.assertEqual(client._token, "token_from_api_env")

        with patch.dict(os.environ, {"CIDER_TOKEN": "token_from_cider_env"}, clear=True):
            client = CiderClient()
            self.assertEqual(client._token, "token_from_cider_env")


class TestCiderClientRequests(unittest.TestCase):
    def test_parse_playback_playing(self):
        payload = {
            "data": {
                "state": "playing",
                "nowPlaying": {
                    "id": "1440857781",
                    "name": "Blinding Lights",
                    "artistName": "The Weeknd",
                    "albumName": "After Hours",
                    "durationInMillis": 200040,
                    "artwork": {
                        "url": "https://example.com/artwork/{w}x{h}bb.jpg",
                        "width": 3000,
                        "height": 3000,
                    },
                },
                "time": {
                    "currentTime": 45.2,
                    "duration": 200.0,
                },
            }
        }

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(payload).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        client = CiderClient(token="dummy_token", urlopen=lambda req, timeout=None: mock_resp)
        track = client.get_playback()

        self.assertIsNotNone(track)
        self.assertEqual(track.title, "Blinding Lights")
        self.assertEqual(track.artist, "The Weeknd")
        self.assertEqual(track.album, "After Hours")
        self.assertEqual(track.state, "playing")
        self.assertEqual(track.duration_ms, 200040)
        self.assertEqual(track.current_time_s, 45.2)
        self.assertEqual(track.track_id, "1440857781")
        self.assertEqual(
            track.formatted_artwork_url(300, 300),
            "https://example.com/artwork/300x300bb.jpg",
        )

    def test_parse_playback_idle_empty(self):
        payload = {
            "data": {
                "state": "stopped",
                "nowPlaying": None,
            }
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(payload).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        client = CiderClient(urlopen=lambda req, timeout=None: mock_resp)
        track = client.get_playback()

        self.assertIsNotNone(track)
        self.assertEqual(track.state, "stopped")
        self.assertEqual(track.title, "")
        self.assertIsNone(track.artwork_url)

    def test_http_403_raises_cider_auth_error(self):
        err = urllib.error.HTTPError(
            url="http://127.0.0.1:10767/api/v2/playback",
            code=403,
            msg="Forbidden",
            hdrs={},
            fp=io.BytesIO(b'{"error":"UNAUTHORIZED_APP_TOKEN"}'),
        )

        def _raise_err(req, timeout=None):
            raise err

        client = CiderClient(token="invalid_token", urlopen=_raise_err)
        with self.assertRaises(CiderAuthError) as ctx:
            client.get_playback()

        self.assertIn("Cider API returned 403 Unauthorized", str(ctx.exception))
        self.assertIn("CIDER_API_TOKEN", str(ctx.exception))

    def test_http_404_returns_none(self):
        err = urllib.error.HTTPError(
            url="http://127.0.0.1:10767/api/v2/playback",
            code=404,
            msg="Not Found",
            hdrs={},
            fp=io.BytesIO(b'{"error":"NO_CURRENT_TRACK"}'),
        )

        def _raise_err(req, timeout=None):
            raise err

        client = CiderClient(token="dummy_token", urlopen=_raise_err)
        track = client.get_playback()

        self.assertIsNone(track)

    def test_connection_refused_raises_cider_connection_error(self):
        err = urllib.error.URLError("Connection refused")

        def _raise_err(req, timeout=None):
            raise err

        client = CiderClient(urlopen=_raise_err)
        with self.assertRaises(CiderConnectionError):
            client.get_playback()

    def test_request_token_success(self):
        resp_payload = {
            "data": {
                "token": "granted_token_xyz_987",
                "scopes": ["playback"],
            }
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(resp_payload).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        client = CiderClient(urlopen=lambda req, timeout=None: mock_resp)
        tok = client.request_token()

        self.assertEqual(tok, "granted_token_xyz_987")
        self.assertEqual(client._token, "granted_token_xyz_987")

    def test_parse_playback_extracts_catalog_id_and_album_url(self):
        client = CiderClient(token="dummy")
        catalog_payload = {
            "data": {
                "state": "playing",
                "nowPlaying": {
                    "id": "1741999896",
                    "name": "Take A Bite",
                    "artistName": "beabadoobee",
                    "albumName": "This Is How Tomorrow Moves",
                    "url": "https://music.apple.com/us/album/this-is-how-tomorrow-moves/1741999882?i=1741999896",
                    "playParams": {"id": "1741999896", "kind": "song"},
                },
            }
        }
        track = client._parse_playback_payload(catalog_payload)
        self.assertEqual(track.catalog_id, "1741999896")
        self.assertEqual(
            track.album_url,
            "https://music.apple.com/us/album/this-is-how-tomorrow-moves/1741999882?i=1741999896",
        )

        lib_payload = {
            "data": {
                "state": "playing",
                "nowPlaying": {
                    "id": "i.NJv0Xp9FPV3LGV7",
                    "name": "Silent Track",
                    "artistName": "Artist",
                    "albumName": "Album",
                    "playParams": {
                        "id": "i.NJv0Xp9FPV3LGV7",
                        "catalogId": "1268933000",
                        "isLibrary": True,
                        "kind": "song",
                    },
                },
            }
        }
        lib_track = client._parse_playback_payload(lib_payload)
        self.assertEqual(lib_track.track_id, "i.NJv0Xp9FPV3LGV7")
        self.assertEqual(lib_track.catalog_id, "1268933000")
        self.assertIsNone(lib_track.album_url)

        uploaded_payload = {
            "data": {
                "state": "playing",
                "nowPlaying": {
                    "id": "i.localOnly123",
                    "name": "Demo Tape",
                    "artistName": "Artist",
                    "albumName": "Album",
                    "playParams": {"id": "i.localOnly123", "isLibrary": True, "kind": "song"},
                },
            }
        }
        uploaded_track = client._parse_playback_payload(uploaded_payload)
        self.assertEqual(uploaded_track.track_id, "i.localOnly123")
        self.assertIsNone(uploaded_track.catalog_id)


class TestAnimatedArtworkResolution(unittest.TestCase):
    def test_album_url_parser_handles_storefronts_and_non_albums(self):
        self.assertEqual(
            parse_apple_music_album_url("https://music.apple.com/JP/album/foo/1741999882?i=1741999896"),
            ("jp", "1741999882"),
        )
        self.assertEqual(
            parse_apple_music_album_url("https://music.apple.com/us/playlist/favorites/pl.123"),
            (None, None),
        )
        self.assertEqual(parse_apple_music_album_url(None), (None, None))

    def test_select_avc1_prefers_360_sdr_and_skips_hevc_and_disallowed(self):
        master = "\n".join([
            "#EXTM3U",
            '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=268099,VIDEO-RANGE=SDR,CODECS="hvc1.2.20000000.L123.B0",RESOLUTION=360x360',
            "https://mvod.itunes.apple.com/hevc_360.m3u8",
            '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=2166395,VIDEO-RANGE=SDR,CODECS="avc1.64001f",RESOLUTION=768x768',
            "https://mvod.itunes.apple.com/avc_768.m3u8",
            '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=262931,VIDEO-RANGE=SDR,CODECS="mp4a.40.2,avc1.64001f",RESOLUTION=360x360',
            "https://mvod.itunes.apple.com/avc_360.m3u8",
            '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=150000,VIDEO-RANGE=SDR,CODECS="avc1.64001f",RESOLUTION=360x360',
            "https://evil.example.com/bad.m3u8",
        ])
        ranked = select_avc1_variant_urls(master, "https://mvod.itunes.apple.com/master.m3u8")
        self.assertEqual(
            ranked,
            [
                "https://mvod.itunes.apple.com/avc_360.m3u8",
                "https://mvod.itunes.apple.com/avc_768.m3u8",
            ],
        )

    def test_single_file_mp4_validation_rejects_multi_segment_ts_and_encrypted(self):
        single = "\n".join([
            "#EXTM3U",
            '#EXT-X-MAP:URI="loop_360-.mp4",BYTERANGE="897@0"',
            "#EXTINF:3.9,",
            "#EXT-X-BYTERANGE:1000@897",
            "loop_360-.mp4",
            "#EXTINF:3.9,",
            "#EXT-X-BYTERANGE:1000@1897",
            "loop_360-.mp4",
            "#EXT-X-ENDLIST",
        ])
        self.assertEqual(
            extract_single_file_mp4_from_media_m3u8(single, "https://mvod.itunes.apple.com/path/child.m3u8"),
            "https://mvod.itunes.apple.com/path/loop_360-.mp4",
        )

        multi_mp4 = "\n".join(["#EXTM3U", '#EXT-X-MAP:URI="init.mp4"', "seg1.mp4", "seg2.mp4"])
        self.assertIsNone(
            extract_single_file_mp4_from_media_m3u8(multi_mp4, "https://mvod.itunes.apple.com/path/child.m3u8")
        )

        ts_playlist = "\n".join(["#EXTM3U", "seg1.ts", "seg2.ts"])
        self.assertIsNone(
            extract_single_file_mp4_from_media_m3u8(ts_playlist, "https://mvod.itunes.apple.com/path/child.m3u8")
        )

        encrypted = "\n".join(["#EXTM3U", '#EXT-X-KEY:METHOD=AES-128,URI="https://mvod.itunes.apple.com/key"', "only.mp4"])
        self.assertIsNone(
            extract_single_file_mp4_from_media_m3u8(encrypted, "https://mvod.itunes.apple.com/path/child.m3u8")
        )

    def test_resolver_caches_by_album_negative_caches_and_ignores_transient_errors(self):
        client = CiderClient(token="dummy")
        amapi_calls = []

        def fake_amapi(path, timeout=None):
            amapi_calls.append(path)
            if "1741999882" in path:
                return {
                    "data": {
                        "data": [
                            {
                                "id": "1741999882",
                                "attributes": {
                                    "editorialVideo": {
                                        "motionDetailSquare": {
                                            "video": "https://mvod.itunes.apple.com/master.m3u8"
                                        }
                                    }
                                },
                            }
                        ]
                    }
                }
            if "6802400432" in path:
                return {"data": {"data": [{"id": "6802400432", "attributes": {}}]}}
            raise CiderConnectionError("transient cider outage")

        def fake_fetch(url, timeout):
            if url.endswith("master.m3u8"):
                return url, '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=262931,RESOLUTION=360x360,CODECS="avc1.64001f"\nchild_360.m3u8'
            return url, '#EXTM3U\n#EXT-X-MAP:URI="cover_360-.mp4",BYTERANGE="800@0"\n#EXTINF:4,\n#EXT-X-BYTERANGE:1000@800\ncover_360-.mp4'

        resolver = AnimatedArtworkResolver(client, max_entries=2, text_fetcher=fake_fetch)
        with patch.object(client, "run_amapi", side_effect=fake_amapi):
            t1 = CiderTrack("Track 1", "beabadoobee", "Album", "playing", album_url="https://music.apple.com/us/album/a/1741999882?i=1")
            t2 = CiderTrack("Track 2", "beabadoobee", "Album", "playing", album_url="https://music.apple.com/us/album/a/1741999882?i=2")
            self.assertEqual(resolver.resolve(t1), "https://mvod.itunes.apple.com/cover_360-.mp4")
            self.assertEqual(resolver.resolve(t2), "https://mvod.itunes.apple.com/cover_360-.mp4")
            self.assertEqual(len(amapi_calls), 1)

            static_t = CiderTrack("Static", "Deux", "Call", "playing", album_url="https://music.apple.com/us/album/b/6802400432?i=9")
            self.assertIsNone(resolver.resolve(static_t))
            self.assertIsNone(resolver.resolve(static_t))
            self.assertEqual(len(amapi_calls), 2)

            err_t = CiderTrack("Err", "Art", "Alb", "playing", album_url="https://music.apple.com/us/album/c/999999?i=1")
            self.assertIsNone(resolver.resolve(err_t))
            self.assertFalse(resolver.peek_cached(err_t)[0])


if __name__ == "__main__":
    unittest.main()
