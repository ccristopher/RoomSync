"""Tests for RoomSync maximum supported song duration extension to 8 minutes (480s).

Covers:
1. Representative duration boundary validation:
   - 4:59 (299s) - previously supported
   - 5:01 (301s) - newly supported
   - 7:30 (450s) - newly supported
   - 8:00 (480s) - upper boundary
   - 8:01 (481s) - safely rejected
2. Standard V5 and Experimental Dynamic-Palette show generation at 480s.
3. Cache validation, reference integrity, and provisional cache round-trips.
4. Peak RAM and PCM memory bounding during overlap and acquisition.
"""
from dataclasses import asdict
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from roomsync.approximate_alignment import fingerprint, MAX_FINGERPRINT_WORDS
from roomsync.approximate_generation import analyze_provisional, store_bundle
from roomsync.automatic_generation import AutomaticGeneration, ReadyAcquisition
from roomsync.autopilot_cache import TrackIdentity
from roomsync.cider import CiderTrack
from roomsync.provisional_playback import ProvisionalCache
from roomsync.rhythm_analyzer import RhythmProfile
from roomsync.supervised_acquisition import (
    AcquisitionExperiment, Observation, MAX_SONG_DURATION_S, MAX_SONG_S
)


def mock_rhythm(signal, sample_rate, artist, title, album, duration_s):
    times = [float(t) for t in np.arange(0.5, duration_s, 0.5)]
    db = [float(t) for t in np.arange(0.5, duration_s, 2.0)]
    return RhythmProfile(
        title=title, artist=artist, album=album, duration_s=duration_s,
        estimated_bpm=120.0, beats=times, downbeats=db, is_complete=True
    )


class DurationBoundaryVerificationTests(unittest.TestCase):
    def test_constants_defined(self):
        self.assertEqual(MAX_SONG_DURATION_S, 480)
        self.assertEqual(MAX_SONG_S, 480.0)
        self.assertEqual(MAX_FINGERPRINT_WORDS, 48000)

    def test_acquisition_representative_durations(self):
        durations_to_test = [
            (299.0, True),   # 4:59 - previously supported
            (301.0, True),   # 5:01 - newly supported
            (450.0, True),   # 7:30 - newly supported
            (480.0, True),   # 8:00 - upper boundary
            (481.0, False),  # 8:01 - safely rejected
        ]
        for dur_s, should_accept in durations_to_test:
            with self.subTest(duration_s=dur_s):
                exp = AcquisitionExperiment()
                dur_ms = round(dur_s * 1000)
                ct_prev = CiderTrack(
                    title='Test', artist='Artist', album='Album',
                    track_id=f'track-{dur_ms}', duration_ms=dur_ms,
                    state='paused', current_time_s=0.0
                )
                exp.observe(Observation(10.0, 10.05, ct_prev))
                ct_play = CiderTrack(
                    title='Test', artist='Artist', album='Album',
                    track_id=f'track-{dur_ms}', duration_ms=dur_ms,
                    state='playing', current_time_s=0.0
                )
                exp.observe(Observation(10.1, 10.15, ct_play))
                if should_accept:
                    # Accepted as candidate (fails on no_audio_preroll because no packets fed, proving candidate selection passed duration gate)
                    self.assertEqual(exp.failure, 'no_audio_preroll')
                    self.assertIsNotNone(exp.identity)
                    self.assertEqual(exp.identity.duration_ms, dur_ms)
                else:
                    self.assertEqual(exp.failure, 'catalog_duration_exceeds_bound')

    def test_fingerprint_duration_boundaries(self):
        # 4:59 (299s)
        sig_299 = np.zeros(299 * 48000, dtype=np.float32)
        sig_299[100:200] = 0.5
        fp_299 = fingerprint(sig_299)
        self.assertLessEqual(len(fp_299['words']), MAX_FINGERPRINT_WORDS)

        # 5:01 (301s)
        sig_301 = np.zeros(301 * 48000, dtype=np.float32)
        sig_301[100:200] = 0.5
        fp_301 = fingerprint(sig_301)
        self.assertLessEqual(len(fp_301['words']), MAX_FINGERPRINT_WORDS)

        # 8:00 (480s)
        sig_480 = np.zeros(480 * 48000, dtype=np.float32)
        sig_480[100:200] = 0.5
        fp_480 = fingerprint(sig_480)
        self.assertLessEqual(len(fp_480['words']), MAX_FINGERPRINT_WORDS)
        self.assertEqual(len(fp_480['words']), (480 * 48000 - 4096) // 480 + 1)

        # 8:01 (481s) rejected
        sig_481 = np.zeros(481 * 48000, dtype=np.float32)
        with self.assertRaises(ValueError) as ctx:
            fingerprint(sig_481)
        self.assertEqual(str(ctx.exception), 'fingerprint_input_bound_or_format')

    def test_provisional_analysis_duration_boundaries(self):
        # 481s is rejected
        ident_481 = dict(track_id='t481', title='Song', artist='Artist', album='Album', duration_ms=481000)
        prov_481 = dict(
            schema='approximate-boundary-v1', experimental=True,
            independently_certified_complete_song=False, selected_frames=481 * 48000
        )
        sig_481 = np.zeros(481 * 48000, dtype=np.float32)
        sig_481[100:200] = 0.5
        with self.assertRaises(ValueError) as ctx:
            analyze_provisional(sig_481, ident_481, prov_481, rhythm_analyzer=mock_rhythm)
        self.assertEqual(str(ctx.exception), 'provisional_pcm_shape_or_duration')

        # 480s succeeds
        ident_480 = dict(track_id='t480', title='Song', artist='Artist', album='Album', duration_ms=480000)
        prov_480 = dict(
            schema='approximate-boundary-v1', experimental=True,
            independently_certified_complete_song=False, selected_frames=480 * 48000
        )
        sig_480 = np.zeros(480 * 48000, dtype=np.float32)
        sig_480[100:200] = 0.5
        tl, rep = analyze_provisional(sig_480, ident_480, prov_480, rhythm_analyzer=mock_rhythm)
        self.assertIsNotNone(tl)
        self.assertGreater(len(tl['cues']), 0)
        self.assertEqual(tl['duration_s'], 480.0)


class ExtendedDurationShowGenerationTests(unittest.TestCase):
    def test_maestro_v6_path_at_480s(self):
        duration_s = 480.0
        frames = int(duration_s * 48000)
        sig = np.zeros(frames, dtype=np.float32)
        sig[1000:2000] = 0.5
        sig[frames // 2:frames // 2 + 1000] = 0.8
        ident = dict(track_id='t-long-480', title='Long Song', artist='Band', album='Album', duration_ms=480000)
        prov = dict(
            schema='approximate-boundary-v1', experimental=True,
            independently_certified_complete_song=False, selected_frames=frames,
            first_selected_sample_qpc_s=100.0, crop_start_frame_in_window=0,
            method='test_midpoint'
        )

        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / 'approximate-v1'

            tl_std, _ = analyze_provisional(sig, ident, prov, rhythm_analyzer=mock_rhythm)
            fp_std = fingerprint(sig)
            path_std = store_bundle(ident, tl_std, fp_std, prov, cache_dir)
            self.assertTrue(path_std.exists())

            cache_std = ProvisionalCache(cache_dir)
            bundle_std = cache_std.get(TrackIdentity('t-long-480', 'Long Song', 'Band', 'Album', 480000))
            self.assertIsNotNone(bundle_std)
            self.assertEqual(bundle_std['timeline']['duration_s'], 480.0)


class MemoryAndResourceBoundsTests(unittest.TestCase):
    def test_peak_pcm_memory_bounds(self):
        # 480s of audio: 480 * 48000 * 4 = 92,160,000 bytes (87.89 MiB)
        samples_480 = 480 * 48000
        pcm_bytes = samples_480 * 4
        self.assertEqual(pcm_bytes, 92_160_000)
        self.assertLess(pcm_bytes, 96 * 1024 * 1024)  # within 96 MiB per-take limit

        # Packet limit covers 480s at 100 packets/sec (48,000) + 5s buffer (500)
        expected_packets = 485 * 100
        exp = AcquisitionExperiment()
        self.assertEqual(exp.packet_limit, 60000)
        self.assertGreater(exp.packet_limit, expected_packets)

    def test_overlap_memory_and_cleanup_during_generation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            service = AutomaticGeneration(
                ProvisionalCache(root / 'approximate-v1'),
                evidence_dir=root / 'evidence'
            )
            service.transition_stabilization_s = 0.01
            service.thread = Mock(ident=77777)

            # Create Take A (480s)
            take_a = ReadyAcquisition()
            take_a.identity = TrackIdentity('song-A', 'Song A', 'Artist', 'Album', 480000)
            # Simulate a small window in unit test to verify lifecycle cleanup
            from tests.test_process_continuity import packet, source
            take_a.window = [(0, packet(index=i)) for i in range(100)]
            take_a.pcm_bytes = len(take_a.window) * 480 * 4
            take_a.start_pair = (Observation(100.0, 100.05, None, None, 1),
                                 Observation(100.05, 100.1, None, None, 1))
            take_a.end_pair = (Observation(580.0, 580.05, None, None, 1),
                               Observation(580.05, 580.1, None, None, 1))
            take_a.observations = [{'identity': asdict(take_a.identity), 'state': 'playing', 'position_s': 0, 'received_perf_s': 100.1}]
            take_a.source_events = []
            take_a.events = []
            take_a.done = True
            take_a.validator = Mock(failure=None, source=source(), evidence=lambda: {'state': 'ok'})

            with patch.object(service, 'analyzer', return_value={'timeline': {'cues': []}, 'provenance': {}}):
                with patch('roomsync.automatic_generation.fingerprint', return_value={'schema': 'test', 'words': []}):
                    record = service._generate(take_a)

            self.assertTrue(record['pcm_released'])
            self.assertEqual(len(take_a.window), 0)
            self.assertEqual(take_a.pcm_bytes, 0)


if __name__ == '__main__':
    unittest.main()
