"""
roomsync.concert_generator.color_engine
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Perceptual OKLCH Color Story & Musical Synesthesia Engine for RoomSync Maestro.

Design philosophy:
- All color math operates in Björn Ottosson's perceptual OKLab / OKLCH color
  space with smooth chroma gamut-mapping into sRGB `[0, 255]`, preserving exact
  perceptual lightness `L` and hue `H` with zero muddy clipping.
- Every fixture (`h6076`, `h617a`, `zengge`) uses the FULL `[0, 255]` RGB
  spectrum symmetrically with identical perceptual math and zero fixture-specific
  hue steering or gamut clamping.
- Generates a complete 7-chapter Color Story (`opening`, `verse`, `tension`,
  `chorus`, `contrast`, `climax`, `outro`) with:
    * Guaranteed OKLab figure-ground separation between fixtures
    * Sculpted 3-zone vertical gradients for H6076 (7 segments) and horizontal
      stage-framing gradients for H617A (15 segments, strictly <= 3 mask groups)
    * Palette-coherent effect colors (risers, blooms, pulses, cascades, starlight,
      ember pinches, and timbre-mapped transient hits)
    * Subtle harmonic evolution across theme reprises (Chorus 1 -> Chorus 2 -> Climax)
- Supports 4 color sources cleanly:
    1. Explicit `dynamic_palette` color anchors (when provided)
    2. Album artwork RGB anchors (`artwork_rgb` / `ArtworkSnapshot`)
    3. Curated palette archetypes (`indie_twilight`, `warm_nostalgia`,
       `dreamy_ethereal`, `cyber_neon`, `concert_standard`, etc.)
    4. Autonomous Musical Synesthesia (`palette_key="auto"`) derived directly
       from `SongDNA` (tonality, spectral warmth, dynamic range, groove).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from roomsync.concert_generator.analyzer import SongDNA, SongMusicalMap
from roomsync.concert_generator.structure import (
    CHAPTER_CHORUS,
    CHAPTER_CLIMAX,
    CHAPTER_CONTRAST,
    CHAPTER_OPENING,
    CHAPTER_OUTRO,
    CHAPTER_TENSION,
    CHAPTER_VERSE,
)

RGB = Tuple[int, int, int]
OKLCH = Tuple[float, float, float]  # (L in [0..1], C >= 0, H_deg in [0..360))

# Standard RoomSync 3-zone segment masks (strictly disjoint, <= 3 groups per device)
# H6076: 7 vertical segments (bit 0 = bottom floor .. bit 6 = top crown)
H6076_MASK_BASE = 0x0003    # segs 0..1 (floor anchor)
H6076_MASK_BODY = 0x001C    # segs 2..4 (mid body)
H6076_MASK_CROWN = 0x0060   # segs 5..6 (upper crown)

# H617A: 15 horizontal segments (bit 0 = far left .. bit 14 = far right)
H617A_MASK_WINGS = 0x7007      # segs 0..2 and 12..14 (outer frame)
H617A_MASK_SHOULDERS = 0x0C38  # segs 3..5 and 9..11 (mid wash)
H617A_MASK_CENTER = 0x03C0     # segs 6..8 (center focal)


# ---------------------------------------------------------------------------
# Pure-Math OKLab / OKLCH <-> sRGB Perceptual Conversions
# ---------------------------------------------------------------------------

def _srgb_to_linear(c: float) -> float:
    c = max(0.0, min(1.0, c))
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(c: float) -> float:
    if c <= 0.0:
        return 0.0
    if c >= 1.0:
        return 1.0
    if c <= 0.0031308:
        return 12.92 * c
    return 1.055 * (c ** (1.0 / 2.4)) - 0.055


def _cbrt(x: float) -> float:
    if x >= 0.0:
        return x ** (1.0 / 3.0)
    return -((-x) ** (1.0 / 3.0))


def rgb_to_oklab(rgb: RGB) -> Tuple[float, float, float]:
    r = _srgb_to_linear(rgb[0] / 255.0)
    g = _srgb_to_linear(rgb[1] / 255.0)
    b = _srgb_to_linear(rgb[2] / 255.0)

    l_cone = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = _cbrt(l_cone)
    m_ = _cbrt(m)
    s_ = _cbrt(s)

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return (L, a, b_)


def rgb_to_oklch(rgb: RGB) -> OKLCH:
    L, a, b = rgb_to_oklab(rgb)
    C = math.hypot(a, b)
    H = math.degrees(math.atan2(b, a)) % 360.0 if C > 1e-6 else 0.0
    return (L, C, H)


def _oklab_to_linear_srgb(L: float, a: float, b: float) -> Tuple[float, float, float]:
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b

    l_cone = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_

    r = +4.0767416621 * l_cone - 3.3077115913 * m + 0.2309699292 * s
    g = -1.2684380046 * l_cone + 2.6097574011 * m - 0.3413193965 * s
    bl = -0.0041960863 * l_cone - 0.7034186147 * m + 1.7076147010 * s
    return (r, g, bl)


def _in_srgb_gamut(r: float, g: float, b: float, eps: float = 1e-4) -> bool:
    return (-eps <= r <= 1.0 + eps) and (-eps <= g <= 1.0 + eps) and (-eps <= b <= 1.0 + eps)


def oklch_to_rgb(L: float, C: float, H_deg: float) -> RGB:
    """
    Convert perceptual OKLCH to 8-bit sRGB `[0, 255]` using smooth chroma
    reduction when out-of-gamut so perceptual Lightness and Hue stay true.
    """
    L = max(0.0, min(1.0, float(L)))
    C = max(0.0, float(C))
    H_rad = math.radians(float(H_deg) % 360.0)
    cos_h = math.cos(H_rad)
    sin_h = math.sin(H_rad)

    r, g, b = _oklab_to_linear_srgb(L, C * cos_h, C * sin_h)
    if not _in_srgb_gamut(r, g, b):
        lo, hi = 0.0, C
        for _ in range(14):
            mid = 0.5 * (lo + hi)
            rm, gm, bm = _oklab_to_linear_srgb(L, mid * cos_h, mid * sin_h)
            if _in_srgb_gamut(rm, gm, bm):
                lo = mid
            else:
                hi = mid
        r, g, b = _oklab_to_linear_srgb(L, lo * cos_h, lo * sin_h)

    sr = int(round(_linear_to_srgb(r) * 255.0))
    sg = int(round(_linear_to_srgb(g) * 255.0))
    sb = int(round(_linear_to_srgb(b) * 255.0))
    return (max(0, min(255, sr)), max(0, min(255, sg)), max(0, min(255, sb)))


def oklab_distance(rgb1: RGB, rgb2: RGB) -> float:
    L1, a1, b1 = rgb_to_oklab(rgb1)
    L2, a2, b2 = rgb_to_oklab(rgb2)
    return math.sqrt((L1 - L2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2)


def mix_oklch(rgb1: RGB, rgb2: RGB, t: float) -> RGB:
    """Shortest-arc perceptual OKLCH interpolation."""
    t = max(0.0, min(1.0, float(t)))
    L1, C1, H1 = rgb_to_oklch(rgb1)
    L2, C2, H2 = rgb_to_oklch(rgb2)
    if C1 < 0.01:
        H1 = H2
    elif C2 < 0.01:
        H2 = H1
    dh = ((H2 - H1 + 180.0) % 360.0) - 180.0
    L = L1 + (L2 - L1) * t
    C = C1 + (C2 - C1) * t
    H = (H1 + dh * t) % 360.0
    return oklch_to_rgb(L, C, H)


def shift_oklch(
    rgb: RGB,
    dL: float = 0.0,
    dC: float = 0.0,
    dH: float = 0.0,
    min_L: float = 0.22,
    max_L: float = 0.96,
) -> RGB:
    L, C, H = rgb_to_oklch(rgb)
    L2 = max(min_L, min(max_L, L + dL))
    C2 = max(0.0, min(0.32, C + dC))
    H2 = (H + dH) % 360.0
    return oklch_to_rgb(L2, C2, H2)


def _normalize_rgb(raw: Any, fallback: RGB = (120, 140, 220)) -> RGB:
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return (
            max(0, min(255, int(round(float(raw[0]))))),
            max(0, min(255, int(round(float(raw[1]))))),
            max(0, min(255, int(round(float(raw[2]))))),
        )
    return fallback


def ensure_perceptual_separation(
    color_a: RGB,
    color_b: RGB,
    min_de: float = 0.14,
    prefer_hue_sign: float = 1.0,
) -> RGB:
    """
    Guarantee genuine figure-ground perceptual separation in OKLab between two
    fixtures without any fixture-specific hue restrictions.
    """
    if oklab_distance(color_a, color_b) >= min_de:
        return color_a
    La, Ca, Ha = rgb_to_oklch(color_a)
    Lb, Cb, Hb = rgb_to_oklch(color_b)
    # Rotate hue cleanly away and lift/drop lightness gently for visual depth
    dh = ((Ha - Hb + 180.0) % 360.0) - 180.0
    sign = 1.0 if dh >= 0 else -1.0
    if abs(dh) < 5.0:
        sign = 1.0 if prefer_hue_sign >= 0 else -1.0
    for step in (28.0, 48.0, 72.0, 105.0):
        cand_L = max(0.30, min(0.90, La + (0.08 if La >= Lb else -0.08)))
        cand_C = max(Ca, 0.12)
        cand = oklch_to_rgb(cand_L, cand_C, (Ha + sign * step) % 360.0)
        if oklab_distance(cand, color_b) >= min_de:
            return cand
    return oklch_to_rgb(max(0.32, min(0.88, La + 0.12)), max(Ca, 0.14), (Ha + sign * 120.0) % 360.0)


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ChapterPalette:
    """Complete multi-fixture & effect color palette for one narrative chapter."""
    chapter: str
    # Base solid fixture colors (used as fallback & preview representation)
    h6076: RGB
    h617a: RGB
    zengge: RGB
    # Sculpted 3-zone segment gradients for H6076 (7 segs) and H617A (15 segs)
    h6076_segments: Tuple[Tuple[RGB, int], ...]
    h617a_segments: Tuple[Tuple[RGB, int], ...]
    # Harmonized overlay / effect colors
    bloom_peaks: Dict[str, RGB]
    impact_peaks: Dict[str, RGB]
    riser_base: RGB
    riser_tip: RGB
    riser_peak: RGB
    pulse_accent: RGB
    cascade_top: RGB
    cascade_bottom: RGB
    ember_color: RGB
    star_colors: Tuple[RGB, RGB, RGB, RGB]
    hit_colors: Dict[str, RGB]  # kick_sub, snare_crash, harmonic_stab, broadband_hit

    def device_base_map(self) -> Dict[str, RGB]:
        return {
            "h6076": self.h6076,
            "h617a": self.h617a,
            "zengge": self.zengge,
        }

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "h6076": list(self.h6076),
            "h617a": list(self.h617a),
            "zengge": list(self.zengge),
            "pulse_accent": list(self.pulse_accent),
            "ember_color": list(self.ember_color),
        }


@dataclass
class ColorStory:
    """Complete 7-chapter concert color story tailored to a specific song."""
    source: str                 # "dynamic_palette", "artwork", "curated:<key>", "synesthesia"
    name: str                   # Human-readable color world title
    rationale: str
    anchor_hues_deg: Tuple[float, float, float]  # (primary_H, secondary_H, contrast_H)
    chapters: Dict[str, ChapterPalette]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def get(self, chapter: str) -> ChapterPalette:
        return self.chapters.get(chapter, self.chapters[CHAPTER_VERSE])

    def evolve_for_occurrence(
        self,
        chapter_name: str,
        occurrence: int,
        role: str = "",
    ) -> ChapterPalette:
        """
        Subtly evolve a chapter palette on recurring appearances (Chorus 2,
        Verse 3, etc.) so motifs feel cohesive yet progressively more vibrant.
        """
        base = self.get(chapter_name)
        if occurrence <= 1 or chapter_name in (CHAPTER_OPENING, CHAPTER_CLIMAX, CHAPTER_OUTRO):
            return base

        # Bounded progression: occurrence 2 -> gentle lift, 3+ -> richer chromatic twist
        step = min(3, occurrence - 1)
        hue_rot = 9.0 * step if (step % 2 == 1) else -8.0 * (step - 1)
        dC = 0.014 * step
        dL = 0.018 * min(2, step)

        h6076_n = shift_oklch(base.h6076, dL=dL, dC=dC, dH=hue_rot)
        h617a_n = shift_oklch(base.h617a, dL=dL * 0.7, dC=dC * 0.8, dH=-hue_rot * 0.75)
        zengge_n = shift_oklch(base.zengge, dL=dL * 0.6, dC=dC * 0.7, dH=hue_rot * 0.55)

        h6076_n = ensure_perceptual_separation(h6076_n, h617a_n, min_de=0.14)
        zengge_n = ensure_perceptual_separation(zengge_n, h6076_n, min_de=0.12)

        h6076_segs = tuple(
            (shift_oklch(col, dL=dL, dC=dC, dH=hue_rot), mask)
            for col, mask in base.h6076_segments
        )
        h617a_segs = tuple(
            (shift_oklch(col, dL=dL * 0.7, dC=dC * 0.8, dH=-hue_rot * 0.75), mask)
            for col, mask in base.h617a_segments
        )

        return ChapterPalette(
            chapter=base.chapter,
            h6076=h6076_n,
            h617a=h617a_n,
            zengge=zengge_n,
            h6076_segments=h6076_segs,
            h617a_segments=h617a_segs,
            bloom_peaks={k: shift_oklch(v, dL=0.02, dC=dC, dH=hue_rot * 0.5) for k, v in base.bloom_peaks.items()},
            impact_peaks=dict(base.impact_peaks),
            riser_base=shift_oklch(base.riser_base, dH=hue_rot * 0.5),
            riser_tip=shift_oklch(base.riser_tip, dH=hue_rot * 0.5),
            riser_peak=base.riser_peak,
            pulse_accent=shift_oklch(base.pulse_accent, dC=dC, dH=-hue_rot * 0.6),
            cascade_top=h6076_n,
            cascade_bottom=zengge_n,
            ember_color=base.ember_color,
            star_colors=base.star_colors,
            hit_colors=dict(base.hit_colors),
        )

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "name": self.name,
            "rationale": self.rationale,
            "anchor_hues_deg": [round(h, 1) for h in self.anchor_hues_deg],
            "chapters": {k: v.to_summary_dict() for k, v in self.chapters.items()},
        }


# ---------------------------------------------------------------------------
# Curated Palette Archetypes (in OKLCH hue/chroma anchors — full spectrum!)
# ---------------------------------------------------------------------------

# Format: (display_name, primary_H, secondary_H, backdrop_H, contrast_H, chroma_scale, lightness_bias)
_CURATED_ARCHETYPES: Dict[str, Tuple[str, float, float, float, float, float, float]] = {
    "indie_twilight": (
        "Indie Twilight (Indigo, Dusk Rose & Amber)",
        278.0,  # rich twilight violet-indigo
        352.0,  # dusk rose-crimson
        242.0,  # midnight cobalt
        186.0,  # cool sea-glass cyan contrast
        0.96,
        0.00,
    ),
    "warm_nostalgia": (
        "Warm Nostalgia (Amber Gold, Terracotta & Plum)",
        56.0,   # golden amber
        28.0,   # warm terracotta coral
        322.0,  # velvet plum backdrop
        214.0,  # twilight teal-blue contrast
        0.92,
        0.02,
    ),
    "dreamy_ethereal": (
        "Dreamy Ethereal (Periwinkle, Opal Cyan & Lilac)",
        252.0,  # luminous periwinkle
        198.0,  # glacial opal cyan
        304.0,  # soft lilac-orchid
        44.0,   # warm champagne peach contrast
        0.84,
        0.05,
    ),
    "cyber_neon": (
        "Cyber Neon (Electric Magenta, Laser Cyan & Acid Violet)",
        332.0,  # electric magenta
        196.0,  # razor laser cyan
        276.0,  # ultraviolet indigo
        142.0,  # neon emerald contrast
        1.12,
        0.00,
    ),
    "concert_standard": (
        "Arena Concert (Royal Cobalt, Sunset Gold & Crimson)",
        256.0,  # arena royal cobalt
        48.0,   # blazing warm gold
        344.0,  # theatrical ruby magenta
        172.0,  # cool emerald-teal contrast
        1.04,
        0.00,
    ),
    "velvet_noir": (
        "Velvet Noir (Deep Ruby, Midnight Cobalt & Ice Silver)",
        14.0,   # deep ruby ember
        258.0,  # nocturnal sapphire
        302.0,  # dark obsidian violet
        188.0,  # glacial moonlit cyan contrast
        0.92,
        -0.04,
    ),
    "solar_euphoria": (
        "Solar Euphoria (Tangerine, Sunset Magenta & Sky Cobalt)",
        46.0,   # radiant tangerine gold
        342.0,  # sunset fuchsia
        244.0,  # vibrant dusk cobalt
        166.0,  # vivid aqua contrast
        1.06,
        0.03,
    ),
}


# ---------------------------------------------------------------------------
# Color Story Engine
# ---------------------------------------------------------------------------

class ColorStoryEngine:
    """
    Constructs a song-specific, 7-chapter perceptual OKLCH ColorStory from:
      1. `dynamic_palette` (if provided)
      2. `artwork_rgb` / `artwork` (if provided)
      3. explicit curated `palette_key` (if provided & not "auto")
      4. autonomous Musical Synesthesia from `SongDNA` (when `palette_key="auto"`)
    """

    def compose_story(
        self,
        score: SongMusicalMap,
        palette_key: str = "auto",
        dynamic_palette: Optional[Dict[str, Any]] = None,
        artwork_rgb: Optional[Sequence[Any]] = None,
    ) -> ColorStory:
        dna = score.dna

        # Tier 1: Semantic Dynamic Palette (e.g., MuQ-MuLan)
        if dynamic_palette and isinstance(dynamic_palette, dict):
            parsed = self._extract_dynamic_anchors(dynamic_palette)
            if parsed is not None:
                p_rgb, s_rgb, b_rgb, dyn_name = parsed
                return self._build_story_from_rgb_anchors(
                    primary_rgb=p_rgb,
                    secondary_rgb=s_rgb,
                    backdrop_rgb=b_rgb,
                    dna=dna,
                    source="dynamic_palette",
                    name=dyn_name or "Semantic Dynamic Palette",
                    rationale="Harmonized 7-chapter OKLCH color story derived from semantic dynamic palette anchors.",
                )

        # Tier 2: Album Artwork RGBs / ArtworkSnapshot
        art_anchors = self._extract_artwork_anchors(artwork_rgb)
        if art_anchors is not None:
            p_rgb, s_rgb, b_rgb = art_anchors
            return self._build_story_from_rgb_anchors(
                primary_rgb=p_rgb,
                secondary_rgb=s_rgb,
                backdrop_rgb=b_rgb,
                dna=dna,
                source="artwork",
                name="Album Artwork Concert World",
                rationale="7-chapter OKLCH color world sculpted directly from the song's album artwork palette.",
            )

        # Tier 3: Explicit Curated Palette Archetype
        key_norm = (palette_key or "auto").strip().lower()
        if key_norm != "auto" and key_norm in _CURATED_ARCHETYPES:
            disp, h_p, h_s, h_b, h_c, c_scale, l_bias = _CURATED_ARCHETYPES[key_norm]
            # Subtle song-DNA inflection (+-10 deg) so curated palettes still breathe with the track
            song_twist = (dna.spectral_warmth * 8.0) + (dna.modality_score * 5.0)
            return self._build_story_from_hues(
                primary_h=(h_p + song_twist) % 360.0,
                secondary_h=(h_s + song_twist * 0.6) % 360.0,
                backdrop_h=(h_b - song_twist * 0.5) % 360.0,
                contrast_h=(h_c + song_twist * 0.4) % 360.0,
                chroma_scale=c_scale,
                lightness_bias=l_bias,
                dna=dna,
                source=f"curated:{key_norm}",
                name=disp,
                rationale=f"Curated '{key_norm}' archetype elevated into a 7-chapter OKLCH color story.",
            )

        # Tier 4: Autonomous Musical Synesthesia from SongDNA
        return self._compose_synesthesia_story(score)

    # -----------------------------------------------------------------------
    # Autonomous Musical Synesthesia (SongDNA -> Bespoke Color World)
    # -----------------------------------------------------------------------

    def _compose_synesthesia_story(self, score: SongMusicalMap) -> ColorStory:
        dna = score.dna
        warm = dna.spectral_warmth       # [-1..+1]
        mod = dna.modality_score         # [-1..+1] (minor..major)
        groove = dna.groove_intensity    # [0..1]
        dr = dna.dynamic_range_db        # ~4..25 dB
        vol = dna.energy_volatility      # [0..1]
        bpm = score.grid.bpm

        # Subtle deterministic harmonic signature from tonic pitch class (circle of fifths)
        fifth_idx = (dna.tonic_pc * 7) % 12
        tonic_offset = ((fifth_idx / 12.0) - 0.5) * 26.0  # +-13 deg unique tonal fingerprint

        # Choose artistic color world archetype from genuine musical dimensions
        if dr >= 14.0 and groove >= 0.48:
            # High-contrast dramatic concert rock / alt / electronic (e.g. Estranged)
            if mod < 0.0:
                world_name = "Nocturnal Velvet & Electric Gold"
                primary_h = (272.0 + tonic_offset + warm * 18.0) % 360.0   # deep electric violet-indigo
                secondary_h = (350.0 + warm * 24.0) % 360.0                 # crimson-rose / burnt coral
                backdrop_h = (232.0 + tonic_offset * 0.5) % 360.0          # midnight cobalt-sapphire
                contrast_h = (178.0 + tonic_offset * 0.6) % 360.0          # glacial teal-emerald solo/breakdown
                c_scale, l_bias = 1.05, -0.02
            else:
                world_name = "Arena Sunset & Royal Cobalt"
                primary_h = (42.0 + tonic_offset * 0.8) % 360.0            # blazing amber-gold
                secondary_h = (252.0 + tonic_offset * 0.5) % 360.0         # royal arena cobalt
                backdrop_h = (334.0 + warm * 12.0) % 360.0                 # sunset magenta
                contrast_h = (188.0 + tonic_offset * 0.5) % 360.0          # crisp azure-cyan
                c_scale, l_bias = 1.06, 0.01

        elif warm <= -0.04:
            # Airy, bright, shimmering cool pop / dream-pop / synth (e.g. Pimple)
            world_name = "Iridescent Opal & Moonlight Cyan"
            primary_h = (254.0 + tonic_offset * 0.9) % 360.0               # radiant periwinkle-violet
            secondary_h = (192.0 - warm * 18.0) % 360.0                    # crystalline sea-cyan
            backdrop_h = (322.0 + tonic_offset * 0.6) % 360.0              # luminous rose-orchid
            contrast_h = (52.0 + tonic_offset * 0.4) % 360.0               # warm pearl-champagne contrast
            c_scale, l_bias = 0.96, 0.04

        elif bpm < 96.0:
            # Intimate slow-burn / twilight ballad / indie sway (e.g. Radio)
            world_name = "Twilight Amethyst & Dusk Peach"
            primary_h = (306.0 + tonic_offset + warm * 16.0) % 360.0       # dusky velvet amethyst
            secondary_h = (34.0 + warm * 14.0) % 360.0                     # warm dusk apricot-rose
            backdrop_h = (244.0 + tonic_offset * 0.6) % 360.0              # deep nocturnal indigo
            contrast_h = (196.0 + tonic_offset * 0.5) % 360.0              # silver-moonlight cyan
            c_scale, l_bias = 0.90, 0.01

        else:
            # Upbeat warm indie / groove pop / acoustic drive (e.g. Apple Cider)
            world_name = "Autumn Coral, Electric Cobalt & Amber"
            primary_h = (26.0 + tonic_offset * 0.9 + warm * 16.0) % 360.0  # warm sunset coral-terracotta
            secondary_h = (256.0 + tonic_offset * 0.6) % 360.0             # buoyant electric cobalt
            backdrop_h = (336.0 + tonic_offset * 0.5) % 360.0              # rich berry-magenta
            contrast_h = (172.0 + tonic_offset * 0.5) % 360.0              # cool mint-teal contrast
            c_scale, l_bias = 1.00, 0.02

        rationale = (
            f"Synesthetic OKLCH color world '{world_name}' derived from "
            f"{dna.tonic_name} {dna.mode}, {bpm:.0f} BPM, DR={dr:.1f}dB, "
            f"warmth={warm:+.2f}, groove={groove:.2f}, volatility={vol:.2f}."
        )
        return self._build_story_from_hues(
            primary_h=primary_h,
            secondary_h=secondary_h,
            backdrop_h=backdrop_h,
            contrast_h=contrast_h,
            chroma_scale=c_scale,
            lightness_bias=l_bias,
            dna=dna,
            source="synesthesia",
            name=world_name,
            rationale=rationale,
        )

    # -----------------------------------------------------------------------
    # Core 7-Chapter OKLCH Palette Synthesizer (Symmetric Full-Spectrum!)
    # -----------------------------------------------------------------------

    def _build_story_from_rgb_anchors(
        self,
        primary_rgb: RGB,
        secondary_rgb: RGB,
        backdrop_rgb: RGB,
        dna: SongDNA,
        source: str,
        name: str,
        rationale: str,
    ) -> ColorStory:
        Lp, Cp, Hp = rgb_to_oklch(primary_rgb)
        Ls, Cs, Hs = rgb_to_oklch(secondary_rgb)
        Lb, Cb, Hb = rgb_to_oklch(backdrop_rgb)

        # Ensure meaningful hue separation if artwork/dynamic anchors are monochrome
        if Cp < 0.035:
            Hp = (255.0 + dna.tonic_pc * 17.0) % 360.0
        if Cs < 0.035 or abs(((Hs - Hp + 180.0) % 360.0) - 180.0) < 28.0:
            Hs = (Hp + 115.0) % 360.0
        if Cb < 0.035 or abs(((Hb - Hp + 180.0) % 360.0) - 180.0) < 24.0:
            Hb = (Hp - 78.0) % 360.0

        # Complementary contrast chapter (for Bridge / Breakdown / Solo)
        Hc = (Hp + 165.0) % 360.0
        if abs(((Hc - Hs + 180.0) % 360.0) - 180.0) < 30.0:
            Hc = (Hp + 205.0) % 360.0

        avg_c = max(0.08, min(0.24, (Cp + Cs + Cb) / 3.0))
        c_scale = max(0.82, min(1.12, avg_c / 0.165))
        l_bias = max(-0.04, min(0.05, ((Lp + Ls) * 0.5) - 0.62))

        return self._build_story_from_hues(
            primary_h=Hp,
            secondary_h=Hs,
            backdrop_h=Hb,
            contrast_h=Hc,
            chroma_scale=c_scale,
            lightness_bias=l_bias,
            dna=dna,
            source=source,
            name=name,
            rationale=rationale,
        )

    def _build_story_from_hues(
        self,
        primary_h: float,
        secondary_h: float,
        backdrop_h: float,
        contrast_h: float,
        chroma_scale: float,
        lightness_bias: float,
        dna: SongDNA,
        source: str,
        name: str,
        rationale: str,
    ) -> ColorStory:
        cs = chroma_scale
        lb = lightness_bias

        def col(L: float, C: float, H: float) -> RGB:
            return oklch_to_rgb(max(0.20, min(0.96, L + lb)), max(0.02, min(0.30, C * cs)), H % 360.0)

        # Build each of the 7 chapters with deliberate Lightness, Chroma, Figure-Ground
        # separation, and sculpted 3-zone gradients across H6076 (7 segs) & H617A (15 segs).
        chapters: Dict[str, ChapterPalette] = {}

        # 1. OPENING (Act I): Moody, atmospheric, restrained chroma — invites the room in
        chapters[CHAPTER_OPENING] = self._assemble_chapter(
            chapter=CHAPTER_OPENING,
            h6076=col(0.56, 0.14, primary_h - 10.0),
            h617a=col(0.46, 0.13, backdrop_h - 8.0),
            zengge=col(0.42, 0.12, backdrop_h + 16.0),
            accent_h=(secondary_h + 6.0) % 360.0,
            contrast_h=contrast_h,
            is_climax=False,
            intensity_tier=0.25,
            cs=cs,
        )

        # 2. VERSE (Act II): Intimate storytelling with refined tonal interplay
        chapters[CHAPTER_VERSE] = self._assemble_chapter(
            chapter=CHAPTER_VERSE,
            h6076=col(0.62, 0.17, primary_h),
            h617a=col(0.54, 0.16, backdrop_h),
            zengge=col(0.50, 0.15, (primary_h + 42.0) % 360.0),
            accent_h=secondary_h,
            contrast_h=contrast_h,
            is_climax=False,
            intensity_tier=0.45,
            cs=cs,
        )

        # 3. TENSION / BUILDUP (Pre-Drop): Coiled electric chroma tightening toward arrival
        tension_h = (secondary_h - 18.0) % 360.0
        chapters[CHAPTER_TENSION] = self._assemble_chapter(
            chapter=CHAPTER_TENSION,
            h6076=col(0.68, 0.21, tension_h),
            h617a=col(0.56, 0.19, primary_h - 16.0),
            zengge=col(0.48, 0.18, backdrop_h - 12.0),
            accent_h=(secondary_h + 18.0) % 360.0,
            contrast_h=contrast_h,
            is_climax=False,
            intensity_tier=0.72,
            cs=cs,
        )

        # 4. CHORUS (Act III): Expansive, high-chroma complementary stage bloom
        chapters[CHAPTER_CHORUS] = self._assemble_chapter(
            chapter=CHAPTER_CHORUS,
            h6076=col(0.74, 0.22, secondary_h),
            h617a=col(0.68, 0.20, primary_h + 8.0),
            zengge=col(0.64, 0.19, (backdrop_h + 24.0) % 360.0),
            accent_h=(secondary_h + 36.0) % 360.0,
            contrast_h=contrast_h,
            is_climax=False,
            intensity_tier=0.85,
            cs=cs,
        )

        # 5. CONTRAST (Act IV — Breakdown / Bridge / Solo): Transportive new hue world!
        chapters[CHAPTER_CONTRAST] = self._assemble_chapter(
            chapter=CHAPTER_CONTRAST,
            h6076=col(0.68, 0.18, contrast_h),
            h617a=col(0.52, 0.16, (contrast_h + 32.0) % 360.0),
            zengge=col(0.44, 0.15, (contrast_h - 38.0) % 360.0),
            accent_h=(primary_h + 12.0) % 360.0,
            contrast_h=secondary_h,
            is_climax=False,
            intensity_tier=0.55,
            cs=cs,
        )

        # 6. CLIMAX (Act V — Single Earned Song Apex): Full-spectrum incandescent apotheosis!
        climax_gold_shift = 0.30 if dna.spectral_warmth >= -0.05 else 0.18
        climax_h6076 = mix_oklch(
            col(0.82, 0.23, secondary_h + 12.0),
            oklch_to_rgb(0.92, 0.11, 68.0 if dna.spectral_warmth >= -0.05 else 210.0),
            climax_gold_shift,
        )
        chapters[CHAPTER_CLIMAX] = self._assemble_chapter(
            chapter=CHAPTER_CLIMAX,
            h6076=climax_h6076,
            h617a=col(0.76, 0.23, primary_h + 16.0),
            zengge=col(0.72, 0.21, (secondary_h - 26.0) % 360.0),
            accent_h=(contrast_h + 10.0) % 360.0,
            contrast_h=contrast_h,
            is_climax=True,
            intensity_tier=1.0,
            cs=cs,
        )

        # 7. OUTRO (Act VI — Curtain Call): Warm/deep nostalgic resolution back to origin
        chapters[CHAPTER_OUTRO] = self._assemble_chapter(
            chapter=CHAPTER_OUTRO,
            h6076=col(0.54, 0.13, (primary_h + 14.0) % 360.0),
            h617a=col(0.44, 0.11, (backdrop_h - 6.0) % 360.0),
            zengge=col(0.40, 0.11, (secondary_h - 14.0) % 360.0),
            accent_h=primary_h,
            contrast_h=contrast_h,
            is_climax=False,
            intensity_tier=0.20,
            cs=cs,
        )

        return ColorStory(
            source=source,
            name=name,
            rationale=rationale,
            anchor_hues_deg=(primary_h, secondary_h, backdrop_h),
            chapters=chapters,
            metadata={
                "contrast_hue_deg": round(contrast_h, 1),
                "chroma_scale": round(cs, 3),
                "tonic": f"{dna.tonic_name} {dna.mode}",
            },
        )

    @staticmethod
    def _assemble_chapter(
        chapter: str,
        h6076: RGB,
        h617a: RGB,
        zengge: RGB,
        accent_h: float,
        contrast_h: float,
        is_climax: bool,
        intensity_tier: float,
        cs: float,
    ) -> ChapterPalette:
        # Enforce clean perceptual figure-ground separation across all 3 fixtures symmetrically
        h6076 = ensure_perceptual_separation(h6076, h617a, min_de=0.14, prefer_hue_sign=1.0)
        zengge = ensure_perceptual_separation(zengge, h6076, min_de=0.12, prefer_hue_sign=-1.0)
        zengge = ensure_perceptual_separation(zengge, h617a, min_de=0.10, prefer_hue_sign=1.0)

        # Sculpted H6076 3-zone vertical gradient: grounded floor -> luminous body -> radiant crown
        h6076_base_col = shift_oklch(h6076, dL=-0.13, dC=0.02, dH=-16.0, min_L=0.22)
        h6076_body_col = h6076
        h6076_crown_col = shift_oklch(
            h6076,
            dL=0.14 if not is_climax else 0.16,
            dC=-0.03 if is_climax else 0.02,
            dH=20.0,
            max_L=0.96,
        )
        h6076_segments = (
            (h6076_base_col, H6076_MASK_BASE),
            (h6076_body_col, H6076_MASK_BODY),
            (h6076_crown_col, H6076_MASK_CROWN),
        )

        # Sculpted H617A 3-zone horizontal stage-framing gradient:
        # deep atmospheric outer wings -> vibrant mid shoulders -> glowing center spotlight
        h617a_wings_col = shift_oklch(h617a, dL=-0.12, dC=0.01, dH=-18.0, min_L=0.22)
        h617a_shoulders_col = h617a
        h617a_center_col = mix_oklch(
            shift_oklch(h617a, dL=0.12, dC=0.03, dH=16.0),
            h6076_crown_col,
            0.35 if intensity_tier >= 0.65 else 0.22,
        )
        h617a_segments = (
            (h617a_wings_col, H617A_MASK_WINGS),
            (h617a_shoulders_col, H617A_MASK_SHOULDERS),
            (h617a_center_col, H617A_MASK_CENTER),
        )

        # Harmonized Bloom peaks (luminous elevation of each fixture's role)
        bloom_peaks = {
            "h6076": shift_oklch(h6076, dL=0.18, dC=-0.02, dH=12.0, max_L=0.95),
            "h617a": shift_oklch(h617a, dL=0.16, dC=0.02, dH=14.0, max_L=0.94),
            "zengge": shift_oklch(zengge, dL=0.15, dC=0.02, dH=-10.0, max_L=0.93),
        }

        # Specular Impact peaks: palette-tinted brilliance for standard drops;
        # incandescent radiant peak strictly reserved for Song Climax!
        if is_climax:
            impact_peaks = {
                "h6076": oklch_to_rgb(0.97, 0.04, accent_h),
                "h617a": oklch_to_rgb(0.95, 0.07, rgb_to_oklch(h617a)[2]),
                "zengge": oklch_to_rgb(0.94, 0.09, rgb_to_oklch(zengge)[2]),
            }
        else:
            impact_peaks = {
                "h6076": oklch_to_rgb(0.91, min(0.14, 0.11 * cs), accent_h),
                "h617a": shift_oklch(h617a, dL=0.22, dC=-0.03, dH=10.0, max_L=0.92),
                "zengge": shift_oklch(zengge, dL=0.20, dC=-0.02, dH=-8.0, max_L=0.91),
            }

        # Riser tension gradient (deep coil -> electric tip -> incandescent flash)
        riser_base = shift_oklch(h617a, dL=-0.10, dC=0.04, dH=-14.0, min_L=0.26)
        riser_tip = oklch_to_rgb(0.84, min(0.24, 0.20 * cs), accent_h)
        riser_peak = impact_peaks["h6076"]

        # Pulse kinetic accent (clear contrast against H617A base for comets & blinders)
        pulse_accent = oklch_to_rgb(0.82, min(0.22, 0.19 * cs), accent_h)
        pulse_accent = ensure_perceptual_separation(pulse_accent, h617a, min_de=0.18)

        # Cascade waterfall (radiant top dissolving down to deep backdrop)
        cascade_top = h6076_crown_col
        cascade_bottom = shift_oklch(zengge, dL=-0.10, dC=-0.02, min_L=0.22)

        # Ember glow (used for theatrical `ember_pinch` pre-drop & final outro ember)
        ember_color = shift_oklch(h6076, dL=-0.06, dC=0.04, dH=-10.0, min_L=0.36, max_L=0.68)

        # Tailored 4-color starlight palette for Twinkle (celestial & chapter-coherent)
        star_colors = (
            oklch_to_rgb(0.94, 0.05, rgb_to_oklch(h6076)[2]),
            oklch_to_rgb(0.88, 0.11, accent_h),
            oklch_to_rgb(0.84, 0.12, contrast_h),
            oklch_to_rgb(0.92, 0.06, rgb_to_oklch(zengge)[2]),
        )

        # Timbre-mapped hit flash colors:
        # - kick_sub: rich, saturated, deep grounding thump
        # - snare_crash: crisp, luminous high-lightness flash
        # - harmonic_stab: chromatic accent crown jewel
        # - broadband_hit: radiant full-energy punch
        hit_colors = {
            "kick_sub": shift_oklch(h6076, dL=0.06, dC=0.06, dH=-12.0, max_L=0.84),
            "snare_crash": oklch_to_rgb(0.92, min(0.11, 0.09 * cs), accent_h),
            "harmonic_stab": pulse_accent,
            "broadband_hit": impact_peaks["h6076"],
        }

        return ChapterPalette(
            chapter=chapter,
            h6076=h6076,
            h617a=h617a,
            zengge=zengge,
            h6076_segments=h6076_segments,
            h617a_segments=h617a_segments,
            bloom_peaks=bloom_peaks,
            impact_peaks=impact_peaks,
            riser_base=riser_base,
            riser_tip=riser_tip,
            riser_peak=riser_peak,
            pulse_accent=pulse_accent,
            cascade_top=cascade_top,
            cascade_bottom=cascade_bottom,
            ember_color=ember_color,
            star_colors=star_colors,
            hit_colors=hit_colors,
        )

    # -----------------------------------------------------------------------
    # Anchor Parsers
    # -----------------------------------------------------------------------

    @staticmethod
    def _extract_dynamic_anchors(
        dp: Dict[str, Any],
    ) -> Optional[Tuple[RGB, RGB, RGB, str]]:
        # Supports ALL RoomSync dynamic palette formats:
        #   1. MuQ-MuLan resolved_palette: {"verse": {"h6076": [...], "h617a": [...], "zengge": [...]}, "drop": {...}}
        #   2. {"colors": {"h6076": ..., "h617a": ..., "zengge": ...}}
        #   3. {"base": [r,g,b], "high": [r,g,b], "accent": [r,g,b], ...}
        #   4. {"primary": ..., "secondary": ..., "backdrop": ...}
        name = str(dp.get("name") or dp.get("label") or dp.get("mood") or "")

        # Format 1: MuQ-MuLan full stage palette dictionary (nested section -> device RGBs)
        verse_sec = dp.get("verse")
        drop_sec = dp.get("drop")
        if isinstance(verse_sec, dict) and "h6076" in verse_sec:
            p = _normalize_rgb(verse_sec.get("h6076"))
            s_raw = (drop_sec.get("h6076") if isinstance(drop_sec, dict) else None) or verse_sec.get("h617a")
            b_raw = verse_sec.get("zengge") or verse_sec.get("h617a")
            s = _normalize_rgb(s_raw, p)
            b = _normalize_rgb(b_raw, s)
            return (p, s, b, name)

        # Format 2: {"colors": {...}}
        if "colors" in dp and isinstance(dp["colors"], dict):
            c = dp["colors"]
            p = _normalize_rgb(c.get("h6076") or c.get("primary"))
            s = _normalize_rgb(c.get("h617a") or c.get("secondary"), p)
            b = _normalize_rgb(c.get("zengge") or c.get("backdrop"), s)
            return (p, s, b, name)

        # Formats 3 & 4: Flat RGB anchor dictionaries
        for keys in (
            ("base", "high", "accent"),
            ("primary", "secondary", "backdrop"),
            ("dominant", "accent", "secondary"),
            ("verse", "chorus", "background"),
        ):
            if keys[0] in dp and isinstance(dp[keys[0]], (list, tuple)):
                p = _normalize_rgb(dp[keys[0]])
                s = _normalize_rgb(dp.get(keys[1], dp[keys[0]]))
                b = _normalize_rgb(dp.get(keys[2], dp.get(keys[1], dp[keys[0]])))
                return (p, s, b, name)
        return None

    @staticmethod
    def _extract_artwork_anchors(
        artwork_rgb: Optional[Any],
    ) -> Optional[Tuple[RGB, RGB, RGB]]:
        if artwork_rgb is None:
            return None
        colors: List[RGB] = []
        # Support ArtworkSnapshot-like objects or dicts or raw list of RGB tuples
        if hasattr(artwork_rgb, "palette") and getattr(artwork_rgb, "palette"):
            for c in getattr(artwork_rgb, "palette"):
                colors.append(_normalize_rgb(c))
        elif hasattr(artwork_rgb, "dominant_rgb"):
            colors.append(_normalize_rgb(getattr(artwork_rgb, "dominant_rgb")))
            if getattr(artwork_rgb, "accent_rgb", None):
                colors.append(_normalize_rgb(getattr(artwork_rgb, "accent_rgb")))
        elif isinstance(artwork_rgb, dict):
            for k in ("dominant_rgb", "accent_rgb", "primary", "secondary", "backdrop"):
                if k in artwork_rgb and artwork_rgb[k] is not None:
                    colors.append(_normalize_rgb(artwork_rgb[k]))
            if "palette" in artwork_rgb and isinstance(artwork_rgb["palette"], (list, tuple)):
                for c in artwork_rgb["palette"]:
                    colors.append(_normalize_rgb(c))
        elif isinstance(artwork_rgb, (list, tuple)):
            if len(artwork_rgb) == 3 and all(isinstance(v, (int, float)) for v in artwork_rgb):
                colors.append(_normalize_rgb(artwork_rgb))
            else:
                for c in artwork_rgb:
                    if isinstance(c, (list, tuple)) and len(c) >= 3:
                        colors.append(_normalize_rgb(c))

        if not colors:
            return None

        # Rank artwork colors by perceptual chromaticity (prefer vibrant non-gray anchors)
        scored = sorted(
            colors,
            key=lambda rgb: (rgb_to_oklch(rgb)[1], 1.0 - abs(rgb_to_oklch(rgb)[0] - 0.55)),
            reverse=True,
        )
        primary = scored[0]
        secondary = scored[1] if len(scored) >= 2 else shift_oklch(primary, dL=0.06, dH=95.0)
        # Pick the most perceptually distinct third color if available
        if len(scored) >= 3:
            backdrop = max(scored[1:], key=lambda c: oklab_distance(c, primary) + 0.5 * oklab_distance(c, secondary))
            if backdrop == secondary and len(scored) >= 3:
                backdrop = scored[2]
        else:
            backdrop = shift_oklch(primary, dL=-0.08, dH=-72.0)
        return (primary, secondary, backdrop)
