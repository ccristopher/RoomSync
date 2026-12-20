"""
roomsync.audio.capture
~~~~~~~~~~~~~~~~~~~~~~~
Cider Audio Analysis & Playback Timing Feasibility Diagnostic.

Provides:
  - WASAPI loopback real-time audio capture via native Windows COM (ctypes)
  - Pure Python real-time energy & frequency band extraction (Bass, Mid, High)
  - Monotonic clock extrapolation for Cider's 1.0-second discrete playback ticks
  - Diagnostic CLI displaying synchronized track position and audio energy meters
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import json
import logging
import math
import sys
import time
from typing import List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Monotonic Playback Extrapolator
# ---------------------------------------------------------------------------


@dataclass
class PlaybackClockState:
    """Represents the real-time estimated position of Cider playback."""

    track_id: Optional[str]
    title: str
    artist: str
    album: str
    state: str  # "playing", "paused", "stopped"
    duration_s: float
    reported_pos_s: float
    extrapolated_pos_s: float
    drift_ms: float
    bpm: Optional[int]
    key: Optional[str]
    is_seek: bool


class CiderPlaybackExtrapolator:
    """Continuous playback estimate from untimestamped, staircase REST positions.

    Changed playing samples supply receipt phases (position - receipt time).
    The highest of the last eight phases favors the least-aged observation;
    one late response cannot pull an established clock backward. A finite
    window lets sustained source-rate changes replace old phase evidence.
    Ordinary phase corrections slew at at most 0.1 song seconds per second
    (0.9--1.1x playback), then stop exactly at the target. This is a clock
    discipline policy, not an acoustic offset or an estimate of HTTP latency.
    """

    def __init__(
        self, seek_threshold_s: float = 0.5, *, phase_window_ticks: int = 8, max_slew_rate: float = 0.1
    ) -> None:
        if phase_window_ticks < 1 or not 0.0 < max_slew_rate < 1.0:
            raise ValueError("phase window must be positive and slew rate between zero and one")
        self.seek_threshold_s = seek_threshold_s
        self._phase_samples = deque(maxlen=phase_window_ticks)
        self._max_slew_rate = max_slew_rate
        self._pending_correction_s = 0.0
        self._anchor_track_pos: Optional[float] = None
        self._anchor_wall_time: Optional[float] = None
        self._last_reported_pos: Optional[float] = None
        self._last_track_id: Optional[str] = None
        self._last_state: Optional[str] = None
        self._last_drift_ms: float = 0.0

    def _reset(self, position: float, now: float) -> None:
        self._anchor_track_pos = position
        self._anchor_wall_time = now
        self._pending_correction_s = 0.0
        self._phase_samples.clear()
        self._phase_samples.append(position - now)
        self._last_drift_ms = 0.0

    def update(
        self,
        track_id: Optional[str],
        state: str,
        reported_pos_s: Optional[float],
        duration_s: Optional[float] = None,
        title: str = "",
        artist: str = "",
        album: str = "",
        bpm: Optional[int] = None,
        key: Optional[str] = None,
        now_perf: Optional[float] = None,
    ) -> PlaybackClockState:
        """Ingest a receipt, preserving continuity except at playback changes.

        No trustworthy sample-generation/audible timestamp is available. Raw
        tick residuals remain diagnostics, not measured audio alignment error.
        Unchanged/missing positions supply no new phase evidence. A backward
        reported step, a report ahead of the prediction by the seek threshold,
        or a sub-threshold step with a large setback is a seek. Skipped polls
        advancing consistently with wall time are not. Seeks indistinguishable
        from staircase jitter or delayed samples remain ambiguous.
        """
        now = time.perf_counter() if now_perf is None else now_perf
        playing = state.lower() == "playing"
        was_playing = self.is_playing
        before = self.get_position(now)
        position = reported_pos_s if reported_pos_s is not None else before
        is_seek = False
        reset = self._anchor_track_pos is None or track_id != self._last_track_id or not playing or not was_playing
        if reset:
            # Pause freezes at the reported position. Resume/track changes discard
            # all old phase evidence and correction debt, including paused time.
            self._reset(position, now)
            extrapolated = position
        else:
            extrapolated = before
            if reported_pos_s is not None and position != self._last_reported_pos:
                discrepancy = position - before
                step = position - self._last_reported_pos if self._last_reported_pos is not None else 0.0
                is_seek = (
                    step < -0.1
                    or discrepancy > self.seek_threshold_s
                    or (step < self.seek_threshold_s and discrepancy < -self.seek_threshold_s)
                )
                if is_seek:
                    self._reset(position, now)
                    extrapolated = position
                else:
                    self._last_drift_ms = discrepancy * 1000.0
                    self._phase_samples.append(position - now)
                    # Materialize the previous slew before installing a new one.
                    # Reads do not consume debt, so call frequency cannot change
                    # progression and corrections cannot accumulate twice.
                    self._anchor_track_pos = before
                    self._anchor_wall_time = now
                    self._pending_correction_s = max(self._phase_samples) + now - before
        self._last_track_id = track_id
        self._last_state = state
        if reported_pos_s is not None:
            self._last_reported_pos = position
        elif reset:
            self._last_reported_pos = None
        return PlaybackClockState(
            track_id=track_id,
            title=title,
            artist=artist,
            album=album,
            state=state,
            duration_s=duration_s or 0.0,
            reported_pos_s=position,
            extrapolated_pos_s=extrapolated,
            drift_ms=self._last_drift_ms,
            bpm=bpm,
            key=key,
            is_seek=is_seek,
        )

    def get_position(self, now_perf: Optional[float] = None) -> float:
        """Read continuous song time; ordinary corrections never step or reverse."""
        if self._anchor_track_pos is None:
            return 0.0
        if not self.is_playing or self._anchor_wall_time is None:
            return self._anchor_track_pos
        now = time.perf_counter() if now_perf is None else now_perf
        elapsed = max(0.0, now - self._anchor_wall_time)
        budget = elapsed * self._max_slew_rate
        correction = max(-budget, min(budget, self._pending_correction_s))
        return max(0.0, self._anchor_track_pos + elapsed + correction)

    @property
    def is_playing(self) -> bool:
        return self._last_state is not None and self._last_state.lower() == "playing"

    @property
    def is_paused(self) -> bool:
        return not self.is_playing

    @property
    def last_drift_ms(self) -> float:
        """Last raw reported-position residual; not acoustic synchronization error."""
        return self._last_drift_ms


# ---------------------------------------------------------------------------
# Audio Feature Extraction (Pure Python)
# ---------------------------------------------------------------------------


@dataclass
class AudioFeatures:
    """Extracted acoustic metrics for a single buffer of PCM audio."""

    rms: float
    bass_rms: float  # Sub-bass + bass (~20-250 Hz)
    mid_rms: float  # Midrange (~250-2500 Hz)
    high_rms: float  # High frequencies (>2500 Hz)
    peak: float  # Peak absolute sample value


class AudioFeatureExtractor:
    """
    Computes real-time audio metrics from raw mono floating-point PCM buffers.
    Uses discrete single-pole IIR filter passes for fast, zero-dependency band separation.
    """

    def __init__(self, sample_rate: int = 48000) -> None:
        self.sample_rate = sample_rate
        # Lowpass filter for bass: cutoff ~250 Hz
        # alpha = 2*pi*dt*fc / (2*pi*dt*fc + 1)
        w_lp = 2.0 * math.pi * 250.0 / sample_rate
        self.alpha_lp = w_lp / (w_lp + 1.0)

        # Highpass filter for highs: cutoff ~2500 Hz
        w_hp = 2.0 * math.pi * 2500.0 / sample_rate
        self.alpha_hp = 1.0 / (w_hp + 1.0)

        self._lp_prev = 0.0
        self._hp_prev_in = 0.0
        self._hp_prev_out = 0.0

    def reset(self) -> None:
        """Reset internal filter history."""
        self._lp_prev = 0.0
        self._hp_prev_in = 0.0
        self._hp_prev_out = 0.0

    def process(self, mono_samples: List[float]) -> AudioFeatures:
        """Process a block of mono float32 samples [-1.0, 1.0]."""
        if not mono_samples:
            return AudioFeatures(rms=0.0, bass_rms=0.0, mid_rms=0.0, high_rms=0.0, peak=0.0)

        n = len(mono_samples)
        sum_sq = 0.0
        peak = 0.0
        bass_sq = 0.0
        high_sq = 0.0

        lp_prev = self._lp_prev
        hp_prev_in = self._hp_prev_in
        hp_prev_out = self._hp_prev_out
        alpha_lp = self.alpha_lp
        alpha_hp = self.alpha_hp

        for s in mono_samples:
            abs_s = abs(s)
            if abs_s > peak:
                peak = abs_s
            sum_sq += s * s

            # 1-pole Lowpass
            lp_out = lp_prev + alpha_lp * (s - lp_prev)
            lp_prev = lp_out
            bass_sq += lp_out * lp_out

            # 1-pole Highpass
            hp_out = alpha_hp * (hp_prev_out + s - hp_prev_in)
            hp_prev_in = s
            hp_prev_out = hp_out
            high_sq += hp_out * hp_out

        self._lp_prev = lp_prev
        self._hp_prev_in = hp_prev_in
        self._hp_prev_out = hp_prev_out

        total_rms = math.sqrt(sum_sq / n)
        bass_rms = math.sqrt(bass_sq / n)
        high_rms = math.sqrt(high_sq / n)

        # Midrange energy is computed from remaining variance
        mid_sq = max(0.0, (total_rms * total_rms) - (bass_rms * bass_rms) - (high_rms * high_rms))
        mid_rms = math.sqrt(mid_sq)

        return AudioFeatures(
            rms=total_rms,
            bass_rms=bass_rms,
            mid_rms=mid_rms,
            high_rms=high_rms,
            peak=peak,
        )


# ---------------------------------------------------------------------------
# Windows WASAPI Loopback Capture (COM via ctypes)
# ---------------------------------------------------------------------------


@dataclass
class AudioPacket:
    """Acquired mono samples plus the device/QPC position of the FIRST sample."""

    samples: List[float]
    device_position: int
    qpc_s: float
    flags: int = 0


class WasapiLoopbackCapture:
    """
    Captures live audio output from the Windows default audio renderer
    using native Core Audio WASAPI Loopback (ctypes COM, zero external dependencies).
    """

    def __init__(self) -> None:
        self._initialized = False
        self._started = False
        self._p_audio_client = None
        self._p_capture_client = None
        self._channels = 2
        self._sample_rate = 48000
        self._client_vt = None
        self._capture_vt = None
        self._get_buffer_fn = None
        self._release_buffer_fn = None
        self._get_packet_size_fn = None
        self._stop_fn = None

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def is_active(self) -> bool:
        return self._started

    def start(self) -> None:
        """Initialize WASAPI loopback client and start audio capture."""
        if sys.platform != "win32":
            raise RuntimeError("WASAPI loopback is only supported on Windows.")

        import ctypes
        from ctypes import wintypes

        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx(None, 0)

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", wintypes.BYTE * 8),
            ]

            def __init__(self, data1, w1, w2, b1, b2, b3, b4, b5, b6, b7, b8):
                super().__init__(data1, w1, w2, (wintypes.BYTE * 8)(b1, b2, b3, b4, b5, b6, b7, b8))

        CLSID_MMDeviceEnumerator = GUID(0xBCDE0395, 0xE52F, 0x467C, 0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E)
        IID_IMMDeviceEnumerator = GUID(0xA95664D2, 0x9614, 0x4F35, 0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6)
        IID_IAudioClient = GUID(0x1CB9AD4C, 0xDBFA, 0x4C32, 0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2)
        IID_IAudioCaptureClient = GUID(0xC8ADBD64, 0xE71E, 0x48A0, 0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17)

        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [
                ("wFormatTag", wintypes.WORD),
                ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD),
            ]

        p_enum = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            23,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(p_enum),
        )
        if hr != 0:
            raise RuntimeError(f"CoCreateInstance MMDeviceEnumerator failed: 0x{hr & 0xFFFFFFFF:X}")

        enum_vt = ctypes.cast(p_enum, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        get_default_endpoint = ctypes.WINFUNCTYPE(
            wintypes.HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )(enum_vt[4])

        p_dev = ctypes.c_void_p()
        hr = get_default_endpoint(p_enum, 0, 0, ctypes.byref(p_dev))
        if hr != 0:
            raise RuntimeError(f"GetDefaultAudioEndpoint failed: 0x{hr & 0xFFFFFFFF:X}")

        dev_vt = ctypes.cast(p_dev, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        activate = ctypes.WINFUNCTYPE(
            wintypes.HRESULT,
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(dev_vt[3])

        p_audio_client = ctypes.c_void_p()
        hr = activate(p_dev, ctypes.byref(IID_IAudioClient), 23, None, ctypes.byref(p_audio_client))
        if hr != 0:
            raise RuntimeError(f"Activate IAudioClient failed: 0x{hr & 0xFFFFFFFF:X}")

        self._p_audio_client = p_audio_client
        client_vt = ctypes.cast(p_audio_client, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        self._client_vt = client_vt

        get_mix_format = ctypes.WINFUNCTYPE(
            wintypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(WAVEFORMATEX))
        )(client_vt[8])
        init_fn = ctypes.WINFUNCTYPE(
            wintypes.HRESULT,
            ctypes.c_void_p,
            ctypes.c_int,
            wintypes.DWORD,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )(client_vt[3])
        get_service = ctypes.WINFUNCTYPE(
            wintypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )(client_vt[14])
        start_fn = ctypes.WINFUNCTYPE(wintypes.HRESULT, ctypes.c_void_p)(client_vt[10])
        self._stop_fn = ctypes.WINFUNCTYPE(wintypes.HRESULT, ctypes.c_void_p)(client_vt[11])

        p_wf = ctypes.POINTER(WAVEFORMATEX)()
        hr = get_mix_format(p_audio_client, ctypes.byref(p_wf))
        if hr != 0:
            raise RuntimeError(f"GetMixFormat failed: 0x{hr & 0xFFFFFFFF:X}")

        self._channels = p_wf.contents.nChannels
        self._sample_rate = p_wf.contents.nSamplesPerSec
        # The decoder below supports IEEE float32 only. Never reinterpret PCM16
        # or an arbitrary extensible subtype as floats.
        wf = p_wf.contents
        float_subtype = bytes.fromhex("0300000000001000800000aa00389b71")
        is_float = wf.wFormatTag == 3 or (
            wf.wFormatTag == 0xFFFE and wf.cbSize >= 22 and ctypes.string_at(p_wf, 40)[24:40] == float_subtype
        )
        if not is_float or wf.wBitsPerSample != 32 or wf.nBlockAlign != self._channels * 4:
            raise RuntimeError("WASAPI endpoint must use IEEE float32; select a compatible output format.")

        # AUDCLNT_SHAREMODE_SHARED = 0, AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
        hr = init_fn(p_audio_client, 0, 0x00020000, 2000000, 0, p_wf, None)
        if hr != 0:
            raise RuntimeError(f"Initialize loopback failed: 0x{hr & 0xFFFFFFFF:X}")

        p_capture = ctypes.c_void_p()
        hr = get_service(p_audio_client, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(p_capture))
        if hr != 0:
            raise RuntimeError(f"GetService IAudioCaptureClient failed: 0x{hr & 0xFFFFFFFF:X}")

        self._p_capture_client = p_capture
        capture_vt = ctypes.cast(p_capture, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        self._capture_vt = capture_vt

        self._get_buffer_fn = ctypes.WINFUNCTYPE(
            wintypes.HRESULT,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_float)),
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        )(capture_vt[3])

        self._release_buffer_fn = ctypes.WINFUNCTYPE(wintypes.HRESULT, ctypes.c_void_p, wintypes.UINT)(capture_vt[4])
        self._get_packet_size_fn = ctypes.WINFUNCTYPE(wintypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT))(
            capture_vt[5]
        )

        hr = start_fn(p_audio_client)
        if hr != 0:
            raise RuntimeError(f"Start audio client failed: 0x{hr & 0xFFFFFFFF:X}")

        self._started = True
        self._initialized = True

    def read_packet(self) -> Optional[List[float]]:
        """Compatibility API for meters. Recorders must use read_timed_packet()."""
        packet = self.read_timed_packet()
        return packet.samples if packet is not None else None

    def read_timed_packet(self) -> Optional[AudioPacket]:
        """
        Read the next available packet from WASAPI loopback, returning mono float samples.
        Returns None if no packet is ready.
        """
        if not self._started or not self._p_capture_client:
            return None

        import ctypes
        from ctypes import wintypes

        packet_size = wintypes.UINT()
        hr = self._get_packet_size_fn(self._p_capture_client, ctypes.byref(packet_size))
        if hr < 0:
            raise RuntimeError(f"WASAPI GetNextPacketSize failed: 0x{hr & 0xFFFFFFFF:X}")
        if packet_size.value == 0:
            return None

        p_data = ctypes.POINTER(ctypes.c_float)()
        num_frames = wintypes.UINT()
        flags = wintypes.DWORD()
        dev_pos = ctypes.c_uint64()
        qpc_pos = ctypes.c_uint64()

        hr = self._get_buffer_fn(
            self._p_capture_client,
            ctypes.byref(p_data),
            ctypes.byref(num_frames),
            ctypes.byref(flags),
            ctypes.byref(dev_pos),
            ctypes.byref(qpc_pos),
        )

        if hr < 0:
            raise RuntimeError(f"WASAPI GetBuffer failed: 0x{hr & 0xFFFFFFFF:X}")
        if num_frames.value == 0:
            return None

        frames = num_frames.value
        channels = self._channels
        mono: List[float] = []

        try:
            # DATA_DISCONTINUITY=1, SILENT=2, TIMESTAMP_ERROR=4.
            # A SILENT packet is acquired audio and may have a NULL data pointer.
            if flags.value & 2:
                mono = [0.0] * frames
            else:
                if not p_data:
                    raise RuntimeError("WASAPI returned NULL data without SILENT flag.")
                mono = [sum(p_data[f * channels + c] for c in range(channels)) / channels for f in range(frames)]
        finally:
            hr = self._release_buffer_fn(self._p_capture_client, frames)
            if hr < 0:
                raise RuntimeError(f"WASAPI ReleaseBuffer failed: 0x{hr & 0xFFFFFFFF:X}")
        return AudioPacket(mono, dev_pos.value, qpc_pos.value / 10_000_000, flags.value)

    def stop(self) -> None:
        """Stop audio capture."""
        if self._started and self._p_audio_client and self._stop_fn:
            try:
                self._stop_fn(self._p_audio_client)
            except Exception:
                pass
            self._started = False


# ---------------------------------------------------------------------------
# CLI & Terminal Visualization
# ---------------------------------------------------------------------------


def _render_meter(val: float, max_val: float = 0.08, width: int = 10) -> str:
    """ASCII bar meter for terminal output."""
    pct = min(1.0, max(0.0, val / max_val))
    filled = int(round(pct * width))
    return "#" * filled + "-" * (width - filled)


def run_diagnose(
    duration: float = 5.0,
    fps: float = 10.0,
    use_wasapi: bool = True,
    use_cider: bool = True,
    as_json: bool = False,
) -> int:
    """
    Run the live audio analysis & timing diagnostic.
    """
    from roomsync.audio.cider import CiderClient, CiderError

    cider_client = CiderClient() if use_cider else None
    extrapolator = CiderPlaybackExtrapolator() if use_cider else None

    wasapi = WasapiLoopbackCapture() if use_wasapi else None
    feature_extractor = None

    if wasapi:
        try:
            wasapi.start()
            feature_extractor = AudioFeatureExtractor(sample_rate=wasapi.sample_rate)
            if not as_json:
                print(
                    f"[WASAPI] Active on Windows default audio output ({wasapi.channels} channels, {wasapi.sample_rate} Hz)"
                )
        except Exception as exc:
            print(f"[WASAPI ERROR] Could not initialize loopback capture: {exc}", file=sys.stderr)
            wasapi = None

    if cider_client and not as_json:
        if cider_client.is_running():
            print(f"[CIDER] Connected to Cider REST API ({cider_client.base_url})")
        else:
            print(f"[CIDER] Warning: Cider does not appear to be running on {cider_client.base_url}")

    if not as_json:
        print("=" * 96)
        print("RoomSync - Cider Audio Analysis & Timing Feasibility Diagnostic")
        print("=" * 96)
        print(
            f"{'Time':<8} | {'Track Pos':<11} | {'Drift':<9} | {'RMS':<7} | {'Bass (250Hz)':<14} | {'Mid (2.5kHz)':<14} | {'High (>2.5k)':<14} | {'State'}"
        )
        print("-" * 96)

    interval = 1.0 / fps
    start_time = time.perf_counter()
    next_frame = start_time

    last_track_query = 0.0
    cached_track = None

    try:
        while True:
            now = time.perf_counter()
            elapsed = now - start_time
            if duration > 0 and elapsed >= duration:
                break

            # Poll Cider periodically (~4 Hz to capture discrete 1s ticks without spamming)
            if cider_client and (now - last_track_query >= 0.25):
                last_track_query = now
                try:
                    cached_track = cider_client.get_playback()
                except CiderError:
                    cached_track = None

            # Update clock extrapolator
            clock = None
            if extrapolator:
                if cached_track:
                    clock = extrapolator.update(
                        track_id=cached_track.identifier,
                        state=cached_track.state,
                        reported_pos_s=cached_track.current_time_s,
                        duration_s=(cached_track.duration_ms / 1000.0) if cached_track.duration_ms else 0.0,
                        title=cached_track.title,
                        artist=cached_track.artist,
                        album=cached_track.album,
                        now_perf=now,
                    )
                else:
                    clock = extrapolator.update(
                        track_id=None,
                        state="idle",
                        reported_pos_s=0.0,
                        now_perf=now,
                    )

            # Read WASAPI loopback audio
            features = AudioFeatures(0.0, 0.0, 0.0, 0.0, 0.0)
            if wasapi and feature_extractor:
                accumulated_mono: List[float] = []
                while True:
                    packet = wasapi.read_packet()
                    if packet is None:
                        break
                    accumulated_mono.extend(packet)
                if accumulated_mono:
                    features = feature_extractor.process(accumulated_mono)

            # Output
            if as_json:
                data = {
                    "time": round(elapsed, 4),
                    "track": {
                        "id": clock.track_id if clock else None,
                        "title": clock.title if clock else None,
                        "artist": clock.artist if clock else None,
                        "state": clock.state if clock else "unknown",
                        "pos_s": round(clock.extrapolated_pos_s, 3) if clock else 0.0,
                        "drift_ms": round(clock.drift_ms, 2) if clock else 0.0,
                        "is_seek": clock.is_seek if clock else False,
                    },
                    "audio": {
                        "rms": round(features.rms, 5),
                        "bass": round(features.bass_rms, 5),
                        "mid": round(features.mid_rms, 5),
                        "high": round(features.high_rms, 5),
                        "peak": round(features.peak, 5),
                    },
                }
                print(json.dumps(data))
            else:
                track_pos_str = f"{clock.extrapolated_pos_s:6.2f}s" if clock else "   -   "
                drift_str = f"{clock.drift_ms:+6.1f}ms" if clock and clock.state == "playing" else "   -   "
                state_str = clock.state if clock else "n/a"
                if clock and clock.is_seek:
                    state_str += " (SEEK)"

                print(
                    f"{elapsed:6.2f}s  | "
                    f"{track_pos_str:<11} | "
                    f"{drift_str:<9} | "
                    f"{features.rms:6.4f} | "
                    f"[{_render_meter(features.bass_rms, 0.05, 10)}] | "
                    f"[{_render_meter(features.mid_rms, 0.05, 10)}] | "
                    f"[{_render_meter(features.high_rms, 0.03, 10)}] | "
                    f"{state_str}"
                )

            # Sleep to maintain fps
            next_frame += interval
            sleep_time = next_frame - time.perf_counter()
            if sleep_time > 0:
                time.sleep(sleep_time)
            else:
                next_frame = time.perf_counter()

    except KeyboardInterrupt:
        if not as_json:
            print("\n[STOP] Diagnostic stopped by user.")
    finally:
        if wasapi:
            wasapi.stop()

    if not as_json:
        print("-" * 96)
        print("[DONE] Audio analysis diagnostic completed successfully.")

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="RoomSync - Cider Audio Analysis Feasibility Diagnostic")
    parser.add_argument(
        "--duration",
        type=float,
        default=5.0,
        help="Diagnostic run duration in seconds (default: 5.0, 0 for continuous)",
    )
    parser.add_argument("--fps", type=float, default=10.0, help="Terminal display rate in Hz (default: 10.0)")
    parser.add_argument("--no-wasapi", action="store_true", help="Disable WASAPI audio loopback capture")
    parser.add_argument("--no-cider", action="store_true", help="Disable Cider playback API queries")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON lines")

    args = parser.parse_args()
    sys.exit(
        run_diagnose(
            duration=args.duration,
            fps=args.fps,
            use_wasapi=not args.no_wasapi,
            use_cider=not args.no_cider,
            as_json=args.json,
        )
    )


if __name__ == "__main__":
    main()
