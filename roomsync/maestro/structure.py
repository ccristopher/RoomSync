"""
roomsync.maestro.structure
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Bar-Synchronous Multi-Feature Structural Segmentation, Harmonic/Timbral Theme
Discovery, Global Functional Role Inference, and Concert Dramaturgy Planning.

Instead of greedy local RMS heuristics that mislabel Verse 1 as a Drop or waste
the song Climax on Verse 2, this engine views the ENTIRE song holistically on
its musical bar grid:
  1. Multi-scale Foote checkerboard novelty on Harmonic (chroma) + Timbral (mel)
     self-similarity matrices fused with perceptual dB/brightness/bass cliffs.
  2. Automatic buildup ramp carving immediately preceding major arrivals and
     outro tail detection at song resolution.
  3. Cross-song Theme clustering (Theme A, Theme B, Theme C...) tracking
     exact occurrence counts and dynamic reprise ratios.
  4. Global functional role inference (intro, verse, buildup, chorus,
     post_chorus, breakdown, bridge, solo, climax, outro) with a single earned
     song Climax reserved for the true peak emotional apex.
  5. Act-by-Act Dramaturgy Plan assigning brightness headroom ceilings,
     negative-space fixture allocation, kinetic energy budgets, and Color
     Chapters across the entire narrative arc.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import scipy.signal

from roomsync.maestro.analyzer import BarFrame, SongMusicalMap

# Functional section roles
ROLE_INTRO = "intro"
ROLE_VERSE = "verse"
ROLE_BUILDUP = "buildup"
ROLE_CHORUS = "chorus"
ROLE_POST_CHORUS = "post_chorus"
ROLE_BREAKDOWN = "breakdown"
ROLE_BRIDGE = "bridge"
ROLE_SOLO = "solo"
ROLE_CLIMAX = "climax"
ROLE_OUTRO = "outro"

# Color chapters (mapped by ColorStoryEngine)
CHAPTER_OPENING = "opening"
CHAPTER_VERSE = "verse"
CHAPTER_TENSION = "tension"
CHAPTER_CHORUS = "chorus"
CHAPTER_CONTRAST = "contrast"
CHAPTER_CLIMAX = "climax"
CHAPTER_OUTRO = "outro"


@dataclass
class MusicalSection:
    """A structurally meaningful song section with global role & dramaturgy."""

    index: int
    start_bar: int
    end_bar: int  # exclusive
    start_s: float
    end_s: float
    duration_s: float
    role: str  # intro, verse, buildup, chorus, breakdown, bridge, solo, climax, outro
    theme_id: str  # "Theme A", "Theme B", "Unique", etc.
    theme_occurrence: int  # 1, 2, ... (0 if unique)
    is_harmonic_reprise: bool
    relative_energy_ratio: float
    # Aggregate musical descriptors
    mean_intensity: float
    mean_energy_db: float
    mean_brightness: float
    mean_bass_drive: float
    mean_fullness: float
    mean_groove: float
    mean_harmonic_tension: float
    intensity_slope: float  # positive = rising, negative = falling
    boundary_sharpness: float  # [0..1] how abrupt the entrance is (0=gradual, 1=cliff)
    # Dramaturgy directives
    act: int  # 1..6 narrative act
    color_chapter: str  # opening, verse, tension, chorus, contrast, climax, outro
    brightness_ceiling: int  # 15..100 strict headroom cap for dynamic arc
    brightness_floor: int  # 8..90
    negative_space_mode: str  # "solo_lamp", "recessed_strip", "dark_backdrop", "balanced", "full_room"
    kinetic_level: float  # 0.0 (stillness) .. 1.0 (full motion)
    label: str
    description: str
    rationale: str = ""

    @property
    def num_bars(self) -> int:
        return max(1, self.end_bar - self.start_bar)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "start_s": round(self.start_s, 3),
            "end_s": round(self.end_s, 3),
            "duration_s": round(self.duration_s, 2),
            "bars": self.num_bars,
            "role": self.role,
            "theme_id": self.theme_id,
            "theme_occurrence": self.theme_occurrence,
            "act": self.act,
            "color_chapter": self.color_chapter,
            "brightness_ceiling": self.brightness_ceiling,
            "negative_space_mode": self.negative_space_mode,
            "kinetic_level": round(self.kinetic_level, 2),
            "mean_intensity": round(self.mean_intensity, 3),
            "label": self.label,
        }


@dataclass
class SongStructurePlan:
    """Complete structural and dramaturgical blueprint for the song."""

    sections: List[MusicalSection]
    themes: Dict[str, List[int]]  # theme_id -> list of section indices
    climax_section_index: Optional[int]
    novelty_curve: np.ndarray
    harmonic_ssm: np.ndarray
    timbral_ssm: np.ndarray
    summary_notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _checkerboard_novelty(ssm: np.ndarray, half_width: int) -> np.ndarray:
    m = ssm.shape[0]
    if m < 2 * half_width + 1 or half_width < 1:
        return np.zeros(m, dtype=np.float64)
    L = half_width
    coords = np.arange(-L, L, dtype=np.float64) + 0.5
    X, Y = np.meshgrid(coords, coords)
    sign = np.sign(X * Y)
    sigma = max(1.0, L * 0.6)
    gauss = np.exp(-(X * X + Y * Y) / (2.0 * sigma * sigma))
    kernel = sign * gauss
    norm = float(np.sum(np.abs(kernel)))
    if norm > 1e-9:
        kernel /= norm
    nov = np.zeros(m, dtype=np.float64)
    for k in range(L, m - L + 1):
        sub = ssm[k - L : k + L, k - L : k + L]
        nov[k] = max(0.0, float(np.sum(sub * kernel)))
    mx = float(np.max(nov))
    if mx > 1e-9:
        nov /= mx
    return nov


def _hellinger(a: np.ndarray, b: np.ndarray) -> float:
    pa = np.maximum(0.0, a)
    pb = np.maximum(0.0, b)
    sa, sb = float(pa.sum()), float(pb.sum())
    if sa <= 1e-9 or sb <= 1e-9:
        return 0.0
    return float(np.linalg.norm(np.sqrt(pa / sa) - np.sqrt(pb / sb)) / math.sqrt(2.0))


def _sequence_chroma_sim(bars_a: List[BarFrame], bars_b: List[BarFrame]) -> float:
    if not bars_a or not bars_b:
        return 0.0
    ca = np.stack([b.mean_chroma for b in bars_a], axis=0)
    cb = np.stack([b.mean_chroma for b in bars_b], axis=0)
    if float(np.linalg.norm(ca)) < 1e-6 or float(np.linalg.norm(cb)) < 1e-6:
        return 0.0
    # Compare both mean harmonic profile and sequence alignment (resampled to common length)
    ma = ca.mean(axis=0)
    mb = cb.mean(axis=0)
    ma /= np.linalg.norm(ma) + 1e-9
    mb /= np.linalg.norm(mb) + 1e-9
    mean_sim = float(np.clip(np.dot(ma, mb), 0.0, 1.0))

    L = min(len(ca), len(cb), 12)
    idx_a = np.linspace(0, len(ca) - 1, L)
    idx_b = np.linspace(0, len(cb) - 1, L)
    ra = np.stack([np.interp(idx_a, np.arange(len(ca)), ca[:, d]) for d in range(12)], axis=1)
    rb = np.stack([np.interp(idx_b, np.arange(len(cb)), cb[:, d]) for d in range(12)], axis=1)
    ra /= np.linalg.norm(ra, axis=1, keepdims=True) + 1e-9
    rb /= np.linalg.norm(rb, axis=1, keepdims=True) + 1e-9
    seq_sim = float(np.clip(np.mean(np.sum(ra * rb, axis=1)), 0.0, 1.0))
    return 0.50 * mean_sim + 0.50 * seq_sim


# ---------------------------------------------------------------------------
# Structural Segmentation & Dramaturgy Planner
# ---------------------------------------------------------------------------


class StructureDramaturgyPlanner:
    """
    Segments a SongMusicalMap into musically coherent sections, clusters
    harmonic/timbral themes, infers global functional roles, and constructs
    an Act-by-Act Dramaturgy Plan.
    """

    def plan(self, score: SongMusicalMap) -> SongStructurePlan:
        bars = score.bars
        m = len(bars)
        if m == 0:
            return SongStructurePlan([], {}, None, np.zeros(0), np.zeros((0, 0)), np.zeros((0, 0)))

        if m <= 3:
            # Very short clip: single atmospheric section
            sec = self._build_raw_section(0, 0, m, bars, score)
            sec.role = ROLE_VERSE
            sec.act = 2
            sec.color_chapter = CHAPTER_VERSE
            sec.brightness_ceiling = 70
            sec.brightness_floor = 30
            sec.label = "1. Musical Passage"
            sec.description = "Continuous short musical passage"
            return SongStructurePlan([sec], {}, None, np.zeros(m), np.eye(m), np.eye(m))

        # 1. Build Bar-Synchronous Self-Similarity Matrices & Novelty Curves
        chroma_m = np.stack([b.mean_chroma for b in bars], axis=0)
        mel_m = np.stack([b.mean_mel for b in bars], axis=0)
        int_v = np.array([b.composite_intensity for b in bars], dtype=np.float64)
        edb_v = np.array([b.energy_db_norm for b in bars], dtype=np.float64)
        bri_v = np.array([b.brightness_norm for b in bars], dtype=np.float64)
        bas_v = np.array([b.bass_drive_norm for b in bars], dtype=np.float64)

        harm_ssm = np.clip(chroma_m @ chroma_m.T, 0.0, 1.0)
        timb_ssm = np.clip(mel_m @ mel_m.T, 0.0, 1.0)

        has_harm = float(np.sum(chroma_m * chroma_m)) > 0.5
        nov_harm_2 = _checkerboard_novelty(harm_ssm, 2) if has_harm else np.zeros(m)
        nov_harm_4 = _checkerboard_novelty(harm_ssm, 4) if (has_harm and m >= 9) else nov_harm_2
        nov_timb_2 = _checkerboard_novelty(timb_ssm, 2)
        nov_timb_4 = _checkerboard_novelty(timb_ssm, 4) if m >= 9 else nov_timb_2

        # Local step-change vectors across 1-bar and 2-bar windows
        step_score = np.zeros(m, dtype=np.float64)
        sharpness_v = np.zeros(m, dtype=np.float64)
        delta_int_v = np.zeros(m, dtype=np.float64)
        delta_edb_v = np.zeros(m, dtype=np.float64)

        for k in range(1, m):
            w = min(2, k, m - k)
            pre_i = float(np.mean(int_v[k - w : k]))
            post_i = float(np.mean(int_v[k : k + w]))
            pre_e = float(np.mean(edb_v[k - w : k]))
            post_e = float(np.mean(edb_v[k : k + w]))
            pre_b = float(np.mean(bri_v[k - w : k]))
            post_b = float(np.mean(bri_v[k : k + w]))
            pre_ba = float(np.mean(bas_v[k - w : k]))
            post_ba = float(np.mean(bas_v[k : k + w]))

            # Immediate 1-bar cliff catches razor-sharp drum/guitar/outro cuts
            imm_i = abs(int_v[k] - int_v[k - 1])
            imm_e = abs(edb_v[k] - edb_v[k - 1])
            imm_b = abs(bri_v[k] - bri_v[k - 1])
            imm_mel = _hellinger(mel_m[k - 1], mel_m[k])
            win_mel = _hellinger(mel_m[k - w : k].mean(axis=0), mel_m[k : k + w].mean(axis=0))

            d_int = post_i - pre_i
            d_edb = post_e - pre_e
            delta_int_v[k] = d_int
            delta_edb_v[k] = d_edb

            step_mag = (
                0.32 * max(abs(d_int), 0.85 * imm_i)
                + 0.28 * max(abs(d_edb), 0.85 * imm_e)
                + 0.22 * max(abs(post_b - pre_b), 0.85 * imm_b)
                + 0.18 * max(abs(post_ba - pre_ba), win_mel, 0.80 * imm_mel)
            )
            step_score[k] = step_mag
            sharpness_v[k] = float(np.clip(0.50 * imm_i + 0.35 * imm_e + 0.30 * imm_mel, 0.0, 1.0))

        step_norm = step_score / max(1e-6, float(np.max(step_score))) if np.max(step_score) > 0 else step_score

        # Fuse structural novelty: acoustic cliffs + timbral shifts + harmonic transitions
        if has_harm:
            combined_nov = (
                0.42 * step_norm
                + 0.24 * (0.55 * nov_timb_2 + 0.45 * nov_timb_4)
                + 0.34 * (0.45 * nov_harm_2 + 0.55 * nov_harm_4)
            )
        else:
            combined_nov = 0.62 * step_norm + 0.38 * (0.55 * nov_timb_2 + 0.45 * nov_timb_4)

        # 2. Pick Structurally Grounded Bar Boundaries
        boundaries = self._select_bar_boundaries(
            m=m,
            bars=bars,
            combined_nov=combined_nov,
            step_score=step_score,
            delta_int_v=delta_int_v,
            delta_edb_v=delta_edb_v,
            int_v=int_v,
            edb_v=edb_v,
            bri_v=bri_v,
            bar_period_s=score.grid.bar_period_s,
            duration_s=score.duration_s,
        )

        # 3. Carve Explicit Buildups Before Major Upward Arrivals & Trailing Outros
        boundaries, carved_buildup_bars, carved_outro_bar = self._carve_buildups_and_outro(
            boundaries=boundaries,
            bars=bars,
            int_v=int_v,
            edb_v=edb_v,
            bri_v=bri_v,
            duration_s=score.duration_s,
        )

        # 4. Build Raw Section Objects
        raw_sections: List[MusicalSection] = []
        for s_idx in range(len(boundaries) - 1):
            b0, b1 = boundaries[s_idx], boundaries[s_idx + 1]
            if b1 <= b0:
                continue
            sec = self._build_raw_section(len(raw_sections), b0, b1, bars, score)
            sec.boundary_sharpness = float(sharpness_v[b0]) if b0 < len(sharpness_v) else 0.0
            raw_sections.append(sec)

        # 5. Refine Acoustic Entrance Timestamps (for dramatic non-downbeat entries only)
        self._refine_boundary_times(raw_sections, score)

        # 6. Cluster Recurring Harmonic Themes
        themes = self._cluster_themes(raw_sections, bars)

        # 7. Global Functional Role Inference + Single Earned Song Climax
        raw_sections, climax_idx, notes = self._assign_functional_roles(
            sections=raw_sections,
            carved_buildup_bars=carved_buildup_bars,
            carved_outro_bar=carved_outro_bar,
            score=score,
            themes=themes,
        )
        # Re-sync themes mapping after any adjacent-chorus coalescing
        themes = self._cluster_themes(raw_sections, bars)

        # 8. Compose Global Dramaturgy Arc (Acts I-VI, Headroom, Negative Space, Color Chapters)
        self._assign_dramaturgy(raw_sections, climax_idx, score)

        return SongStructurePlan(
            sections=raw_sections,
            themes=themes,
            climax_section_index=climax_idx,
            novelty_curve=combined_nov,
            harmonic_ssm=harm_ssm,
            timbral_ssm=timb_ssm,
            summary_notes=notes,
        )

    # -----------------------------------------------------------------------
    # Boundary Selection
    # -----------------------------------------------------------------------

    @staticmethod
    def _select_bar_boundaries(
        m: int,
        bars: List[BarFrame],
        combined_nov: np.ndarray,
        step_score: np.ndarray,
        delta_int_v: np.ndarray,
        delta_edb_v: np.ndarray,
        int_v: np.ndarray,
        edb_v: np.ndarray,
        bri_v: np.ndarray,
        bar_period_s: float,
        duration_s: float,
    ) -> List[int]:
        # Target minimum spacing ~ 3-4 bars (~6-8s), allowing tighter 2-bar cliffs on dramatic jumps/drops
        min_bars_regular = max(2, int(round(6.5 / max(0.8, bar_period_s))))
        min_bars_cliff = max(2, int(round(4.0 / max(0.8, bar_period_s))))

        # Collect candidate boundary bars with scores
        candidates: List[Tuple[float, int, bool]] = []  # (score, bar_idx, is_cliff)

        # (a) Sharp energy/intensity/brightness cliffs (catches intros, drops, breakdowns, outros!)
        for k in range(1, m - 1):
            is_sharp_jump = (
                abs(delta_int_v[k]) >= 0.16
                or abs(delta_edb_v[k]) >= 0.20
                or abs(int_v[k] - int_v[k - 1]) >= 0.22
                or abs(edb_v[k] - edb_v[k - 1]) >= 0.26
                or abs(bri_v[k] - bri_v[k - 1]) >= 0.28
            )
            # Local maximum of step_score in +-1 bar neighborhood
            local_max = step_score[k] >= step_score[k - 1] and step_score[k] >= step_score[min(m - 1, k + 1)]
            if is_sharp_jump and local_max and step_score[k] >= 0.14:
                candidates.append((float(step_score[k] * 2.2 + combined_nov[k]), k, True))

        # (b) Multi-scale structural novelty peaks (catches vocal entries, guitar solos, bridges)
        peaks, props = scipy.signal.find_peaks(
            combined_nov,
            distance=max(2, min_bars_cliff),
            prominence=0.14,
            height=0.26,
        )
        proms = props.get("prominences", np.zeros(len(peaks)))
        for pk, pr in zip(peaks, proms):
            k = int(pk)
            if 1 <= k < m - 1:
                candidates.append((float(combined_nov[k] + 0.8 * pr), k, False))

        # Greedy selection by highest structural priority while enforcing musical spacing
        candidates.sort(key=lambda item: item[0], reverse=True)
        selected: List[int] = [0, m]

        for sc, k, is_cliff in candidates:
            # Protect extreme start/end slivers unless genuine intro/outro cliff
            t_k = bars[k].start_s
            if t_k < 2.2 or (duration_s - t_k) < 2.0:
                # Allow trailing outro cliff if it plunges sharply right near the end
                is_outro_plunge = (duration_s - t_k) >= 1.2 and (edb_v[k] - edb_v[k - 1]) <= -0.35
                if not is_outro_plunge:
                    continue

            req_dist = min_bars_cliff if is_cliff else min_bars_regular
            if all(abs(k - ex) >= req_dist for ex in selected):
                selected.append(k)

        selected.sort()

        # (c) Submerged long-span recovery: if any span exceeds ~23s, split at best internal harmonic/timbral peak
        max_span_s = 23.0
        changed = True
        while changed:
            changed = False
            for idx in range(len(selected) - 1):
                b0, b1 = selected[idx], selected[idx + 1]
                span_s = bars[b1 - 1].end_s - bars[b0].start_s
                if span_s >= max_span_s and (b1 - b0) >= 2 * min_bars_regular:
                    margin = max(min_bars_cliff, (b1 - b0) // 4)
                    sub_nov = combined_nov[b0 + margin : b1 - margin]
                    if len(sub_nov) > 0:
                        rel_best = int(np.argmax(sub_nov))
                        if float(sub_nov[rel_best]) >= 0.16:
                            selected.append(b0 + margin + rel_best)
                            selected.sort()
                            changed = True
                            break

        return selected

    @staticmethod
    def _carve_buildups_and_outro(
        boundaries: List[int],
        bars: List[BarFrame],
        int_v: np.ndarray,
        edb_v: np.ndarray,
        bri_v: np.ndarray,
        duration_s: float,
    ) -> Tuple[List[int], set[int], Optional[int]]:
        m = len(bars)
        result = list(boundaries)
        buildup_starts: set[int] = set()
        outro_bar: Optional[int] = None

        p60_int = float(np.percentile(int_v, 60.0)) if len(int_v) else 0.5

        # 1a. Carve buildup ramps directly ahead of major upward arrivals
        snapshot = list(boundaries)
        for idx in range(1, len(snapshot) - 1):
            b_arr = snapshot[idx]
            b_prev = snapshot[idx - 1]
            span = b_arr - b_prev
            if span < 3:
                continue

            post_w = min(4, m - b_arr)
            post_int = float(np.mean(int_v[b_arr : b_arr + post_w]))
            pre_early = float(np.mean(int_v[b_prev : max(b_prev + 1, b_arr - min(2, span - 1))]))

            # Look for an arrival into upper energy from a lower section
            if post_int >= max(0.55, p60_int) and (post_int - pre_early) >= 0.14:
                best_buildup_start = None
                for ramp_bars in (2, 3, 1, 4):
                    if b_arr - ramp_bars <= b_prev:
                        continue
                    bs = b_arr - ramp_bars
                    ramp_dur = bars[b_arr - 1].end_s - bars[bs].start_s
                    if not (1.6 <= ramp_dur <= 8.5):
                        continue
                    start_e = float(int_v[bs])
                    ramp_mean = float(np.mean(int_v[bs:b_arr]))
                    prev_e = float(np.mean(int_v[max(b_prev, bs - 2) : bs])) if bs > b_prev else start_e
                    # Require genuine upward trajectory into post_int (never carve a flat plateau!)
                    rises_into_post = (post_int > ramp_mean + 0.03) or (
                        float(np.mean(bri_v[b_arr : b_arr + post_w])) > float(np.mean(bri_v[bs:b_arr])) + 0.08
                    )
                    gain = post_int - min(start_e, prev_e)
                    if (
                        rises_into_post
                        and gain >= 0.14
                        and (int_v[b_arr - 1] >= start_e - 0.04 or bri_v[b_arr - 1] > bri_v[bs])
                    ):
                        rem_dur = bars[bs - 1].end_s - bars[b_prev].start_s
                        if rem_dur >= 3.5:
                            best_buildup_start = bs
                            break
                if best_buildup_start is not None and best_buildup_start not in result:
                    result.append(best_buildup_start)
                    buildup_starts.add(best_buildup_start)

        result.sort()

        # 1b. Split pre-chorus drum/guitar ramps absorbed into the head of a chorus
        snap2 = list(result)
        for idx in range(1, len(snap2) - 1):
            b0, b1 = snap2[idx], snap2[idx + 1]
            span = b1 - b0
            if span < 5:
                continue
            for head_bars in (2, 3):
                if b0 + head_bars + 3 > b1:
                    continue
                head_dur = bars[b0 + head_bars - 1].end_s - bars[b0].start_s
                if not (2.0 <= head_dur <= 6.5):
                    continue
                head_bri = float(np.mean(bri_v[b0 : b0 + head_bars]))
                body_bri = float(np.mean(bri_v[b0 + head_bars : min(b1, b0 + head_bars + 6)]))
                head_int = float(np.mean(int_v[b0 : b0 + head_bars]))
                body_int = float(np.mean(int_v[b0 + head_bars : min(b1, b0 + head_bars + 6)]))
                if (body_bri - head_bri >= 0.12 and body_int >= head_int + 0.03) or (body_int - head_int >= 0.12):
                    split_bar = b0 + head_bars
                    if split_bar not in result:
                        result.append(split_bar)
                        buildup_starts.add(b0)
                    break

        result.sort()

        # 2. Detect explicit trailing outro decay (last 1..4 bars dropping off at song end)
        if m >= 6 and duration_s >= 30.0:
            last_bound = result[-2] if len(result) >= 2 else 0
            # Scan backwards from final bar for where energy/intensity plunges into outro tail
            song_hi = float(np.percentile(edb_v, 75.0))
            tail_bar = None
            for k in range(m - 1, max(last_bound, m - 6), -1):
                tail_dur = duration_s - bars[k].start_s
                if tail_dur < 1.5 or tail_dur > 18.0:
                    continue
                tail_e = float(np.mean(edb_v[k:m]))
                pre_e = float(np.mean(edb_v[max(0, k - 3) : k]))
                if pre_e >= song_hi * 0.65 and tail_e <= pre_e * 0.62 and (pre_e - tail_e) >= 0.22:
                    tail_bar = k
            if tail_bar is not None:
                if all(abs(tail_bar - b) >= 1 for b in result):
                    if bars[tail_bar].start_s - bars[last_bound].start_s >= 3.0:
                        result.append(tail_bar)
                        result.sort()
                        outro_bar = tail_bar
                else:
                    # Existing boundary already marks the outro!
                    nearest = min(result[:-1], key=lambda b: abs(b - tail_bar))
                    if abs(nearest - tail_bar) <= 1 and nearest > 0:
                        outro_bar = nearest

        return result, buildup_starts, outro_bar

    @staticmethod
    def _build_raw_section(
        sec_idx: int,
        b0: int,
        b1: int,
        bars: List[BarFrame],
        score: SongMusicalMap,
    ) -> MusicalSection:
        sub = bars[b0:b1]
        t0 = sub[0].start_s
        t1 = sub[-1].end_s if b1 < len(bars) else score.duration_s
        dur = max(0.0, t1 - t0)
        ints = [b.composite_intensity for b in sub]
        slope = float(ints[-1] - ints[0]) if len(ints) >= 2 else 0.0
        return MusicalSection(
            index=sec_idx,
            start_bar=b0,
            end_bar=b1,
            start_s=round(t0, 3),
            end_s=round(t1, 3),
            duration_s=round(dur, 3),
            role=ROLE_VERSE,
            theme_id="Unique",
            theme_occurrence=0,
            is_harmonic_reprise=False,
            relative_energy_ratio=1.0,
            mean_intensity=round(float(np.mean(ints)), 4),
            mean_energy_db=round(float(np.mean([b.energy_db_norm for b in sub])), 4),
            mean_brightness=round(float(np.mean([b.brightness_norm for b in sub])), 4),
            mean_bass_drive=round(float(np.mean([b.bass_drive_norm for b in sub])), 4),
            mean_fullness=round(float(np.mean([b.fullness_norm for b in sub])), 4),
            mean_groove=round(float(np.mean([b.groove_drive_norm for b in sub])), 4),
            mean_harmonic_tension=round(float(np.mean([b.harmonic_tension for b in sub])), 4),
            intensity_slope=round(slope, 4),
            boundary_sharpness=0.5,
            act=1,
            color_chapter=CHAPTER_VERSE,
            brightness_ceiling=65,
            brightness_floor=25,
            negative_space_mode="balanced",
            kinetic_level=0.3,
            label="",
            description="",
        )

    @staticmethod
    def _refine_boundary_times(sections: List[MusicalSection], score: SongMusicalMap) -> None:
        """Keep bar-downbeat lock intact; only align if downbeat grid was rubato/missing."""
        if score.grid.source == "ml_rhythm":
            return  # Beat This! bar downbeats are already metrically exact
        flux = score.spectral_flux_norm
        times = score.times
        if len(times) < 5:
            return
        for i in range(1, len(sections)):
            t = sections[i].start_s
            lo = int(np.searchsorted(times, t - 0.14))
            hi = int(np.searchsorted(times, t + 0.14))
            if hi > lo + 1:
                best = lo + int(np.argmax(flux[lo:hi]))
                if float(flux[best]) >= 0.45:
                    t_new = round(float(times[best]), 3)
                    if t_new > sections[i - 1].start_s + 1.0 and t_new < sections[i].end_s - 0.5:
                        sections[i].start_s = t_new
                        sections[i].duration_s = round(sections[i].end_s - t_new, 3)
                        sections[i - 1].end_s = t_new
                        sections[i - 1].duration_s = round(t_new - sections[i - 1].start_s, 3)

    # -----------------------------------------------------------------------
    # Harmonic + Timbral Theme Clustering
    # -----------------------------------------------------------------------

    @staticmethod
    def _cluster_themes(sections: List[MusicalSection], bars: List[BarFrame]) -> Dict[str, List[int]]:
        theme_names = ["Theme A", "Theme B", "Theme C", "Theme D", "Theme E"]
        next_t = 0
        assigned: set[int] = set()
        themes: Dict[str, List[int]] = {}

        eligible = [s for s in sections if s.duration_s >= 4.0 and s.start_s > 0.5]
        for s_a in eligible:
            if s_a.index in assigned:
                continue
            bars_a = bars[s_a.start_bar : s_a.end_bar]
            group = [s_a]
            for s_b in eligible:
                if s_b.index <= s_a.index or s_b.index in assigned:
                    continue
                if s_b.start_s - s_a.start_s < 8.0:
                    continue
                dur_ratio = max(s_a.duration_s, s_b.duration_s) / max(0.5, min(s_a.duration_s, s_b.duration_s))
                if dur_ratio > 2.4:
                    continue
                bars_b = bars[s_b.start_bar : s_b.end_bar]
                h_sim = _sequence_chroma_sim(bars_a, bars_b)
                # Also compute timbral similarity so DSP-only tracks can still detect recurring choruses
                ma = np.mean([b.mean_mel for b in bars_a], axis=0)
                mb = np.mean([b.mean_mel for b in bars_b], axis=0)
                ma /= np.linalg.norm(ma) + 1e-9
                mb /= np.linalg.norm(mb) + 1e-9
                t_sim = float(np.clip(np.dot(ma, mb), 0.0, 1.0))

                if h_sim > 0.0:
                    matched = h_sim >= 0.84 or (h_sim >= 0.78 and t_sim >= 0.90)
                else:
                    matched = t_sim >= 0.94 and abs(s_a.mean_intensity - s_b.mean_intensity) <= 0.16
                if matched:
                    group.append(s_b)

            if len(group) >= 2 and next_t < len(theme_names):
                t_id = theme_names[next_t]
                next_t += 1
                ex_e = max(0.05, group[0].mean_energy_db)
                themes[t_id] = [g.index for g in group]
                for occ_num, sec in enumerate(group, start=1):
                    sec.theme_id = t_id
                    sec.theme_occurrence = occ_num
                    sec.relative_energy_ratio = round(sec.mean_energy_db / ex_e, 2)
                    if occ_num >= 2 and sec.relative_energy_ratio >= 1.25:
                        sec.is_harmonic_reprise = True
                    assigned.add(sec.index)
        return themes

    # -----------------------------------------------------------------------
    # Global Functional Role Classification & Single Earned Climax
    # -----------------------------------------------------------------------

    @classmethod
    def _assign_functional_roles(
        cls,
        sections: List[MusicalSection],
        carved_buildup_bars: set[int],
        carved_outro_bar: Optional[int],
        score: SongMusicalMap,
        themes: Dict[str, List[int]],
    ) -> Tuple[List[MusicalSection], Optional[int], List[str]]:
        n_sec = len(sections)
        notes: List[str] = []
        if n_sec == 0:
            return sections, None, notes

        dur = max(1.0, score.duration_s)
        ints = np.array([s.mean_intensity for s in sections], dtype=np.float64)
        p30 = float(np.percentile(ints, 30.0))
        p60 = float(np.percentile(ints, 60.0))
        max_int = float(np.max(ints))
        spread = max(0.05, max_int - float(np.min(ints)))

        # Adaptive chorus threshold that works for BOTH high-DR rock/EDM AND compressed pop/indie!
        body_secs = [s for s in sections if 0.08 <= (s.start_s / dur) <= 0.90 and s.duration_s >= 4.0]
        body_ints = [s.mean_intensity for s in body_secs]
        if body_ints:
            body_p55 = float(np.percentile(body_ints, 55.0))
            body_spread = max(0.02, float(np.max(body_ints)) - float(np.min(body_ints)))
        else:
            body_p55, body_spread = p60, spread

        is_compressed_track = score.dna.dynamic_range_db < 11.0 or body_spread < 0.22
        if is_compressed_track:
            # On compressed tracks, rank body sections by combined intensity + spectral brilliance
            body_scores = [
                0.60 * s.mean_intensity + 0.30 * s.mean_brightness + 0.10 * s.mean_fullness for s in body_secs
            ]
            chorus_rank_thresh = float(np.percentile(body_scores, 58.0)) if body_scores else 0.55
            chorus_floor = max(0.46, body_p55)
        else:
            chorus_rank_thresh = 0.0
            chorus_floor = min(0.70, max(0.56, p60 + 0.08 * spread))

        # Identify highest-intensity recurring theme (prime candidate for Chorus family!)
        chorus_theme_id: Optional[str] = None
        best_theme_int = -1.0
        for t_id, idxs in themes.items():
            # Compute top-half intensity + brightness of this theme so a Chorus theme stands out from Verse theme
            t_scores = [0.65 * sections[i].mean_intensity + 0.35 * sections[i].mean_brightness for i in idxs]
            t_mean = float(np.mean(t_scores))
            if (
                float(np.mean([sections[i].mean_intensity for i in idxs])) >= chorus_floor - 0.03
                and t_mean > best_theme_int
            ):
                best_theme_int = t_mean
                chorus_theme_id = t_id

        # Pass 1: Assign base structural roles
        for i, s in enumerate(sections):
            pos_frac = s.start_s / dur
            prev_s = sections[i - 1] if i > 0 else None
            next_s = sections[i + 1] if i + 1 < n_sec else None

            # 1. Explicit Outro
            if (carved_outro_bar is not None and s.start_bar >= carved_outro_bar) or (
                i == n_sec - 1
                and pos_frac >= 0.80
                and (
                    s.mean_energy_db < 0.42
                    or (prev_s is not None and prev_s.mean_intensity - s.mean_intensity >= 0.16)
                    or (s.intensity_slope <= -0.20 and s.duration_s <= 18.0)
                )
            ):
                s.role = ROLE_OUTRO
                s.rationale = (
                    f"Song resolution tail ({s.start_s:.1f}s-{s.end_s:.1f}s, intensity={s.mean_intensity:.2f})"
                )
                continue

            # 2. Explicit Buildup (must genuinely lead UPWARD into a higher/brighter next section!)
            next_is_stronger = (
                next_s is not None
                and next_s.mean_intensity >= max(0.50, chorus_floor - 0.04)
                and (
                    next_s.mean_intensity > s.mean_intensity + 0.04 or next_s.mean_brightness > s.mean_brightness + 0.10
                )
            )
            is_rising_to_peak = next_is_stronger and (
                s.start_bar in carved_buildup_bars or (s.duration_s <= 9.0 and s.intensity_slope >= 0.10)
            )
            if is_rising_to_peak and i > 0:
                s.role = ROLE_BUILDUP
                s.rationale = f"Tension buildup over {s.num_bars} bar(s) leading into {next_s.start_s:.1f}s arrival"
                continue

            # 3. Opening Intro (near beginning and below chorus tier)
            if (i == 0 and (s.mean_intensity < chorus_floor - 0.04 or s.duration_s <= 12.0)) or (
                i == 1
                and prev_s is not None
                and prev_s.role == ROLE_INTRO
                and pos_frac < 0.16
                and s.mean_intensity < chorus_floor - 0.06
            ):
                s.role = ROLE_INTRO
                s.rationale = f"Opening atmosphere establishing song mood (intensity={s.mean_intensity:.2f})"
                continue

            # 4. Breakdown (sharp energy/intensity drop into an exposed calm valley)
            if prev_s is not None and (
                (prev_s.mean_intensity - s.mean_intensity >= 0.18 and s.mean_intensity <= max(0.48, p30 + 0.12))
                or (prev_s.mean_energy_db - s.mean_energy_db >= 0.25 and s.mean_energy_db <= 0.42)
            ):
                s.role = ROLE_BREAKDOWN
                s.rationale = f"Dynamic breakdown plunge ({prev_s.mean_intensity:.2f} -> {s.mean_intensity:.2f})"
                continue

            # 5. Chorus / Drop
            # Guard: a section followed immediately by a Buildup into a brighter/stronger Chorus
            # is an elevated Verse (or Pre-Chorus), NOT a Chorus itself!
            leads_into_buildup = (
                next_s is not None
                and (
                    next_s.start_bar in carved_buildup_bars
                    or (next_s.duration_s <= 8.0 and next_s.intensity_slope >= 0.08)
                )
                and i + 2 < n_sec
                and sections[i + 2].mean_intensity >= s.mean_intensity + 0.08
                and sections[i + 2].mean_brightness >= s.mean_brightness + 0.14
            )
            is_chorus_theme = (
                chorus_theme_id is not None
                and s.theme_id == chorus_theme_id
                and s.mean_intensity >= chorus_floor - 0.04
                and not leads_into_buildup
            )
            s_body_score = 0.60 * s.mean_intensity + 0.30 * s.mean_brightness + 0.10 * s.mean_fullness
            is_high_peak = (
                (
                    (
                        is_compressed_track
                        and s_body_score >= chorus_rank_thresh
                        and s.mean_intensity >= chorus_floor - 0.02
                    )
                    or (not is_compressed_track and s.mean_intensity >= chorus_floor)
                )
                and s.mean_energy_db >= 0.45
                and s.start_s >= 10.0
                and not leads_into_buildup
            )
            # Protect early first verse from being misclassified as a chorus if a much stronger chorus comes later
            if is_high_peak and pos_frac < 0.13 and max_int - s.mean_intensity >= 0.05:
                is_high_peak = False

            if is_chorus_theme or is_high_peak:
                s.role = ROLE_CHORUS
                s.rationale = f"High-intensity chorus/drop (intensity={s.mean_intensity:.2f}, brightness={s.mean_brightness:.2f}, bass={s.mean_bass_drive:.2f})"
                continue

            # 6. Bridge or Melodic Solo (mid-to-late contrasting departure)
            if 0.42 <= pos_frac <= 0.86 and s.theme_id == "Unique" and s.duration_s >= 6.0:
                if s.mean_brightness >= 0.56 and s.mean_energy_db >= 0.50:
                    s.role = ROLE_SOLO
                    s.rationale = f"Melodic/instrumental spotlight passage (brightness={s.mean_brightness:.2f})"
                else:
                    s.role = ROLE_BRIDGE
                    s.rationale = f"Harmonically distinct bridge contrast (tension={s.mean_harmonic_tension:.2f})"
                continue

            # 7. Default storytelling passage: Verse
            s.role = ROLE_VERSE
            s.rationale = f"Storytelling verse/theme passage (intensity={s.mean_intensity:.2f})"

        # Pass 2: Musical form polish (alternation, solos, post-choruses)
        for i, s in enumerate(sections):
            pos_frac = s.start_s / dur
            prev_s = sections[i - 1] if i > 0 else None
            if s.role == ROLE_CHORUS and prev_s is not None and prev_s.role == ROLE_CHORUS:
                if (
                    0.55 <= pos_frac <= 0.82
                    and s.mean_brightness >= prev_s.mean_brightness - 0.04
                    and s.duration_s >= 14.0
                ):
                    s.role = ROLE_SOLO
                    s.rationale = "Extended instrumental solo / spotlight lift following chorus"
                elif s.duration_s <= 14.0 and s.mean_intensity <= prev_s.mean_intensity:
                    s.role = ROLE_POST_CHORUS
                    s.rationale = "Post-chorus instrumental release carrying momentum"
                elif is_compressed_track and s.mean_intensity < prev_s.mean_intensity + 0.02 and pos_frac < 0.68:
                    s.role = ROLE_VERSE
                    s.rationale = "Compressed-track alternating verse contrast between choruses"

        # Guarantee at least one mid-song Chorus before Climax on songs >= 60s when a clear elevated peak exists
        if dur >= 60.0 and sum(1 for s in sections if s.role == ROLE_CHORUS) < 2:
            early_mid = [
                s
                for s in sections
                if s.role == ROLE_VERSE and 0.16 <= (s.start_s / dur) <= 0.65 and s.duration_s >= 5.0
            ]
            if early_mid:
                best_c = max(early_mid, key=lambda x: 0.6 * x.mean_intensity + 0.4 * x.mean_brightness)
                best_c.role = ROLE_CHORUS
                best_c.rationale = f"Primary mid-song chorus lift (intensity={best_c.mean_intensity:.2f}, brightness={best_c.mean_brightness:.2f})"

        # Demote any orphan Buildup that does not actually lead into a Chorus or Solo
        for i, s in enumerate(sections):
            if s.role == ROLE_BUILDUP:
                next_s = sections[i + 1] if i + 1 < len(sections) else None
                if next_s is None or next_s.role not in (ROLE_CHORUS, ROLE_SOLO, ROLE_CLIMAX):
                    pos_frac = s.start_s / dur
                    s.role = ROLE_INTRO if pos_frac < 0.15 else ROLE_VERSE
                    s.rationale = "Reassigned buildup preceding non-chorus passage"

        # Coalesce adjacent identical high-energy Chorus segments (e.g., 4b+10b split within one unified chorus)
        coalesced: List[MusicalSection] = []
        for s in sections:
            if (
                coalesced
                and coalesced[-1].role == ROLE_CHORUS
                and s.role == ROLE_CHORUS
                and abs(coalesced[-1].mean_intensity - s.mean_intensity) <= 0.08
                and (coalesced[-1].duration_s + s.duration_s) <= 32.0
            ):
                merged = cls._build_raw_section(
                    len(coalesced) - 1,
                    coalesced[-1].start_bar,
                    s.end_bar,
                    score.bars,
                    score,
                )
                merged.role = ROLE_CHORUS
                merged.rationale = f"Unified chorus span ({merged.start_s:.1f}s-{merged.end_s:.1f}s, intensity={merged.mean_intensity:.2f})"
                coalesced[-1] = merged
            else:
                s.index = len(coalesced)
                coalesced.append(s)
        sections = coalesced
        n_sec = len(sections)

        # Pass 3: Select THE SINGLE EARNED SONG CLIMAX
        # Strong dramatic preference for late-song arrival (pos_frac in [0.58, 0.92]) with high intensity & contrast!
        climax_idx: Optional[int] = None
        best_climax_score = -1.0
        chorus_candidates = [s for s in sections if s.role in (ROLE_CHORUS, ROLE_SOLO) and s.duration_s >= 4.0]
        if not chorus_candidates:
            chorus_candidates = [
                s for s in sections if s.role not in (ROLE_INTRO, ROLE_OUTRO, ROLE_BREAKDOWN) and s.duration_s >= 4.0
            ]

        for s in chorus_candidates:
            pos_frac = s.start_s / dur
            prev_s = sections[s.index - 1] if s.index > 0 else None
            lift = max(0.0, s.mean_intensity - (prev_s.mean_intensity if prev_s else 0.0))
            buildup_bonus = 0.16 if (prev_s is not None and prev_s.role in (ROLE_BUILDUP, ROLE_BREAKDOWN)) else 0.0
            # Late-song dramatic arc bonus strongly favors the final major chorus (pos_frac 0.58..0.92)
            if 0.58 <= pos_frac <= 0.92:
                arc_bonus = 0.34 + 0.10 * math.sin(math.pi * (pos_frac - 0.58) / 0.34)
            elif 0.42 <= pos_frac < 0.58:
                arc_bonus = 0.10
            else:
                arc_bonus = -0.18

            # Prefer substantial climax passages over tiny 5s tags when a longer full climax exists
            dur_bonus = 0.08 if s.duration_s >= 10.0 else 0.0

            c_score = (
                0.38 * s.mean_intensity
                + 0.22 * s.mean_energy_db
                + 0.16 * s.mean_brightness
                + 0.16 * lift
                + buildup_bonus
                + arc_bonus
                + dur_bonus
            )
            if c_score > best_climax_score:
                best_climax_score = c_score
                climax_idx = s.index

        if climax_idx is not None and sections[climax_idx].mean_intensity >= 0.48:
            sections[climax_idx].role = ROLE_CLIMAX
            sections[climax_idx].rationale = (
                f"Earned peak song climax at {sections[climax_idx].start_s:.1f}s "
                f"(intensity={sections[climax_idx].mean_intensity:.2f}, full headroom unlocked)"
            )
            notes.append(f"Peak Song Climax earned at {sections[climax_idx].start_s:.2f}s (Section {climax_idx + 1})")
        else:
            climax_idx = None

        return sections, climax_idx, notes

    # -----------------------------------------------------------------------
    # Global Dramaturgy Arc (Acts I-VI, Headroom Discipline, Negative Space)
    # -----------------------------------------------------------------------

    @staticmethod
    def _assign_dramaturgy(
        sections: List[MusicalSection],
        climax_idx: Optional[int],
        score: SongMusicalMap,
    ) -> None:
        chorus_seen = 0
        verse_seen = 0
        has_climax = climax_idx is not None
        climax_bar = sections[climax_idx].start_bar if climax_idx is not None else 999999

        for i, s in enumerate(sections):
            r = s.role
            after_climax = has_climax and s.start_bar > climax_bar

            if r == ROLE_INTRO:
                s.act = 1
                s.color_chapter = CHAPTER_OPENING
                # Deep intimate canvas with deliberate negative space!
                s.brightness_floor = 12
                s.brightness_ceiling = 34 if i == 0 else 44
                s.negative_space_mode = "solo_lamp" if (i == 0 and s.mean_energy_db < 0.28) else "recessed_strip"
                s.kinetic_level = 0.12
                s.label = f"{i + 1}. Atmospheric Opening" if i == 0 else f"{i + 1}. Intro Arrangement Lift"
                s.description = "Restrained opening canvas with negative space establishing the song's color world"

            elif r == ROLE_VERSE:
                verse_seen += 1
                s.act = 1 if chorus_seen == 0 else 3
                s.color_chapter = CHAPTER_VERSE
                # Verse 2 / elevated reprise opens slightly brighter than Verse 1
                elev = 10 if (verse_seen >= 2 or s.is_harmonic_reprise) else 0
                base_ceil = int(round(44 + 22 * s.mean_intensity + elev))
                s.brightness_ceiling = max(40, min(72, base_ceil))
                s.brightness_floor = max(18, s.brightness_ceiling - 22)
                s.negative_space_mode = "recessed_strip" if verse_seen == 1 else "balanced"
                s.kinetic_level = round(0.18 + 0.22 * s.mean_groove, 2)
                tag = f" [{s.theme_id} Occ #{s.theme_occurrence}]" if s.theme_occurrence > 0 else ""
                if s.is_harmonic_reprise:
                    s.label = f"{i + 1}. Dynamic Reprise (Verse {verse_seen}){tag}"
                else:
                    s.label = f"{i + 1}. Verse {verse_seen}{tag}"
                s.description = f"Storytelling chapter (Act {s.act}) with cohesive fixture dialogue"

            elif r == ROLE_BUILDUP:
                next_is_climax = i + 1 == climax_idx
                s.act = 5 if next_is_climax else (2 if chorus_seen == 0 else 4)
                s.color_chapter = CHAPTER_TENSION
                s.brightness_floor = 35
                s.brightness_ceiling = 86 if next_is_climax else 78
                s.negative_space_mode = "dark_backdrop" if next_is_climax else "balanced"
                s.kinetic_level = 0.78 if next_is_climax else 0.65
                s.label = f"{i + 1}. Climax Tension Riser" if next_is_climax else f"{i + 1}. Tension Buildup"
                s.description = "Progressive chromatic & vertical buildup converging toward downbeat release"

            elif r == ROLE_CHORUS:
                chorus_seen += 1
                s.act = 2 if chorus_seen == 1 else (5 if after_climax else 3)
                s.color_chapter = CHAPTER_CHORUS
                # Headroom discipline! Reserve 100% strictly for the Climax!
                if has_climax:
                    s.brightness_ceiling = 84 if chorus_seen == 1 else 91
                else:
                    s.brightness_ceiling = 88 if chorus_seen == 1 else 96
                s.brightness_floor = max(62, s.brightness_ceiling - 18)
                s.negative_space_mode = "full_room"
                s.kinetic_level = round(min(0.88, 0.55 + 0.35 * s.mean_groove), 2)
                tag = f" [{s.theme_id} Occ #{s.theme_occurrence}]" if s.theme_occurrence > 0 else ""
                s.label = f"{i + 1}. Chorus {chorus_seen}{tag}"
                s.description = (
                    f"Expansive chorus bloom (ceiling {s.brightness_ceiling}%, reserving peak headroom for climax)"
                )

            elif r == ROLE_POST_CHORUS:
                s.act = 3 if not after_climax else 5
                s.color_chapter = CHAPTER_CHORUS
                s.brightness_ceiling = 78
                s.brightness_floor = 54
                s.negative_space_mode = "balanced"
                s.kinetic_level = 0.50
                s.label = f"{i + 1}. Post-Chorus Release"
                s.description = "Sustained euphoric glide bridging chorus momentum"

            elif r == ROLE_BREAKDOWN:
                s.act = 4
                s.color_chapter = CHAPTER_CONTRAST
                # Dramatic spotlight collapse! Creates breathtaking negative space before the return!
                s.brightness_floor = 10
                s.brightness_ceiling = max(18, min(32, int(round(16 + 24 * s.mean_energy_db))))
                s.negative_space_mode = "solo_lamp"
                s.kinetic_level = 0.14
                s.label = f"{i + 1}. Intimate Breakdown"
                s.description = "Theatrical spotlight collapse into contrasting intimate twilight"

            elif r == ROLE_BRIDGE:
                s.act = 4
                s.color_chapter = CHAPTER_CONTRAST
                s.brightness_floor = 22
                s.brightness_ceiling = max(38, min(68, int(round(36 + 38 * s.mean_intensity))))
                s.negative_space_mode = "dark_backdrop" if s.mean_intensity < 0.55 else "balanced"
                s.kinetic_level = round(0.28 + 0.35 * s.mean_groove, 2)
                s.label = f"{i + 1}. Contrasting Bridge"
                s.description = "Complementary color chapter transporting the room into a new harmonic space"

            elif r == ROLE_SOLO:
                s.act = 4
                s.color_chapter = CHAPTER_CONTRAST
                s.brightness_floor = 52
                s.brightness_ceiling = 88
                s.negative_space_mode = "dark_backdrop"  # Spotlight on H6076 + gliding H617A comet!
                s.kinetic_level = 0.82
                s.label = f"{i + 1}. Melodic Solo Spotlight"
                s.description = "High-contrast spotlight chapter tracking solo brilliance across the room"

            elif r == ROLE_CLIMAX:
                chorus_seen += 1
                s.act = 5
                s.color_chapter = CHAPTER_CLIMAX
                s.brightness_floor = 78
                s.brightness_ceiling = 100  # FULL UNLOCKED APOTHEOSIS!
                s.negative_space_mode = "full_room"
                s.kinetic_level = 0.95
                tag = f" [{s.theme_id} Occ #{s.theme_occurrence}]" if s.theme_occurrence > 0 else ""
                s.label = f"{i + 1}. Song Climax (Peak Chorus){tag}"
                s.description = "Full-spectrum peak apotheosis unlocking 100% dynamic & spatial headroom"

            elif r == ROLE_OUTRO:
                s.act = 6
                s.color_chapter = CHAPTER_OUTRO
                s.brightness_floor = 8
                s.brightness_ceiling = 32
                s.negative_space_mode = "solo_lamp"
                s.kinetic_level = 0.08
                s.label = f"{i + 1}. Curtain Call / Outro"
                s.description = "Staggered theatrical fade-out resolving gracefully to final ember"
