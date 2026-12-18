"""Authored controls for fast content sync; simulated sample coordinates are not live data."""
from dataclasses import asdict,replace
from array import array
import unittest
from unittest.mock import patch

import numpy as np

from roomsync.approximate_alignment import RATE,fingerprint
from roomsync.fast_content_sync import (Candidate,pcm_frames,stride_frames,short_match,
    extract,clock_at,candidate_evidence,independent_validation_start)
from roomsync.live_content_sync import TimingGuard,observed_identity
from roomsync.cider import CiderTrack
from roomsync.autopilot_cache import TrackIdentity
from roomsync.supervised_acquisition import Observation
from roomsync.process_continuity import ProcessAudioPacket,ProcessSource


def authored(seconds,seed):
    rng = np.random.default_rng(seed)
    t = np.arange(round(seconds*RATE))/RATE
    signal = rng.normal(0,.01,len(t))
    for i in range(15):
        signal += .03*np.sin(2*np.pi*((70+i*87+seed)*t+(i+1)*t*t))* (1+.8*np.sin((i+1)*t))
    return signal.astype(np.float32)


class ShortFingerprints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.signal = authored(20,187)
        cls.signs = fingerprint(cls.signal)

    def test_all_lengths_match_known_distinctive_position_without_gain_calibration(self):
        for span in (150,200,300,600):
            row = short_match(self.signs,self.signal[5*RATE:5*RATE+pcm_frames(span)]*.35,4.8,span)
            self.assertTrue(row['accepted'],row)
            self.assertEqual(row['reference_start_s'],5.)
            self.assertLess(row['bit_mismatch_fraction'],.001)

    def test_silence_low_energy_and_fixed_tone_rejected_at_every_length(self):
        for span in (150,200,300,600):
            n = pcm_frames(span)
            for query in (np.zeros(n,dtype=np.float32),self.signal[:n]*.00001,
                    np.sin(2*np.pi*200*np.arange(n)/RATE).astype(np.float32)):
                row = short_match(self.signs,query,5.,span)
                self.assertFalse(row['accepted'],row)
                self.assertEqual(row['reason'],'low_information')

    def test_repeated_rhythm_and_phrases_need_longer_context(self):
        motif = self.signal[2*RATE:6*RATE]
        reference_signal = np.concatenate((self.signal[:2*RATE],motif,
            self.signal[10*RATE:14*RATE],motif,self.signal[15*RATE:19*RATE]))
        reference = fingerprint(reference_signal)
        for span in (150,200):
            row = short_match(reference,reference_signal[3*RATE:3*RATE+pcm_frames(span)],3.,span)
            self.assertFalse(row['accepted'],row)
            self.assertIn(row['reason'],('ambiguous','stronger_distant_position','short_margin_insufficient'))
        long = short_match(reference,reference_signal[3*RATE:3*RATE+pcm_frames(600)],3.,600)
        self.assertTrue(long['accepted'],long)

    def test_wrong_authored_recording_and_distant_position_do_not_force_match(self):
        other = authored(7,9187)
        for span in (150,200,300,600):
            self.assertFalse(short_match(self.signs,other[:pcm_frames(span)],5.,span)['accepted'])
            self.assertFalse(short_match(self.signs,self.signal[12*RATE:12*RATE+pcm_frames(span)],3.,span)['accepted'])

    def test_short_margin_is_stricter_than_baseline(self):
        row = dict(accepted=True,local_margin=.02,global_margin=.02,reason=None)
        with patch('roomsync.fast_content_sync.match_window',return_value=row.copy()):
            self.assertEqual(short_match({},[],0,150)['reason'],'short_margin_insufficient')
        with patch('roomsync.fast_content_sync.match_window',return_value=row.copy()):
            self.assertTrue(short_match({},[],0,600)['accepted'])


class IndependenceAndFallback(unittest.TestCase):
    def row(self,span,start,accepted=True,origin=98.):
        return dict(accepted=accepted,reason=None if accepted else 'low_information',
            query_start_qpc_s=start,query_end_qpc_s=start+pcm_frames(span)/RATE,
            reference_start_s=start-origin,uncorrected_minus_content_s=-.25)

    def test_fast_spacing_excludes_fft_tail_and_baseline_still_uses_eight_seconds(self):
        for span in (150,200,300):
            self.assertGreaterEqual(stride_frames(span),pcm_frames(span))
            self.assertLess(stride_frames(span)-pcm_frames(span),480)
        self.assertEqual(stride_frames(600),8*RATE)
        self.assertAlmostEqual((stride_frames(150)+pcm_frames(150))/RATE,3.155333333333333)

    def test_rejected_intro_does_not_lock_then_two_disjoint_passages_can_lock(self):
        candidate = Candidate(150)
        candidate.consider(self.row(150,100,False),102)
        self.assertIsNone(candidate.lock.origin)
        candidate.consider(self.row(150,101.58),104)
        self.assertIsNone(candidate.lock.origin)
        candidate.consider(self.row(150,103.16),105)
        self.assertEqual(candidate.lock.origin,98.)
        self.assertEqual(candidate.attempts,3)

    def test_short_ambiguity_leaves_longer_method_available(self):
        fast,long = Candidate(150),Candidate(600)
        fast.consider(self.row(150,100,False),102)
        long.consider(self.row(600,100),107)
        long.consider(self.row(600,108),115)
        self.assertIsNone(fast.lock.origin)
        self.assertEqual(long.lock.origin,98.)
        self.assertEqual(long.next_start,16*RATE)

    def test_overlapping_supports_and_inconsistent_origins_cannot_confirm(self):
        candidate = Candidate(200)
        candidate.consider(self.row(200,100),103)
        overlapping = self.row(200,101)
        candidate.consider(overlapping,104)
        self.assertFalse(overlapping['accepted'])
        inconsistent = self.row(200,104.16,origin=98.2)
        candidate.consider(inconsistent,107)
        self.assertFalse(inconsistent['accepted'])
        self.assertIsNone(candidate.lock.origin)

    def test_held_out_evidence_does_not_refit_or_include_training_overlap(self):
        candidate = Candidate(150)
        candidate.consider(self.row(150,100),102)
        candidate.consider(self.row(150,101.58),104)
        later = [self.row(600,102),self.row(600,120,origin=98.01)]
        evidence = candidate_evidence(candidate,later,100,99.98)
        self.assertEqual(evidence['corrected']['count'],1)
        self.assertAlmostEqual(evidence['corrected']['mean_s'],.01)
        self.assertEqual(candidate.lock.origin,98.)

    def test_late_fallback_delays_held_out_until_beyond_complete_training_support(self):
        training = [dict(start_frame=16*RATE,span_words=600),dict(start_frame=24*RATE,span_words=600)]
        start = independent_validation_start(20*RATE,training)
        self.assertEqual(start,round(30.08*RATE))
        self.assertGreater(start,24*RATE+pcm_frames(600))
        self.assertEqual(independent_validation_start(40*RATE,training),40*RATE)


class CaptureCoordinates(unittest.TestCase):
    def test_acquired_subpacket_slice_and_missing_support_rejection(self):
        source = ProcessSource('AUTHORED-SIMULATION',1,1)
        packets = [ProcessAudioPacket(array('f',[float(i)]*480),source,
            100000000+i*100000,0,0,10+i*.01) for i in range(3)]
        result = extract(packets,0,400,600)
        np.testing.assert_array_equal(result,np.array([0.]*80+[1.]*480+[2.]*40))
        with self.assertRaises(RuntimeError): extract(packets,0,1000,500)
        with self.assertRaises(RuntimeError): extract(packets,0,-1,10)

    def test_midpoint_observation_is_preceding_bounded_and_same_domain(self):
        rows = [dict(received_perf_s=100.,clock_position_s=5.)]
        self.assertEqual(clock_at(rows,100.2),(5.200000000000003,.20000000000000284))
        self.assertEqual(clock_at(rows,100.4),(None,None))
        self.assertEqual(clock_at(rows,99.9),(None,None))

    def test_wrong_catalog_version_and_duration_change_remain_rejected(self):
        track = CiderTrack('blue','yung kai','blue - Single','playing',
            duration_ms=214357,current_time_s=0.,track_id='1776246888')
        reference = asdict(TrackIdentity.from_track(track))
        expected = observed_identity(reference,214405)
        guard = TimingGuard(expected)
        self.assertIsNone(guard.observe(Observation(100,100.01,replace(track,duration_ms=214405))))
        for changed in (replace(track,duration_ms=214406),replace(track,track_id='other-version',duration_ms=214405)):
            self.assertEqual(guard.observe(Observation(101,101.01,changed)),'track_changed')
        self.assertEqual(reference['duration_ms'],214357)


if __name__ == '__main__': unittest.main()
