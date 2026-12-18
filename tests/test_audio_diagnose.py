"""
tests.test_audio_diagnose
~~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for roomsync.audio_diagnose:
  - AudioFeatureExtractor (filterbank math, band separation, RMS, peak)
  - CiderPlaybackExtrapolator (monotonic extrapolation, drift tracking, seek detection)
  - Diagnostic rendering utilities
"""

import math
import unittest

from roomsync.audio_diagnose import (
    AudioFeatureExtractor,
    CiderPlaybackExtrapolator,
    _render_meter,
)


class TestAudioFeatureExtractor(unittest.TestCase):
    """Tests for AudioFeatureExtractor frequency band separation and metrics."""

    def setUp(self) -> None:
        self.extractor = AudioFeatureExtractor(sample_rate=48000)

    def test_empty_buffer(self) -> None:
        features = self.extractor.process([])
        self.assertEqual(features.rms, 0.0)
        self.assertEqual(features.bass_rms, 0.0)
        self.assertEqual(features.mid_rms, 0.0)
        self.assertEqual(features.high_rms, 0.0)
        self.assertEqual(features.peak, 0.0)

    def test_dc_signal(self) -> None:
        # Constant DC signal of 0.5: Highpass should attenuate to zero, peak is 0.5
        samples = [0.5] * 4800
        features = self.extractor.process(samples)
        self.assertAlmostEqual(features.peak, 0.5, places=5)
        self.assertAlmostEqual(features.rms, 0.5, places=5)
        # In steady-state DC, highpass must be near zero
        self.assertLess(features.high_rms, 0.05)
        # Bass lowpass should capture the DC level
        self.assertGreater(features.bass_rms, 0.45)

    def test_low_frequency_bass_isolation(self) -> None:
        # 100 Hz pure sine wave at 48 kHz (Bass region)
        freq = 100.0
        sr = 48000
        samples = [0.5 * math.sin(2.0 * math.pi * freq * i / sr) for i in range(4800)]
        features = self.extractor.process(samples)

        # Expected RMS of sine wave with amp 0.5 is 0.5 / sqrt(2) ~= 0.3535
        self.assertAlmostEqual(features.rms, 0.3535, delta=0.01)
        self.assertAlmostEqual(features.peak, 0.5, delta=0.01)

        # Bass energy should significantly exceed high energy
        self.assertGreater(features.bass_rms, 0.25)
        self.assertLess(features.high_rms, 0.05)

    def test_high_frequency_treble_isolation(self) -> None:
        # 8000 Hz pure sine wave at 48 kHz (Treble region)
        freq = 8000.0
        sr = 48000
        samples = [0.5 * math.sin(2.0 * math.pi * freq * i / sr) for i in range(4800)]
        features = self.extractor.process(samples)

        self.assertAlmostEqual(features.rms, 0.3535, delta=0.01)
        # High energy should significantly exceed bass energy
        self.assertGreater(features.high_rms, 0.25)
        self.assertLess(features.bass_rms, 0.05)

    def test_reset_clears_internal_filter_state(self) -> None:
        samples = [0.8] * 1000
        self.extractor.process(samples)
        self.assertNotEqual(self.extractor._lp_prev, 0.0)

        self.extractor.reset()
        self.assertEqual(self.extractor._lp_prev, 0.0)
        self.assertEqual(self.extractor._hp_prev_in, 0.0)
        self.assertEqual(self.extractor._hp_prev_out, 0.0)


class TestCiderPlaybackExtrapolator(unittest.TestCase):
    """Tests for continuous clock extrapolation between 1-second REST ticks."""

    def setUp(self) -> None:
        self.extrapolator = CiderPlaybackExtrapolator(seek_threshold_s=0.5)

    def test_first_sample_initialization(self) -> None:
        state = self.extrapolator.update(
            track_id="song_1",
            state="playing",
            reported_pos_s=10.0,
            duration_s=200.0,
            now_perf=100.0,
        )
        self.assertEqual(state.track_id, "song_1")
        self.assertEqual(state.reported_pos_s, 10.0)
        self.assertEqual(state.extrapolated_pos_s, 10.0)
        self.assertEqual(state.drift_ms, 0.0)
        self.assertFalse(state.is_seek)

    def test_steady_state_monotonic_extrapolation(self) -> None:
        # Initialize at t=100.0 with track pos 10.0
        self.extrapolator.update("song_1", "playing", 10.0, 200.0, now_perf=100.0)

        # 200 ms later, Cider still reports 10.0 (discrete tick not yet fired)
        s1 = self.extrapolator.update("song_1", "playing", 10.0, 200.0, now_perf=100.200)
        self.assertAlmostEqual(s1.extrapolated_pos_s, 10.200, places=3)
        self.assertFalse(s1.is_seek)

        # 500 ms later, Cider still reports 10.0
        s2 = self.extrapolator.update("song_1", "playing", 10.0, 200.0, now_perf=100.500)
        self.assertAlmostEqual(s2.extrapolated_pos_s, 10.500, places=3)

    def test_tick_arrival_and_drift_calculation(self) -> None:
        # Initialize at t=100.0 with track pos 10.0
        self.extrapolator.update("song_1", "playing", 10.0, 200.0, now_perf=100.0)

        # At t=101.015, Cider emits its next 1-second tick: 11.020
        # Extrapolated would be 10.0 + 1.015 = 11.015
        # Discrepancy is 11.020 - 11.015 = +0.005s (+5.0 ms)
        s = self.extrapolator.update("song_1", "playing", 11.020, 200.0, now_perf=101.015)
        self.assertAlmostEqual(s.reported_pos_s, 11.020, places=3)
        self.assertAlmostEqual(s.extrapolated_pos_s, 11.015, places=3)
        self.assertAlmostEqual(self.extrapolator.get_position(101.065), 11.070, places=3)
        self.assertAlmostEqual(s.drift_ms, 5.0, delta=0.5)
        self.assertFalse(s.is_seek)

    def test_paused_playback_freezes_extrapolation(self) -> None:
        # Initialize playing
        self.extrapolator.update("song_1", "playing", 25.0, 200.0, now_perf=100.0)

        # Pause at t=100.500
        s_pause = self.extrapolator.update("song_1", "paused", 25.0, 200.0, now_perf=100.500)
        self.assertEqual(s_pause.state, "paused")
        self.assertAlmostEqual(s_pause.extrapolated_pos_s, 25.0, places=3)

        # 2 seconds later while still paused, position must NOT advance
        s_still_paused = self.extrapolator.update("song_1", "paused", 25.0, 200.0, now_perf=102.500)
        self.assertEqual(s_still_paused.extrapolated_pos_s, 25.0)

    def test_seek_jump_detection(self) -> None:
        # Initialize playing at 10.0s
        self.extrapolator.update("song_1", "playing", 10.0, 200.0, now_perf=100.0)

        # User jumps forward to 60.0s at t=100.300 (extrapolated was 10.3s)
        # Discrepancy = 60.0 - 10.3 = 49.7s (> seek_threshold 0.5s)
        s_seek = self.extrapolator.update("song_1", "playing", 60.0, 200.0, now_perf=100.300)
        self.assertTrue(s_seek.is_seek)
        self.assertAlmostEqual(s_seek.extrapolated_pos_s, 60.0, places=3)
        self.assertEqual(s_seek.drift_ms, 0.0)

        # Subsequent playback continues from 60.0s smoothly
        s_next = self.extrapolator.update("song_1", "playing", 60.0, 200.0, now_perf=100.400)
        self.assertFalse(s_next.is_seek)
        self.assertAlmostEqual(s_next.extrapolated_pos_s, 60.100, places=3)

    def test_track_change_reanchoring(self) -> None:
        # Song 1
        self.extrapolator.update("song_1", "playing", 180.0, 200.0, now_perf=100.0)

        # Song 2 starts at 0.0s
        s_new = self.extrapolator.update("song_2", "playing", 0.0, 150.0, now_perf=101.0)
        self.assertEqual(s_new.track_id, "song_2")
        self.assertAlmostEqual(s_new.extrapolated_pos_s, 0.0, places=3)
        self.assertFalse(s_new.is_seek)


class TestRenderMeter(unittest.TestCase):
    """Tests for terminal ASCII meter formatting."""

    def test_zero_level(self) -> None:
        meter = _render_meter(0.0, max_val=0.10, width=10)
        self.assertEqual(meter, "----------")

    def test_half_level(self) -> None:
        meter = _render_meter(0.05, max_val=0.10, width=10)
        self.assertEqual(meter, "#####-----")

    def test_full_level(self) -> None:
        meter = _render_meter(0.10, max_val=0.10, width=10)
        self.assertEqual(meter, "##########")

    def test_overshoot_clamps_to_width(self) -> None:
        meter = _render_meter(0.50, max_val=0.10, width=10)
        self.assertEqual(meter, "##########")


if __name__ == "__main__":
    unittest.main()
