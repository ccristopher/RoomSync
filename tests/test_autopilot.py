"""RoomSync autopilot tests."""

from __future__ import annotations
import sys
import asyncio
from dataclasses import replace
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch
from roomsync.engine.ambient import AmbientScene, FALLBACK, PaletteLoader, extract_palette
from roomsync.engine.autopilot import Autopilot, InstanceLock, automatic_acquisition_allowed
from roomsync.engine.cache import ShowCache, TrackIdentity, digest
from roomsync.engine.choreography import ChoreographyPlayer, CiderTimelineClock
from roomsync.audio.capture import AudioPacket
from roomsync.audio.capture_timeline import SampleTimeline
from roomsync.audio.feature_recorder import SongFeatureProfile
from roomsync.audio.loopback import Process, ProcessLoopbackCapture, select_cider_audio, select_cider_tree
from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController
from unittest.mock import Mock
from roomsync.audio.auto_generation import AutomaticGeneration
from roomsync.audio.provisional_playback import ProvisionalCache
from roomsync.desktop.state_api import collect
from tests import test_controls as modes
from tests.test_generation import completed, fake_analyzer
from roomsync.engine.choreography import ChoreographyTimeline
from copy import deepcopy
from dataclasses import asdict
from roomsync.engine.console import ConsoleReporter
from roomsync.audio.content_sync import TimingGuard
from roomsync.audio.acquisition import Observation
from tests import test_content_sync as fixtures
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import AsyncMock
from roomsync.engine.autopilot import async_main
from roomsync.audio.content_sync import ContentClock
from array import array
import queue
import threading
from roomsync.audio.cider import CiderClient
from roomsync.audio.continuity import ProcessAudioPacket, ProcessSource
from tests import test_content_sync as provisional_sync
from tests.test_generation import track as gen_track

from tests.fixtures import show, track

pause = sys.modules[__name__]

# --- test_autopilot_cache ---

"""Deterministic Autopilot simulations. No Cider, audio hardware or BLE access."""


def image_bytes(colors):
    from PIL import Image

    image = Image.new("RGB", (64, 64))
    image.putdata([colors[i % len(colors)] for i in range(64 * 64)])
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


class ProcessSelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Process(10, 1, "Cider.exe", "a")
        self.browser = Process(11, 10, "msedgewebview2.exe", "b")
        self.audio = Process(12, 11, "msedgewebview2.exe", "c", True)
        self.other = Process(20, 1, "msedgewebview2.exe", "d", True)
        self.rows = [self.root, self.browser, self.audio, self.other]

    def test_actual_renderer_descendant_selected_not_unrelated_webview(self):
        root, audio, tree = select_cider_audio(self.rows)
        self.assertEqual(audio, self.audio)
        self.assertEqual(root, self.root)
        self.assertNotIn(self.other, tree)

    def test_missing_multiple_hosts_rejected(self):
        for rows in ([], self.rows + [replace(self.root, pid=30)]):
            with self.assertRaises(RuntimeError):
                select_cider_tree(rows)

    def test_missing_multiple_audio_renderers_rejected(self):
        for rows in (self.rows[:2], self.rows + [replace(self.audio, pid=13)]):
            with self.assertRaises(RuntimeError):
                select_cider_audio(rows)

    def test_renderer_replacement_and_pid_reuse_change_lifetime_token(self):
        before = select_cider_audio(self.rows)[1]
        for replacement in (replace(self.audio, pid=13), replace(self.audio, created="new")):
            rows = [p for p in self.rows if p != self.audio] + [replacement]
            self.assertNotEqual(select_cider_audio(rows)[1], before)

    def test_no_capture_source_can_enable_automatic_generation(self):
        self.assertFalse(automatic_acquisition_allowed())
        self.assertFalse(ProcessLoopbackCapture.approved_for_automatic_acquisition)

    def test_zero_positions_are_rejected_by_existing_continuity_validator(self):
        profile = SongFeatureProfile(duration_s=0.02, sample_rate_hz=48000)
        completed = []
        mapper = SampleTimeline(profile, 1.0, lambda i, s: completed.append(i))
        mapper.ingest(AudioPacket([0.1] * 480, 0, 1.0))
        mapper.ingest(AudioPacket([0.1] * 480, 0, 1.01))
        self.assertFalse(completed)
        self.assertIn("Duplicate or backward", profile.integrity["errors"][0])
        self.assertFalse(profile.validate_completeness().is_valid)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.cache = ShowCache(self.path / "cache")
        self.identity = TrackIdentity.from_track(track())

    def tearDown(self):
        self.temp.cleanup()

    def seed(self, data=None):
        return self.cache._store_existing(show() if data is None else data, "manual.json")

    def test_exact_show_persists_and_resolves_after_restart(self):
        self.assertTrue(self.seed())
        loaded = ShowCache(self.path / "cache").get(self.identity)
        self.assertEqual(loaded.to_dict()["cues"][1]["label"], "later")
        self.assertEqual(list((self.path / "cache").glob("*.tmp")), [])

    def test_never_matches_recordings_by_title(self):
        self.seed()
        for values in (
            dict(track_id="other"),
            dict(artist="Cover artist"),
            dict(album="Deluxe"),
            dict(duration_ms=10150),
            dict(title="Song (Live)"),
        ):
            self.assertIsNone(self.cache.get(TrackIdentity.from_track(track(**values))))

    def test_duration_tolerance_lookup_preserves_identity_and_integrity_checks(self):
        data = show()
        data.update(title="Signal", artist="RoomSync", duration_s=180.048)
        data["metadata"].update(track_id="track-42", album="Demo EP")
        self.assertTrue(self.seed(data))
        canonical = TrackIdentity("track-42", "Signal", "RoomSync", "Demo EP", 180048)
        nearby = replace(canonical, duration_ms=180000)
        self.assertEqual(self.cache.get(canonical).to_dict(), self.cache.get(nearby).to_dict())
        for changes in (
            dict(track_id="other"),
            dict(title="Signal (Live)"),
            dict(artist="other"),
            dict(album="other"),
            dict(duration_ms=180200),
            dict(duration_ms=179800),
        ):
            self.assertIsNone(self.cache.get(replace(canonical, **changes)))
        path = self.path / "cache" / (canonical.key + ".json")
        entry = json.loads(path.read_text())
        entry["timeline_sha256"] = "bad"
        path.write_text(json.dumps(entry))
        self.assertIsNone(self.cache.get(canonical))
        self.assertIsNone(self.cache.get(nearby))

    def test_mismatched_engine_cache_entry_is_rejected(self):
        self.assertTrue(self.seed())
        path = self.path / "cache" / (self.identity.key + ".json")
        entry = json.loads(path.read_text())
        entry["engine"] = "old-engine"
        path.write_text(json.dumps(entry))
        self.assertIsNone(self.cache.get(self.identity))

    def test_missing_strong_identity_stays_ambient(self):
        for values in (dict(track_id=None), dict(album=""), dict(duration_ms=None), dict(duration_ms=-1)):
            self.assertIsNone(TrackIdentity.from_track(track(**values)))

    def test_diagnostic_incomplete_unsupported_and_experimental_shows_rejected(self):
        for mutate in (
            lambda d: d.update(version="99.0"),
            lambda d: d["metadata"].update(diagnostic_partial=True),
            lambda d: d["metadata"]["input_integrity"].update(full_song_suitable=False),
            lambda d: d["metadata"]["input_integrity"].update(coverage_pct=99.99),
            lambda d: d["metadata"].update(verification=dict(experimental=True)),
        ):
            data = show()
            mutate(data)
            self.assertFalse(self.seed(data))

    def test_corruption_wrong_engine_identity_and_hash_are_rejected(self):
        self.seed()
        path = self.path / "cache" / (self.identity.key + ".json")
        original = json.loads(path.read_text())
        for key, value in (("engine", "future-engine"), ("schema", 2), ("timeline_sha256", "bad"), ("identity", {})):
            path.write_text(json.dumps(dict(original, **{key: value})))
            self.assertIsNone(self.cache.get(self.identity))
        path.write_text("{broken")
        self.assertIsNone(self.cache.get(self.identity))

    def test_payload_identity_is_checked_even_with_updated_digest(self):
        self.seed()
        path = self.path / "cache" / (self.identity.key + ".json")
        entry = json.loads(path.read_text())
        entry["timeline"]["metadata"]["track_id"] = "other"
        entry["timeline_sha256"] = digest(entry["timeline"])
        path.write_text(json.dumps(entry))
        self.assertIsNone(self.cache.get(self.identity))

    def test_atomic_write_failure_keeps_previous_show_and_cleans_scratch(self):
        self.seed()
        path = self.path / "cache" / (self.identity.key + ".json")
        before = path.read_bytes()
        with patch("roomsync.engine.cache.os.replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                self.seed()
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(list((self.path / "cache").glob("*.tmp")), [])

    def test_discovery_imports_only_compatible_show_without_modifying_source(self):
        source = self.path / "source"
        source.mkdir()
        file = source / "show.json"
        file.write_text(json.dumps(show()))
        before = file.read_bytes()
        (source / "broken.json").write_text("{}")
        self.cache.import_existing([source])
        self.cache.import_existing([source])
        self.assertEqual(self.cache.imported, 1)
        self.assertEqual(file.read_bytes(), before)


class AmbientTests(unittest.TestCase):
    def test_multicolor_art_produces_distinct_deterministic_palette(self):
        data = image_bytes([(210, 50, 70)] * 3 + [(40, 110, 200)])
        palette = extract_palette(data)
        self.assertEqual(palette, extract_palette(data))
        self.assertNotEqual(palette.dominant, palette.accent)

    def test_gray_black_white_are_useful_warm_neutrals(self):
        levels = []
        for color, bounds in (
            ((0, 0, 0), (75, 95)),
            ((127, 127, 127), (135, 160)),
            ((255, 255, 255), (195, 220)),
        ):
            palette = extract_palette(image_bytes([color]))
            self.assertEqual(palette.source, "monochrome-warm-neutral")
            r, g, b = palette.dominant
            self.assertEqual((r, g), (g, b))
            ar, ag, ab = palette.accent
            self.assertEqual((ar, ag), (ag, ab))
            self.assertTrue(bounds[0] <= r <= bounds[1], (color, palette.dominant))
            self.assertNotEqual(palette.dominant, palette.accent)
            levels.append(r)
        self.assertLess(levels[0], levels[1])
        self.assertLess(levels[1], levels[2])

    def test_white_cream_cool_white_preserve_undertones(self):
        pure_white = extract_palette(image_bytes([(255, 255, 255)]))
        warm_white = extract_palette(image_bytes([(255, 245, 228)]))
        cream = extract_palette(image_bytes([(250, 232, 190)]))
        cool_white = extract_palette(image_bytes([(228, 240, 255)]))

        self.assertEqual(pure_white.source, "monochrome-warm-neutral")
        self.assertEqual(pure_white.dominant[0], pure_white.dominant[1])
        self.assertEqual(pure_white.dominant[1], pure_white.dominant[2])

        for warm in (warm_white, cream):
            self.assertEqual(warm.source, "monochrome-warm-neutral")
            self.assertGreater(warm.dominant[0], warm.dominant[1])
            self.assertGreater(warm.dominant[1], warm.dominant[2])
            self.assertGreaterEqual(warm.dominant[2], 150)
            self.assertGreater(warm.accent[0], warm.accent[2])

        self.assertEqual(cool_white.source, "monochrome-warm-neutral")
        self.assertGreater(cool_white.dominant[2], cool_white.dominant[1])
        self.assertGreaterEqual(cool_white.dominant[1], cool_white.dominant[0])
        self.assertGreaterEqual(cool_white.dominant[0], 150)

    def test_white_cover_with_dark_text_and_small_badge_stays_neutral(self):
        from PIL import Image

        image = Image.new("RGB", (64, 64), (252, 252, 252))
        # ~12% dark typography block (16x32 = 512 / 4096 = 12.5%)
        image.paste((20, 20, 20), (8, 16, 24, 48))
        # ~3% small colored badge (11x11 = 121 / 4096 = 2.95%)
        image.paste((220, 30, 30), (48, 48, 59, 59))
        stream = io.BytesIO()
        image.save(stream, format="PNG")

        palette = extract_palette(stream.getvalue())
        self.assertEqual(palette.source, "monochrome-warm-neutral")
        self.assertGreaterEqual(min(palette.dominant), 190)
        self.assertLessEqual(max(palette.dominant) - min(palette.dominant), 5)

    def test_colorful_artwork_with_white_or_cream_background_stays_vibrant(self):
        from PIL import Image

        for bg, fg in (((255, 255, 255), (220, 40, 120)), ((250, 232, 190), (0, 200, 255))):
            image = Image.new("RGB", (64, 64), bg)
            # 25% vibrant central subject (32x32 = 1024 / 4096)
            image.paste(fg, (16, 16, 48, 48))
            stream = io.BytesIO()
            image.save(stream, format="PNG")

            palette = extract_palette(stream.getvalue())
            self.assertEqual(palette.source, "artwork-dominant-and-accent")
            self.assertGreaterEqual(max(palette.dominant) - min(palette.dominant), 70)

    def test_missing_malformed_or_unsupported_art_never_breaks_lighting(self):
        loader = PaletteLoader()
        self.assertEqual(loader.load(track()), FALLBACK)
        self.assertEqual(loader.load(track(artwork_url="file:///private")), FALLBACK)
        with patch("roomsync.engine.ambient.urlopen", side_effect=OSError("network")):
            self.assertEqual(loader.load(track(artwork_url="https://is1-ssl.mzstatic.com/test")), FALLBACK)
        with self.assertRaises(Exception):
            extract_palette(b"not an image")

    def test_palette_change_is_gradual_and_brightness_is_restrained(self):
        scene = AmbientScene()
        previous = None
        for i in range(120):
            colors, levels, upper = scene.frame(i * 0.5)
            if previous:
                self.assertLessEqual(max(abs(a - b) for k in colors for a, b in zip(colors[k], previous[k])), 5)
            self.assertLessEqual(max(levels.values()), 28)
            previous = colors
        self.assertNotEqual(scene.colors["h6076"], scene.upper)


class AutopilotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cache = ShowCache(Path(self.temp.name) / "cache")
        self.cache._store_existing(show(), "manual")
        self.devices = [
            MockUnifiedLight(k, "sim", short_name=k, sim_latency_ms=0) for k in ("h6076", "h617a", "zengge")
        ]
        self.controller = UnifiedLightingController(self.devices)
        await self.controller.connect_all()
        self.runner = Autopilot(self.controller, self.cache)

    async def asyncTearDown(self):
        await self.controller.disconnect_all()
        self.temp.cleanup()

    def observe(self, **values):
        self.runner.observe(track(**values))

    async def test_cached_show_uses_production_clock_and_player(self):
        self.observe()
        await self.runner.render_step()
        self.assertIsInstance(self.runner.player, ChoreographyPlayer)
        self.assertIsInstance(self.runner.clock, CiderTimelineClock)
        self.assertEqual(self.devices[0].last_color, (100, 50, 20))

    async def test_duplicate_samples_never_restart_or_duplicate_cues(self):
        self.observe()
        await self.runner.render_step()
        player = self.runner.player
        for i in range(10):
            self.observe()
            await self.runner.render_step()
        self.assertIs(self.runner.player, player)
        self.assertEqual(self.runner.show_starts, 1)

    async def test_pause_resume_seek_replay_reuse_scheduler(self):
        self.observe()
        await self.runner.render_step()
        player = self.runner.player
        self.observe(state="paused")
        before = [d.send_count for d in self.devices]
        await self.runner.render_step()
        self.assertEqual(before, [d.send_count for d in self.devices])
        self.observe(current_time_s=5.0)
        await self.runner.render_step()
        self.assertEqual(self.devices[0].last_color, (20, 50, 100))
        self.observe(current_time_s=0.0)
        await self.runner.render_step()
        self.assertEqual(self.devices[0].last_color, (100, 50, 20))
        self.assertIs(self.runner.player, player)

    async def test_track_skip_discards_player_and_uses_ambient(self):
        self.observe()
        await self.runner.render_step()
        player = self.runner.player
        self.observe(track_id="unknown")
        await self.runner.render_step()
        self.assertTrue(player._stopped)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, "album-art-ambient")

    async def test_same_id_with_different_recording_metadata_revokes_output(self):
        self.observe()
        await self.runner.render_step()
        epoch = self.runner.epoch
        self.observe(album="Live")
        self.assertGreater(self.runner.epoch, epoch)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        result = await self.runner.lease.set_device_color_mask("h6076", 255, 255, 255, 127)
        self.assertFalse(result.success)

    async def test_mid_command_track_change_cannot_issue_followup_commands(self):
        started = asyncio.Event()
        release = asyncio.Event()
        lamp = self.devices[0]
        original = lamp.set_brightness

        async def blocked(level):
            started.set()
            await release.wait()
            return await original(level)

        lamp.set_brightness = blocked
        self.observe()
        render = asyncio.create_task(self.runner.render_step())
        await started.wait()
        self.observe(track_id="unknown")
        release.set()
        await render
        self.assertNotEqual(lamp.last_color, (100, 50, 20))

    async def test_disconnect_recovery_and_missing_position_never_drive_stale_concert(self):
        self.observe()
        await self.runner.render_step()
        self.runner.observe(None)
        await self.runner.render_step()
        self.assertEqual(self.runner.mode, "disconnected")
        self.assertIsNone(self.runner.player)
        self.observe(current_time_s=None)
        await self.runner.render_step()
        self.assertEqual(self.runner.mode, "album-art-ambient")
        self.observe(current_time_s=float("nan"))
        await self.runner.render_step()
        self.assertTrue(__import__("math").isfinite(self.runner.clock.current_time()))
        self.observe()
        await self.runner.render_step()
        self.assertEqual(self.runner.show_starts, 2)

    async def test_unknown_art_segment_use_and_command_rate(self):
        self.observe(track_id="unknown")
        t = time.perf_counter()
        await self.runner.render_step(t)
        count = sum(d.send_count for d in self.devices)
        for i in range(1, 10):
            await self.runner.render_step(t + i * 0.04)
        self.assertEqual(count, sum(d.send_count for d in self.devices))
        self.assertEqual([row[3] for row in self.devices[0].last_color_masks], [7, 120])
        self.assertTrue(all(90 <= d.last_brightness <= 100 for d in self.devices))

    async def test_slow_artwork_worker_does_not_block_show_and_stale_palette_is_dropped(self):
        import threading

        started = threading.Event()
        release = threading.Event()

        def load(_):
            started.set()
            release.wait(2)
            return replace(FALLBACK, source="old-track")

        self.runner.palette_loader.load = load
        self.observe()
        worker = asyncio.create_task(self.runner.artwork_worker())
        try:
            await asyncio.to_thread(started.wait, 1)
            await self.runner.render_step()
            self.assertEqual(self.runner.mode, "cached-concert")
            self.observe(track_id="unknown")
            release.set()
            await asyncio.sleep(0.02)
            self.assertEqual(self.runner.palette, FALLBACK)
        finally:
            release.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_status_reports_incomplete_work_and_never_claims_automatic_generation(self):
        self.observe(track_id="unknown")
        status = self.runner.status()
        self.assertEqual(status["generation"], "disabled-by-capture-gate")
        self.assertEqual(status["capture_completeness"], "not acquiring")

    async def test_hardware_failure_isolated_from_other_fixtures(self):
        async def fail(*args):
            raise OSError("fixture absent")

        self.devices[0].set_color_mask = fail
        self.observe(track_id="unknown")
        await self.runner.render_step()
        self.assertGreater(self.runner.hardware_failures, 0)
        self.assertGreater(self.devices[1].send_count, 0)

    async def test_shutdown_disconnects_and_leaves_gentle_hold(self):
        class Client:
            def get_playback(self):
                return track(track_id="unknown")

        self.runner.client = Client()
        with patch("builtins.print"):
            await self.runner.run(duration=0.1)
        self.assertTrue(self.runner.closed)
        self.assertTrue(all(not d.is_connected for d in self.devices))
        self.assertTrue(all(d.last_brightness == 20 for d in self.devices))

    async def test_metadata_failure_stops_concert_and_recovers(self):
        class Client:
            calls = 0

            def get_playback(self):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("offline")
                return track()

        self.runner.client = Client()
        worker = asyncio.create_task(self.runner.monitor())
        try:
            await asyncio.sleep(0.05)
            self.assertEqual(self.runner.mode, "disconnected")
            self.assertEqual(self.runner.last_error, "OSError")
            await asyncio.sleep(0.25)
            self.assertEqual(self.runner.mode, "cached-concert")
            self.assertIsNone(self.runner.last_error)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_second_autopilot_instance_cannot_claim_fixtures(self):
        test_lock = "Local\\RoomSyncTest" + uuid.uuid4().hex
        with patch.object(InstanceLock, "name", test_lock), InstanceLock():
            with self.assertRaises(RuntimeError), InstanceLock():
                self.fail("A second owner acquired the same fixture lock")


# --- test_autopilot_control ---

"""control integration: mocked API, authored audio; no hardware."""


class Commands(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = modes.Commands.asyncSetUp
    asyncTearDown = modes.Commands.asyncTearDown
    post = modes.Commands.post

    def service(self):
        service = Mock(enabled=False)
        service.status.return_value = {"enabled": False}
        service.set_enabled.side_effect = lambda value: setattr(service, "enabled", value)
        self.owner.automatic_generation = service
        return service

    def request(self, value=True, request_id="auto"):
        return dict(session_id=self.api.session, request_id=request_id, intent="set-autopilot", autopilot=value)

    def auth(self):
        return dict(self.headers, **{"X-RoomSync-Intent": "set-autopilot"}, Authorization="Bearer " + self.api.token)

    async def test_authenticated_idempotent_and_authoritative(self):
        service = self.service()
        self.assertFalse(collect(self.owner, "s", 1)["generation"]["enabled"])
        for i, value in enumerate((True, False, True, False)):
            req = self.request(value, str(i))
            self.assertEqual((await self.post("/api/v1/autopilot", req, self.auth()))[0], 200)
            self.assertEqual(service.enabled, value)
            self.assertEqual((await self.post("/api/v1/autopilot", req, self.auth()))[0], 200)
        self.assertEqual(service.set_enabled.call_count, 4)
        self.assertEqual(
            (await self.post("/api/v1/autopilot", self.request(True, "3"), self.auth()))[1]["reason"],
            "request_id_conflict",
        )
        await self.api.publish(self.owner)
        state = json.loads(self.api.body)
        self.assertFalse(state["generation"]["enabled"])
        self.assertFalse(state["generation"]["enabled_at_startup"])
        self.assertTrue(state["generation"]["controllable"])

    async def test_validation_auth_restart_unavailable(self):
        for value in (1, 0, "on", None, [], {}):
            self.assertEqual((await self.post("/api/v1/autopilot", self.request(value), self.auth()))[0], 400)
        for headers in (
            self.headers,
            dict(self.auth(), Origin="https://evil.example"),
            dict(self.auth(), Host="evil.example"),
        ):
            self.assertEqual((await self.post("/api/v1/autopilot", self.request(), headers))[0], 403)
        req = self.request()
        req["session_id"] = "old"
        self.assertEqual((await self.post("/api/v1/autopilot", req, self.auth()))[1]["reason"], "engine_restarted")
        self.assertEqual(
            (await self.post("/api/v1/autopilot", self.request(), self.auth()))[1]["reason"], "generation_unavailable"
        )

    async def test_timeout_cannot_apply_late_and_closed_rejects(self):
        service = self.service()
        self.running = False
        await self.render
        self.assertEqual(
            (await self.post("/api/v1/autopilot", self.request(), self.auth()))[1]["reason"], "engine_timeout"
        )
        await self.owner.render_step()
        service.set_enabled.assert_not_called()
        self.owner.closed = True
        self.assertEqual(
            (await self.post("/api/v1/autopilot", self.request(False, "closed"), self.auth()))[1]["reason"],
            "engine_stopped",
        )

    async def test_verified_player_and_controls_survive_toggles(self):
        self.service()
        self.owner.cache.value = ChoreographyTimeline.from_dict(show())
        self.owner.observe(track(current_time_s=4))
        await self.owner.render_step()
        player, clock, epoch = self.owner.player, self.owner.clock, self.owner.epoch
        self.owner.chill = True
        self.owner.master_brightness = 61
        self.owner.fixture_trims["h6076"] = 32
        for i, value in enumerate((True, False, True, False)):
            await self.post("/api/v1/autopilot", self.request(value, str(i)), self.auth())
            self.assertIs(self.owner.player, player)
            self.assertIs(self.owner.clock, clock)
            self.assertEqual(self.owner.epoch, epoch)
            self.assertTrue(self.owner.chill)
            self.assertEqual(self.owner.master_brightness, 61)
            self.assertEqual(self.owner.fixture_trims["h6076"], 32)


class Cancellation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.service = AutomaticGeneration(
            ProvisionalCache(root / "approximate-v1"), evidence_dir=root / "receipts", analyzer=fake_analyzer
        )

    def test_off_on_does_not_revive_recording_or_submit_it(self):
        service = self.service
        take = service._fresh()
        old = take.autopilot_cancel
        service.set_enabled(False)
        service.set_enabled(True)
        self.assertTrue(old.is_set())
        self.assertFalse(service.acquisition_cancel.is_set())
        worker = Mock()
        self.assertIsNone(service.finish_take(take, None, worker))
        worker.submit.assert_not_called()
        self.assertEqual(take.pcm_bytes, 0)

    def test_disable_during_analysis_cannot_publish_even_after_reenable(self):
        service = self.service

        def analyze(*args, **kwargs):
            token = kwargs["cancel_event"]
            service.set_enabled(False)
            service.set_enabled(True)
            self.assertTrue(token.is_set())
            return fake_analyzer(*args, **kwargs)

        service.analyzer = analyze
        take = completed()
        take.autopilot_cancel = service.acquisition_cancel
        record = service._generate(take)
        self.assertEqual(record["generation_failure"], "autopilot_disabled")
        self.assertNotIn("published_path", record)
        self.assertTrue(service.publications.empty())
        self.assertFalse(service.published)
        self.assertEqual(list(service.cache.directory.glob("*.json")), [])
        self.assertEqual(take.pcm_bytes, 0)

    def test_off_prevents_generation_and_tags_queued_metadata(self):
        service = self.service
        service.feed("old", True)
        token = service.metadata.get_nowait()[2]
        service.set_enabled(False)
        self.assertTrue(token.is_set())
        take = completed()
        result = service._generate(take)
        self.assertEqual(result["generation_failure"], "autopilot_disabled")
        self.assertTrue(service.publications.empty())

    def test_reenable_requires_fresh_beginning_observations(self):
        from roomsync.audio.acquisition import Observation

        service = self.service
        service.set_enabled(False)
        service.set_enabled(True)
        prior = Observation(service.enabled_since - 2, service.enabled_since - 1, track(state="paused"))
        take = service._fresh(previous=prior)
        self.assertIsNone(take.previous)
        self.assertIs(take.autopilot_cancel, service.acquisition_cancel)


class LazyStartup(unittest.IsolatedAsyncioTestCase):
    async def test_off_does_not_start_capture_or_queue_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            service = AutomaticGeneration(
                ProvisionalCache(Path(directory) / "approximate-v1"), evidence_dir=Path(directory) / "receipts"
            )
            service.set_enabled(False)
            service.start = Mock(side_effect=AssertionError("native capture must stay unstarted"))
            owner = modes.Modes().owner()
            owner.automatic_generation = service
            worker = asyncio.create_task(owner.generation_worker())
            try:
                service.feed(None, True)
                await asyncio.sleep(0.03)
                self.assertTrue(service.metadata.empty())
                service.start.assert_not_called()
            finally:
                owner.closed = True
                await worker


# --- test_autopilot_counter_recovery ---

"""Recover playlist-navigation counter stalls with fresh content ownership."""


class GuardedSession(fixtures.FakeSession):
    def __init__(self, bundle, observation):
        super().__init__(bundle, observation)
        self.guard = TimingGuard(asdict(TrackIdentity.from_track(observation.track)))
        self.guard.observe(observation)

    def feed(self, observation):
        if not self.valid:
            return
        super().feed(observation)
        problem = self.guard.observe(observation)
        if problem:
            self.revoke(problem)


class CounterRecovery(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.Lifecycle.setUpClass.__func__)

    async def asyncSetUp(self):
        await fixtures.Lifecycle.asyncSetUp(self)
        GuardedSession.live = GuardedSession.peak = 0
        GuardedSession.instances = []
        self.runner.session_factory = GuardedSession
        self.began = time.perf_counter()

    async def asyncTearDown(self):
        await fixtures.Lifecycle.asyncTearDown(self)

    async def sample(self, position, elapsed, *, identity="provisional", error=None):
        stamp = self.began + elapsed
        track = fixtures.track(track_id=identity, duration_ms=20000, current_time_s=position)
        self.runner.observe(track, stamp, observation=Observation(stamp, stamp, track, error=error))
        deadline = time.perf_counter() + 2
        while self.runner.content_key != self.runner.desired_content_key():
            self.assertLess(time.perf_counter(), deadline)
            await asyncio.sleep(0.002)
        await self.runner.render_step(stamp)

    async def test_backward_playlist_selection_recovers_after_two_real_advances(self):
        await self.sample(12.0, 0.0, identity="unknown")
        await self.sample(0.0, 0.1)
        old = self.runner.content_session
        await self.sample(0.0, 2.7)
        self.assertEqual(old.reason, "stalled_counter")
        self.assertEqual(self.runner.mode, "album-art-ambient")
        await self.sample(0.5, 3.2)
        self.assertIs(self.runner.content_session, old)
        await self.sample(1.5, 4.2)
        fresh = self.runner.content_session
        self.assertIsNot(fresh, old)
        self.assertTrue(old.stopped)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        self.assertTrue(fresh.report["counter_recovery"]["fresh_content_lock_required"])
        self.assertEqual(GuardedSession.peak, 1)
        fresh.lock(3.0, self.began + 4.2)
        await self.runner.render_step(self.began + 4.2)
        await self.runner.render_step(self.began + 4.9)
        self.assertIs(self.runner.player.clock, fresh.clock)
        self.assertEqual(list(self.runner.cue_callbacks), [])

    async def test_locked_stall_recovery_does_not_replay_consumed_cues(self):
        for position in (5.0, 7.0):
            cue = deepcopy(self.entry["timeline"]["cues"][-1])
            cue.update(time_s=position, label=f"cue {position}")
            self.entry["timeline"]["cues"].append(cue)
        await self.sample(4.0, 0.0)
        old = self.runner.content_session
        old.lock(4.03, self.began)
        await self.runner.render_step(self.began)
        self.assertIs(self.runner.player.clock, old.clock)
        old.clock.now = lambda: self.began + 1.2
        await self.runner.render_step(self.began + 1.2)
        self.assertEqual([r["cue_song_s"] for r in self.runner.cue_callbacks], [5.0])
        await self.sample(4.0, 2.6)
        floor = self.runner._provisional_resume["position_s"]
        self.assertGreater(floor, 5.0)
        await self.sample(5.0, 3.6)
        await self.sample(6.0, 4.6)
        fresh = self.runner.content_session
        fresh.lock(5.1, self.began + 4.6)
        await self.runner.render_step(self.began + 4.6)
        self.assertIsNone(self.runner.player)
        fresh.lock(6.0, self.began + 4.6)
        await self.runner.render_step(self.began + 4.6)
        await self.runner.render_step(self.began + 5.3)
        self.assertIs(self.runner.player.clock, fresh.clock)
        fresh.clock.now = lambda: self.began + 5.7
        await self.runner.render_step(self.began + 5.7)
        self.assertEqual([r["cue_song_s"] for r in self.runner.cue_callbacks], [5.0, 7.0])

    async def test_duplicates_single_tick_and_invalid_metadata_do_not_retry(self):
        await self.sample(0.0, 0.0)
        old = self.runner.content_session
        for elapsed in (2.6, 3.0, 4.0, 5.0, 6.0):
            await self.sample(0.0, elapsed)
        await self.sample(1.0, 6.5)
        self.assertIs(self.runner.content_session, old)
        await self.sample(2.0, 7.5, error="TimeoutError")
        await self.sample(2.0, 7.6)
        await self.sample(3.0, 8.6)
        self.assertIs(self.runner.content_session, old)
        await self.sample(4.0, 9.6)
        self.assertIsNot(self.runner.content_session, old)
        self.assertEqual(len(GuardedSession.instances), 2)

    async def test_audio_or_confidence_failures_remain_latched(self):
        for reason in ("qpc_gap_or_overlap", "held_out_rejected", "unsafe_timing_handoff"):
            await self.sample(0.0, 0.0, identity="unknown")
            await self.sample(0.0, 0.1)
            failed = self.runner.content_session
            failed.revoke(reason)
            for pos in (1.0, 2.0, 3.0):
                await self.sample(pos, pos + 0.1)
            self.assertIs(self.runner.content_session, failed)
            self.assertEqual(self.runner.mode, "album-art-ambient")

    async def test_rejoin_mid_tick_does_not_classify_next_second_as_seek(self):
        await self.sample(4.0, 0.0)
        old = self.runner.content_session
        old.revoke("held_out_content_disagreement")
        await self.sample(4.0, 0.4)
        await self.sample(4.0, 0.8)
        fresh = self.runner.content_session
        self.assertIsNot(fresh, old)
        self.assertFalse(fresh.active)
        await self.sample(5.0, 1.0)
        self.assertIs(fresh, self.runner.content_session)
        self.assertIsNone(fresh.reason)
        await self.sample(9.0, 1.1)
        self.assertIsNot(fresh, self.runner.content_session)

    async def test_shared_capture_epoch_retired_recovers_when_capture_is_ready(self):
        await self.sample(4.0, 0.0)
        old = self.runner.content_session
        old.lock(4.03, self.began)
        await self.runner.render_step(self.began)
        self.assertIs(self.runner.player.clock, old.clock)
        self.assertEqual(self.runner.mode, "provisional-concert")

        # Simulate transient capture stream reset / epoch retirement
        old.revoke("shared_capture_epoch_retired")
        await self.runner.render_step(self.began + 0.1)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        self.assertIsNone(self.runner.player)
        self.assertGreater(self.runner._provisional_resume["position_s"], 4.0)

        # Progress Cider with capture ready
        await self.sample(4.5, 0.5)
        await self.sample(4.9, 0.9)
        fresh = self.runner.content_session
        self.assertIsNot(fresh, old)
        self.assertTrue(old.stopped)
        self.assertEqual(self.runner._capture_recovery_attempts, 1)

        # Re-lock on fresh capture epoch
        fresh.lock(5.0, self.began + 0.9)
        await self.runner.render_step(self.began + 0.9)
        await self.runner.render_step(self.began + 1.6)
        self.assertIs(self.runner.player.clock, fresh.clock)
        self.assertEqual(self.runner.mode, "provisional-concert")

    async def test_recovery_is_bounded_and_new_navigation_resets_the_budget(self):
        await self.sample(0.0, 0.0)
        for pos, stamp in (
            (0.0, 2.6),
            (1.0, 3.6),
            (2.0, 4.6),
            (2.0, 7.2),
            (3.0, 8.2),
            (4.0, 9.2),
            (4.0, 11.8),
            (5.0, 12.8),
            (6.0, 13.8),
        ):
            await self.sample(pos, stamp)
        self.assertEqual(len(GuardedSession.instances), 3)
        self.assertEqual(self.runner._counter_recovery_attempts, 2)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        await self.sample(0.0, 14.0, identity="unknown")
        await self.sample(0.0, 14.1)
        self.assertEqual(self.runner._counter_recovery_attempts, 0)
        self.assertEqual(GuardedSession.peak, 1)


class RecoveryMessages(unittest.TestCase):
    def test_recovery_message_is_emitted_once_when_a_new_attempt_begins(self):
        lines = []
        reporter = ConsoleReporter(write=lines.append)
        reporter.status(dict(provisional_playback=dict(reason="stalled_counter", counter_recovery_attempts=0)), 0.0)
        self.assertTrue(any("Cider stopped updating" in line for line in lines))
        status = dict(provisional_playback=dict(reason=None, counter_recovery_attempts=1))
        reporter.status(status, 1.0)
        count = len(lines)
        reporter.status(status, 2.0)
        self.assertEqual(len(lines), count)
        self.assertEqual(sum("Rechecking audio synchronization" in line for line in lines), 1)

    def test_capture_recovery_message_emitted_when_stream_recovers(self):
        lines = []
        reporter = ConsoleReporter(write=lines.append)
        status = dict(provisional_playback=dict(reason="shared_capture_epoch_retired", capture_recovery_attempts=0))
        reporter.status(status, 0.0)
        status2 = dict(provisional_playback=dict(reason=None, capture_recovery_attempts=1))
        reporter.status(status2, 1.0)
        self.assertTrue(any("Audio capture stream recovered" in line for line in lines))


# --- test_autopilot_mid_song_startup ---

"""Desktop startup and enabling select existing shows without song navigation."""


class MidSongStartup(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = fixtures.Lifecycle.asyncSetUp
    asyncTearDown = fixtures.Lifecycle.asyncTearDown
    observe = fixtures.Lifecycle.observe

    async def test_desktop_launch_selects_current_cached_show_with_generation_off(self):
        root = Path(self.temp.name)
        args = SimpleNamespace(
            state_api_port=8765,
            experimental_provisional_playback=False,
            experimental_generation=False,
            cache_dir=root / "verified",
            provisional_cache_dir=root / "approximate-v1",
            json_status=False,
            dry_run=True,
            provisional_duration_exceptions=None,
            generation_evidence_dir=root / "receipts",
            evidence_output=None,
            provisional_startup="immediate",
            duration=0,
            stop_file=None,
        )
        self.index.entries = {"authored": self.entry}
        self.index.rejected = []
        observed = []

        async def run(owner, **kwargs):
            owner.observe(fixtures.track(track_id="provisional", duration_ms=20000, current_time_s=4.0))
            await owner.render_step()
            self.assertIs(owner.provisional, self.entry)
            self.assertEqual(owner.mode, "provisional-startup")
            self.assertIsNotNone(owner.player)
            self.assertGreaterEqual(owner.player.clock.current_time(), 4.0)
            self.assertEqual(list(owner.cue_callbacks), [])
            self.assertFalse(owner.automatic_generation.enabled)
            self.assertIsNone(owner.automatic_generation.thread.ident)
            observed.append(owner)

        api = Mock()
        api.publish = AsyncMock()
        with (
            patch("roomsync.engine.autopilot.create_concert_controller", new=AsyncMock(return_value=self.controller)),
            patch("roomsync.engine.autopilot.ShowCache", return_value=self.cache),
            patch.object(self.cache, "import_existing"),
            patch("roomsync.audio.provisional_playback.ProvisionalCache", return_value=self.index),
            patch("roomsync.desktop.state_api.StateAPI", return_value=api),
            patch("roomsync.engine.autopilot.Autopilot.run", new=run),
        ):
            await async_main(args)
        self.assertEqual(len(observed), 1)

    async def test_enabling_during_a_song_selects_its_already_saved_show(self):
        service = AutomaticGeneration(self.index, evidence_dir=Path(self.temp.name) / "receipts")
        service.set_enabled(False)
        service.ready = True
        self.runner.automatic_generation = service
        self.runner.provisional_playback_enabled = False
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        self.assertIsNone(self.runner.player)
        result = Future()
        self.runner.pending_mode_commands.append(
            (dict(intent="set-autopilot", autopilot=True, request_id="enable"), result)
        )
        self.runner.apply_mode_commands()
        self.assertEqual(result.result()["status"], "acknowledged")
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.1)
        self.assertIs(self.runner.provisional, self.entry)
        self.assertIsNotNone(self.runner.player)
        self.assertEqual(self.runner.player._last_cue_idx, 1)
        self.assertEqual(list(self.runner.cue_callbacks), [])


# --- test_autopilot_pause_resume ---

"""Provisional pause regressions; no audio, Cider transport, or BLE access."""


class ContentFreeze(unittest.TestCase):
    def test_revocation_freezes_position_and_cannot_be_undone(self):
        now = [100.0]
        clock = ContentClock(90.0, None, now=lambda: now[0])
        clock.revoked = True
        now[0] += 120
        self.assertEqual(clock.current_time(), 10.0)
        clock.revoked = False
        self.assertTrue(clock.is_paused())
        self.assertFalse(clock.is_track_matched())


class PauseResume(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.Lifecycle.setUpClass.__func__)
    observe = fixtures.Lifecycle.observe

    async def asyncSetUp(self):
        await fixtures.Lifecycle.asyncSetUp(self)
        self.runner.client = Mock()

    async def asyncTearDown(self):
        self.assertEqual(self.runner.client.mock_calls, [])
        await fixtures.Lifecycle.asyncTearDown(self)

    async def start_locked(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(4.03, now)
        await self.runner.render_step()
        self.assertIs(self.runner.player.clock, session.clock)
        return session

    async def test_locked_resume_waits_for_fresh_lock_and_never_rewinds_cue(self):
        for position in (5.0, 7.0):
            cue = deepcopy(self.entry["timeline"]["cues"][-1])
            cue.update(time_s=position, label=f"cue {position}")
            self.entry["timeline"]["cues"].append(cue)
        first = await self.start_locked()
        first.clock.now = lambda: first.report["lock"]["acquired_perf_s"] + 1.2
        await self.runner.render_step()
        self.assertEqual([r["cue_song_s"] for r in self.runner.cue_callbacks], [5.0])
        callbacks = list(self.runner.cue_callbacks)
        counts = [d.send_count for d in self.devices]
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.99, state="paused")
        self.assertTrue(first.stopped)
        self.assertEqual([d.send_count for d in self.devices], counts)
        frozen = first.clock.current_time()
        first.clock.now = lambda: time.perf_counter() + 120
        self.assertEqual(first.clock.current_time(), frozen)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.99)
        second = self.runner.content_session
        self.assertIsNot(first, second)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        # A fresh accepted clock behind the consumed cue must also wait.
        now = time.perf_counter()
        second.lock(4.99, now)
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)
        second.lock(6.0, now)
        await self.runner.render_step(now)
        await self.runner.render_step(now + 0.7)
        self.assertIs(self.runner.player.clock, second.clock)
        self.assertEqual(self.runner.player._last_cue_idx, 2)
        self.assertEqual(list(self.runner.cue_callbacks), callbacks)
        self.assertFalse(self.runner.player._active_effects)
        second.clock.now = lambda: now + 1.1
        await self.runner.render_step()
        self.assertEqual([r["cue_song_s"] for r in self.runner.cue_callbacks], [5.0, 7.0])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_pause_before_lock_holds_output_and_cider_resume_skips_backlog(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        counts = [d.send_count for d in self.devices]
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0, state="paused")
        self.assertEqual([d.send_count for d in self.devices], counts)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.2)
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertEqual(list(self.runner.cue_callbacks), [])

    async def test_pause_resume_between_render_ticks_still_requires_fresh_content(self):
        first = await self.start_locked()
        # No renderer tick while paused: observe must capture ownership itself.
        self.runner.observe(
            fixtures.track(track_id="provisional", duration_ms=20000, current_time_s=4.0, state="paused")
        )
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        self.assertTrue(first.stopped)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, "album-art-ambient")

    async def test_failed_relock_stays_closed_and_track_change_clears_resume_floor(self):
        await self.start_locked()
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0, state="paused")
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        failed = self.runner.content_session
        failed.revoke("held_out_rejected")
        for _ in range(3):
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        self.assertIs(self.runner.content_session, failed)
        self.assertIsNone(self.runner.player)
        await self.observe()  # verified recording wins immediately
        self.assertEqual(self.runner.mode, "cached-concert")
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertIsNone(self.runner._provisional_resume)

    async def test_repeated_pause_during_relock_keeps_content_ownership_requirement(self):
        await self.start_locked()
        for _ in range(2):
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0, state="paused")
            counts = [d.send_count for d in self.devices]
            await self.runner.render_step(time.perf_counter() + 120)
            self.assertEqual([d.send_count for d in self.devices], counts)
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
            self.assertIsNone(self.runner.player)
            self.assertTrue(self.runner._provisional_resume["content_owned"])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_verified_pause_resume_keeps_player_and_never_controls_transport(self):
        self.runner.client = Mock()
        await self.observe(current_time_s=4.0)
        player = self.runner.player
        await self.observe(current_time_s=4.0, state="paused")
        self.assertIs(self.runner.player, player)
        frozen = self.runner.clock.current_time()
        self.assertEqual(self.runner.clock.current_time(now_perf=time.perf_counter() + 120), frozen)
        await self.observe(current_time_s=4.1)
        self.assertIs(self.runner.player, player)
        self.assertEqual(self.runner.show_starts, 1)
        self.assertEqual(self.runner.client.mock_calls, [])


# --- test_autopilot_paused_seek ---

"""Intentional seeks must start a new cue traversal, without reusing a lock."""


class PausedSeek(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = pause.PauseResume.asyncSetUp
    asyncTearDown = pause.PauseResume.asyncTearDown
    observe = fixtures.Lifecycle.observe
    start_locked = pause.PauseResume.start_locked

    async def paused(self, position):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=position, state="paused")

    async def relock(self, position):
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(position, now)
        self.assertTrue(session.active)
        await self.runner.render_step(now)
        await self.runner.render_step(now + 0.7)
        self.assertIsNotNone(self.runner.player)
        self.assertIs(self.runner.player.clock, session.clock)
        self.assertAlmostEqual(self.runner.player.clock.current_time(), position)
        return session

    async def test_locked_backward_seek_reconstructs_then_revisited_cue_fires_again(self):
        cue = deepcopy(self.entry["timeline"]["cues"][-1])
        cue.update(time_s=5.0, label="revisited")
        self.entry["timeline"]["cues"].append(cue)
        first = await self.start_locked()
        first.clock.now = lambda: first.report["lock"]["acquired_perf_s"] + 1.2
        await self.runner.render_step()
        self.assertEqual([r["cue_song_s"] for r in self.runner.cue_callbacks], [5.0])
        await self.paused(5.1)
        counts = [d.send_count for d in self.devices]
        await self.paused(4.0)
        await self.paused(1.0)  # last target wins
        self.assertEqual([d.send_count for d in self.devices], counts)
        self.assertTrue(self.runner.clock.is_paused())
        self.assertEqual(self.runner.clock.current_time(), 1.0)
        self.assertFalse(self.runner.clock.current_clock_state.is_seek)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=1.0)
        self.assertIsNone(self.runner.player)  # fresh evidence still required
        second = await self.relock(1.03)
        self.assertTrue(first.stopped)
        self.assertEqual(self.runner.player._last_cue_idx, 0)
        self.assertEqual(self.devices[0].last_color, (100, 50, 20))
        self.assertFalse(self.runner.player._active_effects)
        for position in (2.1, 3.1, 4.1, 5.1):
            second.clock.now = lambda position=position: second.clock.origin + position
            await self.runner.render_step()
        self.assertEqual([r["cue_song_s"] for r in self.runner.cue_callbacks], [5.0, 3.0, 5.0])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_locked_forward_seek_waits_for_lock_and_skips_elapsed_cues(self):
        first = await self.start_locked()
        await self.paused(4.0)
        counts = [d.send_count for d in self.devices]
        await self.paused(9.0)
        self.assertEqual([d.send_count for d in self.devices], counts)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=9.0)
        self.assertIsNone(self.runner.player)
        await self.relock(9.03)
        self.assertTrue(first.stopped)
        self.assertEqual(self.runner.player._last_cue_idx, 1)
        self.assertEqual(list(self.runner.cue_callbacks), [])

    async def test_cider_owned_backward_seek_drops_only_old_traversal_floor(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        await self.paused(4.0)
        await self.paused(1.0)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=1.0)
        self.assertIsNotNone(self.runner.player)
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertEqual(self.runner.player._last_cue_idx, 0)

    async def test_active_backward_and_forward_seeks_retire_content_and_reconstruct(self):
        await self.start_locked()
        for target, index in ((1.0, 0), (9.0, 1)):
            session = self.runner.content_session
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=target)
            self.assertTrue(session.stopped)
            self.assertIsNot(session, self.runner.content_session)
            self.assertIsNotNone(self.runner.player)
            self.assertIs(self.runner.player.clock, self.runner.clock)
            self.assertEqual(self.runner.player._last_cue_idx, index)
        self.assertEqual(list(self.runner.cue_callbacks), [])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_seek_first_reported_on_resume_also_starts_a_new_traversal(self):
        await self.start_locked()
        for target in (1.0, 9.0):
            await self.paused(4.0)
            # No poll saw the seek target while paused. A backward change, or a
            # forward jump beyond possible progress, is still discontinuous.
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=target)
            self.assertIsNone(self.runner.player)
            await self.relock(target + 0.03)

    async def test_small_paused_jitter_and_ordinary_resume_preserve_consumption_floor(self):
        await self.start_locked()
        await self.paused(4.0)
        floor = self.runner._provisional_resume["position_s"]
        await self.paused(3.96)
        self.assertEqual(self.runner._provisional_resume["position_s"], floor)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.1)
        self.assertEqual(self.runner._provisional_resume["position_s"], floor)
        now = time.perf_counter()
        self.runner.content_session.lock(3.99, now)
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)

    async def test_small_drag_steps_accumulate_into_an_observed_paused_seek(self):
        await self.start_locked()
        await self.paused(4.0)
        await self.paused(3.94)
        await self.paused(3.88)
        self.assertEqual(self.runner._provisional_resume["position_s"], 0.0)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=3.88)
        await self.relock(3.88)

    async def test_invalid_paused_observations_cannot_release_consumption_floor(self):
        await self.start_locked()
        await self.paused(4.0)
        floor = self.runner._provisional_resume["position_s"]
        for position, rate, error, delay in (
            (1.0, 2, None, 0),
            (2.0, 1, "failed", 0),
            (3.0, 1, None, 1),
            (float("nan"), 1, None, 0),
        ):
            track = fixtures.track(track_id="provisional", duration_ms=20000, current_time_s=position, state="paused")
            now = time.perf_counter()
            obs = Observation(now - delay, now, track, rate=rate, error=error)
            self.runner.observe(track, now, observation=obs)
            await self.runner.render_step(now)
            self.assertEqual(self.runner._provisional_resume["position_s"], floor)

    async def test_seek_while_waiting_for_resume_lock_retires_pending_session(self):
        await self.start_locked()
        await self.paused(4.0)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        pending = self.runner.content_session
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=1.0)
        self.assertTrue(pending.stopped)
        self.assertIsNone(self.runner.player)
        await self.relock(1.03)
        self.assertEqual(self.runner.player._last_cue_idx, 0)

    async def test_failed_lock_after_paused_seek_stays_ambient(self):
        await self.start_locked()
        await self.paused(4.0)
        await self.paused(1.0)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=1.0)
        session = self.runner.content_session
        session.revoke("held_out_rejected")
        for _ in range(3):
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=1.0)
        self.assertIs(self.runner.content_session, session)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, "album-art-ambient")

    async def test_verified_paused_seeks_reuse_player_and_reconstruct_on_resume(self):
        await self.observe(current_time_s=4.0)
        player = self.runner.player
        for target, index in ((1.0, 0), (8.0, 1)):
            await self.observe(current_time_s=4.0, state="paused")
            counts = [d.send_count for d in self.devices]
            await self.observe(current_time_s=target, state="paused")
            self.assertEqual([d.send_count for d in self.devices], counts)
            await self.observe(current_time_s=target)
            self.assertIs(self.runner.player, player)
            self.assertEqual(player._last_cue_idx, index)
        self.assertEqual(list(self.runner.cue_callbacks), [])


# --- test_seamless_experience ---

"""Regression tests for seamless startup, playback reliability, and live generation hot-swap."""


class SeamlessCiderParsingTests(unittest.TestCase):
    def test_negative_preroll_and_fallback_playback_time(self):
        payload = {
            "data": {
                "state": "playing",
                "time": {"currentTime": -0.012},
                "nowPlaying": {
                    "id": "t1",
                    "name": "Song",
                    "artistName": "Artist",
                    "albumName": "Album",
                    "durationInMillis": 180000,
                },
            }
        }
        parsed = CiderClient._parse_playback_payload(payload)
        self.assertEqual(parsed.current_time_s, 0.0)

        payload["data"]["time"] = {}
        payload["data"]["nowPlaying"]["currentPlaybackTime"] = 14.25
        parsed2 = CiderClient._parse_playback_payload(payload)
        self.assertEqual(parsed2.current_time_s, 14.25)


class SeamlessRecordingAndCaptureTests(unittest.TestCase):
    def test_win32_find_cider_root_runs_without_powershell(self):
        from roomsync.audio import loopback as process_loopback

        with patch("roomsync.audio.loopback.subprocess.run", side_effect=AssertionError("must not spawn powershell")):
            try:
                proc = process_loopback.find_cider_root()
                self.assertEqual(proc.name, "Cider.exe")
                self.assertGreater(proc.pid, 0)
            except RuntimeError as exc:
                self.assertIn("Expected one Cider host", str(exc))

    def test_waiting_for_cider_is_not_a_failure_and_wakes_instantly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            cider_up = threading.Event()
            seen_capture = threading.Event()

            def selector():
                if not cider_up.is_set():
                    raise RuntimeError("Expected one Cider host; found 0. Capture unavailable.")
                return "mock-cider-root"

            class FakeEvents:
                failure = None

                def __init__(self):
                    self.items = queue.Queue()

                def start(self):
                    pass

                def stop(self):
                    return True

            class FakeCapture:
                failure = None

                def __init__(self, r):
                    self.items = queue.Queue()

                def start(self):
                    seen_capture.set()

                def stop(self):
                    return True

                def evidence(self):
                    return {}

            svc = AutomaticGeneration(
                cache,
                evidence_dir=root / "receipts",
                capture_factory=FakeCapture,
                events_factory=FakeEvents,
                root_selector=selector,
                domain_check=lambda: {},
            )
            svc.start()
            try:
                deadline = time.perf_counter() + 2.0
                while svc.state != "waiting-for-cider" and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertEqual(svc.state, "waiting-for-cider")
                self.assertIsNone(svc.failure)

                # Cider launches -> notify wakes capture well under 0.3s (no 3s retry sleep)
                t0 = time.perf_counter()
                cider_up.set()
                svc.notify_cider_available()
                self.assertTrue(seen_capture.wait(0.5))
                self.assertLess(time.perf_counter() - t0, 0.4)
            finally:
                self.assertTrue(svc.stop())

    def test_idle_qpc_gap_reanchors_without_killing_capture_when_no_subscribers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            cap_starts = 0
            cap_ref = {}

            class FakeEvents:
                failure = None

                def __init__(self):
                    self.items = queue.Queue()

                def start(self):
                    pass

                def stop(self):
                    return True

            class FakeCapture:
                failure = None

                def __init__(self, r):
                    nonlocal cap_starts
                    cap_starts += 1
                    self.items = queue.Queue()
                    self.closed = False
                    cap_ref["cap"] = self

                def start(self):
                    pass

                def stop(self):
                    self.closed = True
                    return True

                def evidence(self):
                    return {}

            svc = AutomaticGeneration(
                cache,
                evidence_dir=root / "receipts",
                capture_factory=FakeCapture,
                events_factory=FakeEvents,
                root_selector=lambda: "mock-root",
                domain_check=lambda: {},
            )
            svc.start()
            try:
                deadline = time.perf_counter() + 2.0
                while not svc.ready and time.perf_counter() < deadline:
                    time.sleep(0.01)
                src = ProcessSource("idle-reanchor", 10, 123)
                p0 = ProcessAudioPacket(array("f", [0.0]) * 480, src, 100_000_000, 0, 0, time.perf_counter())
                p2 = ProcessAudioPacket(array("f", [0.0]) * 480, src, 100_200_000, 0, 0, time.perf_counter())
                cap_ref["cap"].items.put(p0)
                cap_ref["cap"].items.put(p2)
                deadline = time.perf_counter() + 2.0
                while (
                    not any(e.get("kind") == "idle_qpc_reanchor" for e in svc.events) and time.perf_counter() < deadline
                ):
                    time.sleep(0.01)
                self.assertTrue(any(e.get("kind") == "idle_qpc_reanchor" for e in svc.events))
                self.assertIsNone(svc.failure)
                self.assertEqual(cap_starts, 1)
                self.assertFalse(cap_ref["cap"].closed)
            finally:
                self.assertTrue(svc.stop())


class SeamlessPlaybackAndHotSwapTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_absent_ble_fixture_does_not_delay_present_fixture_auto_connect(self):
        # Even if a present fixture missed the startup BLE scan, it still connects
        # automatically and clears disconnected_fixtures immediately while an absent
        # fixture is still timing out in parallel.
        present = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="H617A", sim_latency_ms=0)
        present._found_in_scan = False
        absent_gate = asyncio.Event()
        absent = MockUnifiedLight("Govee H6076 Floor Lamp (BLE)", "BLE", short_name="H6076", sim_latency_ms=0)
        absent._found_in_scan = False

        async def slow_fail():
            await absent_gate.wait()
            raise RuntimeError("out of range")

        absent.connect = slow_fail

        with tempfile.TemporaryDirectory() as directory:
            controller = UnifiedLightingController([present, absent])
            runner = Autopilot(controller, ShowCache(Path(directory) / "verified"))
            runner.disconnected_fixtures.update({"h617a", "h6076"})
            task = asyncio.create_task(runner.connect_fixtures())
            deadline = time.perf_counter() + 1.0
            while not present.is_connected and time.perf_counter() < deadline:
                await asyncio.sleep(0.01)
            self.assertTrue(present.is_connected)
            self.assertNotIn("h617a", runner.disconnected_fixtures)
            self.assertIn("h6076", runner.disconnected_fixtures)
            self.assertFalse(task.done())
            absent_gate.set()
            await task
            self.assertIn("h6076", runner.disconnected_fixtures)
            self.assertFalse(absent.is_connected)
            await controller.disconnect_all()

    async def test_generation_worker_hot_swaps_show_live_for_returned_song(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            service = AutomaticGeneration(cache, evidence_dir=root / "receipts", analyzer=fake_analyzer)
            verified = ShowCache(root / "verified")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            await controller.connect_all()
            runner = Autopilot(controller, verified, provisional_cache=cache, automatic_generation=service)

            # User went back to the track while generation is still running
            t0 = time.perf_counter()
            runner.observe(gen_track(duration_ms=20000, current_time_s=6.0), now=t0)
            await runner.render_step(t0)
            self.assertEqual(runner.mode, "album-art-ambient")
            self.assertIsNone(runner.provisional)

            # Background generation finishes and publishes the bundle
            result = await asyncio.to_thread(service._generate, completed())
            path = Path(result["published_path"])
            await asyncio.to_thread(cache.admit_path, path)
            adopted = runner._adopt_published_provisional()
            self.assertTrue(adopted)
            self.assertIsNotNone(runner.provisional)
            self.assertEqual(runner.mode, "provisional-startup")

            # Smooth 0.6s crossfade completes into live concert player at 6s
            await runner.render_step(t0 + 0.1)
            await runner.render_step(t0 + 0.8)
            self.assertIsNotNone(runner.player)
            self.assertEqual(runner.show_starts, 1)
            await controller.disconnect_all()

    async def test_transient_bad_startup_poll_does_not_strand_provisional_playback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            service = AutomaticGeneration(cache, evidence_dir=root / "receipts", analyzer=fake_analyzer)
            result = await asyncio.to_thread(service._generate, completed())
            await asyncio.to_thread(cache.admit_path, result["published_path"])

            verified = ShowCache(root / "verified")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            await controller.connect_all()

            created = []

            class TrackingSession(provisional_sync.FakeSession):
                def __init__(self, bundle, obs):
                    super().__init__(bundle, obs)
                    created.append(obs)

            runner = Autopilot(
                controller,
                verified,
                provisional_cache=cache,
                session_factory=TrackingSession,
            )
            worker = asyncio.create_task(runner.content_worker())
            try:
                t0 = time.perf_counter()
                # First Cider poll when song starts has rate=0 (buffering)
                bad_obs = Observation(t0, t0, gen_track(duration_ms=20000, current_time_s=0.0), rate=0)
                runner.observe(bad_obs.track, t0, observation=bad_obs)
                await asyncio.sleep(0.04)
                # Must NOT spawn a DOA session on the buffering poll
                self.assertEqual(len(created), 0)

                # 100ms later Cider reports rate=1 -> session spawns & concert starts seamlessly!
                good_obs = Observation(t0 + 0.1, t0 + 0.1, gen_track(duration_ms=20000, current_time_s=0.1), rate=1)
                runner.observe(good_obs.track, t0 + 0.1, observation=good_obs)
                deadline = time.perf_counter() + 1.0
                while runner.content_session is None and time.perf_counter() < deadline:
                    await asyncio.sleep(0.01)
                self.assertEqual(len(created), 1)
                self.assertEqual(runner.mode, "provisional-startup")
                await runner.render_step(t0 + 0.1)
                self.assertIsNotNone(runner.player)

                # Even if a transient startup transitionCompleted revokes the session, it auto-recovers!
                old_session = runner.content_session
                old_session.revoke("source_or_transition_event:playbackStatus.transitionCompleted")
                for dt in (0.2, 0.55):
                    obs = Observation(t0 + dt, t0 + dt, gen_track(duration_ms=20000, current_time_s=dt), rate=1)
                    runner.observe(obs.track, t0 + dt, observation=obs)
                deadline = time.perf_counter() + 1.0
                while runner.content_session is old_session and time.perf_counter() < deadline:
                    await asyncio.sleep(0.01)
                self.assertIsNot(runner.content_session, old_session)
                self.assertGreaterEqual(runner._capture_recovery_attempts, 1)
            finally:
                runner.closed = True
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await controller.disconnect_all()


if __name__ == "__main__":
    unittest.main()
