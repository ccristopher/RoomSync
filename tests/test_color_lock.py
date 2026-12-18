"""Color policy integration with mocked fixtures only."""
import unittest
from concurrent.futures import Future
from unittest.mock import AsyncMock
from roomsync.autopilot import OutputLease
from roomsync.state_api import collect
from tests import test_master_control as master
from tests import test_power_control as power
from tests import test_fixture_trim as trim
from tests.test_autopilot_cache import track


def command(owner,color,reset=False):
    f=Future()
    owner.pending_mode_commands.append((dict(intent='set-fixture-color',fixture='h6076',color_lock=color,reset_trim=reset,request_id=str(len(owner.mode_commands))),f))
    return f

class Color(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=master.MasterOutput.asyncSetUp
    asyncTearDown=master.MasterOutput.asyncTearDown

    async def test_scene_coordinates_intensity_segments_and_auto(self):
        before=dict(self.owner.scene_colors)
        command(self.owner,[255,0,0]); await self.owner.render_step()
        self.assertEqual(self.owner.scene_colors,before)
        self.assertEqual(self.devices[0].last_color,(max(before['h6076']),0,0))
        self.assertEqual(self.devices[1].last_color,before['h617a'])
        await self.owner.lease.set_device_color_mask('h6076',0,0,0,1)
        await self.owner.lease.set_device_color_mask('h6076',0,128,255,2)
        self.assertEqual(self.owner.lease.devices[0].segments[0],(0,0,0))
        self.assertEqual(self.owner.lease.devices[0].segments[1],(0,128,255))
        self.assertEqual(self.owner.output_color('h6076',(0,0,0)),(0,0,0))
        self.assertEqual(self.owner.output_color('h6076',(0,128,255)),(255,0,0))
        self.owner.fixture_trims['h6076']=20
        command(self.owner,[0,255,0]); await self.owner.render_step()
        self.assertEqual(self.owner.fixture_trims['h6076'],20)
        command(self.owner,None,True); await self.owner.render_step()
        self.assertIsNone(self.owner.fixture_color_locks['h6076'])
        self.assertEqual(self.owner.fixture_trims['h6076'],100)

    async def test_persistence_blackouts_brightness_and_stale_lease(self):
        old=OutputLease(self.owner)
        command(self.owner,[255,0,0]); await self.owner.render_step()
        for level in (0,100,20):
            await self.owner.lease.set_brightness_dict({'h6076':level})
            self.assertEqual(self.devices[0].last_brightness,level)
        for mode in ('album-art','concert'):
            self.owner.pending_mode_commands.append((dict(mode=mode,request_id=mode),Future()))
            self.owner.observe(track(track_id='next')); await self.owner.render_step()
            self.assertEqual(collect(self.owner,'s',1)['lighting']['fixtures'][0]['color_lock'],(255,0,0))
        result=await old.set_colors({'h6076':(255,255,255)})
        self.assertFalse(result[0].success)

    async def test_active_impact_keeps_color_lock_and_brightness_envelope(self):
        from roomsync.choreography import ChoreographyCue
        from roomsync.effects import EffectConfig
        self.timeline.cues.append(ChoreographyCue(time_s=.5,cue_type='effect',
            effect_config=EffectConfig(type='impact',duration=1.,target_devices=['h6076'])))
        self.timeline.cues.sort(key=lambda c:c.time_s)
        position=[0.]; self.owner.clock.current_time=lambda:position[0]
        command(self.owner,[255,0,0]); await self.owner.render_step()
        levels=[]
        for t in (.49,.5,.55,.65,.75,1.,1.5,2.):
            position[0]=t; await self.owner.render_step()
            self.assertEqual(self.devices[0].last_color[1:],(0,0))
            self.assertEqual(self.owner.output_brightness['h6076'],self.owner.output_level('h6076',self.owner.authored_brightness['h6076']))
            levels.append(self.devices[0].last_brightness)
        self.assertGreater(len(set(levels)),1)

    async def test_failed_dispatch_retries_and_unsafe_deferred_adapter_rejected(self):
        device=self.devices[0]; original=device.set_color
        original_mask=device.set_color_mask
        device.set_color_mask=AsyncMock(side_effect=RuntimeError("mock color failure"))
        device.set_color=AsyncMock(side_effect=RuntimeError('mock color failure'))
        command(self.owner,[255,0,0]); await self.owner.render_step()
        self.assertEqual(self.owner.fixture_color_locks['h6076'],(255,0,0))
        self.assertIn('h6076',self.owner._color_changed)
        device.set_color=original; device.set_color_mask=original_mask; self.owner._color_changed['h6076']-=1
        await self.owner.render_step(); self.assertNotIn('h6076',self.owner._color_changed)
        device.double_send=True
        f=command(self.owner,[0,255,0]); await self.owner.render_step()
        self.assertEqual(f.result()['status'],'rejected')
        self.assertEqual(self.owner.fixture_color_locks['h6076'],(255,0,0))

class PowerColor(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=power.Power.asyncSetUp
    asyncTearDown=power.Power.asyncTearDown
    enqueue=power.Power.enqueue
    choose=power.Power.choose
    on=power.Power.on
    async def test_off_and_segmented_restore_respect_color_trim(self):
        await self.choose('off'); counts=[len(d.events) for d in self.lights]
        command(self.owner,[255,0,0]); self.owner.fixture_trims['h6076']=10
        await self.owner.render_step()
        self.assertEqual(counts,[len(d.events) for d in self.lights])
        await self.on()
        self.assertLessEqual(self.lights[0].last_brightness,10)
        self.assertEqual(self.lights[0].last_color[1:],(0,0))

class API(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=trim.TrimAPI.asyncSetUp
    asyncTearDown=trim.TrimAPI.asyncTearDown
    post=trim.TrimAPI.post
    async def test_scoped_auth_validation_receipts_and_auto(self):
        headers=dict(self.headers,Authorization='Bearer '+self.api.token)
        headers['X-RoomSync-Intent']='set-fixture-color'
        request=dict(session_id=self.api.session,request_id='color',intent='set-fixture-color',fixture='h6076',color_lock=[255,0,0])
        self.assertEqual((await self.post('/api/v1/fixture-color',request))[0],403)
        for rgb in ([True,0,0],[256,0,0],[1,2], 'red',{}):
            self.assertEqual((await self.post('/api/v1/fixture-color',dict(request,color_lock=rgb),headers))[0],400)
        self.assertEqual((await self.post('/api/v1/fixture-color',request,headers))[0],200)
        self.assertEqual((await self.post('/api/v1/fixture-color',request,headers))[0],200)
        self.assertEqual((await self.post('/api/v1/fixture-color',dict(request,color_lock=None),headers))[1]['reason'],'request_id_conflict')
        self.owner.fixture_trims['h6076']=30
        self.assertEqual((await self.post('/api/v1/fixture-color',dict(request,request_id='auto',color_lock=None,reset_trim=True),headers))[0],200)
        self.assertIsNone(self.owner.fixture_color_locks['h6076']); self.assertEqual(self.owner.fixture_trims['h6076'],100)
