"""
roomsync.maestro.analyzer
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Deep Musical Score Analyzer for RoomSync Maestro (Concert Generator).

Builds a rich, bar-synchronous and frame-accurate Musical Score (`SongMusicalMap`)
from RoomSync's deterministic audio feature profiles:
  - Perceptual log-loudness (dB-aware so quiet acoustic dynamics read clearly)
  - 8-band Mel spectral brightness (centroid) & arrangement fullness (bandwidth)
  - Sub-bass / bass drive & rhythmic groove signature (backbeat vs four-on-the-floor)
  - 12-bin harmonic chroma -> Krumhansl-Schmuckler key/mode estimation, Tonnetz
    harmonic centroid, chord change flux, and local harmonic tension
  - Built-in DSP beat/bar/tempo tracker fallback when Beat This! RhythmProfile
    is unavailable (plus clean leading/trailing bar completion when present)
  - Stop-time pocket / dramatic silence detector
  - Timbre-classified musical hit detector (kick/sub, snare/crash, harmonic stab,
    broadband punch) with metric-position and isolation scoring

Pure NumPy / SciPy / stdlib math. 100% deterministic. Zero network or external
model downloads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import List, Optional, Sequence, Tuple

import numpy as np
import scipy.ndimage
import scipy.signal

from roomsync.audio.feature_recorder import SongFeatureProfile
from roomsync.audio.rich_feature_recorder import PITCH_CLASS_NAMES, RichFeatureProfile
from roomsync.audio.rhythm_analyzer import RhythmProfile

# Krumhansl-Schmuckler pitch-class key profiles (normalized)
_KS_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88], dtype=np.float64)
_KS_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17], dtype=np.float64)
_KS_MAJOR = (_KS_MAJOR - _KS_MAJOR.mean()) / (_KS_MAJOR.std() + 1e-9)
_KS_MINOR = (_KS_MINOR - _KS_MINOR.mean()) / (_KS_MINOR.std() + 1e-9)

# Harte (2006) 6D Tonnetz projection angles (fifths, minor thirds, major thirds)
_PC_IDX = np.arange(12, dtype=np.float64)
_TONNETZ_BASIS = np.stack(
    [
        1.0 * np.sin(_PC_IDX * 7.0 * math.pi / 6.0),
        1.0 * np.cos(_PC_IDX * 7.0 * math.pi / 6.0),
        1.0 * np.sin(_PC_IDX * 3.0 * math.pi / 2.0),
        1.0 * np.cos(_PC_IDX * 3.0 * math.pi / 2.0),
        0.5 * np.sin(_PC_IDX * 2.0 * math.pi / 3.0),
        0.5 * np.cos(_PC_IDX * 2.0 * math.pi / 3.0),
    ],
    axis=1,
)  # shape (12, 6)


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricGrid:
    """Unified beat, downbeat, and bar grid across the full song duration."""

    bpm: float
    beat_period_s: float
    bar_period_s: float
    beats_per_bar: int
    beats: Tuple[float, ...]
    downbeats: Tuple[float, ...]
    source: str  # "ml_rhythm" or "dsp_tracker"
    tempo_stability: float  # 0.0 (rubato) .. 1.0 (locked)

    def nearest_downbeat(self, t: float, max_dist_s: float = 0.25) -> Optional[Tuple[float, float]]:
        if not self.downbeats:
            return None
        arr = np.asarray(self.downbeats, dtype=np.float64)
        idx = int(np.argmin(np.abs(arr - t)))
        val = float(arr[idx])
        delta = val - t
        return (val, delta) if abs(delta) <= max_dist_s else None

    def nearest_beat(self, t: float, max_dist_s: float = 0.12) -> Optional[Tuple[float, float]]:
        if not self.beats:
            return None
        arr = np.asarray(self.beats, dtype=np.float64)
        idx = int(np.argmin(np.abs(arr - t)))
        val = float(arr[idx])
        delta = val - t
        return (val, delta) if abs(delta) <= max_dist_s else None

    def is_near_offbeat(self, t: float, tol_s: float = 0.05) -> bool:
        if len(self.beats) < 2:
            return False
        arr = np.asarray(self.beats, dtype=np.float64)
        idx = int(np.searchsorted(arr, t))
        if idx <= 0 or idx >= len(arr):
            return False
        mid = 0.5 * (arr[idx - 1] + arr[idx])
        return bool(abs(t - mid) <= tol_s)

    def bar_and_beat(self, t: float) -> Tuple[int, int]:
        if not self.downbeats:
            return 0, 0
        arr_db = np.asarray(self.downbeats, dtype=np.float64)
        bar_idx = max(0, int(np.searchsorted(arr_db, t, side="right")) - 1)
        b_start = arr_db[bar_idx]
        b_end = arr_db[bar_idx + 1] if bar_idx + 1 < len(arr_db) else b_start + self.bar_period_s
        bar_beats = [b for b in self.beats if b_start - 0.05 <= b < b_end - 0.05]
        if not bar_beats:
            return bar_idx, 0
        b_idx = int(np.argmin(np.abs(np.asarray(bar_beats) - t)))
        return bar_idx, b_idx


@dataclass
class BarFrame:
    """Comprehensive musical profile for a single musical bar."""

    index: int
    start_s: float
    end_s: float
    duration_s: float
    beats: List[float]
    energy_raw: float
    energy_db_norm: float  # [0..1] perceptual log loudness
    brightness_norm: float  # [0..1] spectral centroid / brilliance
    bass_drive_norm: float  # [0..1] low-end weight & kick drive
    fullness_norm: float  # [0..1] spectral bandwidth / arrangement density
    groove_drive_norm: float  # [0..1] rhythmic pulse strength
    composite_intensity: float  # [0..1] unified perceptual intensity
    onset_density: float  # onsets / second
    backbeat_ratio: float  # [0..1] snare/high backbeat emphasis vs downbeat kick
    harmonic_brightness: float  # [-1..+1] local major vs minor color
    harmonic_tension: float  # [0..1] tonal distance from song tonic
    harmonic_flux: float  # [0..1] chord change rate within bar
    mean_chroma: np.ndarray  # shape (12,) L2 normalized
    mean_mel: np.ndarray  # shape (8,) L2 normalized
    tonnetz: np.ndarray  # shape (6,)
    is_silent: bool = False


@dataclass(frozen=True)
class StopTimePocket:
    """A genuine brief musical silence / breath immediately preceding a strong return."""

    start_s: float
    end_s: float
    duration_s: float
    dip_ratio: float  # min_rms / pre_rms (smaller = deeper pocket)
    return_ratio: float  # post_rms / min_rms (larger = punchier return)
    strength: float  # [0..1] dramatic quality score


@dataclass(frozen=True)
class MusicalHit:
    """A timbre-classified, metrically contextualized rhythmic or harmonic transient."""

    time_s: float
    aligned_time_s: float
    timbre: str  # "kick_sub", "snare_crash", "harmonic_stab", "broadband_hit"
    metric_role: str  # "downbeat", "backbeat", "strong_beat", "offbeat_syncopation", "free"
    prominence: float  # local z-score prominence
    isolation: float  # [0..1] how isolated from surrounding clutter (1 = crisp solo hit)
    significance: float  # combined musical punch score
    energy_norm: float  # [0..1] local loudness context
    bar_index: int
    beat_in_bar: int


@dataclass(frozen=True)
class SongDNA:
    """Global musical identity of a track derived strictly from its acoustic features."""

    tonic_pc: int  # 0=C .. 11=B
    tonic_name: str  # e.g. "B", "D", "F#"
    mode: str  # "major" or "minor"
    modality_score: float  # [-1.0 minor .. +1.0 major]
    key_confidence: float  # [0..1]
    bpm: float
    beats_per_bar: int
    dynamic_range_db: float  # p95 - p10 in dB
    spectral_warmth: float  # [-1.0 crisp/airy .. +1.0 warm/dark]
    groove_intensity: float  # [0..1] overall rhythmic drive
    energy_volatility: float  # [0..1] macro section contrast
    harmonic_richness: float  # [0..1] chord variety across the song
    has_rich_features: bool
    has_ml_rhythm: bool


@dataclass
class SongMusicalMap:
    """Complete multi-scale musical score produced by MusicalScoreAnalyzer."""

    title: str
    artist: str
    album: str
    duration_s: float
    grid: MetricGrid
    dna: SongDNA
    bars: List[BarFrame]
    pockets: List[StopTimePocket]
    hits: List[MusicalHit]
    # Continuous 20-50 Hz normalized curves for precise timing & phrase modulation
    times: np.ndarray
    dt: float
    rms_raw: np.ndarray
    energy_db_norm: np.ndarray
    brightness_norm: np.ndarray
    bass_drive_norm: np.ndarray
    fullness_norm: np.ndarray
    spectral_flux_norm: np.ndarray
    chroma_flux_norm: np.ndarray
    chroma_matrix: np.ndarray  # (T, 12)
    mel_matrix: np.ndarray  # (T, 8)
    raw_accent_times: List[float] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _interp_gaps(valid: Sequence[bool], signal: Sequence[float], max_gap: int = 12) -> np.ndarray:
    arr = np.asarray(signal, dtype=np.float64).copy()
    n = len(arr)
    if n == 0 or not valid or len(valid) != n or all(valid):
        return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    i = 0
    while i < n:
        if not valid[i]:
            s = i
            while i < n and not valid[i]:
                i += 1
            gap = i - s
            if gap <= max_gap and s > 0 and i < n:
                arr[s:i] = np.linspace(arr[s - 1], arr[i], gap + 2)[1:-1]
        else:
            i += 1
    return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)


def _robust_norm(
    x: np.ndarray, lo_pct: float = 5.0, hi_pct: float = 95.0, active_mask: Optional[np.ndarray] = None
) -> np.ndarray:
    if len(x) == 0:
        return np.zeros(0, dtype=np.float64)
    ref = x[active_mask] if (active_mask is not None and np.any(active_mask)) else x
    lo = float(np.percentile(ref, lo_pct))
    hi = float(np.percentile(ref, hi_pct))
    if hi - lo < 1e-9:
        return np.full_like(x, 0.5 if hi > 1e-9 else 0.0, dtype=np.float64)
    return np.clip((x - lo) / (hi - lo), 0.0, 1.0)


def _smooth(x: np.ndarray, window_s: float, dt: float) -> np.ndarray:
    if len(x) < 3 or window_s <= dt:
        return x.copy()
    sigma = max(0.5, (window_s / dt) * 0.35)
    return scipy.ndimage.gaussian_filter1d(x, sigma=sigma, mode="nearest")


def _resample_1d(src_t: np.ndarray, src_y: np.ndarray, dst_t: np.ndarray) -> np.ndarray:
    if len(src_t) == 0 or len(src_y) == 0:
        return np.zeros(len(dst_t), dtype=np.float64)
    if len(src_t) == len(dst_t) and np.allclose(src_t, dst_t, atol=1e-4):
        return src_y.astype(np.float64, copy=True)
    return np.interp(dst_t, src_t, src_y)


# ---------------------------------------------------------------------------
# Musical Score Analyzer
# ---------------------------------------------------------------------------


class MusicalScoreAnalyzer:
    """
    Extracts a complete, bar-synchronous and transient-accurate SongMusicalMap
    from SongFeatureProfile + optional RichFeatureProfile + optional RhythmProfile.
    """

    def analyze(
        self,
        profile: SongFeatureProfile,
        rich_profile: Optional[RichFeatureProfile] = None,
        rhythm_profile: Optional[RhythmProfile] = None,
    ) -> SongMusicalMap:
        dt_p = float(profile.time_step_s) if profile.time_step_s > 0 else 0.02
        times_p = np.asarray(profile.times, dtype=np.float64)
        n_p = len(times_p)
        duration_s = float(profile.duration_s or (times_p[-1] + dt_p if n_p else 0.0))

        rms_p = _interp_gaps(profile.valid, profile.rms)
        bass_p = _interp_gaps(profile.valid, profile.bass)
        mid_p = _interp_gaps(profile.valid, profile.mid)
        high_p = _interp_gaps(profile.valid, profile.high)

        # Unified continuous grid: 50 ms (20 Hz) if rich_profile available, else profile grid
        has_rich = (
            rich_profile is not None
            and len(rich_profile.times) >= 10
            and len(rich_profile.chroma) == len(rich_profile.times)
            and len(rich_profile.mel_bands) == len(rich_profile.times)
        )
        if has_rich:
            dt = float(rich_profile.time_step_s) if rich_profile.time_step_s > 0 else 0.05
            times = np.asarray(rich_profile.times, dtype=np.float64)
            n = len(times)
            rms_raw = _resample_1d(times_p, rms_p, times) if n_p else _interp_gaps(rich_profile.valid, rich_profile.rms)
            bass_c = _resample_1d(times_p, bass_p, times) if n_p else np.zeros(n)
            mid_c = _resample_1d(times_p, mid_p, times) if n_p else np.zeros(n)
            high_c = _resample_1d(times_p, high_p, times) if n_p else np.zeros(n)
            chroma_raw = np.asarray(rich_profile.chroma, dtype=np.float64)
            mel_raw = np.asarray(rich_profile.mel_bands, dtype=np.float64)
            flux_raw = _interp_gaps(rich_profile.valid, rich_profile.spectral_flux)
            cflux_raw = _interp_gaps(rich_profile.valid, rich_profile.chroma_flux)
        else:
            dt = dt_p
            times = times_p.copy()
            n = n_p
            rms_raw = rms_p.copy()
            bass_c = bass_p.copy()
            mid_c = mid_p.copy()
            high_c = high_p.copy()
            chroma_raw = np.zeros((n, 12), dtype=np.float64)
            # Synthesize an 8-band spectral proxy from 3-band DSP so downstream code is uniform
            mel_raw = np.zeros((n, 8), dtype=np.float64)
            if n > 0:
                mel_raw[:, 0] = bass_c * 0.60
                mel_raw[:, 1] = bass_c * 0.40
                mel_raw[:, 2] = mid_c * 0.45
                mel_raw[:, 3] = mid_c * 0.35
                mel_raw[:, 4] = mid_c * 0.20 + high_c * 0.15
                mel_raw[:, 5] = high_c * 0.40
                mel_raw[:, 6] = high_c * 0.30
                mel_raw[:, 7] = high_c * 0.15
            flux_raw = np.zeros(n, dtype=np.float64)
            if n > 1:
                flux_raw[1:] = (
                    np.maximum(0.0, np.diff(bass_c))
                    + np.maximum(0.0, np.diff(mid_c))
                    + np.maximum(0.0, np.diff(high_c))
                )
            cflux_raw = np.zeros(n, dtype=np.float64)

        if n == 0:
            empty_grid = MetricGrid(120.0, 0.5, 2.0, 4, (), (), "dsp_tracker", 0.0)
            empty_dna = SongDNA(0, "C", "major", 0.0, 0.0, 120.0, 4, 0.0, 0.0, 0.0, 0.0, 0.0, False, False)
            return SongMusicalMap(
                title=profile.title,
                artist=profile.artist,
                album=profile.album or "",
                duration_s=duration_s,
                grid=empty_grid,
                dna=empty_dna,
                bars=[],
                pockets=[],
                hits=[],
                times=times,
                dt=dt,
                rms_raw=rms_raw,
                energy_db_norm=rms_raw,
                brightness_norm=rms_raw,
                bass_drive_norm=rms_raw,
                fullness_norm=rms_raw,
                spectral_flux_norm=rms_raw,
                chroma_flux_norm=rms_raw,
                chroma_matrix=chroma_raw,
                mel_matrix=mel_raw,
            )

        # 1. Perceptual Log-Loudness (dB scale, floor at -48 dB below peak)
        peak_rms = float(np.max(rms_raw)) if np.max(rms_raw) > 1e-7 else 1.0
        active_mask = rms_raw > (peak_rms * 0.025)
        rms_db = 20.0 * np.log10(np.maximum(rms_raw / peak_rms, 10.0 ** (-48.0 / 20.0)))  # [-48 .. 0] dB
        # Normalize against active audio range so intros/breakdowns stay readable
        active_db = rms_db[active_mask] if np.any(active_mask) else rms_db
        db_lo = float(np.percentile(active_db, 4.0))
        db_hi = float(np.percentile(active_db, 97.0))
        dynamic_range_db = max(0.0, db_hi - float(np.percentile(active_db, 10.0)))
        if db_hi - db_lo < 2.0:
            db_lo = db_hi - 6.0
        energy_db_norm = np.clip((rms_db - db_lo) / max(1e-6, db_hi - db_lo), 0.0, 1.0)
        # Silence floor cleanly pulled toward 0
        energy_db_norm = np.where(rms_raw < peak_rms * 0.012, energy_db_norm * 0.25, energy_db_norm)

        # 2. Spectral Brightness (Mel Centroid) & Arrangement Fullness (Spectral Entropy)
        mel_pos = np.maximum(0.0, mel_raw)
        mel_sum = mel_pos.sum(axis=1, keepdims=True)
        mel_prob = np.where(mel_sum > 1e-9, mel_pos / np.maximum(mel_sum, 1e-9), 1.0 / 8.0)
        band_weights = np.arange(8, dtype=np.float64)
        centroid_raw = (mel_prob * band_weights[None, :]).sum(axis=1)
        brightness_norm = _robust_norm(centroid_raw, 8.0, 94.0, active_mask)

        # Arrangement Fullness: spectral entropy across the 8 mel bands weighted by log loudness
        # (a quiet hiss has flat entropy but low energy; full band has wide bands + strong loudness)
        entropy_raw = -(mel_prob * np.log2(np.maximum(mel_prob, 1e-9))).sum(axis=1) / 3.0  # [0..1]
        # Combine band spread with upper-mid/high presence + bass foundation
        low_energy = mel_pos[:, 0] + mel_pos[:, 1]
        mid_energy = mel_pos[:, 2] + mel_pos[:, 3] + mel_pos[:, 4]
        hi_energy = mel_pos[:, 5] + mel_pos[:, 6] + mel_pos[:, 7]
        band_balance = np.minimum(
            _robust_norm(np.log1p(low_energy * 20.0), 5.0, 95.0, active_mask),
            _robust_norm(np.log1p((mid_energy + hi_energy) * 20.0), 5.0, 95.0, active_mask),
        )
        fullness_raw = (
            0.45 * _robust_norm(entropy_raw, 10.0, 92.0, active_mask) + 0.35 * band_balance + 0.20 * energy_db_norm
        )
        fullness_norm = np.clip(fullness_raw, 0.0, 1.0)

        # 3. Bass Drive (Low-End Weight + Kick Pulse)
        bass_db = 20.0 * np.log10(np.maximum((bass_c + 1e-7) / (float(np.max(bass_c)) + 1e-7), 10.0 ** (-42.0 / 20.0)))
        bass_level = _robust_norm(bass_db, 8.0, 95.0, active_mask)
        bass_diff = np.zeros(n, dtype=np.float64)
        if n > 1:
            bass_diff[1:] = np.maximum(0.0, np.diff(bass_c))
        bass_pulse = _robust_norm(_smooth(bass_diff, 0.6, dt), 10.0, 94.0, active_mask)
        bass_drive_norm = np.clip(0.65 * bass_level + 0.35 * bass_pulse, 0.0, 1.0)

        # 4. Spectral Flux & Chroma Flux normalized
        spectral_flux_norm = _robust_norm(flux_raw, 10.0, 96.0, active_mask)
        chroma_flux_norm = _robust_norm(cflux_raw, 10.0, 96.0, active_mask) if has_rich else np.zeros(n)

        # Clean L2-normalized chroma
        if has_rich:
            c_clean = np.maximum(0.0, chroma_raw - np.min(chroma_raw, axis=1, keepdims=True))
            c_norms = np.linalg.norm(c_clean, axis=1, keepdims=True)
            chroma_norm = np.where(c_norms > 1e-7, c_clean / np.maximum(c_norms, 1e-7), 0.0)
        else:
            chroma_norm = np.zeros((n, 12), dtype=np.float64)

        # 5. Build or Refine Metric Grid (Beats & Downbeats)
        grid = self._build_metric_grid(
            duration_s=duration_s,
            rhythm_profile=rhythm_profile,
            times_p=times_p,
            dt_p=dt_p,
            rms_p=rms_p,
            bass_p=bass_p,
            high_p=high_p,
            flux_norm=_resample_1d(times, spectral_flux_norm, times_p) if n_p else spectral_flux_norm,
            bpm_hint=profile.bpm,
        )

        # 6. Global Key, Mode & Song DNA
        dna = self._estimate_song_dna(
            chroma_norm=chroma_norm,
            rms_raw=rms_raw,
            mel_prob=mel_prob,
            centroid_raw=centroid_raw,
            energy_db_norm=energy_db_norm,
            bass_drive_norm=bass_drive_norm,
            spectral_flux_norm=spectral_flux_norm,
            dynamic_range_db=dynamic_range_db,
            grid=grid,
            has_rich=has_rich,
            has_ml_rhythm=grid.source == "ml_rhythm",
            active_mask=active_mask,
        )

        # 7. High-Precision Timbre-Classified Musical Hits (50 Hz DSP + 20 Hz Rich)
        hits, raw_accent_times = self._detect_musical_hits(
            times_p=times_p,
            dt_p=dt_p,
            rms_p=rms_p,
            bass_p=bass_p,
            mid_p=mid_p,
            high_p=high_p,
            times_r=times,
            cflux_norm=chroma_flux_norm,
            energy_db_norm_p=_resample_1d(times, energy_db_norm, times_p) if n_p else energy_db_norm,
            grid=grid,
        )

        # 8. Stop-Time Pockets / Dramatic Musical Silences
        pockets = self._detect_stop_time_pockets(
            times_p=times_p,
            dt_p=dt_p,
            rms_p=rms_p,
            grid=grid,
        )

        # 9. Build Bar-Synchronous Musical Score (`bars`)
        bars = self._build_bar_frames(
            duration_s=duration_s,
            grid=grid,
            times=times,
            dt=dt,
            rms_raw=rms_raw,
            peak_rms=peak_rms,
            energy_db_norm=energy_db_norm,
            brightness_norm=brightness_norm,
            bass_drive_norm=bass_drive_norm,
            fullness_norm=fullness_norm,
            spectral_flux_norm=spectral_flux_norm,
            chroma_flux_norm=chroma_flux_norm,
            chroma_norm=chroma_norm,
            mel_pos=mel_pos,
            hits=hits,
            raw_accent_times=raw_accent_times,
            dna=dna,
            times_p=times_p,
            bass_p=bass_p,
            high_p=high_p,
        )

        return SongMusicalMap(
            title=profile.title or "Untitled Track",
            artist=profile.artist or "",
            album=profile.album or "",
            duration_s=duration_s,
            grid=grid,
            dna=dna,
            bars=bars,
            pockets=pockets,
            hits=hits,
            times=times,
            dt=dt,
            rms_raw=rms_raw,
            energy_db_norm=energy_db_norm,
            brightness_norm=brightness_norm,
            bass_drive_norm=bass_drive_norm,
            fullness_norm=fullness_norm,
            spectral_flux_norm=spectral_flux_norm,
            chroma_flux_norm=chroma_flux_norm,
            chroma_matrix=chroma_norm,
            mel_matrix=mel_pos,
            raw_accent_times=raw_accent_times,
        )

    # -----------------------------------------------------------------------
    # Metric Grid Construction (Beat This! Refinement + DSP Tracker Fallback)
    # -----------------------------------------------------------------------

    def _build_metric_grid(
        self,
        duration_s: float,
        rhythm_profile: Optional[RhythmProfile],
        times_p: np.ndarray,
        dt_p: float,
        rms_p: np.ndarray,
        bass_p: np.ndarray,
        high_p: np.ndarray,
        flux_norm: np.ndarray,
        bpm_hint: Optional[int] = None,
    ) -> MetricGrid:
        if rhythm_profile is not None and len(rhythm_profile.beats) >= 4:
            beats = sorted(float(b) for b in rhythm_profile.beats if 0.0 <= b < duration_s)
            downbeats = sorted(float(db) for db in rhythm_profile.downbeats if 0.0 <= db < duration_s)
            ibis = np.diff(beats) if len(beats) > 1 else np.array([0.5])
            beat_s = float(np.median(ibis)) if len(ibis) else 0.5
            beat_s = max(0.25, min(1.25, beat_s))
            bpm = float(rhythm_profile.estimated_bpm) if rhythm_profile.estimated_bpm > 30 else (60.0 / beat_s)

            idbis = np.diff(downbeats) if len(downbeats) > 1 else np.array([beat_s * 4.0])
            bar_s = float(np.median(idbis)) if len(idbis) else beat_s * 4.0
            bpb = max(2, min(6, int(round(bar_s / beat_s)))) if beat_s > 0 else 4
            bar_s = max(beat_s * 2.0, min(beat_s * 6.0, bar_s))

            # Complete leading/trailing downbeats so quiet intros/outros stay bar-locked
            completed_dbs = list(downbeats)
            if completed_dbs:
                first_db = completed_dbs[0]
                lead = []
                cursor = first_db - bar_s
                while cursor >= 0.0:
                    lead.append(round(cursor, 4))
                    cursor -= bar_s
                completed_dbs = list(reversed(lead)) + completed_dbs
                if completed_dbs[0] > 0.35 * bar_s:
                    completed_dbs.insert(0, 0.0)
            else:
                completed_dbs = [round(t, 4) for t in np.arange(0.0, duration_s, bar_s)]

            std_ms = float(rhythm_profile.std_ibi_ms) if rhythm_profile.std_ibi_ms > 0 else float(np.std(ibis) * 1000.0)
            stability = float(np.clip(1.0 - (std_ms / 180.0), 0.15, 1.0))

            return MetricGrid(
                bpm=round(bpm, 1),
                beat_period_s=round(beat_s, 4),
                bar_period_s=round(bar_s, 4),
                beats_per_bar=bpb,
                beats=tuple(round(b, 4) for b in beats),
                downbeats=tuple(round(db, 4) for db in completed_dbs),
                source="ml_rhythm",
                tempo_stability=round(stability, 3),
            )

        # DSP Fallback Beat & Bar Tracker (for rich/DSP-only songs without Beat This!)
        n = len(times_p)
        if n < 20 or duration_s < 4.0:
            beat_s = 60.0 / float(bpm_hint or 120)
            beats = tuple(round(float(t), 4) for t in np.arange(0.0, duration_s, beat_s))
            dbs = tuple(beats[i] for i in range(0, len(beats), 4))
            return MetricGrid(round(60.0 / beat_s, 1), beat_s, beat_s * 4.0, 4, beats, dbs, "dsp_tracker", 0.5)

        d_bass = np.maximum(0.0, np.diff(bass_p, prepend=bass_p[0]))
        d_high = np.maximum(0.0, np.diff(high_p, prepend=high_p[0]))
        d_rms = np.maximum(0.0, np.diff(rms_p, prepend=rms_p[0]))
        odf = 1.2 * d_bass + 0.9 * d_high + 0.6 * d_rms
        if len(flux_norm) == n:
            odf = odf / (float(np.std(odf)) + 1e-8) + 0.5 * flux_norm
        odf = np.maximum(0.0, odf - _smooth(odf, 0.5, dt_p))

        # Autocorrelation tempo estimation with perceptual prior around 115 BPM
        odf_c = odf - np.mean(odf)
        ac = scipy.signal.correlate(odf_c, odf_c, mode="full")[n - 1 :]
        min_lag = max(2, int(round(0.32 / dt_p)))  # ~187 BPM
        max_lag = min(n // 2, int(round(1.00 / dt_p)))  # 60 BPM
        if max_lag > min_lag + 2 and ac[0] > 1e-9:
            lags = np.arange(min_lag, max_lag)
            bpms = 60.0 / (lags * dt_p)
            # Log-normal perceptual prior centered at 112 BPM (or bpm_hint if supplied)
            center_bpm = float(bpm_hint) if (bpm_hint and 55 <= bpm_hint <= 195) else 112.0
            prior = np.exp(-0.5 * ((np.log2(bpms / center_bpm)) / 0.55) ** 2)
            # Harmonic comb boost (2x and 0.5x lag agreement)
            scores = np.zeros(len(lags), dtype=np.float64)
            for idx_l, lag in enumerate(lags):
                s_val = max(0.0, ac[lag])
                if 2 * lag < len(ac):
                    s_val += 0.45 * max(0.0, ac[2 * lag])
                if lag // 2 >= min_lag:
                    s_val += 0.25 * max(0.0, ac[lag // 2])
                scores[idx_l] = s_val * prior[idx_l]
            best_lag = int(lags[int(np.argmax(scores))])
            beat_s = float(best_lag * dt_p)
            stability = float(np.clip(ac[best_lag] / (ac[0] + 1e-9) * 3.0, 0.2, 0.85))
        else:
            beat_s = 60.0 / float(bpm_hint or 115)
            stability = 0.4

        bpm = 60.0 / beat_s
        # Phase alignment: pick beat grid offset maximizing total ODF energy
        step_frames = max(2, int(round(beat_s / dt_p)))
        best_phase = 0
        best_phase_score = -1.0
        for phase in range(step_frames):
            s_val = float(np.sum(odf[phase::step_frames]))
            if s_val > best_phase_score:
                best_phase_score = s_val
                best_phase = phase

        # Refine individual beats slightly around grid (+/- 60 ms)
        refine_w = max(1, int(round(0.06 / dt_p)))
        beat_frames: List[int] = []
        cursor = best_phase
        while cursor < n:
            lo = max(0, cursor - refine_w)
            hi = min(n, cursor + refine_w + 1)
            local_best = lo + int(np.argmax(odf[lo:hi]))
            beat_frames.append(local_best)
            cursor += step_frames

        beats = [round(float(times_p[idx]), 4) for idx in beat_frames]
        # Downbeat phase: find phase in 0..3 with strongest bass onset + energy
        bpb = 4
        if len(beats) >= 8:
            db_scores = []
            for p_idx in range(bpb):
                idxs = [beat_frames[k] for k in range(p_idx, len(beat_frames), bpb)]
                db_scores.append(float(np.mean([d_bass[k] + 0.5 * odf[k] for k in idxs])))
            best_db_phase = int(np.argmax(db_scores))
        else:
            best_db_phase = 0

        downbeats = [beats[k] for k in range(best_db_phase, len(beats), bpb)]
        if not downbeats or downbeats[0] > 0.35 * beat_s * bpb:
            downbeats.insert(0, 0.0)

        return MetricGrid(
            bpm=round(bpm, 1),
            beat_period_s=round(beat_s, 4),
            bar_period_s=round(beat_s * bpb, 4),
            beats_per_bar=bpb,
            beats=tuple(beats),
            downbeats=tuple(downbeats),
            source="dsp_tracker",
            tempo_stability=round(stability, 3),
        )

    # -----------------------------------------------------------------------
    # Global Key, Mode & Song DNA
    # -----------------------------------------------------------------------

    @staticmethod
    def _estimate_song_dna(
        chroma_norm: np.ndarray,
        rms_raw: np.ndarray,
        mel_prob: np.ndarray,
        centroid_raw: np.ndarray,
        energy_db_norm: np.ndarray,
        bass_drive_norm: np.ndarray,
        spectral_flux_norm: np.ndarray,
        dynamic_range_db: float,
        grid: MetricGrid,
        has_rich: bool,
        has_ml_rhythm: bool,
        active_mask: np.ndarray,
    ) -> SongDNA:
        tonic_pc = 0
        mode = "major"
        modality_score = 0.0
        key_conf = 0.0
        harmonic_richness = 0.4

        if has_rich and len(chroma_norm) > 0:
            weights = np.where(active_mask, np.maximum(rms_raw, 1e-6), 0.0)
            w_sum = float(np.sum(weights))
            if w_sum > 1e-9:
                global_chroma = np.sum(chroma_norm * weights[:, None], axis=0) / w_sum
                gc_std = float(np.std(global_chroma))
                if gc_std > 1e-6:
                    gc_z = (global_chroma - np.mean(global_chroma)) / gc_std
                    maj_corrs = np.array([float(np.dot(gc_z, np.roll(_KS_MAJOR, k)) / 12.0) for k in range(12)])
                    min_corrs = np.array([float(np.dot(gc_z, np.roll(_KS_MINOR, k)) / 12.0) for k in range(12)])
                    best_maj_pc = int(np.argmax(maj_corrs))
                    best_min_pc = int(np.argmax(min_corrs))
                    best_maj = float(maj_corrs[best_maj_pc])
                    best_min = float(min_corrs[best_min_pc])
                    if best_maj >= best_min:
                        tonic_pc = best_maj_pc
                        mode = "major"
                    else:
                        tonic_pc = best_min_pc
                        mode = "minor"
                    modality_score = float(np.clip((best_maj - best_min) * 3.5, -1.0, 1.0))
                    key_conf = float(np.clip(max(best_maj, best_min), 0.0, 1.0))

            # Harmonic richness: mean cosine distance of active frames from global chroma
            if np.any(active_mask):
                active_c = chroma_norm[active_mask]
                gc_norm = np.mean(active_c, axis=0)
                gn = float(np.linalg.norm(gc_norm))
                if gn > 1e-6:
                    gc_norm /= gn
                    cos_dist = 1.0 - np.clip(np.dot(active_c, gc_norm), 0.0, 1.0)
                    harmonic_richness = float(np.clip(np.mean(cos_dist) * 2.4, 0.0, 1.0))

        # Spectral warmth: lower centroid + stronger bass/low-mid => warmer (+1); higher brilliance/air => cooler/brighter (-1)
        active_cent = centroid_raw[active_mask] if np.any(active_mask) else centroid_raw
        mean_cent = float(np.mean(active_cent)) if len(active_cent) else 1.35
        active_mel = mel_prob[active_mask] if np.any(active_mask) else mel_prob
        high_share = float(np.mean(active_mel[:, 5:].sum(axis=1))) if len(active_mel) else 0.08
        # Typical music centroid in 8-mel index space is ~1.15 (warm) to ~1.85 (bright/crispy)
        warmth_cent = float(np.clip((1.42 - mean_cent) / 0.35, -1.0, 1.0))
        warmth_hi = float(np.clip((0.085 - high_share) / 0.055, -1.0, 1.0))
        spectral_warmth = float(np.clip(0.55 * warmth_cent + 0.45 * warmth_hi, -1.0, 1.0))

        # Groove intensity: beat-level rhythmic flux & bass punch
        groove_raw = (
            0.55 * float(np.mean(bass_drive_norm[active_mask])) + 0.45 * float(np.mean(spectral_flux_norm[active_mask]))
            if np.any(active_mask)
            else 0.3
        )
        tempo_factor = float(np.clip((grid.bpm - 65.0) / 75.0, 0.0, 1.0))
        groove_intensity = float(np.clip(0.70 * groove_raw + 0.30 * tempo_factor, 0.0, 1.0))

        # Energy volatility: macro contrast across the song
        e_std = float(np.std(energy_db_norm[active_mask])) if np.any(active_mask) else 0.15
        dr_norm = float(np.clip(dynamic_range_db / 22.0, 0.0, 1.0))
        energy_volatility = float(np.clip(0.55 * dr_norm + 0.45 * min(1.0, e_std * 3.0), 0.0, 1.0))

        return SongDNA(
            tonic_pc=tonic_pc,
            tonic_name=PITCH_CLASS_NAMES[tonic_pc],
            mode=mode,
            modality_score=round(modality_score, 3),
            key_confidence=round(key_conf, 3),
            bpm=grid.bpm,
            beats_per_bar=grid.beats_per_bar,
            dynamic_range_db=round(dynamic_range_db, 2),
            spectral_warmth=round(spectral_warmth, 3),
            groove_intensity=round(groove_intensity, 3),
            energy_volatility=round(energy_volatility, 3),
            harmonic_richness=round(harmonic_richness, 3),
            has_rich_features=has_rich,
            has_ml_rhythm=has_ml_rhythm,
        )

    # -----------------------------------------------------------------------
    # Timbre-Classified Musical Hits
    # -----------------------------------------------------------------------

    @staticmethod
    def _detect_musical_hits(
        times_p: np.ndarray,
        dt_p: float,
        rms_p: np.ndarray,
        bass_p: np.ndarray,
        mid_p: np.ndarray,
        high_p: np.ndarray,
        times_r: np.ndarray,
        cflux_norm: np.ndarray,
        energy_db_norm_p: np.ndarray,
        grid: MetricGrid,
    ) -> Tuple[List[MusicalHit], List[float]]:
        n = len(times_p)
        if n < 15:
            return [], []

        d_bass = np.maximum(0.0, np.diff(bass_p, prepend=bass_p[0]))
        d_mid = np.maximum(0.0, np.diff(mid_p, prepend=mid_p[0]))
        d_high = np.maximum(0.0, np.diff(high_p, prepend=high_p[0]))
        d_rms = np.maximum(0.0, np.diff(rms_p, prepend=rms_p[0]))
        odf = 1.2 * d_high + 0.95 * d_bass + 0.45 * d_mid + 0.55 * d_rms

        # Local adaptive mean & std (~1.5s)
        w = max(9, int(round(1.5 / dt_p)))
        odf_mean = scipy.ndimage.uniform_filter1d(odf, size=w, mode="nearest")
        odf_sq = scipy.ndimage.uniform_filter1d(odf * odf, size=w, mode="nearest")
        odf_std = np.sqrt(np.maximum(0.0, odf_sq - odf_mean * odf_mean))

        min_rms = float(np.max(rms_p)) * 0.04 if np.max(rms_p) > 0 else 0.002
        spacing = max(2, int(round(0.22 / dt_p)))

        raw_peaks: List[Tuple[int, float]] = []
        for i in range(1, n - 1):
            if rms_p[i] < min_rms:
                continue
            if odf[i] > odf[i - 1] and odf[i] >= odf[i + 1]:
                thresh = odf_mean[i] + 1.85 * odf_std[i] + 1e-4
                if odf[i] > thresh:
                    z = float((odf[i] - thresh) / (odf_std[i] + 1e-5))
                    raw_peaks.append((i, z))

        # Refractory suppression keeping highest prominence
        raw_peaks.sort(key=lambda item: item[1], reverse=True)
        accepted_idx: List[Tuple[int, float]] = []
        for idx, z in raw_peaks:
            if not any(abs(idx - a_idx) < spacing for a_idx, _ in accepted_idx):
                accepted_idx.append((idx, z))
        accepted_idx.sort(key=lambda item: item[0])

        raw_times = [float(times_p[i]) for i, _ in accepted_idx]
        cflux_p = _resample_1d(times_r, cflux_norm, times_p) if len(times_r) else np.zeros(n)

        hits: List[MusicalHit] = []
        for idx, z in accepted_idx:
            t = float(times_p[idx])
            # Count nearby hits within +-1.5s to measure rhythmic isolation
            local_neighbors = [rt for rt in raw_times if abs(rt - t) <= 1.5 and abs(rt - t) > 1e-3]
            density = (len(local_neighbors) + 1) / 3.0
            isolation = float(np.clip(1.0 - max(0.0, density - 0.65) / 2.2, 0.1, 1.0))

            # Timbre classification from local onset vector
            b_val = float(d_bass[idx])
            h_val = float(d_high[idx])
            cf_val = float(cflux_p[idx])
            denom = b_val + h_val + 1e-8
            if cf_val >= 0.72 and z >= 1.2:
                timbre = "harmonic_stab"
            elif b_val / denom >= 0.60:
                timbre = "kick_sub"
            elif h_val / denom >= 0.56:
                timbre = "snare_crash"
            else:
                timbre = "broadband_hit"

            # Metric role & exact alignment (protect offbeat syncopations!)
            if grid.is_near_offbeat(t, tol_s=0.045):
                aligned_t = t
                metric_role = "offbeat_syncopation"
                metric_w = 1.18
            else:
                db_match = grid.nearest_downbeat(t, max_dist_s=0.095)
                b_match = grid.nearest_beat(t, max_dist_s=0.085)
                if db_match is not None:
                    aligned_t = db_match[0]
                    metric_role = "downbeat"
                    metric_w = 1.28
                elif b_match is not None:
                    aligned_t = b_match[0]
                    _, b_in_bar = grid.bar_and_beat(aligned_t)
                    if b_in_bar in (1, 3):
                        metric_role = "backbeat"
                        metric_w = 1.22
                    else:
                        metric_role = "strong_beat"
                        metric_w = 1.10
                else:
                    aligned_t = t
                    metric_role = "free"
                    metric_w = 0.88

            bar_idx, beat_in_bar = grid.bar_and_beat(aligned_t)
            e_norm = float(energy_db_norm_p[idx]) if idx < len(energy_db_norm_p) else 0.5
            sig = z * metric_w * (0.55 + 0.45 * isolation) * (0.65 + 0.35 * e_norm)

            hits.append(
                MusicalHit(
                    time_s=round(t, 4),
                    aligned_time_s=round(aligned_t, 4),
                    timbre=timbre,
                    metric_role=metric_role,
                    prominence=round(z, 3),
                    isolation=round(isolation, 3),
                    significance=round(sig, 3),
                    energy_norm=round(e_norm, 3),
                    bar_index=bar_idx,
                    beat_in_bar=beat_in_bar,
                )
            )
        return hits, raw_times

    # -----------------------------------------------------------------------
    # Stop-Time Pockets & Dramatic Silences
    # -----------------------------------------------------------------------

    @staticmethod
    def _detect_stop_time_pockets(
        times_p: np.ndarray,
        dt_p: float,
        rms_p: np.ndarray,
        grid: MetricGrid,
    ) -> List[StopTimePocket]:
        n = len(times_p)
        if n < 50 or dt_p <= 0:
            return []

        peak_rms = float(np.max(rms_p))
        if peak_rms < 1e-5:
            return []
        p70 = (
            float(np.percentile(rms_p[rms_p > peak_rms * 0.03], 70.0))
            if np.any(rms_p > peak_rms * 0.03)
            else peak_rms * 0.5
        )

        fast = _smooth(rms_p, 0.08, dt_p)
        pre_w = max(5, int(round(1.2 / dt_p)))
        post_w = max(5, int(round(1.0 / dt_p)))
        min_len = max(3, int(round(0.18 / dt_p)))
        max_len = max(min_len + 2, int(round(1.50 / dt_p)))

        pockets: List[StopTimePocket] = []
        i = pre_w
        while i < n - post_w - min_len:
            pre_mean = float(np.mean(fast[i - pre_w : i]))
            if pre_mean >= 0.32 * p70 and fast[i] <= 0.38 * pre_mean:
                start_i = i
                min_v = fast[i]
                j = i
                while j < min(n - post_w, start_i + max_len) and fast[j] <= 0.45 * pre_mean:
                    if fast[j] < min_v:
                        min_v = fast[j]
                    j += 1
                length = j - start_i
                if min_len <= length <= max_len:
                    post_mean = float(np.mean(fast[j : j + post_w]))
                    dip_ratio = min_v / max(1e-6, pre_mean)
                    ret_ratio = post_mean / max(1e-6, min_v)
                    if post_mean >= 0.55 * p70 and ret_ratio >= 2.1 and dip_ratio <= 0.36:
                        t_start = float(times_p[start_i])
                        t_end = float(times_p[j])
                        # Snap pocket end to exact nearby beat/downbeat if within 90 ms
                        b_snap = grid.nearest_downbeat(t_end, 0.11) or grid.nearest_beat(t_end, 0.085)
                        if b_snap is not None:
                            t_end = b_snap[0]
                        if t_end - t_start >= 0.16 and not any(abs(t_end - pk.end_s) < 3.0 for pk in pockets):
                            strength = float(np.clip((1.0 - dip_ratio) * min(1.0, (ret_ratio - 1.5) / 3.5), 0.2, 1.0))
                            pockets.append(
                                StopTimePocket(
                                    start_s=round(t_start, 3),
                                    end_s=round(t_end, 3),
                                    duration_s=round(t_end - t_start, 3),
                                    dip_ratio=round(dip_ratio, 3),
                                    return_ratio=round(ret_ratio, 2),
                                    strength=round(strength, 3),
                                )
                            )
                i = max(j + 1, i + 1)
            else:
                i += 1
        return pockets

    # -----------------------------------------------------------------------
    # Bar-Synchronous Frame Extraction
    # -----------------------------------------------------------------------

    @staticmethod
    def _build_bar_frames(
        duration_s: float,
        grid: MetricGrid,
        times: np.ndarray,
        dt: float,
        rms_raw: np.ndarray,
        peak_rms: float,
        energy_db_norm: np.ndarray,
        brightness_norm: np.ndarray,
        bass_drive_norm: np.ndarray,
        fullness_norm: np.ndarray,
        spectral_flux_norm: np.ndarray,
        chroma_flux_norm: np.ndarray,
        chroma_norm: np.ndarray,
        mel_pos: np.ndarray,
        hits: List[MusicalHit],
        raw_accent_times: List[float],
        dna: SongDNA,
        times_p: np.ndarray,
        bass_p: np.ndarray,
        high_p: np.ndarray,
    ) -> List[BarFrame]:
        dbs = list(grid.downbeats)
        if not dbs:
            dbs = [0.0]
        if dbs[0] > 0.05:
            dbs.insert(0, 0.0)

        # Global tonic Tonnetz anchor for computing per-bar harmonic tension
        tonic_chroma = np.zeros(12, dtype=np.float64)
        tonic_chroma[dna.tonic_pc] = 1.0
        tonic_chroma[(dna.tonic_pc + (4 if dna.mode == "major" else 3)) % 12] = 0.7
        tonic_chroma[(dna.tonic_pc + 7) % 12] = 0.8
        tonic_chroma /= np.linalg.norm(tonic_chroma) + 1e-9
        tonic_tonnetz = tonic_chroma @ _TONNETZ_BASIS

        maj_tpl = np.roll(_KS_MAJOR, dna.tonic_pc)
        min_tpl = np.roll(_KS_MINOR, dna.tonic_pc)

        bars: List[BarFrame] = []
        n = len(times)
        beats_arr = np.asarray(grid.beats, dtype=np.float64) if grid.beats else np.zeros(0)

        for idx, b_start in enumerate(dbs):
            b_end = dbs[idx + 1] if idx + 1 < len(dbs) else duration_s
            if b_end <= b_start + 0.15:
                continue
            b_dur = b_end - b_start

            i0 = max(0, int(np.searchsorted(times, b_start)))
            i1 = min(n, max(i0 + 1, int(np.searchsorted(times, b_end))))

            bar_rms = float(np.mean(rms_raw[i0:i1]))
            e_db = float(np.mean(energy_db_norm[i0:i1]))
            bright = float(np.mean(brightness_norm[i0:i1]))
            bass_d = float(np.mean(bass_drive_norm[i0:i1]))
            full = float(np.mean(fullness_norm[i0:i1]))
            s_flux = float(np.mean(spectral_flux_norm[i0:i1]))
            c_flux = float(np.mean(chroma_flux_norm[i0:i1]))

            # Rhythmic groove drive = spectral flux modulation + bass drive + onset pulse
            bar_beats = [float(b) for b in beats_arr if b_start - 0.04 <= b < b_end - 0.04]
            bar_accents = [t for t in raw_accent_times if b_start <= t < b_end]
            onset_dens = len(bar_accents) / max(0.2, b_dur)
            groove_drive = float(np.clip(0.45 * s_flux + 0.35 * bass_d + 0.20 * min(1.0, onset_dens / 2.2), 0.0, 1.0))

            # Composite intensity unifying loudness, brilliance, low-end weight, and arrangement fullness
            comp_int = float(np.clip(0.34 * e_db + 0.24 * bright + 0.22 * bass_d + 0.20 * full, 0.0, 1.0))

            # Backbeat ratio: compare high-band energy on beats 2 & 4 vs bass on 1 & 3
            backbeat_ratio = 0.5
            if len(bar_beats) >= 4 and len(times_p) > 0:
                hi_bb = []
                ba_db = []
                for bi, bt in enumerate(bar_beats[:4]):
                    pi = int(np.clip(np.searchsorted(times_p, bt), 0, len(times_p) - 1))
                    if bi in (1, 3):
                        hi_bb.append(float(high_p[pi]))
                    else:
                        ba_db.append(float(bass_p[pi]))
                if hi_bb and ba_db:
                    backbeat_ratio = float(np.clip(np.mean(hi_bb) / (np.mean(hi_bb) + np.mean(ba_db) + 1e-6), 0.0, 1.0))

            # Mean bar chroma & harmonic metrics
            mean_c = np.mean(chroma_norm[i0:i1], axis=0) if i1 > i0 else np.zeros(12)
            cn = float(np.linalg.norm(mean_c))
            if cn > 1e-7:
                mean_c = mean_c / cn
            tonnetz = mean_c @ _TONNETZ_BASIS
            harm_tension = float(np.clip(np.linalg.norm(tonnetz - tonic_tonnetz) / 1.4, 0.0, 1.0)) if cn > 1e-7 else 0.0

            harm_bright = 0.0
            if cn > 1e-7 and np.std(mean_c) > 1e-6:
                mc_z = (mean_c - np.mean(mean_c)) / np.std(mean_c)
                c_maj = float(np.dot(mc_z, maj_tpl) / 12.0)
                c_min = float(np.dot(mc_z, min_tpl) / 12.0)
                harm_bright = float(np.clip((c_maj - c_min) * 2.5, -1.0, 1.0))

            # Mean bar mel spectrum (L2-normalized for Hellinger/cosine comparison)
            mean_m = np.mean(mel_pos[i0:i1], axis=0) if i1 > i0 else np.zeros(8)
            mn = float(np.linalg.norm(mean_m))
            if mn > 1e-7:
                mean_m = mean_m / mn

            bars.append(
                BarFrame(
                    index=len(bars),
                    start_s=round(b_start, 4),
                    end_s=round(b_end, 4),
                    duration_s=round(b_dur, 4),
                    beats=bar_beats,
                    energy_raw=bar_rms,
                    energy_db_norm=round(e_db, 4),
                    brightness_norm=round(bright, 4),
                    bass_drive_norm=round(bass_d, 4),
                    fullness_norm=round(full, 4),
                    groove_drive_norm=round(groove_drive, 4),
                    composite_intensity=round(comp_int, 4),
                    onset_density=round(onset_dens, 3),
                    backbeat_ratio=round(backbeat_ratio, 3),
                    harmonic_brightness=round(harm_bright, 3),
                    harmonic_tension=round(harm_tension, 3),
                    harmonic_flux=round(c_flux, 3),
                    mean_chroma=mean_c,
                    mean_mel=mean_m,
                    tonnetz=tonnetz,
                    is_silent=(bar_rms < peak_rms * 0.015),
                )
            )
        return bars
