"""RoomSync show model tests."""

from __future__ import annotations

import unittest
import sys
import roomsync.engine.show_model as show_model
import roomsync.engine.choreography as choreography
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from roomsync.engine.choreography import ChoreographyTimeline
from roomsync.maestro import generate_concert_show
from roomsync.audio.feature_recorder import SongFeatureProfile
from roomsync.audio.rhythm_analyzer import RhythmProfile
from roomsync.audio.rich_feature_recorder import RichFeatureProfile
from roomsync.engine.score_preview import ScorePreviewCache, build_score_preview
from roomsync.desktop.state_api import collect
from unittest.mock import AsyncMock
from roomsync.engine.autopilot import Autopilot
from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController

# --- test_show_model ---

"""
tests.test_show_model
~~~~~~~~~~~~~~~~~~~~~
Tests for the extracted show_model module and its compatibility re-exports
in roomsync.engine.choreography.
"""


class TestShowModelExtraction(unittest.TestCase):
    """Test show_model isolation and choreography compatibility re-exports."""

    def test_show_model_does_not_import_playback_machinery(self) -> None:
        """Verify show_model does not export or depend on runtime player or clocks."""
        self.assertFalse(hasattr(show_model, "ChoreographyPlayer"))
        self.assertFalse(hasattr(show_model, "TimelineClock"))
        self.assertFalse(hasattr(show_model, "SimulatedClock"))
        self.assertFalse(hasattr(show_model, "MonotonicClock"))
        self.assertFalse(hasattr(show_model, "CiderTimelineClock"))
        self.assertFalse(hasattr(show_model, "UnifiedLightingController"))

    def test_compatibility_re_exports_identity(self) -> None:
        """Verify choreography re-exports identical classes and functions from show_model."""
        self.assertIs(choreography.ROLE_PRIMARY_ATMOSPHERE, show_model.ROLE_PRIMARY_ATMOSPHERE)
        self.assertIs(choreography.ROLE_ACCENT_MOVEMENT, show_model.ROLE_ACCENT_MOVEMENT)
        self.assertIs(choreography.ROLE_BACKGROUND_SCENE, show_model.ROLE_BACKGROUND_SCENE)
        self.assertIs(choreography.EASING_MAP, show_model.EASING_MAP)
        self.assertIs(choreography.resolve_easing, show_model.resolve_easing)
        self.assertIs(choreography.DeviceLightingTarget, show_model.DeviceLightingTarget)
        self.assertIs(choreography.AccentConfig, show_model.AccentConfig)
        self.assertIs(choreography.ChoreographyCue, show_model.ChoreographyCue)
        self.assertIs(choreography.ChoreographySection, show_model.ChoreographySection)
        self.assertIs(choreography.ChoreographyTimeline, show_model.ChoreographyTimeline)
        self.assertIs(choreography.generate_contrast_accent, show_model.generate_contrast_accent)
        self.assertIs(choreography.load_timeline_json, show_model.load_timeline_json)
        self.assertIs(choreography.save_timeline_json, show_model.save_timeline_json)
        self.assertIs(choreography.find_matching_timeline, show_model.find_matching_timeline)
        self.assertIs(choreography.DEFAULT_CONCERT_PROTOTYPE_TIMELINE, show_model.DEFAULT_CONCERT_PROTOTYPE_TIMELINE)
        self.assertIs(choreography.format_timeline_preview, show_model.format_timeline_preview)

    def test_direct_show_model_instantiation_and_serialization(self) -> None:
        """Verify timeline construction and serialization directly via show_model."""
        target = show_model.DeviceLightingTarget(color=(255, 100, 50), brightness=80)
        cue = show_model.ChoreographyCue(
            time_s=1.5,
            label="Test Cue",
            devices={"h6076": target},
        )
        sec = show_model.ChoreographySection(name="Intro", start_s=0.0, end_s=5.0)
        tl = show_model.ChoreographyTimeline(
            title="Model Test",
            artist="Tester",
            duration_s=5.0,
            sections=[sec],
            cues=[cue],
        )

        d = tl.to_dict()
        self.assertEqual(d["title"], "Model Test")
        self.assertEqual(len(d["cues"]), 1)
        self.assertEqual(d["cues"][0]["devices"]["h6076"]["color"], [255, 100, 50])

        restored = show_model.ChoreographyTimeline.from_dict(d)
        self.assertEqual(restored.title, "Model Test")
        self.assertEqual(len(restored.cues), 1)
        self.assertEqual(restored.cues[0].devices["h6076"].color, (255, 100, 50))

    def test_transitive_import_isolation_in_fresh_process(self) -> None:
        """Verify importing roomsync.engine.show_model in a fresh process does not load hardware drivers or choreography."""
        import subprocess

        code = (
            "import sys\n"
            "import roomsync.engine.show_model\n"
            "forbidden = ['roomsync.hardware.unified', 'roomsync.engine.choreography', 'bleak', "
            "'roomsync.hardware.govee_lan', 'roomsync.hardware.govee_ble', 'roomsync.hardware.zengge_ble', "
            "'roomsync.hardware.h6076_ble', 'roomsync.engine.autopilot']\n"
            "loaded = [mod for mod in sys.modules if any(mod == f or mod.startswith(f + '.') for f in forbidden)]\n"
            "if loaded:\n"
            "    print('LEAKED:', loaded)\n"
            "    sys.exit(1)\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(
            res.returncode, 0, f"Hardware or runtime modules leaked into show_model: {res.stdout} {res.stderr}"
        )

    def test_effects_does_not_transitively_load_choreography(self) -> None:
        """Verify roomsync.engine.effects contrast accent generation uses show_model without loading choreography."""
        import subprocess

        code = (
            "import sys\n"
            "from roomsync.engine.effects import EffectConfig, create_active_effect\n"
            "cfg = EffectConfig(type='impact', preset='accent_flash')\n"
            "eff = create_active_effect(cfg, start_track_time_s=0.0, base_colors={'h6076': (10, 20, 30)}, base_brightness={'h6076': 50})\n"
            "frame = eff.evaluate(0.05, {'h6076': (10, 20, 30)}, {'h6076': 50})\n"
            "if 'roomsync.engine.choreography' in sys.modules:\n"
            "    print('CHOREOGRAPHY LEAKED INTO EFFECTS')\n"
            "    sys.exit(1)\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Choreography leaked into effects: {res.stdout} {res.stderr}")


# --- test_score_preview ---

"""Score observations only: Maestro show data, no player or lighting commands."""


ROOT = Path(__file__).resolve().parents[1]
_CACHED_DICT = None


def load():
    global _CACHED_DICT
    if _CACHED_DICT is None:
        p = SongFeatureProfile.load_json(str(ROOT / "roomsync" / "samples" / "profile.json"))
        r = RichFeatureProfile.load_json(str(ROOT / "roomsync" / "samples" / "rich_profile.json"))
        rh = RhythmProfile.load_json(str(ROOT / "roomsync" / "samples" / "rhythm_profile.json"))
        _CACHED_DICT = generate_concert_show(p, r, rh).timeline.to_dict()
    return ChoreographyTimeline.from_dict(_CACHED_DICT)


def snapshot():
    from roomsync.engine.autopilot import Autopilot
    from roomsync.audio.cider import CiderTrack
    from roomsync.hardware.unified import UnifiedLightingController

    timeline = load()
    owner = Autopilot(UnifiedLightingController([]), None, client=Mock())
    owner.track = CiderTrack(
        track_id="score-fixture",
        title=timeline.title,
        artist=timeline.artist,
        album="",
        duration_ms=timeline.duration_s * 1000,
        current_time_s=12,
        state="paused",
    )
    owner.clock = SimpleNamespace(current_track=owner.track, current_time=lambda: 12)
    owner.show = timeline
    owner.player = SimpleNamespace(timeline=timeline, clock=owner.clock)
    owner.signature = owner.player_signature = "score-fixture"
    owner.mode = "cached-concert"
    result = collect(owner, "score-fixture", 1)
    assert not owner.client.mock_calls
    assert not owner.output_colors and not owner.output_brightness
    return result


class ScoreActivityTests(unittest.TestCase):
    def test_audio_is_optional_and_preserves_lighting(self):
        timeline = SimpleNamespace(
            metadata={},
            cues=[SimpleNamespace(is_overlay=False, devices={"a": {}})],
            reconstruct_scene_at=lambda *_: ({"a": (10, 20, 30)}, {"a": 80}),
        )
        base = ScorePreviewCache().get(timeline, 120)
        self.assertNotIn("activity", base["samples"][0])
        fingerprint = dict(schema="spectral-order-signs-10ms-v1", words=[0] * 6000 + [0, 1, 2] * 2000)
        old = ScorePreviewCache().get(timeline, 120, fingerprint)["samples"]
        self.assertLess(old[0]["activity"], old[-1]["activity"])
        timeline.metadata["score_rms"] = list(reversed(range(120)))
        new = ScorePreviewCache().get(timeline, 120, fingerprint)["samples"]
        self.assertGreater(new[0]["activity"], new[-1]["activity"])
        self.assertTrue(all(s["color"] == "#0a141e" and s["level"] == 80 for s in old + new))


class ScorePreviewTests(unittest.TestCase):
    def test_real_show_uses_authored_base_scene_and_ignores_overlay_targets(self):
        timeline = load()
        original = json.dumps(timeline.to_dict(), sort_keys=True)
        preview = build_score_preview(timeline, timeline.duration_s)
        self.assertGreaterEqual(len(timeline.cues), 20)
        self.assertEqual(len(preview["samples"]), 120)
        colors, levels = timeline.reconstruct_scene_at(timeline.duration_s, ["h6076", "h617a", "zengge"])
        expected = "#{:02x}{:02x}{:02x}".format(*(round(sum(c[j] for c in colors.values()) / 3) for j in range(3)))
        self.assertEqual(preview["samples"][-1]["color"], expected)
        self.assertAlmostEqual(preview["samples"][-1]["level"], sum(levels.values()) / 3, places=3)
        self.assertGreater(len({s["color"] for s in preview["samples"]}), 15)
        self.assertGreater(
            max(s["level"] for s in preview["samples"]) - min(s["level"] for s in preview["samples"]), 30
        )
        self.assertEqual(json.dumps(timeline.to_dict(), sort_keys=True), original)
        for cue in timeline.cues:
            if cue.is_overlay:
                for target in cue.devices.values():
                    target.color, target.brightness = (255, 255, 255), 100
        self.assertEqual(build_score_preview(timeline, timeline.duration_s), preview)

    def test_cache_reuses_samples_and_invalidates_on_show_or_duration(self):
        timeline, cache = load(), ScorePreviewCache()
        with patch.object(timeline, "reconstruct_scene_at", wraps=timeline.reconstruct_scene_at) as reconstruct:
            first = cache.get(timeline, timeline.duration_s)
            self.assertIs(cache.get(timeline, timeline.duration_s), first)
            self.assertEqual(reconstruct.call_count, 120)
            cache.get(timeline, timeline.duration_s + 1)
            self.assertEqual(reconstruct.call_count, 240)
        self.assertIsNot(cache.get(load(), timeline.duration_s), first)
        self.assertIsNone(cache.get(None, timeline.duration_s))

    def test_unknown_brightness_is_unavailable(self):
        timeline = load()
        timeline.cues[0].devices["h6076"].brightness = None
        self.assertIsNone(build_score_preview(timeline, timeline.duration_s))

    def test_state_api_exposes_preview_without_output_commands(self):
        state = snapshot()
        self.assertTrue(state["show"]["active"])
        self.assertGreaterEqual(len(state["show"]["events"]), 20)
        self.assertEqual(len(state["show"]["score_preview"]["samples"]), 120)
        self.assertEqual(state["show"]["score_preview"]["duration_s"], state["playback"]["duration_s"])
        json.dumps(state, allow_nan=False)


# --- test_segment_output ---

"""Segment observations use mocked adapters; no hardware or Cider."""


class Cache:
    def get(self, identity):
        return None


class SegmentOutput(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lamp = MockUnifiedLight("Lamp", "SIM", short_name="H6076", sim_latency_ms=0)
        await self.lamp.connect()
        self.owner = Autopilot(UnifiedLightingController([self.lamp]), Cache())
        self.light = self.owner.lease.devices[0]

    async def asyncTearDown(self):
        await self.lamp.disconnect()

    def colors(self):
        return collect(self.owner, "test", 1)["lighting"]["fixtures"][0]["segment_colors"]

    async def test_partial_whole_failed_and_color_lock(self):
        self.assertEqual(self.colors(), [None] * 7)
        await self.light.set_color_mask(255, 0, 0, 1)
        self.assertEqual(self.colors(), [(255, 0, 0)] + [None] * 6)
        before = self.colors()
        await self.light.set_color_mask(0, 0, 255, 64)
        self.assertEqual(before, [(255, 0, 0)] + [None] * 6)  # Snapshot owns its list.
        self.assertEqual(self.colors()[-1], (0, 0, 255))
        await self.light.set_color(10, 20, 30)
        self.assertEqual(self.colors(), [(10, 20, 30)] * 7)
        self.owner.fixture_color_locks["h6076"] = (0, 255, 0)
        await self.light.set_color_mask(0, 80, 120, 2)
        self.assertEqual(self.colors()[1], (0, 120, 0))
        self.assertEqual(self.light.segments[1], (0, 80, 120))
        prior = self.colors()
        self.lamp.set_color_mask = AsyncMock(side_effect=RuntimeError("failed"))
        with self.assertRaises(RuntimeError):
            await self.light.set_color_mask(255, 255, 255, 127)
        self.assertEqual(self.colors(), prior)

    async def test_off_virtual_scene_and_power_restore(self):
        await self.light.set_color(10, 20, 30)
        self.owner.power_gate.enabled = False
        await self.light.set_color_mask(255, 0, 0, 1)
        self.assertEqual(self.colors(), [(10, 20, 30)] * 7)
        self.assertEqual(self.light.segments[0], (255, 0, 0))
        self.owner.power_gate.enabled = True
        self.owner.fixture_color_locks["h6076"] = (0, 0, 255)
        await self.light.power_write("set_color_mask", (255, 0, 0, 1), self.owner.epoch, self.owner.power_gate.revision)
        self.assertEqual(self.colors()[0], (0, 0, 255))
        self.assertEqual(self.colors()[1:], [(10, 20, 30)] * 6)
        self.lamp.set_color_mask = AsyncMock(side_effect=RuntimeError("failed restore"))
        with self.assertRaises(RuntimeError):
            await self.light.power_write(
                "set_color_mask", (255, 255, 255, 127), self.owner.epoch, self.owner.power_gate.revision
            )
        self.assertEqual(self.colors()[0], (0, 0, 255))


if __name__ == "__main__":
    unittest.main()
