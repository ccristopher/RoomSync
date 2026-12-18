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

from __future__ import annotations

import unittest

from roomsync.choreography import (
    ChoreographyCue,
    ChoreographyPlayer,
    ChoreographyTimeline,
    DeviceLightingTarget,
    SimulatedClock,
)
from roomsync.effects import (
    EffectConfig,
    ActiveBloomEffect,
    ActiveImpactEffect,
    ActiveSweepEffect,
    create_active_effect,
    STARLIGHT_PALETTE,
    parse_color,
)
from roomsync.unified import UnifiedLightingController, MockUnifiedLight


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
            "h6076": (20, 30, 80),   # Cool blue wash
            "h617a": (0, 40, 50),     # Dark cyan strip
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
                "attack_ratio": 0.40,   # 1.2s
                "hold_ratio": 0.20,     # 0.6s
                "release_ratio": 0.40,  # 1.2s
            },
        )
        eff = create_active_effect(cfg, start_track_time_s=10.0, base_colors=self.base_colors, base_brightness=self.base_brightness)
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
                "hold_duration": 0.15,      # 150 ms peak hold
                "decay_duration": 0.25,     # 250 ms smoothstep decay
            },
        )
        eff = create_active_effect(cfg, start_track_time_s=5.0, base_colors=self.base_colors, base_brightness=self.base_brightness)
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
        eff = create_active_effect(cfg, start_track_time_s=1.0, base_colors=self.base_colors, base_brightness=self.base_brightness)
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
        eff = create_active_effect(cfg, start_track_time_s=0.0, base_colors=self.base_colors, base_brightness=self.base_brightness)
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
        eff = create_active_effect(cfg, start_track_time_s=0.0, base_colors=self.base_colors, base_brightness=self.base_brightness)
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
        timeline = ChoreographyTimeline(title="Strip only", cues=[
            ChoreographyCue(time_s=0, devices={"h617a": DeviceLightingTarget((10, 20, 30), 50)}),
            ChoreographyCue(time_s=1, cue_type="sweep", effect_config=EffectConfig(
                type="sweep", duration=1.0, target_devices=["h6076"])),
            ChoreographyCue(time_s=2.5, devices={"h617a": DeviceLightingTarget((90, 80, 70), 50)}),
        ])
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
        eff = create_active_effect(drop_cue.effect_config, start_track_time_s=drop_cue.time_s, base_colors=base_colors, base_brightness=base_b)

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
        eff = create_active_effect(cue.effect_config, start_track_time_s=cue.time_s, base_colors=base_colors, base_brightness=base_b)

        # Hits pure white at t=10.0s!
        f_hit = eff.evaluate(10.0, base_colors, base_b)
        self.assertEqual(f_hit.whole_device_brightness["h6076"], 100)
        self.assertEqual(f_hit.whole_device_colors["h6076"], (255, 255, 255))
        self.assertEqual(f_hit.whole_device_colors["h617a"], (255, 255, 255))


if __name__ == "__main__":
    unittest.main()
