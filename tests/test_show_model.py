"""
tests.test_show_model
~~~~~~~~~~~~~~~~~~~~~
Tests for the extracted show_model module and its compatibility re-exports
in roomsync.choreography.
"""

from __future__ import annotations

import unittest
import sys

import roomsync.show_model as show_model
import roomsync.choreography as choreography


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
        """Verify importing roomsync.show_model in a fresh process does not load hardware drivers or choreography."""
        import subprocess
        code = (
            "import sys\n"
            "import roomsync.show_model\n"
            "forbidden = ['roomsync.unified', 'roomsync.choreography', 'bleak', "
            "'roomsync.govee_lan', 'roomsync.govee_ble', 'roomsync.zengge_ble', "
            "'roomsync.h6076_ble', 'roomsync.autopilot']\n"
            "loaded = [mod for mod in sys.modules if any(mod == f or mod.startswith(f + '.') for f in forbidden)]\n"
            "if loaded:\n"
            "    print('LEAKED:', loaded)\n"
            "    sys.exit(1)\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Hardware or runtime modules leaked into show_model: {res.stdout} {res.stderr}")

    def test_effects_does_not_transitively_load_choreography(self) -> None:
        """Verify roomsync.effects contrast accent generation uses show_model without loading choreography."""
        import subprocess
        code = (
            "import sys\n"
            "from roomsync.effects import EffectConfig, create_active_effect\n"
            "cfg = EffectConfig(type='impact', preset='accent_flash')\n"
            "eff = create_active_effect(cfg, start_track_time_s=0.0, base_colors={'h6076': (10, 20, 30)}, base_brightness={'h6076': 50})\n"
            "frame = eff.evaluate(0.05, {'h6076': (10, 20, 30)}, {'h6076': 50})\n"
            "if 'roomsync.choreography' in sys.modules:\n"
            "    print('CHOREOGRAPHY LEAKED INTO EFFECTS')\n"
            "    sys.exit(1)\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Choreography leaked into effects: {res.stdout} {res.stderr}")


if __name__ == "__main__":
    unittest.main()
