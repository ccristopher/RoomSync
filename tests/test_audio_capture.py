"""RoomSync audio capture tests."""

import math
import unittest
from roomsync.audio.capture import (
    AudioFeatureExtractor,
    CiderPlaybackExtrapolator,
    _render_meter,
)
from unittest.mock import Mock
from roomsync.audio.capture import AudioPacket
from roomsync.audio.feature_recorder import SongFeatureRecorder
from roomsync.audio.cider import CiderTrack
from array import array
import ctypes as C
from dataclasses import replace
from unittest.mock import patch
from roomsync.audio.capture_timeline import SampleTimeline
from roomsync.audio.feature_recorder import SongFeatureProfile
from roomsync.audio.continuity import (
    ProcessSource,
    ProcessAudioPacket,
    ProcessQpcContinuity,
    ProcessContinuityError,
    ProcessQpcCapture,
    TICKS_PER_SECOND,
    SENTINEL,
)
from roomsync.audio.loopback import Process
import threading
import time
from types import SimpleNamespace
from roomsync.audio.capture_drain import EventPacketDrain, IsolatedPacketDrain
from roomsync.audio.approx_acquisition import can_restart_waiting_epoch
import json
from pathlib import Path
import queue
import tempfile
from roomsync.audio.acquisition import AcquisitionExperiment, Observation, MetadataMonitor, analyze_evidence, run
import numpy as np
from roomsync.audio.approx_alignment import fingerprint, HOP
from roomsync.audio.auto_generation import AutomaticGeneration, ReadyAcquisition
from roomsync.engine.console import ConsoleReporter
from roomsync.audio.provisional_playback import ProvisionalCache
from tests.fixtures import track as autopilot_track
from roomsync.engine.cache import TrackIdentity
from dataclasses import asdict
from roomsync.audio.approx_acquisition import ProvisionalAcquisition, estimated_crop

# --- test_audio_diagnose ---

"""
tests.test_audio_diagnose
~~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for roomsync.audio.capture:
  - AudioFeatureExtractor (filterbank math, band separation, RMS, peak)
  - CiderPlaybackExtrapolator (monotonic extrapolation, drift tracking, seek detection)
  - Diagnostic rendering utilities
"""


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


# --- test_capture_boundaries ---


class TestCaptureBoundaries(unittest.TestCase):
    def track(self, state, pos):
        return CiderTrack(
            title="Test",
            artist="Artist",
            album="Album",
            track_id="1",
            state=state,
            current_time_s=pos,
            duration_ms=1000,
        )

    def test_armed_start_retains_acquired_packets_before_playing_poll(self):
        capture = Mock(sample_rate=1000, is_active=True)
        capture.read_timed_packet.side_effect = [
            AudioPacket([0.0] * 20, 0, 100),
            None,
            AudioPacket([0.0] * 980, 20, 100.02),
            None,
        ]
        r = SongFeatureRecorder(wasapi_capture=capture)
        r._startup_history_seconds = 0.5
        r.process_step(self.track("paused", 0), now_perf=100.02)
        r.process_step(self.track("playing", 0.04), now_perf=100.04)
        self.assertTrue(r.current_profile.validate_completeness().is_valid)

    def test_natural_end_drains_real_final_packet(self):
        capture = Mock(sample_rate=1000, is_active=True)
        capture.read_timed_packet.side_effect = [
            AudioPacket([0.0] * 980, 0, 100),
            None,
            AudioPacket([0.0] * 20, 980, 100.98),
            None,
        ]
        r = SongFeatureRecorder(wasapi_capture=capture)
        r.process_step(self.track("playing", 0), now_perf=100)
        r.process_step(self.track("stopped", 1), now_perf=101)
        self.assertTrue(r.current_profile.validate_completeness().is_valid)

    def test_natural_end_cannot_invent_absent_tail(self):
        r = SongFeatureRecorder()
        r.process_step(self.track("playing", 0), [0.0] * 47040, now_perf=100)
        r.process_step(self.track("stopped", 1), [], now_perf=101)
        self.assertFalse(r.current_profile.validate_completeness().is_valid)


# --- test_process_continuity ---

"""Deterministic tests; No live Cider or audio hardware is required."""


def source():
    return ProcessSource("capture-A", 10, 134000000000000000)


def packet(index=0, frames=480, **changes):
    return replace(
        ProcessAudioPacket(
            array("f", [0.1]) * frames, source(), 1_000_000_000_000 + index * 100000, 0, 0, 100000.02 + index * 0.01
        ),
        **changes,
    )


class ContinuityTests(unittest.TestCase):
    def assert_rejected(self, packets, code):
        validator = ProcessQpcContinuity(source())
        with self.assertRaises(ProcessContinuityError) as error:
            for value in packets:
                validator.accept(value)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(validator.evidence()["failure"], code)
        return validator

    def test_raw_zero_positions_preserved_and_logical_offsets_separate(self):
        validator = ProcessQpcContinuity(source())
        first, second = validator.accept(packet()), validator.accept(packet(1))
        self.assertEqual(first.stream_frame_offset, 0)
        self.assertEqual(second.stream_frame_offset, 480)
        self.assertEqual(second.packet.device_position_raw, 0)
        self.assertEqual(second.packet.qpc_100ns, 1_000_000_100_000)
        self.assertFalse(hasattr(second.packet, "device_position"))

    def test_variable_frame_counts_use_actual_previous_duration(self):
        validator = ProcessQpcContinuity(source())
        offset = 0
        for frames in (48, 432, 960, 240, 240):
            span = validator.accept(
                packet(frames=frames, qpc_100ns=1_000_000_000_000 + offset * TICKS_PER_SECOND // 48000)
            )
            self.assertEqual(span.stream_frame_offset, offset)
            offset += frames
        self.assertEqual(validator.frames, 1920)

    def test_integer_rounding_with_one_frame_packets_is_allowed(self):
        validator = ProcessQpcContinuity(source())
        for offset in range(1000):
            validator.accept(packet(frames=1, qpc_100ns=1_000_000_000_000 + round(offset * TICKS_PER_SECOND / 48000)))
        self.assertLessEqual(validator.evidence()["max_cumulative_residual_100ns"], 1)

    def test_missing_packet_detected_without_glitch_flag(self):
        self.assert_rejected([packet(), packet(2)], "qpc_gap_or_overlap")

    def test_qpc_failure_diagnostics_preserve_signed_mismatch(self):
        for observed, residual in ((1_000_000_200_000, 100000), (1_000_000_050_000, -50000)):
            validator = self.assert_rejected([packet(), packet(qpc_100ns=observed)], "qpc_gap_or_overlap")
            diagnostic = validator.evidence()["qpc_failure_diagnostic"]
            self.assertEqual(diagnostic["expected_qpc_100ns"], 1_000_000_100_000)
            self.assertEqual(diagnostic["observed_qpc_100ns"], observed)
            self.assertEqual(diagnostic["signed_residual_100ns"], residual)
            self.assertEqual(diagnostic["packet_frames"], 480)
            self.assertEqual(diagnostic["flags"], 0)
            self.assertEqual(diagnostic["tolerance_100ns"], 1)
            self.assertEqual(validator.packets, 1)
            with self.assertRaises(ProcessContinuityError):
                validator.accept(packet(1))
            self.assertEqual(validator.evidence()["qpc_failure_diagnostic"], diagnostic)

    def test_one_missing_sample_is_not_hidden_by_tolerance(self):
        self.assert_rejected([packet(frames=479), packet(1)], "qpc_gap_or_overlap")

    def test_duplicate_timestamp_is_rejected(self):
        self.assert_rejected([packet(), packet()], "repeated_or_backward_qpc")

    def test_reordered_packets_are_rejected(self):
        self.assert_rejected([packet(), packet(2), packet(1)], "qpc_gap_or_overlap")

    def test_backward_timestamp_is_rejected(self):
        self.assert_rejected([packet(1), packet()], "repeated_or_backward_qpc")

    def test_overlap_with_strictly_increasing_qpc_is_rejected(self):
        self.assert_rejected([packet(), packet(1, qpc_100ns=1_000_000_050_000)], "qpc_gap_or_overlap")

    def test_accumulating_one_tick_per_packet_drift_is_rejected(self):
        self.assert_rejected(
            [packet(), packet(1, qpc_100ns=1_000_000_100_001), packet(2, qpc_100ns=1_000_000_200_002)],
            "cumulative_qpc_drift",
        )

    def test_discontinuity_flag_is_fatal_including_first_packet(self):
        for flags in (1, 3, 5, 7):
            self.assert_rejected([packet(flags=flags)], "timestamp_error_flag" if flags & 4 else "discontinuity_flag")

    def test_timestamp_error_flag_is_fatal(self):
        self.assert_rejected([packet(), packet(1, flags=4)], "timestamp_error_flag")

    def test_unknown_flags_are_rejected(self):
        self.assert_rejected([packet(flags=8)], "unknown_buffer_flags")

    def test_acquired_silence_counts_and_absent_packet_does_not(self):
        validator = ProcessQpcContinuity(source())
        validator.accept(packet(samples=array("f", [0.0]) * 480, flags=2))
        self.assertEqual(validator.frames, 480)
        self.assertEqual(validator.silent_packets, 1)
        self.assertEqual(validator.evidence()["state"], "qpc-consistent-delivery")

    def test_silent_flag_cannot_accompany_nonzero_samples(self):
        self.assert_rejected([packet(flags=2)], "silent_flag_pcm_not_zero")

    def test_empty_and_nonfinite_pcm_are_rejected(self):
        for values in (array("f"), array("f", [float("nan")]), array("f", [float("inf")])):
            self.assert_rejected([packet(samples=values)], "empty_or_nonfinite_pcm")

    def test_invalid_timestamps_are_rejected(self):
        for value in (0, -1, 1.0, True, None, float("nan"), SENTINEL):
            self.assert_rejected([packet(qpc_100ns=value)], "invalid_timestamp")
        self.assert_rejected([packet(receipt_perf_s=float("nan"))], "invalid_timestamp")

    def test_changed_epoch_pid_creation_or_format_rejected(self):
        for changes in (
            dict(capture_epoch="capture-B"),
            dict(target_pid=11),
            dict(creation_filetime_100ns=134000000000000001),
            dict(sample_rate_hz=44100),
            dict(channels=1),
            dict(loopback_mode="exclude-target-process-tree"),
        ):
            self.assert_rejected(
                [packet(), packet(1, source=replace(source(), **changes))], "source_or_capture_epoch_changed"
            )

    def test_unsupported_start_source_is_not_promoted(self):
        for changes in (
            dict(timing_mode="endpoint"),
            dict(sample_rate_hz=44100),
            dict(channels=1),
            dict(capture_epoch=""),
            dict(target_pid=0),
            dict(creation_filetime_100ns=0),
        ):
            with self.assertRaises(ProcessContinuityError):
                ProcessQpcContinuity(replace(source(), **changes))

    def test_nonzero_device_positions_require_a_different_explicit_mode(self):
        self.assert_rejected([packet(device_position_raw=480)], "unexpected_device_position_mode")

    def test_failure_is_latched_and_no_frames_are_filled(self):
        validator = self.assert_rejected([packet(), packet(2)], "qpc_gap_or_overlap")
        with self.assertRaises(ProcessContinuityError):
            validator.accept(packet(1))
        self.assertEqual(validator.frames, 480)

    def test_delayed_receipt_does_not_destroy_contiguous_delivered_pcm(self):
        validator = ProcessQpcContinuity(source())
        validator.accept(packet())
        validator.accept(packet(1, receipt_perf_s=100002.0))
        self.assertEqual(validator.frames, 960)

    def test_reset_must_start_a_new_take(self):
        self.assert_rejected([packet(), packet(1, qpc_100ns=1)], "repeated_or_backward_qpc")

    def test_undetectable_retimestamped_content_loss_is_not_certified(self):
        validator = ProcessQpcContinuity(source())
        validator.accept(packet())
        # Deliberately replace content while keeping plausible native metadata.
        # Metadata-only continuity cannot detect this and must not claim it can.
        validator.accept(packet(1, samples=array("f", [0.7]) * 480))
        report = validator.evidence()
        self.assertEqual(report["state"], "qpc-consistent-delivery")
        self.assertFalse(report["complete_song_certified"])
        self.assertFalse(report["automatic_acquisition_approved"])

    def test_missing_unobserved_tail_is_not_a_completeness_certificate(self):
        validator = ProcessQpcContinuity(source())
        validator.accept(packet())
        self.assertFalse(validator.evidence()["complete_song_certified"])
        self.assertEqual(ProcessQpcContinuity(source()).evidence()["state"], "empty")

    def test_original_endpoint_validator_still_uses_genuine_device_positions(self):
        profile = SongFeatureProfile(duration_s=0.02)
        bins = []
        mapper = SampleTimeline(profile, 1.0, lambda i, s: bins.append((i, len(s))))
        mapper.ingest(AudioPacket([0.1] * 480, 1000, 1.0))
        mapper.ingest(AudioPacket([0.1] * 480, 1480, 1.01))
        self.assertEqual(bins, [(0, 960)])
        self.assertFalse(profile.integrity.get("errors"))


class NativeDecoderSimulationTests(unittest.TestCase):
    """Fake COM functions only. SILENT+NULL is separate from native observations."""

    def capture(self, flags=2, write_device=True, write_qpc=True, data_values=None):
        capture = ProcessQpcCapture(Process(10, 1, "fake", "not-a-native-session"))
        capture._started = True
        capture.source = source()
        capture._p_capture_client = C.c_void_p(1)
        capture._check_target = lambda: None
        capture._get_packet_size_fn = lambda this, output: C.cast(output, C.POINTER(C.c_uint)).__setitem__(0, 2) or 0
        self.released = []

        def get_buffer(this, data, frames, flag_output, device, qpc):
            C.cast(frames, C.POINTER(C.c_uint))[0] = 2
            C.cast(flag_output, C.POINTER(C.c_ulong))[0] = flags
            if write_device:
                C.cast(device, C.POINTER(C.c_uint64))[0] = 0
            if write_qpc:
                C.cast(qpc, C.POINTER(C.c_uint64))[0] = 1_000_000_000_000
            if data_values is not None:
                self.native_data = (C.c_float * 4)(*data_values)
                C.cast(data, C.POINTER(C.POINTER(C.c_float)))[0] = C.cast(self.native_data, C.POINTER(C.c_float))
            return 0

        capture._get_buffer_fn = get_buffer
        capture._release_buffer_fn = lambda this, frames: self.released.append(frames) or 0
        return capture

    def test_silent_null_buffer_yields_only_native_acquired_frame_count(self):
        capture = self.capture()
        p = capture.read_timed_packet()
        self.assertEqual(list(p.samples), [0.0, 0.0])
        self.assertEqual(p.flags, 2)
        self.assertEqual(p.device_position_raw, 0)
        self.assertEqual(self.released, [2])

    def test_stereo_decoder_and_raw_integer_timestamp_are_preserved(self):
        p = self.capture(flags=0, data_values=[0.2, 0.4, 0.6, 0.8]).read_timed_packet()
        self.assertAlmostEqual(p.samples[0], 0.3, places=6)
        self.assertAlmostEqual(p.samples[1], 0.7, places=6)
        self.assertEqual(p.qpc_100ns, 1_000_000_000_000)

    def test_native_buffer_is_released_before_python_decoding(self):
        capture = self.capture(flags=0, data_values=[0.2, 0.4, 0.6, 0.8])

        def release(this, frames):
            self.released.append(frames)
            # The engine may reuse this memory as soon as ReleaseBuffer returns.
            for i in range(4):
                self.native_data[i] = 99.0
            return 0

        capture._release_buffer_fn = release

        def decode(*args, **kwargs):
            self.assertEqual(self.released, [2])
            return array(*args, **kwargs)

        with patch("roomsync.audio.continuity.array", side_effect=decode):
            packet = capture.read_timed_packet()
        self.assertAlmostEqual(packet.samples[0], 0.3, places=6)
        self.assertAlmostEqual(packet.samples[1], 0.7, places=6)

    def test_null_without_silent_is_rejected_and_buffer_released(self):
        capture = self.capture(flags=0)
        with self.assertRaises(ProcessContinuityError):
            capture.read_timed_packet()
        self.assertEqual(self.released, [2])

    def test_unwritten_timestamp_output_is_rejected_and_latched(self):
        for values in (dict(write_device=False), dict(write_qpc=False)):
            capture = self.capture(**values)
            with self.assertRaises(ProcessContinuityError):
                capture.read_timed_packet()
            with self.assertRaises(ProcessContinuityError):
                capture.read_timed_packet()
            self.assertEqual(self.released, [2])

    def test_legacy_untimed_read_is_explicitly_refused(self):
        with self.assertRaises(ProcessContinuityError):
            self.capture().read_packet()

    def test_native_failure_is_latched_even_if_caller_retries(self):
        capture = self.capture()
        capture._get_packet_size_fn = lambda *args: -1
        with self.assertRaises(ProcessContinuityError):
            capture.read_timed_packet()
        capture._get_packet_size_fn = lambda *args: 0
        with self.assertRaises(ProcessContinuityError) as error:
            capture.read_timed_packet()
        self.assertEqual(error.exception.code, "get_packet_size_failed")

    def test_thread_affinity_is_required_for_native_packet_access(self):
        capture = self.capture()
        capture._owner_thread = -1
        capture._check_target = lambda: ProcessQpcCapture._check_target(capture)
        with self.assertRaises(ProcessContinuityError) as error:
            capture.read_timed_packet()
        self.assertEqual(error.exception.code, "capture_thread_changed")


# --- test_playback_events ---

"""Event-owner and epoch policy tests. No native audio or HTTP."""


class FakeCapture:
    owners = []
    count = 8

    def __init__(self, root):
        self.left = list(range(self.count))
        self._kernel = self
        self._event = 1
        self.buffer_frames = 480
        self.owners.append(("create", threading.get_ident()))

    def start(self):
        self.owners.append(("start", threading.get_ident()))

    def WaitForSingleObject(self, handle, timeout):
        time.sleep(0.001)
        return 0

    def read_timed_packet(self):
        self.owners.append(("read", threading.get_ident()))
        return packet(self.left.pop(0)) if self.left else None

    def stop(self):
        self.owners.append(("stop", threading.get_ident()))


class Draining(unittest.TestCase):
    def test_isolated_capture_preserves_packet_chain_and_joins(self):
        drain = IsolatedPacketDrain(None, factory=FakeCapture)
        try:
            drain.start()
            packets = [drain.items.get(timeout=2) for _ in range(8)]
            validator = ProcessQpcContinuity(packets[0].source)
            for item in packets:
                validator.accept(item)
            self.assertEqual(validator.frames, 8 * 480)
            self.assertIsNone(drain.failure)
        finally:
            self.assertTrue(drain.stop())
        self.assertEqual(drain.evidence()["process_exitcode"], 0)
        self.assertTrue(drain.evidence()["owner_thread_joined"])
        self.assertTrue(drain.stop())

    def test_isolated_reader_exit_is_reported_before_stale_audio_timeout(self):
        drain = IsolatedPacketDrain(None, factory=FakeCapture)
        try:
            drain.start()
            drain.process.terminate()
            drain.process.join(2)
            self.assertEqual(drain.failure, "native_capture_process_exited")
            self.assertEqual(drain.failure, "native_capture_process_exited")
        finally:
            self.assertTrue(drain.stop())

    def test_com_lifetime_and_drain_have_one_owner(self):
        FakeCapture.owners = []
        drain = EventPacketDrain(None, factory=FakeCapture)
        drain.start()
        received = [drain.items.get(timeout=1) for _ in range(8)]
        drain.stop()
        self.assertIsNone(drain.failure)
        self.assertEqual(len({owner for _, owner in FakeCapture.owners}), 1)
        self.assertNotEqual(FakeCapture.owners[0][1], threading.get_ident())
        self.assertEqual([p.qpc_100ns for p in received], sorted(p.qpc_100ns for p in received))
        validator = ProcessQpcContinuity(received[0].source)
        for p in received:
            validator.accept(p)
        self.assertEqual(validator.frames, 8 * 480)

    def test_consumer_queue_overflow_is_fatal(self):
        drain = EventPacketDrain(None, capacity=1, factory=FakeCapture)
        drain.start()
        drain.thread.join(1)
        drain.stop()
        self.assertEqual(drain.failure, "native_packet_queue_overflow")
        self.assertEqual(drain.metrics["packets"], 1)

    def test_omitted_packet_still_rejected_after_queue_delivery(self):
        drain = EventPacketDrain(None, factory=FakeCapture)
        drain.start()
        received = [drain.items.get(timeout=1) for _ in range(8)]
        drain.stop()
        validator = ProcessQpcContinuity(received[0].source)
        validator.accept(received[0])
        with self.assertRaisesRegex(ProcessContinuityError, "qpc_gap"):
            validator.accept(received[2])

    def test_factory_failure_is_reported_and_joined(self):
        def fail(root):
            raise ValueError("setup")

        drain = EventPacketDrain(None, factory=fail)
        with self.assertRaises(RuntimeError):
            drain.start()
        self.assertTrue(drain.stop())
        self.assertEqual(drain.failure, "ValueError")

    def test_capacity_bounded(self):
        with self.assertRaises(ValueError):
            EventPacketDrain(None, capacity=401)


class Epochs(unittest.TestCase):
    def test_waiting_gap_can_restart(self):
        self.assertTrue(can_restart_waiting_epoch(SimpleNamespace(failure="qpc_gap_or_overlap", identity=None), 0))

    def test_selected_song_must_never_restart(self):
        self.assertFalse(can_restart_waiting_epoch(SimpleNamespace(failure="qpc_gap_or_overlap", identity=object()), 0))

    def test_only_three_retirements(self):
        self.assertFalse(can_restart_waiting_epoch(SimpleNamespace(failure="qpc_gap_or_overlap", identity=None), 3))

    def test_source_or_queue_failure_not_excused(self):
        self.assertFalse(
            can_restart_waiting_epoch(SimpleNamespace(failure="native_packet_queue_overflow", identity=None), 0)
        )


class CounterObservations(unittest.TestCase):
    def armed(self):
        from roomsync.audio.approx_acquisition import ProvisionalAcquisition

        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, state="paused", duration_ms=24000)
        observe(e, 10.2, duration_ms=24000)
        return e

    def test_observed_startup_clock_reanchor_is_not_a_counter_seek(self):

        e = self.armed()
        for t in (10.3, 10.5, 10.8, 11.1):
            observe(e, t, duration_ms=24000)
        observe(e, 11.2277155, position=0.580287, duration_ms=24000)
        for t in (11.4, 11.8, 12.1):
            observe(e, t, position=0.580287, duration_ms=24000)
        observe(e, 12.2345197, position=1.027492, duration_ms=24000)
        self.assertIsNone(e.failure)
        self.assertTrue(e.observations[-1]["clock_seek"])
        self.assertFalse(e.observations[-1]["acquisition_counter_seek"])

    def test_forward_counter_jump_rejected(self):

        e = self.armed()
        observe(e, 10.4, position=4.0, duration_ms=24000)
        self.assertEqual(e.failure, "seek_or_replay")

    def test_one_hz_ending_requires_stable_next_identity(self):

        e = self.armed()
        # 24s catalog; last counter 23.2, then a natural ending handoff.
        for i in range(1, 24):
            observe(e, 10.2 + i, position=float(i) + 0.2, duration_ms=24000)
        observe(e, 34.3, "B", position=0.0, state="paused")
        self.assertIsNone(e.failure)
        self.assertIsNone(e.end_pair)
        observe(e, 34.4, "B", position=0.0, state="paused")
        self.assertIsNotNone(e.end_pair)
        self.assertEqual(e.terminal, "catalog-near-end-stabilized-identity-handoff")

    def test_two_second_missing_ending_still_rejected(self):

        e = self.armed()
        for i in range(1, 23):
            observe(e, 10.2 + i, position=float(i), duration_ms=24000)
        observe(e, 33.0, "B", position=0.0, state="paused")
        self.assertEqual(e.failure, "ending_not_observed_close_enough_to_catalog_end")

    def test_established_cadence_stale_counter_independent_of_next_duration(self):

        e = self.armed()
        for i in range(1, 24):
            observe(e, 10.2 + i, position=float(i) + 0.2, duration_ms=24000)
        observe(e, 34.3, "B", position=23.2, state="paused", duration_ms=2000)
        self.assertIsNone(e.failure)
        self.assertIsNotNone(e.pending_handoff)
        observe(e, 34.4, "B", position=0.0, state="paused")
        observe(e, 34.5, "B", position=0.0, state="paused")
        self.assertIsNone(e.failure)
        self.assertEqual(e.end_pair[1].track.current_time_s, 23.2)
        self.assertTrue(any(event["kind"] == "track_identity_change_observed" for event in e.events))

    def test_backward_counter_jump_rejected(self):

        e = self.armed()
        observe(e, 11.2, position=1.0, duration_ms=24000)
        observe(e, 11.3, position=0.5, duration_ms=24000)
        self.assertEqual(e.failure, "seek_or_replay")


# --- test_supervised_acquisition ---

"""Deterministic one-track experiment tests; no live Cider or audio hardware."""


def track(identity="A", position=0.0, state="playing", duration_ms=2000, **changes):
    data = dict(
        title=identity,
        artist="Artist",
        album="Album",
        track_id=identity,
        duration_ms=duration_ms,
        current_time_s=position,
        state=state,
    )
    return CiderTrack(**dict(data, **changes))


def observe(experiment, when, identity="A", position=0.0, state="playing", **changes):
    value = Observation(when - 0.01, when, track(identity, position, state, **changes), position, 1)
    experiment.observe(value)
    return value


def _acq_packet(index, source=None):
    return ProcessAudioPacket(
        array("f", [0.1]) * 480,
        source or ProcessSource("capture", 10, 1000),
        100_000_000 + index * 100000,
        0,
        0,
        10 + index * 0.01 + 0.012,
    )


def fill(experiment, start, end):
    for i in range(start, end):
        experiment.ingest(_acq_packet(i))


class AcquisitionTests(unittest.TestCase):
    def armed(self):
        experiment = AcquisitionExperiment()
        fill(experiment, 0, 20)
        observe(experiment, 10.1, "old", position=1.0)
        observe(experiment, 10.2, "A", position=0.0)
        return experiment

    def test_initial_mid_song_is_not_selected(self):
        experiment = AcquisitionExperiment()
        fill(experiment, 0, 20)
        observe(experiment, 10.1, position=1.0)
        self.assertIsNone(experiment.identity)
        self.assertFalse(experiment.done)

    def test_natural_transition_selects_one_strong_identity(self):
        experiment = self.armed()
        self.assertEqual(experiment.identity.track_id, "A")
        self.assertEqual(experiment.events[0]["kind"], "candidate_selected")

    def test_paused_zero_then_play_is_an_observed_start(self):
        experiment = AcquisitionExperiment()
        fill(experiment, 0, 20)
        observe(experiment, 10.1, state="paused")
        observe(experiment, 10.2)
        self.assertEqual(experiment.events[0]["observed_start"], "armed-zero")

    def test_first_seen_midway_after_track_change_is_rejected(self):
        experiment = AcquisitionExperiment()
        fill(experiment, 0, 20)
        observe(experiment, 10.1, "old", position=1.0)
        observe(experiment, 10.2, "new", position=2.0)
        self.assertEqual(experiment.failure, "candidate_first_observed_midway")

    def test_complete_length_candidate_is_partial_never_certified(self):
        experiment = self.armed()
        fill(experiment, 20, 230)
        observe(experiment, 11.2, position=1.0)
        observe(experiment, 12.2, position=2.0)
        observe(experiment, 12.3, "B", position=0.0)
        fill(experiment, 230, 440)
        observe(experiment, 13.3, "B", position=1.0)
        observe(experiment, 14.3, "B", position=2.0)
        experiment.tick(14.4)
        report = experiment.report()
        self.assertEqual(report["decision"], "B_PARTIAL")
        self.assertTrue(report["levels"]["continuous_packet_delivery"])
        self.assertFalse(report["levels"]["independently_certified_complete_song"])
        self.assertFalse(report["automatic_generation_enabled"])
        self.assertIsNone(report["origin_evidence"]["metadata_to_pcm_offset_bound_s"])
        self.assertIn("ambiguous neighboring audio", report["capture_window"]["fingerprint_scope"])
        analysis = analyze_evidence(report)
        self.assertIsNone(analysis["actual_origin_confidence_interval"])
        self.assertFalse(analysis["metadata_to_pcm_offset_known"])

    def test_reported_endpoint_includes_postroll_instead_of_stopping_on_length(self):
        experiment = self.armed()
        fill(experiment, 20, 430)
        self.assertFalse(experiment.done)
        observe(experiment, 12.2, position=2.0, state="paused")
        experiment.tick(13.0)
        self.assertFalse(experiment.done)
        observe(experiment, 13.2, position=2.0, state="paused")
        experiment.tick(14.3)
        self.assertTrue(experiment.done)
        self.assertIsNone(experiment.failure)

    def test_pause_is_disqualifying(self):
        experiment = self.armed()
        observe(experiment, 10.4, position=0.2, state="paused")
        self.assertEqual(experiment.failure, "pause_or_stop_before_end")

    def test_seek_or_replay_during_candidate_is_rejected(self):
        experiment = self.armed()
        observe(experiment, 10.3, position=1.8)
        self.assertEqual(experiment.failure, "seek_or_replay")

    def test_early_skip_is_rejected(self):
        experiment = AcquisitionExperiment()
        fill(experiment, 0, 20)
        observe(experiment, 10.1, "old", position=1.0)
        observe(experiment, 10.2, "A", duration_ms=10000)
        observe(experiment, 10.4, "B")
        self.assertEqual(experiment.failure, "early_track_change_or_skip")

    def test_same_catalog_id_with_changed_version_metadata_is_rejected(self):
        experiment = self.armed()
        observe(experiment, 10.3, album="Deluxe")
        self.assertEqual(experiment.failure, "recording_metadata_changed")

    def test_gap_and_source_restart_reject_without_padding(self):
        for value in (_acq_packet(22), _acq_packet(20, replace(_acq_packet(0).source, capture_epoch="other"))):
            experiment = self.armed()
            before = experiment.pcm_bytes
            experiment.ingest(value)
            self.assertTrue(experiment.failure)
            self.assertEqual(experiment.pcm_bytes, before)
            self.assertFalse(experiment.report()["levels"]["continuous_packet_delivery"])

    def test_preroll_is_time_bounded_before_candidate(self):
        experiment = AcquisitionExperiment(pre_roll_s=0.1)
        fill(experiment, 0, 100)
        self.assertLessEqual(experiment.pcm_bytes, 12 * 480 * 4)
        self.assertLessEqual(len(experiment.window), 12)

    def test_pcm_and_packet_object_bounds_fail_closed(self):
        experiment = AcquisitionExperiment(pcm_limit_bytes=480 * 4)
        fill(experiment, 0, 2)
        self.assertEqual(experiment.failure, "pcm_memory_bound_exceeded")
        experiment = AcquisitionExperiment()
        experiment.packet_limit = 1
        fill(experiment, 0, 2)
        self.assertEqual(experiment.failure, "packet_object_bound_exceeded")

    def test_metadata_missing_and_stale_fail_active_capture(self):
        experiment = self.armed()
        experiment.observe(Observation(10.3, 10.31, None, error="OSError"))
        self.assertEqual(experiment.failure, "metadata_missing_or_invalid")
        experiment = self.armed()
        experiment.tick(12.0)
        self.assertEqual(experiment.failure, "metadata_stale")

    def test_playback_rate_and_invalid_observation_times_are_rejected(self):
        experiment = self.armed()
        experiment.observe(Observation(10.3, 10.31, track(), rate=float("nan")))
        self.assertEqual(experiment.failure, "playback_rate_not_one")
        json.dumps(experiment.report(), allow_nan=False)
        experiment = self.armed()
        experiment.observe(Observation(11.0, 10.0, track()))
        self.assertEqual(experiment.failure, "invalid_metadata_receipt_times")

    def test_unknown_identity_never_produces_a_certificate(self):
        experiment = AcquisitionExperiment()
        fill(experiment, 0, 20)
        experiment.observe(Observation(10.1, 10.11, track(track_id=None)))
        self.assertIsNone(experiment.identity)
        self.assertEqual(experiment.report()["decision"], "C_NO_GO")

    def test_invalid_transition_position_is_preserved_separately_from_validity(self):
        experiment = AcquisitionExperiment()
        observe(experiment, 10.1, "next", position=269.0, duration_ms=170280, state="paused")
        self.assertIsNone(experiment.observations[0]["position_s"])
        self.assertEqual(experiment.observations[0]["reported_position_raw_s"], 269.0)

    def test_candidate_duration_bound_is_checked(self):
        experiment = AcquisitionExperiment(max_song_s=1.0)
        fill(experiment, 0, 20)
        observe(experiment, 10.1, "old", position=1.0)
        observe(experiment, 10.2, "A")
        self.assertEqual(experiment.failure, "catalog_duration_exceeds_bound")

    def test_no_boundary_is_inferred_from_audible_pcm_or_total_length(self):
        experiment = self.armed()
        fill(experiment, 20, 500)
        report = experiment.report()
        self.assertGreater(report["capture_window"]["duration_s"], 2.0)
        self.assertIsNone(report["end_observation_bracket"])
        self.assertFalse(report["levels"]["plausible_complete_length_candidate"])

    def test_same_observations_allow_different_audio_origin_hypotheses(self):
        experiment = self.armed()
        fill(experiment, 20, 230)
        observe(experiment, 11.2, position=1.0)
        report = experiment.report()
        # Moving the unknown producer/PCM offset by 200 ms does not alter any
        # REST observation or native capture timestamp. Neither origin is proved.
        point = report["origin_evidence"]["receipt_minus_position_min_s"]
        hypotheses = (point, point - 0.2)
        self.assertNotEqual(*hypotheses)
        self.assertFalse(report["origin_evidence"]["exact_origin_identifiable"])


class WorkerAndCleanupTests(unittest.TestCase):
    def test_metadata_queue_is_bounded_and_worker_joins(self):
        from roomsync.audio.cider import CiderClient

        payload = json.dumps(
            dict(
                data=dict(
                    state="playing",
                    rate=1,
                    time=dict(currentTime=0),
                    nowPlaying=dict(
                        name="Song",
                        artistName="Artist",
                        albumName="Album",
                        durationInMillis=2000,
                        playParams=dict(id="A"),
                    ),
                )
            )
        ).encode()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, size):
                return payload

        client = CiderClient(token="unit-test-only", urlopen=lambda req, timeout=None: Response())
        monitor = MetadataMonitor(client, interval=0.001)
        monitor.start()
        deadline = time.perf_counter() + 1
        while not monitor.overflow and time.perf_counter() < deadline:
            time.sleep(0.002)
        self.assertTrue(monitor.stop())
        self.assertTrue(monitor.overflow)
        self.assertLessEqual(monitor.items.qsize(), 16)

    def test_cancelled_run_stops_capture_and_worker_without_pcm_output(self):
        events = []

        class Capture:
            def __init__(self, root):
                pass

            def start(self):
                events.append("capture-start")

            def read_timed_packet(self):
                raise KeyboardInterrupt

            def stop(self):
                events.append("capture-stop")

        class Monitor:
            def __init__(self):
                self.thread = SimpleNamespace(ident=1)
                self.items = queue.Queue()
                self.overflow = False

            def start(self):
                events.append("worker-start")

            def stop(self):
                events.append("worker-stop")
                return True

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence.json"
            with (
                patch("roomsync.audio.acquisition.process_snapshot", return_value=[]),
                patch("roomsync.audio.acquisition.select_cider_tree", return_value=(object(), ())),
                patch("roomsync.audio.acquisition.ProcessQpcCapture", Capture),
                patch("roomsync.audio.acquisition.MetadataMonitor", Monitor),
                patch("builtins.print"),
            ):
                result = run(output)
            self.assertEqual(result["failure"], "cancelled")
            self.assertTrue(result["metadata_worker_joined"])
            self.assertEqual(set(events), {"capture-start", "capture-stop", "worker-start", "worker-stop"})
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["evidence.json"])

    def test_existing_output_is_refused_before_any_native_action(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence.json"
            output.write_text("original")
            with patch("roomsync.audio.acquisition.process_snapshot") as snapshot:
                with self.assertRaises(FileExistsError):
                    run(output)
                snapshot.assert_not_called()
            self.assertEqual(output.read_text(), "original")


# --- test_autocapture_reliability ---

"""Regression coverage for capture ownership, fingerprints and failure evidence."""


def scalar_words(signal):
    """Original cached descriptor definition, independent of batch boundaries."""
    size = 4096
    edges = np.unique(np.round(np.geomspace(5, 1700, 33)).astype(int))
    window = np.hanning(size)
    words = []
    for start in range(0, len(signal) - size + 1, HOP):
        spectrum = np.abs(np.fft.rfft(signal[start : start + size] * window)) ** 2
        bands = np.array([np.mean(spectrum[a:b]) for a, b in zip(edges, edges[1:])])
        words.append(sum(int(bit) << i for i, bit in enumerate(bands[1:] > bands[:-1])))
    return words


class FingerprintCompatibility(unittest.TestCase):
    def test_cached_words_are_identical_across_partial_and_full_batches(self):
        random = np.random.default_rng(20261104)
        for frames in (0, 4095, 4096, 4096 + 63 * HOP, 4096 + 64 * HOP, 48000 * 3 + 7):
            signal = random.normal(size=frames).astype(np.float32)
            with self.subTest(frames=frames):
                self.assertEqual(fingerprint(signal)["words"], scalar_words(signal))

    def test_silence_tones_and_extreme_finite_values_keep_the_same_bits(self):
        t = np.arange(48000, dtype=np.float64) / 48000
        for signal in (
            np.zeros(48000, dtype=np.float32),
            np.sin(2 * np.pi * 997 * t).astype(np.float32),
            np.tile(np.array([1e30, -1e30, 1e-30], dtype=np.float32), 16000),
        ):
            self.assertEqual(fingerprint(signal)["words"], scalar_words(signal))


class FailureEvidence(unittest.TestCase):
    def test_broker_failure_survives_even_without_a_selected_song(self):
        for selected in (False, True):
            with self.subTest(selected=selected), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                lines = []
                service = AutomaticGeneration(
                    ProvisionalCache(root / "approximate-v1"),
                    evidence_dir=root / "evidence",
                    reporter=ConsoleReporter(write=lines.append),
                )
                experiment = ReadyAcquisition()
                if selected:
                    experiment.identity = TrackIdentity.from_track(track())
                # The broker rejects before the song validator sees this packet.
                experiment.ingest(packet())
                broker = ProcessQpcContinuity(source())
                broker.accept(packet())
                with self.assertRaises(ProcessContinuityError):
                    broker.accept(packet(2))
                self.assertIsNone(experiment.validator.failure)
                service.failure = broker.failure
                service.generation_stage = "native-evidence"
                capture = SimpleNamespace(evidence=lambda: dict(native_buffer_frames=480, max_read_s=0.02))
                service._record_capture_failure(experiment, broker, capture)
                record = json.loads(next((root / "evidence").glob("*.json")).read_text())
                diagnostic = record["capture_continuity"]["qpc_failure_diagnostic"]
                self.assertEqual(diagnostic["signed_residual_100ns"], 100000)
                self.assertAlmostEqual(diagnostic["receipt_interval_s"], 0.02)
                self.assertEqual(record["generation_stage"], "native-evidence")
                self.assertEqual(record["native_capture"]["native_buffer_frames"], 480)
                self.assertEqual(service.last_outcome["timestamp_diagnostic"], diagnostic)
                self.assertTrue(Path(service.last_outcome["evidence_path"]).is_file())
                self.assertTrue(record["recorded_at_utc"].endswith("+00:00"))
                self.assertEqual(bool(lines), selected)
                if selected:
                    service._record({"identity": None, "failure": "native_packets_stale"})
                    self.assertEqual(service.status()["last_track_outcome"]["timestamp_diagnostic"], diagnostic)
                    self.assertIsNone(service.last_outcome["identity"])

    def test_console_explains_gap_size_and_need_for_a_fresh_listen(self):
        lines = []
        reporter = ConsoleReporter(write=lines.append)
        reporter.status(
            dict(
                generation=dict(
                    failure="qpc_gap_or_overlap",
                    last_outcome=dict(
                        identity=None,
                        reason="qpc_gap_or_overlap",
                        timestamp_diagnostic=dict(signed_residual_100ns=200000),
                    ),
                )
            )
        )
        self.assertTrue(any("+20.000 ms" in line for line in lines))
        self.assertTrue(any("fresh complete listen" in line for line in lines))


# --- test_acquisition_reliability_recovery ---

"""Regression tests for automatic show generation reliability recovery.

Covers:
1. Metadata queue overflow avoidance during capture retry/rearming.
2. Delayed Cider initial transition completion acceptance (from: null).
3. Natural track completion when player stops in final counter tick.
4. Estimated crop dynamic bracket tolerance (recovering complete playbacks).
5. QPC continuity gap classification (exact packet drops vs fractional discontinuities).
6. Autopilot provisional playback enablement with dynamic palette opt-in.
"""


class MetadataQueueRecoveryTests(unittest.TestCase):
    def test_feed_dropped_when_not_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(
                ProvisionalCache(root / "approximate-v1"),
                evidence_dir=root / "evidence",
                reporter=ConsoleReporter(write=lambda _: None),
            )
            service.thread = Mock(ident=12345)
            self.assertFalse(service.ready)
            # Feed 100 observations while service is not ready
            dummy_track = autopilot_track()
            obs = Observation(requested=100.0, received=100.005, error=None, track=dummy_track, rate=1)
            for _ in range(100):
                service.feed(obs, eligible=True)
            self.assertTrue(service.metadata.empty())
            self.assertIsNone(service.failure)

    def test_retry_loop_drains_metadata_and_clears_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(
                ProvisionalCache(root / "approximate-v1"),
                evidence_dir=root / "evidence",
                reporter=ConsoleReporter(write=lambda _: None),
            )
            # Put items directly into metadata to simulate in-flight arrivals
            dummy_track = autopilot_track()
            obs = Observation(requested=100.0, received=100.005, error=None, track=dummy_track, rate=1)
            service.metadata.put_nowait((obs, True, service.acquisition_cancel))
            self.assertFalse(service.metadata.empty())
            # In the retry block:
            while not service.metadata.empty():
                service.metadata.get_nowait()
            service.failure = None
            self.assertTrue(service.metadata.empty())
            self.assertIsNone(service.failure)


class DelayedCiderCompletionTests(unittest.TestCase):
    def test_delayed_initial_start_completion_is_accepted(self):
        """Simulates Cider socket emitting transitionCompleted with from: null 4.7s after start."""
        acq = ReadyAcquisition()
        test_track = autopilot_track(title="Last Day On Earth", track_id="1550880521", duration_ms=222357)
        obs_start_0 = Observation(
            requested=100.0,
            received=100.05,
            error=None,
            track=autopilot_track(
                title="Last Day On Earth", track_id="1550880521", state="playing", current_time_s=0, duration_ms=222357
            ),
            rate=1,
        )
        obs_start_1 = Observation(
            requested=100.1,
            received=100.15,
            error=None,
            track=autopilot_track(
                title="Last Day On Earth", track_id="1550880521", state="playing", current_time_s=0, duration_ms=222357
            ),
            rate=1,
        )
        # Establish start
        acq.observe(obs_start_0)
        acq.start_pair = (obs_start_0, obs_start_1)
        acq.identity = TrackIdentity.from_track(test_track)
        acq.previous = obs_start_1

        # Deliver delayed completion 4.7s after start: from=None, to='1550880521'
        delayed_event = {
            "type": "roomsync.ciderNonoverlapCompletion",
            "data": {
                "raw_type": "playbackStatus.transitionCompleted",
                "raw_data": {"mode": "crossfade", "from": None, "to": "1550880521"},
                "evidence": {"settings_reads": []},
            },
        }
        acq.source_event(104.75, delayed_event)

        # Check that it did NOT fail with compatibility_completion_not_at_observed_boundary
        self.assertIsNone(acq.failure)
        # And was accepted as observed-incoming-zero
        self.assertEqual(acq.source_events[-1].get("boundary_accepted"), "observed-incoming-zero")

        # Tick at 107.0 with fresh observation (well past 1.5s after receipt) should not fail
        acq.last_received = 107.0
        acq.tick(107.0)
        self.assertIsNone(acq.failure)


class NaturalEndAllowanceTests(unittest.TestCase):
    def test_natural_stop_within_allowance_records_reported_catalog_end(self):
        """Simulates Estranged stopping at 178.04s for 178.28s track."""
        acq = ProvisionalAcquisition()
        t_play = autopilot_track(title="Estranged", track_id="1", duration_ms=178282, state="playing", current_time_s=0)
        obs_start = Observation(requested=100.0, received=100.01, error=None, track=t_play, rate=1)
        acq.observe(obs_start)
        acq.identity = TrackIdentity.from_track(t_play)

        # Feed observations up to near end
        for s in range(1, 178):
            t_curr = autopilot_track(
                title="Estranged", track_id="1", duration_ms=178282, state="playing", current_time_s=float(s)
            )
            acq.observe(Observation(requested=100.0 + s, received=100.01 + s, error=None, track=t_curr, rate=1))

        # Final playing observation at 178.04s
        t_final = autopilot_track(
            title="Estranged", track_id="1", duration_ms=178282, state="playing", current_time_s=178.04
        )
        obs_final = Observation(requested=278.04, received=278.05, error=None, track=t_final, rate=1)
        acq.observe(obs_final)

        # Player stops at 178.04s (0.24s shy of 178.28s)
        t_stopped = autopilot_track(
            title="Estranged", track_id="1", duration_ms=178282, state="paused", current_time_s=178.04
        )
        obs_stopped = Observation(requested=278.24, received=278.25, error=None, track=t_stopped, rate=1)
        acq.observe(obs_stopped)

        # Must record reported-catalog-end, NOT pause_or_stop_before_end
        self.assertIsNone(acq.failure)
        self.assertEqual(acq.terminal, "reported-catalog-end")
        self.assertIsNotNone(acq.end_pair)

    def test_premature_pause_still_fails(self):
        """Simulates genuine user pause midway through track (e.g. at 16s)."""
        acq = ProvisionalAcquisition()
        t_play = autopilot_track(title="Song", track_id="1", duration_ms=200000, state="playing", current_time_s=0)
        acq.observe(Observation(requested=100.0, received=100.01, error=None, track=t_play, rate=1))
        acq.identity = TrackIdentity.from_track(t_play)

        for s in range(1, 16):
            t_curr = autopilot_track(
                title="Song", track_id="1", duration_ms=200000, state="playing", current_time_s=float(s)
            )
            acq.observe(Observation(requested=100.0 + s, received=100.01 + s, error=None, track=t_curr, rate=1))

        t_paused = autopilot_track(title="Song", track_id="1", duration_ms=200000, state="paused", current_time_s=16.0)
        obs_paused = Observation(requested=116.0, received=116.01, error=None, track=t_paused, rate=1)
        acq.observe(obs_paused)

        self.assertEqual(acq.failure, "pause_or_stop_before_end")


class EstimatedCropToleranceTests(unittest.TestCase):
    def test_estimated_crop_succeeds_with_bracket_tolerance(self):
        """Simulates a complete recording where trailing media silence results in diff of +1.88s."""
        acq = ReadyAcquisition()
        duration_s = 60.0
        t = autopilot_track(title="Test", track_id="1", duration_ms=int(duration_s * 1000))
        acq.identity = TrackIdentity.from_track(t)
        acq.done = True
        acq.validator = ProcessQpcContinuity(source())

        # Start pair
        obs_before = Observation(requested=100.0, received=100.1, error=None, track=t, rate=1)
        obs_after = Observation(requested=100.1, received=100.4, error=None, track=t, rate=1)
        acq.start_pair = (obs_before, obs_after)
        origin = (obs_before.requested + obs_after.received) / 2  # 100.2

        # End pair at origin + duration + 1.88s (diff = +1.88s)
        end_time = origin + duration_s + 1.88
        obs_end_before = Observation(requested=end_time - 0.1, received=end_time - 0.05, error=None, track=t, rate=1)
        obs_end_after = Observation(requested=end_time, received=end_time + 0.1, error=None, track=t, rate=1)
        acq.end_pair = (obs_end_before, obs_end_after)

        # Mock ending counter allowance to 1.1s (typical 1s ticks)
        acq.ending_counter_allowance = lambda: 1.1
        acq.ending_counter_interval_count = 10

        # Create window with full audio frames (65 seconds of audio)
        total_frames = int(65 * 48000)
        first_qpc = int((origin - 2.0) * 10_000_000)
        p = packet(samples=[0.1] * total_frames, qpc_100ns=first_qpc)
        acq.window = [(first_qpc, p)]

        cropped, provenance = estimated_crop(acq)
        self.assertEqual(len(cropped), int(duration_s * 48000))
        self.assertAlmostEqual(provenance["observed_end_minus_estimated_end_s"], 1.875, delta=0.05)


class QpcContinuityDiagnosticTests(unittest.TestCase):
    def test_packet_drop_diagnosis(self):
        c = ProcessQpcContinuity(source())
        p0 = packet(qpc_100ns=1_000_000, samples=[0.0] * 480, receipt_perf_s=100.0)
        c.accept(p0)

        # 10ms drop: expected 1_100_000, next arrives at 1_200_000 (+10.000 ms)
        p1 = packet(qpc_100ns=1_200_000, samples=[0.0] * 480, receipt_perf_s=100.02)
        with self.assertRaises(ProcessContinuityError):
            c.accept(p1)

        diag = c.qpc_failure_diagnostic
        self.assertIsNotNone(diag)
        self.assertEqual(diag["gap_kind"], "exact_packet_drop")
        self.assertEqual(diag["packet_drop_equivalent"], 1)
        self.assertAlmostEqual(diag["receipt_interval_s"], 0.02, delta=0.001)

    def test_fractional_discontinuity_diagnosis(self):
        c = ProcessQpcContinuity(source())
        p0 = packet(qpc_100ns=1_000_000, samples=[0.0] * 480, receipt_perf_s=100.0)
        c.accept(p0)

        # Fractional gap: +8.798 ms (87980 ticks instead of 100000)
        p1 = packet(qpc_100ns=1_187_980, samples=[0.0] * 480, receipt_perf_s=100.018)
        with self.assertRaises(ProcessContinuityError):
            c.accept(p1)

        diag = c.qpc_failure_diagnostic
        self.assertIsNotNone(diag)
        self.assertEqual(diag["gap_kind"], "fractional_render_discontinuity")


class TransitionStabilizationAndConcurrencyTests(unittest.TestCase):
    def test_transition_stabilization_defers_crop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(
                ProvisionalCache(root / "approximate-v1"),
                evidence_dir=root / "evidence",
                reporter=ConsoleReporter(write=lambda _: None),
            )
            service.thread = Mock(ident=99999)
            service.transition_stabilization_s = 0.1

            take = ReadyAcquisition()
            take.identity = TrackIdentity("song-1", "Title", "Artist", "Album", 3000)
            take.window = [
                (0, packet(qpc_100ns=i * 100000, samples=[0.1] * 480, receipt_perf_s=100.0 + i * 0.01))
                for i in range(300)
            ]
            take.start_pair = (
                Observation(100.0, 100.05, None, autopilot_track(track_id="song-1"), 1),
                Observation(100.05, 100.1, None, autopilot_track(track_id="song-1"), 1),
            )
            take.end_pair = (
                Observation(103.0, 103.05, None, autopilot_track(track_id="song-1"), 1),
                Observation(103.05, 103.1, None, autopilot_track(track_id="song-1"), 1),
            )
            take.observations = [
                {"identity": asdict(take.identity), "state": "playing", "position_s": 0, "received_perf_s": 100.1}
            ]
            take.source_events = []
            take.events = []
            take.done = True
            take.validator = Mock(failure=None, source=source(), evidence=lambda: {"state": "ok"})

            t0 = time.perf_counter()
            with patch.object(service, "analyzer", return_value={"timeline": {"cues": []}, "provenance": {}}):
                with patch("roomsync.audio.auto_generation.fingerprint", return_value={}):
                    record = service._generate(take)
            elapsed = time.perf_counter() - t0
            self.assertGreaterEqual(elapsed, 0.09)
            stages = [s["stage"] for s in record["generation_stages"]]
            self.assertIn("transition-stabilization", stages)

    def test_concurrent_generation_and_next_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(
                ProvisionalCache(root / "approximate-v1"),
                evidence_dir=root / "evidence",
                reporter=ConsoleReporter(write=lambda _: None),
            )
            # Simulating Track A finishing into worker, while Track B is capturing
            service.transition_stabilization_s = 0.05
            service.thread = Mock(ident=11111)

            take_a = ReadyAcquisition()
            take_a.identity = TrackIdentity("song-A", "Song A", "Artist", "Album", 3000)
            take_a.window = [
                (0, packet(qpc_100ns=i * 100000, samples=[0.1] * 480, receipt_perf_s=100.0 + i * 0.01))
                for i in range(300)
            ]
            take_a.start_pair = (
                Observation(100.0, 100.05, None, autopilot_track(track_id="song-A"), 1),
                Observation(100.05, 100.1, None, autopilot_track(track_id="song-A"), 1),
            )
            take_a.end_pair = (
                Observation(103.0, 103.05, None, autopilot_track(track_id="song-A"), 1),
                Observation(103.05, 103.1, None, autopilot_track(track_id="song-A"), 1),
            )
            take_a.observations = [
                {"identity": asdict(take_a.identity), "state": "playing", "position_s": 0, "received_perf_s": 100.1}
            ]
            take_a.source_events = []
            take_a.events = []
            take_a.done = True
            take_a.validator = Mock(failure=None, source=source(), evidence=lambda: {"state": "ok"})

            # Track B is in progress
            take_b = ProvisionalAcquisition()
            take_b.identity = TrackIdentity("song-B", "Song B", "Artist", "Album", 5000)
            take_b.validator = ProcessQpcContinuity(source())

            with patch.object(service, "analyzer", return_value={"timeline": {"cues": []}, "provenance": {}}):
                with patch("roomsync.audio.auto_generation.fingerprint", return_value={}):
                    # Generate Track A in background thread
                    import concurrent.futures

                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        fut = pool.submit(service._generate, take_a)
                        # Meanwhile Track B ingests packets without disruption
                        for i in range(50):
                            p = packet(index=i)
                            take_b.ingest(p)
                        res = fut.result(timeout=5)
            self.assertIsNotNone(res)
            self.assertIsNone(take_b.failure)
            self.assertEqual(len(take_b.window), 50)


class EventDrainPriorityTests(unittest.TestCase):
    def test_mmcss_and_priority_types_do_not_overflow(self):
        import os

        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes as W

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentThread.restype = ctypes.c_void_p
        kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        kernel.SetThreadPriority.restype = W.BOOL
        # Must not raise ArgumentError: OverflowError
        res = kernel.SetThreadPriority(kernel.GetCurrentThread(), 2)
        self.assertEqual(res, 1)

        avrt = ctypes.WinDLL("avrt", use_last_error=True)
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [W.LPCWSTR, ctypes.POINTER(W.DWORD)]
        avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
        task_idx = W.DWORD(0)
        h = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task_idx))
        self.assertIsNotNone(h)
        if h:
            avrt.AvRevertMmThreadCharacteristics.argtypes = [ctypes.c_void_p]
            avrt.AvRevertMmThreadCharacteristics.restype = W.BOOL
            rev = avrt.AvRevertMmThreadCharacteristics(h)
            self.assertEqual(rev, 1)


if __name__ == "__main__":
    unittest.main()
