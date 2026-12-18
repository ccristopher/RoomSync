"""Read-only API tests: fake metadata and mock fixtures only."""
import asyncio
import json
import unittest
import urllib.request
import urllib.error
from unittest.mock import patch
from roomsync.state_api import StateAPI, collect
from tests.test_autopilot_cache import track
from roomsync.autopilot import Autopilot
from roomsync.unified import UnifiedLightingController, MockUnifiedLight

class Cache:
    def get(self, identity): return None

class StateTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        return Autopilot(UnifiedLightingController([MockUnifiedLight('Lamp', 'SIM', short_name='H6076')]), Cache())

    async def test_schema_transition_and_missing(self):
        o=self.owner()
        s=collect(o,'test',1)
        self.assertIsNone(s['playback']['position_s'])
        self.assertIsNone(s['lighting']['fixtures'][0]['color'])
        o.observe(track())
        a=collect(o,'test',2)
        self.assertEqual(a['playback']['clock_source'],'cider')
        self.assertEqual(a['playback']['identity']['track_id'],'catalog-1')
        o.observe(track(track_id='next',state='paused',current_time_s=3))
        b=collect(o,'test',3)
        self.assertGreater(b['session']['epoch'],a['session']['epoch'])
        self.assertEqual(b['playback']['state'],'paused')
        o.observe(None)
        self.assertIsNone(collect(o,'test',4)['show']['identity'])

    async def test_http_reads_and_lifecycle(self):
        o=self.owner(); o.observe(track())
        api=StateAPI(0)
        await api.publish(o)
        api.thread.start()
        url='http://127.0.0.1:%s/api/v1/state'%api.server.server_port
        def get():
            with urllib.request.urlopen(url,timeout=2) as r: return json.load(r)
        try:
            with patch.object(o.controller,'set_colors',side_effect=AssertionError('write')):
                a=await asyncio.to_thread(get)
                b=await asyncio.to_thread(get)
            self.assertEqual(a,b)
            await api.publish(o)
            self.assertEqual(json.loads(api.body)['session']['revision'],2)
            request=urllib.request.Request(url,data=b'{}',method='POST')
            with self.assertRaises(urllib.error.HTTPError) as error:
                await asyncio.to_thread(urllib.request.urlopen,request)
            self.assertEqual(error.exception.code,404)
            error.exception.close()
            self.assertFalse(a['lighting']['fixtures'][0]['physically_measured'])
            with self.assertRaises(OSError): StateAPI(api.server.server_port)
            o.closed=True
            await api.publish(o)
            self.assertTrue(json.loads(api.body)['session']['shutdown'])
        finally:
            await asyncio.to_thread(api.close)
        self.assertFalse(api.thread.is_alive())

    async def test_content_clock_and_stale_player(self):
        from types import SimpleNamespace
        o=self.owner(); o.observe(track())
        o.player_signature=o.signature
        o.player=SimpleNamespace(timeline=None,clock=SimpleNamespace(current_time=lambda:7.5))
        self.assertEqual(collect(o,'s',1)['playback']['position_s'],7.5)
        self.assertEqual(collect(o,'s',1)['playback']['clock_source'],'content')
        o.observe(track(track_id='different'))
        self.assertEqual(collect(o,'s',2)['playback']['clock_source'],'cider')

    async def test_collection_failure_isolated(self):
        o=self.owner(); api=StateAPI(0)
        api.thread.start()
        try:
            with patch('roomsync.state_api.collect',side_effect=ValueError('bad')):
                task=asyncio.create_task(api.observe(o))
                await asyncio.sleep(.02)
                o.closed=True
                await task
            self.assertEqual(api.error,'ValueError')
        finally: await asyncio.to_thread(api.close)

    async def test_fixture_output_error_detail_reported(self):
        o = self.owner()
        o.observe(track())
        o._record_output_failure('h6076', RuntimeError('Device not connected'))
        snap = collect(o, 's', 1)
        self.assertEqual(snap['lighting']['failures'], 1)
        self.assertEqual(snap['lighting']['last_output_error'], 'RuntimeError')
        self.assertIn('h6076', snap['lighting']['last_output_error_detail'])
        self.assertIn('Device not connected', snap['lighting']['last_output_error_detail'])
        self.assertEqual(snap['lighting']['fixtures'][0]['error_count'], 1)
        self.assertIn('Device not connected', snap['lighting']['fixtures'][0]['last_error'])

    async def test_show_bpm_exposed_from_metadata_or_rhythm_alignment(self):
        from roomsync.score_preview import extract_timeline_bpm
        self.assertIsNone(extract_timeline_bpm(None))
        self.assertEqual(extract_timeline_bpm({'metadata': {'bpm': 124.4}}), 124.4)
        self.assertIsNone(extract_timeline_bpm({'metadata': {'bpm': True}}))
        # Derive BPM from rhythm_alignment bar/beat anchors when metadata['bpm'] is None.
        anchored = {
            'timeline': {
                'metadata': {
                    'bpm': None,
                    'rhythm_alignment': {
                        'aligned_events': [
                            {'bar_index': 2, 'beat_in_bar': 0, 'target_time_s': 4.0},
                            {'bar_index': 6, 'beat_in_bar': 0, 'target_time_s': 12.0},
                            {'bar_index': 10, 'beat_in_bar': 0, 'target_time_s': 20.0},
                        ]
                    },
                }
            }
        }
        self.assertEqual(extract_timeline_bpm(anchored), 120.0)
        o = self.owner()
        o.observe(track())
        self.assertIsNone(collect(o, 's', 1)['show']['bpm'])
        o.provisional = anchored
        self.assertEqual(collect(o, 's', 2)['show']['bpm'], 120.0)

    async def test_animated_artwork_isolated_and_cancelled_across_rapid_skips(self):
        import threading
        from roomsync.cider import AnimatedArtworkResolver, CiderClient

        o = self.owner()
        calls = []
        aborted = []
        entered = threading.Event()
        exited = threading.Event()

        class StubResolver(AnimatedArtworkResolver):
            def __init__(self):
                super().__init__(CiderClient(token='dummy'))

            def resolve(self, tr, abort_event=None):
                calls.append((tr.track_id, abort_event))
                if tr.track_id == 'slow-a':
                    entered.set()
                    abort_event.wait(1.0)
                    aborted.append(abort_event.is_set())
                    exited.set()
                    return 'https://mvod.itunes.apple.com/stale_a.mp4'
                url = f'https://mvod.itunes.apple.com/{tr.track_id}.mp4'
                self._store_cache(self.cache_key(tr), url)
                return url

        resolver = StubResolver()
        o = Autopilot(
            UnifiedLightingController([MockUnifiedLight('Lamp', 'SIM', short_name='H6076')]),
            Cache(),
            motion_artwork_resolver=resolver,
        )
        worker = asyncio.create_task(o.motion_artwork_worker())
        try:
            tr_a1 = track(track_id='slow-a', catalog_id='101', album_url='https://music.apple.com/us/album/a/1001?i=101', artwork_url='https://is1-ssl.mzstatic.com/a.jpg')
            tr_b = track(track_id='fast-b', catalog_id='202', album_url='https://music.apple.com/us/album/b/2002?i=202', artwork_url='https://is1-ssl.mzstatic.com/b.jpg')
            tr_c = track(track_id='fast-c', catalog_id='303', album_url='https://music.apple.com/us/album/c/3003?i=303', artwork_url='https://is1-ssl.mzstatic.com/c.jpg')
            tr_c2 = track(track_id='fast-c2', catalog_id='304', album_url='https://music.apple.com/us/album/c/3003?i=304', artwork_url='https://is1-ssl.mzstatic.com/c.jpg')

            o.observe(tr_a1)
            for _ in range(40):
                if entered.is_set():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(entered.is_set(), 'slow-a lookup should start in worker thread')
            o.observe(tr_b)
            await asyncio.sleep(0.03)  # Rapid skip before debounce finishes
            o.observe(tr_c)
            for _ in range(40):
                if exited.is_set() and o.animated_artwork_url == 'https://mvod.itunes.apple.com/fast-c.mp4':
                    break
                await asyncio.sleep(0.02)

            self.assertTrue(exited.is_set())
            self.assertEqual(aborted, [True])
            self.assertEqual(o.animated_artwork_url, 'https://mvod.itunes.apple.com/fast-c.mp4')
            self.assertFalse(any(cid == 'fast-b' for cid, _ in calls))
            self.assertEqual(collect(o, 's', 1)['playback']['animated_artwork_url'], 'https://mvod.itunes.apple.com/fast-c.mp4')
            # Same-album track switch preserves animated artwork synchronously via cache without extra resolve calls
            call_count_before = len(calls)
            o.observe(tr_c2)
            self.assertEqual(o.animated_artwork_url, 'https://mvod.itunes.apple.com/fast-c.mp4')
            await asyncio.sleep(0.20)
            self.assertEqual(len(calls), call_count_before)
            # Idle clears animated_artwork_url cleanly
            o.observe(track(title='', artist='', album='', state='stopped', artwork_url=None))
            self.assertIsNone(collect(o, 's', 2)['playback']['animated_artwork_url'])
        finally:
            o.closed = True
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
