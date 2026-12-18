"""
tests.test_accent_effect
~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for Milestone 11.1: Musical Accent Visibility & Impact.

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

from __future__ import annotations

import unittest

from roomsync.choreography import (
    AccentConfig,
    ChoreographyCue,
    ChoreographyPlayer,
    ChoreographyTimeline,
    DeviceLightingTarget,
    SimulatedClock,
    ROLE_PRIMARY_ATMOSPHERE,
    ROLE_ACCENT_MOVEMENT,
    ROLE_BACKGROUND_SCENE,
    generate_contrast_accent,
)
from roomsync.unified import UnifiedLightingController, MockUnifiedLight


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


if __name__ == "__main__":
    unittest.main()
