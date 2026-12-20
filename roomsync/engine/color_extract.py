"""
roomsync.engine.color_extract
~~~~~~~~~~~~~~~~~~~~~~
Album artwork color extraction and caching for RoomSync.

Extracts an attractive, representative, vibrant RGB color from album artwork
using a deterministic, zero-randomness algorithm.

Key Features:
  - Downscales image for fast (<5ms), deterministic processing
  - Disqualifies extreme blacks, washed-out whites, and dull grays when vibrant alternatives exist
  - Uses a tuned vibrancy scoring metric balancing color prevalence, saturation, and luminance
  - Gracefully falls back for monochrome/grayscale art
  - Two-tier caching (in-memory fast cache + persistent local disk cache)
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
import logging
from pathlib import Path
from typing import Optional, Union
import urllib.error
import urllib.request

try:
    from PIL import Image
except ImportError:
    Image = None  # Handled at runtime with helpful error

logger = logging.getLogger(__name__)

DEFAULT_CACHE_DIR = Path.home() / ".roomsync" / "artwork_cache"


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ColorCandidate:
    """Evaluated color candidate from an image bin."""

    r: int
    g: int
    b: int
    count: int
    saturation: float
    lightness: float
    value: float
    is_vibrant: bool
    score: float


# ---------------------------------------------------------------------------
# RGB / HSL / HSV Color Math
# ---------------------------------------------------------------------------


def rgb_to_hsl_hsv(r: int, g: int, b: int) -> tuple[float, float, float, float]:
    """
    Convert RGB (0-255) to:
      - hsv_saturation (0.0 to 1.0)
      - hsl_saturation (0.0 to 1.0)
      - hsl_lightness (0.0 to 1.0)
      - hsv_value (0.0 to 1.0)
    """
    rf = r / 255.0
    gf = g / 255.0
    bf = b / 255.0

    mx = max(rf, gf, bf)
    mn = min(rf, gf, bf)
    c = mx - mn

    # Value & Lightness
    v = mx
    lightness = (mx + mn) / 2.0

    # HSV Saturation
    s_hsv = (c / mx) if mx > 0.0 else 0.0

    # HSL Saturation
    if 0.0 < lightness < 1.0:
        s_hsl = c / (1.0 - abs(2.0 * lightness - 1.0))
    else:
        s_hsl = 0.0

    return s_hsv, s_hsl, lightness, v


# ---------------------------------------------------------------------------
# Color Extraction Algorithm
# ---------------------------------------------------------------------------


def extract_dominant_vibrant_color(
    image_input: Union[bytes, io.BytesIO, Path, str, "Image.Image"],
    sample_size: int = 100,
) -> tuple[int, int, int]:
    """
    Extract a deterministic, attractive, vibrant RGB color from album art.

    Parameters
    ----------
    image_input: Raw image bytes, file path, BytesIO, or PIL Image.
    sample_size: Width and height to resize before histogram analysis (default: 100x100).

    Returns
    -------
    tuple[int, int, int]: (R, G, B) with values in range 0-255.
    """
    if Image is None:
        raise RuntimeError("Pillow is required for album art color extraction. Run: py -m pip install pillow")

    # 1. Load image into PIL and convert to RGB
    if isinstance(image_input, Image.Image):
        img = image_input
    elif isinstance(image_input, (str, Path)):
        img = Image.open(str(image_input))
    elif isinstance(image_input, (bytes, bytearray)):
        img = Image.open(io.BytesIO(image_input))
    elif hasattr(image_input, "read"):
        img = Image.open(image_input)
    else:
        raise TypeError(f"Unsupported image input type: {type(image_input)}")

    if img.mode != "RGB":
        img = img.convert("RGB")

    # 2. Resize to deterministic fixed bounding box
    img_resized = img.resize((sample_size, sample_size), Image.Resampling.BILINEAR)
    raw_bytes = img_resized.tobytes()

    # 3. Bin colors into 16-level per channel buckets (4 bits per channel)
    # This groups similar colors while keeping fast deterministic accumulation
    bins: dict[tuple[int, int, int], list[int]] = {}  # key -> [count, sum_r, sum_g, sum_b]

    for i in range(0, len(raw_bytes), 3):
        r = raw_bytes[i]
        g = raw_bytes[i + 1]
        b = raw_bytes[i + 2]
        key = (r >> 4, g >> 4, b >> 4)
        if key in bins:
            b_data = bins[key]
            b_data[0] += 1
            b_data[1] += r
            b_data[2] += g
            b_data[3] += b
        else:
            bins[key] = [1, r, g, b]

    # 4. Evaluate candidates
    vibrant_candidates: list[ColorCandidate] = []
    neutral_candidates: list[ColorCandidate] = []

    for key, (count, sum_r, sum_g, sum_b) in bins.items():
        avg_r = int(round(sum_r / count))
        avg_g = int(round(sum_g / count))
        avg_b = int(round(sum_b / count))

        s_hsv, s_hsl, lightness, v = rgb_to_hsl_hsv(avg_r, avg_g, avg_b)

        # Filters:
        # A. Disqualify extreme black: Value < 0.16 or Lightness < 0.12
        is_extreme_black = (v < 0.16) or (lightness < 0.12)

        # B. Disqualify blown-out near-white and pale cream/cool-white paper tones
        is_near_white = (lightness > 0.90 and s_hsl < 0.20) or (min(avg_r, avg_g, avg_b) >= 175 and s_hsv <= 0.28)

        # C. Dull gray check: Saturation < 0.22
        is_dull_gray = s_hsv < 0.22

        is_vibrant = not is_extreme_black and not is_near_white and not is_dull_gray

        if is_vibrant:
            # Vibrancy score formula:
            # - count^0.65 balances area dominance against small punchy accent colors
            # - saturation^1.7 rewards rich, vivid hues
            # - lightness penalty peaks around 0.55 (optimal LED rendition)
            lightness_factor = max(0.15, 1.0 - abs(lightness - 0.55) * 1.3)
            score = (count**0.65) * (s_hsv**1.7) * lightness_factor

            vibrant_candidates.append(
                ColorCandidate(
                    r=avg_r,
                    g=avg_g,
                    b=avg_b,
                    count=count,
                    saturation=s_hsv,
                    lightness=lightness,
                    value=v,
                    is_vibrant=True,
                    score=score,
                )
            )
        elif lightness > 0.05:
            # Fallback neutral candidate (e.g. for monochrome or white covers)
            score = float(count) * (0.85 + 0.15 * v)
            neutral_candidates.append(
                ColorCandidate(
                    r=avg_r,
                    g=avg_g,
                    b=avg_b,
                    count=count,
                    saturation=s_hsv,
                    lightness=lightness,
                    value=v,
                    is_vibrant=False,
                    score=score,
                )
            )

    # 5. Deterministic Selection
    if vibrant_candidates:
        # Sort by score descending, breaking ties with count, saturation, r, g, b
        vibrant_candidates.sort(
            key=lambda c: (c.score, c.count, c.saturation, c.r, c.g, c.b),
            reverse=True,
        )
        best = vibrant_candidates[0]
        return best.r, best.g, best.b

    if neutral_candidates:
        # Grayscale or low-saturation album art
        neutral_candidates.sort(
            key=lambda c: (c.score, c.count, c.r, c.g, c.b),
            reverse=True,
        )
        best = neutral_candidates[0]
        return best.r, best.g, best.b

    # Safe fallback if image is completely extreme black/white
    return 240, 220, 200


# ---------------------------------------------------------------------------
# Artwork Cache
# ---------------------------------------------------------------------------


class ArtworkColorCache:
    """
    Two-tier caching for album art downloads and extracted RGB colors.

    Level 1: Fast in-memory dictionary.
    Level 2: On-disk directory storing image bytes and color JSON metadata.
    """

    def __init__(self, cache_dir: Optional[Union[str, Path]] = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self._memory_cache: dict[str, tuple[int, int, int]] = {}

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.warning("Could not create artwork cache directory %s: %s", self.cache_dir, exc)

    def _url_to_hash(self, url: str) -> str:
        """Deterministic 16-character SHA-256 hash for cache keying."""
        return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]

    def get_cached_color(self, url: str) -> Optional[tuple[int, int, int]]:
        """Check if color is cached in memory or on disk without network download."""
        if not url:
            return None

        # 1. Memory cache hit
        if url in self._memory_cache:
            return self._memory_cache[url]

        # 2. Disk cache hit
        h = self._url_to_hash(url)
        meta_file = self.cache_dir / f"{h}.json"
        if meta_file.is_file():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                col = tuple(data.get("color", []))
                if len(col) == 3 and all(isinstance(c, int) and 0 <= c <= 255 for c in col):
                    self._memory_cache[url] = (col[0], col[1], col[2])
                    return self._memory_cache[url]
            except Exception as exc:
                logger.debug("Failed reading cache metadata %s: %s", meta_file, exc)

        return None

    def get_color_for_artwork(
        self,
        url: str,
        timeout: float = 5.0,
    ) -> tuple[int, int, int]:
        """
        Retrieve extracted color for artwork URL.
        Returns cached color if present; otherwise downloads image, extracts color,
        caches results, and returns RGB.
        """
        cached = self.get_cached_color(url)
        if cached is not None:
            return cached

        h = self._url_to_hash(url)
        img_file = self.cache_dir / f"{h}.img"

        # Download if image file does not exist locally
        if not img_file.is_file():
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "RoomSync/1.0 (Album Art Color Extraction)"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = resp.read()
                    try:
                        img_file.write_bytes(data)
                    except Exception as w_exc:
                        logger.debug("Failed to write artwork file %s: %s", img_file, w_exc)
            except Exception as dl_exc:
                logger.warning("Failed to download artwork from %s: %s", url, dl_exc)
                # Fallback neutral color on download failure
                return 240, 220, 200

        # Extract color
        try:
            rgb = extract_dominant_vibrant_color(img_file)
        except Exception as ex_exc:
            logger.warning("Color extraction failed for %s: %s", url, ex_exc)
            rgb = (240, 220, 200)

        # Update caches
        self._memory_cache[url] = rgb
        meta_file = self.cache_dir / f"{h}.json"
        try:
            meta_data = {
                "url": url,
                "color": list(rgb),
            }
            meta_file.write_text(json.dumps(meta_data, indent=2), encoding="utf-8")
        except Exception as m_exc:
            logger.debug("Failed to write cache metadata %s: %s", meta_file, m_exc)

        return rgb
