"""Score observations only: Maestro V6 show data, no player or lighting commands."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from roomsync.choreography import ChoreographyTimeline
from roomsync.concert_generator import generate_concert_show
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.rhythm_analyzer import RhythmProfile
from roomsync.rich_feature_recorder import RichFeatureProfile
from roomsync.score_preview import ScorePreviewCache, build_score_preview
from roomsync.state_api import collect

ROOT = Path(__file__).resolve().parents[1]
_CACHED_DICT = None


def load():
    global _CACHED_DICT
    if _CACHED_DICT is None:
        p = SongFeatureProfile.load_json(str(ROOT / 'features' / 'beabadoobee_Estranged.json'))
        r = RichFeatureProfile.load_json(str(ROOT / 'features_rich' / 'beabadoobee_Estranged.json'))
        rh = RhythmProfile.load_json(str(ROOT / 'features_rhythm' / 'beabadoobee_Estranged.json'))
        _CACHED_DICT = generate_concert_show(p, r, rh).timeline.to_dict()
    return ChoreographyTimeline.from_dict(_CACHED_DICT)


def snapshot():
    from roomsync.autopilot import Autopilot
    from roomsync.cider import CiderTrack
    from roomsync.unified import UnifiedLightingController
    timeline = load()
    owner = Autopilot(UnifiedLightingController([]), None, client=Mock())
    owner.track = CiderTrack(track_id='score-fixture', title=timeline.title, artist=timeline.artist, album='',
        duration_ms=timeline.duration_s * 1000, current_time_s=12, state='paused')
    owner.clock = SimpleNamespace(current_track=owner.track, current_time=lambda: 12)
    owner.show = timeline
    owner.player = SimpleNamespace(timeline=timeline, clock=owner.clock)
    owner.signature = owner.player_signature = 'score-fixture'
    owner.mode = 'cached-concert'
    result = collect(owner, 'score-fixture', 1)
    assert not owner.client.mock_calls
    assert not owner.output_colors and not owner.output_brightness
    return result


class ScoreActivityTests(unittest.TestCase):
    def test_audio_is_optional_and_preserves_lighting(self):
        timeline = SimpleNamespace(metadata={}, cues=[SimpleNamespace(is_overlay=False, devices={'a': {}})],
                                   reconstruct_scene_at=lambda *_: ({'a': (10, 20, 30)}, {'a': 80}))
        base = ScorePreviewCache().get(timeline, 120)
        self.assertNotIn('activity', base['samples'][0])
        fingerprint = dict(schema='spectral-order-signs-10ms-v1',
                           words=[0]*6000 + [0, 1, 2]*2000)
        old = ScorePreviewCache().get(timeline, 120, fingerprint)['samples']
        self.assertLess(old[0]['activity'], old[-1]['activity'])
        timeline.metadata['score_rms'] = list(reversed(range(120)))
        new = ScorePreviewCache().get(timeline, 120, fingerprint)['samples']
        self.assertGreater(new[0]['activity'], new[-1]['activity'])
        self.assertTrue(all(s['color'] == '#0a141e' and s['level'] == 80 for s in old + new))


class ScorePreviewTests(unittest.TestCase):
    def test_real_show_uses_authored_base_scene_and_ignores_overlay_targets(self):
        timeline = load()
        original = json.dumps(timeline.to_dict(), sort_keys=True)
        preview = build_score_preview(timeline, timeline.duration_s)
        self.assertGreater(len(timeline.cues), 40)
        self.assertEqual(len(preview['samples']), 120)
        colors, levels = timeline.reconstruct_scene_at(timeline.duration_s, ['h6076', 'h617a', 'zengge'])
        expected = '#{:02x}{:02x}{:02x}'.format(*(round(sum(c[j] for c in colors.values()) / 3) for j in range(3)))
        self.assertEqual(preview['samples'][-1]['color'], expected)
        self.assertAlmostEqual(preview['samples'][-1]['level'], sum(levels.values()) / 3, places=3)
        self.assertGreater(len({s['color'] for s in preview['samples']}), 15)
        self.assertGreater(max(s['level'] for s in preview['samples']) - min(s['level'] for s in preview['samples']), 30)
        self.assertEqual(json.dumps(timeline.to_dict(), sort_keys=True), original)
        for cue in timeline.cues:
            if cue.is_overlay:
                for target in cue.devices.values():
                    target.color, target.brightness = (255, 255, 255), 100
        self.assertEqual(build_score_preview(timeline, timeline.duration_s), preview)

    def test_cache_reuses_samples_and_invalidates_on_show_or_duration(self):
        timeline, cache = load(), ScorePreviewCache()
        with patch.object(timeline, 'reconstruct_scene_at', wraps=timeline.reconstruct_scene_at) as reconstruct:
            first = cache.get(timeline, timeline.duration_s)
            self.assertIs(cache.get(timeline, timeline.duration_s), first)
            self.assertEqual(reconstruct.call_count, 120)
            cache.get(timeline, timeline.duration_s + 1)
            self.assertEqual(reconstruct.call_count, 240)
        self.assertIsNot(cache.get(load(), timeline.duration_s), first)
        self.assertIsNone(cache.get(None, timeline.duration_s))

    def test_unknown_brightness_is_unavailable(self):
        timeline = load()
        timeline.cues[0].devices['h6076'].brightness = None
        self.assertIsNone(build_score_preview(timeline, timeline.duration_s))

    def test_state_api_exposes_preview_without_output_commands(self):
        state = snapshot()
        self.assertTrue(state['show']['active'])
        self.assertGreater(len(state['show']['events']), 40)
        self.assertEqual(len(state['show']['score_preview']['samples']), 120)
        self.assertEqual(state['show']['score_preview']['duration_s'], state['playback']['duration_s'])
        json.dumps(state, allow_nan=False)


if __name__ == '__main__':
    unittest.main()
