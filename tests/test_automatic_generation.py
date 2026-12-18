"""Automatic generation controls using authored samples and mock devices."""
from array import array
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from collections import deque
from unittest.mock import patch

from roomsync.automatic_generation import AutomaticGeneration,ReadyAcquisition
from roomsync.approximate_acquisition import ProvisionalAcquisition
from roomsync.approximate_generation import load_bundle,supervised_analysis
from roomsync.provisional_playback import ProvisionalCache
from roomsync.provisional_playback import handoff_safety
from roomsync.live_content_sync import ContentClock
from roomsync.choreography import ChoreographyTimeline,ChoreographyPlayer
from roomsync.autopilot_cache import TrackIdentity,ShowCache
from roomsync.supervised_acquisition import Observation
from roomsync.autopilot import Autopilot
from roomsync.process_continuity import ProcessSource,ProcessAudioPacket
from roomsync.unified import MockUnifiedLight,UnifiedLightingController
from tests.test_provisional_playback import bundle
from tests.test_fast_content_sync import authored
from tests.test_autopilot_cache import track,show


def completed():
    signal=authored(23,189)
    e=ProvisionalAcquisition(max_song_s=300)
    source=ProcessSource('authored-189',10,123)
    def fill(start,end):
        for i in range(start,end):
            e.ingest(ProcessAudioPacket(array('f',signal[i*480:(i+1)*480]),source,100_000_000+i*100000,0,0,10+i*.01+.012))
    fill(0,20)
    e.observe(Observation(10.09,10.1,track(duration_ms=20000,state='paused')))
    e.observe(Observation(10.19,10.2,track(duration_ms=20000)))
    fill(20,2250)
    for second in range(1,21):
        stamp=10.2+second
        e.observe(Observation(stamp-.01,stamp,track(duration_ms=20000,current_time_s=float(second))))
    e.observe(Observation(30.29,30.3,track(duration_ms=20000,current_time_s=20.,state='paused')))
    e.observe(Observation(31.29,31.3,track(duration_ms=20000,current_time_s=20.,state='paused')))
    e.observe(Observation(32.29,32.3,track(duration_ms=20000,current_time_s=20.,state='paused')))
    e.tick(32.4)
    assert e.done and not e.failure,e.failure
    return e


def fake_analyzer(samples,identity,provenance,*,cancel_event):
    entry=bundle(); timeline=entry['timeline']
    timeline.update(title=identity['title'],artist=identity['artist'],duration_s=identity['duration_ms']/1000)
    timeline['metadata'].update(track_id=identity['track_id'],album=identity['album'],
        approximate_acquisition=provenance,input_integrity=dict(full_song_suitable=False,alignment=provenance))
    return dict(timeline=timeline,metrics=dict(authored_control=True,cues=2),worker=dict(mock=True))


class Publication(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name)
        self.cache=ProvisionalCache(self.root/'approximate-v1')
        self.service=AutomaticGeneration(self.cache,evidence_dir=self.root/'receipts',analyzer=fake_analyzer)
    def tearDown(self):self.temp.cleanup()
    def test_acquired_payload_publishes_derived_only_then_live_admit(self):
        e=completed();record=self.service._generate(e)
        self.assertNotIn('generation_failure',record)
        self.assertTrue(record['pcm_released']); self.assertFalse(e.window)
        path=Path(record['published_path']);saved=load_bundle(path)
        self.assertFalse(saved['independently_certified_complete_song'])
        self.assertIsNone(saved['provenance']['absolute_boundary_error_bound_s'])
        self.assertIsNone(self.cache.get(e.identity))
        self.assertTrue(self.cache.admit_path(path));self.assertFalse(self.cache.admit_path(path))
        self.assertIsNotNone(self.cache.get(e.identity))
        native=json.loads(Path(record['native_evidence']).read_text())
        self.assertIn('qpc_100ns',native['packets'][0]); self.assertEqual(native['packets'][0]['device_position_raw'],0)
        self.assertFalse(native['pcm_saved'])
        self.assertFalse(any(p.suffix in ('.wav','.pcm','.npy') for p in self.root.rglob('*')))
    def test_duplicate_analysis_cannot_publish_another_bundle(self):
        first=self.service._generate(completed());second=self.service._generate(completed())
        self.assertIn('published_path',first)
        self.assertEqual(second['generation_failure'],'recording_already_published')
        self.assertEqual(len(list(self.cache.directory.glob('*.json'))),1)
    def test_analysis_failure_does_not_publish_and_releases_pcm(self):
        def fail(*args,**kw):raise RuntimeError('authored worker failure')
        self.service.analyzer=fail
        record=self.service._generate(completed())
        self.assertIn('worker failure',record['generation_failure']);self.assertTrue(record['pcm_released'])
        self.assertEqual(list(self.cache.directory.glob('*.json')),[])
    def test_cancelled_work_cannot_publish(self):
        self.service.stopped.set();e=completed();record=self.service._generate(e)
        self.assertEqual(record['generation_failure'],'analysis_cancelled');self.assertFalse(e.window)
    def test_incomplete_take_is_not_repaired(self):
        e=completed();e.fail('seek_or_replay')
        record=self.service._generate(e)
        self.assertEqual(record['generation_failure'],'candidate_not_eligible');self.assertTrue(record['pcm_released'])
    def test_capacity_or_verified_precedence_prevents_analyzer_launch(self):
        def forbidden(*args,**kwargs):raise AssertionError('must not analyze')
        self.service.analyzer=forbidden
        self.cache.namespace_count=self.service.max_cache_count
        record=self.service._generate(completed());self.assertEqual(record['generation_failure'],'provisional_cache_capacity')
        self.cache.namespace_count=0
        self.cache.namespace_bytes=self.service.max_cache_bytes+1
        record=self.service._generate(completed());self.assertEqual(record['generation_failure'],'provisional_cache_capacity')
        self.cache.namespace_bytes=0
        class Verified:
            def get(self,identity):return object()
        self.service.verified_cache=Verified()
        record=self.service._generate(completed());self.assertEqual(record['generation_failure'],'verified_show_available')
    def test_rejected_outgoing_take_does_not_discard_real_incoming_zero(self):
        e=Readiness().prepared()
        old=track(track_id='old',title='old',duration_ms=20000,current_time_s=3.)
        prior=Observation(13.19,13.2,old)
        e.identity=TrackIdentity.from_track(old);e.previous=prior
        self.service._roll=deque(p for _,p in e.window)
        incoming=Observation(13.29,13.3,track(duration_ms=20000,current_time_s=.02))
        fresh=self.service.consider(e,incoming,True,False,prior)
        self.assertEqual(self.service.records[-1]['failure'],'early_track_change_or_skip')
        self.assertFalse(e.window);self.assertIsNone(fresh.failure)
        fresh.observe(Observation(13.39,13.4,track(duration_ms=20000,current_time_s=.03)))
        self.assertEqual(fresh.identity.track_id,'catalog-1');self.assertIs(fresh.start_pair[0],prior)
    def test_busy_analyzer_does_not_block_next_complete_beginning(self):
        e=Readiness().prepared()
        before=Observation(13.19,13.2,track(duration_ms=20000,state='paused'))
        e.wait_observation(before)
        first=Observation(13.29,13.3,track(duration_ms=20000))
        self.service.consider(e,first,True,True,before)
        self.assertIsNotNone(e.identity)
        self.assertIsNone(e.failure)
        self.assertIs(e.start_pair[1],first)

    def test_completed_take_backpressure_releases_pcm_without_executor_queue(self):
        from concurrent.futures import Future
        class Forbidden:
            def submit(self,*args):raise AssertionError('no queued analysis')
        busy=Future();take=completed()
        self.assertIs(self.service.finish_take(take,busy,Forbidden()),busy)
        self.assertFalse(take.window)
        self.assertEqual(self.service.records[-1]['generation_failure'],'analysis_busy_backpressure')

    def test_incoming_zero_is_observed_while_outgoing_end_stabilizes(self):
        outgoing=Readiness().prepared()
        prior=Observation(13.19,13.2,track(track_id='old',title='old',duration_ms=20000,current_time_s=20.))
        outgoing.identity=TrackIdentity.from_track(prior.track);outgoing.previous=prior
        first=Observation(13.29,13.3,track(duration_ms=20000,current_time_s=0.))
        outgoing.observe(first)
        self.assertIsNotNone(outgoing.pending_handoff)
        self.service._roll=deque(p for _,p in outgoing.window)
        incoming=self.service.begin_incoming(outgoing,first,True,prior)
        second=Observation(13.39,13.4,track(duration_ms=20000,current_time_s=.01))
        outgoing.observe(second);incoming.observe(second)
        self.assertIsNotNone(outgoing.end_pair)
        self.assertIsNone(incoming.failure)
        self.assertEqual(incoming.identity.track_id,'catalog-1')
        self.assertIs(incoming.start_pair[1],first)
        self.assertIs(outgoing.end_pair[1],first)
        self.assertTrue(outgoing.window);self.assertTrue(incoming.window)

    def test_blocked_analyzer_and_next_acquisition_have_independent_pcm_ownership(self):
        from concurrent.futures import ThreadPoolExecutor
        entered=threading.Event();release=threading.Event()
        original=self.service.analyzer
        def slow(*args,**kwargs):
            entered.set();release.wait(3)
            return original(*args,**kwargs)
        self.service.analyzer=slow
        first=completed()
        with ThreadPoolExecutor(max_workers=1) as worker:
            future=self.service.finish_take(first,None,worker)
            try:
                self.assertTrue(entered.wait(2))
                second=Readiness().prepared()
                before=Observation(13.19,13.2,track(state='paused',duration_ms=20000))
                second.wait_observation(before)
                self.service.consider(second,Observation(13.29,13.3,track(duration_ms=20000)),True,True,before)
                self.assertIsNotNone(second.identity);self.assertTrue(second.window)
                self.assertFalse(future.done())
            finally:release.set()
            self.assertIn('published_path',future.result(timeout=3))
            self.assertFalse(first.window);self.assertTrue(second.window)

    def test_invalid_numeric_evidence_cannot_stop_the_next_valid_generation(self):
        take=completed();take.fail('metadata_missing_or_invalid')
        take.events.append(dict(kind='invalid_metadata',raw_position_s=float('nan')))
        self.service._record(self.service._generate(take))
        json.dumps(self.service.evidence(),allow_nan=False)
        self.assertEqual(self.service.records[-1]['events'][-1]['raw_position_s'],{'raw_nonfinite':'nan'})
        following=self.service._generate(completed())
        self.assertIn('published_path',following);self.assertTrue(following['pcm_released'])


class Readiness(unittest.TestCase):
    def prepared(self):
        e=ReadyAcquisition(max_song_s=300)
        for i in range(340):
            e.ingest(ProcessAudioPacket(array('f',[.1])*480,ProcessSource('ready',10,123),
                100_000_000+i*100000,0,0,10+i*.01+.012))
        return e
    def test_idle_other_recording_to_playing_zero_uses_real_preroll(self):
        e=self.prepared()
        e.wait_observation(Observation(13.19,13.2,track(track_id='old',state='stopped',duration_ms=20000)))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000)))
        self.assertIsNone(e.failure);self.assertEqual(e.identity.track_id,'catalog-1')
        self.assertIn('idle-zero',e.start_kind)
    def test_missing_opening_is_rejected_even_with_valid_identity(self):
        e=self.prepared();e.window.clear();e.pcm_bytes=0
        e.wait_observation(Observation(13.19,13.2,track(state='paused',duration_ms=20000)))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000)))
        self.assertEqual(e.failure,'no_audio_preroll')
    def test_natural_end_or_distinct_recording_zero_can_start_a_fresh_take(self):
        for final,accepted in ((19.6,True),(4.,True)):
            e=self.prepared()
            for i,position in enumerate((final-3,final-2,final-1,final)):
                stamp=10.2+i
                e.wait_observation(Observation(stamp-.01,stamp,track(track_id='old',duration_ms=20000,current_time_s=position)))
            e.observe(Observation(13.29,13.3,track(duration_ms=20000)))
            self.assertEqual(e.failure is None,accepted)
    def test_same_recording_seek_to_zero_is_not_a_new_recording(self):
        e=self.prepared()
        e.wait_observation(Observation(13.19,13.2,track(duration_ms=20000,current_time_s=19.9)))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000)))
        self.assertIsNotNone(e.failure)
    def test_stale_incoming_counter_is_unassigned_until_real_zero_and_confirmation(self):
        e=self.prepared();prior=Observation(13.19,13.2,track(track_id='old',duration_ms=20000,current_time_s=3.))
        e.wait_observation(prior)
        e.observe(Observation(13.29,13.3,track(duration_ms=20000,current_time_s=4.066)))
        self.assertIsNone(e.identity)
        e.observe(Observation(13.49,13.5,track(duration_ms=20000,current_time_s=0.)))
        self.assertIsNone(e.identity)
        e.observe(Observation(13.59,13.6,track(duration_ms=20000,current_time_s=0.)))
        self.assertIsNone(e.failure);self.assertIs(e.start_pair[0],prior)
        self.assertEqual(e.start_pair[1].track.current_time_s,0.)
    def test_new_recording_without_observed_zero_remains_ineligible(self):
        e=self.prepared()
        e.wait_observation(Observation(13.19,13.2,track(track_id='old',duration_ms=20000,current_time_s=3.)))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000,current_time_s=4.)))
        e.tick(15.31)
        self.assertEqual(e.failure,'incoming_zero_not_observed');self.assertIsNone(e.identity)
    def test_crossfade_still_rejects_an_otherwise_ready_zero_start(self):
        e=self.prepared()
        e.wait_observation(Observation(13.19,13.2,track(track_id='old',state='stopped',duration_ms=20000)))
        e.source_event(13.21,dict(type='playbackStatus.transitionStarted',data=dict(mode='crossfade',to='catalog-1',**{'from':'old'})))
        e.observe(Observation(13.29,13.3,track(duration_ms=20000)))
        self.assertEqual(e.failure,'candidate_participated_in_overlapping_transition')
    def at_end(self):
        e=ReadyAcquisition(max_song_s=300)
        source=ProcessSource('end',10,123)
        def fill(start,end):
            for i in range(start,end):e.ingest(ProcessAudioPacket(array('f',[.1])*480,source,100_000_000+i*100000,0,0,10+i*.01+.012))
        fill(0,120)
        e.observe(Observation(11.09,11.1,track(duration_ms=20000,state='paused')))
        e.observe(Observation(11.19,11.2,track(duration_ms=20000)))
        fill(120,2500)
        for i in range(1,21):
            e.observe(Observation(11.19+i,11.2+i,track(duration_ms=20000,current_time_s=float(i))))
        return e
    def next_obs(self,stamp,position=20.,state='paused',identity='next'):
        return Observation(stamp-.01,stamp,track(track_id=identity,title=identity,duration_ms=30000,current_time_s=position,state=state))
    def test_exact_paused_stale_counter_can_wait_for_two_real_zero_observations(self):
        e=self.at_end();first=self.next_obs(31.3);e.observe(first)
        for stamp in (31.6,32.,32.5,33.,34.):e.observe(self.next_obs(stamp));e.tick(stamp)
        self.assertIsNone(e.failure);self.assertEqual(e.handoff_wait_limit_s(),5.)
        e.observe(self.next_obs(34.05,20.,state='playing'))
        self.assertIsNone(e.failure);self.assertIsNone(e.end_pair)
        e.observe(self.next_obs(34.1,0.));self.assertIsNone(e.end_pair)
        e.observe(self.next_obs(34.2,0.));e.tick(34.3)
        self.assertTrue(e.done);self.assertIsNone(e.failure)
        self.assertIs(e.end_pair[1],first)
    def test_stale_wait_still_rejects_changed_playing_and_timed_out_metadata(self):
        for obs,reason in ((self.next_obs(32.,19.),'changed_stale_handoff_counter'),
                           (self.next_obs(32.,20.01,'playing'),'changed_stale_handoff_counter'),
                           (self.next_obs(32.,20.,identity='other'),'handoff_identity_or_metadata_changed')):
            e=self.at_end();e.observe(self.next_obs(31.3));e.observe(obs);self.assertEqual(e.failure,reason)
        e=self.at_end();e.observe(self.next_obs(31.3));e.tick(36.31)
        self.assertEqual(e.failure,'next_track_metadata_did_not_stabilize')


class Events:
    failure=None
    def __init__(self):self.items=queue.Queue()
    def start(self):pass
    def stop(self):return True


class Captures:
    count=0
    def __init__(self,*args):
        self.items=queue.Queue();self.failure=None;self.closed=False;Captures.count+=1
    def start(self):pass
    def stop(self):self.closed=True;return True
    def evidence(self):return dict(mock=True,closed=self.closed)


class CaptureOwnership(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();root=Path(self.temp.name)
        self.cache=ProvisionalCache(root/'approximate-v1');Captures.count=0;self.capture=None
        def factory(*args):self.capture=Captures();return self.capture
        self.service=AutomaticGeneration(self.cache,evidence_dir=root/'receipts',capture_factory=factory,
            events_factory=Events,root_selector=lambda:None,domain_check=lambda:None,analyzer=fake_analyzer)
        self.service.start()
        self.wait(lambda:self.service.ready)
    def tearDown(self):
        self.assertTrue(self.service.stop());self.temp.cleanup()
    def wait(self,predicate):
        end=time.perf_counter()+2
        while not predicate():
            self.assertLess(time.perf_counter(),end)
            time.sleep(.002)
    def packet(self,index):
        return ProcessAudioPacket(array('f',[.1])*480,ProcessSource('test-189',10,123),
            100_000_000+index*100000,0,0,time.perf_counter())
    def test_two_readers_share_exact_packets_and_one_native_capture(self):
        first=self.service.capture_subscription();second=self.service.capture_subscription()
        first.start();second.start();self.capture.items.put(self.packet(0))
        self.assertEqual(first.items.get(timeout=1).qpc_100ns,second.items.get(timeout=1).qpc_100ns)
        self.assertEqual(Captures.count,1)
        first.stop();self.assertFalse(self.capture.closed);second.stop()
    def test_waiting_ring_is_bounded_without_retaining_whole_songs(self):
        for i in range(900):self.capture.items.put(self.packet(i))
        self.wait(lambda:self.service.peak_pcm_bytes>0 and self.capture.items.empty())
        self.assertLessEqual(self.service.peak_pcm_bytes,3.03*48000*4)
    def test_qpc_gap_retires_the_epoch_and_invalidates_readers(self):
        reader=self.service.capture_subscription();reader.start()
        self.capture.items.put(self.packet(0));self.capture.items.put(self.packet(2))
        self.wait(lambda:self.service.failure is not None)
        self.assertEqual(self.service.failure,'qpc_gap_or_overlap');self.assertIsNotNone(reader.failure)
        self.assertTrue(self.capture.closed);reader.stop()
    def test_metadata_overflow_is_bounded_and_fails_closed(self):
        stamp=time.perf_counter();obs=Observation(stamp,stamp,track())
        for _ in range(40):self.service.feed(obs,False)
        self.assertLessEqual(self.service.metadata.qsize(),32)
        self.wait(lambda:bool(self.service.events))
    def test_in_progress_unknown_has_no_candidate(self):
        self.capture.items.put(self.packet(0))
        stamp=time.perf_counter();self.service.feed(Observation(stamp,stamp,track(current_time_s=5.)),True)
        time.sleep(.02);self.assertIsNone(self.service.active_identity)


class DiscoveryLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_slow_generation_does_not_block_verified_rendering_or_metadata(self):
        import asyncio
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);cache=ProvisionalCache(root/'approximate-v1')
            started=threading.Event();release=threading.Event()
            def slow(*args,**kwargs):
                started.set()
                if not release.wait(3):raise RuntimeError('mock analysis release timeout')
                return fake_analyzer(*args,**kwargs)
            service=AutomaticGeneration(cache,evidence_dir=root/'receipts',analyzer=slow)
            verified=ShowCache(root/'verified');verified._store_existing(show(),'authored')
            device=MockUnifiedLight('h6076','mock',short_name='h6076',sim_latency_ms=0)
            controller=UnifiedLightingController([device]);await controller.connect_all()
            runner=Autopilot(controller,verified,provisional_cache=cache)
            take=await asyncio.to_thread(completed)
            work=asyncio.create_task(asyncio.to_thread(service._generate,take))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait,2))
                for _ in range(5):runner.observe(track());await runner.render_step()
                self.assertEqual(runner.mode,'cached-concert');self.assertEqual(runner.show_starts,1)
                self.assertGreater(device.send_count,0);self.assertFalse(work.done())
            finally:
                release.set();await work;await controller.disconnect_all()
    async def test_large_phase_transfer_requires_identical_known_scene_and_same_cue(self):
        data=bundle()['timeline'];timeline=ChoreographyTimeline.from_dict(data)
        old=ContentClock(0,None,now=lambda:4.);target=ContentClock(0,None,now=lambda:5.12)
        player=ChoreographyPlayer(timeline,UnifiedLightingController([]),old)
        await player.step()
        colors,levels=timeline.reconstruct_scene_at(5.12)
        check=handoff_safety(player,target,colors,levels)
        self.assertTrue(check['safe']);self.assertTrue(check['large_phase_identical_scene'])
        shifted=dict(colors);shifted['h6076']=tuple(v+1 for v in colors['h6076'])
        self.assertEqual(handoff_safety(player,target,shifted,levels)['reason'],'large_clock_discontinuity')
        target.now=lambda:2.99
        self.assertEqual(handoff_safety(player,target,colors,levels)['reason'],'cue_cursor_would_change')
    async def test_stop_request_uses_normal_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);stop=root/'request';stop.write_text('stop')
            device=MockUnifiedLight('h6076','mock',short_name='h6076',sim_latency_ms=0)
            controller=UnifiedLightingController([device]);runner=Autopilot(controller,ShowCache(root/'verified'))
            await runner.run(duration=1,stop_file=stop)
            self.assertTrue(runner.closed);self.assertFalse(device.is_connected);self.assertEqual(device.last_brightness,20)
    async def test_publication_hot_swaps_into_current_song_without_replaying_past_cues(self):
        import asyncio
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);cache=ProvisionalCache(root/'approximate-v1')
            service=AutomaticGeneration(cache,evidence_dir=root/'receipts',analyzer=fake_analyzer)
            verified=ShowCache(root/'verified')
            device=MockUnifiedLight('h6076','mock',short_name='h6076',sim_latency_ms=0)
            controller=UnifiedLightingController([device]);await controller.connect_all()
            runner=Autopilot(controller,verified,provisional_cache=cache,automatic_generation=service)
            runner.observe(track(duration_ms=20000,current_time_s=4.));await runner.render_step()
            self.assertEqual(runner.mode,'album-art-ambient')
            result=await asyncio.to_thread(service._generate,completed())
            await asyncio.to_thread(cache.admit_path,result['published_path'])
            # Returning to / staying on the track while generation finishes adopts the show live.
            now=time.perf_counter()
            runner.observe(track(duration_ms=20000,current_time_s=5.), now=now)
            self.assertEqual(runner.mode,'provisional-startup')
            # First render starts smooth 0.6s crossfade; after 0.7s player starts cleanly at 5s.
            await runner.render_step(now)
            await runner.render_step(now+0.7)
            self.assertIsNotNone(runner.player)
            self.assertEqual(runner.show_starts,1)
            await controller.disconnect_all()


class Cancellation(unittest.TestCase):
    def test_cancel_closes_job_before_waiting_on_child_pipes(self):
        import subprocess
        cancelled=threading.Event();order=[]
        class Process:
            returncode=None
            _handle=123
            def poll(self):return self.returncode
            def communicate(self,input=None,timeout=None):
                if input is not None:
                    cancelled.set();raise subprocess.TimeoutExpired('mock',.2)
                order.append('pipes_joined');return b'',b''
            def kill(self):order.append('kill');self.returncode=-9
        process=Process()
        class Kernel:
            def CloseHandle(self,handle):order.append('job_closed');process.returncode=-9
        with (
            patch('roomsync.approximate_generation._resolve_ml_python', return_value=Path(__file__)),
            patch('roomsync.approximate_generation.subprocess.Popen', return_value=process),
            patch('roomsync.approximate_generation.analysis_job', return_value=(Kernel(), 1)),
        ):
            with self.assertRaisesRegex(RuntimeError,'analysis_cancelled'):
                supervised_analysis(array('f',[.1])*480,{}, {},cancel_event=cancelled)
        self.assertEqual(order,['job_closed','pipes_joined'])


class CacheCompactionAndBounds(unittest.TestCase):
    def test_provisional_cache_allows_more_than_48_songs_and_24mb_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ProvisionalCache(Path(directory) / 'approximate-v1')
            self.assertGreaterEqual(cache.max_count, 512)
            self.assertGreaterEqual(cache.max_bytes, 256 * 1024 * 1024)
            service = AutomaticGeneration(cache, evidence_dir=Path(directory) / 'receipts')
            cache.namespace_count = 48
            cache.namespace_bytes = 25 * 1024 * 1024
            self.assertFalse(service._cache_full())


if __name__=='__main__':unittest.main()
