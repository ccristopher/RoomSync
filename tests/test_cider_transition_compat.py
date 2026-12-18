import json
from pathlib import Path
import tempfile
import queue
import time
from dataclasses import replace
import unittest
from unittest.mock import patch

from roomsync.cider_transition_compat import (MixingEvidence,CompatiblePlaybackEvents,
    KNOWN_SPA_SHA256,COMPLETION,GAPLESS_START,incoming_completion)
from roomsync.autopilot_console import ConsoleReporter
from roomsync.supervised_acquisition import Observation
from tests.test_autopilot_cache import track
from tests import test_automatic_generation as fixtures


class Compatibility(unittest.TestCase):
    def mixing(self):
        m=MixingEvidence(client=object())
        m.host=dict(spa_sha256=KNOWN_SPA_SHA256)
        m.read=lambda path:dict(enabled=False,effectiveEnabled=False,skipEnabled=False)
        with patch('roomsync.cider_transition_compat.time.perf_counter',side_effect=[10.,10.01,10.6,10.61]):
            m.poll();m.poll()
        return m

    def message(self):
        return dict(type='playbackStatus.transitionCompleted',data=dict(mode='crossfade',to='catalog-1',**{'from':None}))

    def attested(self):
        events=CompatiblePlaybackEvents(mixing=self.mixing())
        events.deliver(10.7,self.message())
        return events.items.get_nowait()[1]

    def test_only_known_host_with_two_fresh_off_reads_attests(self):
        m=self.mixing();self.assertIsNotNone(m.proof(10.7))
        self.assertIsNone(m.proof(13.));self.assertIsNone(m.proof(9.))
        m.host={};self.assertIsNone(m.proof(10.7))

    def test_enabled_missing_slow_or_failed_settings_invalidate(self):
        for data in ({},dict(enabled=True,effectiveEnabled=True),dict(enabled=False,effectiveEnabled=True)):
            m=self.mixing();m.read=lambda path:data;m.poll();self.assertIsNone(m.proof(10.7))
        m=self.mixing();m.read=lambda path:(_ for _ in ()).throw(OSError())
        m.poll();self.assertIsNone(m.proof(10.7))

    def test_raw_event_preserved_with_proof(self):
        message=self.attested()
        self.assertEqual(message['type'],COMPLETION)
        self.assertEqual(message['data']['raw_data'],self.message()['data'])
        self.assertFalse(message['data']['evidence']['absolute_boundary_certified'])

    def test_unverified_start_cancellation_and_unpaired_nonnull_from_stay_rejected(self):
        for change in ('started','cancelled','from'):
            e=CompatiblePlaybackEvents(mixing=self.mixing());message=self.message()
            if change=='started':
                e.deliver(10.65,dict(type='playbackStatus.transitionStarted',data=dict(mode='crossfade')))
                e.items.get_nowait()
            elif change=='cancelled':message['data']['to']=None
            else:message['data']['from']='outgoing'
            e.deliver(10.7,message)
            self.assertEqual(e.items.get_nowait()[1]['type'],'playbackStatus.transitionCompleted')

    def test_settings_change_invalidates_and_internal_type_cannot_be_spoofed(self):
        e=CompatiblePlaybackEvents(mixing=self.mixing())
        e.deliver(10.65,dict(type='audioStatus.automixChanged',data={}))
        e.items.get_nowait();e.deliver(10.7,self.message())
        self.assertNotEqual(e.items.get_nowait()[1]['type'],COMPLETION)
        with self.assertRaises(ValueError):e.deliver(10.8,self.attested())

    def test_incoming_boundary_requires_matching_identity_zero_and_fresh_metadata(self):
        message=self.attested();obs=Observation(10.68,10.69,track(current_time_s=.02))
        self.assertTrue(incoming_completion(10.7,message,'catalog-1',10.69,obs))
        for bad in (replace(obs,track=track(track_id='other')),replace(obs,track=track(current_time_s=4.)),
                    replace(obs,received=9.),replace(obs,rate=2)):
            self.assertFalse(incoming_completion(10.7,message,'catalog-1',10.69,bad))

    def test_acquisition_accepts_attested_incoming_completion_but_not_mid_song(self):
        e=fixtures.Readiness().prepared()
        e.wait_observation(Observation(13.19,13.2,track(state='paused',duration_ms=20000)))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000,current_time_s=.01)))
        e.source_event(13.35,self.attested())
        self.assertIsNone(e.failure)
        self.assertEqual(e.source_events[-1]['boundary_accepted'],'observed-incoming-zero')
        e.source_event(18.,self.attested())
        self.assertEqual(e.failure,'compatibility_completion_not_at_observed_boundary')

    def test_outgoing_completion_needs_actual_coherent_ending(self):
        e=fixtures.Readiness().at_end();message=self.attested();message['data']['raw_data']['to']='next'
        e.source_event(31.25,message)
        e.observe(fixtures.Readiness().next_obs(31.3,0.,'playing'))
        e.observe(fixtures.Readiness().next_obs(31.4,0.,'playing'))
        e.observe(fixtures.Readiness().next_obs(33.4,1.,'playing'))
        e.tick(33.5)
        self.assertTrue(e.done);self.assertIsNone(e.failure)
        self.assertEqual(e.source_events[-1]['boundary_accepted'],'coherent-observed-outgoing-end')

    def test_old_transition_cannot_poison_later_take_of_same_recording(self):
        e=fixtures.Readiness().prepared()
        e.source_event(-220.,dict(type='playbackStatus.transitionStarted',
            data=dict(mode='crossfade',to='catalog-1',**{'from':'old'})))
        e.wait_observation(Observation(13.19,13.2,track(state='paused',duration_ms=20000)))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000)))
        self.assertIsNone(e.failure)
        self.assertEqual(e.identity.track_id,'catalog-1')
        self.assertEqual(e.source_events,[])

    def test_readable_output_is_quiet_and_keeps_rejection_reason(self):
        lines=[];r=ConsoleReporter(write=lines.append)
        status=dict(song='Artist - Song',lighting_mode='album-art-ambient',generation=dict(enabled=True,capture_ready=True,state='prearmed'))
        r.status(status,0);count=len(lines);r.status(status,5)
        self.assertEqual(len(lines),count)
        r.event('rejected',dict(artist='Artist',title='Song'),reason='early_track_change_or_skip')
        self.assertIn('natural ending',lines[-1])
        lines=[];ConsoleReporter(json_status=True,write=lines.append).status(status)
        self.assertEqual(json.loads(lines[0]),status)


class GaplessStarts(unittest.TestCase):
    def events(self,stamp=31.25):
        mixing=MixingEvidence(client=object())
        mixing.host=dict(spa_sha256=KNOWN_SPA_SHA256)
        mixing.read=lambda path:dict(enabled=False,effectiveEnabled=False,skipEnabled=False)
        with patch('roomsync.cider_transition_compat.time.perf_counter',
                   side_effect=[stamp-.7,stamp-.69,stamp-.1,stamp-.09]):
            mixing.poll();mixing.poll()
        return CompatiblePlaybackEvents(mixing=mixing)

    def raw(self,kind='transitionStarted',outgoing='catalog-1',incoming='next'):
        return dict(type='playbackStatus.'+kind,
            data=dict(mode='crossfade',to=incoming,**{'from':outgoing}))

    def pair(self,stamp=31.25,outgoing='catalog-1',incoming='next'):
        events=self.events(stamp)
        events.deliver(stamp,self.raw(outgoing=outgoing,incoming=incoming))
        started=events.items.get_nowait()[1]
        events.deliver(stamp+.08,self.raw('transitionCompleted',outgoing,incoming))
        return started,events.items.get_nowait()[1]

    def outgoing(self,stale_counter=False):
        take=fixtures.Readiness().at_end()
        if stale_counter:
            take.previous=Observation(31.19,31.2,track(duration_ms=20000,current_time_s=18.739))
        started,completed=self.pair()
        take.source_event(31.25,started)
        take.source_event(31.33,completed)
        take.observe(fixtures.Readiness().next_obs(31.4,0.,'playing'))
        take.observe(fixtures.Readiness().next_obs(31.5,0.,'playing'))
        take.observe(fixtures.Readiness().next_obs(33.5,1.,'playing'))
        take.tick(33.6)
        return take

    def test_known_off_host_preserves_raw_pair_and_discloses_microfade(self):
        started,completed=self.pair()
        self.assertEqual(started['type'],GAPLESS_START)
        self.assertEqual(started['data']['raw_data'],self.raw()['data'])
        self.assertEqual(completed['type'],COMPLETION)
        self.assertEqual(completed['data']['gapless_start'],started['data'])
        self.assertEqual(completed['data']['known_gapless_microfade_s'],.04)
        self.assertFalse(completed['data']['independently_unmixed_pcm'])

    def test_unknown_enabled_stale_or_ambiguous_start_is_never_attested(self):
        for problem in ('unknown','enabled','stale','missing-from','same-recording','automix'):
            with self.subTest(problem=problem):
                events=self.events();message=self.raw()
                if problem=='unknown':events.mixing.host={}
                if problem=='enabled':
                    events.mixing.read=lambda path:dict(enabled=True,effectiveEnabled=True,skipEnabled=True)
                    events.mixing.poll()
                if problem=='stale':events.mixing.samples.clear()
                if problem=='missing-from':message['data']['from']=None
                if problem=='same-recording':message['data']['to']='catalog-1'
                if problem=='automix':message['data']['mode']='automix'
                events.deliver(31.25,message)
                self.assertEqual(events.items.get_nowait()[1],message)

    def test_cancelled_changed_settings_duplicate_or_mismatched_pair_is_rejected(self):
        for problem in ('cancelled','settings','duplicate','from','to','late'):
            with self.subTest(problem=problem):
                events=self.events();events.deliver(31.25,self.raw());events.items.get_nowait()
                message=self.raw('transitionCompleted');stamp=31.33
                if problem=='cancelled':message['data']['to']=None
                if problem=='settings':
                    events.deliver(31.27,dict(type='audioStatus.crossfadeChanged',data={}))
                    events.items.get_nowait()
                if problem=='duplicate':events.deliver(31.27,self.raw());events.items.get_nowait()
                if problem=='from':message['data']['from']='other'
                if problem=='to':message['data']['to']='other'
                if problem=='late':stamp=33.
                events.deliver(stamp,message)
                self.assertEqual(events.items.get_nowait()[1]['type'],'playbackStatus.transitionCompleted')

    def test_outgoing_pair_still_needs_observed_coherent_next_identity(self):
        for stale in (False,True):
            with self.subTest(stale_counter=stale):
                take=self.outgoing(stale)
                self.assertTrue(take.done);self.assertIsNone(take.failure)
                self.assertEqual(take.source_events[0]['boundary_accepted'],'coherent-observed-outgoing-end')
                self.assertIsNotNone(take.end_pair)

    def test_incoming_observed_zero_accepts_pair_that_started_before_selection(self):
        take=fixtures.Readiness().prepared()
        take.wait_observation(Observation(13.19,13.2,track(state='paused',duration_ms=20000)))
        started,completed=self.pair(13.25,'old','catalog-1')
        take.source_event(13.25,started)
        take.observe(Observation(13.29,13.3,track(duration_ms=20000,current_time_s=.01)))
        take.source_event(13.33,completed)
        take.observe(Observation(15.29,15.3,track(duration_ms=20000,current_time_s=2.)))
        take.tick(15.4)
        self.assertIsNone(take.failure)
        self.assertEqual(take.source_events[0]['boundary_accepted'],'observed-incoming-zero')

    def test_mid_song_start_and_missing_completion_cannot_create_an_ending(self):
        take=fixtures.Readiness().prepared()
        take.wait_observation(Observation(13.19,13.2,track(state='paused',duration_ms=20000)))
        take.observe(Observation(13.29,13.3,track(duration_ms=20000,current_time_s=.01)))
        take.source_event(13.35,self.pair(13.35)[0])
        self.assertEqual(take.failure,'compatibility_gapless_start_not_at_observed_boundary')
        take=fixtures.Readiness().at_end();take.source_event(31.25,self.pair()[0])
        take.observe(fixtures.Readiness().next_obs(31.4,0.,'playing'))
        take.observe(fixtures.Readiness().next_obs(31.5,0.,'playing'))
        take.tick(32.8)
        self.assertEqual(take.failure,'compatibility_gapless_transition_unresolved')

    def test_paired_handoff_can_wait_for_the_existing_stale_counter_policy(self):
        take=fixtures.Readiness().at_end()
        started,completed=self.pair()
        take.source_event(31.25,started)
        take.observe(fixtures.Readiness().next_obs(31.3))
        take.source_event(31.33,completed)
        for stamp in (32.,32.5,33.,34.):
            take.observe(fixtures.Readiness().next_obs(stamp));take.tick(stamp)
        self.assertIsNone(take.failure)
        take.observe(fixtures.Readiness().next_obs(34.1,0.))
        take.observe(fixtures.Readiness().next_obs(34.2,0.));take.tick(34.3)
        self.assertTrue(take.done);self.assertIsNone(take.failure)
        self.assertEqual(take.source_events[0]['boundary_accepted'],'coherent-observed-outgoing-end')

    def test_provisional_playback_accepts_only_its_observed_incoming_pair(self):
        from roomsync.provisional_playback import ProvisionalSession
        entry=dict(fixtures.bundle(),bundle_sha256='authored',timeline_sha256='authored')
        for target,accepted in (('catalog-1',True),('other',False)):
            with self.subTest(target=target):
                now=time.perf_counter();started,completed=self.pair(now+.01,'old',target)
                class Events:
                    failure=None
                    def __init__(self):
                        self.items=queue.Queue()
                        self.items.put((now+.01,started));self.items.put((now+.09,completed))
                    def start(self):pass
                    def stop(self):return True
                class Capture:
                    failure=None
                    def __init__(self,*args):self.items=queue.Queue()
                    def start(self):pass
                    def stop(self):return True
                    def evidence(self):return {}
                session=ProvisionalSession(entry,Observation(now,now,track(duration_ms=20000)),
                    events_factory=Events,capture_factory=Capture,domain_check=lambda:{},root_selector=lambda:None)
                try:
                    session.start();deadline=time.perf_counter()+1
                    while not session.reason and not session.report.get('compatible_transition_completions'):
                        self.assertLess(time.perf_counter(),deadline);time.sleep(.002)
                    if accepted:
                        self.assertIsNone(session.reason)
                        self.assertEqual(len(session.report['compatible_gapless_starts']),1)
                        self.assertEqual(len(session.report['compatible_transition_completions']),1)
                    else:
                        self.assertEqual(session.reason,'compatibility_gapless_start_not_at_observed_boundary')
                finally:self.assertTrue(session.stop())

    def test_completed_generation_keeps_microfade_provenance(self):
        from roomsync.automatic_generation import AutomaticGeneration
        from roomsync.provisional_playback import ProvisionalCache
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            service=AutomaticGeneration(ProvisionalCache(root/'approximate-v1'),evidence_dir=root/'evidence',
                analyzer=fixtures.fake_analyzer,reporter=ConsoleReporter(write=lambda line:None))
            result=service._generate(self.outgoing())
            self.assertNotIn('generation_failure',result)
            self.assertIn('published_path',result)
            provenance=result['provenance']['cider_gapless_handoffs']
            self.assertEqual(provenance['known_host_microfade_s'],.04)
            self.assertFalse(provenance['independently_unmixed_pcm'])


if __name__=='__main__':unittest.main()
