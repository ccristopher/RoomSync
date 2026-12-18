"""
roomsync.rich_feature_recorder
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Milestone 16A: Rich Audio Feature Extraction & Profiling.

Provides:
  - Non-destructive, DRM-free rich audio feature acquisition from Windows WASAPI Loopback
  - Real-time in-memory digital signal processing:
      * Short-Time Fourier Transform (STFT magnitude spectrum via rfft)
      * 12-bin pitch-class chromagrams (C, C#, D, D#, E, F, F#, G, G#, A, A#, B)
      * Mel-frequency / log-frequency subband spectral representation (8 perceptual bands)
      * Spectral novelty flux and chroma flux
      * Broadband RMS energy and peak amplitude (for continuity and comparison)
  - Monotonic synchronization to Cider / Apple Music playback position
  - Robust handling of playback pause, seek jumps, track restarts, and song changes
  - Discrete uniform time-grid profiles (default 20 Hz / 50 ms resolution)
  - Completeness and coverage validation for full-song analysis
  - Independent storage in `features_rich/` (strictly preserving existing `features/`)

DRM Compliance Notice:
  This module strictly processes audio in volatile memory and records derived
  numerical acoustic/harmonic features only. It never captures, stores, downloads,
  or decompresses raw audio or protected streams.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    import librosa
    _HAS_LIBROSA = True
except ImportError:
    librosa = None
    _HAS_LIBROSA = False

from roomsync.audio_diagnose import (
    CiderPlaybackExtrapolator,
    WasapiLoopbackCapture,
)
from roomsync.cider import CiderClient, CiderTrack

logger = logging.getLogger(__name__)

DEFAULT_TIME_STEP_S = 0.05  # 20 Hz frame rate (50 ms temporal resolution)
DEFAULT_SAMPLE_RATE_HZ = 48000
DEFAULT_N_FFT = 4096
DEFAULT_N_MELS = 8
DEFAULT_PROFILES_DIR = Path("features_rich")

PITCH_CLASS_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
MEL_BAND_NAMES = [
    "sub_bass",   # ~20-150 Hz
    "bass",       # ~150-400 Hz
    "low_mid",    # ~400-900 Hz
    "mid",        # ~900-1800 Hz
    "high_mid",   # ~1800-3600 Hz
    "presence",   # ~3600-7000 Hz
    "brilliance", # ~7000-13000 Hz
    "air",        # ~13000-20000 Hz
]


# ---------------------------------------------------------------------------
# Data Models: Rich Audio Features & Profile
# ---------------------------------------------------------------------------

@dataclass
class RichAudioFeatures:
    """Extracted acoustic and harmonic metrics for a single temporal window."""
    rms: float
    peak: float
    spectral_flux: float
    chroma_flux: float
    chroma: List[float]       # 12 pitch classes (L2 normalized)
    mel_bands: List[float]    # 8 perceptual frequency bands (normalized)


@dataclass
class RichFeatureProfile:
    """
    Compact, locally stored numerical feature timeline for a single song.

    Contains pitch-class chromagrams (12 bins), multi-band mel spectral energies (8 bands),
    spectral novelty flux, RMS energy, and peak amplitude on a uniform time grid.
    """
    version: str = "1.0"
    title: str = ""
    artist: str = ""
    album: str = ""
    track_id: Optional[str] = None
    cider_identifier: str = ""
    duration_s: float = 0.0
    bpm: Optional[int] = None
    key: Optional[str] = None
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    time_step_s: float = DEFAULT_TIME_STEP_S
    n_fft: int = DEFAULT_N_FFT
    n_mels: int = DEFAULT_N_MELS
    created_at: str = ""
    is_complete: bool = False
    coverage_pct: float = 0.0
    max_interior_gap_s: float = 0.0

    times: List[float] = field(default_factory=list)
    rms: List[float] = field(default_factory=list)
    peak: List[float] = field(default_factory=list)
    spectral_flux: List[float] = field(default_factory=list)
    chroma_flux: List[float] = field(default_factory=list)
    # Chroma: list of 12-element lists per frame
    chroma: List[List[float]] = field(default_factory=list)
    # Mel bands: list of 8-element lists per frame
    mel_bands: List[List[float]] = field(default_factory=list)
    valid: List[bool] = field(default_factory=list)
    integrity: Dict[str, Any] = field(default_factory=dict)
    observed: List[bool] = field(default_factory=list)

    @property
    def frame_states(self) -> List[str]:
        return ["valid" if v else "missing" if i < len(self.observed) and self.observed[i]
                else "unobserved" for i, v in enumerate(self.valid)]


    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat()
        if self.duration_s > 0 and not self.times and self.time_step_s > 0:
            self._init_grid(self.duration_s)

    def _init_grid(self, duration_s: float) -> None:
        """Initialize fixed temporal grid matching song duration."""
        self.duration_s = max(0.0, float(duration_s))
        num_frames = int(math.ceil(self.duration_s / self.time_step_s))
        if num_frames <= 0:
            num_frames = 1

        self.times = [round(i * self.time_step_s, 4) for i in range(num_frames)]
        self.rms = [0.0] * num_frames
        self.peak = [0.0] * num_frames
        self.spectral_flux = [0.0] * num_frames
        self.chroma_flux = [0.0] * num_frames
        self.chroma = [[0.0] * 12 for _ in range(num_frames)]
        self.mel_bands = [[0.0] * self.n_mels for _ in range(num_frames)]
        self.valid = [False] * num_frames
        self.observed = [False] * num_frames

    def set_frame(self, time_s: float, features: RichAudioFeatures) -> int:
        """Assign extracted features into the appropriate time grid bin."""
        if self.time_step_s <= 0:
            return -1

        idx = int(math.floor(time_s / self.time_step_s + 1e-7))

        # Catalog bounds are immutable; pre-roll and tail are never song coverage.
        if time_s < 0 or time_s >= self.duration_s or idx >= len(self.times):
            return -1

        self.rms[idx] = features.rms
        self.peak[idx] = features.peak
        self.spectral_flux[idx] = features.spectral_flux
        self.chroma_flux[idx] = features.chroma_flux
        self.chroma[idx] = [round(c, 4) for c in features.chroma]
        self.mel_bands[idx] = [round(m, 4) for m in features.mel_bands]
        self.valid[idx] = True
        if len(self.observed) == len(self.valid):
            self.observed[idx] = True
        return idx

    @property
    def total_frames(self) -> int:
        return len(self.times)

    @property
    def recorded_frames(self) -> int:
        return sum(1 for v in self.valid if v)

    def compute_completeness(self) -> Tuple[float, float, bool]:
        report = self.validate_completeness()
        self.coverage_pct = round(report.coverage_pct, 2)
        self.max_interior_gap_s = round(max((b - a for a, b in report.missing_regions
                                            if a > 0 and b < self.duration_s), default=0), 6)
        self.is_complete = report.is_valid
        return self.coverage_pct, self.max_interior_gap_s, self.is_complete

    def interpolate_interior_gaps(self, max_gap_frames: int = 6) -> int:
        """Missing acquisitions must never become measured audio or valid frames."""
        return 0

    def validate_completeness(self, min_coverage_pct=100.0, max_gap_s=0.0,
                              max_trailing_void_s=0.0, max_leading_void_s=0.0):
        from roomsync.profile_integrity import validate_profile
        return validate_profile(self, min_coverage_pct, max_gap_s,
                                max_trailing_void_s, max_leading_void_s)

    def get_chroma_matrix(self) -> np.ndarray:
        """Return chroma series as 2D numpy array of shape (T, 12)."""
        if not self.chroma:
            return np.zeros((0, 12), dtype=np.float32)
        return np.array(self.chroma, dtype=np.float32)

    def get_mel_matrix(self) -> np.ndarray:
        """Return mel bands series as 2D numpy array of shape (T, n_mels)."""
        if not self.mel_bands:
            return np.zeros((0, self.n_mels), dtype=np.float32)
        return np.array(self.mel_bands, dtype=np.float32)

    def to_dict(self) -> Dict[str, Any]:
        """Convert profile to serializable JSON dictionary with compact rounded floats."""
        self.compute_completeness()
        return {
            "version": self.version,
            "integrity": self.integrity,
            "observed": self.observed,
            "track_id": self.track_id,
            "cider_identifier": self.cider_identifier,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "duration_s": round(self.duration_s, 3),
            "bpm": self.bpm,
            "key": self.key,
            "sample_rate_hz": self.sample_rate_hz,
            "time_step_s": round(self.time_step_s, 4),
            "n_fft": self.n_fft,
            "n_mels": self.n_mels,
            "created_at": self.created_at,
            "is_complete": self.is_complete,
            "coverage_pct": self.coverage_pct,
            "max_interior_gap_s": self.max_interior_gap_s,
            "total_frames": len(self.times),
            "recorded_frames": self.recorded_frames,
            "channels": {
                "times": [round(t, 4) for t in self.times],
                "rms": [round(v, 5) for v in self.rms],
                "peak": [round(v, 5) for v in self.peak],
                "spectral_flux": [round(v, 4) for v in self.spectral_flux],
                "chroma_flux": [round(v, 4) for v in self.chroma_flux],
                "chroma": self.chroma,
                "mel_bands": self.mel_bands,
                "valid": self.valid,
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> RichFeatureProfile:
        """Reconstruct profile from JSON dictionary."""
        meta = data.get("metadata", {})
        channels = data.get("channels") or data.get("features", {})
        title = data.get("title") or meta.get("title", "")
        artist = data.get("artist") or meta.get("artist", "")
        album = data.get("album") or meta.get("album", "")
        duration_s = float(data.get("duration_s") or meta.get("duration_sec", 0.0))

        def _get_float_list(key: str) -> List[float]:
            raw = channels.get(key, [])
            return [float(x) for x in raw]

        times_list = _get_float_list("times")

        profile = cls(
            version=str(data.get("version", "1.0")),
            title=title,
            artist=artist,
            album=album,
            track_id=str(data.get("track_id")) if data.get("track_id") else None,
            cider_identifier=str(data.get("cider_identifier", "")),
            duration_s=duration_s,
            bpm=data.get("bpm"),
            key=data.get("key"),
            sample_rate_hz=int(data.get("sample_rate_hz", DEFAULT_SAMPLE_RATE_HZ)),
            time_step_s=float(data.get("time_step_s", DEFAULT_TIME_STEP_S)),
            n_fft=int(data.get("n_fft", DEFAULT_N_FFT)),
            n_mels=int(data.get("n_mels", DEFAULT_N_MELS)),
            created_at=str(data.get("created_at", "")),
            is_complete=bool(data.get("is_complete", False)),
            coverage_pct=float(data.get("coverage_pct", 0.0)),
            max_interior_gap_s=float(data.get("max_interior_gap_s", 0.0)),
        )

        profile.times = times_list
        profile.rms = _get_float_list("rms")
        profile.peak = _get_float_list("peak")
        profile.spectral_flux = _get_float_list("spectral_flux")
        profile.chroma_flux = _get_float_list("chroma_flux")

        raw_chroma = channels.get("chroma", [])
        profile.chroma = [[float(c) for c in frame] for frame in raw_chroma]

        raw_mel = channels.get("mel_bands", [])
        profile.mel_bands = [[float(m) for m in frame] for frame in raw_mel]

        raw_valid = channels.get("valid", [])
        if raw_valid:
            profile.valid = list(raw_valid)
        else:
            profile.valid = [False] * len(profile.times)

        if not profile.duration_s and profile.times:
            profile.duration_s = profile.times[-1] + profile.time_step_s

        profile.integrity = data.get("integrity", {"source": "legacy"})
        profile.observed = list(data.get("observed", profile.valid))
        return profile

    def save_json(self, path: Path | str) -> Path:
        """Write profile to JSON file."""
        target_path = Path(path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "x", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
        logger.info(
            "Saved rich feature profile to %s (%d frames, %.1f%% coverage)",
            target_path, len(self.times), self.coverage_pct,
        )
        return target_path

    @classmethod
    def load_json(cls, path: Path | str) -> RichFeatureProfile:
        """Load profile from JSON file."""
        target_path = Path(path)
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return cls.from_dict(data)

    def get_summary_text(self) -> str:
        """Generate human-readable diagnostic summary text."""
        self.compute_completeness()
        status_tag = "[COMPLETE]" if self.is_complete else "[INCOMPLETE]"
        mean_rms = (sum(self.rms) / max(1, len(self.rms))) if self.rms else 0.0
        peak_rms = max(self.rms) if self.rms else 0.0

        # Dominant pitch classes
        dom_pitch = "N/A"
        if self.chroma:
            chroma_mat = self.get_chroma_matrix()
            mean_chroma = np.mean(chroma_mat, axis=0) if len(chroma_mat) > 0 else np.zeros(12)
            top3_idx = np.argsort(mean_chroma)[::-1][:3]
            dom_pitch = ", ".join(f"{PITCH_CLASS_NAMES[i]} ({mean_chroma[i]:.2f})" for i in top3_idx)

        lines = [
            f"Rich Audio Feature Profile: {self.artist} - '{self.title}' {status_tag}",
            f"  Album:            {self.album or 'N/A'}",
            f"  Cider Identifier: {self.cider_identifier or 'N/A'}",
            f"  Duration:         {self.duration_s:.2f}s ({len(self.times)} frames @ {1.0/self.time_step_s:.0f} Hz)",
            f"  Coverage:         {self.coverage_pct:.1f}% ({self.recorded_frames}/{self.total_frames} frames)",
            f"  Max Interior Gap: {self.max_interior_gap_s:.2f}s",
            f"  BPM / Key:        {self.bpm or 'N/A'} BPM / {self.key or 'N/A'}",
            f"  Energy Ranges:    Mean RMS={mean_rms:.4f}, Peak RMS={peak_rms:.4f}",
            f"  Dominant Pitches: {dom_pitch}",
            f"  STFT Config:      N_FFT={self.n_fft}, Mel Bands={self.n_mels}, SR={self.sample_rate_hz} Hz",
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Rich Audio Feature Extractor (In-Memory DSP)
# ---------------------------------------------------------------------------

class RichAudioFeatureExtractor:
    """
    Computes real-time spectral and harmonic features from mono floating-point PCM audio:
      - 12-bin Pitch-Class Chromagram (C..B)
      - 8-band Mel Spectrogram
      - Spectral Novelty Flux (half-wave rectified STFT magnitude difference)
      - Chroma Novelty Flux (half-wave rectified chroma difference)
      - RMS Energy & Peak amplitude

    Operates strictly in memory; zero audio samples are stored to disk.
    """

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE_HZ,
        n_fft: int = DEFAULT_N_FFT,
        n_mels: int = DEFAULT_N_MELS,
    ) -> None:
        self.sample_rate = sample_rate
        self.n_fft = n_fft
        self.n_mels = n_mels

        self.window = np.hanning(self.n_fft).astype(np.float32)

        # Build chroma and mel filterbanks
        self._init_filterbanks()

        # State for flux calculation
        self._prev_spec = np.zeros(self.n_fft // 2 + 1, dtype=np.float32)
        self._prev_chroma = np.zeros(12, dtype=np.float32)

    def _init_filterbanks(self) -> None:
        """Precompute chroma and mel filterbank matrices for high-throughput dot products."""
        if _HAS_LIBROSA:
            self.chroma_fb = librosa.filters.chroma(
                sr=self.sample_rate,
                n_fft=self.n_fft,
            ).astype(np.float32)  # shape: (12, n_fft // 2 + 1)
            self.mel_fb = librosa.filters.mel(
                sr=self.sample_rate,
                n_fft=self.n_fft,
                n_mels=self.n_mels,
                fmin=20.0,
                fmax=20000.0,
            ).astype(np.float32)  # shape: (n_mels, n_fft // 2 + 1)
        else:
            self.chroma_fb = self._build_synthetic_chroma_fb()
            self.mel_fb = self._build_synthetic_mel_fb()

    def _build_synthetic_chroma_fb(self) -> np.ndarray:
        """Fallback chroma filterbank using standard MIDI pitch mapping."""
        num_bins = self.n_fft // 2 + 1
        freqs = np.linspace(0, self.sample_rate / 2.0, num_bins)
        fb = np.zeros((12, num_bins), dtype=np.float32)

        # Map frequencies to MIDI pitch numbers and pitch classes
        valid_idx = np.where(freqs > 27.5)[0]  # Above A0
        midi_notes = 12.0 * np.log2(freqs[valid_idx] / 440.0) + 69.0
        pitch_classes = np.mod(np.round(midi_notes), 12).astype(int)

        for pc, idx in zip(pitch_classes, valid_idx):
            fb[pc, idx] = 1.0

        # Normalize filter weights
        col_sums = fb.sum(axis=0, keepdims=True)
        col_sums[col_sums == 0] = 1.0
        fb /= col_sums
        return fb

    def _build_synthetic_mel_fb(self) -> np.ndarray:
        """Fallback mel filterbank using triangular frequency filters."""
        num_bins = self.n_fft // 2 + 1
        freqs = np.linspace(0, self.sample_rate / 2.0, num_bins)
        fb = np.zeros((self.n_mels, num_bins), dtype=np.float32)

        # Log-spaced center frequencies between 20 Hz and 20000 Hz
        edges = np.geomspace(20.0, 20000.0, self.n_mels + 2)
        for m in range(self.n_mels):
            f_low, f_center, f_high = edges[m], edges[m + 1], edges[m + 2]
            left_mask = (freqs >= f_low) & (freqs <= f_center)
            right_mask = (freqs > f_center) & (freqs <= f_high)
            fb[m, left_mask] = (freqs[left_mask] - f_low) / max(1e-4, f_center - f_low)
            fb[m, right_mask] = (f_high - freqs[right_mask]) / max(1e-4, f_high - f_center)

        return fb

    def reset(self) -> None:
        """Reset internal filter and flux history."""
        self._prev_spec.fill(0.0)
        self._prev_chroma.fill(0.0)

    def process(self, samples_window: np.ndarray | List[float]) -> RichAudioFeatures:
        """
        Process a window of audio samples (typically n_fft samples, or padded/truncated).
        Returns extracted RichAudioFeatures.
        """
        if isinstance(samples_window, list):
            arr = np.array(samples_window, dtype=np.float32)
        else:
            arr = np.asarray(samples_window, dtype=np.float32)

        if len(arr) == 0:
            return RichAudioFeatures(
                rms=0.0,
                peak=0.0,
                spectral_flux=0.0,
                chroma_flux=0.0,
                chroma=[0.0] * 12,
                mel_bands=[0.0] * self.n_mels,
            )

        # Ensure correct window length
        if len(arr) < self.n_fft:
            padded = np.zeros(self.n_fft, dtype=np.float32)
            padded[-len(arr):] = arr
            arr = padded
        elif len(arr) > self.n_fft:
            arr = arr[-self.n_fft:]

        # 1. Broad RMS and Peak
        rms = float(np.sqrt(np.mean(arr ** 2)))
        peak = float(np.max(np.abs(arr)))

        # 2. Windowed STFT magnitude
        windowed = arr * self.window
        spec = np.abs(np.fft.rfft(windowed)).astype(np.float32)

        # 3. 12-bin Pitch-Class Chromagram
        chroma_raw = np.dot(self.chroma_fb, spec)
        c_norm = float(np.linalg.norm(chroma_raw))
        if c_norm > 1e-6:
            chroma = chroma_raw / c_norm
        else:
            chroma = np.zeros(12, dtype=np.float32)

        # 4. Mel-frequency Spectral Bands
        mel_raw = np.dot(self.mel_fb, spec)
        m_norm = float(np.linalg.norm(mel_raw))
        if m_norm > 1e-6:
            mel_bands = mel_raw / m_norm
        else:
            mel_bands = np.zeros(self.n_mels, dtype=np.float32)

        # 5. Half-wave rectified flux
        spec_diff = np.maximum(0.0, spec - self._prev_spec)
        spectral_flux = float(np.sum(spec_diff))

        chroma_diff = np.maximum(0.0, chroma - self._prev_chroma)
        chroma_flux = float(np.sum(chroma_diff))

        self._prev_spec = spec
        self._prev_chroma = chroma

        return RichAudioFeatures(
            rms=rms,
            peak=peak,
            spectral_flux=spectral_flux,
            chroma_flux=chroma_flux,
            chroma=chroma.tolist(),
            mel_bands=mel_bands.tolist(),
        )


# ---------------------------------------------------------------------------
# Rich Feature Recorder Engine
# ---------------------------------------------------------------------------

class RichFeatureRecorder:
    """
    Coordinates real-time rich audio feature acquisition from Windows WASAPI loopback
    and synchronization to Cider playback position.

    Audio is processed in a small rolling memory buffer (~4096 samples / ~85 ms)
    and mapped directly onto the song's uniform timeline grid.
    """

    def __init__(
        self,
        cider_client: Optional[CiderClient] = None,
        wasapi_capture: Optional[WasapiLoopbackCapture] = None,
        time_step_s: float = DEFAULT_TIME_STEP_S,
        output_dir: Path | str = DEFAULT_PROFILES_DIR,
        n_fft: int = DEFAULT_N_FFT,
        n_mels: int = DEFAULT_N_MELS,
    ) -> None:
        self.cider_client = cider_client
        self.wasapi = wasapi_capture
        self.time_step_s = time_step_s
        self.output_dir = Path(output_dir)
        self.n_fft = n_fft
        self.n_mels = n_mels

        self.extrapolator = CiderPlaybackExtrapolator(seek_threshold_s=0.5)
        self.feature_extractor: Optional[RichAudioFeatureExtractor] = None

        self.current_profile: Optional[RichFeatureProfile] = None
        self.saved_profiles: Dict[str, RichFeatureProfile] = {}
        self._last_track_identifier: Optional[str] = None
        self._is_recording = False
        self._total_packets_processed = 0

        # In-memory ring buffer for streaming WASAPI PCM chunks (strictly transient)
        self._ring_buffer: deque[float] = deque(maxlen=self.n_fft)

    def start(self) -> None:
        """Start audio capture hardware and extractor."""
        if self.wasapi and not self.wasapi.is_active:
            self.wasapi.start()
            self.feature_extractor = RichAudioFeatureExtractor(
                sample_rate=self.wasapi.sample_rate,
                n_fft=self.n_fft,
                n_mels=self.n_mels,
            )
        elif self.wasapi and self.feature_extractor is None:
            self.feature_extractor = RichAudioFeatureExtractor(
                sample_rate=self.wasapi.sample_rate,
                n_fft=self.n_fft,
                n_mels=self.n_mels,
            )
        self._is_recording = True

    def stop(self) -> None:
        """Stop audio capture."""
        self._is_recording = False
        if self.wasapi and self.wasapi.is_active:
            self.wasapi.stop()

    def process_step(self, cider_track=None, mono_samples=None, now_perf=None):
        from roomsync.capture_timeline import process_step
        return process_step(self, cider_track, mono_samples, now_perf)

    def _handle_track_change(self, track: CiderTrack) -> None:
        """Handle track transition by saving previous profile and allocating new one."""
        if self.current_profile and self.current_profile.recorded_frames > 0:
            logger.info("Track change detected; finalizing profile for '%s'", self.current_profile.title)
            self.current_profile.interpolate_interior_gaps(max_gap_frames=6)
            self.current_profile.compute_completeness()
            self.saved_profiles[self.current_profile.cider_identifier] = self.current_profile
        dur_s = (track.duration_ms / 1000.0) if track.duration_ms else 0.0
        sr = self.wasapi.sample_rate if self.wasapi else DEFAULT_SAMPLE_RATE_HZ

        self.current_profile = RichFeatureProfile(
            title=track.title,
            artist=track.artist,
            album=track.album,
            track_id=track.track_id,
            cider_identifier=track.identifier,
            duration_s=dur_s,
            sample_rate_hz=sr,
            time_step_s=self.time_step_s,
            n_fft=self.n_fft,
            n_mels=self.n_mels,
        )
        self._last_track_identifier = track.identifier
        if self.feature_extractor:
            self.feature_extractor.reset()
        self._ring_buffer.clear()
        logger.info("Initialized rich feature profile for '%s' (duration: %.1fs)", track.title, dur_s)


# ---------------------------------------------------------------------------
# Synthetic Profile Generator (For Offline Testing & Benchmarking)
# ---------------------------------------------------------------------------

def generate_synthetic_rich_profile(
    title: str = "Synthetic Test Track",
    artist: str = "RoomSync Benchmark",
    duration_s: float = 60.0,
    time_step_s: float = DEFAULT_TIME_STEP_S,
) -> RichFeatureProfile:
    """
    Generate a deterministic synthetic rich feature profile with known structure:
      Section 1 (0 to 15s):   Verse 1 (Chord C major: [C, E, G])
      Section 2 (15 to 30s):  Chorus 1 (Chord A minor: [A, C, E] + high energy)
      Section 3 (30 to 45s):  Verse 2 (Chord C major: [C, E, G], repeats Verse 1!)
      Section 4 (45 to 60s):  Chorus 2 (Chord A minor: [A, C, E] + high energy, repeats Chorus 1!)
    """
    profile = RichFeatureProfile(
        title=title,
        artist=artist,
        album="Benchmark Synthetic",
        duration_s=duration_s,
        bpm=120,
        key="8B",
        time_step_s=time_step_s,
    )

    n_frames = len(profile.times)

    # Chords: C major (C=0, E=4, G=7) and A minor (A=9, C=0, E=4)
    chroma_c_maj = np.zeros(12, dtype=np.float32)
    chroma_c_maj[[0, 4, 7]] = [1.0, 0.85, 0.90]
    chroma_c_maj /= np.linalg.norm(chroma_c_maj)

    chroma_a_min = np.zeros(12, dtype=np.float32)
    chroma_a_min[[9, 0, 4]] = [1.0, 0.80, 0.85]
    chroma_a_min /= np.linalg.norm(chroma_a_min)

    for i in range(n_frames):
        t = profile.times[i]
        if t < 15.0:
            # Verse 1: moderate energy, C major
            base_chroma = chroma_c_maj.copy()
            rms = 0.012 + 0.002 * math.sin(2.0 * math.pi * 0.5 * t)
            mel = [0.05, 0.1, 0.3, 0.4, 0.2, 0.1, 0.05, 0.02]
        elif t < 30.0:
            # Chorus 1: high energy, A minor
            base_chroma = chroma_a_min.copy()
            rms = 0.035 + 0.005 * math.sin(2.0 * math.pi * 1.0 * t)
            mel = [0.2, 0.3, 0.5, 0.6, 0.5, 0.4, 0.2, 0.1]
        elif t < 45.0:
            # Verse 2: repeats Verse 1 chord progression and energy
            base_chroma = chroma_c_maj.copy()
            rms = 0.013 + 0.002 * math.sin(2.0 * math.pi * 0.5 * t)
            mel = [0.05, 0.1, 0.3, 0.4, 0.2, 0.1, 0.05, 0.02]
        else:
            # Chorus 2: repeats Chorus 1 chord progression and energy
            base_chroma = chroma_a_min.copy()
            rms = 0.036 + 0.005 * math.sin(2.0 * math.pi * 1.0 * t)
            mel = [0.2, 0.3, 0.5, 0.6, 0.5, 0.4, 0.2, 0.1]

        # Add subtle deterministic variation across frames
        noise = 0.02 * np.sin(np.arange(12) + t)
        c_vec = np.maximum(0.0, base_chroma + noise)
        c_norm = np.linalg.norm(c_vec)
        if c_norm > 1e-6:
            c_vec /= c_norm

        feat = RichAudioFeatures(
            rms=rms,
            peak=rms * 2.5,
            spectral_flux=0.01 + 0.005 * (1 if (i % 10 == 0) else 0),
            chroma_flux=0.02 if (i % 20 == 0) else 0.001,
            chroma=c_vec.tolist(),
            mel_bands=mel,
        )
        profile.set_frame(t, feat)

    profile.compute_completeness()
    return profile
