"""Recover playlist-navigation counter stalls with fresh content ownership."""
import asyncio
from copy import deepcopy
from dataclasses import asdict
import time
import unittest

from roomsync.autopilot_cache import TrackIdentity
from roomsync.autopilot_console import ConsoleReporter
from roomsync.live_content_sync import TimingGuard
from roomsync.supervised_acquisition import Observation
from tests import test_provisional_playback as fixtures


class GuardedSession(fixtures.FakeSession):
    def __init__(self,bundle,observation):
        super().__init__(bundle,observation)
        self.guard=TimingGuard(asdict(TrackIdentity.from_track(observation.track)))
        self.guard.observe(observation)

    def feed(self,observation):
        if not self.valid:return
        super().feed(observation)
        problem=self.guard.observe(observation)
        if problem:self.revoke(problem)


class CounterRecovery(unittest.IsolatedAsyncioTestCase):
    setUpClass=classmethod(fixtures.Lifecycle.setUpClass.__func__)

    async def asyncSetUp(self):
        await fixtures.Lifecycle.asyncSetUp(self)
        GuardedSession.live=GuardedSession.peak=0;GuardedSession.instances=[]
        self.runner.session_factory=GuardedSession
        self.began=time.perf_counter()

    async def asyncTearDown(self):
        await fixtures.Lifecycle.asyncTearDown(self)

    async def sample(self,position,elapsed,*,identity='provisional',error=None):
        stamp=self.began+elapsed
        track=fixtures.track(track_id=identity,duration_ms=20000,current_time_s=position)
        self.runner.observe(track,stamp,observation=Observation(stamp,stamp,track,error=error))
        deadline=time.perf_counter()+2
        while self.runner.content_key!=self.runner.desired_content_key():
            self.assertLess(time.perf_counter(),deadline)
            await asyncio.sleep(.002)
        await self.runner.render_step(stamp)

    async def test_backward_playlist_selection_recovers_after_two_real_advances(self):
        await self.sample(12.,0.,identity='unknown')
        await self.sample(0.,.1)
        old=self.runner.content_session
        await self.sample(0.,2.7)
        self.assertEqual(old.reason,'stalled_counter')
        self.assertEqual(self.runner.mode,'album-art-ambient')
        await self.sample(.5,3.2)
        self.assertIs(self.runner.content_session,old)
        await self.sample(1.5,4.2)
        fresh=self.runner.content_session
        self.assertIsNot(fresh,old);self.assertTrue(old.stopped)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode,'album-art-ambient')
        self.assertTrue(fresh.report['counter_recovery']['fresh_content_lock_required'])
        self.assertEqual(GuardedSession.peak,1)
        fresh.lock(3.,self.began+4.2)
        await self.runner.render_step(self.began+4.2)
        await self.runner.render_step(self.began+4.9)
        self.assertIs(self.runner.player.clock,fresh.clock)
        self.assertEqual(list(self.runner.cue_callbacks),[])

    async def test_locked_stall_recovery_does_not_replay_consumed_cues(self):
        for position in (5.,7.):
            cue=deepcopy(self.entry['timeline']['cues'][-1])
            cue.update(time_s=position,label=f'cue {position}')
            self.entry['timeline']['cues'].append(cue)
        await self.sample(4.,0.)
        old=self.runner.content_session;old.lock(4.03,self.began)
        await self.runner.render_step(self.began)
        self.assertIs(self.runner.player.clock,old.clock)
        old.clock.now=lambda:self.began+1.2
        await self.runner.render_step(self.began+1.2)
        self.assertEqual([r['cue_song_s'] for r in self.runner.cue_callbacks],[5.])
        await self.sample(4.,2.6)
        floor=self.runner._provisional_resume['position_s']
        self.assertGreater(floor,5.)
        await self.sample(5.,3.6);await self.sample(6.,4.6)
        fresh=self.runner.content_session
        fresh.lock(5.1,self.began+4.6)
        await self.runner.render_step(self.began+4.6)
        self.assertIsNone(self.runner.player)
        fresh.lock(6.,self.began+4.6)
        await self.runner.render_step(self.began+4.6)
        await self.runner.render_step(self.began+5.3)
        self.assertIs(self.runner.player.clock,fresh.clock)
        fresh.clock.now=lambda:self.began+5.7
        await self.runner.render_step(self.began+5.7)
        self.assertEqual([r['cue_song_s'] for r in self.runner.cue_callbacks],[5.,7.])

    async def test_duplicates_single_tick_and_invalid_metadata_do_not_retry(self):
        await self.sample(0.,0.)
        old=self.runner.content_session
        for elapsed in (2.6,3.,4.,5.,6.):await self.sample(0.,elapsed)
        await self.sample(1.,6.5)
        self.assertIs(self.runner.content_session,old)
        await self.sample(2.,7.5,error='TimeoutError')
        await self.sample(2.,7.6);await self.sample(3.,8.6)
        self.assertIs(self.runner.content_session,old)
        await self.sample(4.,9.6)
        self.assertIsNot(self.runner.content_session,old)
        self.assertEqual(len(GuardedSession.instances),2)

    async def test_audio_or_confidence_failures_remain_latched(self):
        for reason in ('qpc_gap_or_overlap','held_out_rejected','unsafe_timing_handoff'):
            await self.sample(0.,0.,identity='unknown')
            await self.sample(0.,.1)
            failed=self.runner.content_session;failed.revoke(reason)
            for pos in (1.,2.,3.):await self.sample(pos,pos+.1)
            self.assertIs(self.runner.content_session,failed)
            self.assertEqual(self.runner.mode,'album-art-ambient')

    async def test_rejoin_mid_tick_does_not_classify_next_second_as_seek(self):
        await self.sample(4.,0.)
        old=self.runner.content_session
        old.revoke('held_out_content_disagreement')
        await self.sample(4.,.4)
        await self.sample(4.,.8)
        fresh=self.runner.content_session
        self.assertIsNot(fresh,old)
        self.assertFalse(fresh.active)
        await self.sample(5.,1.)
        self.assertIs(fresh,self.runner.content_session)
        self.assertIsNone(fresh.reason)
        await self.sample(9.,1.1)
        self.assertIsNot(fresh,self.runner.content_session)

    async def test_shared_capture_epoch_retired_recovers_when_capture_is_ready(self):
        await self.sample(4., 0.)
        old = self.runner.content_session
        old.lock(4.03, self.began)
        await self.runner.render_step(self.began)
        self.assertIs(self.runner.player.clock, old.clock)
        self.assertEqual(self.runner.mode, 'provisional-concert')

        # Simulate transient capture stream reset / epoch retirement
        old.revoke('shared_capture_epoch_retired')
        await self.runner.render_step(self.began + 0.1)
        self.assertEqual(self.runner.mode, 'album-art-ambient')
        self.assertIsNone(self.runner.player)
        self.assertGreater(self.runner._provisional_resume['position_s'], 4.0)

        # Progress Cider with capture ready
        await self.sample(4.5, 0.5)
        await self.sample(4.9, 0.9)
        fresh = self.runner.content_session
        self.assertIsNot(fresh, old)
        self.assertTrue(old.stopped)
        self.assertEqual(self.runner._capture_recovery_attempts, 1)

        # Re-lock on fresh capture epoch
        fresh.lock(5.0, self.began + 0.9)
        await self.runner.render_step(self.began + 0.9)
        await self.runner.render_step(self.began + 1.6)
        self.assertIs(self.runner.player.clock, fresh.clock)
        self.assertEqual(self.runner.mode, 'provisional-concert')

    async def test_recovery_is_bounded_and_new_navigation_resets_the_budget(self):
        await self.sample(0.,0.)
        for pos,stamp in ((0.,2.6),(1.,3.6),(2.,4.6),(2.,7.2),(3.,8.2),(4.,9.2),
                          (4.,11.8),(5.,12.8),(6.,13.8)):
            await self.sample(pos,stamp)
        self.assertEqual(len(GuardedSession.instances),3)
        self.assertEqual(self.runner._counter_recovery_attempts,2)
        self.assertEqual(self.runner.mode,'album-art-ambient')
        await self.sample(0.,14.,identity='unknown');await self.sample(0.,14.1)
        self.assertEqual(self.runner._counter_recovery_attempts,0)
        self.assertEqual(GuardedSession.peak,1)


class RecoveryMessages(unittest.TestCase):
    def test_recovery_message_is_emitted_once_when_a_new_attempt_begins(self):
        lines=[];reporter=ConsoleReporter(write=lines.append)
        reporter.status(dict(provisional_playback=dict(reason='stalled_counter',counter_recovery_attempts=0)),0.)
        self.assertTrue(any('Cider stopped updating' in line for line in lines))
        status=dict(provisional_playback=dict(reason=None,counter_recovery_attempts=1))
        reporter.status(status,1.);count=len(lines);reporter.status(status,2.)
        self.assertEqual(len(lines),count)
        self.assertEqual(sum('Rechecking audio synchronization' in line for line in lines),1)

    def test_capture_recovery_message_emitted_when_stream_recovers(self):
        lines=[];reporter=ConsoleReporter(write=lines.append)
        status=dict(provisional_playback=dict(reason='shared_capture_epoch_retired',capture_recovery_attempts=0))
        reporter.status(status,0.)
        status2=dict(provisional_playback=dict(reason=None,capture_recovery_attempts=1))
        reporter.status(status2,1.)
        self.assertTrue(any('Audio capture stream recovered' in line for line in lines))


if __name__=='__main__':unittest.main()
