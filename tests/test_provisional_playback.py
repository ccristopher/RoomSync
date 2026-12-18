"""Deterministic provisional playback lifecycle, exact-cache, and in-place handoff controls."""
import asyncio
from array import array
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import queue
import tempfile
import time
import unittest
from unittest.mock import patch

from roomsync.autopilot import Autopilot
from roomsync.autopilot_cache import ShowCache, TrackIdentity, digest
from roomsync.approximate_generation import store_bundle
from roomsync.approximate_alignment import fingerprint, RATE
from roomsync.provisional_playback import ProvisionalCache, ProvisionalSession, handoff_safety
from roomsync.live_content_sync import ContentClock
from roomsync.supervised_acquisition import Observation
from roomsync.choreography import ChoreographyTimeline, ChoreographyPlayer
from roomsync.process_continuity import ProcessSource, ProcessAudioPacket
from roomsync.unified import MockUnifiedLight, UnifiedLightingController
from tests.test_autopilot_cache import track, show
from tests.test_fast_content_sync import authored


def bundle():
    identity=asdict(TrackIdentity.from_track(track(duration_ms=20000)))
    provenance=dict(schema='approximate-boundary-v1',experimental=True,
        independently_certified_complete_song=False,absolute_boundary_error_bound_s=None,
        selected_frames=20*RATE,first_selected_sample_qpc_s=100.,
        crop_start_frame_in_window=0,method='authored test input, no real capture claim')
    data=show(); data.update(duration_s=20.,version='5.0')
    for cue in data['cues']:
        cue['devices']={k:deepcopy(cue['devices']['h6076']) for k in ('h6076','h617a','zengge')}
    data['metadata'].update(experimental=True,diagnostic_partial=True,executed_director_path='v5',
        timing_quality='estimated-unverified',approximate_acquisition=provenance,
        input_integrity=dict(full_song_suitable=False,alignment=provenance))
    entry=dict(identity=identity,provenance=provenance,timeline=data,
               fingerprint=fingerprint(authored(20,188)))
    return entry


class Discovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.entry=bundle()
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.directory=Path(self.temp.name)/'approximate-v1'
        e=self.entry
        self.path=store_bundle(e['identity'],e['timeline'],e['fingerprint'],e['provenance'],self.directory)
        self.identity=TrackIdentity(**e['identity'])
    def tearDown(self): self.temp.cleanup()
    def test_exact_read_only_discovery_and_no_verified_promotion(self):
        before=self.path.read_bytes(); cache=ProvisionalCache(self.directory)
        self.assertIsNotNone(cache.get(self.identity)); self.assertEqual(before,self.path.read_bytes())
        verified=ShowCache(Path(self.temp.name)/'verified')
        verified.import_existing([self.directory]); self.assertIsNone(verified.get(self.identity))
        for change in (dict(track_id='other'),dict(title='Song live'),dict(album='deluxe'),dict(duration_ms=20001)):
            self.assertIsNone(cache.get(replace(self.identity,**change)))
    def test_duration_exception_is_full_identity_exact_and_logged_separately(self):
        exception=dict(reference_identity=asdict(self.identity),observed_duration_ms=20048)
        cache=ProvisionalCache(self.directory,[exception]); observed=replace(self.identity,duration_ms=20048)
        result=cache.get(observed); self.assertEqual(result['identity']['duration_ms'],20000)
        self.assertIsNone(cache.get(replace(observed,duration_ms=20049)))
        self.assertIsNone(cache.get(replace(observed,album='other')))
        for invalid in (dict(reference_identity=asdict(self.identity),observed_duration_ms=20101),
                        dict(track_id='catalog-1',observed_duration_ms=20048)):
            with self.assertRaises((ValueError,TypeError)): ProvisionalCache(self.directory,[invalid])
    def test_all_bundle_contracts_fail_closed_even_with_recomputed_checksums(self):
        original=json.loads(self.path.read_text())
        changes=[lambda b:b.update(engine='other'),lambda b:b.update(schema='other'),
            lambda b:b.update(experimental=False),lambda b:b.update(independently_certified_complete_song=True),
            lambda b:b['timeline'].update(version='99.0'),lambda b:b['timeline'].update(cues=[]),
            lambda b:b['timeline']['metadata'].update(executed_director_path='v8'),
            lambda b:b['identity'].update(track_id='other'),
            lambda b:b['provenance'].update(experimental=False),
            lambda b:b['provenance'].update(absolute_boundary_error_bound_s=0),
            lambda b:b['fingerprint'].update(words=[]),lambda b:b['fingerprint'].update(bits=32),
            lambda b:b['fingerprint']['words'].__setitem__(0,-1),
            lambda b:b['timeline']['metadata']['input_integrity'].update(alignment={})]
        for change in changes:
            entry=deepcopy(original); change(entry)
            entry['timeline_sha256']=digest(entry['timeline']); entry.pop('bundle_sha256')
            entry['bundle_sha256']=digest(entry); self.path.write_text(json.dumps(entry))
            cache=ProvisionalCache(self.directory)
            self.assertIsNone(cache.get(self.identity)); self.assertEqual(len(cache.rejected),1)
    def test_corrupt_checksum_missing_fingerprint_and_duplicate_are_rejected(self):
        original=self.path.read_bytes(); data=json.loads(original); data['fingerprint']['words'][0]^=1
        self.path.write_text(json.dumps(data)); self.assertFalse(ProvisionalCache(self.directory).entries)
        data=json.loads(original); data.pop('fingerprint'); data.pop('bundle_sha256'); data['bundle_sha256']=digest(data)
        self.path.write_text(json.dumps(data)); self.assertFalse(ProvisionalCache(self.directory).entries)
        self.path.write_bytes(original); (self.directory/'duplicate.json').write_bytes(original)
        cache=ProvisionalCache(self.directory); self.assertIsNone(cache.get(self.identity))
    def test_no_per_notification_scans_or_generation(self):
        cache=ProvisionalCache(self.directory)
        with patch('roomsync.provisional_playback.load_bundle',side_effect=AssertionError('rescan')):
            for _ in range(100): self.assertIsNotNone(cache.get(self.identity))
        with self.assertRaises(ValueError): ProvisionalCache(self.directory.parent)


class FakeSession:
    live=0; peak=0; instances=[]
    def __init__(self,bundle,observation):
        self.bundle=bundle; self.clock=None; self.reason=None; self.valid=True
        self.report={}; self.observation=observation; self.stopped=False
        self.__class__.instances.append(self)
    @property
    def active(self): return self.valid and self.clock is not None
    def feed(self,obs): self.observation=obs
    def start(self):
        self.__class__.live+=1; self.__class__.peak=max(self.live,self.peak)
    def revoke(self,reason):
        self.reason=reason; self.valid=False
        if self.clock: self.clock.revoked=True
    def stop(self):
        time.sleep(.005)
        if not self.stopped: self.__class__.live-=1
        self.stopped=True; self.report.update(native_joined=True,events_joined=True); return True
    def evidence(self): return dict(self.report,reason=self.reason,session_worker_joined=self.stopped)
    def lock(self,position,now):
        self.clock=ContentClock(now-position,self.observation.track,now=lambda:now)
        self.report['lock']=dict(acquired_perf_s=now,origin_qpc_s=now-position)


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls): cls.entry=bundle()
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory(); path=Path(self.temp.name)
        self.cache=ShowCache(path/'verified'); self.cache._store_existing(show(),'test')
        self.entry=deepcopy(self.entry)
        self.entry['identity']['track_id']='provisional'
        self.entry['timeline']['metadata']['track_id']='provisional'
        class Index:
            def get(_,identity): return self.entry if identity and identity.track_id=='provisional' else None
        self.index=Index()
        self.devices=[MockUnifiedLight(k,'mock',short_name=k,sim_latency_ms=0) for k in ('h6076','h617a','zengge')]
        self.controller=UnifiedLightingController(self.devices); await self.controller.connect_all()
        FakeSession.live=FakeSession.peak=0; FakeSession.instances=[]
        self.runner=Autopilot(self.controller,self.cache,provisional_cache=self.index,session_factory=FakeSession)
        self.task=asyncio.create_task(self.runner.content_worker())
    async def asyncTearDown(self):
        self.runner.closed=True; self.task.cancel(); await asyncio.gather(self.task,return_exceptions=True)
        await self.controller.disconnect_all(); self.temp.cleanup()
    async def observe(self,**kw):
        self.runner.observe(track(**kw))
        deadline=time.perf_counter()+2
        while True:
            desired=self.runner.desired_content_key()
            ready=(self.runner.content_session is not None and self.runner.content_key==desired) if desired else self.runner.content_session is None
            if ready:
                break
            self.assertLess(time.perf_counter(),deadline,'simulated content owner failed to reach the requested lifecycle state')
            await asyncio.sleep(.001)
        await self.runner.render_step()
    async def test_verified_precedence_default_off_and_immediate_start_before_lock(self):
        await self.observe(); self.assertEqual(self.runner.mode,'cached-concert'); self.assertFalse(FakeSession.instances)
        await self.observe(track_id='provisional',duration_ms=20000)
        self.assertEqual(self.runner.mode,'provisional-startup'); self.assertIs(self.runner.player.clock,self.runner.clock)
        self.assertIsNotNone(self.runner.player); self.assertEqual(self.runner.player._last_cue_idx,0)
        self.assertEqual(self.devices[0].last_color,(100,50,20))
        default=Autopilot(self.controller,self.cache); default.observe(track(track_id='provisional'))
        await default.render_step(); self.assertEqual(default.mode,'album-art-ambient')
    async def test_same_player_handoff_no_duplicate_or_skipped_cue(self):
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        player=self.runner.player; session=self.runner.content_session; now=time.perf_counter()
        session.lock(player.clock.current_time()+.03,now)
        await self.runner.render_step(now)
        self.assertIs(player,self.runner.player); self.assertIs(player.clock,session.clock)
        handoff=session.report['handoff']; self.assertEqual(handoff['consumed_cue_idx'],handoff['reconstructed_cue_idx'])
        self.assertLessEqual(handoff['maximum_color_channel_step'],24)
        self.assertEqual(len({r['cue_song_s'] for r in self.runner.cue_callbacks}),len(self.runner.cue_callbacks))
        self.assertEqual(self.runner.show_starts,1)
    async def test_close_clocks_keep_live_strip_scene_without_seek(self):
        self.runner.disconnected_fixtures.update(('h6076','zengge'))
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        player=self.runner.player
        session=self.runner.content_session
        self.runner.scene_colors['h617a']=(255,0,0)
        now=time.perf_counter()
        session.lock(player.clock.current_time()+.055,now)
        with patch.object(player,'_handle_seek',side_effect=AssertionError('would erase live scene')):
            await self.runner.render_step(now)
            await self.runner.render_step(now+.05)
        self.assertTrue(session.report['handoff']['continuous'])
        self.assertEqual(session.report['handoff_check']['reason'],'large_scene_discontinuity')
        self.assertIs(player.clock,session.clock)
        self.assertEqual(self.runner.scene_colors['h617a'],(255,0,0))
        self.assertFalse(self.runner.cue_callbacks)

    async def test_joining_mid_song_reconstructs_without_past_callbacks(self):
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        self.assertEqual(self.runner.player._last_cue_idx,1)
        self.assertEqual(list(self.runner.cue_callbacks),[])
        self.assertEqual(self.devices[0].last_color,(20,50,100))
    async def test_backward_across_consumed_cue_waits_and_does_not_replay(self):
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=3.1)
        player=self.runner.player; session=self.runner.content_session; now=time.perf_counter(); session.lock(2.9,now)
        await self.runner.render_step(now)
        self.assertIs(player.clock,self.runner.clock)
        self.assertEqual(session.report['handoff_check']['reason'],'cue_cursor_would_change')
        self.assertNotIn('handoff',session.report)
    async def test_persistent_cider_lag_fades_to_audio_without_replaying_cues(self):
        self.runner.disconnected_fixtures.update(('h6076','zengge'))
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=2.)
        session=self.runner.content_session
        now=time.perf_counter()
        session.lock(3.2,now)
        session.report['lock']['acquired_perf_s']=now-11
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)
        self.assertTrue(session.active)
        await self.runner.render_step(now+.05)
        await self.runner.render_step(now+.35)
        self.assertIsNone(self.runner.player)
        await self.runner.render_step(now+.7)
        self.assertIs(self.runner.player.clock,session.clock)
        self.assertEqual(self.devices[1].last_color,(20,50,100))
        self.assertFalse(self.runner.cue_callbacks)

    async def test_unsafe_handoff_fails_to_ambient_instead_of_forcing_jump(self):
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        session=self.runner.content_session; now=time.perf_counter(); session.lock(7.,now)
        session.report['lock']['acquired_perf_s']=now-11
        await self.runner.render_step(now); await self.runner.render_step(now+.01)
        self.assertEqual(self.runner.mode,'album-art-ambient'); self.assertIsNone(self.runner.player)
        self.assertEqual(session.reason,'unsafe_timing_handoff')
    async def test_verified_provisional_unknown_verified_and_no_capture_overlap(self):
        for ident in ('catalog-1','provisional','unknown','catalog-1','provisional','unknown'):
            await self.observe(track_id=ident,duration_ms=20000 if ident=='provisional' else 10000)
        self.assertEqual(FakeSession.peak,1); self.assertEqual(FakeSession.live,0)
    async def test_duplicates_do_not_restart_then_pause_resume_retire_and_reacquire(self):
        await self.observe(track_id='provisional',duration_ms=20000)
        first=self.runner.content_session; player=self.runner.player
        for _ in range(8): await self.observe(track_id='provisional',duration_ms=20000)
        self.assertIs(first,self.runner.content_session); self.assertIs(player,self.runner.player)
        await self.observe(track_id='provisional',duration_ms=20000,state='paused')
        self.assertTrue(first.stopped); self.assertIsNone(self.runner.player)
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=2.)
        self.assertIsNot(first,self.runner.content_session); self.assertEqual(FakeSession.peak,1)
    async def test_seek_restart_and_skip_close_old_capture(self):
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        now=time.perf_counter(); self.runner.content_session.lock(self.runner.clock.current_time()+.02,now)
        await self.runner.render_step(now)
        self.assertIs(self.runner.player.clock,self.runner.content_session.clock)
        for position in (10.,0.):
            previous=self.runner.content_session
            old_player=self.runner.player
            await self.observe(track_id='provisional',duration_ms=20000,current_time_s=position)
            self.assertTrue(previous.stopped); self.assertIsNot(previous,self.runner.content_session)
            self.assertIsNot(self.runner.player,old_player)
            self.assertIs(self.runner.player.clock,self.runner.clock)
        self.assertEqual(FakeSession.peak,1)
    async def test_capture_or_confidence_failure_is_latched_until_new_lifecycle(self):
        await self.observe(track_id='provisional',duration_ms=20000)
        previous=self.runner.content_session; previous.revoke('native_failure')
        for _ in range(5): await self.observe(track_id='provisional',duration_ms=20000)
        self.assertIs(previous,self.runner.content_session); self.assertEqual(self.runner.mode,'album-art-ambient')
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=8.)
        self.assertTrue(previous.stopped); self.assertIsNot(previous,self.runner.content_session)
    async def test_disconnection_and_duration_change_revoke_immediately(self):
        await self.observe(track_id='provisional',duration_ms=20000)
        first=self.runner.content_session; self.runner.observe(None)
        self.assertFalse(first.valid); await self.runner.render_step(); self.assertIsNone(self.runner.player)
        await asyncio.sleep(.03); self.assertTrue(first.stopped)
    async def test_stale_lease_cannot_dispatch_after_sync_loss_and_fixture_recovers(self):
        await self.observe(track_id='provisional',duration_ms=20000)
        self.runner.content_session.revoke('held_out_rejected')
        result=await self.runner.lease.set_colors({'h6076':(255,255,255)})
        self.assertFalse(result[0].success)
        await self.runner.render_step(); self.assertEqual(self.runner.mode,'album-art-ambient')
        original=self.devices[0].set_color_mask
        async def fail(*args): raise OSError('absent')
        self.devices[0].set_color_mask=fail
        await self.runner.render_step(time.perf_counter()+1)
        self.assertGreater(self.runner.hardware_failures,0)
        self.devices[0].set_color_mask=original
        await self.runner.render_step(time.perf_counter()+2)
        self.assertTrue(self.devices[0].send_count>0)
    async def test_ambient_startup_option_waits_for_lock(self):
        self.runner.provisional_startup='ambient'
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        self.assertIsNone(self.runner.player); self.assertEqual(self.runner.mode,'album-art-ambient')
        now=time.perf_counter(); self.runner.content_session.lock(4.,now)
        await self.runner.render_step(now); self.assertIsNone(self.runner.player)
        await self.runner.render_step(now+.7); self.assertIsNotNone(self.runner.player)
        self.assertIs(self.runner.player.clock,self.runner.content_session.clock)


class HandoffGates(unittest.IsolatedAsyncioTestCase):
    async def test_active_effect_color_and_large_time_change_are_not_forced(self):
        controller=UnifiedLightingController([]); timeline=ChoreographyTimeline.from_dict(show())
        old=ContentClock(0,None,now=lambda:4.); new=ContentClock(0,None,now=lambda:4.03)
        player=ChoreographyPlayer(timeline,controller,old); await player.step()
        colors,levels=timeline.reconstruct_scene_at(4.03)
        self.assertTrue(handoff_safety(player,new,colors,levels)['safe'])
        player._active_effects.append(object())
        self.assertEqual(handoff_safety(player,new,{}, {})['reason'],'dramatic_overlay_active')
        player._active_effects.clear()
        self.assertEqual(handoff_safety(player,new,dict(colors,h6076=(255,255,255)),levels)['reason'],'large_scene_discontinuity')
        new.now=lambda:5.
        self.assertEqual(handoff_safety(player,new,{}, {})['reason'],'large_clock_discontinuity')


class WorkerCleanup(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.entry=bundle()
    def session(self,**kw):
        entry=dict(self.entry,bundle_sha256='authored',timeline_sha256='authored')
        now=time.perf_counter(); obs=Observation(now,now,track(duration_ms=20000))
        return ProvisionalSession(entry,obs,domain_check=lambda:{'simulated':True},root_selector=lambda:None,**kw)
    def test_native_start_failure_stops_events_joins_and_releases_pcm(self):
        class Events:
            failure=None; items=queue.Queue()
            def start(self): pass
            def stop(self): self.joined=True; return True
        class Capture:
            failure='capture_failed'
            def __init__(self,*a): pass
            def start(self): raise RuntimeError(self.failure)
            def stop(self): return True
            def evidence(self): return {}
        session=self.session(events_factory=Events,capture_factory=Capture)
        session.start(); self.assertTrue(session.finished.wait(2)); self.assertTrue(session.stop())
        self.assertEqual(session.reason,'capture_failed'); self.assertTrue(session.report['events_joined'])
        self.assertTrue(session.report['pcm_released']); self.assertFalse(session.valid)
    def test_source_mode_event_revokes_and_joins_every_owner(self):
        class Events:
            failure=None
            def __init__(self):
                self.items=queue.Queue(); self.items.put((time.perf_counter(),dict(type='audioStatus.mode')))
            def start(self): pass
            def stop(self): return True
        class Capture:
            failure=None
            def __init__(self,*a): self.items=queue.Queue()
            def start(self): pass
            def stop(self): return True
            def evidence(self): return {}
        session=self.session(events_factory=Events,capture_factory=Capture)
        session.start(); self.assertTrue(session.finished.wait(2)); self.assertTrue(session.stop())
        self.assertTrue(session.reason.startswith('source_or_transition_event:'))
        self.assertTrue(session.report['native_joined']); self.assertTrue(session.report['events_joined'])
    def test_native_gap_is_not_repaired_and_cannot_lock(self):
        class Events:
            failure=None
            def __init__(self): self.items=queue.Queue()
            def start(self): pass
            def stop(self): return True
        class Capture:
            failure=None
            def __init__(self,*a):
                self.items=queue.Queue(); source=ProcessSource('authored-gap',10,123)
                now=time.perf_counter()
                for delta in (0,200000):
                    self.items.put(ProcessAudioPacket(array('f',[.1])*480,source,round(now*1e7)+delta,0,0,now))
            def start(self): pass
            def stop(self): return True
            def evidence(self): return {}
        session=self.session(events_factory=Events,capture_factory=Capture)
        session.start(); self.assertTrue(session.finished.wait(2)); self.assertTrue(session.stop())
        self.assertEqual(session.reason,'qpc_gap_or_overlap'); self.assertIsNone(session.clock)
        self.assertTrue(session.report['pcm_released'])
    def test_bounded_metadata_queue_fails_closed(self):
        session=self.session(); now=time.perf_counter()
        for _ in range(20): session.feed(Observation(now,now,track(duration_ms=20000)))
        self.assertEqual(session.reason,'metadata_queue_overflow')
        self.assertLessEqual(session.observations.qsize(),16)
    def test_slow_event_setup_does_not_spend_the_first_packet_deadline(self):
        class Events:
            failure=None
            def __init__(self): self.items=queue.Queue()
            def start(self): time.sleep(.55)
            def stop(self): return True
        class Capture:
            failure=None
            def __init__(self,*a): self.items=queue.Queue()
            def start(self): pass
            def stop(self): return True
            def evidence(self): return {}
        session=self.session(events_factory=Events,capture_factory=Capture)
        session.start()
        # One metadata owner continues supplying valid observations during setup.
        for _ in range(7):
            now=time.perf_counter(); session.feed(Observation(now,now,track(duration_ms=20000)))
            time.sleep(.1)
        self.assertIsNone(session.reason)
        self.assertTrue(session.stop()); self.assertTrue(session.report['native_joined'])
    def test_metadata_rate_identity_seek_and_pause_revoke_without_native_start(self):
        for values,rate in ((dict(state='paused'),1),(dict(track_id='other'),1),({},2),
                            (dict(current_time_s=10),1)):
            session=self.session(); now=time.perf_counter()
            problem=session.feed(Observation(now,now,track(duration_ms=20000,**values),rate=rate))
            self.assertIsNotNone(problem); self.assertFalse(session.valid)
    def test_actual_authored_fingerprint_worker_locks_and_stops(self):
        class Events:
            failure=None
            def __init__(self): self.items=queue.Queue()
            def start(self): pass
            def stop(self): return True
        first=time.perf_counter()-3.3
        samples=authored(5,188)[2400:2400+4*RATE]
        source=ProcessSource('authored',10,123)
        class Capture:
            failure=None
            def __init__(self,*a):
                self.items=queue.Queue(); self.items.put(ProcessAudioPacket(array('f',samples),source,round(first*1e7),0,0,time.perf_counter()))
            def start(self): pass
            def stop(self): return True
            def evidence(self): return {'simulated':True}
        entry=dict(self.entry,bundle_sha256='authored',timeline_sha256='authored')
        obs=Observation(first,first,track(duration_ms=20000,current_time_s=.05))
        session=ProvisionalSession(entry,obs,domain_check=lambda:{},root_selector=lambda:None,
            events_factory=Events,capture_factory=Capture)
        for i in range(1,15):
            stamp=first+i*3.3/14
            session.feed(Observation(stamp,stamp,track(duration_ms=20000,current_time_s=stamp-first+.05)))
        session.start()
        deadline=time.perf_counter()+1
        while not session.clock and not session.finished.is_set() and time.perf_counter()<deadline: time.sleep(.005)
        self.assertIsNotNone(session.clock,session.evidence()); self.assertEqual(session.report['lock']['span_words'],150)
        self.assertTrue(session.stop()); self.assertTrue(session.report['pcm_released'])
        self.assertLessEqual(session.report['max_outstanding_match_jobs'],2)
        self.assertEqual(len(session.rows),2)


if __name__=='__main__': unittest.main()
