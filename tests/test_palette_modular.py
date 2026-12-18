"""
tests.test_palette_modular
~~~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests verifying the modular extraction of palette responsibilities into
roomsync.palette and the removal of deprecated optical_gamut.
"""

from __future__ import annotations

import colorsys
import subprocess
import sys
import unittest

from roomsync.artwork_identity import ArtworkSnapshot
from roomsync.palette import (
    PALETTES,
    derive_palette_from_artwork_color,
    derive_stage_palette_from_artwork,
    select_curated_palette_for_track,
)


class TestPaletteFunctions(unittest.TestCase):
    """Verify palette selection and artwork derivation in roomsync.palette."""

    def test_curated_palette_metadata_matches(self):
        self.assertEqual(select_curated_palette_for_track("Estranged", "beabadoobee"), "indie_twilight")
        self.assertEqual(select_curated_palette_for_track("Radio", "beabadoobee"), "warm_nostalgia")
        self.assertEqual(select_curated_palette_for_track("Pimple", "ILLIT"), "dreamy_ethereal")
        self.assertEqual(select_curated_palette_for_track("Random Track", "Artist"), "concert_standard")

    def test_derive_palette_from_artwork_color(self):
        pal = derive_palette_from_artwork_color((0, 180, 220), name="Cyan Cover")
        self.assertEqual(pal["name"], "Cyan Cover Harmony")
        for stage in ("opening", "verse", "buildup", "drop", "breakdown"):
            self.assertIn("h6076", pal[stage])
            self.assertIn("h617a", pal[stage])
            self.assertIn("zengge", pal[stage])
            zc = pal[stage]["zengge"]
            self.assertTrue(all(isinstance(c, int) and 0 <= c <= 255 for c in zc))
        # Drop preserves cyan base hue on zengge without being steered to rose
        drop_zc = pal["drop"]["zengge"]
        drop_h, _, _ = colorsys.rgb_to_hsv(*(c / 255.0 for c in drop_zc))
        self.assertAlmostEqual(drop_h * 360.0, 190.9, delta=2.0)

    def test_derive_stage_palette_from_artwork(self):
        snap = ArtworkSnapshot(
            identity=("test_id", "Title", "Artist", "Album", 180000),
            token="a" * 64,
            primary=(210, 45, 65),
            secondary=(30, 110, 220),
            source="artwork-dominant-and-accent",
            quality=(0.5, 0.5, 0.5, 0.3),
        )
        pal = derive_stage_palette_from_artwork(snap)
        self.assertEqual(pal["name"], "Artwork Hybrid v1")
        self.assertIn("opening", pal)
        self.assertIn("verse", pal)
        self.assertIn("drop", pal)
        # ZENGGE backdrop preserves secondary blue hue without artificial rose steering
        sec_h, _, _ = colorsys.rgb_to_hsv(*(c / 255.0 for c in snap.secondary))
        zc_verse = pal["verse"]["zengge"]
        zc_h, _, _ = colorsys.rgb_to_hsv(*(c / 255.0 for c in zc_verse))
        self.assertAlmostEqual(sec_h * 360.0, zc_h * 360.0, delta=2.0)
        for stage, entry in pal.items():
            if isinstance(entry, dict) and "zengge" in entry:
                zc = entry["zengge"]
                self.assertTrue(all(isinstance(ch, int) and 0 <= ch <= 255 for ch in zc))


class TestImportDecoupling(unittest.TestCase):
    """Verify that importing ambient and palette stays lightweight and decoupled."""

    def test_curated_palettes_available(self):
        for key in ("concert_standard", "indie_twilight", "warm_nostalgia", "dreamy_ethereal", "cyber_neon"):
            self.assertIn(key, PALETTES)

    def test_ambient_isolation(self):
        cmd = [
            sys.executable, "-c",
            "import sys, roomsync.ambient; "
            "assert 'roomsync.choreography' not in sys.modules"
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_palette_isolation(self):
        cmd = [
            sys.executable, "-c",
            "import sys, roomsync.palette; "
            "assert 'roomsync.choreography' not in sys.modules"
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
