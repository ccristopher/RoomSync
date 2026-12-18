"""Sanitized Windows Cider 4.1 configuration, API, and transition contracts."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from roomsync import cider_transition_compat as compat
from roomsync.cider import CiderAuthError, CiderClient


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
            with patch.multiple(compat, BRIDGE_41=hashlib.sha256(b"bridge").hexdigest(),
                                PLAYER_41=hashlib.sha256(b"player").hexdigest()):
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
        with patch.object(mixing, "read", return_value=off), patch.object(
            compat.time, "perf_counter", side_effect=[1, 1.01, 1.4, 1.41]
        ):
            mixing.poll()
            mixing.poll()
        msg = dict(type="playbackStatus.transitionStarted",
                   data={"mode": "crossfade", "from": "a", "to": "b"})
        events.deliver(1.5, msg)
        self.assertEqual(events.items.get_nowait()[1]["type"], compat.GAPLESS_START)
        events.deliver(1.6, dict(type="audioStatus.automixChanged", data={"enabled": True}))
        self.assertIsNone(mixing.proof(1.7))
        with patch.object(mixing, "read", side_effect=denied(403)):
            mixing.poll()
        self.assertEqual(mixing.failure, "requires_audio_scope")
        self.assertIsNone(mixing.proof(1.8))
