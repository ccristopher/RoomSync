"""Deterministic approximate-mode checks; no Cider, audio or BLE devices."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from roomsync.approximate_acquisition import ProvisionalAcquisition, estimated_crop, acquire
from roomsync.approximate_alignment import fingerprint, compare
from roomsync.approximate_generation import analyze_provisional, store_bundle, load_bundle, supervised_analysis
from roomsync.autopilot_cache import compatible_timeline
from roomsync.rhythm_analyzer import RhythmProfile
from tests.test_supervised_acquisition import fill, observe, packet


class InstalledGenerationTests(unittest.TestCase):
    def test_missing_model_or_dependencies_are_reported_before_worker_launch(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch('roomsync.approximate_generation.INSTALLED', True),
            patch('roomsync.approximate_generation.Path.home', return_value=Path(directory)),
            patch('roomsync.approximate_generation.find_spec') as dependency,
            patch('roomsync.approximate_generation.subprocess.Popen') as launch,
        ):
            for found, reason in ((None, 'beat_this_dependencies_missing'), (object(), 'beat_this_model_missing')):
                dependency.return_value = found
                with self.assertRaisesRegex(RuntimeError, reason):
                    supervised_analysis(None, {}, {})
            launch.assert_not_called()


def candidate():
    e = ProvisionalAcquisition()
    fill(e, 0, 20)
    observe(e, 10.1, state='paused')
    observe(e, 10.2)
    fill(e, 20, 230)
    observe(e, 11.2, position=1.)
    observe(e, 12.2, position=2.)
    observe(e, 12.3, 'B', position=0.)
    fill(e, 230, 440)
    observe(e, 13.3, 'B', position=1.)
    observe(e, 14.3, 'B', position=2.)
    e.tick(14.4)
    return e


def signal(seconds=24, seed=7):
    rng = np.random.default_rng(seed)
    x = rng.normal(0, .04, int(seconds*48000)).astype(np.float32)
    t = np.arange(len(x))/48000
    x += (.1*np.sin(2*np.pi*(160*t+20*t*t))*(.5+.4*np.sin(1.7*t))).astype(np.float32)
    return x


class Acquisition(unittest.TestCase):
    def test_opt_in_required_before_any_system_access(self):
        with self.assertRaisesRegex(ValueError, 'opt_in'):
            acquire()

    def test_bounded_duration(self):
        with self.assertRaises(ValueError):
            acquire(opt_in=True, deadline_s=2000)

    def test_estimate_is_declared_and_uncertified(self):
        e = candidate()
        samples, p = estimated_crop(e)
        self.assertEqual(len(samples), 96000)
        self.assertAlmostEqual(p['origin_perf_s'], 10.145)
        self.assertFalse(p['independently_certified_complete_song'])
        self.assertIsNone(p['absolute_boundary_error_bound_s'])
        self.assertGreater(p['context_after_s'], 2)

    def test_rejects_gap(self):
        e = candidate(); e.done = False
        e.ingest(packet(441))
        with self.assertRaises(ValueError): estimated_crop(e)

    def test_rejects_source_epoch(self):
        e = candidate(); e.done = False
        e.ingest(replace(packet(440), source=replace(packet(440).source, capture_epoch='new')))
        self.assertEqual(e.failure, 'source_or_capture_epoch_changed')

    def test_requires_observed_zero(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        observe(e, 10.1, 'previous', position=1.)
        observe(e, 10.2)
        self.assertIn('paused_zero', e.failure)

    def test_pause_rejected(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        observe(e, 10.1, state='paused'); observe(e, 10.2)
        observe(e, 10.3, position=.1, state='paused')
        self.assertEqual(e.failure, 'pause_or_stop_before_end')

    def test_overlap_rejected(self):
        e = candidate(); e.end_pair = None; e.done = False
        e.source_event(14.4, dict(type='playbackStatus.transitionStarted', data=dict(mode='crossfade')))
        self.assertEqual(e.failure, 'ambiguous_or_overlapping_transition')

    def test_capture_setting_change_rejected(self):
        e = candidate(); e.end_pair = None; e.done = False
        e.source_event(14.4, dict(type='audioStatus.captureChanged', data=dict(mode='off')))
        self.assertEqual(e.failure, 'capture_mode_or_gain_changed')

    def test_capture_change_in_tail_is_rejected(self):
        e = candidate()
        e.source_event(14.4, dict(type='audioStatus.captureChanged', data=dict(mode='off')))
        self.assertEqual(e.failure, 'capture_mode_or_gain_changed')

    def test_inbound_overlap_seen_before_selection_is_rejected(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        e.source_event(10.05, dict(type='playbackStatus.transitionStarted',
            data=dict(mode='crossfade', **{'from':'old','to':'A'})))
        observe(e, 10.1, state='paused'); observe(e, 10.2)
        self.assertEqual(e.failure, 'candidate_participated_in_overlapping_transition')

    def test_malformed_gapless_is_rejected(self):
        e = candidate(); e.end_pair = None; e.done = False
        e.source_event(14.4, dict(type='playbackStatus.transitionStarted', data=dict(mode='gapless')))
        self.assertEqual(e.failure, 'ambiguous_or_overlapping_transition')

    def test_near_end_skip_still_requires_last_half_second(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        observe(e, 10.1, state='paused', duration_ms=5000)
        observe(e, 10.2, duration_ms=5000)
        observe(e, 14.2, position=4., duration_ms=5000)
        observe(e, 14.3, 'B')
        self.assertEqual(e.failure, 'ending_not_observed_close_enough_to_catalog_end')

    def test_no_samples_fabricated(self):
        e = candidate()
        e.window.clear()
        with self.assertRaises(ValueError): estimated_crop(e)

    def test_repeat_waits_for_exact_recording(self):
        from roomsync.autopilot_cache import TrackIdentity
        e = ProvisionalAcquisition(expected_identity=TrackIdentity('A','A','Artist','Album',2000))
        fill(e, 0, 20)
        observe(e, 10.05, 'unrelated', position=0.)
        self.assertIsNone(e.identity)
        observe(e, 10.1, 'A', state='paused'); observe(e, 10.2, 'A')
        self.assertEqual(e.identity.track_id, 'A')

    def test_repeat_rejects_version_by_identity(self):
        from roomsync.autopilot_cache import TrackIdentity
        e = ProvisionalAcquisition(expected_identity=TrackIdentity('A','A','Artist','Album',2000))
        fill(e, 0, 20)
        observe(e, 10.1, 'A', state='paused', album='Different version')
        observe(e, 10.2, 'A', album='Different version')
        self.assertIsNone(e.identity)

    def test_stale_outgoing_counter_waits_for_coherent_next_track(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        observe(e, 10.1, state='paused', duration_ms=5000)
        observe(e, 10.2, duration_ms=5000)
        observe(e, 15.2, position=5.03, duration_ms=5000)
        observe(e, 15.3, 'B', position=5.03, state='paused', duration_ms=2000)
        self.assertIsNone(e.end_pair)
        self.assertIsNotNone(e.pending_handoff)
        observe(e, 15.4, 'B', state='paused')
        self.assertIsNone(e.end_pair)
        observe(e, 15.5, 'B', state='paused')
        self.assertIsNone(e.failure)
        self.assertEqual(e.end_pair[1].track.current_time_s, 5.03)
        self.assertEqual(e.events[-1]['reason'], 'catalog-ended-stabilized-identity-handoff')

    def test_handoff_does_not_excuse_missing_target_end(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        observe(e, 10.1, state='paused', duration_ms=5000); observe(e, 10.2, duration_ms=5000)
        observe(e, 14.9, position=4.7, duration_ms=5000)
        observe(e, 15., 'B', position=4.7, state='paused')
        self.assertEqual(e.failure, 'metadata_missing_or_invalid')

    def test_handoff_that_does_not_stabilize_is_rejected(self):
        e = ProvisionalAcquisition(); fill(e, 0, 20)
        observe(e, 10.1, state='paused', duration_ms=5000); observe(e, 10.2, duration_ms=5000)
        observe(e, 15.2, position=5.03, duration_ms=5000)
        observe(e, 15.3, 'B', position=5.03, state='paused')
        e.tick(16.9)
        self.assertEqual(e.failure, 'next_track_metadata_did_not_stabilize')


class Fingerprints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.x = signal()
        cls.reference = fingerprint(cls.x)

    def test_known_relative_shift(self):
        query = fingerprint(self.x[6240:])  # known 130ms, authored synthetic only
        result = compare(self.reference, query, anchors=[5, 12], window_s=4)
        self.assertEqual(result['accepted_windows'], 2)
        for row in result['windows']:
            self.assertAlmostEqual(row['reference_minus_query_s'], .13)

    def test_gain_insensitive(self):
        result = compare(self.reference, fingerprint(self.x*.3), anchors=[5], window_s=4)
        self.assertTrue(result['windows'][0]['accepted'])
        self.assertEqual(result['windows'][0]['reference_minus_query_s'], 0)

    def test_unrelated_rejected(self):
        result = compare(self.reference, fingerprint(signal(seed=123)), anchors=[5], window_s=4)
        self.assertFalse(result['windows'][0]['accepted'])

    def test_silence_ambiguous(self):
        signs = fingerprint(np.zeros(48000*12, dtype=np.float32))
        self.assertEqual(compare(signs, signs, anchors=[4], window_s=3)['accepted_windows'], 0)

    def test_no_spectral_magnitudes_or_samples(self):
        self.assertEqual(set(self.reference), {'schema','hop_s','window_s','bits','words','scope'})
        self.assertTrue(all(type(x) is int and 0 <= x < 2**31 for x in self.reference['words']))


class AnalysisAndCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.identity = dict(track_id='synthetic', title='Authored fixture', artist='RoomSync test',
                            album='Synthetic', duration_ms=24000)
        _, cls.provenance = estimated_crop(candidate())
        cls.provenance['selected_frames'] = 24*48000
        def rhythm(x, sr, **kwargs):
            return RhythmProfile(artist=kwargs['artist'], title=kwargs['title'], album=kwargs['album'],
                duration_s=kwargs['duration_s'], beats=np.arange(.5, 24, .5).tolist(),
                downbeats=np.arange(.5, 24, 2).tolist(), capture_duration_s=24)
        cls.timeline, cls.metrics = analyze_provisional(signal(), cls.identity, cls.provenance, rhythm_analyzer=rhythm)

    def test_strict_rejection_preserved(self):
        self.assertTrue(self.metrics['strict_dsp_rejected'])
        self.assertTrue(self.metrics['strict_rich_rejected'])
        self.assertTrue(self.metrics['strict_rhythm_rejected'])
        self.assertFalse(self.timeline['metadata']['input_integrity']['full_song_suitable'])

    def test_existing_director_v5_and_no_verified_cache_eligibility(self):
        self.assertEqual(self.metrics['executed_director_path'], 'v6')
        self.assertFalse(compatible_timeline(self.timeline))
        self.assertTrue(self.timeline['metadata']['diagnostic_partial'])

    def test_atomic_cache_roundtrip_and_never_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            a = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            b = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            self.assertNotEqual(a, b)
            self.assertEqual(load_bundle(a)['identity'], self.identity)
            self.assertFalse(list(Path(temp).glob('.pending-*')))

    def test_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            p = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            value = json.loads(p.read_text()); value['timeline']['duration_s'] = 23
            p.write_text(json.dumps(value))
            with self.assertRaises(ValueError): load_bundle(p)

    def test_verified_output_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            verified = json.loads(json.dumps(self.timeline)); verified['metadata']['experimental'] = False
            with self.assertRaises(ValueError): store_bundle(self.identity, verified, {}, {}, temp)

    def test_missing_provisional_provenance_refused(self):
        with self.assertRaises(ValueError): analyze_provisional(signal(1), self.identity, {})

    def test_worker_entry_also_requires_opt_in(self):
        import contextlib
        import io
        from roomsync.approximate_generation import main
        with patch('sys.argv', ['approximate_generation', '--worker']), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as result: main()
        self.assertEqual(result.exception.code, 2)

    def test_cache_identity_rejected_even_with_updated_checksum(self):
        from roomsync.autopilot_cache import digest
        with tempfile.TemporaryDirectory() as temp:
            p = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            value = json.loads(p.read_text()); value['identity']['duration_ms'] += 1
            value.pop('bundle_sha256'); value['bundle_sha256'] = digest(value)
            p.write_text(json.dumps(value))
            with self.assertRaises(ValueError): load_bundle(p)

    def test_incomplete_pcm_refused(self):
        with self.assertRaises(ValueError): analyze_provisional(signal(1), self.identity, self.provenance)

    def test_live_mock_scheduler_is_bounded_and_uses_strong_identity(self):
        import time
        from roomsync.approximate_replay import MockReplay
        from roomsync.cider import CiderTrack
        from roomsync.supervised_acquisition import Observation
        replay = MockReplay(dict(identity=self.identity, timeline=self.timeline))
        track = CiderTrack(title=self.identity['title'], artist=self.identity['artist'],
            album=self.identity['album'], track_id=self.identity['track_id'], duration_ms=24000,
            current_time_s=0., state='playing')
        now = time.perf_counter()
        replay.observe(Observation(now, now, track))
        time.sleep(.3)
        replay.stop()
        self.assertIsNone(replay.failure)
        self.assertTrue(replay.evidence()['worker_joined'])
        self.assertTrue(replay.steps)
        self.assertFalse(replay.evidence()['physical_hardware_test'])


if __name__ == '__main__': unittest.main()
