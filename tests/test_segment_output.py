"""Segment observations use mocked adapters; no hardware or Cider."""
import unittest
from unittest.mock import AsyncMock
from roomsync.autopilot import Autopilot
from roomsync.state_api import collect
from roomsync.unified import MockUnifiedLight, UnifiedLightingController

class Cache:
    def get(self, identity): return None

class SegmentOutput(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lamp=MockUnifiedLight('Lamp','SIM',short_name='H6076',sim_latency_ms=0)
        await self.lamp.connect()
        self.owner=Autopilot(UnifiedLightingController([self.lamp]),Cache())
        self.light=self.owner.lease.devices[0]

    async def asyncTearDown(self):
        await self.lamp.disconnect()

    def colors(self):
        return collect(self.owner,'test',1)['lighting']['fixtures'][0]['segment_colors']

    async def test_partial_whole_failed_and_color_lock(self):
        self.assertEqual(self.colors(),[None]*7)
        await self.light.set_color_mask(255,0,0,1)
        self.assertEqual(self.colors(),[(255,0,0)]+[None]*6)
        before=self.colors()
        await self.light.set_color_mask(0,0,255,64)
        self.assertEqual(before,[(255,0,0)]+[None]*6)  # Snapshot owns its list.
        self.assertEqual(self.colors()[-1],(0,0,255))
        await self.light.set_color(10,20,30)
        self.assertEqual(self.colors(),[(10,20,30)]*7)
        self.owner.fixture_color_locks['h6076']=(0,255,0)
        await self.light.set_color_mask(0,80,120,2)
        self.assertEqual(self.colors()[1],(0,120,0))
        self.assertEqual(self.light.segments[1],(0,80,120))
        prior=self.colors()
        self.lamp.set_color_mask=AsyncMock(side_effect=RuntimeError('failed'))
        with self.assertRaises(RuntimeError):
            await self.light.set_color_mask(255,255,255,127)
        self.assertEqual(self.colors(),prior)

    async def test_off_virtual_scene_and_power_restore(self):
        await self.light.set_color(10,20,30)
        self.owner.power_gate.enabled=False
        await self.light.set_color_mask(255,0,0,1)
        self.assertEqual(self.colors(),[(10,20,30)]*7)
        self.assertEqual(self.light.segments[0],(255,0,0))
        self.owner.power_gate.enabled=True
        self.owner.fixture_color_locks['h6076']=(0,0,255)
        await self.light.power_write('set_color_mask',(255,0,0,1),self.owner.epoch,self.owner.power_gate.revision)
        self.assertEqual(self.colors()[0],(0,0,255))
        self.assertEqual(self.colors()[1:],[(10,20,30)]*6)
        self.lamp.set_color_mask=AsyncMock(side_effect=RuntimeError('failed restore'))
        with self.assertRaises(RuntimeError):
            await self.light.power_write('set_color_mask',(255,255,255,127),self.owner.epoch,self.owner.power_gate.revision)
        self.assertEqual(self.colors()[0],(0,0,255))
