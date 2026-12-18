"""
tests.test_color_extract
~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for deterministic album artwork color extraction and caching.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from PIL import Image

from roomsync.color_extract import (
    extract_dominant_vibrant_color,
    rgb_to_hsl_hsv,
    ArtworkColorCache,
)


def _create_solid_image(r: int, g: int, b: int, size: tuple[int, int] = (64, 64)) -> Image.Image:
    """Helper to create a solid RGB image."""
    return Image.new("RGB", size, (r, g, b))


def _create_composite_image(
    bg_color: tuple[int, int, int],
    fg_color: tuple[int, int, int],
    fg_box: tuple[int, int, int, int],
    size: tuple[int, int] = (100, 100),
) -> Image.Image:
    """Helper to create an image with a background color and foreground accent rectangle."""
    img = Image.new("RGB", size, bg_color)
    fg = Image.new("RGB", (fg_box[2] - fg_box[0], fg_box[3] - fg_box[1]), fg_color)
    img.paste(fg, (fg_box[0], fg_box[1]))
    return img


class TestColorMath(unittest.TestCase):
    def test_rgb_to_hsl_hsv_pure_red(self):
        s_hsv, s_hsl, lightness, v = rgb_to_hsl_hsv(255, 0, 0)
        self.assertEqual(s_hsv, 1.0)
        self.assertEqual(s_hsl, 1.0)
        self.assertEqual(lightness, 0.5)
        self.assertEqual(v, 1.0)

    def test_rgb_to_hsl_hsv_black_and_white(self):
        s_hsv_k, _, l_k, v_k = rgb_to_hsl_hsv(0, 0, 0)
        self.assertEqual(s_hsv_k, 0.0)
        self.assertEqual(l_k, 0.0)
        self.assertEqual(v_k, 0.0)

        s_hsv_w, _, l_w, v_w = rgb_to_hsl_hsv(255, 255, 255)
        self.assertEqual(s_hsv_w, 0.0)
        self.assertEqual(l_w, 1.0)
        self.assertEqual(v_w, 1.0)


class TestColorExtraction(unittest.TestCase):
    def test_solid_vibrant_red(self):
        img = _create_solid_image(220, 20, 30)
        r, g, b = extract_dominant_vibrant_color(img)
        # Should match vibrant red bucket
        self.assertGreater(r, 200)
        self.assertLess(g, 50)
        self.assertLess(b, 50)

    def test_avoid_extreme_black_background(self):
        # 80% black background, 20% vibrant cyan accent
        img = _create_composite_image(
            bg_color=(5, 5, 8),
            fg_color=(0, 210, 230),
            fg_box=(20, 20, 80, 80),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # Black should be disqualified in favor of the vibrant cyan accent
        self.assertGreater(b, 180)
        self.assertGreater(g, 160)
        self.assertLess(r, 40)

    def test_avoid_near_white_background(self):
        # 80% white background, 20% vibrant magenta accent
        img = _create_composite_image(
            bg_color=(250, 252, 255),
            fg_color=(230, 20, 140),
            fg_box=(25, 25, 75, 75),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # White should be disqualified in favor of vibrant magenta
        self.assertGreater(r, 180)
        self.assertGreater(b, 100)
        self.assertLess(g, 50)

    def test_avoid_dull_gray_when_vibrant_exists(self):
        # Dull gray background (128, 130, 132), vibrant gold accent (240, 180, 10)
        img = _create_composite_image(
            bg_color=(128, 130, 132),
            fg_color=(240, 180, 10),
            fg_box=(30, 30, 70, 70),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # Gold accent should win over dull gray
        self.assertGreater(r, 200)
        self.assertGreater(g, 150)
        self.assertLess(b, 50)

    def test_grayscale_album_fallback(self):
        # Monochromatic cover with varying grays
        img = _create_composite_image(
            bg_color=(40, 40, 40),
            fg_color=(180, 180, 180),
            fg_box=(20, 20, 80, 80),
        )
        r, g, b = extract_dominant_vibrant_color(img)
        # Should gracefully return a clean balanced gray without crashing
        self.assertLessEqual(abs(r - g), 5)
        self.assertLessEqual(abs(g - b), 5)
        self.assertTrue(30 <= r <= 200)

    def test_determinism(self):
        # Running extraction 5 times on the same image yields identical results
        img = _create_composite_image(
            bg_color=(20, 30, 40),
            fg_color=(210, 85, 45),
            fg_box=(20, 20, 80, 80),
        )
        results = [extract_dominant_vibrant_color(img) for _ in range(5)]
        self.assertTrue(all(res == results[0] for res in results))


class TestArtworkCache(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.tmp_path = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_memory_and_disk_cache(self):
        cache = ArtworkColorCache(cache_dir=self.tmp_path)
        test_url = "https://example.com/artwork/album1.jpg"

        # Initially not cached
        self.assertIsNone(cache.get_cached_color(test_url))

        # Create an image file directly in the cache to simulate a download
        h = cache._url_to_hash(test_url)
        img_path = self.tmp_path / f"{h}.img"
        test_img = _create_solid_image(50, 150, 220)
        test_img.save(img_path, format="JPEG")

        # Now get_color_for_artwork should extract from the local file and write cache
        rgb = cache.get_color_for_artwork(test_url)
        self.assertGreater(rgb[2], rgb[0])  # Blue dominant

        # Memory cache should now hit
        self.assertEqual(cache.get_cached_color(test_url), rgb)

        # Disk metadata JSON should exist
        meta_file = self.tmp_path / f"{h}.json"
        self.assertTrue(meta_file.is_file())

        # Reinstantiate new cache pointing to same directory (simulating restart)
        new_cache = ArtworkColorCache(cache_dir=self.tmp_path)
        self.assertEqual(new_cache.get_cached_color(test_url), rgb)


if __name__ == "__main__":
    unittest.main()
