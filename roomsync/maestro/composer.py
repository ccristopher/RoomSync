"""
roomsync.maestro.composer
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Maestro Concert Composer: Translates a SongMusicalMap + SongStructurePlan +
OKLCH ColorStory into a deeply musical, 5-layer Choreographed Light Show.

5 Coordinated Musical Layers:
  1. Architectural Base Scenes
     - Tempo-locked transitions, sculpted 3-zone segment gradients (H6076 7-seg
       vertical + H617A 15-seg horizontal), true negative-space fixture
       allocation, progressive multi-step buildups, hypermetric 4/8-bar Chorus
       Phrase Lift & Role Inversion, and a Staggered Curtain Call Outro.
  2. Stop-Time Pockets & Earned 3-Tier Impact Hierarchy
     - Precision stop-time pocket dipping & explosive return, single earned
       Tier-1 Song Climax blackout apotheosis, Tier-2 alternating blackout /
       `ember_pinch` chorus drops, and Tier-3 luminous bloom arrivals.
  3. Spatial Kinetic Choreography
     - Converging buildup `riser` (H6076 vertical climb + H617A Tension Pinch),
       beat-locked `pulse` (`dialogue`, `comet`, `blinder`, `horizon_wave`),
       top-down breakdown/outro `cascade` waterfalls, palette-harmonized
       `twinkle` starlight (with opt-in H617A strip shimmer), and lyrical
       OKLCH `bloom` swells.
  4. Timbre-Aware & Stereo-Mapped Musical Hits
     - Kick/sub grounding surges on H6076 + ZENGGE, snare/crash stereo
       `split_left` / `split_right` / `center` wall punches on H617A, harmonic
       stabs flashing H6076's top `crown`, and tempo-scaled envelopes.
  5. Non-Clobbering Phrase-Locked Living Breathing
     - Chronologically tracks the TRUE running base state (never reverting
       Role Inversions, buildup steps, or outro fades!), breathing on 2/4-bar
       hypermetric boundaries with true ZENGGE counter-breathing and zero
       overlay collisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from roomsync.maestro.analyzer import BarFrame, SongMusicalMap, StopTimePocket
from roomsync.maestro.color_engine import (
    ChapterPalette,
    ColorStory,
    RGB,
    shift_oklch,
)
from roomsync.maestro.structure import (
    MusicalSection,
    ROLE_BREAKDOWN,
    ROLE_BRIDGE,
    ROLE_BUILDUP,
    ROLE_CHORUS,
    ROLE_CLIMAX,
    ROLE_INTRO,
    ROLE_OUTRO,
    ROLE_POST_CHORUS,
    ROLE_SOLO,
    ROLE_VERSE,
    SongStructurePlan,
)
from roomsync.engine.effects import (
    EFFECT_BLOOM,
    EFFECT_CASCADE,
    EFFECT_IMPACT,
    EFFECT_PULSE,
    EFFECT_RISER,
    EFFECT_TWINKLE,
    EffectConfig,
)
from roomsync.engine.show_model import (
    ChoreographyCue,
    ChoreographySection,
    ChoreographyTimeline,
    DeviceLightingTarget,
)

ALL_DEVICES: Tuple[str, str, str] = ("h6076", "h617a", "zengge")


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _clamp_bri(val: float) -> int:
    return int(round(_clamp(val, 6.0, 100.0)))


@dataclass
class MaestroComposerConfig:
    """Configuration knobs for MaestroComposer."""

    density: str = "concert"  # "sparse", "concert", "dense"
    enable_segment_sculpting: bool = True
    enable_kinetic_pulse: bool = True
    enable_stop_time_pockets: bool = True
    enable_breathing: bool = True
    enable_curtain_call: bool = True


@dataclass
class _OverlaySpan:
    start_s: float
    end_s: float
    devices: Tuple[str, ...]
    priority: int  # 10=climax/pocket impact, 8=drop impact, 6=riser/cascade, 5=pulse/bloom/twinkle, 3=hit
    kind: str


class _EffectLedger:
    """Tracks reserved per-device overlay spans so effects never awkwardly collide."""

    def __init__(self) -> None:
        self.spans: List[_OverlaySpan] = []

    def is_free(
        self,
        start_s: float,
        end_s: float,
        devices: Sequence[str],
        pad_s: float = 0.20,
    ) -> bool:
        a = start_s - pad_s
        b = end_s + pad_s
        dev_set = set(devices)
        for sp in self.spans:
            if sp.end_s > a and sp.start_s < b:
                if dev_set.intersection(sp.devices):
                    return False
        return True

    def next_busy_start(self, after_s: float, devices: Sequence[str]) -> Optional[float]:
        dev_set = set(devices)
        earliest: Optional[float] = None
        for sp in self.spans:
            if sp.start_s >= after_s and dev_set.intersection(sp.devices):
                if earliest is None or sp.start_s < earliest:
                    earliest = sp.start_s
        return earliest

    def reserve(
        self,
        start_s: float,
        end_s: float,
        devices: Sequence[str],
        priority: int,
        kind: str,
    ) -> None:
        self.spans.append(
            _OverlaySpan(
                start_s=float(start_s),
                end_s=float(end_s),
                devices=tuple(devices),
                priority=priority,
                kind=kind,
            )
        )


class MaestroComposer:
    """
    Composes a complete, 5-layer concert ChoreographyTimeline from a
    SongMusicalMap, SongStructurePlan, and ColorStory.
    """

    def __init__(self, config: Optional[MaestroComposerConfig] = None) -> None:
        self.config = config or MaestroComposerConfig()

    def compose(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        story: ColorStory,
        song_id: str = "",
        song_name: str = "",
        artist: str = "",
    ) -> ChoreographyTimeline:
        beat = max(0.28, min(1.10, score.grid.beat_period_s))
        bar = max(1.10, min(4.20, score.grid.bar_period_s))
        dur = max(1.0, score.duration_s)

        base_cues: List[ChoreographyCue] = []
        overlay_cues: List[ChoreographyCue] = []
        ledger = _EffectLedger()

        # Precompute evolved ChapterPalette for each section
        section_palettes: Dict[int, ChapterPalette] = {}
        for sec in plan.sections:
            section_palettes[sec.index] = story.evolve_for_occurrence(
                sec.color_chapter,
                sec.theme_occurrence,
                sec.role,
            )

        # Pre-plan drop arrival styles so Layer 1 (base scenes) and Layer 2/3
        # (impacts & risers) lock together down to the millisecond!
        arrival_plan = self._plan_arrivals(score, plan, beat, bar)

        # -------------------------------------------------------------------
        # LAYER 1: Architectural Base Scenes, Negative Space, Phrase Lifts,
        #          Buildup Ramps, and Staggered Curtain Call Outro
        # -------------------------------------------------------------------
        self._compose_base_scenes(
            score=score,
            plan=plan,
            section_palettes=section_palettes,
            arrival_plan=arrival_plan,
            beat=beat,
            bar=bar,
            out_cues=base_cues,
        )

        # -------------------------------------------------------------------
        # LAYER 2: Stop-Time Pockets & Earned 3-Tier Impact Hierarchy
        # -------------------------------------------------------------------
        drop_impact_times = self._compose_impacts_and_pockets(
            score=score,
            plan=plan,
            section_palettes=section_palettes,
            arrival_plan=arrival_plan,
            beat=beat,
            bar=bar,
            ledger=ledger,
            out_cues=overlay_cues,
        )

        # -------------------------------------------------------------------
        # LAYER 3: Spatial Kinetic Choreography (riser, cascade, pulse,
        #          twinkle, lyrical blooms)
        # -------------------------------------------------------------------
        self._compose_spatial_kinetics(
            score=score,
            plan=plan,
            section_palettes=section_palettes,
            arrival_plan=arrival_plan,
            beat=beat,
            bar=bar,
            ledger=ledger,
            out_cues=overlay_cues,
        )

        # -------------------------------------------------------------------
        # LAYER 4: Timbre-Aware & Stereo-Mapped Musical Hits
        # -------------------------------------------------------------------
        self._compose_musical_hits(
            score=score,
            plan=plan,
            section_palettes=section_palettes,
            drop_impact_times=drop_impact_times,
            beat=beat,
            bar=bar,
            ledger=ledger,
            out_cues=overlay_cues,
        )

        # -------------------------------------------------------------------
        # LAYER 5: Non-Clobbering Phrase-Locked Living Breathing
        # -------------------------------------------------------------------
        if self.config.enable_breathing:
            self._compose_living_breathing(
                score=score,
                plan=plan,
                section_palettes=section_palettes,
                base_cues=base_cues,
                ledger=ledger,
                beat=beat,
                bar=bar,
            )

        # Assemble sorted timeline (base cues before overlays at equal timestamp)
        all_cues = base_cues + overlay_cues
        all_cues.sort(key=lambda c: (round(c.time_s, 4), 1 if c.is_overlay else 0))

        # Populate first-class ChoreographySection list for ScorePreview & UI
        tl_sections = [
            ChoreographySection(
                name=s.label,
                start_s=round(s.start_s, 3),
                end_s=round(s.end_s, 3),
                description=s.description,
                palette_name=f"{story.name} [{s.color_chapter}]",
            )
            for s in plan.sections
        ]

        # Compact, informative concert metadata (strictly < 15 KB — zero decision bloat!)
        metadata: Dict[str, Any] = {
            "generator": "roomsync_maestro_v6",
            "song_id": song_id or score.title or "maestro_show",
            "palette": story.source,
            "palette_name": story.name,
            "palette_rationale": story.rationale,
            "density": self.config.density,
            "bpm": round(score.grid.bpm, 2),
            "tempo_source": score.grid.source,
            "musical_dna": {
                "tonic": f"{score.dna.tonic_name} {score.dna.mode}",
                "modality_score": round(score.dna.modality_score, 3),
                "dynamic_range_db": round(score.dna.dynamic_range_db, 2),
                "spectral_warmth": round(score.dna.spectral_warmth, 3),
                "groove_intensity": round(score.dna.groove_intensity, 3),
                "energy_volatility": round(score.dna.energy_volatility, 3),
                "harmonic_richness": round(score.dna.harmonic_richness, 3),
            },
            "color_story": story.to_summary_dict(),
            "sections_summary": [s.to_dict() for s in plan.sections],
            "dramaturgy_notes": list(plan.summary_notes),
        }

        return ChoreographyTimeline(
            title=song_name or score.title or song_id or "Untitled",
            artist=artist or score.artist or "",
            duration_s=round(dur, 3),
            version="6.0",
            sections=tl_sections,
            cues=all_cues,
            metadata=metadata,
        )

    # -----------------------------------------------------------------------
    # Arrival & Impact Tier Planning
    # -----------------------------------------------------------------------

    def _plan_arrivals(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        beat: float,
        bar: float,
    ) -> Dict[int, Dict[str, Any]]:
        """
        Decide how each section enters so base scenes, buildup risers,
        anticipation dips, and drop impacts lock with zero guesswork.
        """
        arrivals: Dict[int, Dict[str, Any]] = {}
        last_blackout_s = -99.0
        chorus_drop_count = 0

        for i, sec in enumerate(plan.sections):
            prev_s = plan.sections[i - 1] if i > 0 else None
            if i == 0:
                arrivals[sec.index] = {"style": "opening", "anticipation_s": 0.0}
                continue

            # Check if a strong Stop-Time Pocket lands right at this section's door
            door_pocket: Optional[StopTimePocket] = None
            if self.config.enable_stop_time_pockets:
                for pk in score.pockets:
                    if abs(pk.end_s - sec.start_s) <= 1.25 and pk.strength >= 0.40:
                        door_pocket = pk
                        break

            is_after_tension = prev_s is not None and prev_s.role in (ROLE_BUILDUP, ROLE_BREAKDOWN)
            big_lift = prev_s is not None and (
                (sec.mean_intensity - prev_s.mean_intensity >= 0.14)
                or (sec.mean_energy_db - prev_s.mean_energy_db >= 0.16)
                or sec.boundary_sharpness >= 0.45
            )

            if sec.role == ROLE_CLIMAX:
                ant = round(_clamp(0.75 * beat, 0.30, 0.50), 3)
                if door_pocket is not None:
                    ant = round(_clamp(door_pocket.duration_s, 0.18, 0.55), 3)
                arrivals[sec.index] = {
                    "style": "climax_impact",
                    "dip_mode": "blackout",
                    "anticipation_s": ant,
                    "hit_time_s": door_pocket.end_s if door_pocket is not None else sec.start_s,
                    "pocket": door_pocket,
                }
                last_blackout_s = sec.start_s

            elif sec.role == ROLE_CHORUS and (is_after_tension or big_lift or door_pocket is not None):
                chorus_drop_count += 1
                spacing_ok = (sec.start_s - last_blackout_s) >= max(13.0, 6.0 * bar)
                if door_pocket is not None:
                    ant = round(_clamp(door_pocket.duration_s, 0.16, 0.50), 3)
                    arrivals[sec.index] = {
                        "style": "concert_drop",
                        "dip_mode": "blackout",
                        "anticipation_s": ant,
                        "hit_time_s": door_pocket.end_s,
                        "pocket": door_pocket,
                    }
                    last_blackout_s = door_pocket.end_s
                elif spacing_ok:
                    # Alternate theatrical dip modes: crisp blackout vs ember_pinch!
                    use_ember = (chorus_drop_count % 2 == 0) or (prev_s is not None and prev_s.role == ROLE_BREAKDOWN)
                    ant = round(_clamp(0.55 * beat, 0.22, 0.38), 3)
                    arrivals[sec.index] = {
                        "style": "concert_drop",
                        "dip_mode": "ember_pinch" if use_ember else "blackout",
                        "anticipation_s": ant,
                        "hit_time_s": sec.start_s,
                        "pocket": None,
                    }
                    last_blackout_s = sec.start_s
                else:
                    arrivals[sec.index] = {
                        "style": "luminous_bloom",
                        "anticipation_s": 0.0,
                        "hit_time_s": sec.start_s,
                    }

            elif sec.role == ROLE_CHORUS:
                arrivals[sec.index] = {
                    "style": "luminous_bloom",
                    "anticipation_s": 0.0,
                    "hit_time_s": sec.start_s,
                }

            elif sec.role == ROLE_SOLO:
                arrivals[sec.index] = {
                    "style": "spotlight_snap",
                    "anticipation_s": 0.0,
                    "hit_time_s": sec.start_s,
                }

            elif sec.role == ROLE_BREAKDOWN:
                arrivals[sec.index] = {
                    "style": "cascade_collapse",
                    "anticipation_s": 0.0,
                }

            elif sec.role == ROLE_OUTRO:
                arrivals[sec.index] = {
                    "style": "curtain_call",
                    "anticipation_s": 0.0,
                }

            else:
                arrivals[sec.index] = {
                    "style": "smooth_glide",
                    "anticipation_s": 0.0,
                }

        return arrivals

    # -----------------------------------------------------------------------
    # Fixture Target Builder (Negative Space + Sculpted Segment Gradients)
    # -----------------------------------------------------------------------

    def _fixture_brightness_map(
        self,
        sec: MusicalSection,
        level_scale: float = 1.0,
    ) -> Dict[str, int]:
        """
        Compute deliberate per-fixture brightness levels implementing
        the section's negative-space architecture and headroom ceiling.
        """
        ceil = float(sec.brightness_ceiling)
        floor = float(sec.brightness_floor)
        if sec.role == ROLE_CLIMAX:
            hero = 100.0 * level_scale
        elif sec.role == ROLE_CHORUS:
            hero = ceil * level_scale
        elif sec.role == ROLE_BUILDUP:
            hero = (floor + 0.55 * (ceil - floor)) * level_scale
        elif sec.role in (ROLE_INTRO, ROLE_BREAKDOWN, ROLE_OUTRO):
            hero = (floor + 0.65 * (ceil - floor)) * level_scale
        else:
            hero = (floor + 0.72 * (ceil - floor)) * level_scale

        mode = sec.negative_space_mode
        if mode == "solo_lamp":
            b_6076 = hero
            b_617a = max(8.0, hero * 0.30)
            b_zeng = max(8.0, hero * 0.36)
        elif mode == "recessed_strip":
            b_6076 = hero
            b_617a = max(12.0, hero * 0.52)
            b_zeng = max(14.0, hero * 0.72)
        elif mode == "dark_backdrop":
            b_6076 = hero
            b_617a = max(24.0, hero * 0.88)
            b_zeng = max(10.0, hero * 0.32)
        elif mode == "balanced":
            b_6076 = hero
            b_617a = max(18.0, hero * 0.80)
            b_zeng = max(16.0, hero * 0.72)
        else:  # "full_room"
            b_6076 = hero
            b_617a = hero * (0.98 if sec.role == ROLE_CLIMAX else 0.94)
            b_zeng = hero * (0.96 if sec.role == ROLE_CLIMAX else 0.88)

        return {
            "h6076": _clamp_bri(min(ceil, b_6076)),
            "h617a": _clamp_bri(min(ceil, b_617a)),
            "zengge": _clamp_bri(min(ceil, b_zeng)),
        }

    def _build_device_targets(
        self,
        palette: ChapterPalette,
        brightness_map: Dict[str, int],
        invert_roles: bool = False,
        color_shift_h: float = 0.0,
        color_shift_l: float = 0.0,
    ) -> Dict[str, DeviceLightingTarget]:
        c6 = palette.h6076
        c1 = palette.h617a
        cz = palette.zengge
        s6 = list(palette.h6076_segments)
        s1 = list(palette.h617a_segments)

        if invert_roles:
            c6, c1 = palette.h617a, palette.h6076
            cz = shift_oklch(palette.zengge, dL=0.04, dC=0.03, dH=26.0)
            s6 = [
                (shift_oklch(c6, dL=-0.12, dH=-14.0), palette.h6076_segments[0][1]),
                (c6, palette.h6076_segments[1][1]),
                (shift_oklch(c6, dL=0.14, dH=18.0), palette.h6076_segments[2][1]),
            ]
            s1 = [
                (shift_oklch(c1, dL=-0.12, dH=-16.0), palette.h617a_segments[0][1]),
                (c1, palette.h617a_segments[1][1]),
                (shift_oklch(c1, dL=0.14, dH=16.0), palette.h617a_segments[2][1]),
            ]

        if abs(color_shift_h) > 0.5 or abs(color_shift_l) > 0.005:
            c6 = shift_oklch(c6, dL=color_shift_l, dH=color_shift_h)
            c1 = shift_oklch(c1, dL=color_shift_l, dH=-color_shift_h * 0.7)
            cz = shift_oklch(cz, dL=color_shift_l * 0.8, dH=color_shift_h * 0.6)
            s6 = [(shift_oklch(col, dL=color_shift_l, dH=color_shift_h), m) for col, m in s6]
            s1 = [(shift_oklch(col, dL=color_shift_l, dH=-color_shift_h * 0.7), m) for col, m in s1]

        use_segs = self.config.enable_segment_sculpting
        return {
            "h6076": DeviceLightingTarget(
                color=c6,
                brightness=brightness_map["h6076"],
                segment_groups=s6 if use_segs else None,
            ),
            "h617a": DeviceLightingTarget(
                color=c1,
                brightness=brightness_map["h617a"],
                segment_groups=s1 if use_segs else None,
            ),
            "zengge": DeviceLightingTarget(
                color=cz,
                brightness=brightness_map["zengge"],
            ),
        }

    # -----------------------------------------------------------------------
    # LAYER 1: Architectural Base Scenes
    # -----------------------------------------------------------------------

    def _compose_base_scenes(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        section_palettes: Dict[int, ChapterPalette],
        arrival_plan: Dict[int, Dict[str, Any]],
        beat: float,
        bar: float,
        out_cues: List[ChoreographyCue],
    ) -> None:
        if not plan.sections:
            return

        for idx, sec in enumerate(plan.sections):
            pal = section_palettes[sec.index]
            arr = arrival_plan[sec.index]
            arr_style = arr["style"]
            bri_map = self._fixture_brightness_map(sec)

            if idx == 0:
                targets = self._build_device_targets(pal, bri_map)
                out_cues.append(
                    ChoreographyCue(
                        time_s=0.0,
                        cue_type="scene",
                        devices=targets,
                        transition_s=0.0,
                        easing="instant",
                        label=sec.label,
                        section=sec.role,
                    )
                )
            elif arr_style in ("climax_impact", "concert_drop"):
                t_hit = float(arr.get("hit_time_s", sec.start_s))
                targets = self._build_device_targets(pal, bri_map)
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(t_hit, 3),
                        cue_type="scene_drop",
                        devices=targets,
                        transition_s=0.0,
                        easing="instant",
                        label=f"{sec.label} — Drop",
                        section=sec.role,
                    )
                )
            elif arr_style == "spotlight_snap":
                targets = self._build_device_targets(pal, bri_map)
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(sec.start_s, 3),
                        cue_type="scene_transition",
                        devices=targets,
                        transition_s=round(_clamp(0.5 * beat, 0.18, 0.45), 3),
                        easing="smoothstep",
                        label=sec.label,
                        section=sec.role,
                    )
                )
            elif arr_style == "cascade_collapse":
                targets = self._build_device_targets(pal, bri_map)
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(sec.start_s, 3),
                        cue_type="scene_transition",
                        devices=targets,
                        transition_s=round(_clamp(0.85 * beat, 0.30, 0.75), 3),
                        easing="smoothstep",
                        label=sec.label,
                        section=sec.role,
                    )
                )
            elif arr_style == "curtain_call":
                self._compose_curtain_call_outro(
                    sec=sec,
                    pal=pal,
                    score=score,
                    beat=beat,
                    bar=bar,
                    out_cues=out_cues,
                )
                continue
            elif sec.role == ROLE_BUILDUP:
                b_start_map = self._fixture_brightness_map(sec, level_scale=0.82)
                targets = self._build_device_targets(pal, b_start_map)
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(sec.start_s, 3),
                        cue_type="scene_transition",
                        devices=targets,
                        transition_s=round(_clamp(0.55 * bar, 0.6, 1.4), 3),
                        easing="cubic",
                        label=sec.label,
                        section=sec.role,
                    )
                )
                if sec.num_bars >= 3 and sec.duration_s >= 4.5:
                    mid_bar = sec.start_bar + (sec.num_bars // 2)
                    if mid_bar < len(score.bars):
                        t_mid = score.bars[mid_bar].start_s
                        next_ant = arrival_plan.get(sec.index + 1, {}).get("anticipation_s", 0.0)
                        if t_mid < sec.end_s - next_ant - 1.2:
                            b_mid_map = self._fixture_brightness_map(sec, level_scale=1.08)
                            mid_targets = self._build_device_targets(
                                pal, b_mid_map, color_shift_h=12.0, color_shift_l=0.05
                            )
                            out_cues.append(
                                ChoreographyCue(
                                    time_s=round(t_mid, 3),
                                    cue_type="scene_transition",
                                    devices=mid_targets,
                                    transition_s=round(_clamp(0.45 * bar, 0.5, 1.2), 3),
                                    easing="cubic",
                                    label=f"{sec.label} (Escalation)",
                                    section=sec.role,
                                )
                            )
            else:
                if arr_style == "luminous_bloom":
                    trans_s = round(_clamp(0.55 * bar, 0.65, 1.45), 3)
                    easing = "smoothstep"
                elif sec.boundary_sharpness >= 0.45:
                    trans_s = round(_clamp(0.45 * bar, 0.50, 1.15), 3)
                    easing = "smoothstep"
                else:
                    trans_s = round(_clamp(1.0 * bar, 1.0, 2.6), 3)
                    easing = "smootherstep"
                targets = self._build_device_targets(pal, bri_map)
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(sec.start_s, 3),
                        cue_type="scene_transition",
                        devices=targets,
                        transition_s=trans_s,
                        easing=easing,
                        label=sec.label,
                        section=sec.role,
                    )
                )

            # Internal Hypermetric Phrase Lift & Role Inversion inside long Choruses / Climaxes / Solos
            if sec.role in (ROLE_CHORUS, ROLE_CLIMAX, ROLE_SOLO) and sec.num_bars >= 8 and sec.duration_s >= 13.0:
                half_bars = sec.num_bars // 2
                snap_offset = (
                    8 if (sec.num_bars >= 14 and abs(half_bars - 8) <= 2) else (4 * max(1, round(half_bars / 4.0)))
                )
                mid_bar = sec.start_bar + snap_offset
                if sec.start_bar + 3 <= mid_bar <= sec.end_bar - 3 and mid_bar < len(score.bars):
                    t_lift = score.bars[mid_bar].start_s
                    next_ant = arrival_plan.get(sec.index + 1, {}).get("anticipation_s", 0.0)
                    if t_lift < sec.end_s - next_ant - 3.0:
                        lift_scale = 1.05 if sec.role != ROLE_CLIMAX else 1.0
                        lift_bri = self._fixture_brightness_map(sec, level_scale=lift_scale)
                        lift_targets = self._build_device_targets(
                            pal,
                            lift_bri,
                            invert_roles=True,
                            color_shift_l=0.03,
                        )
                        out_cues.append(
                            ChoreographyCue(
                                time_s=round(t_lift, 3),
                                cue_type="scene_transition",
                                devices=lift_targets,
                                transition_s=round(_clamp(0.75 * bar, 0.85, 1.8), 3),
                                easing="smootherstep",
                                label=f"{sec.label} — Phrase Lift & Role Inversion",
                                section=sec.role,
                            )
                        )

            # Second-half storytelling lift inside long Verses (>= 15s) when energy genuinely shifts
            elif sec.role == ROLE_VERSE and sec.num_bars >= 8 and sec.duration_s >= 15.0:
                mid_bar = sec.start_bar + (sec.num_bars // 2)
                if mid_bar < len(score.bars):
                    first_half = score.bars[sec.start_bar : mid_bar]
                    second_half = score.bars[mid_bar : sec.end_bar]
                    if first_half and second_half:
                        e1 = sum(b.composite_intensity for b in first_half) / len(first_half)
                        e2 = sum(b.composite_intensity for b in second_half) / len(second_half)
                        if abs(e2 - e1) >= 0.04:
                            scale = 1.10 if e2 > e1 else 0.88
                            v_bri = self._fixture_brightness_map(sec, level_scale=scale)
                            v_targets = self._build_device_targets(
                                pal,
                                v_bri,
                                color_shift_h=(14.0 if e2 > e1 else -12.0),
                                color_shift_l=(0.03 if e2 > e1 else -0.03),
                            )
                            out_cues.append(
                                ChoreographyCue(
                                    time_s=round(score.bars[mid_bar].start_s, 3),
                                    cue_type="scene_transition",
                                    devices=v_targets,
                                    transition_s=round(_clamp(1.0 * bar, 1.2, 2.5), 3),
                                    easing="smootherstep",
                                    label=f"{sec.label} — Phrase Evolution",
                                    section=sec.role,
                                )
                            )

    def _compose_curtain_call_outro(
        self,
        sec: MusicalSection,
        pal: ChapterPalette,
        score: SongMusicalMap,
        beat: float,
        bar: float,
        out_cues: List[ChoreographyCue],
    ) -> None:
        """
        Theatrical Staggered Curtain Call:
          1. Enter warm/nostalgic outro twilight
          2. H617A horizontal wash dims out first
          3. ZENGGE backdrop exhales next
          4. H6076 holds a glowing final ember, tapering gracefully to twilight
        """
        dur = max(2.0, sec.duration_s)
        t0 = sec.start_s

        b1 = {
            "h6076": _clamp_bri(sec.brightness_ceiling),
            "h617a": _clamp_bri(sec.brightness_ceiling * 0.58),
            "zengge": _clamp_bri(sec.brightness_ceiling * 0.68),
        }
        out_cues.append(
            ChoreographyCue(
                time_s=round(t0, 3),
                cue_type="scene_transition",
                devices=self._build_device_targets(pal, b1),
                transition_s=round(_clamp(min(dur * 0.35, 1.0 * bar), 0.7, 2.2), 3),
                easing="smootherstep",
                label=sec.label,
                section=ROLE_OUTRO,
            )
        )

        if not self.config.enable_curtain_call or dur < 3.0:
            t_end = min(score.duration_s - 0.3, t0 + dur * 0.45)
            ember_targets = {
                "h6076": DeviceLightingTarget(color=pal.ember_color, brightness=10),
                "h617a": DeviceLightingTarget(color=pal.h617a, brightness=6),
                "zengge": DeviceLightingTarget(color=pal.zengge, brightness=6),
            }
            out_cues.append(
                ChoreographyCue(
                    time_s=round(t_end, 3),
                    cue_type="scene_transition",
                    devices=ember_targets,
                    transition_s=round(max(0.6, score.duration_s - t_end - 0.15), 3),
                    easing="smootherstep",
                    label="Curtain Call — Final Ember",
                    section=ROLE_OUTRO,
                )
            )
            return

        # Stage 2 (~34% through outro): H617A wall wash retreats into shadow
        t_stage2 = t0 + dur * 0.34
        out_cues.append(
            ChoreographyCue(
                time_s=round(t_stage2, 3),
                cue_type="scene_transition",
                devices={
                    "h6076": DeviceLightingTarget(color=pal.h6076, brightness=_clamp_bri(b1["h6076"] * 0.84)),
                    "h617a": DeviceLightingTarget(color=shift_oklch(pal.h617a, dL=-0.10), brightness=10),
                    "zengge": DeviceLightingTarget(color=pal.zengge, brightness=_clamp_bri(b1["zengge"] * 0.78)),
                },
                transition_s=round(_clamp(dur * 0.25, 0.7, 2.2), 3),
                easing="smootherstep",
                label="Curtain Call — Strip Retreats",
                section=ROLE_OUTRO,
            )
        )

        # Stage 3 (~64% through outro): ZENGGE backdrop exhales, H6076 holds final ember
        t_stage3 = t0 + dur * 0.64
        ember_segs = None
        if self.config.enable_segment_sculpting:
            ember_segs = [
                (shift_oklch(pal.ember_color, dL=-0.14), pal.h6076_segments[0][1]),
                (pal.ember_color, pal.h6076_segments[1][1]),
                (shift_oklch(pal.ember_color, dL=0.06), pal.h6076_segments[2][1]),
            ]
        out_cues.append(
            ChoreographyCue(
                time_s=round(t_stage3, 3),
                cue_type="scene_transition",
                devices={
                    "h6076": DeviceLightingTarget(color=pal.ember_color, brightness=16, segment_groups=ember_segs),
                    "h617a": DeviceLightingTarget(color=shift_oklch(pal.h617a, dL=-0.14), brightness=6),
                    "zengge": DeviceLightingTarget(color=shift_oklch(pal.zengge, dL=-0.12), brightness=8),
                },
                transition_s=round(_clamp(dur * 0.26, 0.7, 2.4), 3),
                easing="smootherstep",
                label="Curtain Call — Final Ember",
                section=ROLE_OUTRO,
            )
        )

    # -----------------------------------------------------------------------
    # LAYER 2: Stop-Time Pockets & Earned 3-Tier Impact Hierarchy
    # -----------------------------------------------------------------------

    def _compose_impacts_and_pockets(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        section_palettes: Dict[int, ChapterPalette],
        arrival_plan: Dict[int, Dict[str, Any]],
        beat: float,
        bar: float,
        ledger: _EffectLedger,
        out_cues: List[ChoreographyCue],
    ) -> List[float]:
        impact_times: List[float] = []
        used_pocket_starts: List[float] = []

        # 2A. Section Arrival Impacts & Luminous Blooms
        for sec in plan.sections:
            arr = arrival_plan[sec.index]
            style = arr["style"]
            pal = section_palettes[sec.index]

            if style == "climax_impact":
                t_hit = float(arr["hit_time_s"])
                ant = float(arr["anticipation_s"])
                t_cue = max(0.0, t_hit - ant)
                hold = round(_clamp(0.45 * beat, 0.18, 0.34), 3)
                decay = round(_clamp(1.25 * bar, 1.45, 2.60), 3)
                total_dur = round(ant + hold + decay, 3)

                out_cues.append(
                    ChoreographyCue(
                        time_s=round(t_cue, 3),
                        cue_type=EFFECT_IMPACT,
                        target_hit_time_s=round(t_hit, 3),
                        effect_config=EffectConfig(
                            type=EFFECT_IMPACT,
                            duration=total_dur,
                            intensity=100,
                            target_devices=list(ALL_DEVICES),
                            color=pal.impact_peaks["h6076"],
                            preset="climax_impact",
                            params={
                                "anticipate_blackout": True,
                                "blackout_duration": ant,
                                "hold_duration": hold,
                                "decay_duration": decay,
                                "impact_intensity": 100,
                                "dip_mode": "blackout",
                                "device_impact_colors": {k: list(v) for k, v in pal.impact_peaks.items()},
                                "impact_color": list(pal.impact_peaks["h6076"]),
                            },
                        ),
                        label=f"{sec.label} — Climax Apotheosis",
                        section=sec.role,
                    )
                )
                ledger.reserve(t_cue, t_cue + total_dur, ALL_DEVICES, priority=10, kind="climax_impact")
                impact_times.append(t_hit)
                if arr.get("pocket") is not None:
                    used_pocket_starts.append(arr["pocket"].start_s)

            elif style == "concert_drop":
                t_hit = float(arr["hit_time_s"])
                ant = float(arr["anticipation_s"])
                dip_mode = str(arr.get("dip_mode", "blackout"))
                t_cue = max(0.0, t_hit - ant)
                hold = round(_clamp(0.32 * beat, 0.14, 0.25), 3)
                decay = round(_clamp(0.95 * bar, 1.15, 2.15), 3)
                total_dur = round(ant + hold + decay, 3)

                params: Dict[str, Any] = {
                    "anticipate_blackout": True,
                    "blackout_duration": ant,
                    "hold_duration": hold,
                    "decay_duration": decay,
                    "impact_intensity": 92,
                    "dip_mode": dip_mode,
                    "device_impact_colors": {k: list(v) for k, v in pal.impact_peaks.items()},
                    "impact_color": list(pal.impact_peaks["h6076"]),
                }
                if dip_mode == "ember_pinch":
                    params["ember_color"] = list(pal.ember_color)

                mode_tag = "Ember Pinch Drop" if dip_mode == "ember_pinch" else "Concert Drop"
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(t_cue, 3),
                        cue_type=EFFECT_IMPACT,
                        target_hit_time_s=round(t_hit, 3),
                        effect_config=EffectConfig(
                            type=EFFECT_IMPACT,
                            duration=total_dur,
                            intensity=92,
                            target_devices=list(ALL_DEVICES),
                            color=pal.impact_peaks["h6076"],
                            preset="concert_drop",
                            params=params,
                        ),
                        label=f"{sec.label} — {mode_tag}",
                        section=sec.role,
                    )
                )
                ledger.reserve(t_cue, t_cue + total_dur, ALL_DEVICES, priority=8, kind="concert_drop")
                impact_times.append(t_hit)
                if arr.get("pocket") is not None:
                    used_pocket_starts.append(arr["pocket"].start_s)

            elif style == "luminous_bloom":
                b_dur = round(_clamp(1.6 * bar, 1.8, 3.6), 3)
                if ledger.is_free(sec.start_s, sec.start_s + b_dur, ALL_DEVICES, pad_s=0.15):
                    ceil = sec.brightness_ceiling
                    out_cues.append(
                        ChoreographyCue(
                            time_s=round(sec.start_s, 3),
                            cue_type=EFFECT_BLOOM,
                            effect_config=EffectConfig(
                                type=EFFECT_BLOOM,
                                duration=b_dur,
                                intensity=min(96, ceil + 4),
                                target_devices=list(ALL_DEVICES),
                                color=pal.bloom_peaks["h6076"],
                                params={
                                    "attack_ratio": 0.28,
                                    "hold_ratio": 0.22,
                                    "release_ratio": 0.50,
                                    "device_peak_colors": {k: list(v) for k, v in pal.bloom_peaks.items()},
                                    "per_device_intensity": {
                                        "h6076": min(96, ceil + 4),
                                        "h617a": min(92, ceil),
                                        "zengge": min(85, max(50, ceil - 10)),
                                    },
                                },
                            ),
                            label=f"{sec.label} — Luminous Arrival",
                            section=sec.role,
                        )
                    )
                    ledger.reserve(sec.start_s, sec.start_s + b_dur, ALL_DEVICES, priority=6, kind="luminous_bloom")
                    impact_times.append(sec.start_s)

        # 2B. Standalone High-Confidence Stop-Time Pockets (mid-section dramatic breaks!)
        if self.config.enable_stop_time_pockets:
            for pk in score.pockets:
                if pk.strength < 0.45:
                    continue
                if any(abs(pk.start_s - u) < 2.0 for u in used_pocket_starts):
                    continue
                sec = self._section_at(plan, pk.end_s)
                if sec is None or sec.role in (ROLE_INTRO, ROLE_OUTRO):
                    continue
                pal = section_palettes[sec.index]
                ant = round(_clamp(pk.duration_s, 0.16, 0.65), 3)
                hold = round(_clamp(0.28 * beat, 0.12, 0.22), 3)
                decay = round(_clamp(0.75 * bar, 0.85, 1.75), 3)
                total_dur = round(ant + hold + decay, 3)
                if not ledger.is_free(pk.start_s, pk.start_s + total_dur, ALL_DEVICES, pad_s=0.25):
                    continue
                out_cues.append(
                    ChoreographyCue(
                        time_s=round(pk.start_s, 3),
                        cue_type=EFFECT_IMPACT,
                        target_hit_time_s=round(pk.end_s, 3),
                        effect_config=EffectConfig(
                            type=EFFECT_IMPACT,
                            duration=total_dur,
                            intensity=92,
                            target_devices=list(ALL_DEVICES),
                            color=pal.impact_peaks["h6076"],
                            preset="concert_drop",
                            params={
                                "anticipate_blackout": True,
                                "blackout_duration": ant,
                                "hold_duration": hold,
                                "decay_duration": decay,
                                "impact_intensity": 92,
                                "dip_mode": "blackout",
                                "device_impact_colors": {k: list(v) for k, v in pal.impact_peaks.items()},
                                "impact_color": list(pal.impact_peaks["h6076"]),
                            },
                        ),
                        label=f"Stop-Time Pocket ({pk.return_ratio:.1f}x Return)",
                        section=sec.role,
                    )
                )
                ledger.reserve(pk.start_s, pk.start_s + total_dur, ALL_DEVICES, priority=9, kind="stop_time_pocket")
                impact_times.append(pk.end_s)

        return impact_times

    # -----------------------------------------------------------------------
    # LAYER 3: Spatial Kinetic Choreography (riser, cascade, pulse, twinkle, bloom)
    # -----------------------------------------------------------------------

    def _compose_spatial_kinetics(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        section_palettes: Dict[int, ChapterPalette],
        arrival_plan: Dict[int, Dict[str, Any]],
        beat: float,
        bar: float,
        ledger: _EffectLedger,
        out_cues: List[ChoreographyCue],
    ) -> None:
        chorus_pulse_idx = 0

        for idx, sec in enumerate(plan.sections):
            pal = section_palettes[sec.index]
            next_s = plan.sections[idx + 1] if idx + 1 < len(plan.sections) else None
            next_ant = arrival_plan.get(sec.index + 1, {}).get("anticipation_s", 0.0) if next_s else 0.0
            safe_end = sec.end_s - next_ant - 0.18

            # 3A. Buildup Converging Tension Riser (H6076 vertical climb + H617A Tension Pinch!)
            if sec.role == ROLE_BUILDUP:
                r_start = sec.start_s + 0.08
                r_end = safe_end
                r_dur = r_end - r_start
                if r_dur >= 1.8 and ledger.is_free(r_start, r_end, ALL_DEVICES, pad_s=0.10):
                    is_pre_climax = next_s is not None and next_s.role == ROLE_CLIMAX
                    peak_bri = 92 if is_pre_climax else min(86, sec.brightness_ceiling + 4)
                    out_cues.append(
                        ChoreographyCue(
                            time_s=round(r_start, 3),
                            cue_type=EFFECT_RISER,
                            effect_config=EffectConfig(
                                type=EFFECT_RISER,
                                duration=round(r_dur, 3),
                                intensity=peak_bri,
                                target_devices=list(ALL_DEVICES),
                                color=pal.riser_peak,
                                easing="cubic",
                                params={
                                    "strip_mode": "converge",
                                    "peak_brightness": peak_bri,
                                    "device_peak_colors": {
                                        "h6076": list(pal.riser_peak),
                                        "h617a": list(pal.riser_tip),
                                        "zengge": list(pal.riser_base),
                                    },
                                },
                            ),
                            label=f"{sec.label} — Vertical Climb & Tension Pinch",
                            section=sec.role,
                        )
                    )
                    ledger.reserve(r_start, r_end, ALL_DEVICES, priority=7, kind="riser")
                continue

            # 3B. Breakdown & Outro Theatrical Waterfall Cascade (top-down exhale!)
            if sec.role == ROLE_BREAKDOWN or (
                sec.role == ROLE_OUTRO
                and idx > 0
                and plan.sections[idx - 1].role in (ROLE_CHORUS, ROLE_CLIMAX, ROLE_SOLO)
            ):
                c_start = sec.start_s + 0.06
                c_dur = round(_clamp(min(sec.duration_s * 0.55, 1.5 * bar), 1.6, 3.4), 3)
                if c_start + c_dur <= safe_end and ledger.is_free(c_start, c_start + c_dur, ALL_DEVICES, pad_s=0.10):
                    out_cues.append(
                        ChoreographyCue(
                            time_s=round(c_start, 3),
                            cue_type=EFFECT_CASCADE,
                            effect_config=EffectConfig(
                                type=EFFECT_CASCADE,
                                duration=c_dur,
                                intensity=82 if sec.role == ROLE_BREAKDOWN else 72,
                                target_devices=list(ALL_DEVICES),
                                color=pal.cascade_top,
                                params={
                                    "color": list(pal.cascade_top),
                                },
                            ),
                            label=f"{sec.label} — Waterfall Dissolve",
                            section=sec.role,
                        )
                    )
                    ledger.reserve(c_start, c_start + c_dur, ALL_DEVICES, priority=6, kind="cascade")

                # If breakdown still has generous exposed silence afterward, add celestial Starlight Twinkle!
                tw_start = c_start + c_dur + 0.35
                tw_end = safe_end - 0.30
                if sec.role == ROLE_BREAKDOWN and (tw_end - tw_start) >= 3.2:
                    if ledger.is_free(tw_start, tw_end, ["h6076", "h617a"], pad_s=0.15):
                        out_cues.append(
                            ChoreographyCue(
                                time_s=round(tw_start, 3),
                                cue_type=EFFECT_TWINKLE,
                                effect_config=EffectConfig(
                                    type=EFFECT_TWINKLE,
                                    duration=round(tw_end - tw_start, 3),
                                    intensity=58,
                                    target_devices=["h6076", "h617a"],
                                    params={
                                        "star_colors": [list(c) for c in pal.star_colors],
                                        "strip_mode": "twinkle",
                                        "density": 0.45,
                                    },
                                ),
                                label=f"{sec.label} — Breakdown Starlight",
                                section=sec.role,
                            )
                        )
                        ledger.reserve(tw_start, tw_end, ["h6076", "h617a"], priority=5, kind="twinkle")
                continue

            # 3C. Atmospheric Intro Starlight (for exposed quiet intros >= 6.5s)
            if sec.role == ROLE_INTRO and sec.duration_s >= 6.5 and sec.mean_intensity < 0.38:
                tw_start = sec.start_s + 1.0
                tw_end = min(safe_end - 0.5, sec.start_s + min(sec.duration_s - 1.5, 11.0))
                if tw_end - tw_start >= 4.0 and ledger.is_free(tw_start, tw_end, ["h6076"], pad_s=0.15):
                    out_cues.append(
                        ChoreographyCue(
                            time_s=round(tw_start, 3),
                            cue_type=EFFECT_TWINKLE,
                            effect_config=EffectConfig(
                                type=EFFECT_TWINKLE,
                                duration=round(tw_end - tw_start, 3),
                                intensity=48,
                                target_devices=["h6076"],
                                params={
                                    "star_colors": [list(c) for c in pal.star_colors],
                                    "density": 0.40,
                                },
                            ),
                            label=f"{sec.label} — Opening Starlight",
                            section=sec.role,
                        )
                    )
                    ledger.reserve(tw_start, tw_end, ["h6076"], priority=5, kind="twinkle")
                continue

            # 3D. Peak Kinetic Motion (`pulse`) in Choruses, Climaxes, and Solos!
            if self.config.enable_kinetic_pulse and sec.role in (ROLE_CHORUS, ROLE_CLIMAX, ROLE_SOLO):
                # Start cleanly after any arrival impact / bloom overlay in this section finishes!
                entry_pad = max(2.2, 1.25 * bar)
                p_start = sec.start_s + entry_pad
                for sp in ledger.spans:
                    if sp.start_s <= sec.start_s + 1.0 and sp.end_s > sec.start_s:
                        p_start = max(p_start, sp.end_s + 0.25)
                busy_t = ledger.next_busy_start(p_start, ALL_DEVICES)
                p_end = min(safe_end - 0.4, (busy_t - 0.4) if busy_t is not None else safe_end - 0.4)

                max_pulse_s = _clamp(6.0 * bar, 8.0, 18.0)
                if p_end - p_start > max_pulse_s:
                    p_end = p_start + max_pulse_s

                if (p_end - p_start) >= max(4.0, 2.0 * bar) and (
                    sec.role in (ROLE_CLIMAX, ROLE_SOLO) or sec.kinetic_level >= 0.62
                ):
                    if ledger.is_free(p_start, p_end, ALL_DEVICES, pad_s=0.15):
                        if sec.role == ROLE_SOLO:
                            p_style = "comet"
                            p_int = 88
                            p_label = f"{sec.label} — Gliding Spotlight Comet"
                        elif sec.role == ROLE_CLIMAX:
                            p_style = "blinder" if score.dna.groove_intensity >= 0.45 else "horizon_wave"
                            p_int = 96
                            p_label = f"{sec.label} — Arena Kinetic Blinders"
                        else:
                            chorus_pulse_idx += 1
                            styles = ("dialogue", "comet", "horizon_wave")
                            p_style = styles[(chorus_pulse_idx - 1) % len(styles)]
                            p_int = 80 if chorus_pulse_idx == 1 else 86
                            p_label = f"{sec.label} — Kinetic {p_style.replace('_', ' ').title()}"

                        win_beats = [
                            round(float(bt), 4) for bt in score.grid.beats if (p_start - beat) <= bt <= (p_end + beat)
                        ]
                        out_cues.append(
                            ChoreographyCue(
                                time_s=round(p_start, 3),
                                cue_type=EFFECT_PULSE,
                                effect_config=EffectConfig(
                                    type=EFFECT_PULSE,
                                    duration=round(p_end - p_start, 3),
                                    intensity=p_int,
                                    target_devices=list(ALL_DEVICES),
                                    color=pal.pulse_accent,
                                    params={
                                        "style": p_style,
                                        "accent_color": list(pal.pulse_accent),
                                        "secondary_color": list(pal.riser_tip),
                                        "beat_times": win_beats,
                                        "period_s": round(beat * 2.0, 3),
                                    },
                                ),
                                label=p_label,
                                section=sec.role,
                            )
                        )
                        ledger.reserve(p_start, p_end, ALL_DEVICES, priority=5, kind=f"pulse:{p_style}")

            # 3E. Lyrical OKLCH Bloom Swells inside Verses / Bridges / Post-Choruses
            elif sec.role in (ROLE_VERSE, ROLE_BRIDGE, ROLE_POST_CHORUS) and sec.duration_s >= 9.0:
                sec_bars = score.bars[sec.start_bar : sec.end_bar]
                best_bar: Optional[BarFrame] = None
                best_gain = 0.04
                for bi in range(1, len(sec_bars) - 1):
                    gain = sec_bars[bi].composite_intensity - sec_bars[bi - 1].composite_intensity
                    if gain > best_gain:
                        best_gain = gain
                        best_bar = sec_bars[bi]

                if best_bar is not None:
                    b_start = best_bar.start_s
                    b_dur = round(_clamp(1.75 * bar, 2.0, 3.8), 3)
                    if b_start >= sec.start_s + 1.5 and (b_start + b_dur) <= safe_end - 0.5:
                        if ledger.is_free(b_start, b_start + b_dur, ALL_DEVICES, pad_s=0.25):
                            ceil = sec.brightness_ceiling
                            out_cues.append(
                                ChoreographyCue(
                                    time_s=round(b_start, 3),
                                    cue_type=EFFECT_BLOOM,
                                    effect_config=EffectConfig(
                                        type=EFFECT_BLOOM,
                                        duration=b_dur,
                                        intensity=min(82, ceil + 4),
                                        target_devices=list(ALL_DEVICES),
                                        color=pal.bloom_peaks["h6076"],
                                        params={
                                            "attack_ratio": 0.42,
                                            "hold_ratio": 0.16,
                                            "release_ratio": 0.42,
                                            "device_peak_colors": {k: list(v) for k, v in pal.bloom_peaks.items()},
                                            "per_device_intensity": {
                                                "h6076": min(84, ceil + 5),
                                                "h617a": min(76, ceil),
                                                "zengge": min(68, max(36, ceil - 8)),
                                            },
                                        },
                                    ),
                                    label=f"{sec.label} — Lyrical Swell",
                                    section=sec.role,
                                )
                            )
                            ledger.reserve(b_start, b_start + b_dur, ALL_DEVICES, priority=5, kind="bloom")

    # -----------------------------------------------------------------------
    # LAYER 4: Timbre-Aware & Stereo-Mapped Musical Hits
    # -----------------------------------------------------------------------

    def _compose_musical_hits(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        section_palettes: Dict[int, ChapterPalette],
        drop_impact_times: List[float],
        beat: float,
        bar: float,
        ledger: _EffectLedger,
        out_cues: List[ChoreographyCue],
    ) -> None:
        density = (self.config.density or "concert").strip().lower()
        if density == "sparse":
            min_gap_s = max(3.6, 2.0 * bar)
            min_salience = 0.64
            max_hits = max(4, int(score.duration_s / 14.0))
        elif density == "dense":
            min_gap_s = max(1.0, 0.75 * bar)
            min_salience = 0.34
            max_hits = max(16, int(score.duration_s / 3.8))
        else:  # "concert"
            min_gap_s = max(2.0, 1.15 * bar)
            min_salience = 0.46
            max_hits = max(10, int(score.duration_s / 6.5))

        candidates = sorted(
            score.hits,
            key=lambda h: h.significance * (1.12 if h.isolation >= 0.45 else 1.0),
            reverse=True,
        )

        chosen_times: List[float] = []
        snare_side_toggle = 0
        last_timbre = ""
        consec_same_timbre = 0

        for hit in candidates:
            if len(chosen_times) >= max_hits:
                break
            if hit.significance < min_salience:
                continue
            if hit.time_s < 4.0 or hit.time_s > score.duration_s - 3.0:
                continue

            sec = self._section_at(plan, hit.time_s)
            if sec is None:
                continue
            if sec.role in (ROLE_INTRO, ROLE_BREAKDOWN, ROLE_OUTRO, ROLE_BUILDUP):
                continue
            # Keep crisp air around section boundaries so entrances breathe before accents fire
            if abs(hit.time_s - sec.start_s) < 1.1 or abs(sec.end_s - hit.time_s) < 0.9:
                continue
            if sec.role == ROLE_VERSE and hit.significance < min_salience + 0.14 and density != "dense":
                continue

            if any(abs(hit.time_s - dt) < 2.0 for dt in drop_impact_times):
                continue
            if any(abs(hit.time_s - ct) < min_gap_s for ct in chosen_times):
                continue

            # Encourage spatial timbre variety instead of firing 4 identical kick surges in a row
            eff_timbre = hit.timbre
            if eff_timbre == last_timbre:
                consec_same_timbre += 1
                if consec_same_timbre >= 2 and eff_timbre == "kick_sub":
                    eff_timbre = (
                        "snare_crash" if hit.metric_role in ("backbeat", "offbeat_syncopation") else "harmonic_stab"
                    )
                    consec_same_timbre = 0
            else:
                consec_same_timbre = 0
            last_timbre = eff_timbre

            pal = section_palettes[sec.index]
            hold_s = round(_clamp(0.18 * beat, 0.08, 0.16), 3)
            decay_s = round(_clamp(0.55 * beat, 0.24, 0.48), 3)
            hit_dur = round(hold_s + decay_s, 3)

            if eff_timbre == "kick_sub":
                devs = ["h6076", "zengge"]
                spatial_shape = "full"
                col = pal.hit_colors["kick_sub"]
                label = "Sub-Kick Surge"
            elif eff_timbre == "snare_crash":
                devs = ["h617a"]
                shapes = ("split_left", "split_right", "center")
                spatial_shape = shapes[snare_side_toggle % len(shapes)]
                snare_side_toggle += 1
                col = pal.hit_colors["snare_crash"]
                label = f"Snare Punch ({spatial_shape.replace('_', ' ').title()})"
            elif eff_timbre == "harmonic_stab":
                devs = ["h6076", "h617a"]
                spatial_shape = "crown"
                col = pal.hit_colors["harmonic_stab"]
                label = "Harmonic Crown Accent"
            else:
                devs = ["h6076", "h617a"] if sec.role != ROLE_CLIMAX else list(ALL_DEVICES)
                spatial_shape = "full"
                col = pal.hit_colors["broadband_hit"]
                label = "Concert Accent Hit"

            if not ledger.is_free(hit.time_s, hit.time_s + hit_dur, devs, pad_s=0.35):
                continue

            h_int = int(round(_clamp(62.0 + 32.0 * min(1.0, hit.significance), 62.0, 96.0)))
            if sec.role == ROLE_VERSE:
                h_int = min(h_int, 76)

            out_cues.append(
                ChoreographyCue(
                    time_s=round(hit.time_s, 3),
                    cue_type=EFFECT_IMPACT,
                    target_hit_time_s=round(hit.time_s, 3),
                    effect_config=EffectConfig(
                        type=EFFECT_IMPACT,
                        duration=hit_dur,
                        intensity=h_int,
                        target_devices=devs,
                        color=col,
                        preset="accent_flash",
                        params={
                            "anticipate_blackout": False,
                            "blackout_duration": 0.0,
                            "hold_duration": hold_s,
                            "decay_duration": decay_s,
                            "impact_intensity": h_int,
                            "impact_color": list(col),
                            "spatial_shape": spatial_shape,
                        },
                    ),
                    label=label,
                    section=sec.role,
                )
            )
            ledger.reserve(hit.time_s, hit.time_s + hit_dur, devs, priority=3, kind=f"hit:{hit.timbre}")
            chosen_times.append(hit.time_s)

    # -----------------------------------------------------------------------
    # LAYER 5: Non-Clobbering Phrase-Locked Living Breathing
    # -----------------------------------------------------------------------

    def _compose_living_breathing(
        self,
        score: SongMusicalMap,
        plan: SongStructurePlan,
        section_palettes: Dict[int, ChapterPalette],
        base_cues: List[ChoreographyCue],
        ledger: _EffectLedger,
        beat: float,
        bar: float,
    ) -> None:
        """
        Walk chronologically through Layer 1 base cues, maintaining the TRUE
        running state of every fixture so phrase-locked living breathing NEVER
        clobbers Role Inversions, Buildup escalations, or Curtain Call fades!
        """
        base_sorted = sorted(base_cues, key=lambda c: c.time_s)
        if not base_sorted:
            return

        def running_state_at(
            t: float,
        ) -> Tuple[Dict[str, RGB], Dict[str, int], Dict[str, Optional[List[Tuple[RGB, int]]]]]:
            cols: Dict[str, RGB] = {"h6076": (100, 120, 200), "h617a": (80, 100, 180), "zengge": (60, 80, 150)}
            bris: Dict[str, int] = {"h6076": 40, "h617a": 35, "zengge": 30}
            segs: Dict[str, Optional[List[Tuple[RGB, int]]]] = {"h6076": None, "h617a": None, "zengge": None}
            for c in base_sorted:
                if c.time_s > t + 1e-4:
                    break
                for dev, tgt in c.devices.items():
                    if tgt.color is not None:
                        cols[dev] = tgt.color
                    if tgt.brightness is not None:
                        bris[dev] = tgt.brightness
                    if tgt.segment_groups is not None:
                        segs[dev] = tgt.segment_groups
            return cols, bris, segs

        base_times = [c.time_s for c in base_sorted]
        breath_cues: List[ChoreographyCue] = []
        phrase_bars = 2 if bar >= 2.2 else 4
        phase_sign = 1.0

        for sec in plan.sections:
            if sec.role in (ROLE_BUILDUP, ROLE_OUTRO) or sec.duration_s < max(6.5, 2.5 * bar):
                continue

            bar_idx = sec.start_bar + phrase_bars
            while bar_idx <= sec.end_bar - 2 and bar_idx < len(score.bars):
                bf = score.bars[bar_idx]
                t = bf.start_s
                bar_idx += phrase_bars

                if t < sec.start_s + 2.8 or t > sec.end_s - 2.6:
                    continue
                if any(abs(t - bt) < 3.2 for bt in base_times):
                    continue
                trans_s = round(_clamp(1.0 * bar, 1.3, 2.8), 3)
                if not ledger.is_free(t, t + trans_s, ALL_DEVICES, pad_s=0.8):
                    continue

                cols, bris, segs = running_state_at(t)

                delta_int = bf.composite_intensity - sec.mean_intensity
                flux = bf.harmonic_flux
                hue_drift = phase_sign * _clamp(6.0 + 10.0 * flux, 5.0, 14.0)
                bri_delta = int(round(_clamp(delta_int * 18.0 + phase_sign * 4.0, -7.0, 7.0)))
                phase_sign = -phase_sign

                # True ZENGGE Counter-Breathing in symmetric full-spectrum OKLCH,
                # preserving each fixture's intentional negative-space operating band!
                new_targets: Dict[str, DeviceLightingTarget] = {}
                for dev in ALL_DEVICES:
                    cur_c = cols[dev]
                    cur_b = bris[dev]
                    dev_lo = max(6, cur_b - 8)
                    dev_hi = min(sec.brightness_ceiling, cur_b + 8)
                    if dev == "zengge":
                        c_mod = shift_oklch(cur_c, dL=-0.025 * (1.0 if bri_delta >= 0 else -1.0), dH=-hue_drift * 0.85)
                        b_mod = int(_clamp(cur_b - int(round(bri_delta * 0.65)), dev_lo, dev_hi))
                        new_targets[dev] = DeviceLightingTarget(color=c_mod, brightness=b_mod)
                    else:
                        d_h = hue_drift if dev == "h6076" else -hue_drift * 0.55
                        c_mod = shift_oklch(cur_c, dL=0.02 * (1.0 if bri_delta >= 0 else -1.0), dH=d_h)
                        b_mod = int(_clamp(cur_b + bri_delta, dev_lo, dev_hi))
                        seg_mod = None
                        if segs.get(dev) is not None:
                            seg_mod = [(shift_oklch(sc, dH=d_h), mask) for sc, mask in segs[dev]]  # type: ignore[index]
                        new_targets[dev] = DeviceLightingTarget(color=c_mod, brightness=b_mod, segment_groups=seg_mod)

                breath_cues.append(
                    ChoreographyCue(
                        time_s=round(t, 3),
                        cue_type="subtle_movement",
                        devices=new_targets,
                        transition_s=trans_s,
                        easing="smootherstep",
                        label=f"{sec.label} — Phrase Breath",
                        section=sec.role,
                    )
                )
                base_times.append(t)

        base_cues.extend(breath_cues)

    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _section_at(plan: SongStructurePlan, t: float) -> Optional[MusicalSection]:
        for s in plan.sections:
            if s.start_s - 0.05 <= t < s.end_s + 0.05:
                return s
        return plan.sections[-1] if plan.sections else None
