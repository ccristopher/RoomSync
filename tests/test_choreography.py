"""RoomSync choreography tests."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest

from roomsync.audio.capture import (
    CiderPlaybackExtrapolator,
)
from roomsync.engine.choreography import (
    ChoreographyCue,
    ChoreographyPlayer,
    ChoreographySection,
    ChoreographyTimeline,
    DeviceLightingTarget,
    MonotonicClock,
    SimulatedClock,
    format_timeline_preview,
    load_timeline_json,
    resolve_easing,
    save_timeline_json,
)
from roomsync.engine.transition import (
    LightingTransitionEngine,
    cubic_ease_in_out,
    interpolate_color,
    linear,
    smootherstep,
    smoothstep,
)
from roomsync.hardware.unified import (
    MockUnifiedLight,
    UnifiedLightingController,
)


class TestChoreographyModels(unittest.TestCase):
    """Test data models, JSON serialization, and timeline parsing."""

    def test_device_lighting_target_clamping_and_dict(self) -> None:
        tgt = DeviceLightingTarget.from_dict(
            {
                "color": [300, -20, 128],
                "brightness": 120,
                "accent": {"type": "flash", "duration": 0.2},
            }
        )
        self.assertEqual(tgt.color, (255, 0, 128))
        self.assertEqual(tgt.brightness, 100)
        self.assertIsNotNone(tgt.accent)

        d = tgt.to_dict()
        self.assertEqual(d["color"], [255, 0, 128])
        self.assertEqual(d["brightness"], 100)
        self.assertEqual(d["accent"]["type"], "flash")

    def test_choreography_cue_parsing_and_sorting(self) -> None:
        c1 = ChoreographyCue.from_dict(
            {
                "time_s": 5.0,
                "label": "Cue 2",
                "section": "Verse",
                "transition_s": 1.5,
                "easing": "smoothstep",
                "devices": {
                    "h6076": {"color": [10, 20, 30], "brightness": 50},
                    "h617a": [40, 50, 60],
                },
            }
        )
        self.assertEqual(c1.time_s, 5.0)
        self.assertEqual(c1.label, "Cue 2")
        self.assertEqual(c1.devices["h6076"].color, (10, 20, 30))
        self.assertEqual(c1.devices["h6076"].brightness, 50)
        self.assertEqual(c1.devices["h617a"].color, (40, 50, 60))

        c0 = ChoreographyCue(time_s=1.0, label="Cue 1")
        timeline = ChoreographyTimeline(
            title="Test",
            cues=[c1, c0],
        )
        # Check automatic chronological sorting
        self.assertEqual(timeline.cues[0].time_s, 1.0)
        self.assertEqual(timeline.cues[1].time_s, 5.0)

    def test_section_and_cue_lookup(self) -> None:
        s1 = ChoreographySection(name="Intro", start_s=0.0, end_s=10.0)
        s2 = ChoreographySection(name="Verse", start_s=10.0, end_s=25.0)
        c1 = ChoreographyCue(time_s=0.0, label="Intro Start")
        c2 = ChoreographyCue(time_s=10.0, label="Verse Start")
        c3 = ChoreographyCue(time_s=18.0, label="Verse Mid")

        timeline = ChoreographyTimeline(
            title="Test",
            sections=[s1, s2],
            cues=[c1, c2, c3],
            duration_s=25.0,
        )

        self.assertEqual(timeline.get_section_at(5.0), s1)
        self.assertEqual(timeline.get_section_at(12.0), s2)
        self.assertIsNone(timeline.get_section_at(30.0))

        self.assertEqual(timeline.get_active_cue_at(5.0), c1)
        self.assertEqual(timeline.get_active_cue_at(10.0), c2)
        self.assertEqual(timeline.get_active_cue_at(15.0), c2)
        self.assertEqual(timeline.get_active_cue_at(20.0), c3)
        self.assertIsNone(timeline.get_active_cue_at(-1.0))

    def _sample_timeline(self) -> ChoreographyTimeline:
        return ChoreographyTimeline(
            title="Sample Concert",
            artist="RoomSync",
            duration_s=30.0,
            sections=[
                ChoreographySection(name="Atmospheric Opening", start_s=0.0, end_s=10.0),
                ChoreographySection(name="Chorus", start_s=10.0, end_s=20.0),
                ChoreographySection(name="Outro", start_s=20.0, end_s=30.0),
            ],
            cues=[
                ChoreographyCue(
                    time_s=0.0,
                    label="Intro",
                    section="Atmospheric Opening",
                    devices={
                        "h6076": DeviceLightingTarget(color=(20, 40, 100), brightness=40),
                        "h617a": DeviceLightingTarget(color=(10, 60, 120), brightness=35),
                        "zengge": DeviceLightingTarget(color=(140, 60, 20), brightness=45),
                    },
                ),
                ChoreographyCue(
                    time_s=10.0,
                    label="Drop",
                    section="Chorus",
                    devices={"h6076": DeviceLightingTarget(color=(255, 80, 120), brightness=95)},
                ),
            ],
        )

    def test_json_roundtrip_serialization(self) -> None:
        timeline = self._sample_timeline()
        d = timeline.to_dict()
        restored = ChoreographyTimeline.from_dict(d)

        self.assertEqual(restored.title, timeline.title)
        self.assertEqual(restored.duration_s, timeline.duration_s)
        self.assertEqual(len(restored.sections), len(timeline.sections))
        self.assertEqual(len(restored.cues), len(timeline.cues))

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            tf_path = tf.name

        try:
            save_timeline_json(timeline, tf_path)
            loaded = load_timeline_json(tf_path)
            self.assertEqual(loaded.title, timeline.title)
            self.assertEqual(len(loaded.cues), len(timeline.cues))
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_format_timeline_preview_contains_required_sections(self) -> None:
        preview = format_timeline_preview(self._sample_timeline())
        self.assertIn("Atmospheric Opening", preview)
        self.assertIn("Chorus", preview)
        self.assertIn("Outro", preview)
        self.assertIn("H6076", preview)
        self.assertIn("H617A", preview)
        self.assertIn("ZENGGE", preview)

    def test_resolve_easing_fallbacks(self) -> None:
        self.assertEqual(resolve_easing("linear"), linear)
        self.assertEqual(resolve_easing("smoothstep"), smoothstep)
        # Unknown easing gracefully falls back to smoothstep
        self.assertEqual(resolve_easing("unknown_nonexistent"), smoothstep)


class TestTimingClocks(unittest.TestCase):
    """Test controllable test clocks and monotonic clock."""

    def test_simulated_clock_stepping_and_pausing(self) -> None:
        clock = SimulatedClock(10.0)
        self.assertEqual(clock.current_time(), 10.0)
        self.assertFalse(clock.is_paused())

        clock.advance(2.5)
        self.assertEqual(clock.current_time(), 12.5)

        clock.pause()
        self.assertTrue(clock.is_paused())
        clock.advance(5.0)
        self.assertEqual(clock.current_time(), 12.5)  # Time frozen during pause

        clock.resume()
        self.assertFalse(clock.is_paused())
        clock.advance(1.5)
        self.assertEqual(clock.current_time(), 14.0)

        clock.set_time(30.0)
        self.assertEqual(clock.current_time(), 30.0)

    def test_monotonic_clock_play_pause_seek(self) -> None:
        clock = MonotonicClock(start_time=0.0, speed=1.0)
        t0 = clock.current_time()
        self.assertGreaterEqual(t0, 0.0)

        clock.pause()
        self.assertTrue(clock.is_paused())
        clock.resume()
        self.assertFalse(clock.is_paused())

        clock.seek(40.0)
        self.assertAlmostEqual(clock.current_time(), 40.0, delta=0.1)


class TestChoreographyPlayer(unittest.IsolatedAsyncioTestCase):
    """Test ChoreographyPlayer execution, seeking, transitions, and pause/resume."""

    async def asyncSetUp(self) -> None:
        self.lamp = MockUnifiedLight("Govee H6076 Floor Lamp (BLE)", "BLE", short_name="H6076-BLE", sim_latency_ms=2.0)
        self.strip = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="H617A", sim_latency_ms=2.0)
        self.projector = MockUnifiedLight("ZENGGE Sunset Projector", "BLE", short_name="ZENGGE", sim_latency_ms=1.0)

        self.controller = UnifiedLightingController([self.lamp, self.strip, self.projector])
        await self.controller.connect_all()

    async def test_gradual_transition_per_device_interpolation(self) -> None:
        """Verify per-device complementary color interpolation across a 2.0s transition."""
        cue0 = ChoreographyCue(
            time_s=0.0,
            label="Opening",
            transition_s=0.0,
            devices={
                "h6076": DeviceLightingTarget(color=(0, 0, 0)),
                "h617a": DeviceLightingTarget(color=(0, 0, 0)),
                "zengge": DeviceLightingTarget(color=(0, 0, 0)),
            },
        )
        cue1 = ChoreographyCue(
            time_s=2.0,
            label="Swell",
            transition_s=2.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(100, 0, 0)),  # Transitions 0 -> 100 Red
                "h617a": DeviceLightingTarget(color=(0, 200, 0)),  # Transitions 0 -> 200 Green
                "zengge": DeviceLightingTarget(color=(0, 0, 150)),  # Transitions 0 -> 150 Blue
            },
        )
        timeline = ChoreographyTimeline("Test Show", duration_s=10.0, cues=[cue0, cue1])
        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock, transition_hz=10.0)

        # t=0.0: Initial instant cue
        await player.step(0.0)
        self.assertEqual(player._current_colors["h6076"], (0, 0, 0))
        self.assertEqual(player._current_colors["h617a"], (0, 0, 0))
        self.assertEqual(player._current_colors["zengge"], (0, 0, 0))

        # t=2.0: Transition begins
        await player.step(2.0)
        self.assertTrue(player.telemetry.is_transitioning)

        # t=3.0: Midpoint (50% progress, smoothstep(0.5) == 0.5)
        await player.step(3.0)
        self.assertEqual(player._current_colors["h6076"], (50, 0, 0))
        self.assertEqual(player._current_colors["h617a"], (0, 100, 0))
        self.assertEqual(player._current_colors["zengge"], (0, 0, 75))

        # t=4.0: Transition complete
        await player.step(4.0)
        self.assertFalse(player.telemetry.is_transitioning)
        self.assertEqual(player._current_colors["h6076"], (100, 0, 0))
        self.assertEqual(player._current_colors["h617a"], (0, 200, 0))
        self.assertEqual(player._current_colors["zengge"], (0, 0, 150))

    async def test_instant_cue_change(self) -> None:
        """Verify instant scene cut (0.0s transition) updates all devices immediately."""
        cue = ChoreographyCue(
            time_s=1.0,
            label="Instant Flash",
            transition_s=0.0,
            easing="instant",
            devices={
                "h6076": DeviceLightingTarget(color=(255, 255, 255)),
                "h617a": DeviceLightingTarget(color=(255, 255, 255)),
                "zengge": DeviceLightingTarget(color=(255, 255, 255)),
            },
        )
        timeline = ChoreographyTimeline("Test", cues=[cue], duration_s=5.0)
        clock = SimulatedClock(1.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock)

        await player.step(1.0)
        self.assertFalse(player.telemetry.is_transitioning)
        self.assertEqual(player._current_colors["h6076"], (255, 255, 255))
        self.assertEqual(player._current_colors["h617a"], (255, 255, 255))
        self.assertEqual(player._current_colors["zengge"], (255, 255, 255))

    async def test_stale_cue_skipping_on_forward_seek(self) -> None:
        """Verify that seeking forward skips intermediate cues without backlog."""
        cues = [
            ChoreographyCue(time_s=1.0, label="Cue 1", devices={"h6076": DeviceLightingTarget((10, 0, 0))}),
            ChoreographyCue(time_s=2.0, label="Cue 2", devices={"h6076": DeviceLightingTarget((20, 0, 0))}),
            ChoreographyCue(time_s=3.0, label="Cue 3", devices={"h6076": DeviceLightingTarget((30, 0, 0))}),
            ChoreographyCue(time_s=4.0, label="Cue 4", devices={"h6076": DeviceLightingTarget((40, 0, 0))}),
            ChoreographyCue(time_s=5.0, label="Cue 5", devices={"h6076": DeviceLightingTarget((50, 0, 0))}),
        ]
        timeline = ChoreographyTimeline("Test Seek", cues=cues, duration_s=10.0)
        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock)

        # Step at 0.0s
        await player.step(0.0)
        self.assertEqual(player.telemetry.cues_executed, 0)

        # Seek jump forward directly to 4.5s
        clock.set_time(4.5)
        await player.step(4.5)

        # Cue 4 was active; intermediate Cues 1, 2, 3 were skipped
        self.assertGreaterEqual(player.telemetry.cues_skipped_seek, 3)
        self.assertEqual(player.telemetry.active_cue_label, "Cue 4")
        self.assertEqual(player._current_colors["h6076"], (40, 0, 0))

    async def test_backward_seek_handling(self) -> None:
        """Verify that seeking backward applies the earlier active cue."""
        cues = [
            ChoreographyCue(time_s=2.0, label="Early", devices={"h6076": DeviceLightingTarget((10, 20, 30))}),
            ChoreographyCue(time_s=10.0, label="Late", devices={"h6076": DeviceLightingTarget((70, 80, 90))}),
        ]
        timeline = ChoreographyTimeline("Test", cues=cues, duration_s=20.0)
        clock = SimulatedClock(12.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock)

        # Step at 12.0s (Late cue is active)
        await player.step(12.0)
        self.assertEqual(player._current_colors["h6076"], (70, 80, 90))

        # Seek backward to 4.0s (Early cue should now apply)
        clock.set_time(4.0)
        await player.step(4.0)
        self.assertEqual(player.telemetry.active_cue_label, "Early")
        self.assertEqual(player._current_colors["h6076"], (10, 20, 30))

    async def test_pause_freezes_updates(self) -> None:
        """Verify that when clock is paused, no new dispatches occur."""
        cue = ChoreographyCue(
            time_s=2.0,
            label="Cue",
            transition_s=2.0,
            devices={"h6076": DeviceLightingTarget((100, 100, 100))},
        )
        timeline = ChoreographyTimeline("Test", cues=[cue], duration_s=10.0)
        clock = SimulatedClock(1.0)
        player = ChoreographyPlayer(timeline, self.controller, clock=clock)

        await player.step(1.0)
        dispatches_before = player.telemetry.total_batch_dispatches

        # Pause clock
        clock.pause()
        await player.step(1.0)
        self.assertTrue(player.telemetry.is_paused)
        self.assertEqual(player.telemetry.total_batch_dispatches, dispatches_before)

    async def test_device_fault_isolation(self) -> None:
        """Verify that a failing device does not crash player or abort others."""
        broken_lamp = MockUnifiedLight("Broken Lamp", "BLE", short_name="Broken", fail_verify=True, verify=True)
        working_strip = MockUnifiedLight("Working Strip", "BLE", short_name="H617A")
        ctrl = UnifiedLightingController([broken_lamp, working_strip])
        await ctrl.connect_all()

        cue = ChoreographyCue(
            time_s=0.0,
            label="Cue",
            devices={
                "broken": DeviceLightingTarget((255, 0, 0)),
                "h617a": DeviceLightingTarget((0, 255, 0)),
            },
        )
        timeline = ChoreographyTimeline("Test", cues=[cue], duration_s=5.0)
        clock = SimulatedClock(0.0)
        player = ChoreographyPlayer(timeline, ctrl, clock=clock)

        # Step should not raise an exception
        telem = await player.step(0.0)
        self.assertGreater(telem.total_batch_dispatches, 0)
        # Working device received color
        self.assertEqual(working_strip.last_color, (0, 255, 0))


class TestTimingValidationAndExtrapolator(unittest.TestCase):
    """
    Phase 1 Timing Validation:
    - Normal 1-second ticks at steady state.
    - Deliberate pause and clean resumption without phantom drift.
    - False seek investigation: delayed ~1.0s ticks do NOT trigger false seeks.
    - True seek jumps (>1.5s forward jump, or negative backward jump) trigger is_seek = True.
    """

    def setUp(self) -> None:
        self.extrapolator = CiderPlaybackExtrapolator(seek_threshold_s=0.5)

    def test_steady_state_normal_one_second_ticks(self) -> None:
        # Start at 10.0s
        self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=0.0)

        # Intermediate poll at 0.5s: extrapolated = 10.5
        s1 = self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=0.5)
        self.assertAlmostEqual(s1.extrapolated_pos_s, 10.5, places=3)
        self.assertFalse(s1.is_seek)

        # Normal 1-second tick at 1.05s (50 ms elapsed timer jitter in Cider)
        s2 = self.extrapolator.update("trk", "playing", 11.0, 100.0, now_perf=1.05)
        self.assertAlmostEqual(s2.extrapolated_pos_s, 11.05, places=3)
        self.assertFalse(s2.is_seek)
        self.assertAlmostEqual(s2.drift_ms, -50.0, delta=1.0)

    def test_delayed_tick_does_not_trigger_false_seek(self) -> None:
        """
        Investigate false seek prevention:
        If Cider's 1-second tick is delayed by 600 ms due to thread scheduling or polling latency
        (elapsed wall time = 1.6s, but Cider position advanced by 1.0s), verify it is NOT
        misclassified as an intentional user seek.
        """
        self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=0.0)
        self.extrapolator.update("trk", "playing", 11.0, 100.0, now_perf=1.0)

        # Delayed tick: 1.6s elapsed, reported_pos steps to 12.0 (a standard 1.0s track advancement)
        s_delayed = self.extrapolator.update("trk", "playing", 12.0, 100.0, now_perf=2.60)
        self.assertFalse(s_delayed.is_seek, "Delayed 1-second tick must NOT be flagged as a seek")
        self.assertAlmostEqual(s_delayed.extrapolated_pos_s, 12.6, places=3)

    def test_deliberate_pause_and_clean_resumption(self) -> None:
        """Verify that pausing freezes extrapolation and resuming does not accumulate phantom drift."""
        # Playing at 10.0s
        self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=0.0)

        # Pause at 1.0s
        s_pause = self.extrapolator.update("trk", "paused", 10.0, 100.0, now_perf=1.0)
        self.assertEqual(s_pause.state, "paused")
        self.assertEqual(s_pause.extrapolated_pos_s, 10.0)

        # Polled 2 seconds later while still paused: position must remain 10.0s
        s_still_paused = self.extrapolator.update("trk", "paused", 10.0, 100.0, now_perf=3.0)
        self.assertEqual(s_still_paused.extrapolated_pos_s, 10.0)

        # Resumed at 3.5s
        s_resumed = self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=3.5)
        self.assertEqual(s_resumed.extrapolated_pos_s, 10.0)
        self.assertEqual(s_resumed.drift_ms, 0.0)
        self.assertFalse(s_resumed.is_seek)

        # 0.5s after resume: extrapolated should be exactly 10.5s
        s_mid = self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=4.0)
        self.assertAlmostEqual(s_mid.extrapolated_pos_s, 10.5, places=3)

        # First tick after resume at 4.5s (1.0s of actual playback):
        s_res_tick = self.extrapolator.update("trk", "playing", 11.0, 100.0, now_perf=4.5)
        self.assertAlmostEqual(s_res_tick.extrapolated_pos_s, 11.0, places=3)
        self.assertAlmostEqual(s_res_tick.drift_ms, 0.0, delta=1.0)
        self.assertFalse(s_res_tick.is_seek)

    def test_deliberate_forward_and_backward_seeks(self) -> None:
        """Verify that genuine forward and backward seek jumps ARE detected as seeks."""
        self.extrapolator.update("trk", "playing", 10.0, 100.0, now_perf=0.0)

        # Jump forward to 45.0s (+35 seconds jump)
        s_fwd = self.extrapolator.update("trk", "playing", 45.0, 100.0, now_perf=0.5)
        self.assertTrue(s_fwd.is_seek)
        self.assertEqual(s_fwd.extrapolated_pos_s, 45.0)

        # Jump backward to 15.0s (-30 seconds jump)
        s_bwd = self.extrapolator.update("trk", "playing", 15.0, 100.0, now_perf=1.0)
        self.assertTrue(s_bwd.is_seek)
        self.assertEqual(s_bwd.extrapolated_pos_s, 15.0)


class TestUnifiedControllerExtensions(unittest.IsolatedAsyncioTestCase):
    """Test match_device, set_colors, and set_brightness_dict on UnifiedLightingController."""

    async def asyncSetUp(self) -> None:
        self.h6076 = MockUnifiedLight("Govee H6076 Floor Lamp (BLE)", "BLE", short_name="H6076-BLE")
        self.h617a = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="H617A")
        self.zengge = MockUnifiedLight("ZENGGE Sunset Projector", "BLE", short_name="ZENGGE")
        self.ctrl = UnifiedLightingController([self.h6076, self.h617a, self.zengge])
        await self.ctrl.connect_all()

    async def test_match_device_keys(self) -> None:
        self.assertTrue(self.ctrl.match_device(self.h6076, "h6076"))
        self.assertTrue(self.ctrl.match_device(self.h6076, "h6076-ble"))
        self.assertTrue(self.ctrl.match_device(self.h617a, "h617a"))
        self.assertTrue(self.ctrl.match_device(self.zengge, "zengge"))
        self.assertTrue(self.ctrl.match_device(self.h6076, "all"))
        self.assertFalse(self.ctrl.match_device(self.h6076, "zengge"))

    async def test_set_colors_concurrent_dispatches(self) -> None:
        res = await self.ctrl.set_colors(
            {
                "h6076": (10, 20, 30),
                "h617a": (40, 50, 60),
                "zengge": (70, 80, 90),
            }
        )
        self.assertEqual(len(res), 3)
        self.assertEqual(self.h6076.last_color, (10, 20, 30))
        self.assertEqual(self.h617a.last_color, (40, 50, 60))
        self.assertEqual(self.zengge.last_color, (70, 80, 90))

    async def test_set_brightness_dict_dispatches(self) -> None:
        res = await self.ctrl.set_brightness_dict(
            {
                "h6076": 40,
                "h617a": 60,
                "zengge": 90,
            }
        )
        self.assertEqual(len(res), 3)
        self.assertEqual(self.h6076.last_brightness, 40)
        self.assertEqual(self.h617a.last_brightness, 60)
        self.assertEqual(self.zengge.last_brightness, 90)


class TestChoreographyBleTrafficReduction(unittest.IsolatedAsyncioTestCase):
    """Verify seek deduplication and redundant effect write suppression."""

    async def asyncSetUp(self) -> None:
        self.h6076 = MockUnifiedLight("Govee H6076 Floor Lamp (BLE)", "BLE", short_name="H6076")
        self.h617a = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="H617A")
        self.zengge = MockUnifiedLight("ZENGGE Sunset Projector", "BLE", short_name="ZENGGE")
        self.ctrl = UnifiedLightingController([self.h6076, self.h617a, self.zengge])
        await self.ctrl.connect_all()
        self.clock = SimulatedClock(start_time=0.0)
        self.timeline = ChoreographyTimeline(
            title="ble-traffic-test",
            cues=[
                ChoreographyCue(
                    time_s=0.0,
                    cue_type="scene",
                    devices={
                        "h6076": DeviceLightingTarget(color=(20, 40, 80), brightness=60),
                        "h617a": DeviceLightingTarget(color=(20, 40, 80), brightness=60),
                        "zengge": DeviceLightingTarget(color=(20, 40, 80), brightness=60),
                    },
                ),
                ChoreographyCue(
                    time_s=4.0,
                    cue_type="scene",
                    devices={
                        "h6076": DeviceLightingTarget(color=(120, 60, 30), brightness=90),
                        "h617a": DeviceLightingTarget(color=(120, 60, 30), brightness=90),
                        "zengge": DeviceLightingTarget(color=(120, 60, 30), brightness=90),
                    },
                ),
            ],
            duration_s=10.0,
        )
        self.player = ChoreographyPlayer(self.timeline, self.ctrl, self.clock)

    async def test_seek_dispatches_single_mask_to_h6076_without_duplicate_set_color(self) -> None:
        h6076_color_calls = []
        h6076_mask_calls = []
        orig_color = self.h6076.set_color
        orig_mask = self.h6076.set_color_mask

        async def rec_color(*args):
            h6076_color_calls.append(args)
            return await orig_color(*args)

        async def rec_mask(*args):
            h6076_mask_calls.append(args)
            return await orig_mask(*args)

        self.h6076.set_color = rec_color
        self.h6076.set_color_mask = rec_mask
        await self.player._handle_seek(4.5)
        self.assertEqual(h6076_mask_calls, [(120, 60, 30, 0x007F)])
        self.assertEqual(h6076_color_calls, [])

        # If mask dispatch fails, seek falls back to whole-device set_color.
        async def fail_mask(*args):
            raise RuntimeError("mask fail")

        self.h6076.set_color_mask = fail_mask
        await self.player._handle_seek(4.6)
        self.assertEqual(h6076_color_calls, [(120, 60, 30)])

    async def test_effect_skips_redundant_boundary_brightness_and_unchanged_masks(self) -> None:
        from types import SimpleNamespace

        from roomsync.engine.effects import EffectConfig, create_active_effect

        # Establish 100% brightness and matching H6076 segment cache.
        await self.ctrl.set_brightness_dict({"h6076": 100})
        self.player._current_brightness["h6076"] = 100
        self.player._base_brightness["h6076"] = 100

        b_calls = []
        orig_b = self.h6076.set_brightness

        async def rec_b(val):
            b_calls.append(val)
            return await orig_b(val)

        self.h6076.set_brightness = rec_b

        m_calls = []
        orig_m = self.h6076.set_color_mask

        async def rec_m(*args):
            m_calls.append(args)
            return await orig_m(*args)

        self.h6076.set_color_mask = rec_m

        eff = create_active_effect(
            EffectConfig(type="impact", duration=1.0, intensity=100, target_devices=["h6076"]),
            start_track_time_s=1.0,
            base_colors={"h6076": (50, 50, 50)},
            base_brightness={"h6076": 100},
        )
        # Populate segment cache matching the initial frame directly on the MockUnifiedLight.
        self.h6076.segment_count = 7
        self.h6076.segments = {s: (200, 100, 50) for s in range(7)}

        initial = SimpleNamespace(
            whole_device_brightness={"h6076": 100},
            whole_device_colors={"h6076": (200, 100, 50)},
            segment_masks={"h6076": [((200, 100, 50), 0x007F)]},
        )
        self.clock.set_time(1.0)
        self.player._step_time_override = 1.0
        self.player._step_interrupted = False
        self.player._step_track = self.player._track_identity()
        self.player._effect_frame_at = lambda _e, _t: initial
        await self.player._send_effect_device(eff, "h6076", initial)
        self.assertEqual(b_calls, [])
        self.assertEqual(m_calls, [])

        # Failed prior dispatch still retries masks even if segments cache matches.
        eff._runtime_dispatch["h6076"] = ("hold", 0.0, 1.0, False)
        await self.player._send_effect_device(eff, "h6076", initial)
        self.assertEqual(b_calls, [])
        self.assertEqual(m_calls, [(200, 100, 50, 0x007F)])
        m_calls.clear()

        # A changed segment mask or brightness boundary still dispatches.
        changed = SimpleNamespace(
            whole_device_brightness={"h6076": 0},
            whole_device_colors={"h6076": (10, 20, 30)},
            segment_masks={"h6076": [((10, 20, 30), 0x007F)]},
        )
        self.player._effect_frame_at = lambda _e, _t: changed
        await self.player._send_effect_device(eff, "h6076", changed)
        self.assertEqual(b_calls, [0])
        self.assertEqual(m_calls, [(10, 20, 30, 0x007F)])


class TestEasingAndInterpolation(unittest.TestCase):
    """Test easing functions and color interpolation math."""

    def test_smoothstep_bounds_and_midpoint(self):
        self.assertAlmostEqual(smoothstep(0.0), 0.0)
        self.assertAlmostEqual(smoothstep(0.5), 0.5)
        self.assertAlmostEqual(smoothstep(1.0), 1.0)
        # Clamping
        self.assertAlmostEqual(smoothstep(-0.5), 0.0)
        self.assertAlmostEqual(smoothstep(1.5), 1.0)

    def test_smoothstep_monotonic_and_eased(self):
        # Eased: smoothstep(0.2) should be less than linear(0.2) = 0.2 (ease-in)
        # 3*(0.2)^2 - 2*(0.2)^3 = 3*0.04 - 2*0.008 = 0.12 - 0.016 = 0.104
        self.assertLess(smoothstep(0.2), 0.2)
        # Eased: smoothstep(0.8) should be greater than linear(0.8) = 0.8 (ease-out)
        self.assertGreater(smoothstep(0.8), 0.8)

    def test_smootherstep_bounds(self):
        self.assertAlmostEqual(smootherstep(0.0), 0.0)
        self.assertAlmostEqual(smootherstep(0.5), 0.5)
        self.assertAlmostEqual(smootherstep(1.0), 1.0)

    def test_linear_and_cubic_bounds(self):
        self.assertAlmostEqual(linear(0.25), 0.25)
        self.assertAlmostEqual(cubic_ease_in_out(0.0), 0.0)
        self.assertAlmostEqual(cubic_ease_in_out(0.5), 0.5)
        self.assertAlmostEqual(cubic_ease_in_out(1.0), 1.0)

    def test_interpolate_exact_start_and_end(self):
        start = (255, 0, 100)
        target = (0, 200, 255)

        # t=0.0 -> exact start
        self.assertEqual(interpolate_color(start, target, 0.0), start)
        self.assertEqual(interpolate_color(start, target, -0.5), start)

        # t=1.0 -> exact target
        self.assertEqual(interpolate_color(start, target, 1.0), target)
        self.assertEqual(interpolate_color(start, target, 1.5), target)

    def test_interpolate_midpoint(self):
        start = (0, 0, 0)
        target = (100, 200, 50)
        # At t=0.5 with smoothstep, value is 50%
        mid = interpolate_color(start, target, 0.5)
        self.assertEqual(mid, (50, 100, 25))

    def test_channel_clamping(self):
        # Ensures channels never exceed [0, 255]
        start = (0, 0, 0)
        target = (255, 255, 255)
        res = interpolate_color(start, target, 0.5)
        for c in res:
            self.assertGreaterEqual(c, 0)
            self.assertLessEqual(c, 255)


class TestLightingTransitionEngine(unittest.IsolatedAsyncioTestCase):
    """Test the reusable LightingTransitionEngine."""

    async def test_exact_final_color_delivery(self):
        dispatched: list[tuple[int, int, int]] = []

        async def _mock_output(r: int, g: int, b: int):
            dispatched.append((r, g, b))

        engine = LightingTransitionEngine(
            target=_mock_output,
            default_duration=0.1,  # 100ms
            default_hz=20.0,  # 50ms interval (2-3 frames)
            initial_color=(0, 0, 0),
        )

        async with engine:
            await engine.transition_to((200, 100, 50))
            ok = await engine.wait_for_completion(timeout=1.0)
            self.assertTrue(ok)

        # Exact final color must be the last dispatched color
        self.assertTrue(len(dispatched) >= 1)
        self.assertEqual(dispatched[-1], (200, 100, 50))
        self.assertEqual(engine.last_dispatched_color, (200, 100, 50))
        self.assertEqual(engine.stats.transitions_completed, 1)

    async def test_instant_mode(self):
        dispatched: list[tuple[int, int, int]] = []

        async def _mock_output(r: int, g: int, b: int):
            dispatched.append((r, g, b))

        engine = LightingTransitionEngine(
            target=_mock_output,
            default_duration=2.0,
            default_hz=4.0,
            initial_color=(0, 0, 0),
        )

        async with engine:
            # duration=0.0 triggers instant path
            await engine.transition_to((10, 20, 30), duration=0.0)
            self.assertEqual(dispatched, [(10, 20, 30)])
            self.assertEqual(engine.last_dispatched_color, (10, 20, 30))
            self.assertFalse(engine.is_transitioning)

            # set_immediate helper
            await engine.set_immediate(40, 50, 60)
            self.assertEqual(dispatched[-1], (40, 50, 60))
            self.assertEqual(engine.last_dispatched_color, (40, 50, 60))

    async def test_interruption_and_redirection(self):
        dispatched: list[tuple[int, int, int]] = []

        async def _mock_output(r: int, g: int, b: int):
            dispatched.append((r, g, b))

        engine = LightingTransitionEngine(
            target=_mock_output,
            default_duration=0.4,  # 400 ms
            default_hz=20.0,
            initial_color=(0, 0, 0),
        )

        async with engine:
            # Start transition to Red
            await engine.transition_to((255, 0, 0), duration=0.4)
            # Sleep 150 ms (roughly midway)
            await asyncio.sleep(0.15)

            # Interrupt towards Blue
            self.assertTrue(engine.is_transitioning)
            interrupted_from = engine.get_current_color()
            # Red channel should be non-zero and blue channel should be zero
            self.assertGreater(interrupted_from[0], 0)
            self.assertEqual(interrupted_from[2], 0)

            await engine.transition_to((0, 0, 255), duration=0.2)
            self.assertGreaterEqual(engine.stats.interruptions, 1)

            # Wait for completion of redirected target
            ok = await engine.wait_for_completion(timeout=1.0)
            self.assertTrue(ok)

        # Final color must be exact Blue (0, 0, 255)
        self.assertEqual(dispatched[-1], (0, 0, 255))
        self.assertEqual(engine.last_dispatched_color, (0, 0, 255))

    async def test_redundant_target_skipping(self):
        dispatched: list[tuple[int, int, int]] = []

        async def _mock_output(r: int, g: int, b: int):
            dispatched.append((r, g, b))

        engine = LightingTransitionEngine(
            target=_mock_output,
            default_duration=0.1,
            default_hz=20.0,
            initial_color=(50, 50, 50),
        )

        async with engine:
            # Request same color as initial: should do nothing
            await engine.transition_to((50, 50, 50))
            self.assertEqual(len(dispatched), 0)
            self.assertEqual(engine.stats.transitions_started, 0)

            # Transition to a new color
            await engine.transition_to((100, 100, 100))
            await engine.wait_for_completion(timeout=1.0)
            count_after_first = len(dispatched)

            # Requesting same completed color again: should do nothing
            await engine.transition_to((100, 100, 100))
            self.assertEqual(len(dispatched), count_after_first)

    async def test_redundant_frame_skipping(self):
        # A very slow transition with high Hz will generate identical rounded RGB on adjacent ticks
        dispatched: list[tuple[int, int, int]] = []

        async def _mock_output(r: int, g: int, b: int):
            dispatched.append((r, g, b))

        engine = LightingTransitionEngine(
            target=_mock_output,
            default_duration=0.2,
            default_hz=50.0,  # 50 Hz on a delta of only 2 RGB levels
            initial_color=(0, 0, 0),
        )

        async with engine:
            await engine.transition_to((1, 1, 1), duration=0.2)
            await engine.wait_for_completion(timeout=1.0)

        # Most ticks should have been skipped as redundant
        self.assertGreater(engine.stats.frames_skipped_redundant, 0)
        self.assertEqual(dispatched[-1], (1, 1, 1))

    async def test_non_overlapping_writes_and_overrun_handling(self):
        active_writes = 0
        max_concurrent_writes = 0
        dispatched = []

        async def _slow_output(r: int, g: int, b: int):
            nonlocal active_writes, max_concurrent_writes
            active_writes += 1
            max_concurrent_writes = max(max_concurrent_writes, active_writes)
            # Simulated slow GATT write: 60ms when frame interval is only 20ms (50 Hz)
            await asyncio.sleep(0.06)
            dispatched.append((r, g, b))
            active_writes -= 1

        engine = LightingTransitionEngine(
            target=_slow_output,
            default_duration=0.2,
            default_hz=50.0,  # 20ms interval
            initial_color=(0, 0, 0),
        )

        async with engine:
            await engine.transition_to((255, 255, 255))
            await engine.wait_for_completion(timeout=2.0)

        # Overlapping writes must be strictly 1 (serialized)
        self.assertEqual(max_concurrent_writes, 1)
        # Because write (60ms) was slower than interval (20ms), overruns must be recorded
        self.assertGreater(engine.stats.overruns, 0)
        # Final color must be exact target
        self.assertEqual(dispatched[-1], (255, 255, 255))

    async def test_clean_shutdown_and_cancellation(self):
        dispatched = []

        async def _mock_output(r: int, g: int, b: int):
            await asyncio.sleep(0.01)
            dispatched.append((r, g, b))

        engine = LightingTransitionEngine(
            target=_mock_output,
            default_duration=5.0,  # long transition
            default_hz=10.0,
            initial_color=(0, 0, 0),
        )

        engine.start()
        await engine.transition_to((255, 0, 0))
        await asyncio.sleep(0.05)
        self.assertTrue(engine.is_transitioning)

        # Stop cleanly mid-transition
        await engine.stop()
        self.assertFalse(engine.is_transitioning)
        self.assertIsNone(engine._worker_task)

        # Calling transition_to on stopped engine should raise RuntimeError
        with self.assertRaises(RuntimeError):
            await engine.transition_to((0, 255, 0))

    async def test_error_isolation(self):
        # A failing output should not crash the engine
        fail_count = 0

        async def _failing_output(r: int, g: int, b: int):
            nonlocal fail_count
            fail_count += 1
            if fail_count == 1:
                raise RuntimeError("Simulated BLE radio drop")

        engine = LightingTransitionEngine(
            target=_failing_output,
            default_duration=0.1,
            default_hz=20.0,
            initial_color=(0, 0, 0),
        )

        async with engine:
            await engine.transition_to((100, 100, 100))
            ok = await engine.wait_for_completion(timeout=1.0)
            self.assertTrue(ok)

        self.assertGreaterEqual(fail_count, 1)


if __name__ == "__main__":
    unittest.main()
