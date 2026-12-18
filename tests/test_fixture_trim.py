"""Session trim policy; mocked adapters only, never native hardware."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from roomsync.autopilot import Autopilot, OutputLease
from roomsync.choreography import ChoreographyCue
from roomsync.effects import EffectConfig
from roomsync.state_api import collect
from roomsync.unified import MockUnifiedLight, UnifiedLightingController, ZenggeBleLight
from tests import test_master_control as master_fixtures
from tests.test_master_control import Cache
from tests import test_power_control as power_fixtures
from tests.test_autopilot_cache import track
from tests import test_mode_control as mode_fixtures


def enqueue(owner, fixture, value):
    future=Future()
    owner.pending_mode_commands.append((dict(intent='set-fixture-trim',fixture=fixture,trim=value,
        request_id=f'{fixture}-{value}-{len(owner.mode_commands)}'),future))
    return future


class TrimOutput(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=master_fixtures.MasterOutput.asyncSetUp
    asyncTearDown=master_fixtures.MasterOutput.asyncTearDown

    async def trim(self,value,key='h6076'):
        future=enqueue(self.owner,key,value)
        await self.owner.render_step()
        self.assertEqual(future.result()['status'],'acknowledged')
        self.assertFalse(future.result()['physically_confirmed'])

    def assert_capped(self):
        for key,raw in self.owner.authored_brightness.items():
            self.assertEqual(self.owner.output_brightness[key],self.owner.output_level(key,raw))

    async def test_ceiling_after_master_and_auto_restore_without_mutating_authored_scene(self):
        original=deepcopy(self.timeline.to_dict())
        player=self.owner.player
        await self.trim(60)
        self.assertEqual([d.last_brightness for d in self.devices],[60,60,40])
        for raw,expected in ((20,20),(59,59),(60,60),(61,60),(100,60)):
            await self.owner.lease.set_brightness_dict({'h6076':raw})
            self.assertEqual(self.devices[0].last_brightness,expected)
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='master'),Future()))
        await self.owner.render_step()
        self.assertEqual(self.devices[0].last_brightness,50)  # min(100 * .5, 60), not 30
        await self.trim(0); self.assertEqual(self.devices[0].last_brightness,0)
        await self.trim(100); self.assertEqual(self.devices[0].last_brightness,50)
        self.assertIs(self.owner.player,player)
        self.assertEqual(self.timeline.to_dict(),original)
        self.assertEqual([d.last_brightness for d in self.devices[1:]],[30,20])

    async def test_persists_over_time_pause_seek_mode_and_song_with_authoritative_snapshot(self):
        await self.trim(17)
        with patch('roomsync.autopilot.time.perf_counter',return_value=1000000):
            await self.owner.render_step()
        for state,position in (('paused',2),('playing',5),('playing',1)):
            self.owner.observe(track(state=state,current_time_s=position))
            await self.owner.render_step(); self.assert_capped()
        self.owner.pending_mode_commands.append((dict(mode='album-art',request_id='art'),Future()))
        await self.owner.render_step()
        self.owner.observe(track(track_id='next')); await self.owner.render_step()
        self.assertEqual(self.owner.fixture_trims,{'h6076':17}); self.assert_capped()
        row=collect(self.owner,'s',1)['lighting']['fixtures'][0]
        self.assertEqual(row['trim'],17)
        self.assertEqual(row['trim_semantics'],'session_output_ceiling_after_master')
        restarted=Autopilot(self.controller,Cache(self.timeline),client=Mock())
        self.assertEqual(collect(restarted,'s2',1)['lighting']['fixtures'][0]['trim'],100)

    async def test_active_effect_segmented_output_and_revoked_lease(self):
        self.timeline.cues.append(ChoreographyCue(time_s=.5,cue_type='effect',
            effect_config=EffectConfig(type='impact',duration=1.,target_devices=['h6076','h617a','zengge'])))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        position=[0.]; self.owner.clock.current_time=lambda:position[0]
        await self.trim(23)
        for t in (.1,.49,.5,.55,.65):
            position[0]=t; await self.owner.render_step(); self.assert_capped()
        self.assertTrue(self.owner.player._active_effects)
        old=OutputLease(self.owner)
        await self.trim(7)
        self.assertTrue(self.owner.player._active_effects)
        await self.owner.lease.set_device_color_mask('h6076',20,30,40,3)
        self.assertEqual(self.owner.lease.devices[0].segments[0],(20,30,40))
        for t in (.75,1.,1.5,2.):
            position[0]=t; await self.owner.render_step(); self.assert_capped()
        result=await old.set_brightness_dict({'h6076':100})
        self.assertFalse(result[0].success); self.assertLessEqual(self.devices[0].last_brightness,7)

    async def test_color_only_baseline_and_failed_trim_retry(self):
        light=self.owner.lease.devices[0]
        await self.trim(10)
        light.sent_level=None; light.authored_level=None
        await light.set_color_mask(1,2,3,1)
        self.assertEqual(self.devices[0].last_brightness,10)
        original=self.devices[0].set_brightness
        self.devices[0].set_brightness=AsyncMock(side_effect=RuntimeError('mock trim failure'))
        await self.trim(0)
        self.assertEqual(collect(self.owner,'s',1)['lighting']['fixtures'][0]['trim'],0)
        self.assertEqual(self.owner.output_brightness['h6076'],10)
        self.devices[0].set_brightness=original
        light.last_brightness_attempt-=1
        await self.owner.render_step(); self.assertEqual(self.devices[0].last_brightness,0)

    async def test_inflight_frame_finishes_before_trim_and_other_fixtures_receive_no_trim_writes(self):
        entered,release=asyncio.Event(),asyncio.Event()
        original=self.devices[0].set_brightness
        async def blocked(value):
            entered.set(); await release.wait(); return await original(value)
        self.devices[0].set_brightness=blocked
        self.owner.clock.current_time=lambda:0.
        self.owner.lease.devices[0].sent_level=None
        self.owner.lease.devices[0].last_brightness_attempt-=1
        rendering=asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(),1)
        future=enqueue(self.owner,'h6076',12)
        self.assertFalse(future.done()); self.assertEqual(self.owner.fixture_trims,{})
        release.set(); await rendering
        self.assertFalse(future.done())
        for device in self.devices[1:]:
            device.set_brightness=AsyncMock(wraps=device.set_brightness)
        await self.owner.render_step()
        self.assertTrue(future.done()); self.assertEqual(self.devices[0].last_brightness,12)
        for device in self.devices[1:]: device.set_brightness.assert_not_awaited()

    async def test_shutdown_hold_is_capped(self):
        await self.trim(3)
        async def wait():
            while not self.owner.closed: await asyncio.sleep(.01)
        self.owner.monitor=wait; self.owner.artwork_worker=wait
        await self.owner.run(duration=.06,reporter=Mock())
        self.assertEqual(self.devices[0].last_brightness,3)

    async def test_embedded_projector_effect_cache_uses_ceiling_after_master(self):
        adapter=ZenggeBleLight.__new__(ZenggeBleLight)
        adapter.name=adapter.short_name='zengge'; adapter.device_id='mock-zengge'; adapter.transport='mock'
        adapter._current_brightness=100
        adapter._device=Mock(is_connected=True,set_color=AsyncMock(return_value=0),set_brightness=AsyncMock(return_value=0))
        owner=Autopilot(UnifiedLightingController([adapter]),Cache(None),client=Mock())
        owner.master_brightness=50; owner.fixture_trims['zengge']=30
        light=owner.lease.devices[0]
        for raw,expected in ((100,30),(40,20),(0,0)):
            light.current_brightness=raw
            await owner.lease.set_colors({'zengge':(12,34,56)})
            adapter._device.set_color.assert_awaited_with(12,34,56,brightness=expected)
            self.assertEqual(owner.authored_brightness['zengge'],raw)


class TrimPower(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=power_fixtures.Power.asyncSetUp
    asyncTearDown=power_fixtures.Power.asyncTearDown
    enqueue=power_fixtures.Power.enqueue
    choose=power_fixtures.Power.choose
    on=power_fixtures.Power.on

    async def test_off_suppresses_trim_output_and_restores_segments_below_ceiling(self):
        await self.owner.lease.set_device_color_mask('h6076',20,30,40,3)
        await self.choose('off')
        counts=[len(d.events) for d in self.lights]
        future=enqueue(self.owner,'h6076',13)
        await self.owner.render_step()
        self.assertTrue(future.done())
        self.assertEqual([len(d.events) for d in self.lights],counts)
        self.owner.pending_mode_commands.append((dict(intent='set-master',master_brightness=50,request_id='dim'),Future()))
        await self.owner.render_step(); await self.on()
        self.assertEqual([d.last_brightness for d in self.lights],[13,30,20])
        self.assertTrue(any(e[0]=='mask' for e in self.lights[0].events[counts[0]:]))
        self.assertTrue(all(e[1]<=13 for e in self.lights[0].events[counts[0]:] if e[0]=='brightness'))


class TrimAPI(unittest.IsolatedAsyncioTestCase):
    asyncTearDown=mode_fixtures.Commands.asyncTearDown
    post=mode_fixtures.Commands.post

    async def asyncSetUp(self):
        await mode_fixtures.Commands.asyncSetUp(self)
        self.owner.controller.devices.append(MockUnifiedLight('Lamp','SIM',short_name='h6076'))
        self.owner.lease=OutputLease(self.owner)
        self.headers['X-RoomSync-Intent']='set-fixture-trim'

    async def test_auth_validation_dedup_conflict_restart_and_snapshot(self):
        request=dict(session_id=self.api.session,request_id='trim',intent='set-fixture-trim',fixture='h6076',trim=60)
        headers=dict(self.headers,Authorization='Bearer '+self.api.token)
        self.assertEqual((await self.post('/api/v1/fixture-trim',request))[0],403)
        for value in (-1,101,True,False,60.,'60',None,[],{}):
            self.assertEqual((await self.post('/api/v1/fixture-trim',dict(request,trim=value),headers))[0],400)
        for extra in ({'fixture':'unknown'},{'fixture':[]},{'power':'off'},{'intent':'set-master'}):
            self.assertEqual((await self.post('/api/v1/fixture-trim',dict(request,**extra),headers))[0],400)
        for change in ({'Origin':'https://evil.example'},{'Host':'evil.example'},{'Sec-Fetch-Site':'cross-site'}):
            self.assertEqual((await self.post('/api/v1/fixture-trim',request,dict(headers,**change)))[0],403)
        code,ack=await self.post('/api/v1/fixture-trim',request,headers)
        self.assertEqual(code,200); self.assertEqual(ack['trim'],60)
        await self.api.publish(self.owner)
        self.assertEqual(json.loads(self.api.body)['lighting']['fixtures'][0]['trim'],60)
        epoch=self.owner.epoch
        self.assertEqual((await self.post('/api/v1/fixture-trim',request,headers))[0],200)
        self.assertEqual(self.owner.epoch,epoch)
        self.assertEqual((await self.post('/api/v1/fixture-trim',dict(request,trim=0),headers))[1]['reason'],'request_id_conflict')
        self.assertEqual((await self.post('/api/v1/fixture-trim',dict(request,session_id='old',request_id='old'),headers))[1]['reason'],'engine_restarted')

    async def test_handler_only_enqueues_and_timeout_never_applies(self):
        self.running=False; await self.render
        request=dict(session_id=self.api.session,request_id='late',intent='set-fixture-trim',fixture='h6076',trim=0)
        headers=dict(self.headers,Authorization='Bearer '+self.api.token)
        self.assertEqual((await self.post('/api/v1/fixture-trim',request,headers))[1]['reason'],'engine_timeout')
        self.assertEqual(self.owner.fixture_trims,{})
        await self.owner.render_step(); self.assertEqual(self.owner.fixture_trims,{})
        future=enqueue(self.owner,'h6076',20)
        self.assertEqual(self.owner.fixture_trims,{})
        await self.owner.render_step(); self.assertTrue(future.done())
        self.assertEqual(self.owner.fixture_trims,{'h6076':20})
