"""RoomSync color and ambient tests."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from PIL import Image
from roomsync.engine.color_extract import (
    extract_dominant_vibrant_color,
    rgb_to_hsl_hsv,
    ArtworkColorCache,
)
from concurrent.futures import Future
from unittest.mock import AsyncMock
from roomsync.engine.autopilot import OutputLease
from roomsync.desktop.state_api import collect
from tests import test_controls as master
from tests import test_controls as power
from tests import test_controls as trim
from tests.fixtures import track
from copy import deepcopy
from unittest.mock import Mock
from roomsync.engine.album_art import musical_levels, scene_levels, KEYS
from roomsync.engine.autopilot import Autopilot
from roomsync.engine.choreography import ChoreographyTimeline
from roomsync.hardware.unified import UnifiedLightingController
from tests.fixtures import show
from tests.test_controls import Light

# --- test_color_extract ---

"""
tests.test_color_extract
~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for deterministic album artwork color extraction and caching.
"""


def _create_solid_image(r: int, g: int, b: int, size: tuple[int, int] = (64, 64)) -> Image.Image:
    """Helper to create a solid RGB image."""
    return Image.new("RGB", size, (r, g, b))


def _create_composite_image(
    bg_color: tuple[int, int, int],
    fg_color: tuple[int, int, int],
    fg_box: tuple[int, int, int, int],
    size: tuple[int, int] = (100, 100),
) -> Image.Image:
    """Helper to create an image with a background color and foreground accent rectangle."""
    img = Image.new("RGB", size, bg_color)
    fg = Image.new("RGB", (fg_box[2] - fg_box[0], fg_box[3] - fg_box[1]), fg_color)
    img.paste(fg, (fg_box[0], fg_box[1]))
    return img


class TestColorMath(unittest.TestCase):
    def test_rgb_to_hsl_hsv_pure_red(self):
        s_hsv, s_hsl, lightness, v = rgb_to_hsl_hsv(255, 0, 0)
        self.assertEqual(s_hsv, 1.0)
        self.assertEqual(s_hsl, 1.0)
        self.assertEqual(lightness, 0.5)
        self.assertEqual(v, 1.0)

    def test_rgb_to_hsl_hsv_black_and_white(self):
        s_hsv_k, _, l_k, v_k = rgb_to_hsl_hsv(0, 0, 0)
        self.assertEqual(s_hsv_k, 0.0)
        self.assertEqual(l_k, 0.0)
        self.assertEqual(v_k, 0.0)

        s_hsv_w, _, l_w, v_w = rgb_to_hsl_hsv(255, 255, 255)
        self.assertEqual(s_hsv_w, 0.0)
        self.assertEqual(l_w, 1.0)
        self.assertEqual(v_w, 1.0)


class TestColorExtraction(unittest.TestCase):
    def test_solid_vibrant_red(self):
        img = _create_solid_image(220, 20, 30)
        r, g, b = extract_dominant_vibrant_color(img)
        # Should match vibrant red bucket
        self.assertGreater(r, 200)
        self.assertLess(g, 50)
        self.assertLess(b, 50)

    def test_avoid_extreme_black_background(self):
        # 80% black background, 20% vibrant cyan accent
        img = _create_composite_image(
            bg_color=(5, 5, 8),
            fg_color=(0, 210, 230),
            fg_box=(20, 20, 80, 80),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # Black should be disqualified in favor of the vibrant cyan accent
        self.assertGreater(b, 180)
        self.assertGreater(g, 160)
        self.assertLess(r, 40)

    def test_avoid_near_white_background(self):
        # 80% white background, 20% vibrant magenta accent
        img = _create_composite_image(
            bg_color=(250, 252, 255),
            fg_color=(230, 20, 140),
            fg_box=(25, 25, 75, 75),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # White should be disqualified in favor of vibrant magenta
        self.assertGreater(r, 180)
        self.assertGreater(b, 100)
        self.assertLess(g, 50)

    def test_avoid_dull_gray_when_vibrant_exists(self):
        # Dull gray background (128, 130, 132), vibrant gold accent (240, 180, 10)
        img = _create_composite_image(
            bg_color=(128, 130, 132),
            fg_color=(240, 180, 10),
            fg_box=(30, 30, 70, 70),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # Gold accent should win over dull gray
        self.assertGreater(r, 200)
        self.assertGreater(g, 150)
        self.assertLess(b, 50)

    def test_grayscale_album_fallback(self):
        # Monochromatic cover with varying grays
        img = _create_composite_image(
            bg_color=(40, 40, 40),
            fg_color=(180, 180, 180),
            fg_box=(20, 20, 80, 80),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # Should gracefully return a clean balanced gray without crashing
        self.assertLessEqual(abs(r - g), 5)
        self.assertLessEqual(abs(g - b), 5)
        self.assertTrue(30 <= r <= 200)

    def test_determinism(self):
        # Running extraction 5 times on the same image yields identical results
        img = _create_composite_image(
            bg_color=(20, 30, 40),
            fg_color=(210, 85, 45),
            fg_box=(20, 20, 80, 80),
        )
        results = [extract_dominant_vibrant_color(img) for _ in range(5)]
        self.assertTrue(all(res == results[0] for res in results))


class TestArtworkCache(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.tmp_path = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_memory_and_disk_cache(self):
        cache = ArtworkColorCache(cache_dir=self.tmp_path)
        test_url = "https://example.com/artwork/album1.jpg"

        # Initially not cached
        self.assertIsNone(cache.get_cached_color(test_url))

        # Create an image file directly in the cache to simulate a download
        h = cache._url_to_hash(test_url)
        img_path = self.tmp_path / f"{h}.img"
        test_img = _create_solid_image(50, 150, 220)
        test_img.save(img_path, format="JPEG")

        # Now get_color_for_artwork should extract from the local file and write cache
        rgb = cache.get_color_for_artwork(test_url)
        self.assertGreater(rgb[2], rgb[0])  # Blue dominant

        # Memory cache should now hit
        self.assertEqual(cache.get_cached_color(test_url), rgb)

        # Disk metadata JSON should exist
        meta_file = self.tmp_path / f"{h}.json"
        self.assertTrue(meta_file.is_file())

        # Reinstantiate new cache pointing to same directory (simulating restart)
        new_cache = ArtworkColorCache(cache_dir=self.tmp_path)
        self.assertEqual(new_cache.get_cached_color(test_url), rgb)


# --- test_color_lock ---

"""Color policy integration with mocked fixtures only."""


def command(owner, color, reset=False):
    f = Future()
    owner.pending_mode_commands.append(
        (
            dict(
                intent="set-fixture-color",
                fixture="h6076",
                color_lock=color,
                reset_trim=reset,
                request_id=str(len(owner.mode_commands)),
            ),
            f,
        )
    )
    return f


class Color(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = master.MasterOutput.asyncSetUp
    asyncTearDown = master.MasterOutput.asyncTearDown

    async def test_scene_coordinates_intensity_segments_and_auto(self):
        before = dict(self.owner.scene_colors)
        command(self.owner, [255, 0, 0])
        await self.owner.render_step()
        self.assertEqual(self.owner.scene_colors, before)
        self.assertEqual(self.devices[0].last_color, (max(before["h6076"]), 0, 0))
        self.assertEqual(self.devices[1].last_color, before["h617a"])
        await self.owner.lease.set_device_color_mask("h6076", 0, 0, 0, 1)
        await self.owner.lease.set_device_color_mask("h6076", 0, 128, 255, 2)
        self.assertEqual(self.owner.lease.devices[0].segments[0], (0, 0, 0))
        self.assertEqual(self.owner.lease.devices[0].segments[1], (0, 128, 255))
        self.assertEqual(self.owner.output_color("h6076", (0, 0, 0)), (0, 0, 0))
        self.assertEqual(self.owner.output_color("h6076", (0, 128, 255)), (255, 0, 0))
        self.owner.fixture_trims["h6076"] = 20
        command(self.owner, [0, 255, 0])
        await self.owner.render_step()
        self.assertEqual(self.owner.fixture_trims["h6076"], 20)
        command(self.owner, None, True)
        await self.owner.render_step()
        self.assertIsNone(self.owner.fixture_color_locks["h6076"])
        self.assertEqual(self.owner.fixture_trims["h6076"], 100)

    async def test_persistence_blackouts_brightness_and_stale_lease(self):
        old = OutputLease(self.owner)
        command(self.owner, [255, 0, 0])
        await self.owner.render_step()
        for level in (0, 100, 20):
            await self.owner.lease.set_brightness_dict({"h6076": level})
            self.assertEqual(self.devices[0].last_brightness, level)
        for mode in ("album-art", "concert"):
            self.owner.pending_mode_commands.append((dict(mode=mode, request_id=mode), Future()))
            self.owner.observe(track(track_id="next"))
            await self.owner.render_step()
            self.assertEqual(collect(self.owner, "s", 1)["lighting"]["fixtures"][0]["color_lock"], (255, 0, 0))
        result = await old.set_colors({"h6076": (255, 255, 255)})
        self.assertFalse(result[0].success)

    async def test_active_impact_keeps_color_lock_and_brightness_envelope(self):
        from roomsync.engine.choreography import ChoreographyCue
        from roomsync.engine.effects import EffectConfig

        self.timeline.cues.append(
            ChoreographyCue(
                time_s=0.5,
                cue_type="effect",
                effect_config=EffectConfig(type="impact", duration=1.0, target_devices=["h6076"]),
            )
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        position = [0.0]
        self.owner.clock.current_time = lambda: position[0]
        command(self.owner, [255, 0, 0])
        await self.owner.render_step()
        levels = []
        for t in (0.49, 0.5, 0.55, 0.65, 0.75, 1.0, 1.5, 2.0):
            position[0] = t
            await self.owner.render_step()
            self.assertEqual(self.devices[0].last_color[1:], (0, 0))
            self.assertEqual(
                self.owner.output_brightness["h6076"],
                self.owner.output_level("h6076", self.owner.authored_brightness["h6076"]),
            )
            levels.append(self.devices[0].last_brightness)
        self.assertGreater(len(set(levels)), 1)

    async def test_failed_dispatch_retries_and_unsafe_deferred_adapter_rejected(self):
        device = self.devices[0]
        original = device.set_color
        original_mask = device.set_color_mask
        device.set_color_mask = AsyncMock(side_effect=RuntimeError("mock color failure"))
        device.set_color = AsyncMock(side_effect=RuntimeError("mock color failure"))
        command(self.owner, [255, 0, 0])
        await self.owner.render_step()
        self.assertEqual(self.owner.fixture_color_locks["h6076"], (255, 0, 0))
        self.assertIn("h6076", self.owner._color_changed)
        device.set_color = original
        device.set_color_mask = original_mask
        self.owner._color_changed["h6076"] -= 1
        await self.owner.render_step()
        self.assertNotIn("h6076", self.owner._color_changed)
        device.double_send = True
        f = command(self.owner, [0, 255, 0])
        await self.owner.render_step()
        self.assertEqual(f.result()["status"], "rejected")
        self.assertEqual(self.owner.fixture_color_locks["h6076"], (255, 0, 0))


class PowerColor(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = power.Power.asyncSetUp
    asyncTearDown = power.Power.asyncTearDown
    enqueue = power.Power.enqueue
    choose = power.Power.choose
    on = power.Power.on

    async def test_off_and_segmented_restore_respect_color_trim(self):
        await self.choose("off")
        counts = [len(d.events) for d in self.lights]
        command(self.owner, [255, 0, 0])
        self.owner.fixture_trims["h6076"] = 10
        await self.owner.render_step()
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        await self.on()
        self.assertLessEqual(self.lights[0].last_brightness, 10)
        self.assertEqual(self.lights[0].last_color[1:], (0, 0))


class API(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = trim.TrimAPI.asyncSetUp
    asyncTearDown = trim.TrimAPI.asyncTearDown
    post = trim.TrimAPI.post

    async def test_scoped_auth_validation_receipts_and_auto(self):
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        headers["X-RoomSync-Intent"] = "set-fixture-color"
        request = dict(
            session_id=self.api.session,
            request_id="color",
            intent="set-fixture-color",
            fixture="h6076",
            color_lock=[255, 0, 0],
        )
        self.assertEqual((await self.post("/api/v1/fixture-color", request))[0], 403)
        for rgb in ([True, 0, 0], [256, 0, 0], [1, 2], "red", {}):
            self.assertEqual((await self.post("/api/v1/fixture-color", dict(request, color_lock=rgb), headers))[0], 400)
        self.assertEqual((await self.post("/api/v1/fixture-color", request, headers))[0], 200)
        self.assertEqual((await self.post("/api/v1/fixture-color", request, headers))[0], 200)
        self.assertEqual(
            (await self.post("/api/v1/fixture-color", dict(request, color_lock=None), headers))[1]["reason"],
            "request_id_conflict",
        )
        self.owner.fixture_trims["h6076"] = 30
        self.assertEqual(
            (
                await self.post(
                    "/api/v1/fixture-color", dict(request, request_id="auto", color_lock=None, reset_trim=True), headers
                )
            )[0],
            200,
        )
        self.assertIsNone(self.owner.fixture_color_locks["h6076"])
        self.assertEqual(self.owner.fixture_trims["h6076"], 100)


# --- test_album_art_music ---

"""verified show presentation, mocked metadata and fixtures only."""


def timeline():
    data = show()
    data["cues"] = [
        dict(time_s=0, devices={"all": dict(color=[255, 0, 0], brightness=20)}),
        dict(time_s=2, transition_s=4, easing="smoothstep", devices={"all": dict(color=[0, 255, 0], brightness=100)}),
        dict(time_s=7, devices={"all": dict(color=[0, 0, 0], brightness=0)}),
    ]
    return ChoreographyTimeline.from_dict(data)


class Presentation(unittest.TestCase):
    def test_scene_fade_sparse_inheritance_and_blackout_floor(self):
        t = timeline()
        before = deepcopy(t.to_dict())
        self.assertEqual(scene_levels(t, 4)["h6076"], 60)
        self.assertEqual(musical_levels(t, 4, dict.fromkeys(KEYS, 20))["h6076"], 32)
        self.assertEqual(musical_levels(t, 9, dict.fromkeys(KEYS, 20))["h6076"], 14)
        t.cues[1].devices["h617a"] = t.cues[0].devices["all"]
        self.assertEqual(scene_levels(t, 6)["h617a"], 20)
        del t.cues[1].devices["h617a"]
        self.assertEqual(t.to_dict(), before)

    def test_only_gentle_blooms_affect_brightness_and_only_their_targets(self):
        t = timeline()
        t.cues = t.cues[:1]
        from roomsync.engine.choreography import ChoreographyCue
        from roomsync.engine.effects import EffectConfig

        bloom = ChoreographyCue(
            time_s=1,
            cue_type="bloom",
            effect_config=EffectConfig(type="bloom", duration=4, target_devices=["h6076"], color=(255, 255, 255)),
        )
        t.cues.append(bloom)
        base = musical_levels(t, 0, dict.fromkeys(KEYS, 20))
        peak = musical_levels(t, 3, dict.fromkeys(KEYS, 20))
        self.assertGreater(peak["h6076"], base["h6076"])
        self.assertEqual(peak["h617a"], base["h617a"])
        self.assertEqual(musical_levels(t, 6, dict.fromkeys(KEYS, 20)), base)
        for kind in ("impact", "accent_flash", "concert_drop", "climax_impact", "twinkle", "sweep"):
            bloom.effect_config = EffectConfig(type=kind)
            self.assertEqual(musical_levels(t, 2, dict.fromkeys(KEYS, 20)), base)
        for params in ({}, {"attack_curve": "instant"}, {"release_curve": "cut"}):
            bloom.effect_config = EffectConfig(type="bloom", duration=0.4 if not params else 4, params=params)
            self.assertEqual(musical_levels(t, 2, dict.fromkeys(KEYS, 20)), base)

    def test_global_brightness_survives_color_only_override(self):
        t = timeline()
        from roomsync.engine.choreography import DeviceLightingTarget

        t.cues[1].devices["h6076"] = DeviceLightingTarget((3, 4, 5))
        self.assertEqual(scene_levels(t, 6)["h6076"], 100)


class Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.timeline = timeline()
        self.cache = Mock()
        self.cache.get.return_value = self.timeline
        self.lights = [Light(key) for key in KEYS]
        self.controller = UnifiedLightingController(self.lights)
        await self.controller.connect_all()
        self.owner = Autopilot(self.controller, self.cache, client=Mock())
        self.owner.selected_mode = "album-art"
        self.owner.observe(track())
        self.position = 0
        self.owner.clock.current_time = lambda: self.position
        self.colors = dict.fromkeys(KEYS, (25, 50, 75))
        self.owner.ambient.frame = Mock(return_value=(self.colors, dict.fromkeys(KEYS, 20), (50, 25, 75)))

    async def asyncTearDown(self):
        self.assertFalse(self.owner.client.mock_calls)
        await self.controller.disconnect_all()

    async def frame(self, wall, position=None):
        if position is not None:
            self.position = position
        await self.owner.render_step(wall)

    async def command(self, **request):
        f = Future()
        self.owner.pending_mode_commands.append((dict(request_id=str(len(self.owner.mode_commands)), **request), f))
        await self.owner.render_step(110)
        self.assertEqual(f.result()["status"], "acknowledged")

    async def test_music_changes_brightness_without_concert_colors_or_player(self):
        before = deepcopy(self.timeline.to_dict())
        levels = []
        for i in range(65):
            await self.frame(100 + i / 8, i / 8)
            levels.append(self.owner.scene_brightness["h6076"])
            self.assertEqual(self.owner.scene_colors["h617a"], self.colors["h617a"])
        self.assertGreater(max(levels) - min(levels), 10)
        self.assertTrue(all(abs(b - a) <= 1 for a, b in zip(levels, levels[1:])))
        self.assertTrue(all(v > 0 for v in levels))
        self.assertIsNone(self.owner.player)
        self.assertEqual(self.owner.show_starts, 0)
        self.assertEqual(self.timeline.to_dict(), before)
        self.assertLessEqual(self.owner.ambient.frame.call_count, 17)

    async def test_controls_off_restore_and_stale_lease(self):
        await self.frame(100)
        old = OutputLease(self.owner)
        await self.command(intent="set-master", master_brightness=50)
        await self.command(intent="set-fixture-trim", fixture="h6076", trim=8)
        await self.command(intent="set-fixture-color", fixture="h6076", color_lock=[255, 0, 0], reset_trim=False)
        await self.frame(111, 5)
        self.assertLessEqual(self.lights[0].last_brightness, 8)
        self.assertEqual(self.lights[0].last_color[1:], (0, 0))
        self.assertEqual(
            self.lights[1].last_brightness, self.owner.output_level("h617a", self.owner.scene_brightness["h617a"])
        )
        self.assertFalse((await old.set_colors({"h6076": (255, 255, 255)}))[0].success)
        await self.command(intent="set-power", power="off")
        counts = [len(d.events) for d in self.lights]
        await self.frame(112, 9)
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        await self.command(intent="set-power", power="on")
        await self.frame(113)
        self.assertEqual(self.owner.power_gate.phase, "completed")
        self.assertLessEqual(self.lights[0].last_brightness, 8)

    async def test_switches_and_seeks_keep_clock_and_current_position(self):
        await self.frame(100, 5)
        clock = self.owner.clock
        await self.command(mode="concert")
        self.assertIs(self.owner.player.clock, clock)
        self.assertGreaterEqual(self.owner.player._last_cue_idx, 1)
        await self.command(mode="album-art")
        self.assertIsNone(self.owner.player)
        self.assertIs(self.owner.clock, clock)
        await self.frame(111, 1)  # Backward seek samples current show, no cue replay.
        self.assertEqual(self.owner.scene_colors["h617a"], self.colors["h617a"])
        self.assertIsNone(self.owner.content_session)
        self.assertIsNone(self.owner.automatic_generation)

    async def test_missing_show_or_invalid_clock_preserves_ambient(self):
        self.owner.show = None
        await self.frame(100)
        self.assertEqual(self.owner.scene_brightness, dict.fromkeys(KEYS, 20))
        self.owner.show = self.timeline
        self.owner.clock.current_track = None
        await self.frame(101, 5)
        self.assertEqual(self.owner.scene_brightness, dict.fromkeys(KEYS, 20))

    async def test_new_eligible_show_at_current_position_and_pause_resume(self):
        self.owner.show = None
        self.cache.get.return_value = None
        self.owner.provisional = {"timeline": show()}
        await self.frame(100, 5)
        self.assertEqual(self.owner.scene_brightness["h6076"], 20)
        self.owner.provisional = None
        self.cache.get.return_value = self.timeline
        self.owner.observe(track(current_time_s=5))
        await self.frame(101, 5)
        self.assertIs(self.owner.show, self.timeline)
        self.assertIsNone(self.owner.player)
        for i in range(1, 17):
            await self.frame(101 + i / 8, 5)
        self.assertGreater(self.owner.scene_brightness["h6076"], 25)
        self.owner.observe(track(current_time_s=5, state="paused"))
        for i in range(17, 49):
            await self.frame(101 + i / 8, 5)
        held = dict(self.owner.scene_brightness)
        await self.frame(109, 5)
        self.assertEqual(self.owner.scene_brightness, held)
        self.owner.observe(track(current_time_s=5, state="playing"))
        await self.frame(110, 6)
        self.assertIsNone(self.owner.player)
        self.assertIsNone(self.owner.content_session)


if __name__ == "__main__":
    unittest.main()
