"""RoomSync effects tests."""

from __future__ import annotations

import unittest
from roomsync.engine.choreography import (
    ChoreographyCue,
    ChoreographyPlayer,
    ChoreographyTimeline,
    DeviceLightingTarget,
    SimulatedClock,
)
from roomsync.engine.effects import (
    EffectConfig,
    ActiveBloomEffect,
    ActiveImpactEffect,
    ActiveSweepEffect,
    create_active_effect,
    STARLIGHT_PALETTE,
    parse_color,
)
from roomsync.hardware.unified import UnifiedLightingController, MockUnifiedLight
from roomsync.engine.choreography import (
    AccentConfig,
    ROLE_PRIMARY_ATMOSPHERE,
    ROLE_ACCENT_MOVEMENT,
    ROLE_BACKGROUND_SCENE,
    generate_contrast_accent,
)
from copy import deepcopy
from unittest.mock import AsyncMock, Mock
from roomsync.engine.spatial import strip_effect_frame, STRIP_MASK
from roomsync.engine.effects import EffectFrame
from roomsync.engine.autopilot import Autopilot
from roomsync.desktop.state_api import collect
from roomsync.hardware.discovery import create_concert_controller
from tests.fixtures import track

# --- test_effects ---

"""
tests.test_effects
~~~~~~~~~~~~~~~~~~
Unit tests for expressive concert lighting effects.

Covers:
  1. EffectConfig serialization, deserialization, parameters, and color parsing.
  2. ChoreographyCue effect integration, cue.is_effect, and overlay skipping on scene reconstruction.
  3. Effect 1: Atmospheric Bloom (attack, hold, release, complementary 3-device coordination, 100% restoration).
  4. Effect 2: Impact / Blackout (blackout dip, sharp coordinated surge, hold, decay, and A-marker compatibility).
  5. Effect 3: Vertical Color Sweep (up/down traveling wave across H6076's 7 segments, mask dispatch, baseline isolation).
  6. Effect 4: Twinkle / Starlight ✨ (deterministic seeded timing, organic envelope, curated starlight palette, restoration).
  7. ChoreographyPlayer integration:
     - Pause & resume without phantom frames
     - Forward & backward seeking with clean effect cancellation and scene reconstruction
     - Interruption & preemption on overlapping devices
     - Coexistence with gradual base scene transitions
     - Clean shutdown and non-overlapping dispatches
"""


class TestEffectConfigAndDataModels(unittest.TestCase):
    """Verify EffectConfig serialization, defaults, and ChoreographyCue integration."""

    def test_effect_config_defaults_and_properties(self):
        cfg = EffectConfig(type="bloom", duration=4.0)
        self.assertEqual(cfg.type, "bloom")
        self.assertEqual(cfg.duration, 4.0)
        self.assertEqual(cfg.target_devices, ["all"])
        self.assertEqual(cfg.peak_intensity, 100)
        self.assertEqual(cfg.attack_curve, "smoothstep")
        self.assertEqual(cfg.release_curve, "smoothstep")
        self.assertAlmostEqual(cfg.attack_ratio, 0.40)
        self.assertAlmostEqual(cfg.hold_ratio, 0.20)
        self.assertAlmostEqual(cfg.release_ratio, 0.40)

    def test_effect_config_serialization_roundtrip(self):
        cfg = EffectConfig(
            type="impact",
            duration=0.6,
            target_devices=["h6076", "h617a"],
            intensity=90,
            color=(0, 240, 255),
            params={
                "blackout_duration": 0.12,
                "impact_intensity": 95,
                "hold_duration": 0.18,
                "decay_duration": 0.30,
            },
        )
        d = cfg.to_dict()
        self.assertEqual(d["type"], "impact")
        self.assertEqual(d["color"], [0, 240, 255])
        self.assertEqual(d["params"]["blackout_duration"], 0.12)

        loaded = EffectConfig.from_dict(d)
        self.assertEqual(loaded.type, "impact")
        self.assertEqual(loaded.color, (0, 240, 255))
        self.assertAlmostEqual(loaded.blackout_duration, 0.12)
        self.assertEqual(loaded.impact_intensity, 95)
        self.assertAlmostEqual(loaded.hold_duration, 0.18)
        self.assertAlmostEqual(loaded.decay_duration, 0.30)

    def test_parse_color_helpers(self):
        self.assertEqual(parse_color("cyan"), (0, 240, 255))
        self.assertEqual(parse_color("amber"), (255, 150, 30))
        self.assertEqual(parse_color("violet"), (140, 40, 220))
        self.assertEqual(parse_color("#FF8000"), (255, 128, 0))
        self.assertEqual(parse_color([10, 20, 30]), (10, 20, 30))
        self.assertIsNone(parse_color("nonexistent_alias_xyz"))

    def test_choreography_cue_with_effect_config(self):
        cue_dict = {
            "time_s": 15.0,
            "label": "Guitar Swell Atmospheric Bloom",
            "cue_type": "bloom",
            "effect_config": {
                "type": "bloom",
                "duration": 3.5,
                "intensity": 85,
                "params": {"color_shift": [120, 40, 200]},
            },
        }
        cue = ChoreographyCue.from_dict(cue_dict)
        self.assertTrue(cue.is_effect)
        self.assertTrue(cue.is_overlay)
        self.assertFalse(cue.is_accent)
        self.assertIsNotNone(cue.effect_config)
        self.assertEqual(cue.effect_config.type, "bloom")
        self.assertEqual(cue.effect_config.color_shift, (120, 40, 200))

        # Check to_dict roundtrip
        out_dict = cue.to_dict()
        self.assertEqual(out_dict["cue_type"], "bloom")
        self.assertEqual(out_dict["effect_config"]["type"], "bloom")

    def test_reconstruct_scene_at_skips_effect_overlays(self):
        """Verify that effect cues are skipped during backward scene reconstruction."""
        tl = ChoreographyTimeline(
            title="Overlay Test",
            cues=[
                ChoreographyCue(
                    time_s=0.0,
                    devices={
                        "h6076": DeviceLightingTarget((10, 20, 30), 25),
                        "h617a": DeviceLightingTarget((0, 40, 50), 20),
                        "zengge": DeviceLightingTarget((80, 20, 10), 30),
                    },
                ),
                ChoreographyCue(
                    time_s=5.0,
                    label="Temporary Bloom Overlay",
                    cue_type="bloom",
                    effect_config=EffectConfig(type="bloom", duration=3.0),
                ),
                ChoreographyCue(
                    time_s=6.0,
                    label="Temporary Impact Overlay",
                    cue_type="impact",
                    effect_config=EffectConfig(type="impact", duration=0.5),
                ),
            ],
        )
        # At t=5.5 (mid-bloom) and t=6.2 (mid-impact): reconstructed base scene must remain the persistent cue at t=0.0!
        colors, brightness = tl.reconstruct_scene_at(5.5)
        self.assertEqual(colors["h6076"], (10, 20, 30))
        self.assertEqual(brightness["h6076"], 25)

        colors, brightness = tl.reconstruct_scene_at(6.2)
        self.assertEqual(colors["h617a"], (0, 40, 50))
        self.assertEqual(brightness["h617a"], 20)


class TestAtmosphericBloomEffect(unittest.TestCase):
    """Verify Atmospheric Bloom attack, hold, release, and complementary fixture behavior."""

    def setUp(self):
        self.base_colors = {
            "h6076": (20, 30, 80),  # Cool blue wash
            "h617a": (0, 40, 50),  # Dark cyan strip
            "zengge": (120, 40, 10),  # Warm copper halo
        }
        self.base_brightness = {
            "h6076": 40,
            "h617a": 30,
            "zengge": 35,
        }

    def test_bloom_attack_hold_release_progression(self):
        cfg = EffectConfig(
            type="bloom",
            duration=3.0,
            target_devices=["all"],
            intensity=85,
            params={
                "attack_ratio": 0.40,  # 1.2s
                "hold_ratio": 0.20,  # 0.6s
                "release_ratio": 0.40,  # 1.2s
            },
        )
        eff = create_active_effect(
            cfg, start_track_time_s=10.0, base_colors=self.base_colors, base_brightness=self.base_brightness
        )
        self.assertIsInstance(eff, ActiveBloomEffect)

        # 1. Start of attack (t = 10.0s) -> matches base
        f0 = eff.evaluate(10.0, self.base_colors, self.base_brightness)
        self.assertEqual(f0.whole_device_colors["h6076"], self.base_colors["h6076"])
        self.assertEqual(f0.whole_device_brightness["h6076"], self.base_brightness["h6076"])

        # 2. Mid-attack (t = 10.6s) -> brightness swelling smoothly
        f_mid_att = eff.evaluate(10.6, self.base_colors, self.base_brightness)
        self.assertGreater(f_mid_att.whole_device_brightness["h6076"], 40)
        self.assertLess(f_mid_att.whole_device_brightness["h6076"], 85)

        # 3. Peak Hold (t = 11.5s, between 11.2s and 11.8s) -> at peak intensity
        f_hold = eff.evaluate(11.5, self.base_colors, self.base_brightness)
        self.assertEqual(f_hold.whole_device_brightness["h6076"], 85)

        # 4. Release Phase (t = 12.4s, mid-release) -> descending back to base
        f_rel = eff.evaluate(12.4, self.base_colors, self.base_brightness)
        self.assertLess(f_rel.whole_device_brightness["h6076"], 85)
        self.assertGreaterEqual(f_rel.whole_device_brightness["h6076"], 40)

        # 5. Completion (t = 13.0s) -> 100% exact baseline restoration
        f_done = eff.evaluate(13.0, self.base_colors, self.base_brightness)
        self.assertTrue(f_done.is_complete)
        self.assertEqual(f_done.whole_device_colors["h6076"], self.base_colors["h6076"])
        self.assertEqual(f_done.whole_device_colors["h617a"], self.base_colors["h617a"])
        self.assertEqual(f_done.whole_device_colors["zengge"], self.base_colors["zengge"])
        self.assertEqual(f_done.whole_device_brightness["h6076"], 40)


class TestImpactBlackoutEffect(unittest.TestCase):
    """Verify Impact / Blackout timing, blackout dip, sharp attack, and decay."""

    def setUp(self):
        self.base_colors = {
            "h6076": (50, 10, 80),
            "h617a": (0, 100, 120),
            "zengge": (140, 50, 20),
        }
        self.base_brightness = {"h6076": 45, "h617a": 40, "zengge": 45}

    def test_impact_with_blackout_dip(self):
        cfg = EffectConfig(
            type="impact",
            duration=0.50,
            params={
                "blackout_duration": 0.10,  # 100 ms blackout dip
                "impact_intensity": 100,
                "impact_color": (0, 240, 255),
                "hold_duration": 0.15,  # 150 ms peak hold
                "decay_duration": 0.25,  # 250 ms smoothstep decay
            },
        )
        eff = create_active_effect(
            cfg, start_track_time_s=5.0, base_colors=self.base_colors, base_brightness=self.base_brightness
        )
        self.assertIsInstance(eff, ActiveImpactEffect)

        # 1. Blackout phase (t = 5.05s, within 100 ms)
        f_dip = eff.evaluate(5.05, self.base_colors, self.base_brightness)
        self.assertEqual(f_dip.whole_device_brightness["h6076"], 0)
        self.assertEqual(f_dip.whole_device_colors["h6076"], (0, 0, 0))

        # 2. Impact Hit (t = 5.15s, within 150 ms hold)
        f_hit = eff.evaluate(5.15, self.base_colors, self.base_brightness)
        self.assertEqual(f_hit.whole_device_brightness["h6076"], 100)
        self.assertEqual(f_hit.whole_device_colors["h6076"], (0, 240, 255))

        # 3. Decay phase (t = 5.35s)
        f_decay = eff.evaluate(5.35, self.base_colors, self.base_brightness)
        self.assertLess(f_decay.whole_device_brightness["h6076"], 100)
        self.assertGreater(f_decay.whole_device_brightness["h6076"], 45)

        # 4. Completion (t = 5.50s)
        f_done = eff.evaluate(5.50, self.base_colors, self.base_brightness)
        self.assertTrue(f_done.is_complete)
        self.assertEqual(f_done.whole_device_colors["h6076"], self.base_colors["h6076"])
        self.assertEqual(f_done.whole_device_brightness["h6076"], 45)

    def test_impact_zero_blackout_matches_musical_accent(self):
        """Zero blackout dip produces an immediate 0 ms hit matching A-marker musical accents."""
        cfg = EffectConfig(
            type="impact",
            params={
                "blackout_duration": 0.0,
                "impact_intensity": 100,
                "hold_duration": 0.15,
                "decay_duration": 0.20,
            },
        )
        eff = create_active_effect(
            cfg, start_track_time_s=1.0, base_colors=self.base_colors, base_brightness=self.base_brightness
        )
        f0 = eff.evaluate(1.0, self.base_colors, self.base_brightness)
        # Immediate 0 ms hit!
        self.assertEqual(f0.whole_device_brightness["h617a"], 100)
        self.assertGreaterEqual(f0.whole_device_brightness["h6076"], 95)


class TestVerticalColorSweepEffect(unittest.TestCase):
    """Verify Govee H6076 7-segment vertical traveling wave up and down."""

    def setUp(self):
        self.base_colors = {"h6076": (20, 10, 60), "h617a": (0, 50, 50), "zengge": (100, 30, 10)}
        self.base_brightness = {"h6076": 35, "h617a": 25, "zengge": 30}

    def test_sweep_upward_segment_wave(self):
        cfg = EffectConfig(
            type="sweep",
            duration=2.0,
            params={
                "direction": "up",
                "wave_width": 2.0,
                "color": (0, 240, 255),
            },
        )
        eff = create_active_effect(
            cfg, start_track_time_s=0.0, base_colors=self.base_colors, base_brightness=self.base_brightness
        )
        self.assertIsInstance(eff, ActiveSweepEffect)

        # Early in sweep (t = 0.4s) -> wave near bottom segments (1, 2)
        f_early = eff.evaluate(0.4, self.base_colors, self.base_brightness)
        masks_early = f_early.segment_masks.get("h6076", [])
        self.assertTrue(any(mask & 0x03 for col, mask in masks_early if col == (0, 240, 255)))

        # Late in sweep (t = 1.6s) -> wave near top segments (6, 7)
        f_late = eff.evaluate(1.6, self.base_colors, self.base_brightness)
        masks_late = f_late.segment_masks.get("h6076", [])
        self.assertTrue(any(mask & 0x60 for col, mask in masks_late if col == (0, 240, 255)))

        # Completion (t = 2.0s) -> single write with whole-device mask 0x007F restoring base color
        f_done = eff.evaluate(2.0, self.base_colors, self.base_brightness)
        self.assertTrue(f_done.is_complete)
        self.assertEqual(f_done.segment_masks["h6076"], [((20, 10, 60), 0x007F)])

    def test_sweep_downward_direction(self):
        cfg = EffectConfig(
            type="sweep",
            duration=2.0,
            params={"direction": "down", "wave_width": 2.0, "color": (255, 180, 20)},
        )
        eff = create_active_effect(
            cfg, start_track_time_s=0.0, base_colors=self.base_colors, base_brightness=self.base_brightness
        )
        self.assertEqual(eff.direction, "down")

        # Early in downward sweep -> wave near top segments (6, 7)
        f_early = eff.evaluate(0.3, self.base_colors, self.base_brightness)
        masks = f_early.segment_masks.get("h6076", [])
        self.assertTrue(any(mask & 0x60 for col, mask in masks if col == (255, 180, 20)))


class TestTwinkleStarlightEffect(unittest.TestCase):
    """Verify deterministic seeded starlight, organic envelopes, and palette curation."""

    def setUp(self):
        self.base_colors = {"h6076": (10, 15, 50), "h617a": (0, 30, 40), "zengge": (80, 25, 10)}
        self.base_brightness = {"h6076": 30, "h617a": 20, "zengge": 25}

    def test_deterministic_seeded_timing(self):
        """Verify that the exact same random_seed generates identical star schedules."""
        cfg1 = EffectConfig(type="twinkle", duration=8.0, params={"random_seed": 42, "density": 0.25})
        cfg2 = EffectConfig(type="twinkle", duration=8.0, params={"random_seed": 42, "density": 0.25})
        cfg_diff = EffectConfig(type="twinkle", duration=8.0, params={"random_seed": 99, "density": 0.25})

        eff1 = create_active_effect(cfg1, 0.0, self.base_colors, self.base_brightness)
        eff2 = create_active_effect(cfg2, 0.0, self.base_colors, self.base_brightness)
        eff_diff = create_active_effect(cfg_diff, 0.0, self.base_colors, self.base_brightness)

        self.assertEqual(len(eff1.schedule), len(eff2.schedule))
        for s1, s2 in zip(eff1.schedule, eff2.schedule):
            self.assertEqual(s1.segment, s2.segment)
            self.assertAlmostEqual(s1.start_t, s2.start_t)
            self.assertAlmostEqual(s1.duration, s2.duration)
            self.assertEqual(s1.color, s2.color)

        # Different seed produces different schedule
        self.assertNotEqual([s.start_t for s in eff1.schedule], [s.start_t for s in eff_diff.schedule])

    def test_starlight_palette_curation(self):
        """Ensure all stars select colors from the curated soft starlight palette."""
        cfg = EffectConfig(type="twinkle", duration=10.0, params={"random_seed": 77, "density": 0.5})
        eff = create_active_effect(cfg, 0.0, self.base_colors, self.base_brightness)
        for star in eff.schedule:
            self.assertIn(star.color, STARLIGHT_PALETTE)

    def test_twinkle_completion_restores_all_segments(self):
        cfg = EffectConfig(type="twinkle", duration=3.0, params={"random_seed": 42})
        eff = create_active_effect(cfg, 0.0, self.base_colors, self.base_brightness)

        # Evaluate at completion
        f_done = eff.evaluate(3.0, self.base_colors, self.base_brightness)
        self.assertTrue(f_done.is_complete)
        self.assertEqual(f_done.segment_masks["h6076"], [((10, 15, 50), 0x007F)])


class TestChoreographyPlayerEffectExecution(unittest.IsolatedAsyncioTestCase):
    """Verify ChoreographyPlayer effect execution, seeking, pause/resume, and transition coexistence."""

    async def asyncSetUp(self):
        self.lights = [
            MockUnifiedLight("H6076 Lamp", "BLE", short_name="h6076", sim_latency_ms=1.0),
            MockUnifiedLight("H617A Strip", "BLE", short_name="h617a", sim_latency_ms=1.0),
            MockUnifiedLight("ZENGGE Projector", "BLE", short_name="zengge", sim_latency_ms=1.0),
        ]
        self.controller = UnifiedLightingController(self.lights)
        await self.controller.connect_all()

    async def asyncTearDown(self):
        await self.controller.disconnect_all()

    async def test_strip_only_concert_survives_missing_lamp_sweep(self):
        strip = UnifiedLightingController([self.lights[1]])
        timeline = ChoreographyTimeline(
            title="Strip only",
            cues=[
                ChoreographyCue(time_s=0, devices={"h617a": DeviceLightingTarget((10, 20, 30), 50)}),
                ChoreographyCue(
                    time_s=1,
                    cue_type="sweep",
                    effect_config=EffectConfig(type="sweep", duration=1.0, target_devices=["h6076"]),
                ),
                ChoreographyCue(time_s=2.5, devices={"h617a": DeviceLightingTarget((90, 80, 70), 50)}),
            ],
        )
        player = ChoreographyPlayer(timeline=timeline, controller=strip, clock=SimulatedClock())
        await player.step(0.0)
        await player.step(1.25)
        self.assertTrue(player.telemetry.is_effect_active)
        await player.step(2.1)
        await player.step(2.5)
        self.assertEqual(player._current_colors["h617a"], (90, 80, 70))

    async def test_player_effect_start_and_completion(self):
        tl = ChoreographyTimeline(
            title="Bloom Execution Test",
            cues=[
                ChoreographyCue(
                    time_s=0.0,
                    devices={
                        "h6076": DeviceLightingTarget((30, 20, 70), 40),
                        "h617a": DeviceLightingTarget((0, 50, 60), 30),
                        "zengge": DeviceLightingTarget((140, 50, 10), 40),
                    },
                ),
                ChoreographyCue(
                    time_s=2.0,
                    label="Test Bloom",
                    cue_type="bloom",
                    effect_config=EffectConfig(type="bloom", duration=2.0, intensity=90),
                ),
            ],
        )
        clock = SimulatedClock()
        player = ChoreographyPlayer(timeline=tl, controller=self.controller, clock=clock, transition_hz=8.0)

        # t=0.0: baseline
        await player.step(0.0)
        self.assertFalse(player.telemetry.is_effect_active)

        # t=1.0: advance smoothly without seek
        await player.step(1.0)
        self.assertFalse(player.telemetry.is_effect_active)

        # t=2.0: effect triggers!
        await player.step(2.0)
        self.assertTrue(player.telemetry.is_effect_active)
        self.assertEqual(player.telemetry.active_effect_type, "bloom")

        # t=3.0: mid-effect
        await player.step(3.0)
        self.assertTrue(player.telemetry.is_effect_active)

        # t=4.0: effect completes and baseline is 100% restored
        await player.step(4.0)
        self.assertFalse(player.telemetry.is_effect_active)
        self.assertEqual(player._current_colors["h6076"], (30, 20, 70))
        self.assertEqual(player._current_brightness["h6076"], 40)

    async def test_player_seek_cancels_active_effect_and_restores_baseline(self):
        """Seeking during an in-flight effect immediately cancels it and restores destination scene."""
        tl = ChoreographyTimeline(
            title="Seek Test",
            cues=[
                ChoreographyCue(
                    time_s=0.0,
                    devices={"h6076": DeviceLightingTarget((10, 10, 10), 20)},
                ),
                ChoreographyCue(
                    time_s=5.0,
                    label="Long Twinkle",
                    cue_type="twinkle",
                    effect_config=EffectConfig(type="twinkle", duration=10.0),
                ),
                ChoreographyCue(
                    time_s=20.0,
                    label="Post-Twinkle Scene",
                    devices={"h6076": DeviceLightingTarget((200, 100, 50), 75)},
                ),
            ],
        )
        clock = SimulatedClock()
        player = ChoreographyPlayer(timeline=tl, controller=self.controller, clock=clock)

        await player.step(0.0)
        await player.step(1.0)
        await player.step(2.5)
        await player.step(4.0)
        await player.step(5.0)  # Twinkle triggers
        self.assertTrue(player.telemetry.is_effect_active)
        self.assertEqual(player.telemetry.active_effect_type, "twinkle")

        # Seek forward past twinkle to t=21.0s (jump of 16s)
        clock.set_time(21.0)
        await player.step(21.0)

        # Effect cancelled!
        self.assertFalse(player.telemetry.is_effect_active)
        self.assertEqual(player._current_colors["h6076"], (200, 100, 50))
        self.assertEqual(player._current_brightness["h6076"], 75)

    async def test_player_pause_and_resume(self):
        tl = ChoreographyTimeline(
            title="Pause Test",
            cues=[
                ChoreographyCue(time_s=0.0, devices={"h6076": DeviceLightingTarget((50, 50, 50), 50)}),
                ChoreographyCue(time_s=2.0, cue_type="bloom", effect_config=EffectConfig(type="bloom", duration=4.0)),
            ],
        )
        clock = SimulatedClock()
        player = ChoreographyPlayer(timeline=tl, controller=self.controller, clock=clock)

        await player.step(2.0)
        self.assertTrue(player.telemetry.is_effect_active)
        dispatches_before = player.telemetry.frames_dispatched

        # Pause clock
        clock.pause()
        await player.step(2.5)
        # No extra frames dispatched while paused
        self.assertEqual(player.telemetry.frames_dispatched, dispatches_before)

        # Resume clock
        clock.resume()
        clock.set_time(3.0)
        await player.step(3.0)
        self.assertTrue(player.telemetry.frames_dispatched > dispatches_before)
        self.assertTrue(player.telemetry.is_effect_active)

    async def test_effect_coexistence_with_gradual_base_transition(self):
        """
        Verify that a vertical sweep on H6076 allows H617A and ZENGGE to continue their
        gradual color transition smoothly without disruption.
        """
        tl = ChoreographyTimeline(
            title="Coexistence Test",
            cues=[
                ChoreographyCue(
                    time_s=0.0,
                    devices={
                        "h6076": DeviceLightingTarget((0, 0, 0), 20),
                        "h617a": DeviceLightingTarget((0, 0, 0), 20),
                        "zengge": DeviceLightingTarget((0, 0, 0), 20),
                    },
                ),
                # At t=2.0, a 4.0s gradual transition starts across the room (0 -> 100)
                ChoreographyCue(
                    time_s=2.0,
                    transition_s=4.0,
                    easing="linear",
                    devices={
                        "h6076": DeviceLightingTarget((100, 100, 100), 50),
                        "h617a": DeviceLightingTarget((0, 200, 0), 50),
                        "zengge": DeviceLightingTarget((0, 0, 200), 50),
                    },
                ),
                # At t=3.0, a 1.0s Vertical Sweep is triggered specifically on H6076!
                ChoreographyCue(
                    time_s=3.0,
                    cue_type="sweep",
                    effect_config=EffectConfig(type="sweep", duration=1.0, target_devices=["h6076"]),
                ),
            ],
        )
        clock = SimulatedClock()
        player = ChoreographyPlayer(timeline=tl, controller=self.controller, clock=clock, transition_hz=8.0)

        await player.step(0.0)
        await player.step(2.0)  # Transition begins
        self.assertTrue(player.telemetry.is_transitioning)

        # t=3.5 (mid-sweep on H6076, and mid-transition on H617A/ZENGGE)
        await player.step(3.5)
        self.assertTrue(player.telemetry.is_effect_active)
        # H617A is transitioning linearly (from t=2.0 to 6.0, at 3.5 it is (1.5/4.0) = 37.5% -> ~75 green)
        self.assertAlmostEqual(player._current_colors["h617a"][1], 75, delta=5)

        # t=4.5 (sweep finished; H6076 returns to the active transition value)
        await player.step(4.5)
        self.assertFalse(player.telemetry.is_effect_active)
        # Transition continues smoothly toward t=6.0!
        self.assertTrue(player.telemetry.is_transitioning)

        # t=6.0: Transition completes fully
        await player.step(6.0)
        self.assertFalse(player.telemetry.is_transitioning)
        self.assertEqual(player._current_colors["h617a"], (0, 200, 0))
        self.assertEqual(player._current_colors["zengge"], (0, 0, 200))


class TestImpactPresetsAndTimingAlignment(unittest.TestCase):
    """Verify Accent Flash, Concert Drop, and Climax Impact presets and anticipatory blackout alignment."""

    def test_preset_definitions_and_parameters(self):
        """Verify the 3 impact presets define exact required parameters."""
        # 1. Accent Flash
        cfg_af = EffectConfig(type="impact", preset="accent_flash")
        self.assertEqual(cfg_af.blackout_duration, 0.0)
        self.assertEqual(cfg_af.impact_color, (255, 255, 255))
        self.assertEqual(cfg_af.hold_duration, 0.15)
        self.assertEqual(cfg_af.decay_duration, 0.20)
        self.assertFalse(cfg_af.anticipate_blackout)

        # 2. Concert Drop
        cfg_cd = EffectConfig(type="impact", preset="concert_drop")
        self.assertEqual(cfg_cd.blackout_duration, 0.35)
        self.assertEqual(cfg_cd.impact_color, (0, 245, 255))
        self.assertEqual(cfg_cd.hold_duration, 0.25)
        self.assertEqual(cfg_cd.decay_duration, 0.45)
        self.assertTrue(cfg_cd.anticipate_blackout)

        # 3. Climax Impact
        cfg_ci = EffectConfig(type="impact", preset="climax_impact")
        self.assertEqual(cfg_ci.blackout_duration, 0.35)
        self.assertEqual(cfg_ci.impact_color, (255, 255, 255))
        self.assertEqual(cfg_ci.hold_duration, 0.25)
        self.assertEqual(cfg_ci.decay_duration, 0.45)
        self.assertTrue(cfg_ci.anticipate_blackout)

    def test_anticipatory_blackout_timing_alignment(self):
        """
        Verify that a Concert Drop cue placed at t=45.0s has its blackout start before it (44.65s)
        so that the bright cyan impact lands EXACTLY on the 45.0s D marker timestamp.
        """
        tl = ChoreographyTimeline(
            title="Drop Alignment Test",
            cues=[
                ChoreographyCue(time_s=40.0, label="Verse Scene"),
                ChoreographyCue(time_s=45.0, label="The Drop", cue_type="concert_drop"),
            ],
        )

        drop_cue = next(c for c in tl.cues if c.cue_type == "concert_drop")
        # Blackout starts at 44.65s (350 ms before 45.0s)
        self.assertEqual(drop_cue.time_s, 44.65)
        self.assertEqual(drop_cue.target_hit_time_s, 45.0)

        # Test evaluation frames
        base_colors = {"h6076": (50, 10, 80), "h617a": (0, 100, 120), "zengge": (140, 50, 20)}
        base_b = {"h6076": 40, "h617a": 30, "zengge": 35}
        eff = create_active_effect(
            drop_cue.effect_config, start_track_time_s=drop_cue.time_s, base_colors=base_colors, base_brightness=base_b
        )

        # 1. At t=44.75s (during anticipatory blackout): pitch black
        f_dark = eff.evaluate(44.75, base_colors, base_b)
        self.assertEqual(f_dark.whole_device_brightness["h6076"], 0)
        self.assertEqual(f_dark.whole_device_colors["h6076"], (0, 0, 0))

        # 2. At t=45.00s (EXACT D marker timestamp!): bright saturated cyan impact hits!
        f_hit = eff.evaluate(45.00, base_colors, base_b)
        self.assertEqual(f_hit.whole_device_brightness["h6076"], 100)
        self.assertEqual(f_hit.whole_device_colors["h6076"], (0, 245, 255))
        self.assertEqual(f_hit.whole_device_colors["h617a"], (0, 245, 255))

        # 3. At t=45.20s (within 250ms hold): holds strong
        f_hold = eff.evaluate(45.20, base_colors, base_b)
        self.assertEqual(f_hold.whole_device_brightness["h6076"], 100)

        # 4. At t=45.45s (mid-decay): decaying smoothly toward baseline
        f_decay = eff.evaluate(45.45, base_colors, base_b)
        self.assertLess(f_decay.whole_device_brightness["h6076"], 100)
        self.assertGreater(f_decay.whole_device_brightness["h6076"], 40)

    def test_constrained_anticipation_headroom(self):
        """
        If a prior cue is close (e.g. at 44.80s), the blackout automatically adapts to the available
        window (150ms) so the bright impact still lands exactly on 45.00s without stomping prior cue.
        """
        tl = ChoreographyTimeline(
            title="Constrained Headroom Test",
            cues=[
                ChoreographyCue(time_s=44.80, label="Prior Snare Hit"),
                ChoreographyCue(time_s=45.00, label="Close Drop", cue_type="concert_drop"),
            ],
        )
        drop_cue = next(c for c in tl.cues if c.cue_type == "concert_drop")
        # Available gap: 45.00 - 44.80 = 0.20s. Reserved 0.05s -> blackout = 0.15s
        self.assertAlmostEqual(drop_cue.time_s, 44.85, places=2)
        self.assertEqual(drop_cue.target_hit_time_s, 45.0)
        self.assertAlmostEqual(drop_cue.effect_config.blackout_duration, 0.15, places=2)

    def test_climax_impact_delivers_brilliant_white(self):
        """Climax Impact provides 350ms blackout followed by pure white impact at 100%."""
        tl = ChoreographyTimeline(
            title="Climax Test",
            cues=[
                ChoreographyCue(time_s=10.0, cue_type="climax_impact"),
            ],
        )
        cue = tl.cues[0]
        self.assertEqual(cue.time_s, 9.65)
        self.assertEqual(cue.target_hit_time_s, 10.0)

        base_colors = {"h6076": (50, 10, 80), "h617a": (0, 100, 120), "zengge": (140, 50, 20)}
        base_b = {"h6076": 40, "h617a": 30, "zengge": 35}
        eff = create_active_effect(
            cue.effect_config, start_track_time_s=cue.time_s, base_colors=base_colors, base_brightness=base_b
        )

        # Hits pure white at t=10.0s!
        f_hit = eff.evaluate(10.0, base_colors, base_b)
        self.assertEqual(f_hit.whole_device_brightness["h6076"], 100)
        self.assertEqual(f_hit.whole_device_colors["h6076"], (255, 255, 255))
        self.assertEqual(f_hit.whole_device_colors["h617a"], (255, 255, 255))


# --- test_accent_effect ---

"""
tests.test_accent_effect
~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for Musical Accent Visibility & Impact.

Verifies:
  1. AccentConfig data model, serialization round-trip, and parameter clamping.
  2. ChoreographyCue.is_accent detection across cue_type, accent_config, and labels.
  3. generate_contrast_accent contrast-aware color & brightness selection:
     - Low/medium baseline (luminance flash & atmosphere surge)
     - High baseline / The Drop (chromatic contrast pop)
     - Complementary behavior across all three fixtures
  4. Scene reconstruction on seek skipping temporary accent overlays.
  5. ChoreographyPlayer accent overlay execution with SimulatedClock:
     - Immediate 0 ms attack dispatch
     - Configurable hold phase without frame loss
     - Controlled smoothstep decay return
     - 100% restoration of underlying lighting scene
     - Preserving base scene transitions underway during an accent
     - Clean cancellation on seek
  6. ShowBuilder compilation of EVENT_ACCENT with 3-fixture contrast-aware targets.
"""


class TestAccentConfigAndCueModels(unittest.TestCase):
    """Test AccentConfig serialization, defaults, and ChoreographyCue.is_accent detection."""

    def test_accent_config_defaults_and_roundtrip(self) -> None:
        cfg = AccentConfig()
        self.assertEqual(cfg.hold_s, 0.15)
        self.assertEqual(cfg.decay_s, 0.20)
        self.assertEqual(cfg.decay_easing, "smoothstep")
        self.assertEqual(cfg.accent_hz, 8.0)
        self.assertEqual(cfg.mode, "contrast")

        d = cfg.to_dict()
        self.assertEqual(d["hold_s"], 0.15)
        self.assertEqual(d["decay_s"], 0.20)
        self.assertEqual(d["accent_hz"], 8.0)

        restored = AccentConfig.from_dict(d)
        self.assertEqual(restored.hold_s, 0.15)
        self.assertEqual(restored.decay_s, 0.20)
        self.assertEqual(restored.accent_hz, 8.0)

    def test_cue_is_accent_detection(self) -> None:
        # 1. Explicit cue_type="accent"
        c1 = ChoreographyCue(time_s=10.0, cue_type="accent")
        self.assertTrue(c1.is_accent)

        # 2. Cue with accent_config present
        c2 = ChoreographyCue(time_s=10.0, accent_config=AccentConfig(hold_s=0.4))
        self.assertTrue(c2.is_accent)

        # 3. Label containing "accent"
        c3 = ChoreographyCue(time_s=10.0, label="Musical Accent - Rhythmic Hit")
        self.assertTrue(c3.is_accent)

        # 4. Standard scene cue (not an accent)
        c4 = ChoreographyCue(time_s=10.0, label="Verse Atmosphere Shift", cue_type="scene")
        self.assertFalse(c4.is_accent)

    def test_cue_serialization_with_accent_config(self) -> None:
        cue = ChoreographyCue(
            time_s=25.5,
            label="Snare Hit Accent",
            cue_type="accent",
            accent_config=AccentConfig(hold_s=0.40, decay_s=0.30, accent_hz=10.0),
            devices={
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((255, 255, 255), 100),
            },
        )
        d = cue.to_dict()
        self.assertEqual(d["cue_type"], "accent")
        self.assertIn("accent_config", d)
        self.assertEqual(d["accent_config"]["hold_s"], 0.40)
        self.assertEqual(d["accent_config"]["accent_hz"], 10.0)

        restored = ChoreographyCue.from_dict(d)
        self.assertTrue(restored.is_accent)
        self.assertEqual(restored.cue_type, "accent")
        self.assertIsNotNone(restored.accent_config)
        self.assertEqual(restored.accent_config.hold_s, 0.40)
        self.assertEqual(restored.accent_config.accent_hz, 10.0)


class TestContrastAwareAccentGeneration(unittest.TestCase):
    """Test contrast-aware color and brightness selection across low/medium and high baselines."""

    def test_low_medium_baseline_luminance_flash_and_surge(self) -> None:
        # Verse scene: Purple lamp @ 45%, Cyan strip @ 35%, Golden halo @ 45%
        base_colors = {
            ROLE_PRIMARY_ATMOSPHERE: (60, 15, 90),
            ROLE_ACCENT_MOVEMENT: (0, 130, 160),
            ROLE_BACKGROUND_SCENE: (160, 70, 15),
        }
        base_brightness = {
            ROLE_PRIMARY_ATMOSPHERE: 45,
            ROLE_ACCENT_MOVEMENT: 35,
            ROLE_BACKGROUND_SCENE: 45,
        }

        acc_c, acc_b = generate_contrast_accent(base_colors, base_brightness)

        # Strip delivers crisp diamond ice-white @ 100%
        self.assertEqual(acc_c[ROLE_ACCENT_MOVEMENT], (255, 255, 255))
        self.assertEqual(acc_b[ROLE_ACCENT_MOVEMENT], 100)

        # Lamp surges to 95% brightness with high-luminance electrified tint
        self.assertEqual(acc_b[ROLE_PRIMARY_ATMOSPHERE], 95)
        self.assertGreater(acc_b[ROLE_PRIMARY_ATMOSPHERE], base_brightness[ROLE_PRIMARY_ATMOSPHERE])

        # Projector pulses backdrop to 85%
        self.assertEqual(acc_b[ROLE_BACKGROUND_SCENE], 85)

    def test_high_energy_baseline_chromatic_contrast(self) -> None:
        # The Drop: Brilliant Cyan lamp @ 100%, Ice-White strip @ 100%, Magenta halo @ 95%
        base_colors = {
            ROLE_PRIMARY_ATMOSPHERE: (0, 230, 255),
            ROLE_ACCENT_MOVEMENT: (235, 245, 255),
            ROLE_BACKGROUND_SCENE: (255, 10, 130),
        }
        base_brightness = {
            ROLE_PRIMARY_ATMOSPHERE: 100,
            ROLE_ACCENT_MOVEMENT: 100,
            ROLE_BACKGROUND_SCENE: 95,
        }

        acc_c, acc_b = generate_contrast_accent(base_colors, base_brightness)

        # Strip baseline was ice-white -> must deliver CHROMATIC CONTRAST (Vivid Electric Gold)
        self.assertEqual(acc_c[ROLE_ACCENT_MOVEMENT], (255, 175, 0))
        self.assertEqual(acc_b[ROLE_ACCENT_MOVEMENT], 100)

        # Lamp baseline was cyan -> delivers Pure Diamond White flash
        self.assertEqual(acc_c[ROLE_PRIMARY_ATMOSPHERE], (255, 255, 255))
        self.assertEqual(acc_b[ROLE_PRIMARY_ATMOSPHERE], 100)

        # Projector delivers high-saturation punch
        self.assertEqual(acc_c[ROLE_BACKGROUND_SCENE], (255, 20, 160))
        self.assertEqual(acc_b[ROLE_BACKGROUND_SCENE], 100)

    def test_scene_reconstruction_skips_accent_cues(self) -> None:
        # Timeline with baseline cue at 0.0s, drop at 30.0s, accent at 35.0s
        cue_drop = ChoreographyCue(
            time_s=30.0,
            label="The Drop",
            transition_s=0.0,
            devices={
                ROLE_PRIMARY_ATMOSPHERE: DeviceLightingTarget((0, 230, 255), 100),
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((235, 245, 255), 100),
                ROLE_BACKGROUND_SCENE: DeviceLightingTarget((255, 10, 130), 95),
            },
        )
        cue_accent = ChoreographyCue(
            time_s=35.0,
            label="Musical Accent Hit",
            cue_type="accent",
            transition_s=0.0,
            devices={
                ROLE_PRIMARY_ATMOSPHERE: DeviceLightingTarget((255, 255, 255), 100),
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((255, 175, 0), 100),
                ROLE_BACKGROUND_SCENE: DeviceLightingTarget((255, 20, 160), 100),
            },
        )
        timeline = ChoreographyTimeline(
            title="Accent Test",
            duration_s=60.0,
            cues=[cue_drop, cue_accent],
        )

        # Reconstructing scene at 36.0s (after accent) must return The Drop, NOT the accent
        recon_c, recon_b = timeline.reconstruct_scene_at(36.0)
        self.assertEqual(recon_c[ROLE_PRIMARY_ATMOSPHERE], (0, 230, 255))
        self.assertEqual(recon_c[ROLE_ACCENT_MOVEMENT], (235, 245, 255))
        self.assertEqual(recon_c[ROLE_BACKGROUND_SCENE], (255, 10, 130))
        self.assertEqual(recon_b[ROLE_PRIMARY_ATMOSPHERE], 100)
        self.assertEqual(recon_b[ROLE_ACCENT_MOVEMENT], 100)
        self.assertEqual(recon_b[ROLE_BACKGROUND_SCENE], 95)


class TestChoreographyPlayerAccentExecution(unittest.IsolatedAsyncioTestCase):
    """Test ChoreographyPlayer immediate hit, hold window, smoothstep decay, and restoration."""

    async def asyncSetUp(self) -> None:
        self.lamp = MockUnifiedLight("Govee H6076 Floor Lamp (BLE)", "BLE", short_name="h6076", sim_latency_ms=1.0)
        self.strip = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="h617a", sim_latency_ms=1.0)
        self.proj = MockUnifiedLight("ZENGGE Sunset Projector", "BLE", short_name="zengge", sim_latency_ms=1.0)
        self.controller = UnifiedLightingController([self.lamp, self.strip, self.proj])
        await self.controller.connect_all()

    async def test_accent_immediate_hit_hold_decay_and_restoration(self) -> None:
        # Build timeline: Baseline at 0.0s, Accent at 10.0s (hold 0.35s, decay 0.35s)
        base_cue = ChoreographyCue(
            time_s=0.0,
            label="Verse Base",
            transition_s=0.0,
            devices={
                ROLE_PRIMARY_ATMOSPHERE: DeviceLightingTarget((60, 15, 90), 45),
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((0, 130, 160), 35),
                ROLE_BACKGROUND_SCENE: DeviceLightingTarget((160, 70, 15), 45),
            },
        )
        accent_cue = ChoreographyCue(
            time_s=10.0,
            label="Musical Accent Hit",
            cue_type="accent",
            transition_s=0.0,
            accent_config=AccentConfig(hold_s=0.35, decay_s=0.35, accent_hz=8.0),
        )
        timeline = ChoreographyTimeline(
            title="Test Show",
            duration_s=20.0,
            cues=[base_cue, accent_cue],
        )

        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock, transition_hz=4.0)

        # t=0.0: Set base scene
        await player.step(0.0)
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (0, 130, 160))
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 35)

        # t=9.9: Before accent
        await player.step(9.9)
        self.assertFalse(player.telemetry.is_accent_active)

        # t=10.0: ACCENT HIT! Immediate 0 ms attack
        await player.step(10.0)
        self.assertTrue(player.telemetry.is_accent_active)
        # Strip delivers crisp white @ 100%
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (255, 255, 255))
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 100)
        # Lamp surges to 95%
        self.assertEqual(player._current_brightness[ROLE_PRIMARY_ATMOSPHERE], 95)

        # t=10.2: Still in HOLD phase (10.0 + 0.35 = 10.35s)
        await player.step(10.2)
        self.assertTrue(player.telemetry.is_accent_active)
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (255, 255, 255))
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 100)

        # t=10.35: Hold ends, decay begins
        await player.step(10.35)
        self.assertTrue(player.telemetry.is_accent_active)

        # t=10.525: Midpoint of decay (decay from 10.35 to 10.70)
        await player.step(10.525)
        self.assertTrue(player.telemetry.is_accent_active)
        # Strip color is intermediate between (255,255,255) and (0,130,160)
        strip_mid = player._current_colors[ROLE_ACCENT_MOVEMENT]
        self.assertGreater(strip_mid[0], 0)
        self.assertLess(strip_mid[0], 255)

        # t=10.70: Accent overlay finishes -> 100% RESTORATION!
        await player.step(10.70)
        self.assertFalse(player.telemetry.is_accent_active)
        self.assertEqual(player._current_colors[ROLE_PRIMARY_ATMOSPHERE], (60, 15, 90))
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (0, 130, 160))
        self.assertEqual(player._current_colors[ROLE_BACKGROUND_SCENE], (160, 70, 15))
        self.assertEqual(player._current_brightness[ROLE_PRIMARY_ATMOSPHERE], 45)
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 35)
        self.assertEqual(player._current_brightness[ROLE_BACKGROUND_SCENE], 45)

    async def test_accent_scene_restoration_with_new_defaults(self) -> None:
        """Verify 150ms hold + 200ms decay achieves immediate hit and 100% baseline scene restoration."""
        base_cue = ChoreographyCue(
            time_s=0.0,
            label="Verse Base",
            transition_s=0.0,
            devices={
                ROLE_PRIMARY_ATMOSPHERE: DeviceLightingTarget((15, 25, 75), 35),
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((0, 35, 45), 25),
                ROLE_BACKGROUND_SCENE: DeviceLightingTarget((130, 50, 10), 40),
            },
        )
        accent_cue = ChoreographyCue(
            time_s=10.0,
            label="Musical Accent Hit",
            cue_type="accent",
            transition_s=0.0,
            accent_config=AccentConfig(hold_s=0.15, decay_s=0.20, accent_hz=8.0),
        )
        timeline = ChoreographyTimeline(
            title="Fast Accent Test",
            duration_s=20.0,
            cues=[base_cue, accent_cue],
        )

        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock, transition_hz=4.0)

        # t=0.0: Set base scene
        await player.step(0.0)
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (0, 35, 45))
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 25)

        # Advance smoothly to 9.9s
        await player.step(9.9)
        self.assertFalse(player.telemetry.is_accent_active)

        # t=10.0: Immediate 0 ms attack
        await player.step(10.0)
        self.assertTrue(player.telemetry.is_accent_active)
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (255, 255, 255))
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 100)

        # t=10.10: In peak hold phase (10.0 + 0.15 = 10.15s)
        await player.step(10.10)
        self.assertTrue(player.telemetry.is_accent_active)
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (255, 255, 255))

        # t=10.25: In decay phase (10.15 to 10.35s)
        await player.step(10.25)
        self.assertTrue(player.telemetry.is_accent_active)

        # t=10.35: Decay completed (10.0 + 0.15 + 0.20 = 10.35s) -> 100% RESTORATION!
        await player.step(10.35)
        self.assertFalse(player.telemetry.is_accent_active)
        self.assertEqual(player._current_colors[ROLE_PRIMARY_ATMOSPHERE], (15, 25, 75))
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (0, 35, 45))
        self.assertEqual(player._current_colors[ROLE_BACKGROUND_SCENE], (130, 50, 10))
        self.assertEqual(player._current_brightness[ROLE_PRIMARY_ATMOSPHERE], 35)
        self.assertEqual(player._current_brightness[ROLE_ACCENT_MOVEMENT], 25)
        self.assertEqual(player._current_brightness[ROLE_BACKGROUND_SCENE], 40)

    async def test_accent_during_active_scene_transition_preserves_base(self) -> None:
        # Timeline where base scene transitions from Red to Blue over 2.0s (t=10 to t=12)
        # An accent hits at t=10.5
        c0 = ChoreographyCue(
            time_s=0.0,
            transition_s=0.0,
            devices={
                ROLE_PRIMARY_ATMOSPHERE: DeviceLightingTarget((200, 0, 0), 50),
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((200, 0, 0), 50),
                ROLE_BACKGROUND_SCENE: DeviceLightingTarget((200, 0, 0), 50),
            },
        )
        c1 = ChoreographyCue(
            time_s=10.0,
            transition_s=2.0,  # 10.0s -> 12.0s transition to Blue
            easing="linear",
            devices={
                ROLE_PRIMARY_ATMOSPHERE: DeviceLightingTarget((0, 0, 200), 50),
                ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((0, 0, 200), 50),
                ROLE_BACKGROUND_SCENE: DeviceLightingTarget((0, 0, 200), 50),
            },
        )
        c_acc = ChoreographyCue(
            time_s=10.5,
            cue_type="accent",
            accent_config=AccentConfig(hold_s=0.2, decay_s=0.2, accent_hz=8.0),
        )
        timeline = ChoreographyTimeline(
            title="Transition Accent Test",
            duration_s=20.0,
            cues=[c0, c1, c_acc],
        )

        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock, transition_hz=4.0)

        await player.step(0.0)
        await player.step(10.0)  # Transition begins
        self.assertTrue(player.telemetry.is_transitioning)

        # t=10.5: Accent hits mid-transition!
        await player.step(10.5)
        self.assertTrue(player.telemetry.is_accent_active)
        # Strip delivers crisp white @ 100%
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (255, 255, 255))

        # t=10.9: Accent decay finishes (10.5 + 0.2 + 0.2 = 10.9s)
        await player.step(10.9)
        self.assertFalse(player.telemetry.is_accent_active)
        # Base transition has progressed to t=10.9 (45% progress of 2.0s)
        # It smoothly continues without corruption!
        self.assertTrue(player.telemetry.is_transitioning)

        # t=12.0: Base transition completes to pure blue!
        await player.step(12.0)
        self.assertFalse(player.telemetry.is_transitioning)
        self.assertEqual(player._current_colors[ROLE_PRIMARY_ATMOSPHERE], (0, 0, 200))
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (0, 0, 200))

    async def test_accent_cancelled_on_seek(self) -> None:
        c0 = ChoreographyCue(
            time_s=0.0,
            devices={ROLE_ACCENT_MOVEMENT: DeviceLightingTarget((10, 20, 30), 40)},
        )
        c_acc = ChoreographyCue(
            time_s=5.0,
            cue_type="accent",
            accent_config=AccentConfig(hold_s=1.0, decay_s=1.0),
        )
        timeline = ChoreographyTimeline(title="Seek Test", duration_s=30.0, cues=[c0, c_acc])
        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock)

        await player.step(0.0)
        # Advance smoothly to 4.9s, then trigger accent at 5.0s
        await player.step(4.9)
        await player.step(5.0)  # Accent hits
        self.assertTrue(player.telemetry.is_accent_active)

        # Seek forward to 15.0s
        clock.set_time(15.0)
        await player.step(15.0)
        # Accent must be cleanly cancelled, returning to base scene
        self.assertFalse(player.telemetry.is_accent_active)
        self.assertEqual(player._current_colors[ROLE_ACCENT_MOVEMENT], (10, 20, 30))


# --- test_h617a_spatial ---

"""Spatial effects and policy integration. Mocked fixtures and clocks only."""


BASE = {"h6076": (20, 30, 60), "h617a": (0, 30, 60), "zengge": (70, 30, 10)}
LEVELS = dict.fromkeys(BASE, 35)


def scene(t=0, color=None):
    return ChoreographyCue(t, devices={k: DeviceLightingTarget(color or c, 35) for k, c in BASE.items()})


def cue(kind="sweep", start=1, duration=4, targets=None, params=None):
    return ChoreographyCue(
        start,
        cue_type=kind,
        effect_config=EffectConfig(
            type=kind, duration=duration, target_devices=targets or ["all"], params=params or {}
        ),
    )


def expand(masks):
    result = [None] * 15
    seen = 0
    for color, mask in masks:
        assert mask and mask <= STRIP_MASK and not mask & seen
        seen |= mask
        for i in range(15):
            if mask & 1 << i:
                result[i] = color
    assert seen == STRIP_MASK
    return result


class Shapes(unittest.TestCase):
    def project(self, e, t):
        return strip_effect_frame(e, t, BASE, LEVELS, EffectFrame()).segment_masks["h617a"]

    def test_sweep_moves_once_and_groups_at_most_three_colors(self):
        e = create_active_effect(EffectConfig(type="sweep", duration=4), 0, BASE, LEVELS)
        centers = []
        for t in (1, 2, 3):
            groups = self.project(e, t)
            self.assertLessEqual(len(groups), 3)
            pixels = expand(groups)
            band = [i for i, c in enumerate(pixels) if c == e.sweep_color]
            centers.append(sum(band) / len(band))
        self.assertLess(centers[0], centers[1])
        self.assertLess(centers[1], centers[2])
        self.assertEqual(self.project(e, 4), [(BASE["h617a"], STRIP_MASK)])
        reverse = create_active_effect(
            EffectConfig(type="sweep", duration=4, params={"direction": "down"}), 0, BASE, LEVELS
        )
        self.assertEqual(expand(self.project(reverse, 1)), list(reversed(expand(self.project(e, 1)))))

    def test_bloom_opens_holds_and_resolves_without_mutating_other_fixture_frame(self):
        e = create_active_effect(EffectConfig(type="bloom", duration=5), 0, BASE, LEVELS)
        initial = EffectFrame({"h6076": (1, 2, 3)}, {"h6076": 10}, {"h6076": [((1, 2, 3), 127)]})
        original = deepcopy(initial)
        frame = strip_effect_frame(e, 1, BASE, LEVELS, initial)
        self.assertEqual(initial, original)
        self.assertEqual(frame.segment_masks["h6076"], initial.segment_masks["h6076"])
        self.assertGreater(len(set(expand(self.project(e, 1)))), 1)
        self.assertEqual(len(self.project(e, 2.5)), 1)
        self.assertEqual(self.project(e, 5), [(BASE["h617a"], STRIP_MASK)])

    def test_impact_keeps_blackout_and_peak_deadlines_and_restores_latest_base(self):
        e = create_active_effect(
            EffectConfig(
                type="impact", params={"blackout_duration": 0.35, "hold_duration": 0.25, "decay_duration": 0.75}
            ),
            0,
            BASE,
            LEVELS,
        )
        self.assertEqual(self.project(e, 0.34), [((0, 0, 0), STRIP_MASK)])
        peak = expand(self.project(e, 0.35))
        self.assertEqual(peak[7], e.impact_colors["h617a"])
        self.assertEqual(peak[0], BASE["h617a"])
        self.assertLessEqual(len(self.project(e, 1.0)), 3)
        current = {**BASE, "h617a": (80, 50, 20)}
        frame = strip_effect_frame(e, 1.35, current, LEVELS, EffectFrame())
        self.assertEqual(frame.segment_masks["h617a"], [((80, 50, 20), STRIP_MASK)])

    def test_quiet_twinkle_and_short_bloom_are_not_forced_into_strip_animation(self):
        for kind, duration in (("twinkle", 4), ("bloom", 0.5)):
            e = create_active_effect(EffectConfig(type=kind, duration=duration), 0, BASE, LEVELS)
            self.assertEqual(strip_effect_frame(e, 0.1, BASE, LEVELS, EffectFrame()).segment_masks, {})


class Player(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lights = [MockUnifiedLight(k, "SIM", short_name=k, sim_latency_ms=0) for k in BASE]
        self.strip = self.lights[1]
        self.strip.segment_control_enabled = True
        self.controller = UnifiedLightingController(self.lights)
        await self.controller.connect_all()

    async def asyncTearDown(self):
        await self.controller.disconnect_all()

    def player(self, cues):
        return ChoreographyPlayer(
            ChoreographyTimeline("spatial", cues=[scene(), *cues]), self.controller, SimulatedClock()
        )

    async def test_sweep_mirroring_is_opt_in_and_cue_is_unchanged(self):
        authored = cue(targets=["h6076"])
        before = deepcopy(authored.to_dict())
        p = self.player([authored])
        await p.step(0)
        await p.step(1)
        await p.step(1.5)
        self.assertTrue(self.strip.last_color_masks)
        self.assertGreater(len(set(self.strip.last_segment_colors.values())), 1)
        self.assertEqual(authored.to_dict(), before)
        self.strip.last_color_masks.clear()
        self.strip.segment_control_enabled = False
        p = self.player([authored])
        await p.step(0)
        await p.step(1)
        await p.step(1.5)
        self.assertFalse(self.strip.last_color_masks)

    async def test_rate_budget_no_redundant_holds_and_latest_base_restoration(self):
        p = self.player(
            [
                cue("impact", params={"blackout_duration": 0, "hold_duration": 1, "decay_duration": 1}),
                scene(1.6, (70, 40, 20)),
            ]
        )
        await p.step(0)
        await p.step(1)
        count = len(self.strip.last_color_masks)
        for t in (1.05, 1.1, 1.2, 1.5):
            await p.step(t)
        self.assertEqual(len(self.strip.last_color_masks), count)
        previous = count
        for t in (1.6, 2, 2.1, 2.25, 2.5, 2.75, 3, 3.1):
            await p.step(t)
            self.assertLessEqual(len(self.strip.last_color_masks) - previous, 3)
            previous = len(self.strip.last_color_masks)
        self.assertEqual(set(self.strip.last_segment_colors.values()), {(70, 40, 20)})
        self.assertEqual(p._current_colors["h617a"], (70, 40, 20))
        self.assertFalse(p._active_effects)

    async def test_sweep_pacing_pause_seek_and_orphan_preemption(self):
        p = self.player([cue(targets=["h6076"]), cue("impact", start=2, targets=["h6076"])])
        await p.step(0)
        await p.step(1)
        await p.step(1.5)
        sent = len(self.strip.last_color_masks)
        for t in (1.51, 1.6, 1.7):
            await p.step(t)
        self.assertEqual(len(self.strip.last_color_masks), sent)
        p.clock.pause()
        await p.step(1.75)
        self.assertEqual(len(self.strip.last_color_masks), sent)
        p.clock.resume()
        await p.step(2)
        self.assertEqual(set(self.strip.last_segment_colors.values()), {BASE["h617a"]})
        await p.step(0.5)
        self.assertEqual(set(self.strip.last_segment_colors.values()), {BASE["h617a"]})

    async def test_failed_restoration_is_retained_and_retried(self):
        p = self.player([cue("impact", params={"blackout_duration": 0, "hold_duration": 0.2, "decay_duration": 0.2})])
        await p.step(0)
        await p.step(1)
        original = self.strip.set_color_mask
        self.strip.set_color_mask = AsyncMock(side_effect=RuntimeError("failed restore"))
        await p.step(1.4)
        self.assertTrue(p._active_effects)
        self.strip.set_color_mask = original
        await p.step(1.7)
        self.assertFalse(p._active_effects)
        self.assertEqual(set(self.strip.last_segment_colors.values()), {BASE["h617a"]})

    async def test_legacy_accent_uses_same_colors_and_authored_duration(self):
        p = self.player([ChoreographyCue(1, cue_type="accent")])
        await p.step(0)
        await p.step(1)
        self.assertIsNone(p._active_accent)
        self.assertEqual(len(p._active_effects), 1)
        self.assertAlmostEqual(p._active_effects[0].duration, 0.35)
        self.assertTrue(self.strip.last_color_masks)
        await p.step(1.35)
        self.assertFalse(p._active_effects)

    async def test_slow_writes_replan_at_expiry_without_replaying_peak_or_backlog(self):
        class Clock:
            position = 0.0

            def current_time(self):
                return self.position

            def is_paused(self):
                return False

        clock = Clock()
        timeline = ChoreographyTimeline(
            "slow",
            cues=[
                scene(),
                cue("impact", params={"blackout_duration": 0, "hold_duration": 0.15, "decay_duration": 0.2}),
            ],
        )
        p = ChoreographyPlayer(timeline, self.controller, clock)
        await p.step()
        calls = []
        original = self.strip.set_color_mask

        async def slow(r, g, b, mask):
            calls.append((clock.position, (r, g, b), mask))
            await original(r, g, b, mask)
            clock.position += 0.2  # Deliberately much slower than measured ~30 ms.
            return 200

        self.strip.set_color_mask = slow
        clock.position = 1.0
        await p.step()
        self.assertLessEqual(len(calls), 3)
        self.assertTrue(all(color == BASE["h617a"] for t, color, mask in calls if t >= 1.35))
        self.assertTrue(p._active_effects)  # Final brightness still needs correction.
        await p.step()
        self.assertFalse(p._active_effects)
        self.assertEqual(self.strip.last_brightness, 35)
        self.assertEqual(set(self.strip.last_segment_colors.values()), {BASE["h617a"]})

    async def test_factory_enables_segments_in_the_main_build(self):
        enabled = await create_concert_controller(dry_run=True, h617a_segments=True)
        self.assertTrue(enabled.get_device("h617a").segment_control_enabled)
        default = await create_concert_controller(dry_run=True)
        self.assertTrue(default.get_device("h617a").segment_control_enabled)


class Policies(unittest.IsolatedAsyncioTestCase):
    async def test_chill_bounds_fifteen_distinct_colors_and_never_advances_unsent_peaks(self):
        strip = MockUnifiedLight("H617A", "SIM", short_name="h617a", sim_latency_ms=0)
        strip.segment_control_enabled = True
        controller = UnifiedLightingController([strip])
        await controller.connect_all()

        class Cache:
            def get(self, identity):
                return None

        owner = Autopilot(controller, Cache(), client=Mock())
        light = owner.lease.devices[0]
        try:
            await light.set_color(0, 0, 0)
            await light.set_brightness(0)
            owner.chill = True
            owner.chill_policy.begin(owner, True)
            for index in range(15):
                await light.set_color_mask(255, 10 + index * 10, 20 + index * 5, 1 << index)
            await light.set_brightness(100)
            owner.chill_policy.end(owner)
            for step in range(8):
                now = 100 + step * 0.25
                before = dict(light.segments)
                sent = len(strip.last_color_masks)
                await owner.chill_policy.flush(owner, now, force=True)
                self.assertLessEqual(len(strip.last_color_masks) - sent, 3)
                for index, color in light.segments.items():
                    self.assertLessEqual(abs(max(color) - max(before[index])), 12)
                sent = len(strip.last_color_masks)
                await owner.chill_policy.flush(owner, now + 0.125)
                self.assertEqual(len(strip.last_color_masks), sent)
            self.assertTrue(all(max(c) > 0 for c in light.segments.values()))
        finally:
            await controller.disconnect_all()

    async def test_real_player_runs_through_policies_and_api(self):
        strip = MockUnifiedLight("H617A", "SIM", short_name="h617a", sim_latency_ms=0)
        strip.segment_control_enabled = True
        controller = UnifiedLightingController([strip])
        await controller.connect_all()
        timeline = ChoreographyTimeline("test", cues=[scene(), cue("sweep", targets=["h617a"])])

        class Cache:
            def get(self, identity):
                return timeline

        owner = Autopilot(controller, Cache(), client=Mock())
        owner.observe(track())
        position = 0
        owner.clock.current_time = lambda: position
        owner.master_brightness = 50
        owner.fixture_trims["h617a"] = 15
        owner.fixture_color_locks["h617a"] = (255, 0, 0)
        try:
            for position in (0, 1, 1.5):
                await owner.render_step()
            self.assertLessEqual(strip.last_brightness, 15)
            self.assertTrue(all(c[1:] == (0, 0) for c in strip.last_segment_colors.values()))
            colors = collect(owner, "test", 1)["lighting"]["fixtures"][0]["segment_colors"]
            self.assertEqual(len(colors), 15)
            self.assertEqual(colors, [strip.last_segment_colors[i] for i in range(1, 16)])
            owner.chill = True
            for position in (1.75, 2, 2.25):
                await owner.render_step(now=100 + position)
            self.assertLessEqual(strip.last_brightness, 15)
            self.assertEqual(len(owner.chill_policy.raw["h617a"]["colors"]), 15)
            owner.power_gate.accept("off", "off")
            await owner.render_step()
            before = strip.send_count
            position = 3
            await owner.render_step()
            self.assertEqual(strip.send_count, before)
            owner.power_gate.accept("on", "on")
            await owner.render_step()
            await owner.render_step()
            self.assertEqual(owner.power_gate.phase, "completed")
            self.assertLessEqual(strip.last_brightness, 15)
        finally:
            await controller.disconnect_all()


if __name__ == "__main__":
    unittest.main()
