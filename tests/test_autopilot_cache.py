"""Deterministic Autopilot simulations. No Cider, audio hardware or BLE access."""
import asyncio
from dataclasses import replace
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

from roomsync.ambient import AmbientScene, FALLBACK, PaletteLoader, extract_palette
from roomsync.autopilot import Autopilot, InstanceLock, automatic_acquisition_allowed
from roomsync.autopilot_cache import ShowCache, TrackIdentity, digest
from roomsync.choreography import ChoreographyPlayer, CiderTimelineClock
from roomsync.audio_diagnose import AudioPacket
from roomsync.capture_timeline import SampleTimeline
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.cider import CiderTrack
from roomsync.process_loopback import Process, ProcessLoopbackCapture, select_cider_audio, select_cider_tree
from roomsync.unified import MockUnifiedLight, UnifiedLightingController


def track(**kwargs):
    data=dict(track_id='catalog-1',title='Song',artist='Artist',album='Album',
              duration_ms=10000,current_time_s=0.,state='playing')
    return CiderTrack(**dict(data,**kwargs))


def show():
    return dict(title='Song',artist='Artist',duration_s=10.,version='8.0',
        metadata=dict(track_id='catalog-1',album='Album',diagnostic_partial=False,
                      input_integrity=dict(full_song_suitable=True,coverage_pct=100.,alignment=dict(method="test QPC"))),
        cues=[dict(time_s=0,label='intro',devices={'h6076':dict(color=[100,50,20],brightness=25)},transition_s=0),
              dict(time_s=3,label='later',devices={'h6076':dict(color=[20,50,100],brightness=30)},transition_s=0)])


def image_bytes(colors):
    from PIL import Image
    image=Image.new('RGB',(64,64))
    image.putdata([colors[i%len(colors)] for i in range(64*64)])
    stream=io.BytesIO(); image.save(stream,format='PNG'); return stream.getvalue()


class ProcessSelectionTests(unittest.TestCase):
    def setUp(self):
        self.root=Process(10,1,'Cider.exe','a')
        self.browser=Process(11,10,'msedgewebview2.exe','b')
        self.audio=Process(12,11,'msedgewebview2.exe','c',True)
        self.other=Process(20,1,'msedgewebview2.exe','d',True)
        self.rows=[self.root,self.browser,self.audio,self.other]

    def test_actual_renderer_descendant_selected_not_unrelated_webview(self):
        root,audio,tree=select_cider_audio(self.rows)
        self.assertEqual(audio,self.audio)
        self.assertEqual(root,self.root)
        self.assertNotIn(self.other,tree)

    def test_missing_multiple_hosts_rejected(self):
        for rows in ([],self.rows+[replace(self.root,pid=30)]):
            with self.assertRaises(RuntimeError): select_cider_tree(rows)

    def test_missing_multiple_audio_renderers_rejected(self):
        for rows in (self.rows[:2],self.rows+[replace(self.audio,pid=13)]):
            with self.assertRaises(RuntimeError): select_cider_audio(rows)

    def test_renderer_replacement_and_pid_reuse_change_lifetime_token(self):
        before=select_cider_audio(self.rows)[1]
        for replacement in (replace(self.audio,pid=13),replace(self.audio,created='new')):
            rows=[p for p in self.rows if p!=self.audio]+[replacement]
            self.assertNotEqual(select_cider_audio(rows)[1],before)

    def test_no_capture_source_can_enable_automatic_generation(self):
        self.assertFalse(automatic_acquisition_allowed())
        self.assertFalse(ProcessLoopbackCapture.approved_for_automatic_acquisition)

    def test_zero_positions_are_rejected_by_existing_continuity_validator(self):
        profile=SongFeatureProfile(duration_s=.02,sample_rate_hz=48000)
        completed=[]; mapper=SampleTimeline(profile,1.,lambda i,s:completed.append(i))
        mapper.ingest(AudioPacket([0.1]*480,0,1.))
        mapper.ingest(AudioPacket([0.1]*480,0,1.01))
        self.assertFalse(completed)
        self.assertIn('Duplicate or backward',profile.integrity['errors'][0])
        self.assertFalse(profile.validate_completeness().is_valid)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)
        self.cache=ShowCache(self.path/'cache')
        self.identity=TrackIdentity.from_track(track())

    def tearDown(self): self.temp.cleanup()

    def seed(self,data=None):
        return self.cache._store_existing(show() if data is None else data,'manual.json')

    def test_exact_show_persists_and_resolves_after_restart(self):
        self.assertTrue(self.seed())
        loaded=ShowCache(self.path/'cache').get(self.identity)
        self.assertEqual(loaded.to_dict()['cues'][1]['label'],'later')
        self.assertEqual(list((self.path/'cache').glob('*.tmp')),[])

    def test_never_matches_recordings_by_title(self):
        self.seed()
        for values in (dict(track_id='other'),dict(artist='Cover artist'),dict(album='Deluxe'),
                       dict(duration_ms=10001),dict(title='Song (Live)')):
            self.assertIsNone(self.cache.get(TrackIdentity.from_track(track(**values))))

    def test_pimple_exact_identity_duration_alias_preserves_validation(self):
        data=show()
        data.update(title='Pimple', artist='ILLIT', duration_s=160.048)
        data['metadata'].update(track_id='1772790102', album="I'LL LIKE YOU - EP")
        self.assertTrue(self.seed(data))
        canonical=TrackIdentity('1772790102','Pimple','ILLIT',"I'LL LIKE YOU - EP",160048)
        rounded=replace(canonical,duration_ms=160000)
        self.assertEqual(self.cache.get(canonical).to_dict(),self.cache.get(rounded).to_dict())
        for changes in (dict(track_id='other'),dict(title='Pimple (Live)'),
                        dict(artist='other'),dict(album='other'),dict(duration_ms=160001)):
            self.assertIsNone(self.cache.get(replace(rounded,**changes)))
        path=self.path/'cache'/(canonical.key+'.json')
        entry=json.loads(path.read_text()); entry['timeline_sha256']='bad'
        path.write_text(json.dumps(entry))
        self.assertIsNone(self.cache.get(canonical))
        self.assertIsNone(self.cache.get(rounded))

    def test_apple_cider_observed_identity_resolves_validated_show(self):
        data=show()
        data.update(title='Apple Cider',artist='beabadoobee',duration_s=178.966)
        data['metadata'].update(track_id='1459719086',album='Loveworm')
        self.assertTrue(self.seed(data))
        canonical=TrackIdentity('1459719086','Apple Cider','beabadoobee','Loveworm',178966)
        observed=replace(canonical,duration_ms=178918)
        self.assertEqual(self.cache.get(canonical).to_dict(),self.cache.get(observed).to_dict())
        for changes in (dict(track_id='other'),dict(title='Apple Cider (Live)'),
                        dict(artist='other'),dict(album='other'),dict(duration_ms=178917)):
            self.assertIsNone(self.cache.get(replace(observed,**changes)))
        path=self.path/'cache'/(canonical.key+'.json')
        entry=json.loads(path.read_text()); entry['timeline_sha256']='bad'
        path.write_text(json.dumps(entry))
        self.assertIsNone(self.cache.get(observed))

    def test_missing_strong_identity_stays_ambient(self):
        for values in (dict(track_id=None),dict(album=''),dict(duration_ms=None),dict(duration_ms=-1)):
            self.assertIsNone(TrackIdentity.from_track(track(**values)))

    def test_diagnostic_incomplete_unsupported_and_experimental_shows_rejected(self):
        for mutate in (lambda d:d.update(version='99.0'),
                       lambda d:d['metadata'].update(diagnostic_partial=True),
                       lambda d:d['metadata']['input_integrity'].update(full_song_suitable=False),
                       lambda d:d['metadata']['input_integrity'].update(coverage_pct=99.99),
                       lambda d:d['metadata'].update(verification=dict(experimental=True))):
            data=show(); mutate(data); self.assertFalse(self.seed(data))

    def test_corruption_wrong_engine_identity_and_hash_are_rejected(self):
        self.seed(); path=self.path/'cache'/(self.identity.key+'.json')
        original=json.loads(path.read_text())
        for key,value in (('engine','future-engine'),('schema',2),('timeline_sha256','bad'),('identity',{})):
            path.write_text(json.dumps(dict(original,**{key:value})))
            self.assertIsNone(self.cache.get(self.identity))
        path.write_text('{broken'); self.assertIsNone(self.cache.get(self.identity))

    def test_payload_identity_is_checked_even_with_updated_digest(self):
        self.seed(); path=self.path/'cache'/(self.identity.key+'.json')
        entry=json.loads(path.read_text()); entry['timeline']['metadata']['track_id']='other'
        entry['timeline_sha256']=digest(entry['timeline']); path.write_text(json.dumps(entry))
        self.assertIsNone(self.cache.get(self.identity))

    def test_atomic_write_failure_keeps_previous_show_and_cleans_scratch(self):
        self.seed(); path=self.path/'cache'/(self.identity.key+'.json'); before=path.read_bytes()
        with patch('roomsync.autopilot_cache.os.replace',side_effect=OSError('simulated')):
            with self.assertRaises(OSError): self.seed()
        self.assertEqual(before,path.read_bytes())
        self.assertEqual(list((self.path/'cache').glob('*.tmp')),[])

    def test_discovery_imports_only_compatible_show_without_modifying_source(self):
        source=self.path/'source'; source.mkdir(); file=source/'show.json'; file.write_text(json.dumps(show()))
        before=file.read_bytes(); (source/'broken.json').write_text('{}')
        self.cache.import_existing([source]); self.cache.import_existing([source])
        self.assertEqual(self.cache.imported,1); self.assertEqual(file.read_bytes(),before)


class AmbientTests(unittest.TestCase):
    def test_multicolor_art_produces_distinct_deterministic_palette(self):
        data=image_bytes([(210,50,70)]*3+[(40,110,200)])
        palette=extract_palette(data)
        self.assertEqual(palette,extract_palette(data))
        self.assertNotEqual(palette.dominant,palette.accent)

    def test_gray_black_white_are_useful_warm_neutrals(self):
        levels = []
        for color, bounds in (
            ((0, 0, 0), (75, 95)),
            ((127, 127, 127), (135, 160)),
            ((255, 255, 255), (195, 220)),
        ):
            palette = extract_palette(image_bytes([color]))
            self.assertEqual(palette.source, 'monochrome-warm-neutral')
            r, g, b = palette.dominant
            self.assertEqual((r, g), (g, b))
            ar, ag, ab = palette.accent
            self.assertEqual((ar, ag), (ag, ab))
            self.assertTrue(bounds[0] <= r <= bounds[1], (color, palette.dominant))
            self.assertNotEqual(palette.dominant, palette.accent)
            levels.append(r)
        self.assertLess(levels[0], levels[1])
        self.assertLess(levels[1], levels[2])

    def test_white_cream_cool_white_preserve_undertones(self):
        pure_white = extract_palette(image_bytes([(255, 255, 255)]))
        warm_white = extract_palette(image_bytes([(255, 245, 228)]))
        cream = extract_palette(image_bytes([(250, 232, 190)]))
        cool_white = extract_palette(image_bytes([(228, 240, 255)]))

        self.assertEqual(pure_white.source, 'monochrome-warm-neutral')
        self.assertEqual(pure_white.dominant[0], pure_white.dominant[1])
        self.assertEqual(pure_white.dominant[1], pure_white.dominant[2])

        for warm in (warm_white, cream):
            self.assertEqual(warm.source, 'monochrome-warm-neutral')
            self.assertGreater(warm.dominant[0], warm.dominant[1])
            self.assertGreater(warm.dominant[1], warm.dominant[2])
            self.assertGreaterEqual(warm.dominant[2], 150)
            self.assertGreater(warm.accent[0], warm.accent[2])

        self.assertEqual(cool_white.source, 'monochrome-warm-neutral')
        self.assertGreater(cool_white.dominant[2], cool_white.dominant[1])
        self.assertGreaterEqual(cool_white.dominant[1], cool_white.dominant[0])
        self.assertGreaterEqual(cool_white.dominant[0], 150)

    def test_white_cover_with_dark_text_and_small_badge_stays_neutral(self):
        from PIL import Image
        image = Image.new('RGB', (64, 64), (252, 252, 252))
        # ~12% dark typography block (16x32 = 512 / 4096 = 12.5%)
        image.paste((20, 20, 20), (8, 16, 24, 48))
        # ~3% small colored badge (11x11 = 121 / 4096 = 2.95%)
        image.paste((220, 30, 30), (48, 48, 59, 59))
        stream = io.BytesIO()
        image.save(stream, format='PNG')

        palette = extract_palette(stream.getvalue())
        self.assertEqual(palette.source, 'monochrome-warm-neutral')
        self.assertGreaterEqual(min(palette.dominant), 190)
        self.assertLessEqual(max(palette.dominant) - min(palette.dominant), 5)

    def test_colorful_artwork_with_white_or_cream_background_stays_vibrant(self):
        from PIL import Image
        for bg, fg in (((255, 255, 255), (220, 40, 120)), ((250, 232, 190), (0, 200, 255))):
            image = Image.new('RGB', (64, 64), bg)
            # 25% vibrant central subject (32x32 = 1024 / 4096)
            image.paste(fg, (16, 16, 48, 48))
            stream = io.BytesIO()
            image.save(stream, format='PNG')

            palette = extract_palette(stream.getvalue())
            self.assertEqual(palette.source, 'artwork-dominant-and-accent')
            self.assertGreaterEqual(max(palette.dominant) - min(palette.dominant), 70)

    def test_missing_malformed_or_unsupported_art_never_breaks_lighting(self):
        loader=PaletteLoader()
        self.assertEqual(loader.load(track()),FALLBACK)
        self.assertEqual(loader.load(track(artwork_url='file:///private')),FALLBACK)
        with patch('roomsync.ambient.urlopen',side_effect=OSError('network')):
            self.assertEqual(loader.load(track(artwork_url='https://is1-ssl.mzstatic.com/test')),FALLBACK)
        with self.assertRaises(Exception): extract_palette(b'not an image')

    def test_palette_change_is_gradual_and_brightness_is_restrained(self):
        scene=AmbientScene(); previous=None
        for i in range(120):
            colors,levels,upper=scene.frame(i*.5)
            if previous:
                self.assertLessEqual(max(abs(a-b) for k in colors for a,b in zip(colors[k],previous[k])),5)
            self.assertLessEqual(max(levels.values()),28)
            previous=colors
        self.assertNotEqual(scene.colors['h6076'],scene.upper)


class AutopilotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.cache=ShowCache(Path(self.temp.name)/'cache'); self.cache._store_existing(show(),'manual')
        self.devices=[MockUnifiedLight(k,'sim',short_name=k,sim_latency_ms=0) for k in ('h6076','h617a','zengge')]
        self.controller=UnifiedLightingController(self.devices); await self.controller.connect_all()
        self.runner=Autopilot(self.controller,self.cache)

    async def asyncTearDown(self):
        await self.controller.disconnect_all(); self.temp.cleanup()

    def observe(self,**values):
        self.runner.observe(track(**values))

    async def test_cached_show_uses_production_clock_and_player(self):
        self.observe(); await self.runner.render_step()
        self.assertIsInstance(self.runner.player,ChoreographyPlayer)
        self.assertIsInstance(self.runner.clock,CiderTimelineClock)
        self.assertEqual(self.devices[0].last_color,(100,50,20))

    async def test_duplicate_samples_never_restart_or_duplicate_cues(self):
        self.observe(); await self.runner.render_step(); player=self.runner.player
        for i in range(10):
            self.observe(); await self.runner.render_step()
        self.assertIs(self.runner.player,player); self.assertEqual(self.runner.show_starts,1)

    async def test_pause_resume_seek_replay_reuse_scheduler(self):
        self.observe(); await self.runner.render_step(); player=self.runner.player
        self.observe(state='paused'); before=[d.send_count for d in self.devices]
        await self.runner.render_step(); self.assertEqual(before,[d.send_count for d in self.devices])
        self.observe(current_time_s=5.); await self.runner.render_step()
        self.assertEqual(self.devices[0].last_color,(20,50,100))
        self.observe(current_time_s=0.); await self.runner.render_step()
        self.assertEqual(self.devices[0].last_color,(100,50,20))
        self.assertIs(self.runner.player,player)

    async def test_track_skip_discards_player_and_uses_ambient(self):
        self.observe(); await self.runner.render_step(); player=self.runner.player
        self.observe(track_id='unknown'); await self.runner.render_step()
        self.assertTrue(player._stopped); self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode,'album-art-ambient')

    async def test_same_id_with_different_recording_metadata_revokes_output(self):
        self.observe(); await self.runner.render_step(); epoch=self.runner.epoch
        self.observe(album='Live'); self.assertGreater(self.runner.epoch,epoch)
        self.assertEqual(self.runner.mode,'album-art-ambient')
        result=await self.runner.lease.set_device_color_mask('h6076',255,255,255,127)
        self.assertFalse(result.success)

    async def test_mid_command_track_change_cannot_issue_followup_commands(self):
        started=asyncio.Event(); release=asyncio.Event(); lamp=self.devices[0]
        original=lamp.set_brightness
        async def blocked(level):
            started.set(); await release.wait(); return await original(level)
        lamp.set_brightness=blocked
        self.observe(); render=asyncio.create_task(self.runner.render_step())
        await started.wait(); self.observe(track_id='unknown'); release.set(); await render
        self.assertNotEqual(lamp.last_color,(100,50,20))

    async def test_disconnect_recovery_and_missing_position_never_drive_stale_concert(self):
        self.observe(); await self.runner.render_step()
        self.runner.observe(None); await self.runner.render_step()
        self.assertEqual(self.runner.mode,'disconnected'); self.assertIsNone(self.runner.player)
        self.observe(current_time_s=None); await self.runner.render_step()
        self.assertEqual(self.runner.mode,'album-art-ambient')
        self.observe(current_time_s=float('nan')); await self.runner.render_step()
        self.assertTrue(__import__('math').isfinite(self.runner.clock.current_time()))
        self.observe(); await self.runner.render_step(); self.assertEqual(self.runner.show_starts,2)

    async def test_unknown_art_segment_use_and_command_rate(self):
        self.observe(track_id='unknown'); t=time.perf_counter()
        await self.runner.render_step(t); count=sum(d.send_count for d in self.devices)
        for i in range(1,10): await self.runner.render_step(t+i*.04)
        self.assertEqual(count,sum(d.send_count for d in self.devices))
        self.assertEqual([row[3] for row in self.devices[0].last_color_masks],[7,120])
        self.assertTrue(all(90 <= d.last_brightness <= 100 for d in self.devices))

    async def test_slow_artwork_worker_does_not_block_show_and_stale_palette_is_dropped(self):
        import threading
        started=threading.Event(); release=threading.Event()
        def load(_):
            started.set(); release.wait(2); return replace(FALLBACK,source='old-track')
        self.runner.palette_loader.load=load
        self.observe(); worker=asyncio.create_task(self.runner.artwork_worker())
        try:
            await asyncio.to_thread(started.wait,1)
            await self.runner.render_step(); self.assertEqual(self.runner.mode,'cached-concert')
            self.observe(track_id='unknown'); release.set(); await asyncio.sleep(.02)
            self.assertEqual(self.runner.palette,FALLBACK)
        finally:
            release.set(); worker.cancel(); await asyncio.gather(worker,return_exceptions=True)

    async def test_status_reports_incomplete_work_and_never_claims_automatic_generation(self):
        self.observe(track_id='unknown'); status=self.runner.status()
        self.assertEqual(status['generation'],'disabled-by-capture-gate')
        self.assertEqual(status['capture_completeness'],'not acquiring')

    async def test_hardware_failure_isolated_from_other_fixtures(self):
        async def fail(*args): raise OSError('fixture absent')
        self.devices[0].set_color_mask=fail
        self.observe(track_id='unknown'); await self.runner.render_step()
        self.assertGreater(self.runner.hardware_failures,0)
        self.assertGreater(self.devices[1].send_count,0)

    async def test_shutdown_disconnects_and_leaves_gentle_hold(self):
        class Client:
            def get_playback(self): return track(track_id='unknown')
        self.runner.client=Client()
        with patch('builtins.print'):
            await self.runner.run(duration=.1)
        self.assertTrue(self.runner.closed)
        self.assertTrue(all(not d.is_connected for d in self.devices))
        self.assertTrue(all(d.last_brightness==20 for d in self.devices))

    async def test_metadata_failure_stops_concert_and_recovers(self):
        class Client:
            calls=0
            def get_playback(self):
                self.calls+=1
                if self.calls==1: raise OSError('offline')
                return track()
        self.runner.client=Client()
        worker=asyncio.create_task(self.runner.monitor())
        try:
            await asyncio.sleep(.05)
            self.assertEqual(self.runner.mode,'disconnected')
            self.assertEqual(self.runner.last_error,'OSError')
            await asyncio.sleep(.25)
            self.assertEqual(self.runner.mode,'cached-concert')
            self.assertIsNone(self.runner.last_error)
        finally:
            worker.cancel(); await asyncio.gather(worker,return_exceptions=True)

    async def test_second_autopilot_instance_cannot_claim_fixtures(self):
        test_lock = "Local\\RoomSyncTest" + uuid.uuid4().hex
        with patch.object(InstanceLock, "name", test_lock), InstanceLock():
            with self.assertRaises(RuntimeError), InstanceLock():
                self.fail("A second owner acquired the same fixture lock")


if __name__=='__main__': unittest.main()
