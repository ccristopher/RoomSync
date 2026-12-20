"""
roomsync.maestro.critic
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Dress-Rehearsal Critic & Quantitative Concert Scorecard for RoomSync Maestro.

Two responsibilities:
  1. `polish(timeline, score, plan)`: Deterministic dress-rehearsal verification
     & surgical repair pass ensuring zero overlay collisions, zero clipped
     blackouts, zero breathing intrusion before drops, valid BLE segment-group
     invariants (<= 3 disjoint mask groups), complete `t=0.0` fixture state,
     and ScorePreviewCache compliance.
  2. `evaluate(timeline, score, plan) -> ShowQualityScorecard`: Objective,
     6-axis concert lighting quality evaluator (0-100) that works on ANY
     `ChoreographyTimeline` (any version) for honest apples-to-apples benchmarking.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from roomsync.maestro.analyzer import SongMusicalMap
from roomsync.maestro.color_engine import oklab_distance
from roomsync.maestro.structure import SongStructurePlan
from roomsync.engine.effects import EFFECT_IMPACT, EffectConfig
from roomsync.engine.show_model import ChoreographyCue, ChoreographyTimeline, DeviceLightingTarget

ALL_DEVICES = ("h6076", "h617a", "zengge")


def _effect_devices(ec: Optional[EffectConfig]) -> List[str]:
    if ec is None or not ec.target_devices:
        return list(ALL_DEVICES)
    if "all" in [d.lower() for d in ec.target_devices]:
        return list(ALL_DEVICES)
    return [d.lower() for d in ec.target_devices if d.lower() in ALL_DEVICES] or list(ALL_DEVICES)


@dataclass
class ShowQualityScorecard:
    """Quantitative 6-axis concert lighting quality report (0-100)."""

    overall_score: float
    dynamic_arc_score: float
    musical_alignment_score: Optional[float]
    spatial_choreography_score: float
    color_craft_score: float
    expressive_pacing_score: float
    hardware_cleanliness_score: float
    metrics: Dict[str, Any] = field(default_factory=dict)
    strengths: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "overall_score": round(self.overall_score, 1),
            "axes": {
                "dynamic_arc": round(self.dynamic_arc_score, 1),
                "musical_alignment": None
                if self.musical_alignment_score is None
                else round(self.musical_alignment_score, 1),
                "spatial_choreography": round(self.spatial_choreography_score, 1),
                "color_craft": round(self.color_craft_score, 1),
                "expressive_pacing": round(self.expressive_pacing_score, 1),
                "hardware_cleanliness": round(self.hardware_cleanliness_score, 1),
            },
            "metrics": dict(self.metrics),
            "strengths": list(self.strengths),
            "warnings": list(self.warnings),
        }


class DressRehearsalCritic:
    """Performs automated dress-rehearsal polish and quantitative quality scoring."""

    def polish(
        self,
        timeline: ChoreographyTimeline,
        score: Optional[SongMusicalMap] = None,
        plan: Optional[SongStructurePlan] = None,
    ) -> Tuple[ChoreographyTimeline, List[str]]:
        notes: List[str] = []
        cues = list(timeline.cues)
        cues.sort(key=lambda c: (round(c.time_s, 4), 1 if c.is_overlay else 0))

        # 1. Guarantee complete t=0.0 base cue across all 3 fixtures
        base_at_zero = [c for c in cues if not c.is_overlay and c.time_s <= 0.05]
        if not base_at_zero:
            cues.insert(
                0,
                ChoreographyCue(
                    time_s=0.0,
                    cue_type="scene",
                    devices={d: DeviceLightingTarget(color=(65, 85, 165), brightness=28) for d in ALL_DEVICES},
                    transition_s=0.0,
                    easing="instant",
                    label="Opening Atmosphere",
                    section="intro",
                ),
            )
            notes.append("Inserted missing t=0.0 base cue for all 3 fixtures.")
        else:
            c0 = base_at_zero[0]
            for d in ALL_DEVICES:
                if d not in c0.devices:
                    c0.devices[d] = DeviceLightingTarget(color=(65, 85, 165), brightness=28)
                    notes.append(f"Filled missing t=0.0 target for {d}.")
                else:
                    if c0.devices[d].color is None:
                        c0.devices[d].color = (65, 85, 165)
                    if c0.devices[d].brightness is None:
                        c0.devices[d].brightness = 28

        # 2. Sanitize RGB, brightness, and BLE segment_groups invariants on every base cue
        for c in cues:
            if c.time_s < 0.0:
                c.time_s = 0.0
            if c.time_s > timeline.duration_s + 0.05:
                c.time_s = max(0.0, round(timeline.duration_s - 0.05, 3))
            for dev, tgt in c.devices.items():
                if tgt.color is not None:
                    tgt.color = (
                        max(0, min(255, int(tgt.color[0]))),
                        max(0, min(255, int(tgt.color[1]))),
                        max(0, min(255, int(tgt.color[2]))),
                    )
                if tgt.brightness is not None:
                    tgt.brightness = max(5, min(100, int(tgt.brightness)))
                if tgt.segment_groups is not None:
                    tgt.segment_groups = self._sanitize_segment_groups(tgt.segment_groups, dev)

        # 3. Collect blackout / drop anticipation windows so nothing intrudes into them
        protected_windows: List[Tuple[float, float]] = []
        drop_times: List[float] = []
        for c in cues:
            if c.cue_type == "scene_drop":
                drop_times.append(c.time_s)
            if c.is_overlay and c.effect_config and c.effect_config.type == EFFECT_IMPACT:
                bd = float(c.effect_config.blackout_duration)
                if bd > 0.05:
                    protected_windows.append((c.time_s - 0.15, c.time_s + bd + 0.25))
                    drop_times.append(c.target_hit_time_s if c.target_hit_time_s is not None else (c.time_s + bd))

        # 4. Prune breathing cues that intrude into pre-drop anticipation or drop aftermath
        filtered: List[ChoreographyCue] = []
        pruned_breath = 0
        for c in cues:
            if c.is_subtle_movement:
                too_close_to_drop = any(-1.6 <= (c.time_s - dt) <= 0.8 for dt in drop_times)
                in_protected = any(a <= c.time_s <= b for a, b in protected_windows)
                if too_close_to_drop or in_protected:
                    pruned_breath += 1
                    continue
            filtered.append(c)
        if pruned_breath:
            notes.append(f"Pruned {pruned_breath} breathing cue(s) encroaching on drop/anticipation windows.")
        cues = filtered

        # 5. Resolve per-device overlay collisions cleanly
        overlays = [c for c in cues if c.is_overlay and c.effect_config is not None]
        base_only = [c for c in cues if not (c.is_overlay and c.effect_config is not None)]
        overlays.sort(key=lambda c: c.time_s)

        resolved_overlays: List[ChoreographyCue] = []
        trimmed_count = 0
        dropped_count = 0

        for ov in overlays:
            assert ov.effect_config is not None
            ov_start = ov.time_s
            ov_devs = set(_effect_devices(ov.effect_config))
            ov_is_blackout = ov.effect_config.type == EFFECT_IMPACT and float(ov.effect_config.blackout_duration) > 0.05
            ov_is_hit = ov.effect_config.type == EFFECT_IMPACT and float(ov.effect_config.blackout_duration) <= 0.05

            conflict_drop = False
            for prev in resolved_overlays:
                assert prev.effect_config is not None
                prev_devs = set(_effect_devices(prev.effect_config))
                if not ov_devs.intersection(prev_devs):
                    continue
                prev_start = prev.time_s
                prev_end = prev.time_s + max(0.05, prev.effect_config.duration)
                if prev_end <= ov_start + 0.02:
                    continue

                prev_is_blackout = (
                    prev.effect_config.type == EFFECT_IMPACT and float(prev.effect_config.blackout_duration) > 0.05
                )
                if prev_is_blackout and not ov_is_blackout:
                    conflict_drop = True
                    break
                if ov_is_hit:
                    conflict_drop = True
                    break
                new_dur = ov_start - prev_start - 0.08
                if new_dur >= 0.45:
                    prev.effect_config.duration = round(new_dur, 3)
                    trimmed_count += 1
                else:
                    conflict_drop = True
                    break

            if conflict_drop:
                dropped_count += 1
            else:
                resolved_overlays.append(ov)

        if trimmed_count:
            notes.append(f"Trimmed {trimmed_count} overlay duration(s) for crisp handoff without collision.")
        if dropped_count:
            notes.append(f"Dropped {dropped_count} colliding low-priority overlay(s).")

        final_cues = base_only + resolved_overlays
        final_cues.sort(key=lambda c: (round(c.time_s, 4), 1 if c.is_overlay else 0))

        # 6. Respect ScorePreviewCache hard limit (<= 1800 cues)
        if len(final_cues) > 1800:
            keep: List[ChoreographyCue] = []
            excess = len(final_cues) - 1800
            for c in final_cues:
                if excess > 0 and c.is_subtle_movement:
                    excess -= 1
                    continue
                keep.append(c)
            final_cues = keep[:1800]
            notes.append("Trimmed cue count to stay comfortably under preview budget.")

        timeline.cues = final_cues
        return timeline, notes

    @staticmethod
    def _sanitize_segment_groups(
        groups: List[Tuple[Tuple[int, int, int], int]],
        dev: str,
    ) -> Optional[List[Tuple[Tuple[int, int, int], int]]]:
        max_mask = 0x7F if dev == "h6076" else (0x7FFF if dev == "h617a" else 0)
        if max_mask == 0 or not groups:
            return None
        used = 0
        clean: List[Tuple[Tuple[int, int, int], int]] = []
        for col, mask in groups[:3]:
            m = int(mask) & max_mask & (~used)
            if m == 0:
                continue
            used |= m
            rgb = (
                max(0, min(255, int(col[0]))),
                max(0, min(255, int(col[1]))),
                max(0, min(255, int(col[2]))),
            )
            clean.append((rgb, m))
        return clean if clean else None

    # -----------------------------------------------------------------------
    # Quantitative 6-Axis Concert Quality Evaluation (works on V1..V6!)
    # -----------------------------------------------------------------------

    def evaluate(
        self,
        timeline: ChoreographyTimeline,
        score: Optional[SongMusicalMap] = None,
        plan: Optional[SongStructurePlan] = None,
    ) -> ShowQualityScorecard:
        dur = max(1.0, float(timeline.duration_s))
        cues = sorted(timeline.cues, key=lambda c: (c.time_s, 1 if c.is_overlay else 0))
        base_cues = [c for c in cues if not c.is_overlay]
        overlay_cues = [c for c in cues if c.is_overlay and c.effect_config is not None]

        strengths: List[str] = []
        warnings: List[str] = []

        # Sample timeline brightness & colors every 1.0s via reconstruct_scene_at
        sample_ts = np.arange(0.0, max(1.0, dur), 1.0)
        bri_samples: Dict[str, List[int]] = {d: [] for d in ALL_DEVICES}
        col_samples: Dict[str, List[Tuple[int, int, int]]] = {d: [] for d in ALL_DEVICES}
        for t in sample_ts:
            cols_t, bris_t = timeline.reconstruct_scene_at(float(t), list(ALL_DEVICES))
            for d in ALL_DEVICES:
                bri_samples[d].append(int(bris_t.get(d, 50)))
                col_samples[d].append(cols_t.get(d, (128, 128, 128)))

        all_hero_bri = np.array(bri_samples["h6076"], dtype=np.float64)
        all_strip_bri = np.array(bri_samples["h617a"], dtype=np.float64)
        all_zeng_bri = np.array(bri_samples["zengge"], dtype=np.float64)
        mean_room_bri = (all_hero_bri + all_strip_bri + all_zeng_bri) / 3.0

        # ---------------------------------------------------------------
        # AXIS 1: Dynamic Arc & Headroom Discipline
        # ---------------------------------------------------------------
        bri_p10 = float(np.percentile(mean_room_bri, 10))
        bri_p95 = float(np.percentile(mean_room_bri, 95))
        bri_range = bri_p95 - bri_p10
        range_pts = min(35.0, (bri_range / 60.0) * 35.0)

        fixture_spread = np.maximum(np.maximum(all_hero_bri, all_strip_bri), all_zeng_bri) - np.minimum(
            np.minimum(all_hero_bri, all_strip_bri), all_zeng_bri
        )
        mean_neg_space = float(np.mean(fixture_spread))
        neg_space_pts = min(25.0, (mean_neg_space / 18.0) * 25.0)

        n_s = len(mean_room_bri)
        early_max = float(np.max(mean_room_bri[: max(1, int(n_s * 0.48))]))
        late_max = float(np.max(mean_room_bri[int(n_s * 0.48) :])) if n_s >= 4 else early_max
        if late_max > early_max + 4.0:
            headroom_pts = 25.0
        elif late_max >= early_max - 1.0:
            headroom_pts = 15.0
        else:
            headroom_pts = 5.0

        tail_mean = float(np.mean(mean_room_bri[max(0, int(n_s * 0.94)) :]))
        outro_pts = 15.0 if (bri_p95 - tail_mean) >= 25.0 else (8.0 if (bri_p95 - tail_mean) >= 10.0 else 0.0)

        dynamic_arc_score = min(100.0, range_pts + neg_space_pts + headroom_pts + outro_pts)
        if bri_range >= 48.0 and late_max > early_max + 4.0:
            strengths.append(
                f"True dynamic arc ({bri_p10:.0f}%..{bri_p95:.0f}% range) reserving 100% headroom for late climax."
            )

        # ---------------------------------------------------------------
        # AXIS 2: Metric & Structural Alignment
        # ---------------------------------------------------------------
        major_cues = [
            c
            for c in cues
            if c.cue_type in ("scene_drop", "scene_transition", "riser", "cascade")
            or (
                c.is_overlay
                and c.effect_config
                and c.effect_config.type == EFFECT_IMPACT
                and float(c.effect_config.blackout_duration) > 0.05
            )
        ]
        beat_align_ratio = None
        checked = 0
        wasted_impacts = 0
        if score is not None and len(score.grid.beats) >= 4:
            beats_arr = np.asarray(score.grid.beats, dtype=np.float64)
            aligned = 0
            for c in major_cues:
                t_check = c.time_s
                if c.is_overlay and c.effect_config and c.effect_config.type == EFFECT_IMPACT:
                    t_check = (
                        c.target_hit_time_s
                        if c.target_hit_time_s is not None
                        else (c.time_s + float(c.effect_config.blackout_duration))
                    )
                dist = float(np.min(np.abs(beats_arr - t_check)))
                checked += 1
                if dist <= 0.14:
                    aligned += 1
            beat_align_ratio = (aligned / checked) if checked > 0 else None

            for c in overlay_cues:
                assert c.effect_config is not None
                if c.effect_config.type == EFFECT_IMPACT and float(c.effect_config.blackout_duration) > 0.05:
                    t_hit = (
                        c.target_hit_time_s
                        if c.target_hit_time_s is not None
                        else (c.time_s + float(c.effect_config.blackout_duration))
                    )
                    bar_int = self._bar_intensity_at(score, t_hit)
                    if bar_int is not None and bar_int < 0.42:
                        wasted_impacts += 1

        gradual_trans = [c for c in base_cues if c.transition_s > 0.1]
        tempo_varied = len(set(round(c.transition_s, 2) for c in gradual_trans)) >= 3 if gradual_trans else False
        musical_alignment_score = (
            None
            if beat_align_ratio is None
            else min(
                100.0,
                max(
                    0.0,
                    beat_align_ratio * 72.0
                    + (18.0 if tempo_varied else 8.0)
                    + (10.0 if len(major_cues) >= 6 else 4.0)
                    - wasted_impacts * 18.0,
                ),
            )
        )
        if wasted_impacts > 0:
            warnings.append(f"{wasted_impacts} blackout impact(s) fired into low-energy passages.")
        elif beat_align_ratio is not None and beat_align_ratio >= 0.85:
            strengths.append(f"{beat_align_ratio * 100:.0f}% of major structural cues locked tightly to musical beats.")

        # ---------------------------------------------------------------
        # AXIS 3: Spatial & Multi-Fixture Choreography
        # ---------------------------------------------------------------
        seg_base_cues = [c for c in base_cues if any(t.segment_groups for t in c.devices.values())]
        seg_ratio = len(seg_base_cues) / max(1, len(base_cues))
        seg_pts = min(35.0, seg_ratio * 42.0)

        effect_types = set(c.effect_config.type for c in overlay_cues if c.effect_config is not None)
        spatial_features = 0
        if "riser" in effect_types:
            spatial_features += 1
        if "pulse" in effect_types:
            spatial_features += 1
        if "cascade" in effect_types:
            spatial_features += 1
        if any(c.effect_config and c.effect_config.params.get("dip_mode") == "ember_pinch" for c in overlay_cues):
            spatial_features += 1
        if any(c.effect_config and c.effect_config.params.get("spatial_shape", "full") != "full" for c in overlay_cues):
            spatial_features += 1
        if any(
            c.effect_config
            and c.effect_config.type == "twinkle"
            and c.effect_config.params.get("strip_mode") == "twinkle"
            for c in overlay_cues
        ):
            spatial_features += 1
        spatial_fx_pts = min(40.0, spatial_features * 8.0)

        targeted_subsets = set(tuple(sorted(_effect_devices(c.effect_config))) for c in overlay_cues if c.effect_config)
        subset_pts = min(25.0, len(targeted_subsets) * 7.5)

        spatial_choreography_score = min(100.0, seg_pts + spatial_fx_pts + subset_pts)
        if seg_ratio >= 0.50 and spatial_features >= 3:
            strengths.append(
                f"Sculpted 3-zone segment gradients on {seg_ratio * 100:.0f}% of base cues + {spatial_features} advanced spatial effect modes."
            )

        # ---------------------------------------------------------------
        # AXIS 4: Color Story & Perceptual Craft
        # ---------------------------------------------------------------
        pair_des: List[float] = []
        for idx in range(len(sample_ts)):
            c6 = col_samples["h6076"][idx]
            c1 = col_samples["h617a"][idx]
            cz = col_samples["zengge"][idx]
            pair_des.append((oklab_distance(c6, c1) + oklab_distance(c6, cz) + oklab_distance(c1, cz)) / 3.0)
        mean_de = float(np.mean(pair_des)) if pair_des else 0.0
        sep_pts = min(50.0, (min(mean_de, 0.24) / 0.20) * 50.0)

        distinct_hero_cols = []
        for c in col_samples["h6076"]:
            if not any(oklab_distance(c, prev) < 0.08 for prev in distinct_hero_cols):
                distinct_hero_cols.append(c)
        variety_pts = min(35.0, (len(distinct_hero_cols) / 6.0) * 35.0)

        raw_white_impacts = sum(
            1
            for c in overlay_cues
            if c.effect_config
            and c.effect_config.type == EFFECT_IMPACT
            and tuple(c.effect_config.params.get("impact_color", (0, 0, 0))) == (255, 255, 255)
        )
        tint_pts = 15.0 if raw_white_impacts <= 1 else max(0.0, 15.0 - (raw_white_impacts - 1) * 5.0)
        color_craft_score = min(100.0, sep_pts + variety_pts + tint_pts)

        # ---------------------------------------------------------------
        # AXIS 5: Expressive Pacing & Non-Clobbering Flow
        # ---------------------------------------------------------------
        vocab_pts = min(30.0, len(effect_types) * 5.5)

        collisions = 0
        for i_o in range(len(overlay_cues)):
            a = overlay_cues[i_o]
            assert a.effect_config is not None
            a_end = a.time_s + a.effect_config.duration
            a_devs = set(_effect_devices(a.effect_config))
            for j_o in range(i_o + 1, len(overlay_cues)):
                b = overlay_cues[j_o]
                assert b.effect_config is not None
                if b.time_s >= a_end - 0.04:
                    break
                if a_devs.intersection(_effect_devices(b.effect_config)):
                    collisions += 1

        breath_clobbers = 0
        for i_b in range(1, len(base_cues)):
            cur = base_cues[i_b]
            prev = base_cues[i_b - 1]
            if (
                cur.is_subtle_movement
                and prev.cue_type in ("scene_drop", "scene_transition", "scene")
                and (cur.time_s - prev.time_s) <= 7.0
            ):
                for d in ALL_DEVICES:
                    t_cur = cur.devices.get(d)
                    t_prev = prev.devices.get(d)
                    if t_cur and t_prev and t_cur.brightness is not None and t_prev.brightness is not None:
                        if abs(t_cur.brightness - t_prev.brightness) >= 14:
                            breath_clobbers += 1
                            break

        cue_times = [c.time_s for c in cues] + [dur]
        max_gap = max((cue_times[k + 1] - cue_times[k] for k in range(len(cue_times) - 1)), default=dur)
        gap_pts = 25.0 if max_gap <= 14.0 else max(0.0, 25.0 - (max_gap - 14.0) * 1.5)

        clean_flow_pts = max(0.0, 45.0 - collisions * 8.0 - breath_clobbers * 12.0)
        expressive_pacing_score = min(100.0, vocab_pts + gap_pts + clean_flow_pts)
        if collisions > 0:
            warnings.append(f"Detected {collisions} same-device overlay collision(s).")
        if breath_clobbers > 0:
            warnings.append(f"Detected {breath_clobbers} breathing clobber event(s) reverting recent scene lifts.")

        # ---------------------------------------------------------------
        # AXIS 6: Hardware / BLE & Cache Cleanliness
        # ---------------------------------------------------------------
        t0_ok = any(
            not c.is_overlay
            and c.time_s <= 0.05
            and all(
                d in c.devices and c.devices[d].color is not None and c.devices[d].brightness is not None
                for d in ALL_DEVICES
            )
            for c in base_cues
        )
        preview_budget_ok = len(cues) <= 2048

        seg_valid = True
        for c in base_cues:
            for d, tgt in c.devices.items():
                if tgt.segment_groups:
                    if len(tgt.segment_groups) > 3:
                        seg_valid = False
                    seen = 0
                    for _, m in tgt.segment_groups:
                        if m & seen:
                            seg_valid = False
                        seen |= m

        payload_kb = len(json.dumps(timeline.to_dict(), separators=(",", ":"))) / 1024.0
        size_pts = (
            30.0
            if payload_kb <= 45.0
            else (20.0 if payload_kb <= 90.0 else max(0.0, 15.0 - (payload_kb - 90.0) * 0.08))
        )

        hardware_cleanliness_score = (
            (25.0 if t0_ok else 0.0) + (20.0 if preview_budget_ok else 0.0) + (25.0 if seg_valid else 0.0) + size_pts
        )
        if payload_kb > 90.0:
            warnings.append(f"Large serialized timeline ({payload_kb:.1f} KB) risks Autopilot cache churn.")

        overall = (
            0.20 * dynamic_arc_score
            + 0.18 * (musical_alignment_score or 0.0)
            + 0.18 * spatial_choreography_score
            + 0.16 * color_craft_score
            + 0.16 * expressive_pacing_score
            + 0.12 * hardware_cleanliness_score
        )

        if musical_alignment_score is None:
            # Renormalize the remaining axes when no alignment was measured.
            overall /= 0.82

        metrics = {
            "total_cues": len(cues),
            "base_cues": len(base_cues),
            "overlay_cues": len(overlay_cues),
            "effect_types": sorted(effect_types),
            "brightness_p10_p95": [round(bri_p10, 1), round(bri_p95, 1)],
            "brightness_range": round(bri_range, 1),
            "mean_fixture_brightness_spread": round(mean_neg_space, 1),
            "beat_alignment_cues_checked": checked,
            "beat_alignment_pct": None if beat_align_ratio is None else round(beat_align_ratio * 100.0, 1),
            "segment_sculpted_base_pct": round(seg_ratio * 100.0, 1),
            "mean_oklab_fixture_separation": round(mean_de, 3),
            "distinct_hero_colors": len(distinct_hero_cols),
            "overlay_collisions": collisions,
            "breathing_clobbers": breath_clobbers,
            "wasted_blackout_impacts": wasted_impacts,
            "max_cue_gap_s": round(max_gap, 2),
            "serialized_kb": round(payload_kb, 1),
        }

        return ShowQualityScorecard(
            overall_score=overall,
            dynamic_arc_score=dynamic_arc_score,
            musical_alignment_score=musical_alignment_score,
            spatial_choreography_score=spatial_choreography_score,
            color_craft_score=color_craft_score,
            expressive_pacing_score=expressive_pacing_score,
            hardware_cleanliness_score=hardware_cleanliness_score,
            metrics=metrics,
            strengths=strengths,
            warnings=warnings,
        )

    @staticmethod
    def _bar_intensity_at(score: SongMusicalMap, t: float) -> Optional[float]:
        # Match the bar that `t` lands INTO (not the preceding bar ending at `t`!)
        for b in score.bars:
            if b.start_s - 0.08 <= t < b.end_s - 0.08:
                return b.composite_intensity
        if score.bars and abs(t - score.bars[-1].end_s) <= 0.25:
            return score.bars[-1].composite_intensity
        return None
