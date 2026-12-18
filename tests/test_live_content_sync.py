"""Authored deterministic synchronization cases; never presented as live evidence."""
from dataclasses import replace
from pathlib import Path
from contextlib import contextmanager
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import numpy as np

from roomsync.approximate_alignment import fingerprint, RATE
from roomsync.cider import CiderTrack
from roomsync.supervised_acquisition import Observation
from roomsync.live_content_sync import (PCM_FRAMES, ContentClock, SessionLock,
    TimingGuard, discover_bundle, match_window, validate_prior_evidence, observed_identity,
    LivePlaybackEvents)

BLUE_REFERENCE=Path('experimental_cache/approximate-v1/c1fcee86afaf2f987a7d-9326d05772dd4c69a5525a870d2b0023.json')
HAS_LIVE_REFERENCE = BLUE_REFERENCE.is_file()


@contextmanager
def single_blue_reference():
    # Autopilot now publishes multiple shows. The historical standalone helper
    # intentionally requires one selected reference; isolate its exact blue file.
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory)/'blue.json').write_bytes(BLUE_REFERENCE.read_bytes())
        yield discover_bundle(directory)


class Fingerprints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Time-varying spectral envelope, plus noise; not a recording.
        rng = np.random.default_rng(186)
        cls.signal = rng.normal(0,.02,20*RATE).astype(np.float32)
        t = np.arange(len(cls.signal))/RATE
        for i in range(12):
            cls.signal += (.02*np.sin(2*np.pi*((80+i*91)*t+(i+1)*t*t))*
                (1+.8*np.sin((i+1)*t))).astype(np.float32)
        cls.signs = fingerprint(cls.signal)

    def test_local_match_qpc_and_gain_invariance(self):
        query = self.signal[5*RATE:5*RATE+PCM_FRAMES]*.4
        row = match_window(self.signs,query,4.7)
        self.assertTrue(row['accepted'],row)
        self.assertEqual(row['reference_start_s'],5.)
        self.assertLess(row['bit_mismatch_fraction'],.001)
        # QPC at the FIRST sample, not completion/receipt or window end.
        lock = SessionLock()
        for qpc in (100.,108.):
            matched = dict(row,query_start_qpc_s=qpc,query_end_qpc_s=qpc+PCM_FRAMES/RATE,
                reference_start_s=qpc-95.)
            lock.consider(matched,qpc+7)
        self.assertEqual(lock.origin,95.)

    def test_silence_and_stationary_tone_remain_unlocked(self):
        for query in (np.zeros(PCM_FRAMES,dtype=np.float32),
                np.sin(2*np.pi*200*np.arange(PCM_FRAMES)/RATE).astype(np.float32)):
            row = match_window(self.signs,query,5.)
            self.assertFalse(row['accepted'])
            self.assertEqual(row['reason'],'low_information')

    def test_distant_identical_section_is_ambiguous(self):
        repeated = np.tile(self.signal[:8*RATE],3)
        row = match_window(fingerprint(repeated),repeated[RATE:RATE+PCM_FRAMES],1.)
        self.assertFalse(row['accepted'])
        self.assertIn(row['reason'],('ambiguous','stronger_distant_position'))

    def test_wrong_position_cannot_win_just_by_being_best_locally(self):
        row = match_window(self.signs,self.signal[12*RATE:12*RATE+PCM_FRAMES],3.)
        self.assertFalse(row['accepted'])


class Locking(unittest.TestCase):
    def row(self,qpc,reference):
        return dict(accepted=True,query_start_qpc_s=qpc,
            query_end_qpc_s=qpc+PCM_FRAMES/RATE,reference_start_s=reference)

    def test_held_out_never_refits_and_outlier_revokes(self):
        lock = SessionLock()
        lock.consider(self.row(100,2.),107)
        self.assertIsNone(lock.origin)
        lock.consider(self.row(108,10.02),115)
        frozen = lock.origin
        held = self.row(130,32.)
        lock.consider(held,137)
        self.assertEqual(held['role'],'held_out')
        self.assertAlmostEqual(held['corrected_minus_content_s'],.01)
        self.assertEqual(lock.origin,frozen)
        lock.consider(self.row(142,45.),149)
        self.assertEqual(lock.revoked,'held_out_content_disagreement')
        self.assertEqual(lock.origin,frozen)

    def test_overlapping_or_inconsistent_training_rejected(self):
        for row,reason in ((self.row(105,7),'overlapping_training'),
                (self.row(108,10.1),'inconsistent_training_origin')):
            lock = SessionLock()
            lock.consider(self.row(100,2),107)
            lock.consider(row,115)
            self.assertFalse(row['accepted'])
            self.assertEqual(row['reason'],reason)
            self.assertIsNone(lock.origin)

    def test_adapter_skips_old_cues_reconstructs_once_and_revokes(self):
        clock = ContentClock(90.,None,now=lambda:110.)
        self.assertEqual(clock.current_time(),20.)
        self.assertTrue(clock.has_seeked())
        self.assertFalse(clock.has_seeked())
        clock.revoked = True
        self.assertTrue(clock.is_paused())
        self.assertFalse(clock.is_track_matched())


class Guarding(unittest.TestCase):
    def setUp(self):
        from roomsync.autopilot_cache import TrackIdentity
        from dataclasses import asdict
        self.track = CiderTrack('Test','Artist','Album','playing',duration_ms=60000,
            current_time_s=10.,track_id='test')
        self.guard = TimingGuard(asdict(TrackIdentity.from_track(self.track)))
        self.first = Observation(99.99,100.,self.track)
        self.assertIsNone(self.guard.observe(self.first))

    def test_track_state_rate_and_counter_discontinuities(self):
        cases = [(replace(self.track,track_id='different'),1,'track_changed'),
            (replace(self.track,state='paused'),1,'playback_not_playing'),
            (replace(self.track,current_time_s=0),1,'backward_seek_or_restart'),
            (replace(self.track,current_time_s=20),1,'forward_seek'),
            (replace(self.track,current_time_s=float('nan')),1,'invalid_playback_observation'),
            (self.track,2,'invalid_playback_observation')]
        for track,rate,reason in cases:
            self.assertEqual(self.guard.observe(Observation(100.09,100.1,track,rate=rate)),reason)

    def test_duplicate_ticks_do_not_hide_forward_seek_or_stall(self):
        self.assertIsNone(self.guard.observe(Observation(100.89,100.9,self.track)))
        self.assertEqual(self.guard.observe(Observation(101.99,102.,replace(self.track,current_time_s=13.))), 'forward_seek')
        self.assertEqual(self.guard.observe(Observation(102.59,102.6,self.track)), 'stalled_counter')

    @unittest.skipUnless(HAS_LIVE_REFERENCE,'local-only generated reference bundle')
    def test_actual_reference_discovery_and_evidence(self):
        with single_blue_reference() as (path,bundle):
            evidence = validate_prior_evidence(path,bundle,'reports/milestone18_5_cache_evidence.json')
        self.assertEqual(evidence['identity']['track_id'],'1776246888')
        self.assertFalse(evidence['verified_cache_eligible'])

    def test_duration_discrepancy_requires_explicit_value_and_preserves_reference(self):
        from dataclasses import asdict
        from roomsync.autopilot_cache import TrackIdentity
        saved = asdict(TrackIdentity.from_track(self.track))
        self.assertEqual(observed_identity(saved),saved)
        live = observed_identity(saved,60048)
        self.assertEqual(saved['duration_ms'],60000)
        self.assertEqual(live['track_id'],saved['track_id'])
        self.assertEqual(TimingGuard(saved).observe(
            Observation(100,100.01,replace(self.track,duration_ms=60048))), 'track_changed')
        self.assertIsNone(TimingGuard(live).observe(
            Observation(100,100.01,replace(self.track,duration_ms=60048))))
        with self.assertRaises(ValueError): observed_identity(saved,61000)

    def test_idle_event_poll_timeout_keeps_control_timeout_and_byte_bound(self):
        events = LivePlaybackEvents()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'2'
        with patch('roomsync.live_content_sync.urllib.request.urlopen',return_value=response) as opened:
            self.assertEqual(events._request('/socket.io/?EIO=4&transport=polling'),'2')
            self.assertEqual(opened.call_args.kwargs['timeout'],30)
            events._request('/socket.io/?EIO=4&transport=polling',b'3')
            self.assertEqual(opened.call_args.kwargs['timeout'],3)
            response.__enter__.return_value.read.return_value = b'x'*(1024*1024+1)
            with self.assertRaises(ValueError): events._request('/socket.io/?EIO=4')


@unittest.skipUnless(HAS_LIVE_REFERENCE,'local-only generated reference bundle')
class MockPlayer(unittest.IsolatedAsyncioTestCase):
    async def test_first_locked_step_reconstructs_and_revocation_stops_output(self):
        from roomsync.choreography import ChoreographyTimeline, ChoreographyPlayer
        from roomsync.unified import MockUnifiedLight, UnifiedLightingController
        with single_blue_reference() as (_,bundle):
            pass
        track = CiderTrack('blue','yung kai','blue - Single','playing',
            duration_ms=214405,current_time_s=30.,track_id='1776246888')
        clock = ContentClock(100.,track,now=lambda:130.)
        controller = UnifiedLightingController([
            MockUnifiedLight(n,'mock-only',short_name=n,sim_latency_ms=0)
            for n in ('h6076','h617a','zengge')])
        callbacks = []
        player = ChoreographyPlayer(ChoreographyTimeline.from_dict(bundle['timeline']),
            controller,clock=clock,on_cue=callbacks.append)
        await controller.connect_all()
        try:
            telemetry = await player.step()
            self.assertEqual(callbacks,[])  # No backlog of earlier dramatic cues.
            self.assertGreater(telemetry.cues_skipped_seek,0)
            self.assertGreater(telemetry.total_batch_dispatches,0)  # Base scene rebuilt.
            dispatched = telemetry.total_batch_dispatches
            clock.revoked = True
            await player.step()
            self.assertEqual(telemetry.total_batch_dispatches,dispatched)
            self.assertEqual(callbacks,[])
        finally:
            player.stop()
            await controller.disconnect_all()


if __name__ == '__main__': unittest.main()
