"""RoomSync cider tests."""

from __future__ import annotations

import io
import json
import os
import unittest
from unittest.mock import patch, MagicMock
import urllib.error
from roomsync.audio.cider import (
    AnimatedArtworkResolver,
    CiderClient,
    CiderTrack,
    CiderAuthError,
    CiderConnectionError,
    extract_single_file_mp4_from_media_m3u8,
    parse_apple_music_album_url,
    select_avc1_variant_urls,
)
import hashlib
from pathlib import Path
import tempfile
from unittest.mock import Mock
from urllib.error import HTTPError
from roomsync.audio import cider_compat as compat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from roomsync.audio.cider_compat import KNOWN_SPA_SHA256, MixingEvidence
from roomsync.audio.acquisition import MetadataMonitor
import queue
from dataclasses import replace
from roomsync.audio.cider_compat import (
    CompatiblePlaybackEvents,
    COMPLETION,
    GAPLESS_START,
    incoming_completion,
)
from roomsync.engine.console import ConsoleReporter
from roomsync.audio.acquisition import Observation
from tests.fixtures import track
from tests import test_generation as fixtures

# --- test_cider ---

"""
tests.test_cider
~~~~~~~~~~~~~~~~
Unit tests for Cider Apple Music client integration, payload parsing,
authentication security, and error handling.
"""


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
                    "artistName": "Sample Artist",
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
        master = "\n".join(
            [
                "#EXTM3U",
                '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=268099,VIDEO-RANGE=SDR,CODECS="hvc1.2.20000000.L123.B0",RESOLUTION=360x360',
                "https://mvod.itunes.apple.com/hevc_360.m3u8",
                '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=2166395,VIDEO-RANGE=SDR,CODECS="avc1.64001f",RESOLUTION=768x768',
                "https://mvod.itunes.apple.com/avc_768.m3u8",
                '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=262931,VIDEO-RANGE=SDR,CODECS="mp4a.40.2,avc1.64001f",RESOLUTION=360x360',
                "https://mvod.itunes.apple.com/avc_360.m3u8",
                '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=150000,VIDEO-RANGE=SDR,CODECS="avc1.64001f",RESOLUTION=360x360',
                "https://evil.example.com/bad.m3u8",
            ]
        )
        ranked = select_avc1_variant_urls(master, "https://mvod.itunes.apple.com/master.m3u8")
        self.assertEqual(
            ranked,
            [
                "https://mvod.itunes.apple.com/avc_360.m3u8",
                "https://mvod.itunes.apple.com/avc_768.m3u8",
            ],
        )

    def test_single_file_mp4_validation_rejects_multi_segment_ts_and_encrypted(self):
        single = "\n".join(
            [
                "#EXTM3U",
                '#EXT-X-MAP:URI="loop_360-.mp4",BYTERANGE="897@0"',
                "#EXTINF:3.9,",
                "#EXT-X-BYTERANGE:1000@897",
                "loop_360-.mp4",
                "#EXTINF:3.9,",
                "#EXT-X-BYTERANGE:1000@1897",
                "loop_360-.mp4",
                "#EXT-X-ENDLIST",
            ]
        )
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

        encrypted = "\n".join(
            ["#EXTM3U", '#EXT-X-KEY:METHOD=AES-128,URI="https://mvod.itunes.apple.com/key"', "only.mp4"]
        )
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
                                        "motionDetailSquare": {"video": "https://mvod.itunes.apple.com/master.m3u8"}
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
                return (
                    url,
                    '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=262931,RESOLUTION=360x360,CODECS="avc1.64001f"\nchild_360.m3u8',
                )
            return (
                url,
                '#EXTM3U\n#EXT-X-MAP:URI="cover_360-.mp4",BYTERANGE="800@0"\n#EXTINF:4,\n#EXT-X-BYTERANGE:1000@800\ncover_360-.mp4',
            )

        resolver = AnimatedArtworkResolver(client, max_entries=2, text_fetcher=fake_fetch)
        with patch.object(client, "run_amapi", side_effect=fake_amapi):
            t1 = CiderTrack(
                "Track 1",
                "Sample Artist",
                "Album",
                "playing",
                album_url="https://music.apple.com/us/album/a/1741999882?i=1",
            )
            t2 = CiderTrack(
                "Track 2",
                "Sample Artist",
                "Album",
                "playing",
                album_url="https://music.apple.com/us/album/a/1741999882?i=2",
            )
            self.assertEqual(resolver.resolve(t1), "https://mvod.itunes.apple.com/cover_360-.mp4")
            self.assertEqual(resolver.resolve(t2), "https://mvod.itunes.apple.com/cover_360-.mp4")
            self.assertEqual(len(amapi_calls), 1)

            static_t = CiderTrack(
                "Static", "Deux", "Call", "playing", album_url="https://music.apple.com/us/album/b/6802400432?i=9"
            )
            self.assertIsNone(resolver.resolve(static_t))
            self.assertIsNone(resolver.resolve(static_t))
            self.assertEqual(len(amapi_calls), 2)

            err_t = CiderTrack(
                "Err", "Art", "Alb", "playing", album_url="https://music.apple.com/us/album/c/999999?i=1"
            )
            self.assertIsNone(resolver.resolve(err_t))
            self.assertFalse(resolver.peek_cached(err_t)[0])


# --- test_cider_41 ---

"""Sanitized Windows Cider 4.1 configuration, API, and transition contracts."""


CONFIG = """connectivity:
  apiTokens:
  - name: Unrelated
    token: unrelated
    scopes: [playback, library, audio]
  - name: RoomSync
    token: player
    scopes:
    - playback
  - name: RoomSync Audio
    token: mixer
    scopes:
    - playback
    - audio
"""


def denied(code):
    return HTTPError("http://localhost", code, "denied", {}, io.BytesIO())


class Grants(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"APPDATA": tmp.name}, clear=True))
        self.config = Path(tmp.name) / "sh.cider.dotnet" / "spa-config.yml"
        self.config.parent.mkdir()
        self.config.write_text(CONFIG)

    def test_separate_scopes_and_missing_library(self):
        transport = Mock()
        client = CiderClient(urlopen=transport)
        self.assertEqual(client._token, "player")
        self.assertEqual(compat.audio_client()._token, "mixer")
        with self.assertRaisesRegex(CiderAuthError, "Library"):
            client.run_amapi("/v1/me/storefront")
        transport.assert_not_called()
        self.assertEqual(client.library_status, "requires_library_scope")
        self.assertFalse(CiderClient(base_url="http://example.invalid").has_token)

    def test_explicit_token_is_never_replaced_on_denial(self):
        transport = Mock(side_effect=denied(403))
        client = CiderClient(token="explicit", urlopen=transport)
        with self.assertRaises(CiderAuthError):
            client.get_playback()
        self.assertEqual(client._token, "explicit")
        transport.assert_called_once()

    def test_refresh_after_cider_reissues_a_grant(self):
        client = CiderClient()
        explicit = CiderClient(token="override")
        self.config.write_text(CONFIG.replace("token: player", "token: renewed"))
        self.assertTrue(client.refresh_grants())
        self.assertEqual(client._token, "renewed")
        self.assertFalse(explicit.refresh_grants())
        self.assertEqual(explicit._token, "override")

    def test_library_authorization_requires_explicit_opt_in(self):
        for library in (False, True):
            transport = Mock(return_value=io.BytesIO(b'{"data":{"token":"approved"}}'))
            client = CiderClient(urlopen=transport)
            client.request_token(audio=True, library=library)
            scopes = json.loads(transport.call_args.args[0].data)["scopes"]
            self.assertEqual(scopes, ["playback", "audio"] + (["library"] if library else []))

    def test_library_grant_is_only_sent_to_catalog(self):
        self.config.write_text(CONFIG + "  - name: RoomSync\n    token: covers\n    scopes: [library]\n")
        transport = Mock(return_value=io.BytesIO(b'{"data":{"data":[]}}'))
        client = CiderClient(urlopen=transport)
        path = "/v1/catalog/us/albums/123?extend=editorialVideo"
        client.run_amapi(path)
        req = transport.call_args.args[0]
        self.assertEqual(req.selector, "/api/v2/amapi/raw" + path)
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("Apptoken"), "covers")
        self.assertEqual(client._token, "player")
        self.assertEqual(client.library_status, "available")

    def test_old_proxy_fallback_only_for_unsupported_route(self):
        transport = Mock(side_effect=[denied(404), io.BytesIO(b'{"data":[]}')])
        client = CiderClient(token="test", urlopen=transport)
        client.run_amapi("/v1/me/storefront")
        req = transport.call_args.args[0]
        self.assertEqual((req.get_method(), req.selector), ("POST", "/api/v1/amapi/run-v3"))
        transport = Mock(side_effect=denied(403))
        client = CiderClient(token="test", urlopen=transport)
        for _ in range(2):
            with self.assertRaises(CiderAuthError):
                client.run_amapi("/v1/me/storefront")
        transport.assert_called_once()


class TransitionProof(unittest.TestCase):
    def test_split_bundle_requires_both_known_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            bridge = directory / "podrouter-store-example.js"
            player = directory / "mklite-example.js"
            bridge.write_bytes(b"bridge")
            player.write_bytes(b"player")
            with patch.multiple(
                compat, BRIDGE_41=hashlib.sha256(b"bridge").hexdigest(), PLAYER_41=hashlib.sha256(b"player").hexdigest()
            ):
                host = compat._verified_assets(directory)
                self.assertTrue(compat._recognized(host))
                for asset in (player, bridge):
                    original = asset.read_bytes()
                    asset.write_bytes(b"updated")
                    with self.assertRaisesRegex(ValueError, "unrecognized"):
                        compat._verified_assets(directory)
                    asset.write_bytes(original)

    def test_gapless_requires_recent_off_settings_and_validated_player(self):
        mixing = compat.MixingEvidence(client=Mock())
        mixing.host = dict(spa_sha256=compat.BRIDGE_41, player_sha256=compat.PLAYER_41)
        events = compat.CompatiblePlaybackEvents(client=Mock(), mixing=mixing)
        off = dict(enabled=False, effectiveEnabled=False, skipEnabled=False)
        with (
            patch.object(mixing, "read", return_value=off),
            patch.object(compat.time, "perf_counter", side_effect=[1, 1.01, 1.4, 1.41]),
        ):
            mixing.poll()
            mixing.poll()
        msg = dict(type="playbackStatus.transitionStarted", data={"mode": "crossfade", "from": "a", "to": "b"})
        events.deliver(1.5, msg)
        self.assertEqual(events.items.get_nowait()[1]["type"], compat.GAPLESS_START)
        events.deliver(1.6, dict(type="audioStatus.automixChanged", data={"enabled": True}))
        self.assertIsNone(mixing.proof(1.7))
        with patch.object(mixing, "read", side_effect=denied(403)):
            mixing.poll()
        self.assertEqual(mixing.failure, "requires_audio_scope")
        self.assertIsNone(mixing.proof(1.8))


# --- test_cider_catalog_identity ---


class TestCatalogIdentity(unittest.TestCase):
    def test_cider_play_params_catalog_id(self):
        track = CiderClient._parse_playback_payload(
            {
                "data": {
                    "state": "paused",
                    "time": {"currentTime": 0},
                    "nowPlaying": {
                        "name": "Pimple",
                        "artistName": "ILLIT",
                        "durationInMillis": 160048,
                        "playParams": {"id": "1772790102", "kind": "song", "libraryId": "i.library-only"},
                    },
                }
            }
        )
        self.assertEqual(track.track_id, "1772790102")
        self.assertEqual(track.duration_ms, 160048)
        self.assertEqual(track.current_time_s, 0)

    def test_library_id_is_not_catalog_identity(self):
        track = CiderClient._parse_playback_payload(
            {"data": {"nowPlaying": {"name": "Test", "playParams": {"libraryId": "i.library-only"}}}}
        )
        self.assertIsNone(track.track_id)


# --- test_cider_rpc_readiness ---

"""Regression tests for Cider 4's CiderNode I5e/kur 30-second cache-poisoning bug.

Cider 4's Node host (``CiderNode/index.js``) opens port 10767 immediately on
startup—before WebView2 joins Socket.IO's ``private`` room and attaches
``window.CiderApp.RPC``. Any ``/api/v2/*`` request sent during that window is
deduplicated in ``kur`` behind a 30-second timeout promise whose EvaluateJS
event was dropped to zero listeners, locking that route for 30 full seconds.

``GET /api/v1/playback/is-playing`` bypasses ``I5e``/``kur`` completely, so
gating ``MetadataMonitor``, ``MixingEvidence``, and ``CiderClient.get_playback``
on ``probe_rpc_ready()`` prevents poisoning ``kur`` on cold boot and across
Cider close/reopen cycles.
"""


class _FakeCiderNodeServer:
    """Adversarial CiderNode emulator that reproduces the 30s I5e/kur poison trap."""

    def __init__(self, port: int = 0) -> None:
        self.lock = threading.Lock()
        self.rpc_ready = False
        self.partial_rpc_error = False
        self.poisoned_v2_paths: list[str] = []
        self.v1_probes = 0
        self.v2_calls: list[str] = []
        self.track_title = "juanita"
        self.track_state = "stopped"
        self.stop_event = threading.Event()
        self._client_sockets: set = set()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                with parent.lock:
                    parent._client_sockets.add(self.connection)

            def finish(self):
                with parent.lock:
                    parent._client_sockets.discard(self.connection)
                super().finish()

            def log_message(self, format, *args):
                return

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if parent.stop_event.is_set():
                    self.close_connection = True
                    return
                path = self.path.split("?", 1)[0]
                if path == "/api/v1/playback/is-playing":
                    with parent.lock:
                        parent.v1_probes += 1
                        ready = parent.rpc_ready
                        partial = parent.partial_rpc_error
                    if ready:
                        self._send_json(200, {"status": "ok", "is_playing": parent.track_state == "playing"})
                        return
                    if partial:
                        self._send_json(200, {"status": "ok", "is_playing": {"error": "CiderApp.RPC not ready"}})
                        return
                    # Unready WebView2: hang without poisoning any /api/v2/ cache key.
                    parent.stop_event.wait(2.0)
                    return

                if path.startswith("/api/v2/"):
                    with parent.lock:
                        parent.v2_calls.append(path)
                        ready = parent.rpc_ready
                        if not ready:
                            parent.poisoned_v2_paths.append(path)
                        poisoned = path in parent.poisoned_v2_paths
                    if poisoned:
                        # Reproduce CiderNode's 30-second I5e/kur lock!
                        parent.stop_event.wait(30.0)
                        return
                    if path == "/api/v2/playback":
                        self._send_json(
                            200,
                            {
                                "data": {
                                    "state": parent.track_state,
                                    "nowPlaying": {
                                        "id": "6839090908",
                                        "name": parent.track_title,
                                        "artistName": "natalie jinju",
                                        "albumName": "blush - EP",
                                        "durationInMillis": 198470,
                                    },
                                    "time": {"currentTime": 0.0},
                                }
                            },
                        )
                        return
                    if path == "/api/v2/audio/crossfade":
                        self._send_json(
                            200, {"data": {"enabled": False, "effectiveEnabled": False, "skipEnabled": False}}
                        )
                        return
                    if path == "/api/v2/audio/automix":
                        self._send_json(200, {"data": {"enabled": False, "effectiveEnabled": False}})
                        return
                self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        with self.lock:
            socks = list(self._client_sockets)
        for sock in socks:
            try:
                sock.shutdown(2)  # SHUT_RDWR
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        self.thread.join(timeout=2.0)


class TestCiderRpcReadinessGate(unittest.TestCase):
    def test_metadata_monitor_never_poisons_v2_on_cold_boot(self):
        srv = _FakeCiderNodeServer()
        srv.start()
        client = CiderClient(base_url=f"http://127.0.0.1:{srv.port}", token="test-tok", timeout=1.0)
        monitor = MetadataMonitor(client=client, interval=0.05)
        try:
            monitor.start()
            # Let MetadataMonitor probe while WebView2 is still booting (0.55s)
            time.sleep(0.55)
            with srv.lock:
                self.assertGreater(srv.v1_probes, 0)
                self.assertEqual(srv.poisoned_v2_paths, [], "Must never call /api/v2/playback before RPC ready")
                self.assertEqual(srv.v2_calls, [])

            # Partial boot where CiderApp.RPC throws an error object instead of bool
            with srv.lock:
                srv.partial_rpc_error = True
            time.sleep(0.25)
            with srv.lock:
                self.assertEqual(srv.poisoned_v2_paths, [])

            # WebView2 finishes booting -> track must arrive rapidly (<1.2s, NOT 30s!)
            t_ready = time.perf_counter()
            with srv.lock:
                srv.partial_rpc_error = False
                srv.rpc_ready = True

            found_track = None
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track and obs.track.title == "juanita":
                        found_track = obs.track
                        break
                except Exception:
                    pass

            self.assertIsNotNone(found_track, "Expected queued track immediately once WebView2 RPC came up")
            self.assertLess(time.perf_counter() - t_ready, 1.2)
            self.assertEqual(srv.poisoned_v2_paths, [])
        finally:
            self.assertTrue(monitor.stop())
            srv.close()

    def test_metadata_monitor_re_gates_across_cider_close_and_reopen(self):
        srv1 = _FakeCiderNodeServer()
        srv1.rpc_ready = True
        srv1.start()
        port = srv1.port
        client = CiderClient(base_url=f"http://127.0.0.1:{port}", token="test-tok", timeout=1.0)
        monitor = MetadataMonitor(client=client, interval=0.05)
        srv2 = None
        try:
            monitor.start()
            # 1) Connect to first Cider instance
            deadline = time.perf_counter() + 2.0
            got_first = False
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track and obs.track.title == "juanita":
                        got_first = True
                        break
                except Exception:
                    pass
            self.assertTrue(got_first)

            # 2) Close Cider completely
            srv1.close()
            deadline = time.perf_counter() + 2.0
            saw_disconnect = False
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track is None and obs.error:
                        saw_disconnect = True
                        break
                except Exception:
                    pass
            self.assertTrue(saw_disconnect, "Monitor must detect Cider closing")

            # 3) Reopen Cider on the same port in cold-boot state (rpc_ready=False first!)
            srv2 = _FakeCiderNodeServer(port=port)
            srv2.track_title = "miss newbury street"
            srv2.start()

            time.sleep(0.55)
            with srv2.lock:
                self.assertEqual(
                    srv2.poisoned_v2_paths,
                    [],
                    "Reopened Cider must NOT have /api/v2/playback poisoned during WebView2 boot!",
                )

            # 4) WebView2 finishes booting on reopened Cider -> song arrives immediately!
            t_ready = time.perf_counter()
            with srv2.lock:
                srv2.rpc_ready = True

            got_second = False
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track and obs.track.title == "miss newbury street":
                        got_second = True
                        break
                except Exception:
                    pass
            self.assertTrue(got_second, "Expected reopened Cider track immediately once RPC ready")
            self.assertLess(time.perf_counter() - t_ready, 1.2)
            self.assertEqual(srv2.poisoned_v2_paths, [])
        finally:
            self.assertTrue(monitor.stop())
            if srv2 is not None:
                srv2.close()

    def test_mixing_evidence_never_poisons_v2_audio_routes_during_boot(self):
        srv = _FakeCiderNodeServer()
        srv.start()
        client = CiderClient(base_url=f"http://127.0.0.1:{srv.port}", token="test-tok", timeout=1.0)
        mixing = MixingEvidence(
            client=client,
            host_reader=lambda: {"spa_sha256": KNOWN_SPA_SHA256, "pid": 1, "process_created": 1},
        )
        try:
            mixing.start()
            time.sleep(0.55)
            with srv.lock:
                self.assertGreater(srv.v1_probes, 0)
                self.assertEqual(
                    srv.poisoned_v2_paths, [], "MixingEvidence must not poison /api/v2/audio/* during boot"
                )

            with srv.lock:
                srv.rpc_ready = True

            deadline = time.perf_counter() + 2.5
            ready_proof = None
            while time.perf_counter() < deadline:
                ready_proof = mixing.proof(time.perf_counter())
                if ready_proof is not None:
                    break
                time.sleep(0.05)

            self.assertIsNotNone(ready_proof, f"Expected mixing proof after RPC ready (failure={mixing.failure})")
            self.assertIsNone(mixing.failure)
            self.assertEqual(srv.poisoned_v2_paths, [])
        finally:
            self.assertTrue(mixing.stop())
            srv.close()

    def test_cider_client_get_playback_gates_on_rpc_readiness(self):
        srv = _FakeCiderNodeServer()
        srv.start()
        client = CiderClient(base_url=f"http://127.0.0.1:{srv.port}", token="test-tok", timeout=1.0)
        try:
            with self.assertRaises(CiderConnectionError):
                client.get_playback()
            self.assertEqual(srv.poisoned_v2_paths, [])

            with srv.lock:
                srv.rpc_ready = True
            track = client.get_playback()
            self.assertIsNotNone(track)
            self.assertEqual(track.title, "juanita")
            self.assertEqual(srv.poisoned_v2_paths, [])
        finally:
            srv.close()


# --- test_cider_transition_compat ---


class Compatibility(unittest.TestCase):
    def mixing(self):
        m = MixingEvidence(client=object())
        m.host = dict(spa_sha256=KNOWN_SPA_SHA256)
        m.read = lambda path: dict(enabled=False, effectiveEnabled=False, skipEnabled=False)
        with patch("roomsync.audio.cider_compat.time.perf_counter", side_effect=[10.0, 10.01, 10.6, 10.61]):
            m.poll()
            m.poll()
        return m

    def message(self):
        return dict(
            type="playbackStatus.transitionCompleted", data=dict(mode="crossfade", to="catalog-1", **{"from": None})
        )

    def attested(self):
        events = CompatiblePlaybackEvents(mixing=self.mixing())
        events.deliver(10.7, self.message())
        return events.items.get_nowait()[1]

    def test_only_known_host_with_two_fresh_off_reads_attests(self):
        m = self.mixing()
        self.assertIsNotNone(m.proof(10.7))
        self.assertIsNone(m.proof(13.0))
        self.assertIsNone(m.proof(9.0))
        m.host = {}
        self.assertIsNone(m.proof(10.7))

    def test_enabled_missing_slow_or_failed_settings_invalidate(self):
        for data in ({}, dict(enabled=True, effectiveEnabled=True), dict(enabled=False, effectiveEnabled=True)):
            m = self.mixing()
            m.read = lambda path: data
            m.poll()
            self.assertIsNone(m.proof(10.7))
        m = self.mixing()
        m.read = lambda path: (_ for _ in ()).throw(OSError())
        m.poll()
        self.assertIsNone(m.proof(10.7))

    def test_raw_event_preserved_with_proof(self):
        message = self.attested()
        self.assertEqual(message["type"], COMPLETION)
        self.assertEqual(message["data"]["raw_data"], self.message()["data"])
        self.assertFalse(message["data"]["evidence"]["absolute_boundary_certified"])

    def test_unverified_start_cancellation_and_unpaired_nonnull_from_stay_rejected(self):
        for change in ("started", "cancelled", "from"):
            e = CompatiblePlaybackEvents(mixing=self.mixing())
            message = self.message()
            if change == "started":
                e.deliver(10.65, dict(type="playbackStatus.transitionStarted", data=dict(mode="crossfade")))
                e.items.get_nowait()
            elif change == "cancelled":
                message["data"]["to"] = None
            else:
                message["data"]["from"] = "outgoing"
            e.deliver(10.7, message)
            self.assertEqual(e.items.get_nowait()[1]["type"], "playbackStatus.transitionCompleted")

    def test_settings_change_invalidates_and_internal_type_cannot_be_spoofed(self):
        e = CompatiblePlaybackEvents(mixing=self.mixing())
        e.deliver(10.65, dict(type="audioStatus.automixChanged", data={}))
        e.items.get_nowait()
        e.deliver(10.7, self.message())
        self.assertNotEqual(e.items.get_nowait()[1]["type"], COMPLETION)
        with self.assertRaises(ValueError):
            e.deliver(10.8, self.attested())

    def test_incoming_boundary_requires_matching_identity_zero_and_fresh_metadata(self):
        message = self.attested()
        obs = Observation(10.68, 10.69, track(current_time_s=0.02))
        self.assertTrue(incoming_completion(10.7, message, "catalog-1", 10.69, obs))
        for bad in (
            replace(obs, track=track(track_id="other")),
            replace(obs, track=track(current_time_s=4.0)),
            replace(obs, received=9.0),
            replace(obs, rate=2),
        ):
            self.assertFalse(incoming_completion(10.7, message, "catalog-1", 10.69, bad))

    def test_acquisition_accepts_attested_incoming_completion_but_not_mid_song(self):
        e = fixtures.Readiness().prepared()
        e.wait_observation(Observation(13.19, 13.2, track(state="paused", duration_ms=20000)))
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=0.01)))
        e.source_event(13.35, self.attested())
        self.assertIsNone(e.failure)
        self.assertEqual(e.source_events[-1]["boundary_accepted"], "observed-incoming-zero")
        e.source_event(18.0, self.attested())
        self.assertEqual(e.failure, "compatibility_completion_not_at_observed_boundary")

    def test_outgoing_completion_needs_actual_coherent_ending(self):
        e = fixtures.Readiness().at_end()
        message = self.attested()
        message["data"]["raw_data"]["to"] = "next"
        e.source_event(31.25, message)
        e.observe(fixtures.Readiness().next_obs(31.3, 0.0, "playing"))
        e.observe(fixtures.Readiness().next_obs(31.4, 0.0, "playing"))
        e.observe(fixtures.Readiness().next_obs(33.4, 1.0, "playing"))
        e.tick(33.5)
        self.assertTrue(e.done)
        self.assertIsNone(e.failure)
        self.assertEqual(e.source_events[-1]["boundary_accepted"], "coherent-observed-outgoing-end")

    def test_old_transition_cannot_poison_later_take_of_same_recording(self):
        e = fixtures.Readiness().prepared()
        e.source_event(
            -220.0,
            dict(
                type="playbackStatus.transitionStarted", data=dict(mode="crossfade", to="catalog-1", **{"from": "old"})
            ),
        )
        e.wait_observation(Observation(13.19, 13.2, track(state="paused", duration_ms=20000)))
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000)))
        self.assertIsNone(e.failure)
        self.assertEqual(e.identity.track_id, "catalog-1")
        self.assertEqual(e.source_events, [])

    def test_readable_output_is_quiet_and_keeps_rejection_reason(self):
        lines = []
        r = ConsoleReporter(write=lines.append)
        status = dict(
            song="Artist - Song",
            lighting_mode="album-art-ambient",
            generation=dict(enabled=True, capture_ready=True, state="prearmed"),
        )
        r.status(status, 0)
        count = len(lines)
        r.status(status, 5)
        self.assertEqual(len(lines), count)
        r.event("rejected", dict(artist="Artist", title="Song"), reason="early_track_change_or_skip")
        self.assertIn("natural ending", lines[-1])
        lines = []
        ConsoleReporter(json_status=True, write=lines.append).status(status)
        self.assertEqual(json.loads(lines[0]), status)


class GaplessStarts(unittest.TestCase):
    def events(self, stamp=31.25):
        mixing = MixingEvidence(client=object())
        mixing.host = dict(spa_sha256=KNOWN_SPA_SHA256)
        mixing.read = lambda path: dict(enabled=False, effectiveEnabled=False, skipEnabled=False)
        with patch(
            "roomsync.audio.cider_compat.time.perf_counter",
            side_effect=[stamp - 0.7, stamp - 0.69, stamp - 0.1, stamp - 0.09],
        ):
            mixing.poll()
            mixing.poll()
        return CompatiblePlaybackEvents(mixing=mixing)

    def raw(self, kind="transitionStarted", outgoing="catalog-1", incoming="next"):
        return dict(type="playbackStatus." + kind, data=dict(mode="crossfade", to=incoming, **{"from": outgoing}))

    def pair(self, stamp=31.25, outgoing="catalog-1", incoming="next"):
        events = self.events(stamp)
        events.deliver(stamp, self.raw(outgoing=outgoing, incoming=incoming))
        started = events.items.get_nowait()[1]
        events.deliver(stamp + 0.08, self.raw("transitionCompleted", outgoing, incoming))
        return started, events.items.get_nowait()[1]

    def outgoing(self, stale_counter=False):
        take = fixtures.Readiness().at_end()
        if stale_counter:
            take.previous = Observation(31.19, 31.2, track(duration_ms=20000, current_time_s=18.739))
        started, completed = self.pair()
        take.source_event(31.25, started)
        take.source_event(31.33, completed)
        take.observe(fixtures.Readiness().next_obs(31.4, 0.0, "playing"))
        take.observe(fixtures.Readiness().next_obs(31.5, 0.0, "playing"))
        take.observe(fixtures.Readiness().next_obs(33.5, 1.0, "playing"))
        take.tick(33.6)
        return take

    def test_known_off_host_preserves_raw_pair_and_discloses_microfade(self):
        started, completed = self.pair()
        self.assertEqual(started["type"], GAPLESS_START)
        self.assertEqual(started["data"]["raw_data"], self.raw()["data"])
        self.assertEqual(completed["type"], COMPLETION)
        self.assertEqual(completed["data"]["gapless_start"], started["data"])
        self.assertEqual(completed["data"]["known_gapless_microfade_s"], 0.04)
        self.assertFalse(completed["data"]["independently_unmixed_pcm"])

    def test_unknown_enabled_stale_or_ambiguous_start_is_never_attested(self):
        for problem in ("unknown", "enabled", "stale", "missing-from", "same-recording", "automix"):
            with self.subTest(problem=problem):
                events = self.events()
                message = self.raw()
                if problem == "unknown":
                    events.mixing.host = {}
                if problem == "enabled":
                    events.mixing.read = lambda path: dict(enabled=True, effectiveEnabled=True, skipEnabled=True)
                    events.mixing.poll()
                if problem == "stale":
                    events.mixing.samples.clear()
                if problem == "missing-from":
                    message["data"]["from"] = None
                if problem == "same-recording":
                    message["data"]["to"] = "catalog-1"
                if problem == "automix":
                    message["data"]["mode"] = "automix"
                events.deliver(31.25, message)
                self.assertEqual(events.items.get_nowait()[1], message)

    def test_cancelled_changed_settings_duplicate_or_mismatched_pair_is_rejected(self):
        for problem in ("cancelled", "settings", "duplicate", "from", "to", "late"):
            with self.subTest(problem=problem):
                events = self.events()
                events.deliver(31.25, self.raw())
                events.items.get_nowait()
                message = self.raw("transitionCompleted")
                stamp = 31.33
                if problem == "cancelled":
                    message["data"]["to"] = None
                if problem == "settings":
                    events.deliver(31.27, dict(type="audioStatus.crossfadeChanged", data={}))
                    events.items.get_nowait()
                if problem == "duplicate":
                    events.deliver(31.27, self.raw())
                    events.items.get_nowait()
                if problem == "from":
                    message["data"]["from"] = "other"
                if problem == "to":
                    message["data"]["to"] = "other"
                if problem == "late":
                    stamp = 33.0
                events.deliver(stamp, message)
                self.assertEqual(events.items.get_nowait()[1]["type"], "playbackStatus.transitionCompleted")

    def test_outgoing_pair_still_needs_observed_coherent_next_identity(self):
        for stale in (False, True):
            with self.subTest(stale_counter=stale):
                take = self.outgoing(stale)
                self.assertTrue(take.done)
                self.assertIsNone(take.failure)
                self.assertEqual(take.source_events[0]["boundary_accepted"], "coherent-observed-outgoing-end")
                self.assertIsNotNone(take.end_pair)

    def test_incoming_observed_zero_accepts_pair_that_started_before_selection(self):
        take = fixtures.Readiness().prepared()
        take.wait_observation(Observation(13.19, 13.2, track(state="paused", duration_ms=20000)))
        started, completed = self.pair(13.25, "old", "catalog-1")
        take.source_event(13.25, started)
        take.observe(Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=0.01)))
        take.source_event(13.33, completed)
        take.observe(Observation(15.29, 15.3, track(duration_ms=20000, current_time_s=2.0)))
        take.tick(15.4)
        self.assertIsNone(take.failure)
        self.assertEqual(take.source_events[0]["boundary_accepted"], "observed-incoming-zero")

    def test_mid_song_start_and_missing_completion_cannot_create_an_ending(self):
        take = fixtures.Readiness().prepared()
        take.wait_observation(Observation(13.19, 13.2, track(state="paused", duration_ms=20000)))
        take.observe(Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=0.01)))
        take.source_event(13.35, self.pair(13.35)[0])
        self.assertEqual(take.failure, "compatibility_gapless_start_not_at_observed_boundary")
        take = fixtures.Readiness().at_end()
        take.source_event(31.25, self.pair()[0])
        take.observe(fixtures.Readiness().next_obs(31.4, 0.0, "playing"))
        take.observe(fixtures.Readiness().next_obs(31.5, 0.0, "playing"))
        take.tick(32.8)
        self.assertEqual(take.failure, "compatibility_gapless_transition_unresolved")

    def test_paired_handoff_can_wait_for_the_existing_stale_counter_policy(self):
        take = fixtures.Readiness().at_end()
        started, completed = self.pair()
        take.source_event(31.25, started)
        take.observe(fixtures.Readiness().next_obs(31.3))
        take.source_event(31.33, completed)
        for stamp in (32.0, 32.5, 33.0, 34.0):
            take.observe(fixtures.Readiness().next_obs(stamp))
            take.tick(stamp)
        self.assertIsNone(take.failure)
        take.observe(fixtures.Readiness().next_obs(34.1, 0.0))
        take.observe(fixtures.Readiness().next_obs(34.2, 0.0))
        take.tick(34.3)
        self.assertTrue(take.done)
        self.assertIsNone(take.failure)
        self.assertEqual(take.source_events[0]["boundary_accepted"], "coherent-observed-outgoing-end")

    def test_provisional_playback_accepts_only_its_observed_incoming_pair(self):
        from roomsync.audio.provisional_playback import ProvisionalSession

        entry = dict(fixtures.bundle(), bundle_sha256="authored", timeline_sha256="authored")
        for target, accepted in (("catalog-1", True), ("other", False)):
            with self.subTest(target=target):
                now = time.perf_counter()
                started, completed = self.pair(now + 0.01, "old", target)

                class Events:
                    failure = None

                    def __init__(self):
                        self.items = queue.Queue()
                        self.items.put((now + 0.01, started))
                        self.items.put((now + 0.09, completed))

                    def start(self):
                        pass

                    def stop(self):
                        return True

                class Capture:
                    failure = None

                    def __init__(self, *args):
                        self.items = queue.Queue()

                    def start(self):
                        pass

                    def stop(self):
                        return True

                    def evidence(self):
                        return {}

                session = ProvisionalSession(
                    entry,
                    Observation(now, now, track(duration_ms=20000)),
                    events_factory=Events,
                    capture_factory=Capture,
                    domain_check=lambda: {},
                    root_selector=lambda: None,
                )
                try:
                    session.start()
                    deadline = time.perf_counter() + 1
                    while not session.reason and not session.report.get("compatible_transition_completions"):
                        self.assertLess(time.perf_counter(), deadline)
                        time.sleep(0.002)
                    if accepted:
                        self.assertIsNone(session.reason)
                        self.assertEqual(len(session.report["compatible_gapless_starts"]), 1)
                        self.assertEqual(len(session.report["compatible_transition_completions"]), 1)
                    else:
                        self.assertEqual(session.reason, "compatibility_gapless_start_not_at_observed_boundary")
                finally:
                    self.assertTrue(session.stop())

    def test_completed_generation_keeps_microfade_provenance(self):
        from roomsync.audio.auto_generation import AutomaticGeneration
        from roomsync.audio.provisional_playback import ProvisionalCache

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(
                ProvisionalCache(root / "approximate-v1"),
                evidence_dir=root / "evidence",
                analyzer=fixtures.fake_analyzer,
                reporter=ConsoleReporter(write=lambda line: None),
            )
            result = service._generate(self.outgoing())
            self.assertNotIn("generation_failure", result)
            self.assertIn("published_path", result)
            provenance = result["provenance"]["cider_gapless_handoffs"]
            self.assertEqual(provenance["known_host_microfade_s"], 0.04)
            self.assertFalse(provenance["independently_unmixed_pcm"])


if __name__ == "__main__":
    unittest.main()
