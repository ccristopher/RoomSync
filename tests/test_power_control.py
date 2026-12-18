"""V6C.2B mocked power, playback and transport tests. No native connections."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
import json
import unittest
from unittest.mock import AsyncMock, Mock

from roomsync.autopilot import Autopilot, OutputLease, scale_brightness, StaleOutput
from roomsync.choreography import ChoreographyTimeline, ChoreographyCue
from roomsync.effects import EffectConfig
from roomsync.state_api import collect
from roomsync.unified import MockUnifiedLight, UnifiedLightingController, H6076BleLight, GoveeBleLight, ZenggeBleLight
from tests.test_autopilot_cache import show, track
from tests import test_mode_control as fixtures
from tests import test_provisional_playback as provisional


class Light(MockUnifiedLight):
    def __init__(self,key):
        super().__init__(key,'mock',short_name=key,sim_latency_ms=0)
        self.events=[]; self.powered=True
    async def turn_on(self):
        self.events.append(('on',)); self.powered=True; return 0
    async def turn_off(self):
        self.events.append(('off',)); self.powered=False; return 0
    async def set_brightness(self,value):
        self.events.append(('brightness',value)); return await super().set_brightness(value)
    async def set_color(self,*rgb,brightness=None):
        self.events.append(('color',rgb)); return await super().set_color(*rgb,brightness=brightness)
    async def set_color_mask(self,*args):
        self.events.append(('mask',args)); return await super().set_color_mask(*args)


class Power(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        data=deepcopy(show())
        for cue in data['cues']:
            rgb=cue['devices']['h6076']['color']
            cue['devices']={k:dict(color=list(rgb),brightness=v) for k,v in zip(('h6076','h617a','zengge'),(80,60,40))}
        self.timeline=ChoreographyTimeline.from_dict(data)
        class Cache:
            def get(_,identity): return self.timeline if identity and identity.track_id=='catalog-1' else None
        self.lights=[Light(k) for k in ('h6076','h617a','zengge')]
        self.controller=UnifiedLightingController(self.lights); await self.controller.connect_all()
        self.owner=Autopilot(self.controller,Cache(),client=Mock())
        self.owner.observe(track()); self.position=0.
        self.owner.clock.current_time=lambda:self.position
        await self.owner.render_step()

    async def asyncTearDown(self):
        self.assertFalse(self.owner.client.mock_calls)
        await self.controller.disconnect_all()

    def enqueue(self,power):
        f=Future()
        self.owner.pending_mode_commands.append((dict(intent='set-power',power=power,request_id=f'{power}-{len(self.owner.mode_commands)}'),f))
        return f

    async def choose(self,power):
        f=self.enqueue(power); await self.owner.render_step()
        self.assertEqual(f.result()['status'],'acknowledged')
        self.assertFalse(f.result()['physically_confirmed'])
        return f.result()

    async def on(self):
        await self.choose('on')
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase,'completed')

    async def test_off_blocks_concert_and_seek_then_on_restores_current_scene_and_master(self):
        player,clock=self.owner.player,self.owner.clock
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='master'),Future()))
        await self.owner.render_step()
        before=list(self.owner.output_colors.items())
        await self.choose('off')
        counts=[len(d.events) for d in self.lights]
        self.position=5; self.owner.observe(track(current_time_s=5)); await self.owner.render_step()
        self.assertEqual([len(d.events) for d in self.lights],counts)
        self.assertEqual(list(self.owner.output_colors.items()),before)
        self.assertEqual(self.owner.scene_colors['h6076'],(20,50,100))
        self.assertIs(self.owner.player,player); self.assertIs(self.owner.clock,clock)
        self.assertEqual(self.owner.selected_mode,'concert')
        await self.on()
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertEqual([d.last_brightness for d in self.lights],[40,30,20])
        self.assertEqual(self.lights[1].last_color,(20,50,100))
        self.assertIs(self.owner.player,player); self.assertEqual(self.position,5)

    async def test_album_art_and_track_changes_while_off_keep_current_virtual_frame(self):
        self.owner.pending_mode_commands.append((dict(mode='album-art',request_id='art'),Future()))
        await self.owner.render_step(); await self.choose('off')
        counts=[len(d.events) for d in self.lights]
        for identity in ('next','another'):
            self.owner.observe(track(track_id=identity,current_time_s=2)); await self.owner.render_step()
        self.assertEqual(counts,[len(d.events) for d in self.lights])
        await self.on()
        self.assertEqual(self.owner.identity.track_id,'another')
        self.assertEqual(self.owner.selected_mode,'album-art')
        self.assertIsNone(self.owner.player)
        self.assertEqual(self.lights[1].last_color,self.owner.scene_colors['h617a'])

    async def test_master_adjustment_while_off_changes_only_policy_then_scales_restore(self):
        await self.choose('off'); counts=[len(d.events) for d in self.lights]
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=25,request_id='dim'),Future()))
        await self.owner.render_step()
        self.assertEqual(counts,[len(d.events) for d in self.lights])
        self.assertFalse(self.owner.power_gate.enabled)
        await self.on()
        self.assertEqual([d.last_brightness for d in self.lights],[20,15,10])
        self.assertEqual(self.owner.master_brightness,25)

    async def test_paused_seek_reconstructs_current_scene_without_mutating_cursor(self):
        await self.choose('off')
        self.position=5; self.owner.observe(track(state='paused',current_time_s=5)); await self.owner.render_step()
        player=self.owner.player; cursor=player._last_cue_idx
        await self.on()
        self.assertEqual(self.lights[1].last_color,(20,50,100))
        self.assertEqual(player._last_cue_idx,cursor)
        self.assertEqual(self.owner.clock.current_time(),5)
        self.owner.observe(track(current_time_s=5)); await self.owner.render_step()
        self.assertIs(self.owner.player,player)

    async def test_effects_advance_while_off_and_expired_effect_is_not_replayed(self):
        self.timeline.cues.append(ChoreographyCue(time_s=1.,cue_type='effect',effect_config=EffectConfig(type='impact',duration=1.)))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        self.position=1.; await self.owner.render_step()
        self.assertTrue(self.owner.player._active_effects)
        await self.choose('off'); count=[len(d.events) for d in self.lights]
        for t in (1.2,1.5,2.,2.5):
            self.position=t; await self.owner.render_step()
        self.assertEqual(count,[len(d.events) for d in self.lights])
        self.assertFalse(self.owner.player._active_effects)
        cursor=self.owner.player._last_cue_idx
        await self.on()
        self.assertEqual(self.owner.player._last_cue_idx,cursor)
        self.assertEqual(self.lights[1].last_color,(100,50,20))

    async def test_repeated_requests_skip_completed_native_dispatch_and_partial_failure_retries_only_failed(self):
        broken=self.lights[1]; original=broken.turn_off
        broken.turn_off=AsyncMock(side_effect=RuntimeError('mock refusal'))
        await self.choose('off')
        self.assertEqual(self.owner.power_gate.phase,'partial_failure')
        snapshot=collect(self.owner,'s',1)['control']['power']
        self.assertEqual(snapshot['policy'],'off'); self.assertIsNone(snapshot['physically_verified'])
        self.assertTrue(any(f['error']=='RuntimeError' for f in snapshot['fixtures']))
        count=[len(d.events) for d in self.lights]
        await self.owner.render_step(); self.assertEqual(count,[len(d.events) for d in self.lights])
        broken.turn_off=original
        await self.choose('off'); await self.choose('off')
        self.assertEqual([sum(e[0]=='off' for e in d.events) for d in self.lights],[1,1,1])
        await self.on(); await self.choose('on')
        self.assertEqual([sum(e[0]=='on' for e in d.events) for d in self.lights],[1,1,1])

    async def test_unsupported_native_power_is_explicit_and_never_substitutes_zero(self):
        self.lights[1].turn_off=None
        before=len(self.lights[1].events)
        await self.choose('off')
        record=self.owner.power_gate.devices['h617a']
        self.assertEqual(record['status'],'unsupported')
        self.assertEqual(len(self.lights[1].events),before)

    async def test_deferred_double_send_adapter_is_rejected_as_not_power_safe(self):
        self.lights[0].double_send=True
        before=len(self.lights[0].events)
        await self.choose('off')
        self.assertEqual(self.owner.power_gate.devices['h6076']['status'],'unsupported')
        self.assertEqual(self.owner.power_gate.devices['h6076']['error'],'deferred_adapter_output_not_power_safe')
        self.assertEqual(len(self.lights[0].events),before)
        self.assertEqual(self.owner.power_gate.phase,'partial_failure')

    async def test_delayed_dispatch_ack_is_acceptance_and_old_lease_cannot_wake_fixture(self):
        entered,release=asyncio.Event(),asyncio.Event()
        original=self.lights[0].turn_off
        async def delayed():
            entered.set(); await release.wait(); return await original()
        self.lights[0].turn_off=delayed
        old=OutputLease(self.owner)
        f=self.enqueue('off'); rendering=asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(),1)
        self.assertTrue(f.done()); self.assertEqual(self.owner.power_gate.phase,'pending')
        self.assertFalse(self.owner.power_gate.devices['h6076']['native_dispatch_returned'])
        release.set(); await rendering
        result=await old.set_colors({'h6076':(255,255,255)})
        self.assertFalse(result[0].success)
        with self.assertRaises(StaleOutput):
            await old.devices[0].power_write('turn_off',(),self.owner.epoch,self.owner.power_gate.revision)
        result=await self.owner.lease.turn_on_all()
        self.assertTrue(all(not row[0] for row in result.values()))
        self.assertTrue(all(not d.powered for d in self.lights))

    async def test_off_supersedes_delayed_on_without_a_following_old_scene(self):
        await self.choose('off')
        entered,release=asyncio.Event(),asyncio.Event()
        original=self.lights[0].turn_on
        async def delayed():
            entered.set(); await release.wait(); return await original()
        self.lights[0].turn_on=delayed
        self.enqueue('on'); rendering=asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(),1)
        off=self.enqueue('off'); self.assertFalse(off.done())
        release.set(); await rendering; await self.owner.render_step()
        self.assertTrue(off.done()); self.assertFalse(self.owner.power_gate.enabled)
        count=[len(d.events) for d in self.lights]
        self.position=5; await self.owner.render_step()
        self.assertEqual(count,[len(d.events) for d in self.lights])
        self.assertTrue(all(not d.powered for d in self.lights))

    async def test_failed_restore_stays_gated_and_retry_does_not_repeat_native_on(self):
        await self.choose('off'); await self.choose('on')
        original=self.lights[1].set_color
        self.lights[1].set_color=AsyncMock(side_effect=RuntimeError('restore failed'))
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase,'partial_failure')
        self.assertEqual(self.lights[1].last_brightness,0)
        self.position=5; await self.owner.render_step()
        self.assertEqual(self.lights[1].set_color.call_count,1)
        self.lights[1].set_color=original
        await self.choose('on')
        self.assertEqual(self.owner.power_gate.phase,'completed')
        self.assertEqual(sum(e[0]=='on' for e in self.lights[1].events),1)
        self.assertEqual(self.lights[1].last_color,(20,50,100))

    async def test_master_zero_is_not_power_off_and_shutdown_does_not_undo_off(self):
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=0,request_id='zero'),Future()))
        await self.owner.render_step()
        self.assertTrue(self.owner.power_gate.enabled)
        self.assertTrue(all(not d.powered and d.last_brightness == 0 for d in self.lights))
        await self.choose('off'); count=[len(d.events) for d in self.lights]
        async def wait():
            while not self.owner.closed: await asyncio.sleep(.01)
        self.owner.monitor=wait; self.owner.artwork_worker=wait
        await self.owner.run(duration=.06,reporter=Mock())
        self.assertEqual(count,[len(d.events) for d in self.lights])
        self.assertTrue(all(not d.powered for d in self.lights))

    async def test_track_change_during_staging_keeps_zero_until_fresh_scene(self):
        await self.choose('off'); await self.choose('on')
        original=self.lights[1].set_color
        async def changed(*args,**kwargs):
            self.owner.observe(track(track_id='unknown',current_time_s=4))
            return await original(*args,**kwargs)
        self.lights[1].set_color=changed
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.devices['h617a']['status'],'awaiting_scene')
        self.assertEqual(self.lights[1].last_brightness,0)
        self.lights[1].set_color=original
        for _ in range(3): await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase,'completed')
        self.assertIsNone(self.owner.player)
        self.assertEqual(self.owner.identity.track_id,'unknown')

    async def test_staging_crossing_cue_boundary_does_not_release_old_scene_brightness(self):
        await self.choose('off'); self.position=2.99; await self.owner.render_step()
        await self.choose('on')
        original=self.lights[1].set_color
        async def crossing(*args,**kwargs):
            self.position=3.01
            return await original(*args,**kwargs)
        self.lights[1].set_color=crossing
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.devices['h617a']['status'],'awaiting_scene')
        self.assertEqual(self.lights[1].last_brightness,0)
        self.lights[1].set_color=original
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase,'completed')
        self.assertEqual(self.lights[1].last_color,(20,50,100))

    async def test_master_zero_powers_off_silently_keeps_policy_on_and_wakes_flash_free(self):
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=0,request_id='m0'),Future()))
        await self.owner.render_step()
        self.assertTrue(self.owner.power_gate.enabled)
        self.assertEqual(collect(self.owner,'s',1)['control']['power']['policy'],'on')
        self.assertTrue(all(not d.powered and d.last_brightness==0 for d in self.lights))
        for d in self.lights:
            last_off=len(d.events)-1-d.events[::-1].index(('off',))
            last_zero=len(d.events)-1-d.events[::-1].index(('brightness',0))
            self.assertLess(last_zero,last_off)

        # Idle, playback, seek, chill, pause, and mode switches emit zero BLE traffic at 0% master.
        counts=[len(d.events) for d in self.lights]
        self.position=5; self.owner.observe(track(current_time_s=5)); await self.owner.render_step()
        await self.owner.player._handle_seek(6)
        self.owner.pending_mode_commands.append((dict(intent='set-chill',chill=True,request_id='c1'),Future()))
        await self.owner.render_step()
        self.owner.pending_mode_commands.append((dict(mode='album-art',request_id='art'),Future()))
        await self.owner.render_step()
        self.owner.observe(track(state='paused',current_time_s=5)); await self.owner.render_step()
        self.owner.pending_mode_commands.append((dict(mode='concert',request_id='con'),Future()))
        self.owner.pending_mode_commands.append((dict(intent='set-chill',chill=False,request_id='c0'),Future()))
        self.owner.observe(track(current_time_s=5)); await self.owner.render_step()
        self.assertEqual([len(d.events) for d in self.lights],counts)
        self.assertTrue(all(not d.powered for d in self.lights))

        # Raising master wakes flash-free: brightness(0) -> on -> brightness(0) -> scene -> brightness(scaled).
        wake_from=[len(d.events) for d in self.lights]
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=40,request_id='m40'),Future()))
        await self.owner.render_step()
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertEqual(self.lights[1].last_color,(20,50,100))
        expected=[scale_brightness(self.owner.scene_brightness[d.short_name],40) for d in self.lights]
        self.assertEqual([d.last_brightness for d in self.lights],expected)
        for d,start,target in zip(self.lights,wake_from,expected):
            seq=d.events[start:]
            self.assertEqual(seq[:3],[('brightness',0),('on',),('brightness',0)])
            self.assertTrue(any(e[0] in ('color','mask') for e in seq[3:-1]))
            self.assertEqual(seq[-1],('brightness',target))

    async def test_power_toggle_precedence_and_shutdown_under_master_zero(self):
        await self.choose('off')
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=60,request_id='m60'),Future()))
        await self.owner.render_step()
        self.assertFalse(self.owner.power_gate.enabled)
        self.assertTrue(all(not d.powered for d in self.lights))

        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=0,request_id='m0'),Future()))
        await self.owner.render_step()
        counts=[len(d.events) for d in self.lights]
        await self.choose('on')
        self.assertTrue(self.owner.power_gate.enabled)
        self.assertEqual(self.owner.power_gate.phase,'completed')
        self.assertEqual(collect(self.owner,'s',1)['control']['power']['policy'],'on')
        self.assertTrue(all(not d.powered for d in self.lights))
        self.assertEqual([self.owner.output_brightness[k] for k in ('h6076','h617a','zengge')],[0,0,0])
        self.assertFalse(any(e[0]=='on' for d,c in zip(self.lights,counts) for e in d.events[c:]))

        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='m50'),Future()))
        await self.owner.render_step()
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertEqual([d.last_brightness for d in self.lights],[40,30,20])

        # Shutdown while master == 0 must stay dark without FALLBACK wakeup.
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=0,request_id='m0_shut'),Future()))
        await self.owner.render_step()
        shut_counts=[len(d.events) for d in self.lights]
        async def wait():
            while not self.owner.closed: await asyncio.sleep(.01)
        self.owner.monitor=wait; self.owner.artwork_worker=wait
        await self.owner.run(duration=.06,reporter=Mock())
        self.assertEqual(shut_counts,[len(d.events) for d in self.lights])
        self.assertTrue(all(not d.powered and d.last_brightness==0 for d in self.lights))

    async def test_shutdown_while_awaiting_scene_under_master_zero_completes_cleanly(self):
        self.owner.master_brightness=0
        self.owner.lease.devices[0].master_state='awaiting_scene'
        async def wait():
            while not self.owner.closed: await asyncio.sleep(.01)
        self.owner.monitor=wait; self.owner.artwork_worker=wait
        await self.owner.run(duration=.06,reporter=Mock())
        self.assertTrue(self.owner.closed)
        self.assertFalse(self.lights[0].powered)
        self.assertEqual(self.lights[0].last_brightness,0)
        self.assertEqual(self.lights[0].events[-2:],[('brightness',0),('off',)])

    async def test_concert_blackouts_at_positive_master_never_toggle_native_power(self):
        self.timeline.cues.append(ChoreographyCue(time_s=.5,cue_type='effect',
            effect_config=EffectConfig(type='impact',duration=1.,params={'blackout_duration':.3},target_devices=['all'])))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=80,request_id='m80'),Future()))
        await self.owner.render_step()
        base=[len(d.events) for d in self.lights]
        self.position=.55; await self.owner.render_step()
        self.assertEqual([self.owner.output_brightness[k] for k in ('h6076','h617a','zengge')],[0,0,0])
        self.assertEqual([self.lights[0].last_brightness,self.lights[1].last_brightness,self.lights[2].current_brightness],[0,0,0])
        self.assertTrue(all(d.last_color==(0,0,0) and d.powered for d in self.lights))
        self.position=.9; await self.owner.render_step()
        self.assertTrue(all(v>0 for v in self.owner.output_brightness.values()))
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertFalse(any(e[0] in ('on','off') for d,b in zip(self.lights,base) for e in d.events[b:]))


class PowerAPI(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Commands.asyncSetUp
    asyncTearDown=fixtures.Commands.asyncTearDown
    post=fixtures.Commands.post

    async def test_security_validation_acceptance_snapshot_dedup_and_restart(self):
        headers=dict(self.headers,Authorization='Bearer '+self.api.token)
        headers['X-RoomSync-Intent']='set-power'
        request=dict(session_id=self.api.session,request_id='off',intent='set-power',power='off')
        self.assertEqual((await self.post('/api/v1/power',request,self.headers))[0],403)
        for value in (True,False,0,1,None,[],{},'OFF','brightness'):
            self.assertEqual((await self.post('/api/v1/power',dict(request,power=value),headers))[0],400)
        for change in ({'fixture':'h6076'},{'master_brightness':0},{'intent':'set-master'}):
            self.assertEqual((await self.post('/api/v1/power',dict(request,**change),headers))[0],400)
        for change in ({'Origin':'https://evil.example'},{'Host':'evil.example'},{'Sec-Fetch-Site':'cross-site'}):
            self.assertEqual((await self.post('/api/v1/power',request,dict(headers,**change)))[0],403)
        code,ack=await self.post('/api/v1/power',request,headers)
        self.assertEqual(code,200); self.assertFalse(ack['physically_confirmed'])
        await self.api.publish(self.owner)
        power=json.loads(self.api.body)['control']['power']
        self.assertEqual(power['policy'],'off'); self.assertIsNone(power['physically_verified'])
        revision=self.owner.power_gate.revision
        self.assertEqual((await self.post('/api/v1/power',request,headers))[0],200)
        self.assertEqual(self.owner.power_gate.revision,revision)
        self.assertEqual((await self.post('/api/v1/power',dict(request,power='on'),headers))[1]['reason'],'request_id_conflict')
        self.assertEqual((await self.post('/api/v1/power',dict(request,request_id='old',session_id='old'),headers))[1]['reason'],'engine_restarted')

    async def test_timeout_or_closed_engine_rejects_without_changing_policy(self):
        self.running=False; await self.render
        headers=dict(self.headers,Authorization='Bearer '+self.api.token)
        headers['X-RoomSync-Intent']='set-power'
        request=dict(session_id=self.api.session,request_id='timeout',intent='set-power',power='off')
        self.assertEqual((await self.post('/api/v1/power',request,headers))[1]['reason'],'engine_timeout')
        await self.owner.render_step(); self.assertTrue(self.owner.power_gate.enabled)
        self.owner.closed=True
        self.assertEqual((await self.post('/api/v1/power',dict(request,request_id='closed'),headers))[1]['reason'],'engine_stopped')


class NativeAdapters(unittest.IsolatedAsyncioTestCase):
    async def test_supported_adapters_delegate_native_off_and_zero_staged_on(self):
        for adapter_type,key in ((H6076BleLight,'h6076'),(GoveeBleLight,'h617a'),(ZenggeBleLight,'zengge')):
            adapter=adapter_type.__new__(adapter_type)
            adapter.name=adapter.short_name=key; adapter.device_id='mock'; adapter.transport='mock'
            adapter.auto_reconnect=False; adapter._current_brightness=100
            adapter._device=Mock(is_connected=True,_client=Mock(is_connected=True),turn_off=AsyncMock(return_value=0),
                turn_on=AsyncMock(return_value=0),set_brightness=AsyncMock(return_value=0),set_color=AsyncMock(return_value=0))
            owner=Autopilot(UnifiedLightingController([adapter]),Mock(get=lambda _:None),client=Mock())
            owner.observe(track(track_id='unknown')); await owner.render_step()
            owner.pending_mode_commands.append((dict(intent='set-power',power='off',request_id='off'),Future()))
            await owner.render_step(); adapter._device.turn_off.assert_awaited_once()
            owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='master'),Future()))
            owner.pending_mode_commands.append((dict(intent='set-power',power='on',request_id='on'),Future()))
            await owner.render_step(); await owner.render_step()
            adapter._device.turn_on.assert_awaited_once()
            self.assertEqual(owner.power_gate.phase,'completed')
            calls=adapter._device.set_brightness.await_args_list
            self.assertTrue(any(c.args==(0,) for c in calls))
            self.assertEqual(calls[-1].args,(scale_brightness(owner.scene_brightness[key],50),))
            if key=='zengge':
                # The color restore itself is staged at zero, not 100% embedded brightness.
                self.assertEqual(adapter._device.set_color.await_args.kwargs['brightness'],0)

    async def test_master_zero_real_adapters_double_send_fallback_and_startup_prefs(self):
        from roomsync.preferences import apply_preferences_to_autopilot
        for adapter_type,key in ((H6076BleLight,'h6076'),(GoveeBleLight,'h617a'),(ZenggeBleLight,'zengge')):
            order=[]
            async def rec_on(): order.append(('on',)); return 0
            async def rec_off(): order.append(('off',)); return 0
            async def rec_b(v): order.append(('brightness',v)); return 0
            async def rec_c(*args,**kwargs): order.append(('color',args,kwargs)); return 0
            adapter=adapter_type.__new__(adapter_type)
            adapter.name=adapter.short_name=key; adapter.device_id='mock'; adapter.transport='mock'
            adapter.auto_reconnect=False; adapter._current_brightness=100
            adapter._device=Mock(is_connected=True,_client=Mock(is_connected=True),
                turn_off=AsyncMock(side_effect=rec_off),turn_on=AsyncMock(side_effect=rec_on),
                set_brightness=AsyncMock(side_effect=rec_b),set_color=AsyncMock(side_effect=rec_c))
            owner=Autopilot(UnifiedLightingController([adapter]),Mock(get=lambda _:None),client=Mock())
            owner.observe(track(track_id='unknown')); await owner.render_step()
            order.clear()
            owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=0,request_id='m0'),Future()))
            await owner.render_step()
            self.assertEqual(order,[('brightness',0),('off',)])
            self.assertEqual(collect(owner,'s',1)['control']['power']['policy'],'on')

            order.clear()
            owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='m50'),Future()))
            await owner.render_step()
            self.assertEqual(order[:3],[('brightness',0),('on',),('brightness',0)])
            self.assertEqual(order[-1][0],'brightness')
            self.assertGreater(order[-1][1],0)
            if key=='zengge':
                self.assertTrue(any(e[0]=='color' and e[2].get('brightness')==0 for e in order[3:-1]))
            else:
                self.assertTrue(any(e[0]=='color' for e in order[3:-1]))

        # double_send / non-power-safe fixture falls back to 0% brightness without failing control.power.
        ds=Light('h6076'); ds.double_send=True
        ds_ctrl=UnifiedLightingController([ds]); await ds_ctrl.connect_all()
        ds_owner=Autopilot(ds_ctrl,Mock(get=lambda _:None),client=Mock())
        ds_owner.observe(track(track_id='unknown')); await ds_owner.render_step()
        ds_owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=0,request_id='ds0'),Future()))
        await ds_owner.render_step()
        self.assertEqual(ds.last_brightness,0)
        self.assertTrue(ds.powered)
        self.assertFalse(any(e[0]=='off' for e in ds.events))
        self.assertEqual(collect(ds_owner,'s',1)['control']['power']['policy'],'on')

        # Startup preference master_brightness=0 starts dark without positive brightness flashes.
        lights=[Light(k) for k in ('h6076','h617a','zengge')]
        ctrl=UnifiedLightingController(lights); await ctrl.connect_all()
        startup_owner=Autopilot(ctrl,Mock(get=lambda _:None),client=Mock())
        apply_preferences_to_autopilot(startup_owner,{'master_brightness':0})
        startup_owner.observe(track(track_id='unknown')); await startup_owner.render_step()
        self.assertEqual(startup_owner.master_brightness,0)
        self.assertTrue(startup_owner.power_gate.enabled)
        self.assertTrue(all(not d.powered and d.last_brightness==0 for d in lights))
        self.assertFalse(any(e[0]=='brightness' and e[1]>0 for d in lights for e in d.events))


class ProvisionalPower(unittest.IsolatedAsyncioTestCase):
    setUpClass=classmethod(provisional.Lifecycle.setUpClass.__func__)
    asyncSetUp=provisional.Lifecycle.asyncSetUp
    asyncTearDown=provisional.Lifecycle.asyncTearDown
    observe=provisional.Lifecycle.observe

    async def test_power_cycle_keeps_existing_content_session_and_clock(self):
        import time
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4)
        owner=self.runner; session=owner.content_session; player=owner.player
        session.lock(player.clock.current_time()+.03,time.perf_counter()); await owner.render_step()
        clock=player.clock; serial=owner.content_serial
        for value in ('off','on'):
            owner.pending_mode_commands.append((dict(intent='set-power',power=value,request_id=value),Future()))
            await owner.render_step()
        await owner.render_step()
        self.assertIs(owner.content_session,session); self.assertIs(owner.player,player)
        self.assertIs(player.clock,clock); self.assertEqual(owner.content_serial,serial)
        self.assertTrue(session.valid); self.assertEqual(owner.show_starts,1)
        self.assertEqual(owner.power_gate.phase,'completed')
        self.assertIsNone(owner.automatic_generation)
