"""V6C.4A: verified show presentation, mocked metadata and fixtures only."""
from concurrent.futures import Future
from copy import deepcopy
import unittest
from unittest.mock import Mock

from roomsync.album_art import musical_levels, scene_levels, KEYS
from roomsync.autopilot import Autopilot, OutputLease
from roomsync.choreography import ChoreographyTimeline
from roomsync.unified import UnifiedLightingController
from tests.test_autopilot_cache import track, show
from tests.test_power_control import Light


def timeline():
    data = show()
    data['cues'] = [
        dict(time_s=0, devices={'all': dict(color=[255, 0, 0], brightness=20)}),
        dict(time_s=2, transition_s=4, easing='smoothstep',
             devices={'all': dict(color=[0, 255, 0], brightness=100)}),
        dict(time_s=7, devices={'all': dict(color=[0, 0, 0], brightness=0)}),
    ]
    return ChoreographyTimeline.from_dict(data)


class Presentation(unittest.TestCase):
    def test_scene_fade_sparse_inheritance_and_blackout_floor(self):
        t = timeline(); before = deepcopy(t.to_dict())
        self.assertEqual(scene_levels(t, 4)['h6076'], 60)
        self.assertEqual(musical_levels(t, 4, dict.fromkeys(KEYS, 20))['h6076'], 32)
        self.assertEqual(musical_levels(t, 9, dict.fromkeys(KEYS, 20))['h6076'], 14)
        t.cues[1].devices['h617a'] = t.cues[0].devices['all']
        self.assertEqual(scene_levels(t, 6)['h617a'], 20)
        del t.cues[1].devices['h617a']
        self.assertEqual(t.to_dict(), before)

    def test_only_gentle_blooms_affect_brightness_and_only_their_targets(self):
        t = timeline(); t.cues = t.cues[:1]
        from roomsync.choreography import ChoreographyCue
        from roomsync.effects import EffectConfig
        bloom = ChoreographyCue(time_s=1, cue_type='bloom', effect_config=EffectConfig(
            type='bloom', duration=4, target_devices=['h6076'], color=(255,255,255)))
        t.cues.append(bloom)
        base = musical_levels(t, 0, dict.fromkeys(KEYS, 20))
        peak = musical_levels(t, 3, dict.fromkeys(KEYS, 20))
        self.assertGreater(peak['h6076'], base['h6076'])
        self.assertEqual(peak['h617a'], base['h617a'])
        self.assertEqual(musical_levels(t, 6, dict.fromkeys(KEYS, 20)), base)
        for kind in ('impact', 'accent_flash', 'concert_drop', 'climax_impact', 'twinkle', 'sweep'):
            bloom.effect_config = EffectConfig(type=kind)
            self.assertEqual(musical_levels(t, 2, dict.fromkeys(KEYS, 20)), base)
        for params in ({}, {'attack_curve': 'instant'}, {'release_curve': 'cut'}):
            bloom.effect_config = EffectConfig(type='bloom', duration=.4 if not params else 4, params=params)
            self.assertEqual(musical_levels(t, 2, dict.fromkeys(KEYS, 20)), base)

    def test_global_brightness_survives_color_only_override(self):
        t = timeline()
        from roomsync.choreography import DeviceLightingTarget
        t.cues[1].devices['h6076'] = DeviceLightingTarget((3,4,5))
        self.assertEqual(scene_levels(t, 6)['h6076'], 100)


class Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.timeline = timeline()
        self.cache = Mock(); self.cache.get.return_value = self.timeline
        self.lights = [Light(key) for key in KEYS]
        self.controller = UnifiedLightingController(self.lights)
        await self.controller.connect_all()
        self.owner = Autopilot(self.controller, self.cache, client=Mock())
        self.owner.selected_mode = 'album-art'
        self.owner.observe(track())
        self.position = 0
        self.owner.clock.current_time = lambda: self.position
        self.colors = dict.fromkeys(KEYS, (25, 50, 75))
        self.owner.ambient.frame = Mock(return_value=(self.colors, dict.fromkeys(KEYS, 20), (50,25,75)))

    async def asyncTearDown(self):
        self.assertFalse(self.owner.client.mock_calls)
        await self.controller.disconnect_all()

    async def frame(self, wall, position=None):
        if position is not None: self.position = position
        await self.owner.render_step(wall)

    async def command(self, **request):
        f = Future()
        self.owner.pending_mode_commands.append((dict(request_id=str(len(self.owner.mode_commands)), **request), f))
        await self.owner.render_step(110)
        self.assertEqual(f.result()['status'], 'acknowledged')

    async def test_music_changes_brightness_without_concert_colors_or_player(self):
        before = deepcopy(self.timeline.to_dict())
        levels = []
        for i in range(65):
            await self.frame(100+i/8, i/8)
            levels.append(self.owner.scene_brightness['h6076'])
            self.assertEqual(self.owner.scene_colors['h617a'], self.colors['h617a'])
        self.assertGreater(max(levels)-min(levels), 10)
        self.assertTrue(all(abs(b-a) <= 1 for a,b in zip(levels,levels[1:])))
        self.assertTrue(all(v > 0 for v in levels))
        self.assertIsNone(self.owner.player)
        self.assertEqual(self.owner.show_starts, 0)
        self.assertEqual(self.timeline.to_dict(), before)
        self.assertLessEqual(self.owner.ambient.frame.call_count, 17)

    async def test_controls_off_restore_and_stale_lease(self):
        await self.frame(100)
        old = OutputLease(self.owner)
        await self.command(intent='set-master', master_brightness=50)
        await self.command(intent='set-fixture-trim', fixture='h6076', trim=8)
        await self.command(intent='set-fixture-color', fixture='h6076', color_lock=[255,0,0], reset_trim=False)
        await self.frame(111, 5)
        self.assertLessEqual(self.lights[0].last_brightness, 8)
        self.assertEqual(self.lights[0].last_color[1:], (0,0))
        self.assertEqual(self.lights[1].last_brightness, self.owner.output_level('h617a', self.owner.scene_brightness['h617a']))
        self.assertFalse((await old.set_colors({'h6076': (255,255,255)}))[0].success)
        await self.command(intent='set-power', power='off')
        counts = [len(d.events) for d in self.lights]
        await self.frame(112, 9)
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        await self.command(intent='set-power', power='on')
        await self.frame(113)
        self.assertEqual(self.owner.power_gate.phase, 'completed')
        self.assertLessEqual(self.lights[0].last_brightness, 8)

    async def test_switches_and_seeks_keep_clock_and_current_position(self):
        await self.frame(100, 5)
        clock = self.owner.clock
        await self.command(mode='concert')
        self.assertIs(self.owner.player.clock, clock)
        self.assertGreaterEqual(self.owner.player._last_cue_idx, 1)
        await self.command(mode='album-art')
        self.assertIsNone(self.owner.player)
        self.assertIs(self.owner.clock, clock)
        await self.frame(111, 1)  # Backward seek samples current show, no cue replay.
        self.assertEqual(self.owner.scene_colors['h617a'], self.colors['h617a'])
        self.assertIsNone(self.owner.content_session)
        self.assertIsNone(self.owner.automatic_generation)

    async def test_missing_show_or_invalid_clock_preserves_ambient(self):
        self.owner.show = None
        await self.frame(100)
        self.assertEqual(self.owner.scene_brightness, dict.fromkeys(KEYS, 20))
        self.owner.show = self.timeline
        self.owner.clock.current_track = None
        await self.frame(101, 5)
        self.assertEqual(self.owner.scene_brightness, dict.fromkeys(KEYS, 20))

    async def test_new_eligible_show_at_current_position_and_pause_resume(self):
        self.owner.show = None
        self.cache.get.return_value = None
        self.owner.provisional = {'timeline': show()}
        await self.frame(100, 5)
        self.assertEqual(self.owner.scene_brightness['h6076'], 20)
        self.owner.provisional = None
        self.cache.get.return_value = self.timeline
        self.owner.observe(track(current_time_s=5))
        await self.frame(101, 5)
        self.assertIs(self.owner.show, self.timeline)
        self.assertIsNone(self.owner.player)
        for i in range(1, 17): await self.frame(101+i/8, 5)
        self.assertGreater(self.owner.scene_brightness['h6076'], 25)
        self.owner.observe(track(current_time_s=5, state='paused'))
        for i in range(17, 49): await self.frame(101+i/8, 5)
        held = dict(self.owner.scene_brightness)
        await self.frame(109, 5)
        self.assertEqual(self.owner.scene_brightness, held)
        self.owner.observe(track(current_time_s=5, state='playing'))
        await self.frame(110, 6)
        self.assertIsNone(self.owner.player)
        self.assertIsNone(self.owner.content_session)
