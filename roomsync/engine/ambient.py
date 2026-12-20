"""Standalone album-art ambience: deterministic palettes and slow room motion."""

from collections import Counter, OrderedDict
import colorsys
from dataclasses import dataclass
import io
import math
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from roomsync.engine.color_extract import extract_dominant_vibrant_color


@dataclass(frozen=True)
class AmbientPalette:
    dominant: tuple
    accent: tuple
    source: str
    # Chromatic fraction, primary/secondary area support, hue distance / 360.
    quality: tuple = ()


FALLBACK = AmbientPalette((200, 105, 48), (146, 65, 103), "warm-neutral-fallback")


def _rgb(h, s, v):
    return tuple(round(c * 255) for c in colorsys.hsv_to_rgb(h % 1, s, v))


def _comfortable(color):
    h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in color))
    color = _rgb(h, min(0.90, max(0.35, s)), min(0.86, max(0.42, v)))
    # Limit perceptual luminance as well as channel peak; yellows otherwise
    # appear much brighter than a blue at the same HSV value.
    linear = [(c / 255 / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4) for c in color]
    luminance = sum(a * b for a, b in zip(linear, (0.2126, 0.7152, 0.0722)))
    return tuple(round(c * min(1, math.sqrt(0.32 / max(0.001, luminance)))) for c in color)


def _is_chromatic_pixel(p):
    _, s, _ = colorsys.rgb_to_hsv(*(c / 255 for c in p))
    return s > 0.22 and max(p) > 45 and not (min(p) >= 175 and s <= 0.28)


def _comfortable_neutral(color):
    """Shape neutral or lightly tinted whites/grays for comfortable LED output."""
    r, g, b = color
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    # Map input value [0..1] to a comfortable ambient LED range [0.33..0.82]:
    # black -> ~84, charcoal -> ~115, mid-gray -> ~147, light-gray -> ~182, white -> ~209.
    target_v = min(0.84, max(0.33, 0.33 + 0.49 * v))
    if max(color) - min(color) <= 3 or s < 0.015:
        level = round(target_v * 255)
        return (level, level, level)
    # Preserve gentle warm/cool white and cream undertones without inflating saturation.
    target_s = min(0.22, s * (0.85 if v >= 0.75 else 0.75))
    return _rgb(h, target_s, target_v)


def _neutral_bins(neutral_pixels):
    grouped = {}
    for r, g, b in neutral_pixels:
        key = (r >> 4, g >> 4, b >> 4)
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = [1, r, g, b]
        else:
            entry[0] += 1
            entry[1] += r
            entry[2] += g
            entry[3] += b
    result = []
    for count, sum_r, sum_g, sum_b in grouped.values():
        avg_r = sum_r / count
        avg_g = sum_g / count
        avg_b = sum_b / count
        result.append((count, sum_r, sum_g, sum_b, avg_r, avg_g, avg_b, max(avg_r, avg_g, avg_b) / 255.0))
    return result


def _within_neutral_neighborhood(a, b):
    _, _, _, _, ar, ag, ab, av = a
    _, _, _, _, br, bg, bb, bv = b
    return abs(av - bv) <= 0.16 and ((ar - br) ** 2 + (ag - bg) ** 2 + (ab - bb) ** 2) <= 42**2


def _extract_neutral_palette(pixels):
    """Extract a faithful white, cream, gray, or soft dark neutral palette."""
    neutral_pixels = [p for p in pixels if not _is_chromatic_pixel(p)] or list(pixels)
    bins = _neutral_bins(neutral_pixels)
    total = len(neutral_pixels)
    bright_fraction = sum(entry[0] for entry in bins if entry[7] >= 0.72) / total
    prefer_bright = bright_fraction >= 0.35

    best = None
    best_cluster = None
    for center in bins:
        cluster = [entry for entry in bins if _within_neutral_neighborhood(center, entry)]
        neigh_count = sum(entry[0] for entry in cluster)
        score = neigh_count * (1.15 if (prefer_bright and center[7] >= 0.72) else 1.0)
        rank = (score, center[0], center[7], center[4], center[5], center[6])
        if best is None or rank > best:
            best = rank
            best_cluster = cluster

    primary_count = sum(entry[0] for entry in best_cluster)
    primary_rgb = (
        round(sum(entry[1] for entry in best_cluster) / primary_count),
        round(sum(entry[2] for entry in best_cluster) / primary_count),
        round(sum(entry[3] for entry in best_cluster) / primary_count),
    )
    dominant_rgb = _comfortable_neutral(primary_rgb)
    pr, pg, pb = primary_rgb
    pv = max(primary_rgb) / 255.0

    outside = [
        entry
        for entry in bins
        if abs(entry[7] - pv) > 0.08 or ((entry[4] - pr) ** 2 + (entry[5] - pg) ** 2 + (entry[6] - pb) ** 2) > 24**2
    ]
    accent_rgb = None
    if outside:
        best_sec = None
        best_sec_cluster = None
        best_sec_count = 0
        for center in outside:
            cluster = [entry for entry in outside if _within_neutral_neighborhood(center, entry)]
            neigh_count = sum(entry[0] for entry in cluster)
            rank = (neigh_count, center[0], center[4], center[5], center[6])
            if best_sec is None or rank > best_sec:
                best_sec = rank
                best_sec_cluster = cluster
                best_sec_count = neigh_count
        if best_sec_count >= total * 0.08:
            sec_rgb = (
                round(sum(entry[1] for entry in best_sec_cluster) / best_sec_count),
                round(sum(entry[2] for entry in best_sec_cluster) / best_sec_count),
                round(sum(entry[3] for entry in best_sec_cluster) / best_sec_count),
            )
            sec_comf = _comfortable_neutral(sec_rgb)
            blended = tuple(round(d + (s - d) * 0.35) for d, s in zip(dominant_rgb, sec_comf))
            if blended != dominant_rgb:
                accent_rgb = blended

    if accent_rgb is None:
        h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in dominant_rgb))
        target_v = max(0.27, v * 0.88)
        if s < 0.015 or max(dominant_rgb) - min(dominant_rgb) <= 3:
            level = round(target_v * 255)
            accent_rgb = (level, level, level)
        else:
            accent_rgb = _rgb(h, s, target_v)

    return AmbientPalette(dominant_rgb, accent_rgb, "monochrome-warm-neutral")


def extract_palette(image_bytes):
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as image:
        if image.width * image.height > 4_000_000:
            raise ValueError("Artwork exceeds pixel bound.")
        image = image.convert("RGB").resize((64, 64))
        dominant = extract_dominant_vibrant_color(image)
        pixels = list(image.get_flattened_data() if hasattr(image, "get_flattened_data") else image.getdata())
    saturated = [p for p in pixels if _is_chromatic_pixel(p)]
    if len(saturated) < len(pixels) * 0.05:
        return _extract_neutral_palette(pixels)
    hue = colorsys.rgb_to_hsv(*(c / 255 for c in dominant))[0]
    bins = Counter(tuple((c // 24) * 24 + 12 for c in p) for p in saturated)
    candidates = []
    for color, count in bins.items():
        h, s, v = colorsys.rgb_to_hsv(*(min(255, c) / 255 for c in color))
        distance = min(abs(h - hue), 1 - abs(h - hue)) * 360
        if 20 <= distance <= 180 and count >= 4:
            candidates.append((count**0.7 * s * min(v, 0.8), color))
    accent = max(candidates)[1] if candidates else _rgb(hue + 28 / 360, 0.56, 0.72)
    primary_count = 0
    for color, count in Counter(saturated).items():
        candidate_hue = colorsys.rgb_to_hsv(*(c / 255 for c in color))[0]
        if min(abs(candidate_hue - hue), 1 - abs(candidate_hue - hue)) * 360 <= 15:
            primary_count += count
    if len(saturated) < len(pixels) * 0.12 and primary_count < len(pixels) * 0.03:
        return _extract_neutral_palette(pixels)
    accent_count = bins.get(accent, 0) if candidates else 0
    accent_hue = colorsys.rgb_to_hsv(*(c / 255 for c in accent))[0]
    quality = (
        len(saturated) / len(pixels),
        primary_count / len(pixels),
        accent_count / len(pixels),
        min(abs(accent_hue - hue), 1 - abs(accent_hue - hue)),
    )
    return AmbientPalette(_comfortable(dominant), _comfortable(accent), "artwork-dominant-and-accent", quality)


class PaletteLoader:
    """One bounded artwork request per URL, 32 RAM entries, no artwork files."""

    def __init__(self):
        self.cache = OrderedDict()

    def load(self, track):
        url = track.formatted_artwork_url(128, 128) if track else None
        if not url:
            return FALLBACK
        if url in self.cache:
            self.cache.move_to_end(url)
            return self.cache[url]
        palette = FALLBACK
        try:

            def allowed(value):
                parsed = urlsplit(value)
                return (
                    parsed.scheme == "https"
                    and parsed.hostname
                    and parsed.hostname.endswith(".mzstatic.com")
                    and not parsed.username
                )

            if not allowed(url):
                return FALLBACK
            with urlopen(Request(url, headers={"User-Agent": "RoomSync/18"}), timeout=2) as response:
                if not allowed(response.url):
                    return FALLBACK
                data = response.read(2 * 1024 * 1024 + 1)
                if len(data) > 2 * 1024 * 1024:
                    raise ValueError("Artwork exceeds byte bound.")
            palette = extract_palette(data)
        except Exception:
            # Missing Pillow, network failure and malformed art all remain useful.
            palette = FALLBACK
        self.cache[url] = palette
        while len(self.cache) > 32:
            self.cache.popitem(last=False)
        return palette


def blend(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


class AmbientScene:
    """Wall-time motion; no music analysis, random effects or playback clock."""

    def __init__(self):
        self.palette = FALLBACK
        self.last_time = None
        self.colors = {key: FALLBACK.dominant for key in ("h6076", "h617a", "zengge")}
        self.brightness = {key: 20 for key in self.colors}
        self.upper = FALLBACK.accent
        self.bright = False

    def frame(self, now, quiet=False, bright=False):
        dt = 0.5 if self.last_time is None else max(0, min(1, now - self.last_time))
        self.last_time = now
        alpha = 1 - math.exp(-dt / 6)
        wave = (1 - math.cos(now * 2 * math.pi / 48)) / 2
        p = self.palette
        targets = {
            "h6076": blend(p.dominant, p.accent, 0.16 * wave),
            "h617a": blend(p.dominant, p.accent, 0.25 + 0.25 * wave),
            "zengge": blend(p.accent, p.dominant, 0.25 * wave),
        }
        for key, color in targets.items():
            self.colors[key] = blend(self.colors[key], color, alpha)
            target = (
                90 + 10 * wave if bright else 14 if quiet else {"h6076": 26, "h617a": 20, "zengge": 18}[key] + 2 * wave
            )
            if bright and not self.bright:
                self.brightness[key] = target
            self.brightness[key] += max(-4 * dt, min(4 * dt, (target - self.brightness[key]) * alpha))
        self.bright = bright
        self.upper = blend(self.upper, blend(p.dominant, p.accent, 0.4 + 0.15 * wave), alpha)
        return dict(self.colors), {k: round(v) for k, v in self.brightness.items()}, self.upper
