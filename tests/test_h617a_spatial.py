"""Spatial effects and policy integration. Mocked fixtures and clocks only."""
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, Mock
from roomsync.spatial import strip_effect_frame, STRIP_MASK
from roomsync.effects import EffectConfig, EffectFrame, create_active_effect
from roomsync.choreography import (ChoreographyCue, ChoreographyTimeline,
    ChoreographyPlayer, SimulatedClock, DeviceLightingTarget)
from roomsync.unified import MockUnifiedLight, UnifiedLightingController
from roomsync.autopilot import Autopilot
from roomsync.state_api import collect
from roomsync.hardware_discovery import create_concert_controller
from tests.test_autopilot_cache import track

BASE={'h6076':(20,30,60),'h617a':(0,30,60),'zengge':(70,30,10)}
LEVELS=dict.fromkeys(BASE,35)

def scene(t=0,color=None):
    return ChoreographyCue(t,devices={k:DeviceLightingTarget(color or c,35) for k,c in BASE.items()})

def cue(kind='sweep',start=1,duration=4,targets=None,params=None):
    return ChoreographyCue(start,cue_type=kind,effect_config=EffectConfig(type=kind,duration=duration,
        target_devices=targets or ['all'],params=params or {}))

def expand(masks):
    result=[None]*15
    seen=0
    for color,mask in masks:
        assert mask and mask<=STRIP_MASK and not mask & seen
        seen |= mask
        for i in range(15):
            if mask & 1<<i: result[i]=color
    assert seen==STRIP_MASK
    return result

class Shapes(unittest.TestCase):
    def project(self,e,t):
        return strip_effect_frame(e,t,BASE,LEVELS,EffectFrame()).segment_masks['h617a']

    def test_sweep_moves_once_and_groups_at_most_three_colors(self):
        e=create_active_effect(EffectConfig(type='sweep',duration=4),0,BASE,LEVELS)
        centers=[]
        for t in (1,2,3):
            groups=self.project(e,t)
            self.assertLessEqual(len(groups),3)
            pixels=expand(groups)
            band=[i for i,c in enumerate(pixels) if c==e.sweep_color]
            centers.append(sum(band)/len(band))
        self.assertLess(centers[0],centers[1]);self.assertLess(centers[1],centers[2])
        self.assertEqual(self.project(e,4),[(BASE['h617a'],STRIP_MASK)])
        reverse=create_active_effect(EffectConfig(type='sweep',duration=4,params={'direction':'down'}),0,BASE,LEVELS)
        self.assertEqual(expand(self.project(reverse,1)),list(reversed(expand(self.project(e,1)))))

    def test_bloom_opens_holds_and_resolves_without_mutating_other_fixture_frame(self):
        e=create_active_effect(EffectConfig(type='bloom',duration=5),0,BASE,LEVELS)
        initial=EffectFrame({'h6076':(1,2,3)},{'h6076':10},{'h6076':[((1,2,3),127)]})
        original=deepcopy(initial)
        frame=strip_effect_frame(e,1,BASE,LEVELS,initial)
        self.assertEqual(initial,original)
        self.assertEqual(frame.segment_masks['h6076'],initial.segment_masks['h6076'])
        self.assertGreater(len(set(expand(self.project(e,1)))),1)
        self.assertEqual(len(self.project(e,2.5)),1)
        self.assertEqual(self.project(e,5),[(BASE['h617a'],STRIP_MASK)])

    def test_impact_keeps_blackout_and_peak_deadlines_and_restores_latest_base(self):
        e=create_active_effect(EffectConfig(type='impact',params={'blackout_duration':.35,
            'hold_duration':.25,'decay_duration':.75}),0,BASE,LEVELS)
        self.assertEqual(self.project(e,.34),[((0,0,0),STRIP_MASK)])
        peak=expand(self.project(e,.35))
        self.assertEqual(peak[7],e.impact_colors['h617a'])
        self.assertEqual(peak[0],BASE['h617a'])
        self.assertLessEqual(len(self.project(e,1.)),3)
        current={**BASE,'h617a':(80,50,20)}
        frame=strip_effect_frame(e,1.35,current,LEVELS,EffectFrame())
        self.assertEqual(frame.segment_masks['h617a'],[((80,50,20),STRIP_MASK)])

    def test_quiet_twinkle_and_short_bloom_are_not_forced_into_strip_animation(self):
        for kind,duration in (('twinkle',4),('bloom',.5)):
            e=create_active_effect(EffectConfig(type=kind,duration=duration),0,BASE,LEVELS)
            self.assertEqual(strip_effect_frame(e,.1,BASE,LEVELS,EffectFrame()).segment_masks,{})

class Player(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lights=[MockUnifiedLight(k,'SIM',short_name=k,sim_latency_ms=0) for k in BASE]
        self.strip=self.lights[1];self.strip.segment_control_enabled=True
        self.controller=UnifiedLightingController(self.lights)
        await self.controller.connect_all()
    async def asyncTearDown(self): await self.controller.disconnect_all()

    def player(self,cues):
        return ChoreographyPlayer(ChoreographyTimeline('spatial',cues=[scene(),*cues]),self.controller,SimulatedClock())

    async def test_sweep_mirroring_is_opt_in_and_cue_is_unchanged(self):
        authored=cue(targets=['h6076'])
        before=deepcopy(authored.to_dict())
        p=self.player([authored]);await p.step(0);await p.step(1);await p.step(1.5)
        self.assertTrue(self.strip.last_color_masks)
        self.assertGreater(len(set(self.strip.last_segment_colors.values())),1)
        self.assertEqual(authored.to_dict(),before)
        self.strip.last_color_masks.clear();self.strip.segment_control_enabled=False
        p=self.player([authored]);await p.step(0);await p.step(1);await p.step(1.5)
        self.assertFalse(self.strip.last_color_masks)

    async def test_rate_budget_no_redundant_holds_and_latest_base_restoration(self):
        p=self.player([cue('impact',params={'blackout_duration':0,'hold_duration':1,'decay_duration':1}),scene(1.6,(70,40,20))])
        await p.step(0);await p.step(1)
        count=len(self.strip.last_color_masks)
        for t in (1.05,1.1,1.2,1.5): await p.step(t)
        self.assertEqual(len(self.strip.last_color_masks),count)
        previous=count
        for t in (1.6,2,2.1,2.25,2.5,2.75,3,3.1):
            await p.step(t)
            self.assertLessEqual(len(self.strip.last_color_masks)-previous,3)
            previous=len(self.strip.last_color_masks)
        self.assertEqual(set(self.strip.last_segment_colors.values()),{(70,40,20)})
        self.assertEqual(p._current_colors['h617a'],(70,40,20))
        self.assertFalse(p._active_effects)

    async def test_sweep_pacing_pause_seek_and_orphan_preemption(self):
        p=self.player([cue(targets=['h6076']),cue('impact',start=2,targets=['h6076'])])
        await p.step(0);await p.step(1);await p.step(1.5)
        sent=len(self.strip.last_color_masks)
        for t in (1.51,1.6,1.7): await p.step(t)
        self.assertEqual(len(self.strip.last_color_masks),sent)
        p.clock.pause();await p.step(1.75)
        self.assertEqual(len(self.strip.last_color_masks),sent)
        p.clock.resume();await p.step(2)
        self.assertEqual(set(self.strip.last_segment_colors.values()),{BASE['h617a']})
        await p.step(.5)
        self.assertEqual(set(self.strip.last_segment_colors.values()),{BASE['h617a']})

    async def test_failed_restoration_is_retained_and_retried(self):
        p=self.player([cue('impact',params={'blackout_duration':0,'hold_duration':.2,'decay_duration':.2})])
        await p.step(0);await p.step(1)
        original=self.strip.set_color_mask
        self.strip.set_color_mask=AsyncMock(side_effect=RuntimeError('failed restore'))
        await p.step(1.4)
        self.assertTrue(p._active_effects)
        self.strip.set_color_mask=original
        await p.step(1.7)
        self.assertFalse(p._active_effects)
        self.assertEqual(set(self.strip.last_segment_colors.values()),{BASE['h617a']})

    async def test_legacy_accent_uses_same_colors_and_authored_duration(self):
        p=self.player([ChoreographyCue(1,cue_type='accent')])
        await p.step(0);await p.step(1)
        self.assertIsNone(p._active_accent)
        self.assertEqual(len(p._active_effects),1)
        self.assertAlmostEqual(p._active_effects[0].duration,.35)
        self.assertTrue(self.strip.last_color_masks)
        await p.step(1.35)
        self.assertFalse(p._active_effects)

    async def test_slow_writes_replan_at_expiry_without_replaying_peak_or_backlog(self):
        class Clock:
            position=0.
            def current_time(self): return self.position
            def is_paused(self): return False
        clock=Clock()
        timeline=ChoreographyTimeline('slow',cues=[scene(),cue('impact',params={
            'blackout_duration':0,'hold_duration':.15,'decay_duration':.2})])
        p=ChoreographyPlayer(timeline,self.controller,clock)
        await p.step()
        calls=[]
        original=self.strip.set_color_mask
        async def slow(r,g,b,mask):
            calls.append((clock.position,(r,g,b),mask))
            await original(r,g,b,mask)
            clock.position+=.2  # Deliberately much slower than measured ~30 ms.
            return 200
        self.strip.set_color_mask=slow
        clock.position=1.
        await p.step()
        self.assertLessEqual(len(calls),3)
        self.assertTrue(all(color==BASE['h617a'] for t,color,mask in calls if t>=1.35))
        self.assertTrue(p._active_effects)  # Final brightness still needs correction.
        await p.step()
        self.assertFalse(p._active_effects)
        self.assertEqual(self.strip.last_brightness,35)
        self.assertEqual(set(self.strip.last_segment_colors.values()),{BASE['h617a']})

    async def test_factory_enables_segments_in_the_main_build(self):
        enabled=await create_concert_controller(dry_run=True,h617a_segments=True)
        self.assertTrue(enabled.get_device('h617a').segment_control_enabled)
        default=await create_concert_controller(dry_run=True)
        self.assertTrue(default.get_device('h617a').segment_control_enabled)

class Policies(unittest.IsolatedAsyncioTestCase):
    async def test_chill_bounds_fifteen_distinct_colors_and_never_advances_unsent_peaks(self):
        strip=MockUnifiedLight('H617A','SIM',short_name='h617a',sim_latency_ms=0)
        strip.segment_control_enabled=True
        controller=UnifiedLightingController([strip]);await controller.connect_all()
        class Cache:
            def get(self,identity): return None
        owner=Autopilot(controller,Cache(),client=Mock())
        light=owner.lease.devices[0]
        try:
            await light.set_color(0,0,0);await light.set_brightness(0)
            owner.chill=True
            owner.chill_policy.begin(owner,True)
            for index in range(15):
                await light.set_color_mask(255,10+index*10,20+index*5,1<<index)
            await light.set_brightness(100)
            owner.chill_policy.end(owner)
            for step in range(8):
                now=100+step*.25
                before=dict(light.segments)
                sent=len(strip.last_color_masks)
                await owner.chill_policy.flush(owner,now,force=True)
                self.assertLessEqual(len(strip.last_color_masks)-sent,3)
                for index,color in light.segments.items():
                    self.assertLessEqual(abs(max(color)-max(before[index])),12)
                sent=len(strip.last_color_masks)
                await owner.chill_policy.flush(owner,now+.125)
                self.assertEqual(len(strip.last_color_masks),sent)
            self.assertTrue(all(max(c)>0 for c in light.segments.values()))
        finally: await controller.disconnect_all()

    async def test_real_player_runs_through_policies_and_api(self):
        strip=MockUnifiedLight('H617A','SIM',short_name='h617a',sim_latency_ms=0)
        strip.segment_control_enabled=True
        controller=UnifiedLightingController([strip]);await controller.connect_all()
        timeline=ChoreographyTimeline('test',cues=[scene(),cue('sweep',targets=['h617a'])])
        class Cache:
            def get(self,identity): return timeline
        owner=Autopilot(controller,Cache(),client=Mock())
        owner.observe(track());position=0
        owner.clock.current_time=lambda:position
        owner.master_brightness=50;owner.fixture_trims['h617a']=15
        owner.fixture_color_locks['h617a']=(255,0,0)
        try:
            for position in (0,1,1.5): await owner.render_step()
            self.assertLessEqual(strip.last_brightness,15)
            self.assertTrue(all(c[1:]==(0,0) for c in strip.last_segment_colors.values()))
            colors=collect(owner,'test',1)['lighting']['fixtures'][0]['segment_colors']
            self.assertEqual(len(colors),15)
            self.assertEqual(colors,[strip.last_segment_colors[i] for i in range(1,16)])
            owner.chill=True
            for position in (1.75,2,2.25): await owner.render_step(now=100+position)
            self.assertLessEqual(strip.last_brightness,15)
            self.assertEqual(len(owner.chill_policy.raw['h617a']['colors']),15)
            owner.power_gate.accept('off','off');await owner.render_step()
            before=strip.send_count
            position=3;await owner.render_step()
            self.assertEqual(strip.send_count,before)
            owner.power_gate.accept('on','on')
            await owner.render_step();await owner.render_step()
            self.assertEqual(owner.power_gate.phase,'completed')
            self.assertLessEqual(strip.last_brightness,15)
        finally: await controller.disconnect_all()
