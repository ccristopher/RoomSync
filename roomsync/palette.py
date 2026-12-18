"""
roomsync.palette
~~~~~~~~~~~~~~~~
Curated and artwork-derived concert palette selection and color harmonies.

Translates audio feature profiles and album artwork snapshots into cohesive
multi-fixture concert lighting palettes with strict aesthetic and hardware constraints.
"""

from __future__ import annotations

import colorsys
from copy import deepcopy
import math
from typing import Any, Dict, Optional, Tuple

from roomsync.artwork_identity import ArtworkSnapshot

__all__ = [
    "PALETTES",
    "derive_palette_from_artwork_color",
    "derive_stage_palette_from_artwork",
    "select_curated_palette_for_track",
]


PALETTES: Dict[str, Dict[str, Any]] = {
    "concert_standard": {
        "name": "Concert Standard (Cinematic Twilight & Neon Impact)",
        "visual_identity": "Refined cinematic concert twilight with clean chromatic hierarchy",
        "primary_role": "H6076 Floor Lamp: Vertical Room Wash (Deep Royal Indigo)",
        "secondary_role": "H617A LED Strip: Rhythmic Accent (Arctic Cyan)",
        "backdrop_role": "ZENGGE Sunset Projector: Broad Optical Wall Wash (Warm Amber Halo)",
        "opening": {
            "h6076": (20, 35, 95),
            "h617a": (0, 80, 110),
            "zengge": (160, 65, 15),
            "b_h6076": 35, "b_h617a": 25, "b_zengge": 40,
        },
        "verse": {
            "h6076": (45, 25, 110),
            "h617a": (0, 140, 180),
            "zengge": (185, 75, 18),
            "b_h6076": 45, "b_h617a": 35, "b_zengge": 45,
        },
        "buildup": {
            "h6076": (160, 30, 120),
            "h617a": (0, 210, 240),
            "zengge": (230, 60, 20),
            "b_h6076": 75, "b_h617a": 75, "b_zengge": 70,
        },
        "anticipation_dip": {
            "h6076": (10, 10, 40),
            "h617a": (5, 5, 20),
            "zengge": (40, 5, 5),
            "b_h6076": 20, "b_h617a": 15, "b_zengge": 20,
        },
        "drop": {
            "h6076": (0, 230, 255),
            "h617a": (235, 245, 255),
            "zengge": (255, 10, 130),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 95,
        },
        "drop_swell": {
            "h6076": (20, 80, 240),
            "h617a": (0, 220, 250),
            "zengge": (220, 45, 70),
            "b_h6076": 90, "b_h617a": 90, "b_zengge": 90,
        },
        "breakdown": {
            "h6076": (20, 35, 75),
            "h617a": (0, 65, 90),
            "zengge": (120, 50, 15),
            "b_h6076": 30, "b_h617a": 20, "b_zengge": 30,
        },
        "accent": {
            "h617a": (245, 245, 255),
            "b_h617a": 95,
        },
        "intimate": {
            "h6076": (20, 35, 75),
            "h617a": (0, 65, 90),
            "zengge": (120, 50, 15),
            "b_h6076": 25, "b_h617a": 18, "b_zengge": 25,
        },
        "energetic": {
            "h6076": (10, 110, 255),
            "h617a": (0, 230, 255),
            "zengge": (245, 50, 70),
            "b_h6076": 85, "b_h617a": 85, "b_zengge": 85,
        },
        "impact_highlight": {
            "h6076": (220, 245, 255),
            "h617a": (255, 255, 255),
            "zengge": (255, 60, 100),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 100,
        },
    },
    "indie_twilight": {
        "name": "Indie Twilight (Deep Indigo, Celestial Lavender & Sunset Rose)",
        "visual_identity": "Moody, introspective 90s-alt / bedroom rock ballad",
        "primary_role": "H6076 Floor Lamp: Vertical Room Wash (Deep Midnight Indigo)",
        "secondary_role": "H617A LED Strip: Rhythmic Accent (Celestial Lavender / Soft Cyan)",
        "backdrop_role": "ZENGGE Sunset Projector: Broad Optical Wall Wash (Warm Sunset Rose & Amber Twilight)",
        "opening": {
            "h6076": (18, 28, 85),
            "h617a": (80, 50, 130),
            "zengge": (160, 65, 20),
            "b_h6076": 35, "b_h617a": 25, "b_zengge": 40,
        },
        "verse": {
            "h6076": (25, 40, 115),
            "h617a": (0, 140, 180),
            "zengge": (180, 55, 35),
            "b_h6076": 45, "b_h617a": 35, "b_zengge": 45,
        },
        "buildup": {
            "h6076": (45, 60, 175),
            "h617a": (0, 210, 245),
            "zengge": (225, 60, 30),
            "b_h6076": 75, "b_h617a": 75, "b_zengge": 70,
        },
        "anticipation_dip": {
            "h6076": (8, 12, 35),
            "h617a": (0, 20, 35),
            "zengge": (60, 15, 8),
            "b_h6076": 15, "b_h617a": 12, "b_zengge": 15,
        },
        "drop": {
            "h6076": (10, 80, 255),
            "h617a": (245, 250, 255),
            "zengge": (230, 20, 110),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 95,
        },
        "drop_swell": {
            "h6076": (30, 70, 230),
            "h617a": (0, 230, 255),
            "zengge": (210, 40, 90),
            "b_h6076": 90, "b_h617a": 90, "b_zengge": 90,
        },
        "breakdown": {
            "h6076": (14, 20, 60),
            "h617a": (45, 30, 75),
            "zengge": (110, 45, 15),
            "b_h6076": 30, "b_h617a": 20, "b_zengge": 30,
        },
        "accent": {
            "h617a": (255, 255, 255),
            "b_h617a": 95,
        },
        "intimate": {
            "h6076": (14, 20, 60),
            "h617a": (45, 30, 75),
            "zengge": (110, 45, 15),
            "b_h6076": 25, "b_h617a": 18, "b_zengge": 25,
        },
        "energetic": {
            "h6076": (35, 75, 240),
            "h617a": (0, 220, 255),
            "zengge": (235, 35, 100),
            "b_h6076": 85, "b_h617a": 85, "b_zengge": 85,
        },
        "impact_highlight": {
            "h6076": (200, 230, 255),
            "h617a": (255, 255, 255),
            "zengge": (255, 60, 120),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 100,
        },
    },
    "warm_nostalgia": {
        "name": "Warm Nostalgia (Honey Amber, Warm Copper & Sunset Crimson)",
        "visual_identity": "Warm acoustic warmth, vintage indie pop, golden hour memories",
        "primary_role": "H6076 Floor Lamp: Vertical Room Wash (Honey Amber / Golden Oak)",
        "secondary_role": "H617A LED Strip: Rhythmic Accent (Warm Copper Peach / Solar Gold)",
        "backdrop_role": "ZENGGE Sunset Projector: Broad Optical Wall Wash (Deep Sunset Amber / Crimson Halo)",
        "opening": {
            "h6076": (140, 75, 12),
            "h617a": (120, 45, 15),
            "zengge": (170, 55, 10),
            "b_h6076": 35, "b_h617a": 25, "b_zengge": 40,
        },
        "verse": {
            "h6076": (170, 95, 15),
            "h617a": (160, 60, 25),
            "zengge": (200, 65, 12),
            "b_h6076": 45, "b_h617a": 35, "b_zengge": 45,
        },
        "buildup": {
            "h6076": (220, 120, 20),
            "h617a": (240, 90, 25),
            "zengge": (240, 50, 15),
            "b_h6076": 75, "b_h617a": 75, "b_zengge": 70,
        },
        "anticipation_dip": {
            "h6076": (35, 15, 3),
            "h617a": (25, 10, 3),
            "zengge": (45, 12, 3),
            "b_h6076": 15, "b_h617a": 12, "b_zengge": 15,
        },
        "drop": {
            "h6076": (255, 160, 20),
            "h617a": (255, 240, 200),
            "zengge": (255, 45, 20),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 95,
        },
        "drop_swell": {
            "h6076": (240, 135, 15),
            "h617a": (255, 180, 50),
            "zengge": (235, 55, 18),
            "b_h6076": 90, "b_h617a": 90, "b_zengge": 90,
        },
        "breakdown": {
            "h6076": (90, 40, 8),
            "h617a": (70, 25, 10),
            "zengge": (120, 35, 8),
            "b_h6076": 30, "b_h617a": 20, "b_zengge": 30,
        },
        "accent": {
            "h617a": (255, 230, 180),
            "b_h617a": 95,
        },
        "intimate": {
            "h6076": (90, 40, 8),
            "h617a": (70, 25, 10),
            "zengge": (120, 35, 8),
            "b_h6076": 25, "b_h617a": 18, "b_zengge": 25,
        },
        "energetic": {
            "h6076": (240, 140, 25),
            "h617a": (250, 105, 35),
            "zengge": (255, 60, 15),
            "b_h6076": 85, "b_h617a": 85, "b_zengge": 85,
        },
        "impact_highlight": {
            "h6076": (255, 210, 120),
            "h617a": (255, 250, 230),
            "zengge": (255, 50, 30),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 100,
        },
    },
    "dreamy_ethereal": {
        "name": "Dreamy Ethereal (Pastel Lavender, Sky Cyan & Warm Peach)",
        "visual_identity": "Soft dream pop, ethereal synth dreamscapes, whimsical warmth",
        "primary_role": "H6076 Floor Lamp: Vertical Room Wash (Pastel Lavender / Bubblegum Lilac)",
        "secondary_role": "H617A LED Strip: Rhythmic Accent (Celestial Sky Cyan / Mint Aqua)",
        "backdrop_role": "ZENGGE Sunset Projector: Broad Optical Wall Wash (Warm Peach & Sunset Coral Halo)",
        "opening": {
            "h6076": (90, 50, 140),
            "h617a": (20, 140, 180),
            "zengge": (185, 75, 40),
            "b_h6076": 35, "b_h617a": 25, "b_zengge": 40,
        },
        "verse": {
            "h6076": (120, 60, 165),
            "h617a": (30, 175, 190),
            "zengge": (215, 80, 45),
            "b_h6076": 45, "b_h617a": 35, "b_zengge": 45,
        },
        "buildup": {
            "h6076": (175, 60, 195),
            "h617a": (20, 215, 230),
            "zengge": (245, 75, 65),
            "b_h6076": 75, "b_h617a": 75, "b_zengge": 70,
        },
        "anticipation_dip": {
            "h6076": (25, 10, 40),
            "h617a": (5, 25, 35),
            "zengge": (45, 18, 10),
            "b_h6076": 15, "b_h617a": 12, "b_zengge": 15,
        },
        "drop": {
            "h6076": (80, 180, 255),
            "h617a": (250, 252, 255),
            "zengge": (255, 85, 70),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 95,
        },
        "drop_swell": {
            "h6076": (140, 90, 215),
            "h617a": (30, 210, 235),
            "zengge": (240, 90, 60),
            "b_h6076": 90, "b_h617a": 90, "b_zengge": 90,
        },
        "breakdown": {
            "h6076": (55, 30, 95),
            "h617a": (20, 95, 110),
            "zengge": (135, 50, 25),
            "b_h6076": 30, "b_h617a": 20, "b_zengge": 30,
        },
        "accent": {
            "h617a": (255, 255, 255),
            "b_h617a": 95,
        },
        "intimate": {
            "h6076": (55, 30, 95),
            "h617a": (20, 95, 110),
            "zengge": (135, 50, 25),
            "b_h6076": 25, "b_h617a": 18, "b_zengge": 25,
        },
        "energetic": {
            "h6076": (160, 75, 220),
            "h617a": (15, 225, 240),
            "zengge": (250, 100, 55),
            "b_h6076": 85, "b_h617a": 85, "b_zengge": 85,
        },
        "impact_highlight": {
            "h6076": (180, 240, 255),
            "h617a": (255, 255, 255),
            "zengge": (255, 110, 90),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 100,
        },
    },
    "cyber_neon": {
        "name": "Cyber Neon (Electric Cyan, Violet & Acid Amber)",
        "visual_identity": "High-octane electronic, synthwave, hyper-saturated contrast",
        "primary_role": "H6076 Floor Lamp: Vertical Room Wash (Deep Ultraviolet / Electric Cyan)",
        "secondary_role": "H617A LED Strip: Rhythmic Accent (Piercing Neon Cyan / Acid Amber)",
        "backdrop_role": "ZENGGE Sunset Projector: Broad Optical Wall Wash (Hot Magenta & Radiant Sunset Halo)",
        "opening": {
            "h6076": (25, 10, 80),
            "h617a": (0, 70, 90),
            "zengge": (180, 30, 60),
            "b_h6076": 35, "b_h617a": 25, "b_zengge": 35,
        },
        "verse": {
            "h6076": (70, 10, 160),
            "h617a": (0, 190, 220),
            "zengge": (210, 30, 75),
            "b_h6076": 50, "b_h617a": 40, "b_zengge": 45,
        },
        "buildup": {
            "h6076": (210, 0, 120),
            "h617a": (255, 100, 0),
            "zengge": (240, 30, 60),
            "b_h6076": 80, "b_h617a": 80, "b_zengge": 75,
        },
        "anticipation_dip": {
            "h6076": (10, 5, 25),
            "h617a": (0, 15, 20),
            "zengge": (30, 5, 10),
            "b_h6076": 15, "b_h617a": 15, "b_zengge": 15,
        },
        "drop": {
            "h6076": (0, 230, 255),
            "h617a": (255, 255, 255),
            "zengge": (255, 20, 100),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 95,
        },
        "drop_swell": {
            "h6076": (0, 180, 240),
            "h617a": (255, 30, 160),
            "zengge": (230, 40, 80),
            "b_h6076": 90, "b_h617a": 90, "b_zengge": 85,
        },
        "breakdown": {
            "h6076": (20, 15, 60),
            "h617a": (0, 60, 80),
            "zengge": (120, 25, 45),
            "b_h6076": 30, "b_h617a": 25, "b_zengge": 30,
        },
        "accent": {
            "h617a": (0, 255, 255),
            "b_h617a": 95,
        },
        "intimate": {
            "h6076": (20, 15, 60),
            "h617a": (0, 60, 80),
            "zengge": (120, 25, 45),
            "b_h6076": 25, "b_h617a": 18, "b_zengge": 25,
        },
        "energetic": {
            "h6076": (100, 0, 220),
            "h617a": (0, 240, 255),
            "zengge": (255, 20, 80),
            "b_h6076": 85, "b_h617a": 85, "b_zengge": 85,
        },
        "impact_highlight": {
            "h6076": (200, 245, 255),
            "h617a": (255, 255, 255),
            "zengge": (255, 40, 120),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 100,
        },
    },
}


def select_curated_palette_for_track(
    title: str = "",
    artist: str = "",
    profile: Optional[Any] = None,
    *,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> str:
    """Choose a curated identity from measured band balance and dynamics.

    These are conservative artistic rules, not genre or emotion recognition.
    Band powers come from the existing coarse IIR RMS channels, not a spectral
    centroid. Ratios avoid using playback level as a proxy for musical energy.
    Keep the established metadata matches and public string return value.
    """
    evidence: Dict[str, Any] = {"policy": "band-balance-dynamics-v1"}

    def choose(key: str, source: str, reason: str) -> str:
        if diagnostics is not None:
            diagnostics.clear()
            diagnostics.update(evidence, palette=key, source=source, reason=reason)
        return key

    t_low = (title or "").lower()
    a_low = (artist or "").lower()

    if "estranged" in t_low:
        return choose("indie_twilight", "metadata_match", "Established Estranged identity")
    if "radio" in t_low and ("beabadoobee" in a_low or "radio" in t_low):
        return choose("warm_nostalgia", "metadata_match", "Established Radio identity")
    if "pimple" in t_low or "illit" in a_low:
        return choose("dreamy_ethereal", "metadata_match", "Established Pimple/ILLIT identity")

    def fallback(reason: str) -> str:
        return choose("concert_standard", "fallback", reason)

    if profile is None:
        return fallback("missing_profile")
    channels = [getattr(profile, name, None) for name in ("rms", "bass", "mid", "high")]
    times = getattr(profile, "times", None)
    valid = getattr(profile, "valid", None)
    step = getattr(profile, "time_step_s", None)
    if (not isinstance(times, (list, tuple)) or not times
            or not isinstance(valid, (list, tuple)) or len(valid) != len(times)
            or any(not isinstance(c, (list, tuple)) or len(c) != len(times) for c in channels)):
        return fallback("missing_or_misaligned_channels")
    if (not isinstance(step, (int, float)) or isinstance(step, bool)
            or not math.isfinite(step) or step <= 0):
        return fallback("invalid_time_step")
    if (any(not isinstance(t, (int, float)) or isinstance(t, bool)
            or not math.isfinite(t) or t < 0 for t in times)
            or any(not math.isclose(times[i] - times[i - 1], step,
                                    rel_tol=0.001, abs_tol=0.0001)
                   for i in range(1, len(times)))):
        return fallback("invalid_or_irregular_time_grid")
    if any(not isinstance(v, bool) for v in valid):
        return fallback("invalid_validity_mask")
    indices = [i for i, measured in enumerate(valid) if measured]
    coverage = len(indices) / len(times)
    evidence["valid_fraction"] = coverage
    if coverage < 0.80:
        return fallback("insufficient_measured_coverage_below_80_percent")
    for c in channels:
        if any(not isinstance(c[i], (int, float)) or isinstance(c[i], bool)
               or not math.isfinite(c[i]) or not 0 <= c[i] <= 1 for i in indices):
            return fallback("invalid_measured_audio_values")

    rms, bass, mid, high = channels
    maximum = max((rms[i] for i in indices), default=0.0)
    if maximum < 0.001:
        return fallback("silent_or_negligible_signal")
    # Remove silence and near-silence so lead-ins do not imply dynamic drama.
    active = [i for i in indices if rms[i] > maximum * 0.05]
    evidence["active_duration_s"] = len(active) * step
    if len(active) < 10 or len(active) * step < 10.0:
        return fallback("insufficient_active_audio_below_10_seconds")
    powers = [sum(c[i] ** 2 for i in active) for c in (bass, mid, high)]
    total = sum(powers)
    nonbass = powers[1] + powers[2]
    if total <= 0 or nonbass / total < 0.10:
        return fallback("insufficient_mid_high_evidence")
    high_share = powers[2] / nonbass
    envelope = sorted(rms[i] for i in active)
    p10 = envelope[int(0.10 * (len(envelope) - 1))]
    p90 = envelope[int(0.90 * (len(envelope) - 1))]
    contrast = p90 / p10
    evidence.update(
        band_power_fractions=dict(zip(("bass", "mid", "high"), (p / total for p in powers))),
        high_share_of_mid_high=high_share,
        rms_p90_p10=contrast,
        thresholds={"subdued_high_share_max": 0.15, "bright_high_share_min": 0.25,
                    "steady_contrast_max": 2.0, "dynamic_contrast_min": 3.0},
    )
    # Gaps between thresholds deliberately leave ambiguous profiles at fallback.
    if high_share <= 0.15 and contrast <= 2.0:
        return choose("warm_nostalgia", "audio_rules", "Subdued upper spectrum and steady envelope: amber/copper warmth")
    if high_share <= 0.15 and contrast >= 3.0:
        return choose("indie_twilight", "audio_rules", "Subdued upper spectrum with broad dynamic contrast: restrained indigo/lavender")
    if high_share >= 0.25 and contrast <= 2.0:
        return choose("dreamy_ethereal", "audio_rules", "Bright upper spectrum and steady envelope: soft lavender/sky cyan")
    return fallback("ambiguous_spectral_balance_or_dynamics")


def derive_palette_from_artwork_color(
    artwork_rgb: Tuple[int, int, int],
    name: str = "Artwork Derived",
) -> Dict[str, Any]:
    """
    Derive a cohesive 3-fixture concert palette from a single primary album art color
    using classical color harmony theory with strict aesthetic and hardware constraints.
    """
    r, g, b = artwork_rgb
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)

    # Helper: HSV to RGB tuple (0-255)
    def _to_rgb(h_deg: float, s_val: float, v_val: float) -> Tuple[int, int, int]:
        h_norm = (h_deg % 360.0) / 360.0
        s_norm = max(0.0, min(1.0, s_val))
        v_norm = max(0.0, min(1.0, v_val))
        rgb_f = colorsys.hsv_to_rgb(h_norm, s_norm, v_norm)
        return (int(round(rgb_f[0] * 255)), int(round(rgb_f[1] * 255)), int(round(rgb_f[2] * 255)))

    base_deg = h * 360.0
    comp_deg = (base_deg + 180.0) % 360.0
    triad_deg = (base_deg + 120.0) % 360.0

    return {
        "name": f"{name} Harmony",
        "opening": {
            "h6076": _to_rgb(base_deg, 0.70, 0.35),
            "h617a": _to_rgb(comp_deg, 0.60, 0.25),
            "zengge": _to_rgb(triad_deg, 0.75, 0.40),
            "b_h6076": 35, "b_h617a": 25, "b_zengge": 40,
        },
        "verse": {
            "h6076": _to_rgb(base_deg, 0.80, 0.50),
            "h617a": _to_rgb(comp_deg, 0.75, 0.40),
            "zengge": _to_rgb(triad_deg, 0.70, 0.45),
            "b_h6076": 45, "b_h617a": 35, "b_zengge": 45,
        },
        "buildup": {
            "h6076": _to_rgb(base_deg + 25.0, 0.85, 0.80),
            "h617a": _to_rgb(comp_deg - 20.0, 0.90, 0.80),
            "zengge": (240, 60, 20),  # Radiant Sunset Warmth
            "b_h6076": 75, "b_h617a": 75, "b_zengge": 70,
        },
        "anticipation_dip": {
            "h6076": _to_rgb(base_deg, 0.85, 0.15),
            "h617a": _to_rgb(comp_deg, 0.85, 0.12),
            "zengge": (45, 12, 5),    # Low Ember
            "b_h6076": 15, "b_h617a": 12, "b_zengge": 15,
        },
        "drop": {
            "h6076": _to_rgb(comp_deg, 0.90, 1.0),
            "h617a": (245, 250, 255),  # Diamond Ice-White Flash
            "zengge": _to_rgb(base_deg, 0.95, 0.90),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 95,
        },
        "drop_swell": {
            "h6076": _to_rgb(base_deg, 0.95, 0.90),
            "h617a": _to_rgb(triad_deg, 0.95, 0.90),
            "zengge": _to_rgb(comp_deg, 0.95, 0.90),
            "b_h6076": 90, "b_h617a": 90, "b_zengge": 90,
        },
        "breakdown": {
            "h6076": _to_rgb(base_deg, 0.40, 0.35),
            "h617a": _to_rgb(comp_deg, 0.45, 0.25),
            "zengge": (130, 50, 20),  # Soft Twilight Amber
            "b_h6076": 30, "b_h617a": 20, "b_zengge": 30,
        },
        "accent": {
            "h617a": (255, 255, 255),
            "b_h617a": 95,
        },
        "intimate": {
            "h6076": _to_rgb(base_deg, 0.40, 0.30),
            "h617a": _to_rgb(comp_deg, 0.40, 0.20),
            "zengge": (130, 50, 20),
            "b_h6076": 25, "b_h617a": 18, "b_zengge": 25,
        },
        "energetic": {
            "h6076": _to_rgb(base_deg, 0.90, 0.85),
            "h617a": _to_rgb(comp_deg, 0.90, 0.85),
            "zengge": (245, 65, 30),
            "b_h6076": 85, "b_h617a": 85, "b_zengge": 85,
        },
        "impact_highlight": {
            "h6076": (220, 245, 255),
            "h617a": (255, 255, 255),
            "zengge": (255, 60, 100),
            "b_h6076": 100, "b_h617a": 100, "b_zengge": 100,
        },
    }


def derive_stage_palette_from_artwork(
    snapshot: ArtworkSnapshot,
    *,
    palettes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Existing concert envelopes, artwork hue family; no image processing."""
    if palettes is None:
        palettes = PALETTES
    palette = deepcopy(palettes['concert_standard'])
    palette['name'] = 'Artwork Hybrid v1'
    palette['visual_identity'] = 'Artwork primary and accent; musical section development'
    palette['primary_role'] = 'H6076 floor lamp: artwork primary family'
    palette['secondary_role'] = 'H617A strip: artwork secondary family'
    palette['backdrop_role'] = 'ZENGGE backdrop: full-spectrum artwork secondary family'
    primary = colorsys.rgb_to_hsv(*(x / 255 for x in snapshot.primary))
    secondary = colorsys.rgb_to_hsv(*(x / 255 for x in snapshot.secondary))
    for stage, entry in palette.items():
        if not isinstance(entry, dict) or stage in ('accent', 'impact_highlight'):
            continue
        for dev in ('h6076', 'h617a', 'zengge'):
            if dev not in entry:
                continue
            # Keep the brief strip impact neutral. Sustained scenes and P2
            # swells use the real artwork accent, rather than an invented triad.
            if stage == 'drop' and dev == 'h617a':
                continue
            anchor = primary if dev == 'h6076' else secondary
            if stage == 'drop' and dev == 'h6076':
                anchor = secondary
            _, saturation, value = colorsys.rgb_to_hsv(*(x / 255 for x in entry[dev]))
            saturation = min(.95, max(.40, (saturation + anchor[1]) * .5))
            color = tuple(round(x * 255) for x in colorsys.hsv_to_rgb(anchor[0], saturation, value))
            entry[dev] = color
    return palette
