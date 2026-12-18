"""V6C.4B mocked output and authenticated loopback API regressions."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock

from roomsync.ambient import AmbientPalette
from roomsync.autopilot import OutputLease
from roomsync.choreography import ChoreographyCue
from roomsync.effects import EffectConfig
from roomsync.state_api import collect
from tests import test_power_control as power
from tests import test_mode_control as modes
from tests.test_autopilot_cache import track


class Output(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = power.Power.asyncSetUp
    asyncTearDown = power.Power.asyncTearDown

    async def command(self, **values):
        f = Future()
        self.owner.pending_mode_commands.append((dict(request_id=str(len(self.owner.mode_commands)), **values), f))
        await self.owner.render_step(self.wall)
        self.assertEqual(f.result()['status'], 'acknowledged')
        return f.result()

    async def frame(self, position, wall):
        self.position = position; self.wall = wall
        await self.owner.render_step(wall)

    async def chill(self, value):
        return await self.command(intent='set-chill', chill=value)

    async def test_default_off_rapid_toggles_preserve_player_cursor_connections(self):
        self.wall = 100
        self.assertFalse(self.owner.chill)
        player, clock, lease = self.owner.player, self.owner.clock, self.owner.lease
        before = deepcopy(self.timeline.to_dict())
        cursor, starts = player._last_cue_idx, self.owner.show_starts
        for value in (True, False, True, True, False, True, False):
            ack = await self.chill(value)
            self.assertEqual(ack['chill'], value)
            self.assertFalse(ack['physically_confirmed'])
            self.assertIs(self.owner.player, player)
            self.assertIs(self.owner.clock, clock)
            self.assertIs(self.owner.lease, lease)
            self.assertEqual(player._last_cue_idx, cursor)
            self.assertEqual(self.owner.show_starts, starts)
            self.assertTrue(all(d.is_connected for d in self.lights))
        self.assertEqual(before, self.timeline.to_dict())
        self.assertFalse(any(e[0] in ('on','off') for d in self.lights for e in d.events))

    async def test_toggle_burst_applies_only_final_policy_to_output(self):
        player = self.owner.player
        counts = [len(d.events) for d in self.lights]
        requests = []
        for i, value in enumerate((True,False,True,False,True)):
            f = Future(); requests.append((value,f))
            self.owner.pending_mode_commands.append((dict(intent='set-chill',chill=value,request_id=f'burst-{i}'),f))
        await self.owner.render_step(100)
        for value,f in requests:
            self.assertEqual(f.result()['chill'],value)
            self.assertEqual(f.result()['status'],'acknowledged')
        self.assertTrue(self.owner.chill)
        self.assertIs(self.owner.player,player)
        for light,count in zip(self.lights,counts):
            self.assertEqual(sum(e[0]=='brightness' for e in light.events[count:]),1)

    async def test_flashes_impacts_and_twinkle_use_authored_base(self):
        self.wall = 100
        await self.chill(True)
        for i, kind in enumerate(('accent_flash', 'impact', 'concert_drop', 'climax_impact', 'twinkle')):
            self.timeline.cues.append(ChoreographyCue(time_s=.5+i*2, cue_type='effect',
                effect_config=EffectConfig(type='impact' if kind in ('accent_flash','concert_drop','climax_impact') else kind,
                    preset=kind if kind in ('accent_flash','concert_drop','climax_impact') else '',
                    duration=1, target_devices=['all'])))
        self.timeline.cues.append(ChoreographyCue(time_s=1.7, cue_type='accent'))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        for i in range(80):
            await self.frame(i/8, 101+i/8)
            base, _ = self.owner.player._get_current_base_state(self.position)
            for key, rgb in base.items():
                self.assertEqual(self.owner.scene_colors[key], rgb)
                self.assertGreater(self.owner.scene_brightness[key], 0)
        self.assertGreater(self.owner.player.telemetry.cues_executed, 4)

    async def test_brightness_steps_ease_and_off_restores_current_scene(self):
        self.wall = 100
        self.timeline.cues.append(ChoreographyCue.from_dict(dict(time_s=.5,
            devices={'all': dict(color=[80,120,160], brightness=10)})))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        await self.chill(True)
        previous = self.owner.scene_brightness['h6076']
        await self.frame(.5, 100.125)
        shown = self.owner.scene_brightness['h6076']
        self.assertGreater(shown, 10)
        self.assertLessEqual(abs(shown-previous), 3)
        player = self.owner.player
        await self.chill(False)
        self.assertEqual(self.owner.scene_brightness['h6076'], 10)
        self.assertEqual(self.owner.scene_colors['h617a'], (80,120,160))
        self.assertIs(self.owner.player, player)
        self.assertEqual(self.position, .5)

    async def test_master_between_chill_frames_cannot_flush_raw_brightness(self):
        self.wall = 100
        self.timeline.cues.append(ChoreographyCue.from_dict(dict(time_s=.5,
            devices={'all':dict(color=[255,255,255],brightness=0)})))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        await self.chill(True)
        shown = self.owner.scene_brightness['h6076']
        self.wall = 100.01; self.position = .5
        await self.command(intent='set-master',master_brightness=50)
        self.assertEqual(self.owner.scene_brightness['h6076'],shown)
        self.assertEqual(self.lights[0].last_brightness,self.owner.output_level('h6076',shown))
        self.assertEqual(self.owner.chill_policy.raw['h6076']['level'],0)

    async def test_slow_bloom_keeps_choreography_and_off_refreshes_overlay(self):
        self.wall = 100
        self.timeline.cues.append(ChoreographyCue(time_s=.5, cue_type='bloom',
            effect_config=EffectConfig(type='bloom',duration=4,target_devices=['h6076'])))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        await self.chill(True)
        for i in range(1, 9): await self.frame(i/8,100+i/8)
        effect = self.owner.player._active_effects[0]
        player = self.owner.player
        cursor = player._last_cue_idx
        normal = player._effect_frame_at(effect,self.position)
        await self.chill(False)
        self.assertIs(self.owner.player, player)
        self.assertIs(player._active_effects[0],effect)
        self.assertEqual(player._last_cue_idx,cursor)
        self.assertEqual(self.owner.scene_brightness['h6076'],normal.whole_device_brightness['h6076'])
        self.assertEqual(self.owner.scene_colors['h6076'],normal.whole_device_colors['h6076'])

    async def test_repeated_scene_flashes_hold_previous_authored_scene(self):
        self.wall = 100
        before = dict(self.owner.scene_colors)
        for t, color, level in ((.5,[255,255,255],100),(.6,[0,0,0],0),(.7,[255,0,255],100)):
            self.timeline.cues.append(ChoreographyCue.from_dict(dict(time_s=t,
                devices={'h6076':dict(color=color,brightness=level)})))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        await self.chill(True)
        for i,t in enumerate((.49,.5,.6,.7,.8,1.)):
            await self.frame(t,101+i/8)
            self.assertEqual(self.owner.scene_colors['h6076'],before['h6076'])
            self.assertGreater(self.owner.scene_brightness['h6076'],0)
        await self.chill(False)
        self.assertEqual(self.owner.scene_colors['h6076'],(255,0,255))

    async def test_slow_sweep_keeps_segment_motion(self):
        self.wall = 100
        self.timeline.cues.append(ChoreographyCue(time_s=.5,cue_type='sweep',
            effect_config=EffectConfig(type='sweep',duration=3,target_devices=['h6076'])))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        await self.chill(True)
        player = self.owner.player
        for i in range(1,13):
            await self.frame(i/8,100+i/8)
            # Only bypass the existing transport throttle, not musical timing.
            for effect in player._active_effects:
                effect._runtime_dispatch.clear()
        self.assertIs(self.owner.player,player)
        self.assertGreater(len(set(self.owner.lease.devices[0].segments.values())),1)

    async def test_artwork_off_resumes_music_and_normal_fallback(self):
        self.wall = 100
        await self.command(mode='album-art'); await self.chill(True)
        steady = dict(self.owner.scene_brightness)
        await self.frame(5,101)
        self.assertTrue(all(90 <= v <= 100 for v in self.owner.scene_brightness.values()))
        await self.chill(False)
        for i in range(1,17): await self.frame(5,101+i/8)
        self.assertNotEqual(self.owner.scene_brightness,steady)
        self.owner.show = None
        self.owner.ambient.frame = Mock(return_value=({'h6076':(12,34,56),'h617a':(12,34,56),'zengge':(12,34,56)},
            dict.fromkeys(('h6076','h617a','zengge'),20),(12,34,56)))
        await self.frame(5,104)
        self.assertEqual(self.owner.scene_brightness['h6076'],20)

    async def test_album_art_bright_breathing_across_music_pause_seek_and_track_art_update(self):
        self.wall = 100
        await self.command(mode='album-art')
        self.owner.palette = AmbientPalette((35,70,120), (120,45,60), 'test')
        await self.chill(True)
        colors, levels = dict(self.owner.scene_colors), dict(self.owner.scene_brightness)
        self.assertTrue(all(90 <= v <= 100 for v in levels.values()))
        for state, position in (('playing',1), ('playing',4), ('paused',4), ('playing',8), ('playing',0)):
            self.owner.observe(track(current_time_s=position, state=state))
            await self.frame(position, self.wall+1)
            self.assertEqual(self.owner.scene_colors['h617a'],self.owner.ambient.colors['h617a'])
            self.assertTrue(all(90 <= v <= 100 for v in self.owner.scene_brightness.values()))
        self.owner.observe(track(track_id='next',current_time_s=1))
        self.owner.palette = AmbientPalette((100,30,20), (30,100,20), 'next-art')
        await self.frame(1, self.wall+1)
        self.assertNotEqual(self.owner.scene_colors, colors)
        self.assertTrue(self.owner.chill)
        await self.chill(False)
        self.assertIsNone(self.owner.player)

    async def test_bright_breathing_in_concert_without_choreography(self):
        self.owner.observe(track(track_id='no-show',current_time_s=1))
        self.wall=0
        for chill in (False,True):
            await self.chill(chill)
            levels=[]
            for i in range(121):
                await self.frame(1,self.wall+.5)
                if i>20:
                    levels.append(self.owner.scene_brightness['h6076'])
            self.assertGreater(max(levels)-min(levels),3)
            self.assertTrue(all(90<=v<=100 for v in levels))
            self.assertIsNone(self.owner.player)

    async def test_album_art_without_choreo_and_chill_off_uses_bright_breathing(self):
        self.owner.observe(track(track_id='no-show',current_time_s=1))
        self.wall=0
        await self.command(mode='album-art')
        self.assertFalse(self.owner.chill)
        levels=[]
        for i in range(121):
            await self.frame(1,self.wall+.5)
            levels.append(self.owner.scene_brightness['h6076'])
        self.assertTrue(all(90<=v<=100 for v in levels))
        self.assertGreater(max(levels)-min(levels),3)
        self.assertIsNone(self.owner.player)

    async def test_mode_transitions_and_controls_remain_independent(self):
        self.wall = 100
        old = OutputLease(self.owner)
        await self.chill(True)
        await self.command(intent='set-master', master_brightness=50)
        await self.command(intent='set-fixture-trim', fixture='h6076', trim=7)
        await self.command(intent='set-fixture-color', fixture='h6076', color_lock=[255,0,0])
        for mode in ('album-art','concert','album-art','concert'):
            await self.command(mode=mode)
            self.assertTrue(self.owner.chill)
            self.assertLessEqual(self.lights[0].last_brightness, 7)
            self.assertEqual(self.lights[0].last_color[1:], (0,0))
        self.assertFalse((await old.set_colors({'h6076':(255,255,255)}))[0].success)
        await self.command(intent='set-power', power='off')
        counts = [len(d.events) for d in self.lights]
        await self.frame(5, 102)
        await self.chill(False); await self.chill(True)
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        await self.command(intent='set-power', power='on')
        await self.frame(5, 103)
        self.assertEqual(self.owner.power_gate.phase, 'completed')
        self.assertLessEqual(self.lights[0].last_brightness, 7)

    async def test_toggle_queued_during_output_waits_for_render_boundary(self):
        self.wall = 100
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.lights[0].set_brightness
        async def blocked(value):
            entered.set(); await release.wait(); return await original(value)
        self.lights[0].set_brightness = blocked
        self.owner._master_changed = True
        self.owner.master_brightness = 50
        rendering = asyncio.create_task(self.owner.render_step(100))
        await asyncio.wait_for(entered.wait(), 2)
        f = Future()
        self.owner.pending_mode_commands.append((dict(intent='set-chill',chill=True,request_id='inflight'), f))
        self.assertFalse(f.done()); self.assertFalse(self.owner.chill)
        release.set(); await rendering
        self.assertFalse(f.done())
        await self.owner.render_step(101)
        self.assertTrue(f.done()); self.assertTrue(self.owner.chill)

    async def test_stationary_ambient_h6076_emits_masks_once_and_retries_failures(self):
        self.wall = 100
        self.owner.observe(track(track_id='unknown', current_time_s=0))
        await self.owner.render_step(self.wall)
        first_masks = [e for e in self.lights[0].events if e[0] == 'mask']
        self.assertEqual([e[1][3] for e in first_masks], [7, 120])
        counts = [len(d.events) for d in self.lights]
        held_colors = dict(self.owner.scene_colors)
        held_colors['h6076'] = self.owner.lease.devices[0].segments[0]
        held_frame = (
            held_colors,
            dict(self.owner.scene_brightness),
            self.owner.lease.devices[0].segments[3],
        )
        self.owner.ambient.frame = Mock(return_value=held_frame)
        for dt in (0.5, 1.0, 1.5, 2.0):
            await self.owner.render_step(self.wall + dt)
        self.assertEqual([len(d.events) for d in self.lights], counts)

        # Single-zone color change writes only that zone's mask.
        new_palette = AmbientPalette((180, 40, 20), (40, 180, 20), 'single-zone')
        self.owner.palette = new_palette
        self.owner.ambient.palette = new_palette
        self.owner.ambient.upper = (220, 10, 10)
        # Keep lower zone matching current segment cache so only upper (0x78) changes.
        lower = self.owner.lease.devices[0].segments[0]
        self.owner.ambient.frame = Mock(return_value=(
            dict(self.owner.scene_colors, h6076=lower),
            dict(self.owner.scene_brightness),
            (220, 10, 10),
        ))
        before = len(self.lights[0].events)
        await self.owner.render_step(self.wall + 2.6)
        zone_masks = [e[1][3] for e in self.lights[0].events[before:] if e[0] == 'mask']
        self.assertEqual(zone_masks, [0x78])

        # Failed mask write leaves segment cache un-updated so next tick retries; scene_colors.clear() resends both.
        orig_mask = self.lights[0].set_color_mask
        async def fail_upper(*args):
            if args[3] == 0x78:
                raise RuntimeError('ble write fail')
            return await orig_mask(*args)
        self.lights[0].set_color_mask = fail_upper
        self.owner.ambient.frame = Mock(return_value=(
            dict(self.owner.scene_colors, h6076=lower),
            dict(self.owner.scene_brightness),
            (10, 20, 200),
        ))
        await self.owner.render_step(self.wall + 3.2)
        self.lights[0].set_color_mask = orig_mask
        retry_before = len(self.lights[0].events)
        await self.owner.render_step(self.wall + 3.8)
        self.assertEqual([e[1][3] for e in self.lights[0].events[retry_before:] if e[0] == 'mask'], [0x78])

        self.owner.scene_colors.clear()
        clear_before = len(self.lights[0].events)
        await self.owner.render_step(self.wall + 4.4)
        self.assertEqual([e[1][3] for e in self.lights[0].events[clear_before:] if e[0] == 'mask'], [7, 120])

    async def test_stationary_chill_skips_redundant_writes_until_change_or_retry(self):
        self.wall = 100
        await self.chill(True)
        for i in range(40):
            await self.frame(0.5, self.wall + 0.125 * (i + 1))
        counts = [len(d.events) for d in self.lights]
        for i in range(41, 56):
            await self.frame(0.5, self.wall + 0.125 * (i + 1))
        # Once settled on a stationary cue, 8 Hz ticks emit zero redundant brightness, mask, or color writes.
        self.assertEqual([len(d.events) for d in self.lights], counts)

        # Failed Zengge color write does not update scene_colors so the next flush retries.
        self.owner.scene_colors['zengge'] = (1, 2, 3)
        orig_color = self.lights[2].set_color
        failed = False
        async def fail_once(*args, **kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError('zengge transient')
            return await orig_color(*args, **kwargs)
        self.lights[2].set_color = fail_once
        await self.frame(0.5, self.wall + 8.0)
        self.assertTrue(failed)
        retry_start = len(self.lights[2].events)
        await self.frame(0.5, self.wall + 8.2)
        self.assertIn(('color', (100, 50, 20)), self.lights[2].events[retry_start:])


class API(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = modes.Commands.asyncSetUp
    asyncTearDown = modes.Commands.asyncTearDown
    post = modes.Commands.post

    def request(self, value=True, request_id='chill'):
        return dict(session_id=self.api.session, request_id=request_id, intent='set-chill', chill=value)

    def auth(self):
        return dict(self.headers, **{'X-RoomSync-Intent':'set-chill'}, Authorization='Bearer '+self.api.token)

    async def test_authoritative_ack_idempotency_conflict_restart_and_rapid_commands(self):
        self.assertFalse(collect(self.owner,'s',1)['control']['chill'])
        req = self.request()
        code, ack = await self.post('/api/v1/chill',req,self.auth())
        self.assertEqual(code,200); self.assertTrue(ack['chill'])
        epoch = self.owner.epoch
        self.assertEqual((await self.post('/api/v1/chill',req,self.auth()))[0],200)
        self.assertEqual(self.owner.epoch,epoch)
        self.assertEqual((await self.post('/api/v1/chill',self.request(False),self.auth()))[1]['reason'],'request_id_conflict')
        for i, value in enumerate((False,True,False,True)):
            self.assertEqual((await self.post('/api/v1/chill',self.request(value,str(i)),self.auth()))[0],200)
        await self.api.publish(self.owner)
        self.assertTrue(json.loads(self.api.body)['control']['chill'])
        req = self.request(False,'restart'); req['session_id']='old'
        self.assertEqual((await self.post('/api/v1/chill',req,self.auth()))[1]['reason'],'engine_restarted')

    async def test_strict_validation_origin_auth_and_wrong_intents(self):
        for value in (1,0,'on','off',None,[],{}):
            self.assertEqual((await self.post('/api/v1/chill',self.request(value),self.auth()))[0],400)
        for patch in (dict(mode='concert'),dict(extra=True),dict(intent='select-mode')):
            self.assertEqual((await self.post('/api/v1/chill',dict(self.request(),**patch),self.auth()))[0],400)
        for headers in (self.headers,dict(self.auth(),Origin='https://evil.example'),dict(self.auth(),Host='evil.example'),dict(self.auth(),**{'Sec-Fetch-Site':'cross-site'})):
            self.assertEqual((await self.post('/api/v1/chill',self.request(),headers))[0],403)
        self.assertFalse(self.owner.chill)

    async def test_timeout_cancellation_and_stopped_engine(self):
        self.running=False; await self.render
        self.assertEqual((await self.post('/api/v1/chill',self.request(),self.auth()))[1]['reason'],'engine_timeout')
        await self.owner.render_step()
        self.assertFalse(self.owner.chill)
        self.owner.closed=True
        self.assertEqual((await self.post('/api/v1/chill',self.request(True,'closed'),self.auth()))[1]['reason'],'engine_stopped')

    async def test_manual_client_against_mock_engine(self):
        status, result = await self.post('/api/v1/chill', self.request(True, 'client-on'), self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(result['status'], 'acknowledged')
        self.assertTrue(self.owner.chill)
        status, result = await self.post('/api/v1/chill', self.request(False, 'client-off'), self.auth())
        self.assertEqual(status, 200)
        self.assertFalse(result['chill'])


class Provisional(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(modes.ProvisionalModes.setUpClass.__func__)
    asyncSetUp = modes.ProvisionalModes.asyncSetUp
    asyncTearDown = modes.ProvisionalModes.asyncTearDown
    observe = modes.ProvisionalModes.observe

    async def test_chill_does_not_replace_content_session_or_player(self):
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4)
        player, session = self.runner.player, self.runner.content_session
        serial, starts = self.runner.content_serial, self.runner.show_starts
        for value in (True,False,True):
            f = Future()
            self.runner.pending_mode_commands.append((dict(intent='set-chill',chill=value,request_id=str(value)),f))
            await self.runner.render_step()
            self.assertEqual(f.result()['status'],'acknowledged')
            self.assertIs(self.runner.player,player)
            self.assertIs(self.runner.content_session,session)
            self.assertEqual(self.runner.content_serial,serial)
            self.assertEqual(self.runner.show_starts,starts)
