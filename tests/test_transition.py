"""
tests.test_transition
~~~~~~~~~~~~~~~~~~~~~
Unit tests for RoomSync Milestone 8: Smooth Lighting Transitions & Reusable Animation Foundation.
Tests color interpolation, exact target guarantees, interruption & redirection,
redundant frame skipping, non-overlapping writes, overrun handling, and clean shutdown.
"""

from __future__ import annotations

import asyncio
import unittest

from roomsync.transition import (
    smoothstep,
    smootherstep,
    linear,
    cubic_ease_in_out,
    interpolate_color,
    LightingTransitionEngine,
)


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
            default_hz=20.0,       # 50ms interval (2-3 frames)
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
