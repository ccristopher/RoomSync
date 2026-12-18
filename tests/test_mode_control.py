"""V6C.1: mocked metadata/output, no Cider, acquisition or fixture connections."""
import asyncio
from concurrent.futures import Future
import json
import time
import unittest
import urllib.request
import urllib.error
from unittest.mock import Mock

from roomsync.autopilot import Autopilot
from roomsync.choreography import ChoreographyTimeline
from roomsync.state_api import StateAPI, collect
from roomsync.unified import UnifiedLightingController, MockUnifiedLight
from tests.test_autopilot_cache import track, show
from tests import test_provisional_playback as provisional_fixtures


class Cache:
    value = None
    def get(self, identity): return self.value


class Modes(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        self.cache = Cache()
        self.client = Mock()
        return Autopilot(UnifiedLightingController([MockUnifiedLight('Lamp', 'SIM', short_name='H6076')]), self.cache, client=self.client)

    async def choose(self, owner, mode):
        future = Future()
        owner.pending_mode_commands.append((dict(request_id=mode, mode=mode), future))
        await owner.render_step()
        self.assertEqual(future.result()['status'], 'acknowledged')

    async def test_artwork_suppresses_verified_and_intent_survives_track_changes(self):
        o = self.owner(); self.cache.value = ChoreographyTimeline.from_dict(show())
        o.observe(track(current_time_s=4)); await o.render_step()
        clock = o.clock
        self.assertEqual(o.mode, 'cached-concert')
        self.assertEqual(o.player.transition_hz, 8)
        await self.choose(o, 'album-art')
        self.assertIsNone(o.player)
        self.assertEqual(o.mode, 'album-art-ambient')
        for t in (track(current_time_s=5), track(track_id='next', current_time_s=2)):
            o.observe(t); await o.render_step()
            self.assertEqual(o.mode, 'album-art-ambient'); self.assertIsNone(o.player)
            self.assertEqual(o.selected_mode, 'album-art')
        self.assertIs(o.clock, clock); self.assertFalse(self.client.mock_calls)
        self.assertIsNone(o.automatic_generation)

    async def test_concert_fallback_then_new_verified_eligibility_at_current_clock(self):
        o = self.owner(); o.observe(track(current_time_s=4)); await o.render_step()
        self.assertEqual(o.selected_mode, 'concert')
        self.assertEqual(o.mode, 'album-art-ambient')
        self.cache.value = ChoreographyTimeline.from_dict(show())
        o.observe(track(current_time_s=5)); await o.render_step()
        self.assertEqual(o.mode, 'cached-concert')
        self.assertGreaterEqual(o.player.clock.current_time(), 5)
        self.assertTrue(collect(o, 's', 1)['show']['active'])
        await self.choose(o, 'album-art'); await self.choose(o, 'concert')
        self.assertGreaterEqual(o.player.clock.current_time(), 5)
        self.assertFalse(self.client.mock_calls)

    async def test_song_started_in_album_art_enters_concert_at_current_position(self):
        o = self.owner(); self.cache.value = ChoreographyTimeline.from_dict(show())
        await self.choose(o, 'album-art')
        o.observe(track(current_time_s=4)); await o.render_step()
        clock = o.clock
        self.assertIsNone(o.player)
        await self.choose(o, 'concert')
        player = o.player
        self.assertEqual(o.mode, 'cached-concert')
        self.assertIs(player.clock, clock)
        self.assertGreaterEqual(player.clock.current_time(), 4)
        self.assertEqual(player._last_cue_idx, 1)
        self.assertEqual(o.scene_colors['h6076'], (20, 50, 100))
        await o.render_step()
        self.assertIs(o.player, player)
        self.assertEqual(o.show_starts, 1)
        self.assertFalse(self.client.mock_calls)

    async def test_mode_does_not_enable_provisional_or_generation(self):
        o = self.owner(); o.observe(track(current_time_s=4))
        o.provisional = {'timeline': show()}  # Even accidental data cannot bypass opt-in.
        await self.choose(o, 'album-art')
        self.assertIsNone(o.desired_content_key())
        o.provisional = None
        await self.choose(o, 'concert')
        self.assertEqual(o.mode, 'album-art-ambient')
        self.assertIsNone(o.automatic_generation); self.assertIsNone(o.content_session)

    async def test_command_waits_for_inflight_output_then_revokes_old_lease(self):
        o = self.owner(); o.observe(track())
        device = o.controller.devices[0]
        await device.connect()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(*args):
            entered.set(); await release.wait()
        device.set_brightness = blocked
        rendering = asyncio.create_task(o.render_step())
        await asyncio.wait_for(entered.wait(), 2)
        f = Future(); o.pending_mode_commands.append((dict(request_id='switch', mode='album-art'), f))
        self.assertFalse(f.done()); self.assertEqual(o.selected_mode, 'concert')
        release.set(); await rendering
        self.assertFalse(f.done())
        epoch = o.epoch
        await o.render_step()
        self.assertGreater(o.epoch, epoch); self.assertEqual(f.result()['status'], 'acknowledged')


class Commands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = Autopilot(UnifiedLightingController([]), Cache())
        self.api = StateAPI(0); await self.api.publish(self.owner); self.api.thread.start()
        self.base = f'http://127.0.0.1:{self.api.server.server_port}'
        self.headers = {'Origin': 'http://127.0.0.1:5173', 'X-RoomSync-Intent': 'select-mode', 'Content-Type': 'application/json'}
        self.running = True
        async def render():
            while self.running:
                await self.owner.render_step(); await asyncio.sleep(.01)
        self.render = asyncio.create_task(render())

    async def asyncTearDown(self):
        self.running = False; await self.render
        await asyncio.to_thread(self.api.close)

    async def post(self, path, data, headers=None):
        def request():
            r = urllib.request.Request(self.base+path, data=json.dumps(data).encode(), headers=headers or self.headers, method='POST')
            try:
                with urllib.request.urlopen(r, timeout=2) as response: return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                with error: return error.code, json.load(error)
        return await asyncio.to_thread(request)

    async def test_authorized_ack_snapshot_idempotency_and_restart(self):
        code, capability = await self.post('/api/v1/control-session', {})
        self.assertEqual(code, 200)
        headers = dict(self.headers, Authorization='Bearer '+capability['token'])
        request = dict(session_id=capability['session_id'], request_id='one', intent='select-mode', mode='album-art')
        code, ack = await self.post('/api/v1/mode', request, headers)
        self.assertEqual(code, 200); self.assertEqual(ack['status'], 'acknowledged')
        await self.api.publish(self.owner)
        snapshot = json.loads(self.api.body)
        self.assertEqual(snapshot['control']['selected_mode'], 'album-art')
        self.assertEqual(snapshot['control']['commands'][-1]['request_id'], 'one')
        epoch = self.owner.epoch
        self.assertEqual((await self.post('/api/v1/mode', request, headers))[0], 200)
        self.assertEqual(self.owner.epoch, epoch)
        request['mode'] = 'concert'
        self.assertEqual((await self.post('/api/v1/mode', request, headers))[1]['reason'], 'request_id_conflict')
        request.update(request_id='two', session_id='old-process')
        self.assertEqual((await self.post('/api/v1/mode', request, headers))[1]['reason'], 'engine_restarted')
        self.assertEqual(self.owner.selected_mode, 'album-art')

    async def test_cross_origin_missing_auth_bad_host_and_generic_commands_rejected(self):
        for headers in ({'Content-Type': 'application/json'}, dict(self.headers, Origin='https://evil.example'),
                        dict(self.headers, Host='evil.example'), dict(self.headers, **{'Sec-Fetch-Site': 'cross-site'})):
            self.assertEqual((await self.post('/api/v1/control-session', {}, headers))[0], 403)
        request = dict(session_id=self.api.session, request_id='bad', intent='select-mode', mode='album-art')
        self.assertEqual((await self.post('/api/v1/mode', request))[0], 403)
        headers = dict(self.headers, Authorization='Bearer '+self.api.token)
        for patch in (dict(intent='brightness'), dict(mode='power'), dict(extra=True)):
            self.assertEqual((await self.post('/api/v1/mode', dict(request, **patch), headers))[0], 400)
        self.assertEqual(self.owner.selected_mode, 'concert')

    async def test_timeout_cancels_unapplied_command_and_stopped_engine_rejects(self):
        self.running = False; await self.render
        request = dict(session_id=self.api.session, request_id='late', intent='select-mode', mode='album-art')
        headers = dict(self.headers, Authorization='Bearer '+self.api.token)
        self.assertEqual((await self.post('/api/v1/mode', request, headers))[1]['reason'], 'engine_timeout')
        await self.owner.render_step()
        self.assertEqual(self.owner.selected_mode, 'concert')
        self.owner.closed = True; request['request_id'] = 'closed'
        self.assertEqual((await self.post('/api/v1/mode', request, headers))[1]['reason'], 'engine_stopped')


class ProvisionalModes(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(provisional_fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = provisional_fixtures.Lifecycle.asyncSetUp
    asyncTearDown = provisional_fixtures.Lifecycle.asyncTearDown
    observe = provisional_fixtures.Lifecycle.observe

    async def choose(self, mode):
        future = Future()
        self.runner.pending_mode_commands.append((dict(request_id=mode, mode=mode), future))
        await self.runner.render_step()
        self.assertEqual(future.result()['status'], 'acknowledged')

    async def test_content_owned_mode_reentry_requires_fresh_safe_lock(self):
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4)
        first = self.runner.content_session
        now = time.perf_counter()
        first.lock(4.03, now); await self.runner.render_step()
        self.assertIs(self.runner.player.clock, first.clock)
        clock = self.runner.clock
        await self.choose('album-art')
        self.assertFalse(first.valid); self.assertIsNone(self.runner.player)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.1)
        self.assertTrue(first.stopped); self.assertIsNone(self.runner.content_session)
        await self.choose('concert')
        self.assertEqual(self.runner.mode, 'album-art-ambient')
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.2)
        second = self.runner.content_session
        self.assertIsNot(first, second); self.assertIsNone(self.runner.player)
        second.lock(4.3, now)
        await self.runner.render_step(now); await self.runner.render_step(now+.7)
        self.assertIs(self.runner.player.clock, second.clock)
        self.assertEqual(self.runner.selected_mode, 'concert')
        self.assertIs(self.runner.clock, clock)
        self.assertEqual(provisional_fixtures.FakeSession.peak, 1)
        self.assertIsNone(self.runner.automatic_generation)

    async def test_disabled_provisional_remains_ambient_on_concert_selection(self):
        self.runner.provisional_cache = None
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4)
        await self.choose('album-art'); await self.choose('concert')
        self.assertEqual(self.runner.mode, 'album-art-ambient')
        self.assertFalse(provisional_fixtures.FakeSession.instances)

    async def test_album_art_while_paused_replaces_held_provisional_scene(self):
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4, state='paused')
        self.assertIsNotNone(self.runner._provisional_resume)
        self.runner.ambient.frame = Mock(return_value=({'h6076': (12, 34, 56)}, {'h6076': 20}, (12, 34, 56)))
        await self.choose('album-art')
        self.runner.ambient.frame.assert_called_once()
        self.assertEqual(self.devices[0].last_color, (12, 34, 56))
        self.assertIsNone(self.runner.player)
