"""
roomsync.engine.effects
~~~~~~~~~~~~~~~~
Expressive Concert Lighting Effects.

Provides four reusable, expressive, and artistic concert lighting effects:
  1. Atmospheric Bloom: Gradually opening room atmosphere with gentle color shift and smooth resolve.
  2. Impact / Blackout: Coordinated high-contrast hit with optional blackout anticipation dip.
  3. Vertical Color Sweep: Traveling color wave across Govee H6076's 7 individually addressable segments.
  4. Twinkle / Starlight: Subtle, organic starlight shimmering across segments with deterministic seeded timing.

All effects function as non-destructive temporary overlays over underlying lighting scenes,
supporting pause, resume, seeking, preemption/interruption, and exact baseline restoration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math
import random
from typing import Any, Callable, Dict, List, Optional, Tuple

from roomsync.engine.transition import (
    smoothstep,
    smootherstep,
    linear,
    cubic_ease_in_out,
    interpolate_color,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants & Color Palettes
# ---------------------------------------------------------------------------

EFFECT_BLOOM = "bloom"
EFFECT_IMPACT = "impact"
EFFECT_SWEEP = "sweep"
EFFECT_TWINKLE = "twinkle"
EFFECT_RISER = "riser"
EFFECT_PULSE = "pulse"
EFFECT_CASCADE = "cascade"
EFFECT_ACCENT = "accent"  # Legacy compatibility

# Presets for Impact / Accents
PRESET_ACCENT_FLASH = "accent_flash"
PRESET_CONCERT_DROP = "concert_drop"
PRESET_CLIMAX_IMPACT = "climax_impact"

IMPACT_PRESETS: Dict[str, Dict[str, Any]] = {
    PRESET_ACCENT_FLASH: {
        "blackout_duration": 0.0,
        "impact_color": (255, 255, 255),
        "impact_intensity": 100,
        "hold_duration": 0.15,
        "decay_duration": 0.20,
        "decay_easing": "smoothstep",
        "align": "impact",
        "anticipate_blackout": False,
        "description": "Fast white flash, no blackout, 150ms hold + 200ms decay. Default for A markers.",
    },
    PRESET_CONCERT_DROP: {
        "blackout_duration": 0.35,
        "impact_color": (0, 245, 255),
        "impact_intensity": 100,
        "hold_duration": 0.25,
        "decay_duration": 0.45,
        "decay_easing": "smoothstep",
        "align": "impact",
        "anticipate_blackout": True,
        "description": "350ms anticipatory blackout followed by a saturated cyan impact, 250ms hold + 450ms decay. Default for D markers.",
    },
    PRESET_CLIMAX_IMPACT: {
        "blackout_duration": 0.35,
        "impact_color": (255, 255, 255),
        "impact_intensity": 100,
        "hold_duration": 0.25,
        "decay_duration": 0.45,
        "decay_easing": "smoothstep",
        "align": "impact",
        "anticipate_blackout": True,
        "description": "Same blackout behavior, but brilliant white at full intensity. Optional for major moments.",
    },
}

ALL_EFFECT_TYPES = [
    EFFECT_BLOOM,
    EFFECT_IMPACT,
    EFFECT_SWEEP,
    EFFECT_TWINKLE,
    EFFECT_RISER,
    EFFECT_PULSE,
    EFFECT_CASCADE,
    EFFECT_ACCENT,
    PRESET_ACCENT_FLASH,
    PRESET_CONCERT_DROP,
    PRESET_CLIMAX_IMPACT,
]

# Curated Starlight Palette: Soft whites, pale lavender, muted blue, gentle gold
STARLIGHT_PALETTE: List[Tuple[int, int, int]] = [
    (245, 245, 255),  # Pure soft starlight white
    (225, 220, 255),  # Pale celestial lavender
    (210, 235, 255),  # Muted arctic blue
    (255, 245, 230),  # Gentle warm starlight champagne
    (235, 240, 250),  # Soft silver-blue starlight
]

# Named color aliases for easy JSON authoring
COLOR_ALIASES: Dict[str, Tuple[int, int, int]] = {
    "white": (255, 255, 255),
    "ice_white": (240, 248, 255),
    "warm_white": (255, 244, 229),
    "cyan": (0, 240, 255),
    "arctic_cyan": (0, 245, 255),
    "electric_blue": (10, 60, 255),
    "midnight_blue": (15, 25, 75),
    "royal_purple": (60, 15, 90),
    "violet": (140, 40, 220),
    "neon_magenta": (255, 10, 130),
    "electric_violet": (255, 20, 160),
    "coral": (255, 80, 50),
    "amber": (255, 150, 30),
    "gold": (255, 180, 20),
    "electric_gold": (255, 175, 0),
    "sunset_orange": (255, 100, 20),
    "teal": (0, 160, 150),
    "emerald": (0, 200, 100),
    "black": (0, 0, 0),
}


def parse_color(val: Any) -> Optional[Tuple[int, int, int]]:
    """Parse color from list, tuple, hex string, or color name alias."""
    if val is None:
        return None
    if isinstance(val, (list, tuple)) and len(val) >= 3:
        return (
            max(0, min(255, int(val[0]))),
            max(0, min(255, int(val[1]))),
            max(0, min(255, int(val[2]))),
        )
    if isinstance(val, str):
        v = val.strip().lower()
        if v in COLOR_ALIASES:
            return COLOR_ALIASES[v]
        if "," in v:
            parts = [p.strip() for p in v.split(",") if p.strip()]
            if len(parts) >= 3:
                try:
                    return (
                        max(0, min(255, int(parts[0]))),
                        max(0, min(255, int(parts[1]))),
                        max(0, min(255, int(parts[2]))),
                    )
                except ValueError:
                    pass
        if v.startswith("#"):
            hex_str = v.lstrip("#")
            if len(hex_str) == 6:
                try:
                    return (
                        int(hex_str[0:2], 16),
                        int(hex_str[2:4], 16),
                        int(hex_str[4:6], 16),
                    )
                except ValueError:
                    pass
    return None


def resolve_effect_easing(name: str) -> Callable[[float], float]:
    """Resolve easing name string to callable easing function."""
    key = str(name).strip().lower()
    if key in ("smootherstep", "smoother"):
        return smootherstep
    if key in ("linear", "lin"):
        return linear
    if key in ("cubic", "cubic_ease_in_out", "ease_in_out"):
        return cubic_ease_in_out
    if key in ("instant", "cut"):
        return lambda t: 1.0
    return smoothstep


# ---------------------------------------------------------------------------
# Effect Configuration Data Model
# ---------------------------------------------------------------------------


@dataclass
class EffectConfig:
    """
    Configuration parameters for an expressive concert lighting effect.

    Attributes
    ----------
    type : str
        Effect type: "bloom", "impact", "sweep", "twinkle", or "accent".
    duration : float
        Total effect duration in seconds.
    target_devices : List[str]
        Targeted device keys (e.g. ["all"], ["h6076"], ["h617a", "zengge"]).
    intensity : int
        Overall effect intensity scaling (1-100%). Default 100%.
    color : Optional[Tuple[int, int, int]]
        Primary effect color override (or None for context-aware color).
    easing : str
        Default easing curve for transitions. Default "smoothstep".
    params : Dict[str, Any]
        Effect-specific parameters.
    """

    type: str = EFFECT_BLOOM
    duration: float = 3.0
    target_devices: List[str] = field(default_factory=lambda: ["all"])
    intensity: int = 100
    color: Optional[Tuple[int, int, int]] = None
    easing: str = "smoothstep"
    preset: str = ""
    params: Dict[str, Any] = field(default_factory=dict)

    # -----------------------------------------------------------------------
    # Bloom Properties
    # -----------------------------------------------------------------------
    @property
    def peak_intensity(self) -> int:
        val = self.params.get("peak_intensity")
        if val is not None:
            return max(1, min(100, int(val)))
        return max(1, min(100, int(self.intensity)))

    @property
    def color_shift(self) -> Optional[Tuple[int, int, int]]:
        raw = self.params.get("color_shift")
        if raw is not None:
            return parse_color(raw)
        return self.color

    @property
    def attack_curve(self) -> str:
        return str(self.params.get("attack_curve", self.easing or "smoothstep"))

    @property
    def release_curve(self) -> str:
        return str(self.params.get("release_curve", self.easing or "smoothstep"))

    @property
    def attack_ratio(self) -> float:
        return max(0.05, min(0.80, float(self.params.get("attack_ratio", 0.40))))

    @property
    def hold_ratio(self) -> float:
        return max(0.0, min(0.60, float(self.params.get("hold_ratio", 0.20))))

    @property
    def release_ratio(self) -> float:
        return max(0.05, min(0.80, float(self.params.get("release_ratio", 0.40))))

    # -----------------------------------------------------------------------
    # Impact / Blackout Properties
    # -----------------------------------------------------------------------
    @property
    def blackout_duration(self) -> float:
        if "blackout_duration" in self.params:
            return max(0.0, float(self.params["blackout_duration"]))
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data and "blackout_duration" in preset_data:
            return float(preset_data["blackout_duration"])
        return 0.0

    @property
    def impact_intensity(self) -> int:
        val = self.params.get("impact_intensity")
        if val is not None:
            return max(1, min(100, int(val)))
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data and "impact_intensity" in preset_data:
            return int(preset_data["impact_intensity"])
        return max(1, min(100, int(self.intensity)))

    @property
    def impact_color(self) -> Optional[Tuple[int, int, int]]:
        raw = self.params.get("impact_color")
        if raw is not None:
            return parse_color(raw)
        if self.color is not None:
            return self.color
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data and "impact_color" in preset_data:
            return preset_data["impact_color"]
        return None

    @property
    def hold_duration(self) -> float:
        if "hold_duration" in self.params:
            return max(0.01, float(self.params["hold_duration"]))
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data and "hold_duration" in preset_data:
            return float(preset_data["hold_duration"])
        return 0.15

    @property
    def decay_duration(self) -> float:
        if "decay_duration" in self.params:
            return max(0.05, float(self.params["decay_duration"]))
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data and "decay_duration" in preset_data:
            return float(preset_data["decay_duration"])
        return 0.20

    @property
    def decay_easing(self) -> str:
        if "decay_easing" in self.params:
            return str(self.params["decay_easing"])
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data and "decay_easing" in preset_data:
            return str(preset_data["decay_easing"])
        return str(self.easing or "smoothstep")

    @property
    def anticipate_blackout(self) -> bool:
        """True if blackout should precede the target impact hit timestamp."""
        if "anticipate_blackout" in self.params:
            return bool(self.params["anticipate_blackout"])
        if "anticipate" in self.params:
            return bool(self.params["anticipate"])
        preset_data = IMPACT_PRESETS.get(self.preset or self.type)
        if preset_data:
            return bool(preset_data.get("anticipate_blackout", False))
        return self.blackout_duration > 0.0

    # -----------------------------------------------------------------------
    # Vertical Color Sweep Properties
    # -----------------------------------------------------------------------
    @property
    def direction(self) -> str:
        d = str(self.params.get("direction", "up")).strip().lower()
        return "down" if d in ("down", "downward", "descending") else "up"

    @property
    def wave_width(self) -> float:
        return max(0.8, min(4.0, float(self.params.get("wave_width", 2.0))))

    @property
    def trail_decay(self) -> float:
        return max(0.0, min(1.0, float(self.params.get("trail_decay", 0.5))))

    @property
    def sweep_color(self) -> Tuple[int, int, int]:
        c = parse_color(self.params.get("color")) or self.color
        return c if c is not None else (0, 240, 255)  # Default Arctic Cyan

    # -----------------------------------------------------------------------
    # Twinkle / Starlight Properties
    # -----------------------------------------------------------------------
    @property
    def density(self) -> float:
        return max(0.05, min(1.0, float(self.params.get("density", 0.25))))

    @property
    def min_brightness(self) -> Optional[int]:
        val = self.params.get("min_brightness")
        return max(1, min(100, int(val))) if val is not None else None

    @property
    def max_brightness(self) -> Optional[int]:
        val = self.params.get("max_brightness")
        return max(1, min(100, int(val))) if val is not None else None

    @property
    def twinkle_duration(self) -> float:
        return max(0.4, min(4.0, float(self.params.get("twinkle_duration", 1.4))))

    @property
    def random_seed(self) -> int:
        return int(self.params.get("random_seed", 42))

    @property
    def color_variation(self) -> str:
        return str(self.params.get("color_variation", "starlight"))

    # -----------------------------------------------------------------------
    # Serialization
    # -----------------------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "type": self.type,
            "duration": round(self.duration, 3),
            "target_devices": list(self.target_devices),
            "intensity": self.intensity,
            "easing": self.easing,
        }
        if self.preset:
            d["preset"] = self.preset
        if self.color is not None:
            d["color"] = list(self.color)
        if self.params:
            # Cleanly copy params, converting color tuples to lists if any
            clean_params = {}
            for k, v in self.params.items():
                if isinstance(v, tuple):
                    clean_params[k] = list(v)
                else:
                    clean_params[k] = v
            d["params"] = clean_params
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> EffectConfig:
        eff_type = str(data.get("type", data.get("effect_type", EFFECT_BLOOM))).lower().strip()
        preset = str(data.get("preset", "")).lower().strip()
        if not preset and eff_type in IMPACT_PRESETS:
            preset = eff_type
            eff_type = EFFECT_IMPACT

        # If preset is known, calculate duration default from preset
        p_data = IMPACT_PRESETS.get(preset, {})
        default_dur = (
            (
                p_data.get("blackout_duration", 0.0)
                + p_data.get("hold_duration", 0.15)
                + p_data.get("decay_duration", 0.20)
            )
            if p_data
            else 3.0
        )

        duration = max(0.05, float(data.get("duration", default_dur)))
        raw_targets = data.get("target_devices", ["all"])
        if isinstance(raw_targets, str):
            target_devices = [raw_targets.lower().strip()]
        elif isinstance(raw_targets, (list, tuple)):
            target_devices = [str(x).lower().strip() for x in raw_targets]
        else:
            target_devices = ["all"]

        intensity = max(1, min(100, int(data.get("intensity", 100))))
        color = parse_color(data.get("color"))
        easing = str(data.get("easing", "smoothstep"))

        # Merge explicit params and known top-level effect keys
        params = dict(data.get("params", {}))
        for key in (
            "peak_intensity",
            "color_shift",
            "attack_curve",
            "release_curve",
            "attack_ratio",
            "hold_ratio",
            "release_ratio",
            "blackout_duration",
            "impact_intensity",
            "impact_color",
            "hold_duration",
            "decay_duration",
            "decay_easing",
            "anticipate_blackout",
            "anticipate",
            "align",
            "direction",
            "wave_width",
            "trail_decay",
            "density",
            "min_brightness",
            "max_brightness",
            "twinkle_duration",
            "random_seed",
            "color_variation",
            "dip_mode",
            "ember_color",
            "spatial_shape",
            "device_peak_colors",
            "device_impact_colors",
            "per_device_intensity",
            "star_colors",
            "strip_mode",
            "style",
            "beat_times",
            "period_s",
            "accent_color",
            "secondary_color",
            "start_brightness",
            "peak_brightness",
        ):
            if key in data and key not in params:
                params[key] = data[key]

        return cls(
            type=eff_type,
            duration=duration,
            target_devices=target_devices,
            intensity=intensity,
            color=color,
            easing=easing,
            preset=preset,
            params=params,
        )


# ---------------------------------------------------------------------------
# Effect Evaluation Frame Result
# ---------------------------------------------------------------------------


@dataclass
class EffectFrame:
    """Evaluated hardware state for a single animation frame of an active effect."""

    whole_device_colors: Dict[str, Tuple[int, int, int]] = field(default_factory=dict)
    whole_device_brightness: Dict[str, int] = field(default_factory=dict)
    # dev_key -> list of (color, mask) writes for segmented devices (e.g. H6076)
    segment_masks: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = field(default_factory=dict)
    is_complete: bool = False


# ---------------------------------------------------------------------------
# Active Effect Instances
# ---------------------------------------------------------------------------


class ActiveEffect:
    """Base class for an in-flight lighting effect overlay."""

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        self.config = config
        self.start_track_time_s = start_track_time_s
        self.duration = config.duration
        self.base_colors = dict(base_colors)
        self.base_brightness = dict(base_brightness)
        self.label = label
        self.last_dispatch_wall: float = 0.0
        self.last_dispatch_track: float = start_track_time_s
        self._is_finished: bool = False

    @property
    def target_devices(self) -> List[str]:
        return self.config.target_devices

    def targets_device(self, dev_key: str) -> bool:
        k = dev_key.lower().strip()
        if "all" in self.target_devices or "*" in self.target_devices:
            return True
        return k in [d.lower().strip() for d in self.target_devices]

    def is_complete(self, current_t: float) -> bool:
        if self._is_finished:
            return True
        return (current_t - self.start_track_time_s) >= (self.duration - 1e-5)

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        """Evaluate effect state at timeline time current_t."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Effect 1: Atmospheric Bloom Implementation
# ---------------------------------------------------------------------------


class ActiveBloomEffect(ActiveEffect):
    """
    Atmospheric Bloom: Smoothly expands room atmosphere, gently shifting hue and brightness,
    sustaining the expanded mood, and resolving gracefully into the underlying lighting scene.
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        dur = max(0.1, config.duration)
        self.attack_dur = dur * config.attack_ratio
        self.hold_dur = dur * config.hold_ratio
        self.release_dur = max(0.05, dur - self.attack_dur - self.hold_dur)

        self.attack_ease = resolve_effect_easing(config.attack_curve)
        self.release_ease = resolve_effect_easing(config.release_curve)

        # Precompute coordinated peak targets across all three fixture roles
        self.peak_colors: Dict[str, Tuple[int, int, int]] = {}
        self.peak_brightness: Dict[str, int] = {}

        raw_dev_peaks = config.params.get("device_peak_colors")
        parsed_dev_peaks: Dict[str, Tuple[int, int, int]] = {}
        if isinstance(raw_dev_peaks, dict):
            for dev_k, dev_val in raw_dev_peaks.items():
                parsed = parse_color(dev_val)
                if parsed is not None:
                    parsed_dev_peaks[str(dev_k).lower()] = parsed

        raw_dev_intensity = config.params.get("per_device_intensity")
        dev_intensity: Dict[str, int] = {}
        if isinstance(raw_dev_intensity, dict):
            for dev_k, dev_val in raw_dev_intensity.items():
                try:
                    dev_intensity[str(dev_k).lower()] = max(1, min(100, int(dev_val)))
                except (TypeError, ValueError):
                    pass

        # 1. Primary Atmosphere: H6076 Floor Lamp
        lamp_base = base_colors.get("h6076", (15, 25, 75))
        lamp_base_b = base_brightness.get("h6076", 40)
        peak_b_lamp = dev_intensity.get("h6076", min(100, max(lamp_base_b + 25, config.peak_intensity)))
        if "h6076" in parsed_dev_peaks:
            peak_c_lamp = parsed_dev_peaks["h6076"]
        elif config.color_shift is not None:
            peak_c_lamp = config.color_shift
        else:
            # Complementary expansive bloom based on hue
            if lamp_base[2] > lamp_base[0]:  # Cool/blue base -> bloom into radiant celestial violet/cyan
                peak_c_lamp = (min(255, lamp_base[0] + 80), min(255, lamp_base[1] + 60), 255)
            else:  # Warm base -> bloom into golden amber/coral
                peak_c_lamp = (255, min(255, lamp_base[1] + 70), min(255, lamp_base[2] + 40))
        self.peak_colors["h6076"] = peak_c_lamp
        self.peak_brightness["h6076"] = peak_b_lamp

        # 2. Supporting Movement: H617A LED Strip
        strip_base = base_colors.get("h617a", (0, 35, 45))
        strip_base_b = base_brightness.get("h617a", 30)
        peak_b_strip = dev_intensity.get("h617a", min(100, max(strip_base_b + 25, int(config.peak_intensity * 0.85))))
        if "h617a" in parsed_dev_peaks:
            peak_c_strip = parsed_dev_peaks["h617a"]
        else:
            # Complementary counter-movement tint
            if lamp_base[2] > lamp_base[0]:
                peak_c_strip = (min(255, strip_base[0] + 40), min(255, strip_base[1] + 120), 255)
            else:
                peak_c_strip = (255, min(255, strip_base[1] + 110), min(255, strip_base[2] + 60))
        self.peak_colors["h617a"] = peak_c_strip
        self.peak_brightness["h617a"] = peak_b_strip

        # 3. Backdrop Wash: ZENGGE Sunset Projector
        proj_base = base_colors.get("zengge", (130, 50, 10))
        proj_base_b = base_brightness.get("zengge", 40)
        peak_b_proj = dev_intensity.get("zengge", min(100, max(proj_base_b + 20, int(config.peak_intensity * 0.90))))
        if "zengge" in parsed_dev_peaks:
            peak_c_proj = parsed_dev_peaks["zengge"]
        else:
            peak_c_proj = (255, min(255, proj_base[1] + 80), min(255, proj_base[2] + 40))
        self.peak_colors["zengge"] = peak_c_proj
        self.peak_brightness["zengge"] = peak_b_proj

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s
        total_dur = self.duration

        if elapsed >= total_dur:
            self._is_finished = True
            return EffectFrame(
                whole_device_colors=dict(current_base_colors),
                whole_device_brightness=dict(current_base_brightness),
                is_complete=True,
            )

        frame_colors: Dict[str, Tuple[int, int, int]] = {}
        frame_brightness: Dict[str, int] = {}

        # Determine phase and progress
        if elapsed < self.attack_dur:
            # Attack phase: smoothstep expansion toward peak atmosphere
            p = max(0.0, min(1.0, elapsed / self.attack_dur))
            e = self.attack_ease(p)
            for dev in ("h6076", "h617a", "zengge"):
                if self.targets_device(dev):
                    start_c = self.base_colors.get(dev, (0, 0, 0))
                    peak_c = self.peak_colors.get(dev, start_c)
                    frame_colors[dev] = interpolate_color(start_c, peak_c, p, self.attack_ease)

                    start_b = self.base_brightness.get(dev, 30)
                    peak_b = self.peak_brightness.get(dev, 70)
                    frame_brightness[dev] = int(start_b + (peak_b - start_b) * e)

        elif elapsed < (self.attack_dur + self.hold_dur):
            # Hold phase: sustain expanded atmosphere
            for dev in ("h6076", "h617a", "zengge"):
                if self.targets_device(dev):
                    frame_colors[dev] = self.peak_colors.get(dev, (255, 255, 255))
                    frame_brightness[dev] = self.peak_brightness.get(dev, 80)

        else:
            # Release phase: resolve gracefully back to current underlying base scene
            rel_elapsed = elapsed - self.attack_dur - self.hold_dur
            p = max(0.0, min(1.0, rel_elapsed / self.release_dur))
            e = self.release_ease(p)
            for dev in ("h6076", "h617a", "zengge"):
                if self.targets_device(dev):
                    peak_c = self.peak_colors.get(dev, (255, 255, 255))
                    dest_c = current_base_colors.get(dev, self.base_colors.get(dev, (0, 0, 0)))
                    frame_colors[dev] = interpolate_color(peak_c, dest_c, p, self.release_ease)

                    peak_b = self.peak_brightness.get(dev, 80)
                    dest_b = current_base_brightness.get(dev, self.base_brightness.get(dev, 40))
                    frame_brightness[dev] = int(peak_b + (dest_b - peak_b) * e)

        return EffectFrame(
            whole_device_colors=frame_colors,
            whole_device_brightness=frame_brightness,
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect 2: Impact / Blackout Implementation
# ---------------------------------------------------------------------------


class ActiveImpactEffect(ActiveEffect):
    """
    Impact / Blackout: Coordinated high-contrast musical hit.
    Supports an optional blackout dip into darkness before triggering a sharp,
    contrast-aware brightness/color impact and smooth decay return to the scene.
    Preserves 100% compatibility with existing A-marker musical accents.
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        self.blackout_dur = config.blackout_duration
        self.hold_dur = config.hold_duration
        self.decay_dur = config.decay_duration
        self.decay_ease = resolve_effect_easing(config.decay_easing)
        self.duration = self.blackout_dur + self.hold_dur + self.decay_dur
        self.dip_mode = str(config.params.get("dip_mode", "blackout")).strip().lower()
        self.ember_color = parse_color(config.params.get("ember_color")) or base_colors.get("h617a", (180, 140, 220))
        self.spatial_shape = str(config.params.get("spatial_shape", "full")).strip().lower()

        # Determine contrast-aware impact colors across fixtures
        self.impact_colors: Dict[str, Tuple[int, int, int]] = {}
        self.impact_brightness: Dict[str, int] = {}

        device_impact_colors = config.params.get("device_impact_colors")
        parsed_device_colors: Dict[str, Tuple[int, int, int]] = {}
        if isinstance(device_impact_colors, dict):
            for dev_k, dev_rgb in device_impact_colors.items():
                parsed = parse_color(dev_rgb)
                if parsed is not None:
                    parsed_device_colors[str(dev_k).lower()] = parsed

        raw_dev_int = config.params.get("per_device_intensity")
        dev_int: Dict[str, int] = {}
        if isinstance(raw_dev_int, dict):
            for dev_k, dev_val in raw_dev_int.items():
                try:
                    dev_int[str(dev_k).lower()] = max(1, min(100, int(dev_val)))
                except (TypeError, ValueError):
                    pass

        if parsed_device_colors:
            # Explicit palette-coherent per-fixture impact colors take highest priority
            fallback_rgb = next(iter(parsed_device_colors.values()))
            for dev in ("h6076", "h617a", "zengge"):
                self.impact_colors[dev] = parsed_device_colors.get(dev, fallback_rgb)
                self.impact_brightness[dev] = dev_int.get(dev, config.impact_intensity)
        elif config.impact_color is not None:
            # Explicit authored impact color
            for dev in ("h6076", "h617a", "zengge"):
                self.impact_colors[dev] = config.impact_color
                self.impact_brightness[dev] = dev_int.get(dev, config.impact_intensity)
        elif self.blackout_dur > 0.0:
            # Theatrical Blackout Drop: Use bold chromatic punch rather than a blinding white strobe flash
            lamp_base = base_colors.get("h6076", (0, 0, 0))
            is_cool = lamp_base[2] >= lamp_base[0]
            # Vivid Arctic Cyan punch on cool baselines; Vivid Neon Magenta on warm baselines
            punch_color = (0, 245, 255) if is_cool else (230, 20, 255)
            for dev in ("h6076", "h617a", "zengge"):
                self.impact_colors[dev] = punch_color
                self.impact_brightness[dev] = dev_int.get(dev, config.impact_intensity)
        else:
            # Zero blackout dip: 100% backward compatible with existing A-marker contrast accents
            from roomsync.engine.show_model import generate_contrast_accent

            c_dict, b_dict = generate_contrast_accent(base_colors, base_brightness)
            self.impact_colors = c_dict
            self.impact_brightness = {
                k: min(100, int(v * (config.impact_intensity / 100.0))) for k, v in b_dict.items()
            }

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s

        if elapsed >= self.duration:
            self._is_finished = True
            return EffectFrame(
                whole_device_colors=dict(current_base_colors),
                whole_device_brightness=dict(current_base_brightness),
                is_complete=True,
            )

        frame_colors: Dict[str, Tuple[int, int, int]] = {}
        frame_brightness: Dict[str, int] = {}

        # 1. Blackout Dip Phase
        if self.blackout_dur > 0.0 and elapsed < (self.blackout_dur - 1e-4):
            for dev in ("h6076", "h617a", "zengge"):
                if self.targets_device(dev):
                    frame_colors[dev] = (0, 0, 0)
                    frame_brightness[dev] = 0
            return EffectFrame(
                whole_device_colors=frame_colors,
                whole_device_brightness=frame_brightness,
                is_complete=False,
            )

        # 2. Peak Impact Hold Phase
        impact_elapsed = elapsed - self.blackout_dur
        if impact_elapsed < self.hold_dur:
            seg_masks: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = {}
            for dev in ("h6076", "h617a", "zengge"):
                if self.targets_device(dev):
                    frame_colors[dev] = self.impact_colors.get(dev, (255, 255, 255))
                    frame_brightness[dev] = self.impact_brightness.get(dev, 100)
            if self.spatial_shape == "crown" and self.targets_device("h6076"):
                lamp_base = current_base_colors.get("h6076", self.base_colors.get("h6076", (0, 0, 0)))
                seg_masks["h6076"] = [
                    (frame_colors["h6076"], 0x0070),  # Top 3 segments (5-7) crown punch
                    (lamp_base, 0x000F),  # Lower 4 segments remain grounded
                ]
            return EffectFrame(
                whole_device_colors=frame_colors,
                whole_device_brightness=frame_brightness,
                segment_masks=seg_masks,
                is_complete=False,
            )

        # 3. Smoothstep Decay Phase
        decay_elapsed = impact_elapsed - self.hold_dur
        p = max(0.0, min(1.0, decay_elapsed / self.decay_dur))
        e = self.decay_ease(p)

        for dev in ("h6076", "h617a", "zengge"):
            if self.targets_device(dev):
                imp_c = self.impact_colors.get(dev, (255, 255, 255))
                dest_c = current_base_colors.get(dev, self.base_colors.get(dev, (0, 0, 0)))
                frame_colors[dev] = interpolate_color(imp_c, dest_c, p, self.decay_ease)

                imp_b = self.impact_brightness.get(dev, 100)
                dest_b = current_base_brightness.get(dev, self.base_brightness.get(dev, 50))
                frame_brightness[dev] = int(imp_b + (dest_b - imp_b) * e)

        return EffectFrame(
            whole_device_colors=frame_colors,
            whole_device_brightness=frame_brightness,
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect 3: Vertical Color Sweep Implementation
# ---------------------------------------------------------------------------


class ActiveSweepEffect(ActiveEffect):
    """
    Vertical Color Sweep: Moves a color wave smoothly upward or downward through
    the Govee H6076 floor lamp's seven addressable segments, blending cleanly into
    the surrounding room atmosphere and restoring all segments upon completion.
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        self.direction = config.direction
        self.wave_width = config.wave_width
        self.trail_decay = config.trail_decay
        self.sweep_color = config.sweep_color
        self.segment_count = 7
        self._last_active_mask = 0

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s
        total_dur = max(0.1, self.duration)

        lamp_base_c = current_base_colors.get("h6076", self.base_colors.get("h6076", (15, 25, 75)))
        lamp_base_b = current_base_brightness.get("h6076", self.base_brightness.get("h6076", 40))

        if elapsed >= total_dur:
            self._is_finished = True
            # Final frame: Restore all 7 segments to whole-device base scene color in 1 write!
            return EffectFrame(
                whole_device_colors={"h6076": lamp_base_c},
                whole_device_brightness={"h6076": lamp_base_b},
                segment_masks={"h6076": [(lamp_base_c, 0x007F)]},
                is_complete=True,
            )

        p = max(0.0, min(1.0, elapsed / total_dur))
        w = self.wave_width

        # Wave center traveling across segment indices 1.0 to 7.0
        if self.direction == "up":
            # Travel from bottom (1) to top (7)
            center = (1.0 - w) + p * (float(self.segment_count) + 2.0 * w - 1.0)
        else:
            # Travel from top (7) to bottom (1)
            center = (float(self.segment_count) + w) - p * (float(self.segment_count) + 2.0 * w - 1.0)

        # Compute active wave segments
        sweep_mask = 0
        base_mask = 0
        for seg in range(1, self.segment_count + 1):
            dist = abs(float(seg) - center)
            if dist <= w:
                # Cosine wave falloff
                intensity = math.cos((math.pi * dist) / (2.0 * w)) ** 2
                if intensity >= 0.30:
                    sweep_mask |= 1 << (seg - 1)
                else:
                    base_mask |= 1 << (seg - 1)
            else:
                base_mask |= 1 << (seg - 1)

        masks: List[Tuple[Tuple[int, int, int], int]] = []
        # If wave mask changed, send updates
        if sweep_mask != self._last_active_mask:
            # Calculate segments that were previously in the sweep but now should restore
            exited_mask = (self._last_active_mask & ~sweep_mask) & 0x007F
            if exited_mask:
                masks.append((lamp_base_c, exited_mask))
            if sweep_mask:
                masks.append((self.sweep_color, sweep_mask))
            self._last_active_mask = sweep_mask

        return EffectFrame(
            whole_device_colors={"h6076": self.sweep_color if sweep_mask else lamp_base_c},
            whole_device_brightness={"h6076": min(100, max(lamp_base_b, self.config.intensity))},
            segment_masks={"h6076": masks},
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect 4: Twinkle / Starlight Implementation ✨
# ---------------------------------------------------------------------------


@dataclass
class _StarEvent:
    """Precomputed individual star appearance in a deterministic twinkle passage."""

    segment: int
    start_t: float
    duration: float
    color: Tuple[int, int, int]
    peak_brightness: int


class ActiveTwinkleEffect(ActiveEffect):
    """
    Twinkle / Starlight ✨: Subtle, organic shimmering atmosphere resembling scattered stars.
    Gently brightens and fades individual segments independently with deterministic seeded timing,
    preserving the room's atmospheric color wash without chaotic party strobing.
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        self.density = config.density
        self.star_dur = config.twinkle_duration
        self.random_seed = config.random_seed
        self.segment_count = 7
        self._last_segment_colors: Dict[int, Tuple[int, int, int]] = {}

        # Base brightness on lamp
        lamp_base_b = base_brightness.get("h6076", 35)
        self.min_b = config.min_brightness if config.min_brightness is not None else lamp_base_b
        self.max_b = config.max_brightness if config.max_brightness is not None else min(80, lamp_base_b + 25)

        # Precompute deterministic star schedule
        custom_stars = config.params.get("star_colors")
        star_palette: List[Tuple[int, int, int]] = []
        if isinstance(custom_stars, (list, tuple)):
            for item in custom_stars:
                parsed = parse_color(item)
                if parsed is not None:
                    star_palette.append(parsed)
        if not star_palette:
            star_palette = list(STARLIGHT_PALETTE)
        self.star_palette = star_palette

        rng = random.Random(self.random_seed)
        total_dur = max(0.5, self.duration)
        star_count = max(2, int(total_dur * self.density * 2.5))
        self.schedule: List[_StarEvent] = []

        for _ in range(star_count):
            t_start = rng.uniform(0.05, max(0.1, total_dur - self.star_dur * 0.75))
            seg = rng.randint(1, self.segment_count)
            dur = self.star_dur * rng.uniform(0.85, 1.25)
            color = rng.choice(self.star_palette)
            self.schedule.append(
                _StarEvent(
                    segment=seg,
                    start_t=t_start,
                    duration=dur,
                    color=color,
                    peak_brightness=self.max_b,
                )
            )

        self.schedule.sort(key=lambda s: s.start_t)

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s
        total_dur = self.duration

        lamp_base_c = current_base_colors.get("h6076", self.base_colors.get("h6076", (15, 25, 75)))
        lamp_base_b = current_base_brightness.get("h6076", self.base_brightness.get("h6076", 40))

        if elapsed >= total_dur:
            self._is_finished = True
            # Complete: Restore all 7 segments to whole-device base scene color in 1 write!
            return EffectFrame(
                whole_device_colors={"h6076": lamp_base_c},
                whole_device_brightness={"h6076": lamp_base_b},
                segment_masks={"h6076": [(lamp_base_c, 0x007F)]},
                is_complete=True,
            )

        # Find active stars on each segment at elapsed track time
        current_seg_colors: Dict[int, Tuple[int, int, int]] = {}
        for seg in range(1, self.segment_count + 1):
            current_seg_colors[seg] = lamp_base_c

        for star in self.schedule:
            if star.start_t <= elapsed < (star.start_t + star.duration):
                # Star is active!
                u = (elapsed - star.start_t) / star.duration
                if u < 0.40:
                    # Attack: smooth swell from base to star color
                    w = smoothstep(u / 0.40)
                    c = interpolate_color(lamp_base_c, star.color, w, smoothstep)
                elif u < 0.60:
                    # Hold: gentle peak starlight
                    c = star.color
                else:
                    # Decay: soft resolve back to base
                    w = smoothstep((u - 0.60) / 0.40)
                    c = interpolate_color(star.color, lamp_base_c, w, smoothstep)
                current_seg_colors[star.segment] = c

        # Find changed segments since last frame to minimize BLE writes
        masks: List[Tuple[Tuple[int, int, int], int]] = []
        for seg, col in current_seg_colors.items():
            if col != self._last_segment_colors.get(seg):
                masks.append((col, 1 << (seg - 1)))
                self._last_segment_colors[seg] = col

        return EffectFrame(
            whole_device_colors={"h6076": lamp_base_c},
            whole_device_brightness={"h6076": lamp_base_b},
            segment_masks={"h6076": masks},
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect 5: Tension Riser (Multi-Fixture Buildup Climber)
# ---------------------------------------------------------------------------


class ActiveRiserEffect(ActiveEffect):
    """
    Tension Riser: Synchronized multi-fixture buildup effect.
    - H6076 (7 vertical segments): Climbs progressively bottom-to-top (segments 1..7)
      from base atmosphere into intense peak color as tension escalates.
    - H617A (15 linear segments, via roomsync.engine.spatial): Converges symmetrically from
      outer wings inward to center segment 7 ("tension pinch") before a drop.
    - ZENGGE: Smoothly ramps intensity and hue warmth/energy toward peak.
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        self.segment_count = 7
        self.ease_fn = resolve_effect_easing(config.easing or "cubic")
        self.strip_mode = str(config.params.get("strip_mode", "converge")).strip().lower()
        self._last_fill_mask = -1
        self._last_crown_mask = -1

        raw_dev_peaks = config.params.get("device_peak_colors")
        parsed_peaks: Dict[str, Tuple[int, int, int]] = {}
        if isinstance(raw_dev_peaks, dict):
            for k, v in raw_dev_peaks.items():
                pc = parse_color(v)
                if pc is not None:
                    parsed_peaks[str(k).lower()] = pc

        fallback_peak = config.color or (255, 190, 90)
        self.peak_colors: Dict[str, Tuple[int, int, int]] = {
            "h6076": parsed_peaks.get("h6076", fallback_peak),
            "h617a": parsed_peaks.get("h617a", fallback_peak),
            "zengge": parsed_peaks.get("zengge", fallback_peak),
        }
        self.start_brightness: Dict[str, int] = {
            dev: max(8, min(100, int(config.params.get("start_brightness", base_brightness.get(dev, 40)))))
            for dev in ("h6076", "h617a", "zengge")
        }
        peak_target = max(20, min(100, int(config.params.get("peak_brightness", config.intensity))))
        self.peak_brightness: Dict[str, int] = {
            "h6076": peak_target,
            "h617a": peak_target,
            "zengge": max(20, min(100, int(round(peak_target * 0.92)))),
        }

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s
        total_dur = max(0.1, self.duration)

        if elapsed >= total_dur:
            self._is_finished = True
            colors = {
                d: current_base_colors.get(d, self.base_colors.get(d, (0, 0, 0)))
                for d in ("h6076", "h617a", "zengge")
                if self.targets_device(d)
            }
            levels = {d: current_base_brightness.get(d, self.base_brightness.get(d, 40)) for d in colors}
            seg_masks = {"h6076": [(colors["h6076"], 0x007F)]} if "h6076" in colors else {}
            return EffectFrame(
                whole_device_colors=colors,
                whole_device_brightness=levels,
                segment_masks=seg_masks,
                is_complete=True,
            )

        p = max(0.0, min(1.0, elapsed / total_dur))
        # Accelerate tension gently in the second half (quadratic-smooth hybrid)
        e = 0.45 * smoothstep(p) + 0.55 * (p * p)

        frame_colors: Dict[str, Tuple[int, int, int]] = {}
        frame_brightness: Dict[str, int] = {}
        seg_masks: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = {}

        for dev in ("h6076", "h617a", "zengge"):
            if not self.targets_device(dev):
                continue
            start_c = self.base_colors.get(dev, (0, 0, 0))
            peak_c = self.peak_colors[dev]
            frame_colors[dev] = interpolate_color(start_c, peak_c, e, linear)
            sb = self.start_brightness[dev]
            pb = self.peak_brightness[dev]
            frame_brightness[dev] = max(1, min(100, int(round(sb + (pb - sb) * e))))

        if self.targets_device("h6076"):
            lamp_base = self.base_colors.get("h6076", (15, 25, 75))
            lamp_peak = self.peak_colors["h6076"]
            # Fill climbs from 1 segment up to all 7 segments; top active segment gets brighter crown tip
            lit_count = max(1, min(self.segment_count, int(math.floor(e * self.segment_count + 1.0))))
            fill_mask = (1 << lit_count) - 1
            crown_bit = 1 << (lit_count - 1)
            body_mask = fill_mask & ~crown_bit
            unlit_mask = 0x007F & ~fill_mask

            body_col = interpolate_color(lamp_base, lamp_peak, min(1.0, 0.35 + 0.65 * e), linear)
            crown_col = interpolate_color(lamp_peak, (255, 255, 255), min(0.45, 0.15 + 0.30 * e), linear)

            masks: List[Tuple[Tuple[int, int, int], int]] = []
            if unlit_mask:
                masks.append((lamp_base, unlit_mask))
            if body_mask:
                masks.append((body_col, body_mask))
            masks.append((crown_col, crown_bit))
            seg_masks["h6076"] = masks

        return EffectFrame(
            whole_device_colors=frame_colors,
            whole_device_brightness=frame_brightness,
            segment_masks=seg_masks,
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect 6: Tempo-Locked Kinetic Pulse / Chase / Room Dialogue
# ---------------------------------------------------------------------------


class ActivePulseEffect(ActiveEffect):
    """
    Tempo-Locked Kinetic Pulse: Smooth beat-synchronized spatial motion for
    high-energy choruses, instrumental solos, and 3-fixture room call-and-response.
    Styles:
      - 'horizon_wave': Smooth rhythmic luminance/color breath expanding outward.
      - 'comet': Gliding spatial wave sweeping back-and-forth across the room.
      - 'blinder': Alternating stage wings (left/right on H617A, upper/lower on H6076).
      - 'dialogue': Staggered 3-fixture call-and-response (ZENGGE -> H6076 -> H617A).
    Strictly BLE-safe smooth cosine envelopes (never frantic strobing).
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        self.style = str(config.params.get("style", "horizon_wave")).strip().lower()
        self.period_s = max(0.45, float(config.params.get("period_s", 1.0)))
        raw_beats = config.params.get("beat_times")
        self.beat_times: List[float] = (
            sorted(float(b) for b in raw_beats if isinstance(b, (int, float)) and math.isfinite(b))
            if isinstance(raw_beats, (list, tuple))
            else []
        )

        self.accent_color = parse_color(config.params.get("accent_color")) or config.color or (0, 235, 255)
        self.secondary_color = parse_color(config.params.get("secondary_color")) or self.accent_color

    def musical_phase(self, current_t: float) -> Tuple[int, float]:
        """Return (cycle_index, frac_in_cycle [0..1)) locked to beat grid if available."""
        if len(self.beat_times) >= 2:
            # Find surrounding beats
            if current_t <= self.beat_times[0]:
                return 0, 0.0
            for idx in range(len(self.beat_times) - 1):
                b0, b1 = self.beat_times[idx], self.beat_times[idx + 1]
                if b0 <= current_t < b1:
                    span = max(0.05, b1 - b0)
                    return idx, max(0.0, min(1.0, (current_t - b0) / span))
            # Extrapolate cleanly past final beat
            tail = current_t - self.beat_times[-1]
            extra = tail / self.period_s
            return len(self.beat_times) - 1 + int(extra), extra % 1.0
        elapsed = max(0.0, current_t - self.start_track_time_s)
        cycles = elapsed / self.period_s
        return int(cycles), cycles % 1.0

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s
        total_dur = max(0.2, self.duration)

        if elapsed >= total_dur:
            self._is_finished = True
            colors = {
                d: current_base_colors.get(d, self.base_colors.get(d, (0, 0, 0)))
                for d in ("h6076", "h617a", "zengge")
                if self.targets_device(d)
            }
            levels = {d: current_base_brightness.get(d, self.base_brightness.get(d, 40)) for d in colors}
            seg_masks = {"h6076": [(colors["h6076"], 0x007F)]} if "h6076" in colors else {}
            return EffectFrame(
                whole_device_colors=colors,
                whole_device_brightness=levels,
                segment_masks=seg_masks,
                is_complete=True,
            )

        # Smooth fade-in and fade-out window envelope so the kinetic passage melts into the base scene
        fade_edge = min(0.6, total_dur * 0.18)
        env = 1.0
        if elapsed < fade_edge:
            env = smoothstep(elapsed / max(0.05, fade_edge))
        elif (total_dur - elapsed) < fade_edge:
            env = smoothstep((total_dur - elapsed) / max(0.05, fade_edge))

        cycle_idx, frac = self.musical_phase(current_t)
        # Smooth cosine pulse peaking softly near the beat and gliding down
        wave = 0.5 * (1.0 + math.cos(2.0 * math.pi * frac))
        pulse_amt = wave * env

        frame_colors: Dict[str, Tuple[int, int, int]] = {}
        frame_brightness: Dict[str, int] = {}
        seg_masks: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = {}

        lamp_base = current_base_colors.get("h6076", self.base_colors.get("h6076", (20, 40, 120)))
        strip_base = current_base_colors.get("h617a", self.base_colors.get("h617a", (0, 120, 180)))
        proj_base = current_base_colors.get("zengge", self.base_colors.get("zengge", (150, 60, 80)))

        lamp_b = current_base_brightness.get("h6076", self.base_brightness.get("h6076", 70))
        strip_b = current_base_brightness.get("h617a", self.base_brightness.get("h617a", 70))
        proj_b = current_base_brightness.get("zengge", self.base_brightness.get("zengge", 65))

        if self.style == "dialogue":
            # 4-beat staggered room dialogue: Beat 0=ZENGGE, Beat 1=H6076, Beat 2=H617A, Beat 3=Unified
            slot = cycle_idx % 4
            z_w = pulse_amt if slot in (0, 3) else 0.15 * env
            l_w = pulse_amt if slot in (1, 3) else 0.15 * env
            s_w = pulse_amt if slot in (2, 3) else 0.15 * env

            if self.targets_device("h6076"):
                col = interpolate_color(lamp_base, self.accent_color, 0.55 * l_w, linear)
                frame_colors["h6076"] = col
                frame_brightness["h6076"] = min(100, int(round(lamp_b + 16 * l_w)))
                seg_masks["h6076"] = [(col, 0x0078), (lamp_base, 0x0007)] if l_w > 0.35 else [(lamp_base, 0x007F)]
            if self.targets_device("h617a"):
                frame_colors["h617a"] = interpolate_color(strip_base, self.secondary_color, 0.65 * s_w, linear)
                frame_brightness["h617a"] = min(100, int(round(strip_b + 18 * s_w)))
            if self.targets_device("zengge"):
                frame_colors["zengge"] = interpolate_color(proj_base, self.accent_color, 0.55 * z_w, linear)
                frame_brightness["zengge"] = min(100, int(round(proj_b + 16 * z_w)))

        elif self.style == "blinder":
            # Alternating upper/lower column on H6076 and alternating left/right wings on H617A (via spatial.py)
            even = (cycle_idx % 2) == 0
            if self.targets_device("h6076"):
                hit_col = interpolate_color(lamp_base, self.accent_color, 0.65 * pulse_amt, linear)
                frame_colors["h6076"] = hit_col
                frame_brightness["h6076"] = min(100, int(round(lamp_b + 14 * pulse_amt)))
                active_mask = 0x0070 if even else 0x000F
                rest_mask = 0x007F & ~active_mask
                seg_masks["h6076"] = [(hit_col, active_mask), (lamp_base, rest_mask)]
            if self.targets_device("h617a"):
                frame_colors["h617a"] = interpolate_color(strip_base, self.secondary_color, 0.70 * pulse_amt, linear)
                frame_brightness["h617a"] = min(100, int(round(strip_b + 15 * pulse_amt)))
            if self.targets_device("zengge"):
                # Counter-breath on backdrop for 3D depth
                inv = (1.0 - wave) * env
                frame_colors["zengge"] = interpolate_color(proj_base, self.secondary_color, 0.30 * inv, linear)
                frame_brightness["zengge"] = max(15, min(100, int(round(proj_b + 10 * (inv - 0.5)))))

        else:
            # 'comet' or 'horizon_wave': H6076 breathes vertically with glowing crown/core while H617A glides
            if self.targets_device("h6076"):
                glow_col = interpolate_color(lamp_base, self.accent_color, 0.55 * pulse_amt, linear)
                mid_col = interpolate_color(lamp_base, self.accent_color, 0.25 * pulse_amt, linear)
                frame_colors["h6076"] = glow_col
                frame_brightness["h6076"] = min(100, int(round(lamp_b + 14 * pulse_amt)))
                seg_masks["h6076"] = [(glow_col, 0x0060), (mid_col, 0x001C), (lamp_base, 0x0003)]
            if self.targets_device("h617a"):
                frame_colors["h617a"] = interpolate_color(strip_base, self.secondary_color, 0.65 * pulse_amt, linear)
                frame_brightness["h617a"] = min(100, int(round(strip_b + 15 * pulse_amt)))
            if self.targets_device("zengge"):
                # Gentle inverse swell on wall halo
                z_amt = 0.5 * (1.0 - math.cos(2.0 * math.pi * frac)) * env
                frame_colors["zengge"] = interpolate_color(proj_base, self.secondary_color, 0.35 * z_amt, linear)
                frame_brightness["zengge"] = max(15, min(100, int(round(proj_b + 10 * (z_amt - 0.35)))))

        return EffectFrame(
            whole_device_colors=frame_colors,
            whole_device_brightness=frame_brightness,
            segment_masks=seg_masks,
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect 7: Theatrical Cascade / Release Waterfall (Breakdowns & Outros)
# ---------------------------------------------------------------------------


class ActiveCascadeEffect(ActiveEffect):
    """
    Theatrical Cascade: Descending top-to-bottom waterfall on H6076 and outward
    dissolving curtain on H617A (via spatial.py) that visually exhales chorus
    energy into a breakdown or outro.
    """

    def __init__(
        self,
        config: EffectConfig,
        start_track_time_s: float,
        base_colors: Dict[str, Tuple[int, int, int]],
        base_brightness: Dict[str, int],
        label: str = "",
    ) -> None:
        super().__init__(config, start_track_time_s, base_colors, base_brightness, label)
        self.segment_count = 7
        self.cascade_color = (
            parse_color(config.params.get("color")) or config.color or base_colors.get("h6076", (120, 180, 255))
        )

    def evaluate(
        self,
        current_t: float,
        current_base_colors: Dict[str, Tuple[int, int, int]],
        current_base_brightness: Dict[str, int],
    ) -> EffectFrame:
        elapsed = current_t - self.start_track_time_s
        total_dur = max(0.15, self.duration)

        if elapsed >= total_dur:
            self._is_finished = True
            colors = {
                d: current_base_colors.get(d, self.base_colors.get(d, (0, 0, 0)))
                for d in ("h6076", "h617a", "zengge")
                if self.targets_device(d)
            }
            levels = {d: current_base_brightness.get(d, self.base_brightness.get(d, 30)) for d in colors}
            seg_masks = {"h6076": [(colors["h6076"], 0x007F)]} if "h6076" in colors else {}
            return EffectFrame(
                whole_device_colors=colors,
                whole_device_brightness=levels,
                segment_masks=seg_masks,
                is_complete=True,
            )

        p = max(0.0, min(1.0, elapsed / total_dur))
        e = smoothstep(p)

        frame_colors: Dict[str, Tuple[int, int, int]] = {}
        frame_brightness: Dict[str, int] = {}
        seg_masks: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = {}

        for dev in ("h6076", "h617a", "zengge"):
            if not self.targets_device(dev):
                continue
            dest_c = current_base_colors.get(dev, self.base_colors.get(dev, (0, 0, 0)))
            dest_b = current_base_brightness.get(dev, self.base_brightness.get(dev, 30))
            start_b = max(dest_b, min(95, self.config.intensity))
            frame_colors[dev] = interpolate_color(self.cascade_color, dest_c, e, linear)
            frame_brightness[dev] = max(5, min(100, int(round(start_b + (dest_b - start_b) * e))))

        if self.targets_device("h6076"):
            dest_lamp = current_base_colors.get("h6076", self.base_colors.get("h6076", (20, 30, 70)))
            # Descending frontier from top (seg 6) down to floor (seg 0)
            frontier = (1.0 - e) * self.segment_count
            glow_mask = 0
            trail_mask = 0
            settled_mask = 0
            for idx in range(self.segment_count):
                if idx < frontier - 1.5:
                    settled_mask |= 1 << idx
                elif idx <= frontier + 0.5:
                    glow_mask |= 1 << idx
                else:
                    trail_mask |= 1 << idx
            # Segments ABOVE frontier have already cooled to dest_lamp; frontier glows
            trail_col = interpolate_color(self.cascade_color, dest_lamp, 0.55 + 0.45 * e, linear)
            glow_col = interpolate_color(self.cascade_color, dest_lamp, 0.25 + 0.65 * e, linear)
            masks: List[Tuple[Tuple[int, int, int], int]] = []
            if trail_mask:
                masks.append((dest_lamp, trail_mask))
            if glow_mask:
                masks.append((glow_col, glow_mask))
            if settled_mask:
                masks.append((trail_col, settled_mask))
            seg_masks["h6076"] = masks

        return EffectFrame(
            whole_device_colors=frame_colors,
            whole_device_brightness=frame_brightness,
            segment_masks=seg_masks,
            is_complete=False,
        )


# ---------------------------------------------------------------------------
# Effect Factory
# ---------------------------------------------------------------------------


def create_active_effect(
    config: EffectConfig,
    start_track_time_s: float,
    base_colors: Dict[str, Tuple[int, int, int]],
    base_brightness: Dict[str, int],
    label: str = "",
) -> ActiveEffect:
    """Instantiate appropriate ActiveEffect subclass from EffectConfig."""
    eff_type = config.type.lower().strip()
    if eff_type in (EFFECT_BLOOM, "atmospheric_bloom"):
        return ActiveBloomEffect(config, start_track_time_s, base_colors, base_brightness, label)
    elif (
        eff_type
        in (
            EFFECT_IMPACT,
            "blackout",
            "impact_blackout",
            EFFECT_ACCENT,
            PRESET_ACCENT_FLASH,
            PRESET_CONCERT_DROP,
            PRESET_CLIMAX_IMPACT,
        )
        or config.preset in IMPACT_PRESETS
    ):
        return ActiveImpactEffect(config, start_track_time_s, base_colors, base_brightness, label)
    elif eff_type in (EFFECT_SWEEP, "vertical_sweep", "color_sweep"):
        return ActiveSweepEffect(config, start_track_time_s, base_colors, base_brightness, label)
    elif eff_type in (EFFECT_TWINKLE, "starlight"):
        return ActiveTwinkleEffect(config, start_track_time_s, base_colors, base_brightness, label)
    elif eff_type in (EFFECT_RISER, "tension_riser", "buildup_riser"):
        return ActiveRiserEffect(config, start_track_time_s, base_colors, base_brightness, label)
    elif eff_type in (EFFECT_PULSE, "chase", "kinetic_pulse", "dialogue"):
        return ActivePulseEffect(config, start_track_time_s, base_colors, base_brightness, label)
    elif eff_type in (EFFECT_CASCADE, "release_cascade", "waterfall"):
        return ActiveCascadeEffect(config, start_track_time_s, base_colors, base_brightness, label)
    else:
        logger.warning("Unknown effect type '%s'; defaulting to Atmospheric Bloom.", eff_type)
        return ActiveBloomEffect(config, start_track_time_s, base_colors, base_brightness, label)
