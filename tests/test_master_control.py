"""Master output policy with mocked adapters/metadata only; no native I/O."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
import json
import time
import unittest
from unittest.mock import AsyncMock, Mock

from roomsync.autopilot import Autopilot, OutputLease, scale_brightness
from roomsync.choreography import ChoreographyTimeline, ChoreographyCue
from roomsync.effects import EffectConfig
from roomsync.state_api import collect
from roomsync.unified import MockUnifiedLight, UnifiedLightingController, ZenggeBleLight
from tests.test_autopilot_cache import show, track
from tests import test_mode_control as mode_fixtures
from tests import test_provisional_playback as provisional_fixtures


class Cache:
    def __init__(self, timeline): self.timeline = timeline
    def get(self, identity): return self.timeline if identity and identity.track_id == 'catalog-1' else None


class MasterOutput(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        data = deepcopy(show())
        for cue in data['cues']:
            cue['devices'] = {key: dict(color=list(cue['devices']['h6076']['color']), brightness=level)
                for key, level in zip(('h6076', 'h617a', 'zengge'), (80, 60, 40))}
        self.timeline = ChoreographyTimeline.from_dict(data)
        self.devices = [MockUnifiedLight(k, 'mock', short_name=k, sim_latency_ms=0) for k in ('h6076', 'h617a', 'zengge')]
        self.controller = UnifiedLightingController(self.devices)
        await self.controller.connect_all()
        self.owner = Autopilot(self.controller, Cache(self.timeline), client=Mock())
        self.owner.observe(track())
        await self.owner.render_step()

    async def asyncTearDown(self):
        self.assertFalse(self.owner.client.mock_calls)
        await self.controller.disconnect_all()

    async def command(self, value):
        f = Future()
        self.owner.pending_mode_commands.append((dict(intent='set-master', master_brightness=value, request_id=f'master-{value}'), f))
        await self.owner.render_step()
        self.assertEqual(f.result()['status'], 'acknowledged')
        self.assertFalse(f.result()['physically_confirmed'])
        return f.result()

    def assert_scaled(self, master):
        for key, authored in self.owner.authored_brightness.items():
            self.assertEqual(self.owner.output_brightness[key], scale_brightness(authored, master))

    async def test_multiply_once_restore_authored_and_persist_across_mode_track_pause_seek(self):
        timeline_before = self.timeline.to_dict()
        player, clock = self.owner.player, self.owner.clock
        for value in (50, 0, 100, 33):
            await self.command(value)
            self.assert_scaled(value)
            self.assertIs(self.owner.player, player); self.assertIs(self.owner.clock, clock)
        self.assertEqual([d.last_brightness for d in self.devices], [26, 20, 13])
        for state, position in (('paused', 0), ('playing', 5), ('playing', 1)):
            self.owner.observe(track(state=state, current_time_s=position)); await self.owner.render_step()
            self.assertEqual(self.owner.master_brightness, 33); self.assert_scaled(33)
            self.assertIs(self.owner.player, player)
        await player._handle_seek(6)
        self.assert_scaled(33)
        self.owner.pending_mode_commands.append((dict(mode='album-art', request_id='art'), Future()))
        await self.owner.render_step()
        self.assertEqual(self.owner.selected_mode, 'album-art'); self.assert_scaled(33)
        self.owner.observe(track(track_id='another')); await self.owner.render_step()
        self.assertEqual(self.owner.master_brightness, 33); self.assert_scaled(33)
        self.assertEqual(self.timeline.to_dict(), timeline_before)

    async def test_ambient_uses_authored_coordinates_across_zero_and_mode_reentry(self):
        self.owner.pending_mode_commands.append((dict(mode='album-art', request_id='art'), Future()))
        await self.owner.render_step()
        await self.command(50)
        self.assert_scaled(50)
        authored = dict(self.owner.authored_brightness)
        await self.command(0)
        self.assertTrue(all(v == 0 for v in self.owner.output_brightness.values()))
        await self.command(100)
        # Scene easing continues in authored coordinates; it was not multiplied twice.
        self.assertTrue(all(v > 0 for v in self.owner.output_brightness.values()))
        self.assert_scaled(100)
        self.assertTrue(all(self.owner.authored_brightness[k] >= min(v, 20) for k, v in authored.items()))

    async def test_legacy_color_only_show_establishes_nominal_baseline_before_color(self):
        data = deepcopy(show())
        for cue in data['cues']:
            cue['devices'] = {key: dict(color=[12,34,56]) for key in ('h6076','h617a','zengge')}
        owner = Autopilot(self.controller, Cache(ChoreographyTimeline.from_dict(data)), client=Mock())
        cached_projector = self.devices[2].current_brightness
        owner.observe(track())
        f = Future()
        owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='first'),f))
        await owner.render_step()
        self.assertEqual(owner.output_brightness,dict(h6076=50,h617a=50,zengge=scale_brightness(cached_projector,50)))
        self.assertTrue(f.done())
        self.assertIsNone(owner.automatic_generation)

    async def test_active_effects_and_reconstruction_never_escape_master(self):
        self.timeline.cues.append(ChoreographyCue(time_s=.5, cue_type='effect',
            effect_config=EffectConfig(type='impact', duration=1., target_devices=['h6076','h617a','zengge'])))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        position = [0.]
        self.owner.clock.current_time = lambda: position[0]
        await self.command(50)
        for t in (.1, .49, .5, .55, .65):
            position[0] = t; await self.owner.render_step(); self.assert_scaled(50)
        self.assertTrue(self.owner.player._active_effects)
        player = self.owner.player
        await self.command(0)
        self.assertIs(self.owner.player, player); self.assertTrue(player._active_effects)
        for t in (.75, 1., 1.5, 2.):
            position[0] = t; await self.owner.render_step(); self.assert_scaled(0)
        await player._handle_seek(4)
        self.assert_scaled(0)
        await self.command(100); self.assert_scaled(100)

    async def test_failed_write_acknowledges_policy_not_physical_output_and_retries_guarded(self):
        lamp = self.devices[0]
        previous = self.owner.output_brightness['h6076']
        original = lamp.set_brightness
        lamp.set_brightness = AsyncMock(side_effect=RuntimeError('mock failure'))
        await self.command(0)
        self.assertEqual(self.owner.master_brightness, 0)
        self.assertEqual(self.owner.output_brightness['h6076'], previous)
        self.assertGreater(self.owner.hardware_failures, 0)
        snapshot = collect(self.owner, 's', 1)
        self.assertEqual(snapshot['control']['master_brightness'], 0)
        self.assertFalse(snapshot['lighting']['fixtures'][0]['physically_measured'])
        count = lamp.set_brightness.call_count
        await self.owner.render_step()
        self.assertEqual(lamp.set_brightness.call_count, count)
        lamp.set_brightness = original
        self.owner.lease.devices[0].last_brightness_attempt -= 1
        await self.owner.render_step()
        self.assertEqual(lamp.last_brightness, 0)

    async def test_inflight_frame_finishes_before_master_and_stale_lease_cannot_restore_brightness(self):
        entered, release = asyncio.Event(), asyncio.Event()
        lamp = self.devices[0]; original = lamp.set_brightness
        async def blocked(value):
            entered.set(); await release.wait(); return await original(value)
        lamp.set_brightness = blocked
        old_lease = OutputLease(self.owner)
        writing = asyncio.create_task(self.owner.lease.set_brightness_dict({'h6076': 90}))
        await asyncio.wait_for(entered.wait(), 1)
        f = Future()
        self.owner.pending_mode_commands.append((dict(intent='set-master', master_brightness=0, request_id='zero'), f))
        self.assertFalse(f.done()); self.assertEqual(self.owner.master_brightness, 100)
        release.set(); await writing
        await self.owner.render_step()
        self.assertTrue(f.done()); self.assertEqual(lamp.last_brightness, 0)
        results = await old_lease.set_brightness_dict({'h6076': 100})
        self.assertFalse(results[0].success); self.assertEqual(lamp.last_brightness, 0)

    async def test_shutdown_hold_respects_zero_and_restart_resets_session_default(self):
        await self.command(0)
        async def wait():
            while not self.owner.closed: await asyncio.sleep(.01)
        self.owner.monitor = wait; self.owner.artwork_worker = wait
        await self.owner.run(duration=.06, reporter=Mock())
        self.assertTrue(self.owner.closed)
        self.assertTrue(all(d.last_brightness == 0 for d in self.devices))
        restarted = Autopilot(self.controller, Cache(self.timeline), client=Mock())
        self.assertEqual(restarted.master_brightness, 100)

    async def test_real_zengge_adapter_embeds_scaled_effect_cache_and_preserves_rgb(self):
        adapter = ZenggeBleLight.__new__(ZenggeBleLight)
        adapter.name = adapter.short_name = 'zengge'; adapter.device_id = 'mock-zengge'
        adapter.transport = 'mock'; adapter._current_brightness = 100
        adapter._device = Mock(is_connected=True, set_color=AsyncMock(return_value=0), set_brightness=AsyncMock(return_value=0))
        owner = Autopilot(UnifiedLightingController([adapter]), Cache(None), client=Mock())
        owner.master_brightness = 50
        light = owner.lease.devices[0]
        light.current_brightness = 83  # Production effect pipeline's embedded cache path.
        await owner.lease.set_colors({'zengge': (12,34,56)})
        adapter._device.set_color.assert_awaited_with(12,34,56,brightness=42)
        self.assertEqual(owner.authored_brightness['zengge'], 83)
        self.assertEqual(owner.output_brightness['zengge'], 42)
        owner.master_brightness = 0
        light.current_brightness = 100
        await owner.lease.set_colors({'zengge': (20,30,40)})
        adapter._device.set_color.assert_awaited_with(20,30,40,brightness=0)
        owner.epoch += 1
        light.current_brightness = 90
        result = await owner.lease.set_colors({'zengge': (255,255,255)})
        self.assertFalse(result[0].success)
        self.assertEqual(adapter.current_brightness, 0)


class MasterAPI(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = mode_fixtures.Commands.asyncSetUp
    asyncTearDown = mode_fixtures.Commands.asyncTearDown
    post = mode_fixtures.Commands.post

    async def test_auth_validation_ack_snapshot_dedup_conflict_and_restart(self):
        headers = dict(self.headers, Authorization='Bearer '+self.api.token)
        headers['X-RoomSync-Intent'] = 'set-master'
        request = dict(session_id=self.api.session, request_id='one', intent='set-master', master_brightness=50)
        self.assertEqual((await self.post('/api/v1/master', request, self.headers))[0], 403)
        for value in (-1, 101, True, False, 50.0, 1.5, '50', None, [], {}):
            invalid = dict(request, master_brightness=value)
            self.assertEqual((await self.post('/api/v1/master', invalid, headers))[0], 400)
        for extra in ({'power': False}, {'mode': 'concert'}, {'intent': 'select-mode'}):
            self.assertEqual((await self.post('/api/v1/master', dict(request, **extra), headers))[0], 400)
        for change in ({'Origin': 'https://evil.example'}, {'Host': 'evil.example'}, {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual((await self.post('/api/v1/master', request, dict(headers, **change)))[0], 403)
        code, ack = await self.post('/api/v1/master', request, headers)
        self.assertEqual(code, 200); self.assertEqual(ack['master_brightness'], 50)
        self.assertFalse(ack['physically_confirmed'])
        await self.api.publish(self.owner)
        self.assertEqual(json.loads(self.api.body)['control']['master_brightness'], 50)
        epoch = self.owner.epoch
        self.assertEqual((await self.post('/api/v1/master', request, headers))[0], 200)
        self.assertEqual(self.owner.epoch, epoch)
        self.assertEqual((await self.post('/api/v1/master', dict(request, master_brightness=0), headers))[1]['reason'], 'request_id_conflict')
        self.assertEqual((await self.post('/api/v1/master', dict(request, request_id='restart', session_id='old'), headers))[1]['reason'], 'engine_restarted')
        self.assertEqual(self.owner.master_brightness, 50)

    async def test_timeout_and_closed_engine_never_apply_command(self):
        self.running = False; await self.render
        headers = dict(self.headers, Authorization='Bearer '+self.api.token)
        headers['X-RoomSync-Intent'] = 'set-master'
        request = dict(session_id=self.api.session, request_id='timeout', intent='set-master', master_brightness=0)
        self.assertEqual((await self.post('/api/v1/master', request, headers))[1]['reason'], 'engine_timeout')
        await self.owner.render_step(); self.assertEqual(self.owner.master_brightness, 100)
        self.owner.closed = True
        self.assertEqual((await self.post('/api/v1/master', dict(request, request_id='closed'), headers))[1]['reason'], 'engine_stopped')


class ProvisionalMaster(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(provisional_fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = provisional_fixtures.Lifecycle.asyncSetUp
    asyncTearDown = provisional_fixtures.Lifecycle.asyncTearDown
    observe = provisional_fixtures.Lifecycle.observe

    async def test_scaled_handoff_uses_authored_levels_and_paused_master_keeps_position(self):
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4)
        owner = self.runner
        def enqueue(value):
            f = Future()
            owner.pending_mode_commands.append((dict(intent='set-master', master_brightness=value, request_id=str(value)), f))
            return f
        f = enqueue(50); await owner.render_step(); self.assertTrue(f.done())
        session, player = owner.content_session, owner.player
        session.lock(player.clock.current_time()+.03, time.perf_counter())
        await owner.render_step()
        self.assertIs(player.clock, session.clock)
        self.assertTrue(session.report['handoff_check']['safe'])
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4, state='paused')
        frozen = owner.clock.current_time()
        f = enqueue(0); await owner.render_step()
        self.assertTrue(f.done()); self.assertEqual(owner.clock.current_time(), frozen)
        self.assertTrue(all(d.last_brightness==0 for d in self.devices))
        self.assertIsNone(owner.player)
        self.assertEqual(owner.master_brightness, 0)
