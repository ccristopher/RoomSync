"""
roomsync.audio.feature_recorder
~~~~~~~~~~~~~~~~~~~~~~~~~
Audio Feature Recorder for Musical Event Analysis.

Provides:
  - Non-destructive, DRM-free audio feature acquisition from Windows WASAPI Loopback
  - Synchronization to Cider / Apple Music playback position via monotonic clock
  - Robust handling of playback pause, seek jumps, track restarts, and song changes
  - Uniform time-binned feature profiles (50 Hz / 20 ms frames)
  - Completeness and coverage validation for full-song analysis
  - Local JSON storage for offline analysis without Cider or BLE hardware

DRM Compliance Notice:
  This module strictly records low-dimensional numerical acoustic features
  (RMS energy, 3-band frequency energy, peak amplitude, and signal derivatives).
  It never captures, stores, downloads, or decompresses raw audio or protected streams.

System Audio Notice:
  Windows Core Audio WASAPI Loopback captures the default audio endpoint.
  System notifications, chimes, or background media playing concurrently will mix
  into the recorded energy profile. For optimal analysis, mute non-music applications.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from roomsync.audio.capture import (
    AudioFeatureExtractor,
    AudioFeatures,
    CiderPlaybackExtrapolator,
    WasapiLoopbackCapture,
)
from roomsync.audio.cider import CiderClient, CiderTrack

logger = logging.getLogger(__name__)

DEFAULT_TIME_STEP_S = 0.02  # 50 Hz frame rate (20 ms temporal resolution)
DEFAULT_SAMPLE_RATE_HZ = 48000
MIN_COMPLETENESS_COVERAGE_PCT = 100.0
MAX_PERMISSIBLE_INTERIOR_GAP_S = 0.0
DEFAULT_PROFILES_DIR = Path("features")


# ---------------------------------------------------------------------------
# Validation Errors & Reports
# ---------------------------------------------------------------------------


class ProfileValidationError(ValueError):
    """Base exception for profile completeness, integrity, or metadata mismatch errors."""

    pass


class IncompleteProfileError(ProfileValidationError):
    """Raised when an incomplete or truncated profile is supplied for full show generation."""

    pass


@dataclass
class ProfileValidationReport:
    """Detailed audit report of profile completeness and consistency."""

    is_valid: bool
    title: str
    artist: str
    duration_s: float
    coverage_pct: float
    recorded_frames: int
    total_frames: int
    leading_void_s: float
    trailing_void_s: float
    missing_regions: List[Tuple[float, float]] = field(default_factory=list)
    suspicious_gaps: List[Tuple[float, float, float]] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)

    usable_duration_s: float = 0.0
    track_id: Optional[str] = None
    alignment: Any = "unknown"
    warnings: List[str] = field(default_factory=list)
    frame_states: Dict[str, int] = field(default_factory=dict)
    full_song_suitable: bool = False

    def summary(self) -> str:
        lines = [
            f"Profile Audit for '{self.artist} - {self.title}':",
            f"  Status        : {'VALID' if self.is_valid else 'REJECTED (Incomplete)'}",
            f"  Coverage      : {self.coverage_pct:.2f}% ({self.recorded_frames}/{self.total_frames} frames)",
            f"  Track ID      : {self.track_id or 'unverified'}",
            f"  Usable        : {self.usable_duration_s:.3f}s",
            f"  Alignment     : {self.alignment}",
            f"  Frame States  : {self.frame_states}",
            f"  Duration      : {self.duration_s:.2f}s",
            f"  Leading Void  : {self.leading_void_s:.2f}s",
            f"  Trailing Void : {self.trailing_void_s:.2f}s",
        ]
        if self.missing_regions:
            lines.append(f"  Missing Regions: {len(self.missing_regions)} unrecorded region(s)")
            for start, end in self.missing_regions[:4]:
                lines.append(f"    * {start:.2f}s - {end:.2f}s (dur={end - start:.2f}s)")
            if len(self.missing_regions) > 4:
                lines.append(f"    * ... and {len(self.missing_regions) - 4} more region(s)")
        if self.suspicious_gaps:
            lines.append(f"  Suspicious Interior Gaps: {len(self.suspicious_gaps)}")
            for start, end, dur in self.suspicious_gaps[:3]:
                lines.append(f"    * {start:.2f}s - {end:.2f}s ({dur:.2f}s)")
        if self.reasons:
            lines.append("  Rejection Reasons:")
            for r in self.reasons:
                lines.append(f"    - {r}")
        for warning in self.warnings:
            lines.append(f"  Note          : {warning}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Data Models: Song Feature Profile
# ---------------------------------------------------------------------------


@dataclass
class SongFeatureProfile:
    """
    Compact, locally stored numerical feature timeline for a single song.

    All channels are mapped onto a uniform time grid (time_step_s) representing
    the song's internal playback position.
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
    created_at: str = ""
    is_complete: bool = False
    coverage_pct: float = 0.0
    max_interior_gap_s: float = 0.0

    times: List[float] = field(default_factory=list)
    rms: List[float] = field(default_factory=list)
    bass: List[float] = field(default_factory=list)
    mid: List[float] = field(default_factory=list)
    high: List[float] = field(default_factory=list)
    peak: List[float] = field(default_factory=list)
    valid: List[bool] = field(default_factory=list)
    integrity: Dict[str, Any] = field(default_factory=dict)
    observed: List[bool] = field(default_factory=list)

    @property
    def frame_states(self) -> List[str]:
        return [
            "valid" if v else "missing" if i < len(self.observed) and self.observed[i] else "unobserved"
            for i, v in enumerate(self.valid)
        ]

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat()
        if self.duration_s > 0 and not self.times and self.time_step_s > 0:
            self._init_grid(self.duration_s)

    def _init_grid(self, duration_s: float) -> None:
        """Initialize empty uniform time grid up to duration_s."""
        self.duration_s = max(0.0, float(duration_s))
        num_frames = max(1, int(math.ceil(self.duration_s / self.time_step_s)))
        self.times = [round(i * self.time_step_s, 4) for i in range(num_frames)]
        self.rms = [0.0] * num_frames
        self.bass = [0.0] * num_frames
        self.mid = [0.0] * num_frames
        self.high = [0.0] * num_frames
        self.peak = [0.0] * num_frames
        self.valid = [False] * num_frames
        self.observed = [False] * num_frames

    @property
    def total_frames(self) -> int:
        return len(self.times)

    @property
    def recorded_frames(self) -> int:
        return sum(1 for v in self.valid if v)

    def set_frame(self, time_s: float, features: AudioFeatures) -> int:
        """
        Record a feature measurement into the time grid at the appropriate bin.
        Returns the bin index updated.
        """
        if self.time_step_s <= 0:
            return -1

        bin_idx = int(math.floor(time_s / self.time_step_s + 1e-7))
        if bin_idx < 0:
            return -1

        # Catalog bounds are immutable; pre-roll and tail are never song coverage.
        if time_s < 0 or time_s >= self.duration_s or bin_idx >= len(self.times):
            return -1

        self.rms[bin_idx] = float(features.rms)
        self.bass[bin_idx] = float(features.bass_rms)
        self.mid[bin_idx] = float(features.mid_rms)
        self.high[bin_idx] = float(features.high_rms)
        self.peak[bin_idx] = float(features.peak)
        self.valid[bin_idx] = True
        if len(self.observed) == len(self.valid):
            self.observed[bin_idx] = True

        return bin_idx

    def compute_completeness(self) -> Tuple[float, float, bool]:
        report = self.validate_completeness()
        self.coverage_pct = round(report.coverage_pct, 2)
        self.max_interior_gap_s = round(
            max((b - a for a, b in report.missing_regions if a > 0 and b < self.duration_s), default=0), 6
        )
        self.is_complete = report.is_valid
        return self.coverage_pct, self.max_interior_gap_s, self.is_complete

    def interpolate_interior_gaps(self, max_gap_frames: int = 6) -> int:
        """Missing acquisitions must never become measured audio or valid frames."""
        return 0

    def validate_completeness(
        self, min_coverage_pct=100.0, max_gap_s=0.0, max_trailing_void_s=0.0, max_leading_void_s=0.0
    ):
        from roomsync.audio.profile_integrity import validate_profile

        return validate_profile(self, min_coverage_pct, max_gap_s, max_trailing_void_s, max_leading_void_s)

    def compute_derived_signals(self) -> Dict[str, List[float]]:
        """
        Compute first-order difference and novelty signals across time.

        Returns:
          - rms_delta: [E(t) - E(t-1)]
          - bass_delta: [B(t) - B(t-1)]
          - high_delta: [H(t) - H(t-1)]
          - spectral_flux: max(0, dB) + max(0, dM) + max(0, dH)
          - energy_flux: max(0, dRMS)
        """
        n = len(self.times)
        if n == 0:
            return {
                "rms_delta": [],
                "bass_delta": [],
                "high_delta": [],
                "spectral_flux": [],
                "energy_flux": [],
            }

        rms_delta = [0.0] * n
        bass_delta = [0.0] * n
        high_delta = [0.0] * n
        spectral_flux = [0.0] * n
        energy_flux = [0.0] * n

        for i in range(1, n):
            d_rms = self.rms[i] - self.rms[i - 1]
            d_bass = self.bass[i] - self.bass[i - 1]
            d_mid = self.mid[i] - self.mid[i - 1]
            d_high = self.high[i] - self.high[i - 1]

            rms_delta[i] = d_rms
            bass_delta[i] = d_bass
            high_delta[i] = d_high

            energy_flux[i] = max(0.0, d_rms)
            spectral_flux[i] = max(0.0, d_bass) + max(0.0, d_mid) + max(0.0, d_high)

        return {
            "rms_delta": rms_delta,
            "bass_delta": bass_delta,
            "high_delta": high_delta,
            "spectral_flux": spectral_flux,
            "energy_flux": energy_flux,
        }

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
            "created_at": self.created_at,
            "is_complete": self.is_complete,
            "coverage_pct": self.coverage_pct,
            "max_interior_gap_s": self.max_interior_gap_s,
            "total_frames": len(self.times),
            "recorded_frames": self.recorded_frames,
            "channels": {
                "times": [round(t, 4) for t in self.times],
                "rms": [round(v, 5) for v in self.rms],
                "bass": [round(v, 5) for v in self.bass],
                "mid": [round(v, 5) for v in self.mid],
                "high": [round(v, 5) for v in self.high],
                "peak": [round(v, 5) for v in self.peak],
                "valid": self.valid,
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> SongFeatureProfile:
        """Reconstruct profile from JSON dictionary."""
        meta = data.get("metadata", {})
        channels = data.get("channels") or data.get("features", {})
        title = data.get("title") or meta.get("title", "")
        artist = data.get("artist") or meta.get("artist", "")
        album = data.get("album") or meta.get("album", "")
        duration_s = float(data.get("duration_s") or meta.get("duration_sec", 0.0))

        def _get_list(key: str) -> List[float]:
            raw = channels.get(key, [])
            if isinstance(raw, dict):
                return [float(x) for x in raw.get("values", [])]
            return [float(x) for x in raw]

        times_raw = channels.get("times", [])
        if isinstance(times_raw, dict):
            times_list = [float(x) for x in times_raw.get("values", [])]
        elif not times_raw and isinstance(channels.get("rms"), dict) and "times" in channels["rms"]:
            times_list = [float(x) for x in channels["rms"]["times"]]
        else:
            times_list = [float(x) for x in times_raw]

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
            created_at=str(data.get("created_at", "")),
            is_complete=bool(data.get("is_complete", False)),
            coverage_pct=float(data.get("coverage_pct", 0.0)),
            max_interior_gap_s=float(data.get("max_interior_gap_s", 0.0)),
        )

        profile.times = times_list
        profile.rms = _get_list("rms")
        profile.bass = _get_list("bass")
        profile.mid = _get_list("mid")
        profile.high = _get_list("high")
        profile.peak = _get_list("peak")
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
            "Saved feature profile to %s (%d frames, %.1f%% coverage)", target_path, len(self.times), self.coverage_pct
        )
        return target_path

    @classmethod
    def load_json(cls, path: Path | str) -> SongFeatureProfile:
        """Load profile from JSON file."""
        target_path = Path(path)
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return cls.from_dict(data)

    def get_summary_text(self) -> str:
        """Generate human-readable diagnostic summary text."""
        self.compute_completeness()
        status_tag = "[COMPLETE]" if self.is_complete else "[INCOMPLETE]"
        lines = [
            f"Song Feature Profile: {self.artist} - '{self.title}' {status_tag}",
            f"  Album:            {self.album or 'N/A'}",
            f"  Track ID:         {self.track_id or 'N/A'}",
            f"  Cider Identifier: {self.cider_identifier or 'N/A'}",
            f"  Duration:         {self.duration_s:.2f}s ({len(self.times)} frames @ {1.0 / self.time_step_s:.0f} Hz)",
            f"  Coverage:         {self.coverage_pct:.1f}% ({self.recorded_frames}/{self.total_frames} frames)",
            f"  Max Interior Gap: {self.max_interior_gap_s:.2f}s",
            f"  BPM / Key:        {self.bpm or 'N/A'} BPM / {self.key or 'N/A'}",
        ]
        if self.rms:
            mean_rms = sum(self.rms) / max(1, len(self.rms))
            max_rms = max(self.rms)
            max_bass = max(self.bass)
            max_high = max(self.high)
            lines.append(
                f"  Energy Ranges:    Mean RMS={mean_rms:.4f}, Peak RMS={max_rms:.4f}, Max Bass={max_bass:.4f}, Max High={max_high:.4f}"
            )
        return "\n".join(lines)


def validate_profile_consistency(
    profile: SongFeatureProfile,
    rich_profile: Any,
    max_duration_delta_s: float = 2.0,
) -> Tuple[bool, List[str]]:
    """
    Validate that a 3-band feature profile and rich harmonic profile match in
    identity (artist, title) and duration before structural fusion.
    """
    mismatches: List[str] = []
    other_id = getattr(rich_profile, "track_id", None) or getattr(rich_profile, "integrity", {}).get("track_id")
    if profile.track_id and other_id and profile.track_id != other_id:
        mismatches.append("Catalog track ID mismatch between analysis inputs.")
    other_album = getattr(rich_profile, "album", None)
    if profile.album and other_album and profile.album.strip().casefold() != other_album.strip().casefold():
        mismatches.append("Album mismatch between analysis inputs.")
    # Artist check
    p_artist = (profile.artist or "").strip().lower()
    r_artist = (getattr(rich_profile, "artist", "") or "").strip().lower()
    if p_artist and r_artist and p_artist != r_artist:
        mismatches.append(f"Artist mismatch: 3-band='{profile.artist}' vs rich='{getattr(rich_profile, 'artist', '')}'")

    # Title check
    p_title = (profile.title or "").strip().lower()
    r_title = (getattr(rich_profile, "title", "") or "").strip().lower()
    if p_title and r_title and p_title != r_title:
        mismatches.append(f"Title mismatch: 3-band='{profile.title}' vs rich='{getattr(rich_profile, 'title', '')}'")

    # Duration check
    p_dur = profile.duration_s
    r_dur = getattr(rich_profile, "duration_s", 0.0)
    if p_dur > 0 and r_dur > 0:
        delta = abs(p_dur - r_dur)
        if delta > max_duration_delta_s:
            mismatches.append(
                f"Duration mismatch: 3-band={p_dur:.2f}s vs rich={r_dur:.2f}s (delta={delta:.2f}s exceeds {max_duration_delta_s:.1f}s)"
            )

    return (len(mismatches) == 0, mismatches)


# ---------------------------------------------------------------------------
# Feature Recorder Engine
# ---------------------------------------------------------------------------


class SongFeatureRecorder:
    """
    Coordinates real-time audio feature acquisition from Windows WASAPI loopback
    and synchronization to Cider playback position.
    """

    def __init__(
        self,
        cider_client: Optional[CiderClient] = None,
        wasapi_capture: Optional[WasapiLoopbackCapture] = None,
        time_step_s: float = DEFAULT_TIME_STEP_S,
        output_dir: Path | str = DEFAULT_PROFILES_DIR,
    ) -> None:
        self.cider_client = cider_client
        self.wasapi = wasapi_capture
        self.time_step_s = time_step_s
        self.output_dir = Path(output_dir)
        self.extrapolator = CiderPlaybackExtrapolator(seek_threshold_s=0.5)
        self.feature_extractor: Optional[AudioFeatureExtractor] = None

        self.current_profile: Optional[SongFeatureProfile] = None
        self.saved_profiles: Dict[str, SongFeatureProfile] = {}
        self._last_track_identifier: Optional[str] = None
        self._is_recording = False
        self._total_packets_processed = 0

    def start(self) -> None:
        """Start audio capture hardware and extractor."""
        if self.wasapi and not self.wasapi.is_active:
            self.wasapi.start()
            self.feature_extractor = AudioFeatureExtractor(sample_rate=self.wasapi.sample_rate)
        elif self.wasapi and self.feature_extractor is None:
            self.feature_extractor = AudioFeatureExtractor(sample_rate=self.wasapi.sample_rate)
        self._is_recording = True

    def stop(self) -> None:
        """Stop audio capture."""
        self._is_recording = False
        if self.wasapi and self.wasapi.is_active:
            self.wasapi.stop()

    def process_step(self, cider_track=None, mono_samples=None, now_perf=None):
        from roomsync.audio.capture_timeline import process_step

        return process_step(self, cider_track, mono_samples, now_perf)

    def _handle_track_change(self, track: CiderTrack) -> None:
        """Handle track transition by saving previous profile and allocating new one."""
        if self.current_profile and self.current_profile.recorded_frames > 0:
            logger.info("Track change detected; finalizing profile for '%s'", self.current_profile.title)
            self.current_profile.compute_completeness()
            self.saved_profiles[self.current_profile.cider_identifier] = self.current_profile
        dur_s = (track.duration_ms / 1000.0) if track.duration_ms else 0.0
        sr = self.wasapi.sample_rate if self.wasapi else DEFAULT_SAMPLE_RATE_HZ

        self.current_profile = SongFeatureProfile(
            title=track.title,
            artist=track.artist,
            album=track.album,
            track_id=track.track_id,
            cider_identifier=track.identifier,
            duration_s=dur_s,
            sample_rate_hz=sr,
            time_step_s=self.time_step_s,
        )
        self._last_track_identifier = track.identifier
        logger.info("Initialized feature profile for '%s' (duration: %.1fs)", track.title, dur_s)


# ---------------------------------------------------------------------------
# Synthetic Profile Generator (For Offline Testing & Benchmarking)
# ---------------------------------------------------------------------------


def generate_synthetic_profile(
    title: str = "Synthetic Test Track",
    artist: str = "RoomSync Benchmark",
    duration_s: float = 60.0,
    time_step_s: float = DEFAULT_TIME_STEP_S,
    buildup_start_s: float = 15.0,
    buildup_duration_s: float = 5.0,
    drop_start_s: float = 20.0,
    drop_duration_s: float = 10.0,
    breakdown_start_s: float = 35.0,
    accent_timestamps: Optional[List[float]] = None,
) -> SongFeatureProfile:
    """
    Generate a mathematically well-defined synthetic SongFeatureProfile
    for unit testing and pipeline verification without live audio hardware.
    """
    profile = SongFeatureProfile(
        title=title,
        artist=artist,
        album="Benchmark Album",
        duration_s=duration_s,
        time_step_s=time_step_s,
    )

    if accent_timestamps is None:
        accent_timestamps = [5.0, 10.0, 22.0, 25.0]

    num_frames = profile.total_frames
    for i in range(num_frames):
        t = profile.times[i]

        # Base verse ambient energy
        rms_val = 0.020 + 0.003 * math.sin(t * 1.5)
        bass_val = 0.010 + 0.002 * math.cos(t * 1.2)
        mid_val = 0.012
        high_val = 0.006

        # Buildup / crescendo riser
        if buildup_start_s <= t < (buildup_start_s + buildup_duration_s):
            progress = (t - buildup_start_s) / buildup_duration_s
            rms_val += progress * 0.045
            high_val += progress * 0.025
            mid_val += progress * 0.020

        # Drop / peak energy section
        elif drop_start_s <= t < (drop_start_s + drop_duration_s):
            rms_val = 0.080 + 0.005 * math.sin(t * 4.0)
            bass_val = 0.055 + 0.010 * math.sin(t * 3.0)
            mid_val = 0.035
            high_val = 0.025

        # Breakdown / quiet section
        elif t >= breakdown_start_s:
            rms_val = 0.008 + 0.001 * math.sin(t)
            bass_val = 0.003
            mid_val = 0.005
            high_val = 0.002

        # Percussive accents / transients
        for acc_t in accent_timestamps:
            if abs(t - acc_t) < (time_step_s * 1.2):
                rms_val += 0.050
                high_val += 0.040
                bass_val += 0.030

        profile.rms[i] = rms_val
        profile.bass[i] = bass_val
        profile.mid[i] = mid_val
        profile.high[i] = high_val
        profile.peak[i] = rms_val * 1.6
        profile.valid[i] = True

    profile.compute_completeness()
    return profile
