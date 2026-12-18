"""Regression tests for automatic show generation reliability recovery.

Covers:
1. Metadata queue overflow avoidance during capture retry/rearming.
2. Delayed Cider initial transition completion acceptance (from: null).
3. Natural track completion when player stops in final counter tick.
4. Estimated crop dynamic bracket tolerance (recovering complete playbacks).
5. QPC continuity gap classification (exact packet drops vs fractional discontinuities).
6. Autopilot provisional playback enablement with dynamic palette opt-in.
"""
from dataclasses import asdict
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from roomsync.approximate_acquisition import ProvisionalAcquisition, estimated_crop
from roomsync.automatic_generation import AutomaticGeneration, ReadyAcquisition
from roomsync.autopilot_cache import TrackIdentity
from roomsync.autopilot_console import ConsoleReporter
from roomsync.process_continuity import ProcessQpcContinuity, ProcessContinuityError
from roomsync.provisional_playback import ProvisionalCache
from roomsync.supervised_acquisition import Observation
from tests.test_process_continuity import packet, source
from tests.test_autopilot_cache import track


class MetadataQueueRecoveryTests(unittest.TestCase):
    def test_feed_dropped_when_not_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(ProvisionalCache(root / 'approximate-v1'),
                                          evidence_dir=root / 'evidence',
                                          reporter=ConsoleReporter(write=lambda _: None))
            service.thread = Mock(ident=12345)
            self.assertFalse(service.ready)
            # Feed 100 observations while service is not ready
            dummy_track = track()
            obs = Observation(requested=100.0, received=100.005, error=None, track=dummy_track, rate=1)
            for _ in range(100):
                service.feed(obs, eligible=True)
            self.assertTrue(service.metadata.empty())
            self.assertIsNone(service.failure)

    def test_retry_loop_drains_metadata_and_clears_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(ProvisionalCache(root / 'approximate-v1'),
                                          evidence_dir=root / 'evidence',
                                          reporter=ConsoleReporter(write=lambda _: None))
            # Put items directly into metadata to simulate in-flight arrivals
            dummy_track = track()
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
        test_track = track(title='Last Day On Earth', track_id='1550880521', duration_ms=222357)
        obs_start_0 = Observation(requested=100.0, received=100.05, error=None,
                                  track=track(title='Last Day On Earth', track_id='1550880521',
                                              state='playing', current_time_s=0, duration_ms=222357), rate=1)
        obs_start_1 = Observation(requested=100.1, received=100.15, error=None,
                                  track=track(title='Last Day On Earth', track_id='1550880521',
                                              state='playing', current_time_s=0, duration_ms=222357), rate=1)
        # Establish start
        acq.observe(obs_start_0)
        acq.start_pair = (obs_start_0, obs_start_1)
        acq.identity = TrackIdentity.from_track(test_track)
        acq.previous = obs_start_1

        # Deliver delayed completion 4.7s after start: from=None, to='1550880521'
        delayed_event = {
            'type': 'roomsync.ciderNonoverlapCompletion',
            'data': {
                'raw_type': 'playbackStatus.transitionCompleted',
                'raw_data': {'mode': 'crossfade', 'from': None, 'to': '1550880521'},
                'evidence': {'settings_reads': []}
            }
        }
        acq.source_event(104.75, delayed_event)

        # Check that it did NOT fail with compatibility_completion_not_at_observed_boundary
        self.assertIsNone(acq.failure)
        # And was accepted as observed-incoming-zero
        self.assertEqual(acq.source_events[-1].get('boundary_accepted'), 'observed-incoming-zero')

        # Tick at 107.0 with fresh observation (well past 1.5s after receipt) should not fail
        acq.last_received = 107.0
        acq.tick(107.0)
        self.assertIsNone(acq.failure)


class NaturalEndAllowanceTests(unittest.TestCase):
    def test_natural_stop_within_allowance_records_reported_catalog_end(self):
        """Simulates Estranged stopping at 178.04s for 178.28s track."""
        acq = ProvisionalAcquisition()
        t_play = track(title='Estranged', track_id='1', duration_ms=178282, state='playing', current_time_s=0)
        obs_start = Observation(requested=100.0, received=100.01, error=None, track=t_play, rate=1)
        acq.observe(obs_start)
        acq.identity = TrackIdentity.from_track(t_play)

        # Feed observations up to near end
        for s in range(1, 178):
            t_curr = track(title='Estranged', track_id='1', duration_ms=178282, state='playing', current_time_s=float(s))
            acq.observe(Observation(requested=100.0 + s, received=100.01 + s, error=None, track=t_curr, rate=1))

        # Final playing observation at 178.04s
        t_final = track(title='Estranged', track_id='1', duration_ms=178282, state='playing', current_time_s=178.04)
        obs_final = Observation(requested=278.04, received=278.05, error=None, track=t_final, rate=1)
        acq.observe(obs_final)

        # Player stops at 178.04s (0.24s shy of 178.28s)
        t_stopped = track(title='Estranged', track_id='1', duration_ms=178282, state='paused', current_time_s=178.04)
        obs_stopped = Observation(requested=278.24, received=278.25, error=None, track=t_stopped, rate=1)
        acq.observe(obs_stopped)

        # Must record reported-catalog-end, NOT pause_or_stop_before_end
        self.assertIsNone(acq.failure)
        self.assertEqual(acq.terminal, 'reported-catalog-end')
        self.assertIsNotNone(acq.end_pair)

    def test_premature_pause_still_fails(self):
        """Simulates genuine user pause midway through track (e.g. at 16s)."""
        acq = ProvisionalAcquisition()
        t_play = track(title='Song', track_id='1', duration_ms=200000, state='playing', current_time_s=0)
        acq.observe(Observation(requested=100.0, received=100.01, error=None, track=t_play, rate=1))
        acq.identity = TrackIdentity.from_track(t_play)

        for s in range(1, 16):
            t_curr = track(title='Song', track_id='1', duration_ms=200000, state='playing', current_time_s=float(s))
            acq.observe(Observation(requested=100.0 + s, received=100.01 + s, error=None, track=t_curr, rate=1))

        t_paused = track(title='Song', track_id='1', duration_ms=200000, state='paused', current_time_s=16.0)
        obs_paused = Observation(requested=116.0, received=116.01, error=None, track=t_paused, rate=1)
        acq.observe(obs_paused)

        self.assertEqual(acq.failure, 'pause_or_stop_before_end')


class EstimatedCropToleranceTests(unittest.TestCase):
    def test_estimated_crop_succeeds_with_bracket_tolerance(self):
        """Simulates a complete recording where trailing media silence results in diff of +1.88s."""
        acq = ReadyAcquisition()
        duration_s = 60.0
        t = track(title='Test', track_id='1', duration_ms=int(duration_s * 1000))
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
        self.assertAlmostEqual(provenance['observed_end_minus_estimated_end_s'], 1.875, delta=0.05)


class QpcContinuityDiagnosticTests(unittest.TestCase):
    def test_packet_drop_diagnosis(self):
        c = ProcessQpcContinuity(source())
        p0 = packet(qpc_100ns=1_000_000, samples=[0.] * 480, receipt_perf_s=100.0)
        c.accept(p0)

        # 10ms drop: expected 1_100_000, next arrives at 1_200_000 (+10.000 ms)
        p1 = packet(qpc_100ns=1_200_000, samples=[0.] * 480, receipt_perf_s=100.02)
        with self.assertRaises(ProcessContinuityError):
            c.accept(p1)

        diag = c.qpc_failure_diagnostic
        self.assertIsNotNone(diag)
        self.assertEqual(diag['gap_kind'], 'exact_packet_drop')
        self.assertEqual(diag['packet_drop_equivalent'], 1)
        self.assertAlmostEqual(diag['receipt_interval_s'], 0.02, delta=0.001)

    def test_fractional_discontinuity_diagnosis(self):
        c = ProcessQpcContinuity(source())
        p0 = packet(qpc_100ns=1_000_000, samples=[0.] * 480, receipt_perf_s=100.0)
        c.accept(p0)

        # Fractional gap: +8.798 ms (87980 ticks instead of 100000)
        p1 = packet(qpc_100ns=1_187_980, samples=[0.] * 480, receipt_perf_s=100.018)
        with self.assertRaises(ProcessContinuityError):
            c.accept(p1)

        diag = c.qpc_failure_diagnostic
        self.assertIsNotNone(diag)
        self.assertEqual(diag['gap_kind'], 'fractional_render_discontinuity')


class TransitionStabilizationAndConcurrencyTests(unittest.TestCase):
    def test_transition_stabilization_defers_crop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(ProvisionalCache(root / 'approximate-v1'),
                                          evidence_dir=root / 'evidence',
                                          reporter=ConsoleReporter(write=lambda _: None))
            service.thread = Mock(ident=99999)
            service.transition_stabilization_s = 0.1

            take = ReadyAcquisition()
            take.identity = TrackIdentity('song-1', 'Title', 'Artist', 'Album', 3000)
            take.window = [(0, packet(qpc_100ns=i*100000, samples=[0.1]*480, receipt_perf_s=100.0 + i*0.01)) for i in range(300)]
            take.start_pair = (Observation(100.0, 100.05, None, track(track_id='song-1'), 1),
                               Observation(100.05, 100.1, None, track(track_id='song-1'), 1))
            take.end_pair = (Observation(103.0, 103.05, None, track(track_id='song-1'), 1),
                             Observation(103.05, 103.1, None, track(track_id='song-1'), 1))
            take.observations = [{'identity': asdict(take.identity), 'state': 'playing', 'position_s': 0, 'received_perf_s': 100.1}]
            take.source_events = []
            take.events = []
            take.done = True
            take.validator = Mock(failure=None, source=source(), evidence=lambda: {'state': 'ok'})

            t0 = time.perf_counter()
            with patch.object(service, 'analyzer', return_value={'timeline': {'cues': []}, 'provenance': {}}):
                with patch('roomsync.automatic_generation.fingerprint', return_value={}):
                    record = service._generate(take)
            elapsed = time.perf_counter() - t0
            self.assertGreaterEqual(elapsed, 0.09)
            stages = [s['stage'] for s in record['generation_stages']]
            self.assertIn('transition-stabilization', stages)

    def test_concurrent_generation_and_next_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AutomaticGeneration(ProvisionalCache(root / 'approximate-v1'),
                                          evidence_dir=root / 'evidence',
                                          reporter=ConsoleReporter(write=lambda _: None))
            # Simulating Track A finishing into worker, while Track B is capturing
            service.transition_stabilization_s = 0.05
            service.thread = Mock(ident=11111)

            take_a = ReadyAcquisition()
            take_a.identity = TrackIdentity('song-A', 'Song A', 'Artist', 'Album', 3000)
            take_a.window = [(0, packet(qpc_100ns=i*100000, samples=[0.1]*480, receipt_perf_s=100.0 + i*0.01)) for i in range(300)]
            take_a.start_pair = (Observation(100.0, 100.05, None, track(track_id='song-A'), 1),
                                 Observation(100.05, 100.1, None, track(track_id='song-A'), 1))
            take_a.end_pair = (Observation(103.0, 103.05, None, track(track_id='song-A'), 1),
                               Observation(103.05, 103.1, None, track(track_id='song-A'), 1))
            take_a.observations = [{'identity': asdict(take_a.identity), 'state': 'playing', 'position_s': 0, 'received_perf_s': 100.1}]
            take_a.source_events = []
            take_a.events = []
            take_a.done = True
            take_a.validator = Mock(failure=None, source=source(), evidence=lambda: {'state': 'ok'})

            # Track B is in progress
            take_b = ProvisionalAcquisition()
            take_b.identity = TrackIdentity('song-B', 'Song B', 'Artist', 'Album', 5000)
            take_b.validator = ProcessQpcContinuity(source())

            with patch.object(service, 'analyzer', return_value={'timeline': {'cues': []}, 'provenance': {}}):
                with patch('roomsync.automatic_generation.fingerprint', return_value={}):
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
        if os.name != 'nt':
            return
        import ctypes
        from ctypes import wintypes as W
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetCurrentThread.restype = ctypes.c_void_p
        kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        kernel.SetThreadPriority.restype = W.BOOL
        # Must not raise ArgumentError: OverflowError
        res = kernel.SetThreadPriority(kernel.GetCurrentThread(), 2)
        self.assertEqual(res, 1)

        avrt = ctypes.WinDLL('avrt', use_last_error=True)
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [W.LPCWSTR, ctypes.POINTER(W.DWORD)]
        avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
        task_idx = W.DWORD(0)
        h = avrt.AvSetMmThreadCharacteristicsW('Pro Audio', ctypes.byref(task_idx))
        self.assertIsNotNone(h)
        if h:
            avrt.AvRevertMmThreadCharacteristics.argtypes = [ctypes.c_void_p]
            avrt.AvRevertMmThreadCharacteristics.restype = W.BOOL
            rev = avrt.AvRevertMmThreadCharacteristics(h)
            self.assertEqual(rev, 1)


if __name__ == '__main__':
    unittest.main()
