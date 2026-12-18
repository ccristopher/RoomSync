"""Connection lifecycle uses mocked fixtures, without contacting hardware."""
import asyncio
from concurrent.futures import Future
import unittest
from unittest.mock import AsyncMock
from tests.test_power_control import Power, Light
from tests.test_mode_control import Commands
from roomsync.autopilot import OutputLease


class Connections(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=Power.asyncSetUp
    asyncTearDown=Power.asyncTearDown
    enqueue=Power.enqueue
    choose=Power.choose
    on=Power.on
    def request(self, connected):
        future=Future()
        self.owner.pending_mode_commands.append((dict(intent='set-fixture-connection',
            fixture='h6076',connected=connected,request_id=f'connection-{len(self.owner.mode_commands)}'),future))
        return future

    async def test_disconnect_gates_auto_reconnect_power_and_reconnect_restores_scene(self):
        future=self.request(False)
        await self.owner.render_step()
        self.assertEqual(future.result()['status'],'acknowledged')
        self.assertFalse(self.lights[0].is_connected)
        self.lights[0].auto_reconnect=True
        self.lights[0].set_color=AsyncMock(wraps=self.lights[0].set_color)
        await self.owner.lease.devices[0].set_color(1,2,3)
        await self.choose('off'); await self.on()
        self.lights[0].set_color.assert_not_awaited()
        player=self.owner.player
        future=self.request(True)
        await self.owner.render_step(); await self.owner.render_step()
        self.assertEqual(future.result()['status'],'acknowledged')
        self.assertTrue(self.lights[0].is_connected)
        self.assertNotIn('h6076',self.owner.disconnected_fixtures)
        self.assertEqual(self.owner.power_gate.devices['h6076']['status'],'completed')
        self.assertIs(player,self.owner.player)

    async def test_strip_only_startup_skips_missing_lamps_until_manual_connect(self):
        await self.controller.disconnect_all()
        floor,strip,projector=self.lights
        connect=floor.connect
        for lamp in (floor,projector):
            lamp.auto_reconnect=True
            lamp.connect=AsyncMock(side_effect=RuntimeError('out of range'))
        await self.owner.connect_fixtures()
        self.assertEqual(self.owner.disconnected_fixtures,{'h6076','zengge'})
        projector.auto_reconnect=False
        self.owner.api_output.clear()
        results=await self.owner.lease.set_colors({'zengge':(20,40,60)})
        self.assertTrue(results and all(result.success for result in results))
        self.assertEqual(self.owner.scene_colors['zengge'],(20,40,60))
        self.assertNotIn('zengge',self.owner.api_output)
        self.assertFalse(projector.is_connected)
        for light in self.lights:
            light.events.clear()
        self.owner.lease=OutputLease(self.owner)
        await self.owner.lease.set_brightness_dict(dict(h6076=50,h617a=60,zengge=70))
        await self.choose('off'); await self.on()
        self.assertIn(('brightness',60),strip.events)
        for lamp in (floor,projector):
            self.assertEqual(lamp.events,[])
        floor.connect=connect
        future=self.request(True)
        await self.owner.render_step()
        self.assertEqual(future.result()['status'],'acknowledged')
        self.assertEqual(self.owner.disconnected_fixtures,{'zengge'})

    async def test_failed_connect_stays_gated_and_can_retry(self):
        self.lights[0].connect=AsyncMock(side_effect=RuntimeError('radio unavailable'))
        future=self.request(True); await self.owner.render_step()
        self.assertEqual(future.result()['status'],'rejected')
        self.assertIn('radio unavailable',future.result()['reason'])
        self.assertIn('h6076',self.owner.disconnected_fixtures)
        self.lights[0].connect=AsyncMock(return_value=0)
        future=self.request(True); await self.owner.render_step()
        self.assertEqual(future.result()['status'],'acknowledged')

    async def test_manual_disconnect_supersedes_late_startup_without_cancelling_peers(self):
        await self.controller.disconnect_all()
        floor, strip, projector = self.lights
        started, release = asyncio.Event(), asyncio.Event()
        original = floor.connect

        async def slow_start():
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # A native operation can finish despite a cancellation request.
                await release.wait()
            return await original()

        floor.connect = slow_start
        startup = asyncio.create_task(self.owner.connect_fixtures())
        await asyncio.wait_for(started.wait(), 1)
        future = self.request(False)
        try:
            await asyncio.wait_for(self.owner.render_step(), 1)
            self.assertIn('h6076', self.owner.disconnected_fixtures)
            self.assertFalse(future.done())
        finally:
            release.set()
            await asyncio.wait_for(startup, 1)
        await self.settle(future)
        self.assertEqual(future.result()['status'], 'acknowledged')
        self.assertFalse(floor.is_connected)
        self.assertIn('h6076', self.owner.disconnected_fixtures)
        self.assertTrue(strip.is_connected and projector.is_connected)

    async def settle(self, future):
        async def render_until_done():
            while not future.done():
                await self.owner.render_step()
                await asyncio.sleep(.001)
        await asyncio.wait_for(render_until_done(), 1)

    async def test_slow_connect_does_not_block_power_and_queued_disconnect(self):
        floor, strip, _ = self.lights
        await floor.disconnect()
        release = asyncio.Event()
        connect = floor.connect

        async def blocked():
            await release.wait()
            return await connect()

        floor.connect = blocked
        first = self.request(True)
        try:
            await asyncio.wait_for(self.owner.render_step(), 1)
            self.assertFalse(first.done())
            second = self.request(False)
            await asyncio.wait_for(self.choose('off'), 1)
            self.assertFalse(strip.powered)
            self.assertFalse(second.done())
        finally:
            release.set()
        await self.settle(second)
        self.assertEqual(first.result()['status'], 'acknowledged')
        self.assertEqual(second.result()['status'], 'acknowledged')
        self.assertFalse(floor.is_connected)

    async def test_no_output_between_queued_connect_and_disconnect(self):
        floor = self.lights[0]
        await floor.disconnect()
        floor.events.clear()
        first, second = self.request(True), self.request(False)
        await self.settle(second)
        self.assertEqual(first.result()['status'], 'acknowledged')
        self.assertEqual(second.result()['status'], 'acknowledged')
        self.assertFalse(floor.is_connected)
        self.assertEqual(floor.events, [])

    async def test_shutdown_drains_connection_tasks_and_rejects_pending_requests(self):
        floor = self.lights[0]
        await floor.disconnect()
        floor.connect = asyncio.Event().wait
        first, second = self.request(True), self.request(False)
        await asyncio.wait_for(self.owner.render_step(), 1)
        self.owner.closed = True
        await asyncio.wait_for(self.owner.apply_connection_commands(), 1)
        for future in (first, second):
            self.assertEqual(future.result()['reason'], 'engine_stopped')
        self.assertFalse(self.owner._connection_tasks)

    async def test_disconnect_waits_for_inflight_output(self):
        entered,release=asyncio.Event(),asyncio.Event()
        original=self.lights[0].set_color_mask
        async def blocked(*args):
            entered.set(); await release.wait(); return await original(*args)
        self.lights[0].set_color_mask=blocked
        self.owner.scene_colors.clear()
        self.owner._last_ambient=-float('inf')
        self.owner.selected_mode='album-art'
        self.owner.mode='album-art-ambient'
        task=asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(),1)
        future=self.request(False)
        self.assertTrue(self.lights[0].is_connected)
        release.set(); await task
        self.assertFalse(future.done())
        await self.owner.render_step()
        self.assertFalse(self.lights[0].is_connected)


class ConnectionAPI(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=Commands.asyncSetUp
    asyncTearDown=Commands.asyncTearDown
    post=Commands.post
    async def test_authenticated_connection_and_validation(self):
        light=Light('h6076'); await light.connect()
        self.owner.controller.devices.append(light)
        self.owner.lease=OutputLease(self.owner)
        self.headers['X-RoomSync-Intent']='set-fixture-connection'
        _,capability=await self.post('/api/v1/control-session',{})
        headers=dict(self.headers,Authorization='Bearer '+capability['token'])
        request=dict(session_id=capability['session_id'],request_id='disconnect',
            intent='set-fixture-connection',fixture='h6076',connected=False)
        self.assertEqual((await self.post('/api/v1/fixture-connection',request))[0],403)
        self.assertEqual((await self.post('/api/v1/fixture-connection',dict(request,connected=0),headers))[0],400)
        self.assertEqual((await self.post('/api/v1/fixture-connection',dict(request,fixture='unknown'),headers))[0],400)
        code,result=await self.post('/api/v1/fixture-connection',request,headers)
        self.assertEqual(code,200); self.assertEqual(result['status'],'acknowledged')
        self.assertFalse(light.is_connected)
        self.assertEqual((await self.post('/api/v1/fixture-connection',request,headers))[0],200)
