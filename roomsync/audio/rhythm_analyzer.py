"""
roomsync.audio.rhythm_analyzer
~~~~~~~~~~~~~~~~~~~~~~~~
Pretrained ML Rhythm Analysis Provider (CPJKU Beat This!).

Provides offline rhythm intelligence (beats, downbeats, bar boundaries, tempo estimation,
and metric structure) using CPJKU Beat This! deep neural network.

Features:
  - 100% DRM-compliant: All waveform capture occurs strictly in volatile RAM via
    WASAPI Loopback and is freed immediately after inference.
  - Zero audio files or temporary files written to disk.
  - Exports derived low-dimensional numerical timestamps and metadata to `RhythmProfile`.
  - Graceful DSP fallback: If `beat_this` is not installed or unavailable,
    reports unavailability cleanly without breaking core functionality.
"""

from __future__ import annotations

import json
import math
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    from beat_this.inference import Audio2Beats

    BEAT_THIS_AVAILABLE = True
except ImportError:
    Audio2Beats = None
    BEAT_THIS_AVAILABLE = False


logger = logging.getLogger(__name__)


@dataclass
class RhythmProfile:
    """
    Rhythmic profile derived from pretrained ML beat/downbeat tracking.
    Stores only discrete numerical timestamps and metric properties.
    """

    artist: str
    title: str
    album: Optional[str] = None
    duration_s: float = 0.0
    beats: List[float] = field(default_factory=list)
    downbeats: List[float] = field(default_factory=list)
    estimated_bpm: float = 0.0
    median_ibi_s: float = 0.0
    std_ibi_ms: float = 0.0
    beats_per_bar: float = 4.0
    capture_duration_s: float = 0.0
    inference_duration_s: float = 0.0
    is_complete: bool = True
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    integrity: dict = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> RhythmProfile:
        return cls(
            artist=data.get("artist", ""),
            title=data.get("title", ""),
            album=data.get("album"),
            duration_s=float(data.get("duration_s", 0.0)),
            integrity=data.get("integrity", {"source": "legacy"}),
            beats=[float(b) for b in data.get("beats", [])],
            downbeats=[float(db) for db in data.get("downbeats", [])],
            estimated_bpm=float(data.get("estimated_bpm", 0.0)),
            median_ibi_s=float(data.get("median_ibi_s", 0.0)),
            std_ibi_ms=float(data.get("std_ibi_ms", 0.0)),
            beats_per_bar=float(data.get("beats_per_bar", 4.0)),
            capture_duration_s=float(data.get("capture_duration_s", 0.0)),
            inference_duration_s=float(data.get("inference_duration_s", 0.0)),
            is_complete=bool(data.get("is_complete", True)),
            created_at=data.get("created_at", ""),
        )

    def save_json(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "x", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)

    @classmethod
    def load_json(cls, path: str | Path) -> RhythmProfile:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return cls.from_dict(data)

    def validate_completeness(self, min_coverage_pct: float = 85.0) -> bool:
        """Verify that the rhythm profile covers at least min_coverage_pct of the song."""
        if self.duration_s <= 0 or not self.is_complete:
            return False
        info = self.integrity
        if not info or info.get("source") != "wasapi" or not info.get("validated_full_song"):
            return False
        if abs(info.get("catalog_duration_s", 0) - self.duration_s) > 0.001:
            return False
        if abs(self.capture_duration_s - self.duration_s) > 0.001 or info.get("errors"):
            return False
        return all(
            math.isfinite(t) and 0 <= t < self.duration_s and (i == 0 or t > values[i - 1])
            for values in (self.beats, self.downbeats)
            for i, t in enumerate(values)
        )

    def get_nearest_beat(self, time_s: float, max_distance_s: float = 0.12) -> Optional[Tuple[float, float]]:
        """
        Find the closest predicted beat to time_s within max_distance_s.
        Returns: (beat_time_s, delta_s) where delta_s = beat_time_s - time_s, or None.
        """
        if not self.beats:
            return None
        arr = np.array(self.beats)
        idx = int(np.argmin(np.abs(arr - time_s)))
        nearest = float(arr[idx])
        delta = nearest - time_s
        if abs(delta) <= max_distance_s:
            return nearest, delta
        return None

    def get_nearest_downbeat(self, time_s: float, max_distance_s: float = 0.25) -> Optional[Tuple[float, float]]:
        """
        Find the closest predicted downbeat (bar start) to time_s within max_distance_s.
        Returns: (downbeat_time_s, delta_s) where delta_s = downbeat_time_s - time_s, or None.
        """
        if not self.downbeats:
            return None
        arr = np.array(self.downbeats)
        idx = int(np.argmin(np.abs(arr - time_s)))
        nearest = float(arr[idx])
        delta = nearest - time_s
        if abs(delta) <= max_distance_s:
            return nearest, delta
        return None

    def is_near_offbeat(self, time_s: float, tolerance_s: float = 0.05) -> bool:
        """
        Checks if time_s falls near an eighth-note offbeat syncopation (the 'and' of the beat),
        i.e. approximately halfway between two consecutive beats.
        """
        if len(self.beats) < 2:
            return False
        arr = np.array(self.beats)
        # Find adjacent beats surrounding time_s
        idx = int(np.searchsorted(arr, time_s))
        if idx == 0 or idx >= len(arr):
            return False
        prev_b = arr[idx - 1]
        next_b = arr[idx]
        midpoint = (prev_b + next_b) / 2.0
        return bool(abs(time_s - midpoint) <= tolerance_s)

    def get_bar_and_beat_index(self, time_s: float) -> Tuple[int, int]:
        """
        Returns (bar_index, beat_within_bar_0_based) for a given timestamp.
        """
        if not self.downbeats:
            return 0, 0
        arr_db = np.array(self.downbeats)
        bar_idx = int(np.searchsorted(arr_db, time_s, side="right")) - 1
        bar_idx = max(0, bar_idx)

        # Count beats within this bar
        bar_start = arr_db[bar_idx]
        bar_end = arr_db[bar_idx + 1] if bar_idx + 1 < len(arr_db) else self.duration_s
        beats_in_bar = [b for b in self.beats if bar_start - 0.05 <= b < bar_end - 0.05]
        if not beats_in_bar:
            return bar_idx, 0
        arr_b = np.array(beats_in_bar)
        b_idx = int(np.argmin(np.abs(arr_b - time_s)))
        return bar_idx, b_idx


def local_checkpoint(checkpoint_path: str = "final0") -> str:
    """Resolve the bundled model name locally before Beat This can try a URL."""
    path = (
        Path.home() / ".cache/torch/hub/checkpoints/beat_this-final0.ckpt"
        if checkpoint_path == "final0"
        else Path(checkpoint_path).expanduser()
    )
    if not path.is_file():
        raise RuntimeError("existing_beat_this_checkpoint_required_no_download")
    return str(path.resolve())


def analyze_waveform_in_memory(
    signal: np.ndarray,
    sample_rate: int,
    artist: str,
    title: str,
    album: Optional[str] = None,
    duration_s: float = 0.0,
    checkpoint_path: str = "final0",
    device: str = "cpu",
) -> RhythmProfile:
    """
    Execute CPJKU Beat This! inference on an in-memory waveform array.
    Strictly in RAM: no disk I/O of audio data.
    """
    if not BEAT_THIS_AVAILABLE:
        raise RuntimeError(
            "beat_this is not installed in the active environment. Please run with .venv_ml or install beat-this."
        )

    captured_duration_s = len(signal) / float(sample_rate)
    if duration_s <= 0.0:
        duration_s = captured_duration_s

    # Verify signal energy
    rms = float(np.sqrt(np.mean(signal**2)))
    peak = float(np.max(np.abs(signal)))
    if peak < 0.001:
        raise ValueError(f"Captured audio is virtually silent (peak={peak:.4f}, rms={rms:.4f})")

    logger.info("Initializing Beat This! model (checkpoint=%s, device=%s)...", checkpoint_path, device)
    a2b = Audio2Beats(checkpoint_path=local_checkpoint(checkpoint_path), device=device, dbn=False)

    t_start = time.perf_counter()
    beats, downbeats = a2b(signal, sample_rate)
    inference_duration_s = time.perf_counter() - t_start

    beats_list = [round(float(b), 4) for b in beats]
    downbeats_list = [round(float(db), 4) for db in downbeats]

    # Inter-beat interval metrics
    ibis = np.diff(beats_list) if len(beats_list) > 1 else np.array([])
    median_ibi = float(np.median(ibis)) if len(ibis) > 0 else 0.0
    std_ibi_ms = float(np.std(ibis) * 1000.0) if len(ibis) > 0 else 0.0
    estimated_bpm = (60.0 / median_ibi) if median_ibi > 0 else 0.0

    # Downbeat interval (bar duration)
    idbis = np.diff(downbeats_list) if len(downbeats_list) > 1 else np.array([])
    median_idbi = float(np.median(idbis)) if len(idbis) > 0 else 0.0
    beats_per_bar = (median_idbi / median_ibi) if median_ibi > 0 else 4.0

    return RhythmProfile(
        artist=artist,
        title=title,
        album=album,
        duration_s=round(duration_s, 3),
        beats=beats_list,
        downbeats=downbeats_list,
        estimated_bpm=round(estimated_bpm, 1),
        median_ibi_s=round(median_ibi, 4),
        std_ibi_ms=round(std_ibi_ms, 2),
        beats_per_bar=round(beats_per_bar, 2),
        capture_duration_s=round(captured_duration_s, 3),
        inference_duration_s=round(inference_duration_s, 3),
        is_complete=True,
    )
