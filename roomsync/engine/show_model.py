"""
roomsync.engine.show_model
~~~~~~~~~~~~~~~~~~~
Core show-definition data models and timeline structures.

Defines the data models describing a lighting show:
- Per-device role definitions (H6076, H617A, ZENGGE)
- Easing function mapping and resolution
- DeviceLightingTarget, AccentConfig, ChoreographyCue, ChoreographySection
- ChoreographyTimeline with anticipatory cue resolution, track matching,
  and deterministic scene reconstruction
- Contrast-aware accent generation (generate_contrast_accent)
- Timeline serialization helpers (load_timeline_json, save_timeline_json,
  find_matching_timeline)
- Authored prototype show (DEFAULT_CONCERT_PROTOTYPE_TIMELINE)
- Human-readable timeline preview formatting (format_timeline_preview)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from roomsync.engine.effects import EffectConfig
from roomsync.engine.transition import (
    smoothstep,
    smootherstep,
    linear,
    cubic_ease_in_out,
    interpolate_color,
)

logger = logging.getLogger(__name__)

__all__ = [
    # Device Roles
    "ROLE_PRIMARY_ATMOSPHERE",
    "ROLE_ACCENT_MOVEMENT",
    "ROLE_BACKGROUND_SCENE",
    # Easing
    "EASING_MAP",
    "resolve_easing",
    # Data Models
    "DeviceLightingTarget",
    "AccentConfig",
    "ChoreographyCue",
    "ChoreographySection",
    "ChoreographyTimeline",
    # Contrast Accent
    "generate_contrast_accent",
    # Serialization & Discovery
    "load_timeline_json",
    "save_timeline_json",
    "find_matching_timeline",
    # Authored Prototypes & Preview
    "DEFAULT_CONCERT_PROTOTYPE_TIMELINE",
    "format_timeline_preview",
]

# ---------------------------------------------------------------------------
# Device Role Definitions
# ---------------------------------------------------------------------------
ROLE_PRIMARY_ATMOSPHERE = "h6076"  # Govee H6076 Floor Lamp: Primary atmospheric room lighting
ROLE_ACCENT_MOVEMENT = "h617a"  # Govee H617A LED Strip: Supporting color movement & accents
ROLE_BACKGROUND_SCENE = "zengge"  # ZENGGE Sunset Projector: Atmospheric backdrop / scene wash


# ---------------------------------------------------------------------------
# Easing Function Map
# ---------------------------------------------------------------------------
EASING_MAP: Dict[str, Callable[[float], float]] = {
    "smoothstep": smoothstep,
    "smootherstep": smootherstep,
    "linear": linear,
    "cubic": cubic_ease_in_out,
    "instant": lambda t: 1.0,
}


def resolve_easing(name: str) -> Callable[[float], float]:
    """Resolve easing name string to callable easing function."""
    key = name.strip().lower()
    if key in EASING_MAP:
        return EASING_MAP[key]
    logger.warning("Unknown easing '%s'; falling back to smoothstep.", name)
    return smoothstep


# ---------------------------------------------------------------------------
# Timeline Data Models
# ---------------------------------------------------------------------------


@dataclass
class DeviceLightingTarget:
    """Target lighting configuration for a specific device or role."""

    color: Tuple[int, int, int]
    brightness: Optional[int] = None
    accent: Optional[Dict[str, Any]] = None
    segment_groups: Optional[List[Tuple[Tuple[int, int, int], int]]] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"color": list(self.color)}
        if self.brightness is not None:
            d["brightness"] = self.brightness
        if self.accent is not None:
            d["accent"] = self.accent
        if self.segment_groups is not None:
            d["segment_groups"] = [{"color": list(rgb), "mask": int(mask)} for rgb, mask in self.segment_groups]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> DeviceLightingTarget:
        raw_color = data.get("color", [0, 0, 0])
        r = max(0, min(255, int(raw_color[0])))
        g = max(0, min(255, int(raw_color[1])))
        b = max(0, min(255, int(raw_color[2])))
        brightness = data.get("brightness")
        if brightness is not None:
            brightness = max(0, min(100, int(brightness)))
        raw_groups = data.get("segment_groups")
        segment_groups: Optional[List[Tuple[Tuple[int, int, int], int]]] = None
        if isinstance(raw_groups, list) and raw_groups:
            parsed_groups: List[Tuple[Tuple[int, int, int], int]] = []
            for item in raw_groups:
                if isinstance(item, dict) and "color" in item and "mask" in item:
                    c = item["color"]
                    if isinstance(c, (list, tuple)) and len(c) >= 3:
                        rgb = (
                            max(0, min(255, int(c[0]))),
                            max(0, min(255, int(c[1]))),
                            max(0, min(255, int(c[2]))),
                        )
                        mask = int(item["mask"])
                        if mask > 0:
                            parsed_groups.append((rgb, mask))
            if parsed_groups:
                segment_groups = parsed_groups
        return cls(
            color=(r, g, b),
            brightness=brightness,
            accent=data.get("accent"),
            segment_groups=segment_groups,
        )


@dataclass
class AccentConfig:
    """
    Configuration parameters for a musical accent overlay effect.

    Attributes
    ----------
    hold_s : float
        Duration to hold peak accent state (100-500 ms). Default 0.15s (150 ms).
    decay_s : float
        Controlled return duration to the underlying lighting scene (100-500 ms). Default 0.20s (200 ms).
    decay_easing : str
        Easing function for the return transition. Default "smoothstep".
    accent_hz : float
        Update rate for decay interpolation frames (8-10 Hz). Default 8.0 Hz.
    mode : str
        Accent generation mode ("contrast", "custom", or "preset"). Default "contrast".
    """

    hold_s: float = 0.15
    decay_s: float = 0.20
    decay_easing: str = "smoothstep"
    accent_hz: float = 8.0
    mode: str = "contrast"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hold_s": round(self.hold_s, 3),
            "decay_s": round(self.decay_s, 3),
            "decay_easing": self.decay_easing,
            "accent_hz": round(self.accent_hz, 1),
            "mode": self.mode,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> AccentConfig:
        return cls(
            hold_s=max(0.01, float(data.get("hold_s", 0.15))),
            decay_s=max(0.01, float(data.get("decay_s", 0.20))),
            decay_easing=str(data.get("decay_easing", "smoothstep")),
            accent_hz=max(1.0, min(12.0, float(data.get("accent_hz", 8.0)))),
            mode=str(data.get("mode", "contrast")),
        )


@dataclass
class ChoreographyCue:
    """A timestamped lighting instruction in the choreography timeline."""

    time_s: float
    label: str = ""
    section: str = ""
    transition_s: float = 0.0  # 0.0 = instant scene cut
    easing: str = "smoothstep"
    devices: Dict[str, DeviceLightingTarget] = field(default_factory=dict)
    cue_type: str = "scene"  # "scene", "accent", "bloom", "impact", "sweep", "twinkle", "effect", or preset names
    accent_config: Optional[AccentConfig] = None
    effect_config: Optional[EffectConfig] = None
    target_hit_time_s: Optional[float] = None

    def __post_init__(self) -> None:
        if self.effect_config is None:
            ct = self.cue_type.lower()
            if ct in ("bloom", "impact", "sweep", "twinkle", "riser", "pulse", "cascade"):
                self.effect_config = EffectConfig(type=ct)
            elif ct in ("accent_flash", "concert_drop", "climax_impact"):
                self.effect_config = EffectConfig(type="impact", preset=ct)

    @property
    def is_accent(self) -> bool:
        """True if this cue represents a temporary musical accent overlay."""
        if self.cue_type.lower() in ("accent", "accent_flash"):
            return True
        if self.accent_config is not None:
            return True
        if "accent" in self.label.lower() and not self.is_effect:
            return True
        return False

    @property
    def is_effect(self) -> bool:
        """True if this cue represents an expressive concert lighting effect overlay."""
        ct = self.cue_type.lower()
        if ct in (
            "effect",
            "bloom",
            "impact",
            "sweep",
            "twinkle",
            "riser",
            "pulse",
            "cascade",
            "accent_flash",
            "concert_drop",
            "climax_impact",
        ):
            return True
        if self.effect_config is not None:
            return True
        return False

    @property
    def is_anticipatory(self) -> bool:
        """True if this cue has an anticipatory blackout preceding its impact hit timestamp."""
        if not self.effect_config:
            return False
        if self.effect_config.params.get("align") == "start":
            return False
        if self.effect_config.params.get("anticipate") is False:
            return False
        if self.effect_config.anticipate_blackout and self.effect_config.blackout_duration > 0.0:
            return True
        return False

    @property
    def is_subtle_movement(self) -> bool:
        """True if this cue represents a low-intensity subtle phrasing/breathing movement within atmosphere."""
        return self.cue_type.lower() in ("subtle_movement", "breathing") or "breathing" in self.label.lower()

    @property
    def is_overlay(self) -> bool:
        """True if this cue represents a temporary overlay (accent or effect) rather than a persistent base scene."""
        return self.is_accent or self.is_effect

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "time_s": round(self.time_s, 3),
            "label": self.label,
            "section": self.section,
            "transition_s": round(self.transition_s, 3),
            "easing": self.easing,
            "devices": {k: v.to_dict() for k, v in self.devices.items()},
        }
        if self.target_hit_time_s is not None:
            d["target_hit_time_s"] = round(self.target_hit_time_s, 3)
        if self.cue_type and self.cue_type.lower() != "scene":
            d["cue_type"] = self.cue_type
        if self.accent_config is not None:
            d["accent_config"] = self.accent_config.to_dict()
        if self.effect_config is not None:
            d["effect_config"] = self.effect_config.to_dict()
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ChoreographyCue:
        time_s = max(0.0, float(data.get("time_s", 0.0)))
        transition_s = max(0.0, float(data.get("transition_s", 0.0)))
        easing = str(data.get("easing", "smoothstep")).lower()
        cue_type = str(data.get("cue_type", "scene")).lower()

        raw_hit = data.get("target_hit_time_s") or data.get("hit_time_s")
        target_hit_time_s = float(raw_hit) if raw_hit is not None else None

        accent_cfg_raw = data.get("accent_config")
        accent_config = AccentConfig.from_dict(accent_cfg_raw) if accent_cfg_raw else None

        effect_cfg_raw = data.get("effect_config") or data.get("effect")
        if effect_cfg_raw and isinstance(effect_cfg_raw, dict):
            effect_config = EffectConfig.from_dict(effect_cfg_raw)
        elif cue_type in (
            "effect",
            "bloom",
            "impact",
            "sweep",
            "twinkle",
            "riser",
            "pulse",
            "cascade",
            "accent_flash",
            "concert_drop",
            "climax_impact",
        ) or data.get("preset"):
            effect_config = EffectConfig.from_dict(data)
        else:
            effect_config = None

        devices_raw = data.get("devices", {})
        devices: Dict[str, DeviceLightingTarget] = {}
        for dev_key, dev_val in devices_raw.items():
            if isinstance(dev_val, dict):
                devices[dev_key.lower()] = DeviceLightingTarget.from_dict(dev_val)
            elif isinstance(dev_val, (list, tuple)) and len(dev_val) == 3:
                devices[dev_key.lower()] = DeviceLightingTarget(
                    color=(int(dev_val[0]), int(dev_val[1]), int(dev_val[2]))
                )

        return cls(
            time_s=time_s,
            label=str(data.get("label", "")),
            section=str(data.get("section", "")),
            transition_s=transition_s,
            easing=easing,
            devices=devices,
            cue_type=cue_type,
            accent_config=accent_config,
            effect_config=effect_config,
            target_hit_time_s=target_hit_time_s,
        )


@dataclass
class ChoreographySection:
    """A high-level musical structure section (e.g. verse, chorus, drop)."""

    name: str
    start_s: float
    end_s: float
    description: str = ""
    palette_name: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "start_s": round(self.start_s, 3),
            "end_s": round(self.end_s, 3),
            "description": self.description,
            "palette_name": self.palette_name,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ChoreographySection:
        return cls(
            name=str(data.get("name", "")),
            start_s=max(0.0, float(data.get("start_s", 0.0))),
            end_s=max(0.0, float(data.get("end_s", 0.0))),
            description=str(data.get("description", "")),
            palette_name=str(data.get("palette_name", "")),
        )


@dataclass
class ChoreographyTimeline:
    """A complete authored choreography timeline for a musical piece."""

    title: str
    artist: str = ""
    duration_s: float = 0.0
    version: str = "1.0"
    sections: List[ChoreographySection] = field(default_factory=list)
    cues: List[ChoreographyCue] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.resolve_anticipatory_cues()
        self.cues.sort(key=lambda c: c.time_s)

    def resolve_anticipatory_cues(self) -> None:
        """
        Resolve anticipatory blackout cues so that the bright impact lands exactly on the
        intended timestamp (e.g. D marker timestamp), with the blackout starting beforehand
        when the timeline allows anticipation.
        """
        # Sort cues by target hit time if set, otherwise time_s
        self.cues.sort(key=lambda c: c.target_hit_time_s if c.target_hit_time_s is not None else c.time_s)

        for i, cue in enumerate(self.cues):
            if cue.is_anticipatory and cue.effect_config:
                if cue.target_hit_time_s is None:
                    cue.target_hit_time_s = cue.time_s

                target_hit = cue.target_hit_time_s
                desired_blackout = cue.effect_config.blackout_duration

                # Check previous cue to see how much anticipation headroom is available.
                # Exclude overlays and subtle breathing cues; also synchronize any
                # co-occurring drop scene that landed within 200ms of target_hit due to
                # dual-alignment rounding instead of letting it clip the blackout.
                prev_cue_time = 0.0
                for j in range(i - 1, -1, -1):
                    p_cue = self.cues[j]
                    if p_cue is cue or p_cue.is_overlay or p_cue.is_subtle_movement:
                        continue
                    dt_prior = target_hit - p_cue.time_s
                    if (
                        0.0 < dt_prior <= 0.20
                        and p_cue.cue_type in ("scene_drop", "scene_climax")
                        and p_cue.time_s > 0.0
                    ):
                        p_cue.time_s = round(target_hit, 3)
                        continue
                    if p_cue.time_s < (target_hit - 0.05):
                        prev_cue_time = p_cue.time_s
                        break

                available_gap = max(0.0, target_hit - prev_cue_time)
                max_blackout = max(0.0, available_gap - 0.05) if available_gap > 0.10 else available_gap
                actual_blackout = min(desired_blackout, max_blackout)

                cue.time_s = max(0.0, round(target_hit - actual_blackout, 3))
                if abs(actual_blackout - desired_blackout) > 0.01:
                    cue.effect_config.params["blackout_duration"] = actual_blackout

        self.cues.sort(key=lambda c: c.time_s)

    def get_section_at(self, time_s: float) -> Optional[ChoreographySection]:
        """Find the musical section active at time_s."""
        for s in self.sections:
            if s.start_s <= time_s < s.end_s:
                return s
        return None

    def get_active_cue_at(self, time_s: float) -> Optional[ChoreographyCue]:
        """Find the most recent cue that has fired at or before time_s."""
        active: Optional[ChoreographyCue] = None
        for cue in self.cues:
            if cue.time_s <= time_s:
                active = cue
            else:
                break
        return active

    def reconstruct_scene_at(
        self,
        time_s: float,
        device_keys: Optional[List[str]] = None,
    ) -> Tuple[Dict[str, Tuple[int, int, int]], Dict[str, int]]:
        """
        Reconstruct the exact target lighting scene across all specified fixtures
        at timestamp time_s without replaying intermediate cues.

        For each device:
          - Scans backwards from time_s to find the most recent cue targeting this device.
          - If mid-transition, interpolates between the prior cue's color and the active target.
          - If past the transition, returns the full target color and brightness.
          - If no cue targeted this device before time_s, returns (0, 0, 0) and default brightness.

        Returns
        -------
        Tuple of (colors_dict, brightness_dict) mapping device keys to RGB and brightness.
        """
        if device_keys is None:
            device_keys = [ROLE_PRIMARY_ATMOSPHERE, ROLE_ACCENT_MOVEMENT, ROLE_BACKGROUND_SCENE]

        colors: Dict[str, Tuple[int, int, int]] = {}
        brightnesses: Dict[str, int] = {}

        # Cues occurring at or before time_s
        cues_before = [c for c in self.cues if c.time_s <= time_s]

        for dev in device_keys:
            # Find the most recent cue targeting this device (explicitly or via 'all')
            active_cue_idx = -1
            target_obj: Optional[DeviceLightingTarget] = None
            for idx in range(len(cues_before) - 1, -1, -1):
                c = cues_before[idx]
                if c.is_overlay:
                    continue  # Temporary accent and effect overlays do not establish persistent base scene targets
                if dev in c.devices:
                    target_obj = c.devices[dev]
                    active_cue_idx = idx
                    break
                elif "all" in c.devices:
                    target_obj = c.devices["all"]
                    active_cue_idx = idx
                    break

            if target_obj is None or active_cue_idx == -1:
                # No cue has set this device yet
                colors[dev] = (0, 0, 0)
                continue

            active_cue = cues_before[active_cue_idx]
            target_color = target_obj.color
            target_brightness = target_obj.brightness

            # Check if this cue is currently mid-transition
            cue_start = active_cue.time_s
            trans_dur = active_cue.transition_s

            if (
                trans_dur > 0.0
                and active_cue.easing.lower() != "instant"
                and cue_start <= time_s < (cue_start + trans_dur)
            ):
                # Mid-transition: find start color & brightness from the prior cue targeting this device
                prior_color = (0, 0, 0)
                prior_brightness: Optional[int] = None
                for p_idx in range(active_cue_idx - 1, -1, -1):
                    pc = cues_before[p_idx]
                    if pc.is_overlay:
                        continue
                    if dev in pc.devices:
                        prior_color = pc.devices[dev].color
                        prior_brightness = pc.devices[dev].brightness
                        break
                    elif "all" in pc.devices:
                        prior_color = pc.devices["all"].color
                        prior_brightness = pc.devices["all"].brightness
                        break

                progress = max(0.0, min(1.0, (time_s - cue_start) / trans_dur))
                easing_fn = resolve_easing(active_cue.easing)
                colors[dev] = interpolate_color(prior_color, target_color, progress, easing_fn)
                if target_brightness is not None:
                    if prior_brightness is not None:
                        eased_p = max(0.0, min(1.0, float(easing_fn(progress))))
                        brightnesses[dev] = max(
                            0, min(100, int(round(prior_brightness + (target_brightness - prior_brightness) * eased_p)))
                        )
                    else:
                        brightnesses[dev] = target_brightness
            else:
                colors[dev] = target_color
                if target_brightness is not None:
                    brightnesses[dev] = target_brightness

        return colors, brightnesses

    def reconstruct_segment_groups_at(
        self,
        time_s: float,
        device_keys: Optional[List[str]] = None,
    ) -> Dict[str, List[Tuple[Tuple[int, int, int], int]]]:
        """Return any active sculpted base segment groups per device at time_s."""
        if device_keys is None:
            device_keys = [ROLE_PRIMARY_ATMOSPHERE, ROLE_ACCENT_MOVEMENT, ROLE_BACKGROUND_SCENE]
        groups: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = {}
        cues_before = [c for c in self.cues if c.time_s <= time_s]
        for dev in device_keys:
            for idx in range(len(cues_before) - 1, -1, -1):
                c = cues_before[idx]
                if c.is_overlay:
                    continue
                tgt = c.devices.get(dev) or c.devices.get("all")
                if tgt is not None:
                    if tgt.segment_groups:
                        groups[dev] = list(tgt.segment_groups)
                    break
        return groups

    def matches_track(
        self,
        track_id: Optional[str] = None,
        title: Optional[str] = None,
        artist: Optional[str] = None,
        identifier: Optional[str] = None,
    ) -> bool:
        """
        Check whether this timeline matches a given track based on stable metadata.
        Checks:
          1. Direct Apple Music / Cider track ID matching against metadata["track_id"]
          2. Cider identifier string matching against metadata["cider_identifier"]
          3. Exact or case-insensitive title and artist matching
        """
        meta = self.metadata or {}

        # 1. Match on track ID
        meta_id = str(meta.get("track_id", "")).strip()
        if meta_id and track_id and meta_id == str(track_id).strip():
            return True

        # 2. Match on Cider identifier
        meta_ident = str(meta.get("cider_identifier", "")).strip()
        if meta_ident and identifier and meta_ident.lower() == str(identifier).strip().lower():
            return True

        # 3. Match on title + artist
        tl_title = self.title.strip().lower()
        tl_artist = self.artist.strip().lower()
        q_title = (title or "").strip().lower()
        q_artist = (artist or "").strip().lower()

        if q_title and tl_title:
            if tl_title == q_title:
                if not q_artist or not tl_artist or tl_artist == q_artist:
                    return True
                if tl_artist in q_artist or q_artist in tl_artist:
                    return True

        # 4. Check if identifier contains title
        if identifier and tl_title and tl_title in identifier.lower():
            if not tl_artist or tl_artist in identifier.lower():
                return True

        return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "title": self.title,
            "artist": self.artist,
            "duration_s": round(self.duration_s, 3),
            "metadata": self.metadata,
            "sections": [s.to_dict() for s in self.sections],
            "cues": [c.to_dict() for c in self.cues],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ChoreographyTimeline:
        title = str(data.get("title", "Untitled Choreography"))
        artist = str(data.get("artist", ""))
        duration_s = max(0.0, float(data.get("duration_s", 0.0)))
        version = str(data.get("version", "1.0"))
        metadata = dict(data.get("metadata", {}))

        sections = [ChoreographySection.from_dict(s) for s in data.get("sections", [])]
        cues = [ChoreographyCue.from_dict(c) for c in data.get("cues", [])]

        if not duration_s and cues:
            duration_s = max(c.time_s + c.transition_s for c in cues)

        return cls(
            title=title,
            artist=artist,
            duration_s=duration_s,
            version=version,
            sections=sections,
            cues=cues,
            metadata=metadata,
        )


# ---------------------------------------------------------------------------
# Contrast-Aware Accent Generation
# ---------------------------------------------------------------------------


def generate_contrast_accent(
    base_colors: Dict[str, Tuple[int, int, int]],
    base_brightness: Dict[str, int],
    override_devices: Optional[Dict[str, DeviceLightingTarget]] = None,
) -> Tuple[Dict[str, Tuple[int, int, int]], Dict[str, int]]:
    """
    Generate contrast-aware, complementary accent hit colors and brightness
    across all three fixtures (H6076 floor lamp, H617A LED strip, ZENGGE projector)
    based on the current underlying lighting scene.

    Artistic Concert Principles:
      1. Moderate / Low Baseline (baseline brightness <= 65%):
         - High luminance headroom exists.
         - H617A (Strip): Crisp Diamond Ice-White (255, 255, 255) @ 100% brightness.
         - H6076 (Floor Lamp): Primary atmosphere surge to 95-100% brightness,
           amplifying or electrifying the current hue (e.g. electric cyan/violet).
         - ZENGGE (Projector): Backdrop pulse to 85% in complementary warm amber/magenta.
      2. High Baseline (The Drop / Peak Energy, baseline brightness > 65%):
         - Brightness headroom is low; white-on-white is imperceptible.
         - H617A (Strip): Chromatic contrast pop!
           If baseline is cool/white, flash vivid electric gold/amber (255, 175, 0) @ 100%.
           If baseline is warm (orange/red), flash brilliant arctic cyan (0, 245, 255) @ 100%.
         - H6076 (Floor Lamp): Stark contrast pop!
           If lamp was cyan, flash diamond pure white (255, 255, 255) @ 100%.
           If lamp was warm, flash electric violet/magenta (255, 20, 160) @ 100%.
         - ZENGGE (Projector): Saturated backdrop punch (255, 20, 160) @ 100%.

    Returns
    -------
    Tuple of (accent_colors_dict, accent_brightness_dict) for all three fixtures.
    """
    strip_base = base_colors.get(ROLE_ACCENT_MOVEMENT, (0, 0, 0))
    lamp_base = base_colors.get(ROLE_PRIMARY_ATMOSPHERE, (0, 0, 0))

    b_strip = base_brightness.get(ROLE_ACCENT_MOVEMENT, 35)
    b_lamp = base_brightness.get(ROLE_PRIMARY_ATMOSPHERE, 45)

    # Perceived luminance of strip and lamp baseline
    l_strip = 0.299 * strip_base[0] + 0.587 * strip_base[1] + 0.114 * strip_base[2]
    l_lamp = 0.299 * lamp_base[0] + 0.587 * lamp_base[1] + 0.114 * lamp_base[2]

    # Check if this is a high-energy baseline (e.g. The Drop)
    is_high_baseline = (b_strip >= 70 or b_lamp >= 70) and (l_strip > 140 or l_lamp > 140 or b_strip >= 85)

    accent_colors: Dict[str, Tuple[int, int, int]] = {}
    accent_brightness: Dict[str, int] = {}

    if is_high_baseline:
        # High-energy baseline: Use CHROMATIC CONTRAST
        # Check if strip baseline is predominantly cool/white vs warm
        is_cool_or_white = (strip_base[2] >= strip_base[0] - 20) or (l_strip > 180)
        if is_cool_or_white:
            # Strip baseline is ice-white or cyan -> flash Vivid Electric Gold/Amber
            strip_accent = (255, 175, 0)
        else:
            # Strip baseline is warm -> flash Brilliant Arctic Cyan
            strip_accent = (0, 245, 255)

        # Lamp: flash pure crisp white or electric contrasting hue
        lamp_is_cool = lamp_base[2] > lamp_base[0]
        if lamp_is_cool:
            lamp_accent = (255, 255, 255)  # Diamond white flash against cyan/blue wash
        else:
            lamp_accent = (0, 230, 255)  # Brilliant cyan flash against warm wash

        # Projector: saturated punch
        proj_accent = (255, 20, 160) if is_cool_or_white else (255, 180, 20)

        accent_colors[ROLE_ACCENT_MOVEMENT] = strip_accent
        accent_brightness[ROLE_ACCENT_MOVEMENT] = 100

        accent_colors[ROLE_PRIMARY_ATMOSPHERE] = lamp_accent
        accent_brightness[ROLE_PRIMARY_ATMOSPHERE] = 100

        accent_colors[ROLE_BACKGROUND_SCENE] = proj_accent
        accent_brightness[ROLE_BACKGROUND_SCENE] = 100

    else:
        # Moderate / low baseline: Use LUMINANCE FLASH & ATMOSPHERE SURGE
        # Strip: Pure Diamond Ice-White attack
        accent_colors[ROLE_ACCENT_MOVEMENT] = (255, 255, 255)
        accent_brightness[ROLE_ACCENT_MOVEMENT] = 100

        # Lamp: Atmosphere brightness surge (+45-60%), saturated tint
        # If lamp base is dark blue/purple, tint into electric violet/cyan
        if lamp_base[2] > lamp_base[0]:
            lamp_accent = (min(255, lamp_base[0] + 60), min(255, lamp_base[1] + 120), 255)
        else:
            lamp_accent = (255, min(255, lamp_base[1] + 80), min(255, lamp_base[2] + 40))
        accent_colors[ROLE_PRIMARY_ATMOSPHERE] = lamp_accent
        accent_brightness[ROLE_PRIMARY_ATMOSPHERE] = 95

        # Projector: Warm amber / vivid backdrop pulse
        accent_colors[ROLE_BACKGROUND_SCENE] = (255, 150, 30) if lamp_base[2] > lamp_base[0] else (200, 40, 255)
        accent_brightness[ROLE_BACKGROUND_SCENE] = 85

    # If explicit device targets are provided on the cue, respect them and supplement missing roles
    if override_devices:
        for dev, target in override_devices.items():
            if dev in (ROLE_PRIMARY_ATMOSPHERE, ROLE_ACCENT_MOVEMENT, ROLE_BACKGROUND_SCENE):
                base_c = base_colors.get(dev, (0, 0, 0))
                color_dist = sum(abs(c1 - c2) for c1, c2 in zip(target.color, base_c))
                # Only use authored color if it has perceptible contrast against baseline
                if color_dist >= 40 or not is_high_baseline:
                    accent_colors[dev] = target.color
                if target.brightness is not None:
                    # If target brightness is lower than baseline, keep high contrast
                    if target.brightness >= base_brightness.get(dev, 0):
                        accent_brightness[dev] = target.brightness

    return accent_colors, accent_brightness


def load_timeline_json(filepath_or_str: Union[str, os.PathLike]) -> ChoreographyTimeline:
    """Load and parse a ChoreographyTimeline from a JSON file path or raw JSON string."""
    if isinstance(filepath_or_str, os.PathLike) or os.path.isfile(filepath_or_str):
        with open(filepath_or_str, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = json.loads(filepath_or_str)
    return ChoreographyTimeline.from_dict(data)


def save_timeline_json(timeline: ChoreographyTimeline, filepath: str) -> None:
    """Save a ChoreographyTimeline to a formatted JSON file."""
    directory = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(directory, exist_ok=True)
    # Close the sibling file before replacement for Windows. A failed write
    # or replace must leave the user's original show intact.
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False) as f:
            pending = f.name
            json.dump(timeline.to_dict(), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(pending, filepath)
        pending = None
    finally:
        if pending is not None:
            os.unlink(pending)


def find_matching_timeline(
    track_id: Optional[str] = None,
    title: Optional[str] = None,
    artist: Optional[str] = None,
    identifier: Optional[str] = None,
    search_dirs: Optional[List[str]] = None,
    prefer_auto: bool = False,
) -> Optional[Tuple[ChoreographyTimeline, str]]:
    """
    Search directories for an authored choreography timeline JSON file matching
    the specified track metadata.

    Searches in:
      1. Explicitly provided search_dirs (if provided)
      2. If prefer_auto=False (default): 'timelines/' (manual shows have priority),
         then 'timelines_auto/' (auto-generated shows), then bundled samples.
      3. If prefer_auto=True: 'timelines_auto/' first, then 'timelines/', then bundled samples.

    Returns
    -------
    Tuple of (ChoreographyTimeline, filepath) if a match is found, else None.
    """
    if search_dirs is None:
        if prefer_auto:
            search_dirs = [
                "timelines_auto",
                "timelines",
                os.path.join(os.path.dirname(os.path.dirname(__file__)), "samples"),
            ]
        else:
            search_dirs = [
                "timelines",
                "timelines_auto",
                os.path.join(os.path.dirname(os.path.dirname(__file__)), "samples"),
            ]

    for s_dir in search_dirs:
        if not os.path.isdir(s_dir):
            continue
        for fname in os.listdir(s_dir):
            if fname.lower().endswith(".json"):
                fpath = os.path.join(s_dir, fname)
                try:
                    tl = load_timeline_json(fpath)
                    if tl.matches_track(
                        track_id=track_id,
                        title=title,
                        artist=artist,
                        identifier=identifier,
                    ):
                        return tl, fpath
                except Exception as exc:
                    logger.debug("Could not parse timeline %s: %s", fpath, exc)

    return None


# ---------------------------------------------------------------------------
# Authored Sample Timeline (Phase 5 Concert Prototype)
# ---------------------------------------------------------------------------

DEFAULT_CONCERT_PROTOTYPE_TIMELINE = ChoreographyTimeline(
    title="RoomSync Concert Prototype - Nocturne & Impact",
    artist="RoomSync Ensemble",
    duration_s=45.0,
    version="1.0",
    metadata={
        "genre": "Atmospheric Electronic / Cinematic",
        "bpm": 110,
        "key": "D Minor",
        "notes": "Authored prototype demonstrating 5 complementary musical sections with per-device roles.",
    },
    sections=[
        ChoreographySection(
            name="1. Atmospheric Opening",
            start_s=0.0,
            end_s=10.0,
            description="Deep midnight blue room wash, soft amber sunset backdrop, subtle cyan breath.",
            palette_name="Midnight Amber",
        ),
        ChoreographySection(
            name="2. Restrained Musical Section",
            start_s=10.0,
            end_s=20.0,
            description="Verse entry: Royal purple floor wash, golden copper halo, cyan counter-movement.",
            palette_name="Twilight Copper",
        ),
        ChoreographySection(
            name="3. Gradual Tension Buildup",
            start_s=20.0,
            end_s=32.0,
            description="Pre-chorus: Accelerating color shifts to fiery magenta and crimson, mounting brightness, pre-drop dip.",
            palette_name="Fiery Violet",
        ),
        ChoreographySection(
            name="4. Coordinated Dramatic Moment",
            start_s=32.0,
            end_s=38.0,
            description="THE DROP: Instant coordinated impact. Brilliant cyan lamp, neon magenta projector, ice white strip flash.",
            palette_name="Neon Impact",
        ),
        ChoreographySection(
            name="5. Contrasting Calmer Section",
            start_s=38.0,
            end_s=45.0,
            description="Post-chorus cooldown: Oceanic teal lamp, warm candle amber strip, soft lavender projector fade.",
            palette_name="Oceanic Twilight",
        ),
    ],
    cues=[
        # --- Section 1: Atmospheric Opening (0.0 - 10.0s) ---
        ChoreographyCue(
            time_s=0.0,
            label="Ambient Twilight Fade-in",
            section="1. Atmospheric Opening",
            transition_s=2.5,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(15, 25, 75), brightness=35),
                "h617a": DeviceLightingTarget(color=(0, 35, 45), brightness=25),
                "zengge": DeviceLightingTarget(color=(130, 50, 10), brightness=40),
            },
        ),
        ChoreographyCue(
            time_s=5.0,
            label="Ambient Swell & Cyan Shimmer",
            section="1. Atmospheric Opening",
            transition_s=3.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(25, 20, 85), brightness=40),
                "h617a": DeviceLightingTarget(color=(0, 70, 90), brightness=35),
                "zengge": DeviceLightingTarget(color=(150, 60, 15), brightness=45),
            },
        ),
        # --- Section 2: Restrained Musical Section (10.0 - 20.0s) ---
        ChoreographyCue(
            time_s=10.0,
            label="Verse Entry - Royal Purple & Gold Halo",
            section="2. Restrained Musical Section",
            transition_s=2.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(60, 15, 90), brightness=45),
                "h617a": DeviceLightingTarget(color=(15, 20, 70), brightness=30),
                "zengge": DeviceLightingTarget(color=(160, 70, 15), brightness=45),
            },
        ),
        ChoreographyCue(
            time_s=15.0,
            label="Verse Counter-Melody Cyan Sweep",
            section="2. Restrained Musical Section",
            transition_s=1.5,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(50, 10, 80), brightness=45),
                "h617a": DeviceLightingTarget(color=(0, 130, 160), brightness=50),
                "zengge": DeviceLightingTarget(color=(140, 50, 20), brightness=45),
            },
        ),
        # --- Section 3: Gradual Tension Buildup (20.0 - 32.0s) ---
        ChoreographyCue(
            time_s=20.0,
            label="Buildup Phase 1 - Energy Rise",
            section="3. Gradual Tension Buildup",
            transition_s=3.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(110, 15, 100), brightness=65),
                "h617a": DeviceLightingTarget(color=(80, 0, 150), brightness=60),
                "zengge": DeviceLightingTarget(color=(190, 25, 20), brightness=60),
            },
        ),
        ChoreographyCue(
            time_s=25.0,
            label="Buildup Phase 2 - Fiery Magenta & Coral Pulse",
            section="3. Gradual Tension Buildup",
            transition_s=2.5,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(160, 20, 90), brightness=80),
                "h617a": DeviceLightingTarget(color=(200, 40, 40), brightness=80),
                "zengge": DeviceLightingTarget(color=(220, 40, 10), brightness=75),
            },
        ),
        ChoreographyCue(
            time_s=30.0,
            label="Pre-Drop Tension Hold / Anticipation Dip",
            section="3. Gradual Tension Buildup",
            transition_s=1.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(10, 10, 40), brightness=20),
                "h617a": DeviceLightingTarget(color=(5, 5, 20), brightness=15),
                "zengge": DeviceLightingTarget(color=(40, 5, 5), brightness=20),
            },
        ),
        # --- Section 4: Coordinated Dramatic Moment (32.0 - 38.0s) ---
        ChoreographyCue(
            time_s=32.0,
            label="THE DROP - Coordinated Flash Impact",
            section="4. Coordinated Dramatic Moment",
            transition_s=0.0,  # INSTANT CUT
            easing="instant",
            devices={
                "h6076": DeviceLightingTarget(color=(0, 230, 255), brightness=100),
                "h617a": DeviceLightingTarget(color=(235, 245, 255), brightness=100),
                "zengge": DeviceLightingTarget(color=(255, 10, 130), brightness=95),
            },
        ),
        ChoreographyCue(
            time_s=34.5,
            label="Drop Swell - Deep Blue & Vivid Gold Sweep",
            section="4. Coordinated Dramatic Moment",
            transition_s=1.5,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(10, 60, 255), brightness=90),
                "h617a": DeviceLightingTarget(color=(255, 180, 20), brightness=90),
                "zengge": DeviceLightingTarget(color=(180, 10, 200), brightness=90),
            },
        ),
        # --- Section 5: Contrasting Calmer Section (38.0 - 45.0s) ---
        ChoreographyCue(
            time_s=38.0,
            label="Cooldown - Oceanic Teal & Candle Amber",
            section="5. Contrasting Calmer Section",
            transition_s=3.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(15, 85, 95), brightness=35),
                "h617a": DeviceLightingTarget(color=(110, 50, 10), brightness=25),
                "zengge": DeviceLightingTarget(color=(70, 35, 80), brightness=35),
            },
        ),
        ChoreographyCue(
            time_s=42.0,
            label="Twilight Resolve / Final Outro Fade",
            section="5. Contrasting Calmer Section",
            transition_s=3.0,
            easing="smoothstep",
            devices={
                "h6076": DeviceLightingTarget(color=(5, 10, 30), brightness=15),
                "h617a": DeviceLightingTarget(color=(20, 10, 5), brightness=10),
                "zengge": DeviceLightingTarget(color=(30, 12, 5), brightness=15),
            },
        ),
    ],
)


# ---------------------------------------------------------------------------
# Visual Timeline Preview Formatter
# ---------------------------------------------------------------------------


def format_timeline_preview(timeline: ChoreographyTimeline) -> str:
    """Format a human-readable ASCII table preview of the choreography timeline."""
    lines: List[str] = []
    lines.append("=" * 80)
    lines.append("ROOMSYNC CONCERT CHOREOGRAPHY TIMELINE PREVIEW")
    lines.append(f"Title   : {timeline.title}")
    if timeline.artist:
        lines.append(f"Artist  : {timeline.artist}")
    lines.append(
        f"Duration: {timeline.duration_s:.1f}s | Cues: {len(timeline.cues)} | Sections: {len(timeline.sections)}"
    )
    if timeline.metadata:
        meta_items = [f"{k}: {v}" for k, v in timeline.metadata.items()]
        lines.append(f"Metadata: {', '.join(meta_items)}")
    lines.append("-" * 80)
    lines.append("PER-DEVICE COMPLEMENTARY ROLES:")
    lines.append(
        f"  * [{ROLE_PRIMARY_ATMOSPHERE.upper()}] Primary Atmosphere : Govee H6076 Floor Lamp (Room wash & foundation)"
    )
    lines.append(
        f"  * [{ROLE_ACCENT_MOVEMENT.upper()}] Supporting Movement : Govee H617A LED Strip (Counter-color & rhythmic accents)"
    )
    lines.append(
        f"  * [{ROLE_BACKGROUND_SCENE.upper()}] Backdrop Wash       : ZENGGE Sunset Projector (Wall halo & scene changes)"
    )
    lines.append("-" * 80)

    # Sections Overview
    lines.append("MUSICAL SECTIONS:")
    for s in timeline.sections:
        lines.append(f"  [{s.start_s:5.1f}s - {s.end_s:5.1f}s] {s.name:<32} (Palette: {s.palette_name or 'N/A'})")
        if s.description:
            lines.append(f"      Description: {s.description}")
    lines.append("-" * 80)

    # Detailed Cues Table
    lines.append("CHOREOGRAPHED LIGHTING CUES:")
    header = f"{'Time':<8} {'Transition':<12} {'Easing':<12} {'H6076 (Lamp)':<18} {'H617A (Strip)':<18} {'ZENGGE (Halo)':<18}"
    lines.append(header)
    lines.append("-" * 88)

    for c in timeline.cues:
        t_str = f"{c.time_s:5.1f}s"
        if c.is_effect:
            eff_type = c.effect_config.type.upper() if c.effect_config else c.cue_type.upper()
            fade_str = f"FX:{eff_type[:8]}"
        else:
            fade_str = f"{c.transition_s:3.1f}s fade" if c.transition_s > 0 else "INSTANT"
        easing_str = c.easing

        def _fmt_dev(k: str) -> str:
            tgt = c.devices.get(k) or c.devices.get("all")
            if not tgt:
                return "      -       "
            rgb = f"({tgt.color[0]:3d},{tgt.color[1]:3d},{tgt.color[2]:3d})"
            if tgt.brightness is not None:
                return f"{rgb}@{tgt.brightness}%"
            return rgb

        h6076_str = _fmt_dev("h6076")
        h617a_str = _fmt_dev("h617a")
        zengge_str = _fmt_dev("zengge")

        row = f"{t_str:<8} {fade_str:<12} {easing_str:<12} {h6076_str:<18} {h617a_str:<18} {zengge_str:<18}"
        lines.append(row)
        if c.label:
            if c.is_effect:
                eff_name = c.effect_config.type.upper() if c.effect_config else c.cue_type.upper()
                eff_dur = f" ({c.effect_config.duration:.1f}s)" if c.effect_config else ""
                hit_note = (
                    f" [Hit @ {c.target_hit_time_s:.2f}s]"
                    if (c.target_hit_time_s is not None and abs(c.target_hit_time_s - c.time_s) > 0.01)
                    else ""
                )
                lines.append(f'  --> Effect [{eff_name}{eff_dur}{hit_note}]: "{c.label}" [{c.section}]')
            else:
                lines.append(f'  --> Cue: "{c.label}" [{c.section}]')

    lines.append("=" * 88)
    return "\n".join(lines)


def sanitize_filename(name: str) -> str:
    """Create a safe filename string from a track title or artist."""
    cleaned = "".join(c if (c.isalnum() or c in ("-", "_", " ")) else "" for c in name)
    cleaned = cleaned.strip().replace(" ", "_")
    return cleaned or "unnamed_track"
