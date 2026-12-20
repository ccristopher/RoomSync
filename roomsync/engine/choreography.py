"""
roomsync.engine.choreography
~~~~~~~~~~~~~~~~~~~~~
First Concert Choreography Prototype.

Provides a monotonic timeline playback scheduler with seek handling, pause/resume,
and stale cue skipping, along with timeline clocks (Monotonic, Simulated, and Cider).

Core show-definition models (ChoreographyTimeline, ChoreographyCue, etc.) and
serialization helpers are defined in `roomsync.engine.show_model` and re-exported here
for full backward compatibility.
"""

from __future__ import annotations

import asyncio
import colorsys
from dataclasses import dataclass, field, replace
import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from roomsync.engine import timing_diagnostics as timing
from roomsync.audio.capture import CiderPlaybackExtrapolator, PlaybackClockState
from roomsync.audio.cider import CiderTrack, CiderError
from roomsync.engine.effects import (
    EffectConfig,
    ActiveEffect,
    ActiveBloomEffect,
    ActiveImpactEffect,
    ActiveSweepEffect,
    EffectFrame,
    create_active_effect,
)
from roomsync.engine.spatial import strip_effect_frame, STRIP_FRAME_INTERVAL, STRIP_MASK
from roomsync.engine.transition import (
    smoothstep,
    interpolate_color,
)
from roomsync.hardware.unified import UnifiedLightingController, DeviceUpdateResult

# Re-export show-definition models, constants, and helpers from roomsync.engine.show_model
from roomsync.engine.show_model import (
    ROLE_PRIMARY_ATMOSPHERE,
    ROLE_ACCENT_MOVEMENT,
    ROLE_BACKGROUND_SCENE,
    EASING_MAP,
    resolve_easing,
    DeviceLightingTarget,
    AccentConfig,
    ChoreographyCue,
    ChoreographySection,
    ChoreographyTimeline,
    generate_contrast_accent,
    load_timeline_json,
    save_timeline_json,
    find_matching_timeline,
    DEFAULT_CONCERT_PROTOTYPE_TIMELINE,
    format_timeline_preview,
)

logger = logging.getLogger(__name__)

__all__ = [
    # Re-exported from show_model
    "ROLE_PRIMARY_ATMOSPHERE",
    "ROLE_ACCENT_MOVEMENT",
    "ROLE_BACKGROUND_SCENE",
    "EASING_MAP",
    "resolve_easing",
    "DeviceLightingTarget",
    "AccentConfig",
    "ChoreographyCue",
    "ChoreographySection",
    "ChoreographyTimeline",
    "generate_contrast_accent",
    "load_timeline_json",
    "save_timeline_json",
    "find_matching_timeline",
    "DEFAULT_CONCERT_PROTOTYPE_TIMELINE",
    "format_timeline_preview",
    # Playback runtime machinery & clocks
    "TimelineClock",
    "SimulatedClock",
    "MonotonicClock",
    "CiderTimelineClock",
    "PlayerTelemetry",
    "ActiveAccent",
    "ChoreographyPlayer",
]


def _rgb_distance(a: Tuple[int, int, int], b: Tuple[int, int, int]) -> float:
    """Euclidean RGB distance between two 8-bit colors."""
    return math.sqrt(float(a[0] - b[0]) ** 2 + float(a[1] - b[1]) ** 2 + float(a[2] - b[2]) ** 2)


def _lift_and_specular(
    rgb: Tuple[int, int, int],
    *,
    lift_value: float = 1.0,
    specular_blend: float = 0.0,
    min_saturation: Optional[float] = None,
) -> Tuple[int, int, int]:
    """Lift HSV value (and optionally saturation / specular peak) of a palette color."""
    r, g, b = (max(0.0, min(1.0, c / 255.0)) for c in rgb[:3])
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    s_new = max(s, min_saturation) if min_saturation is not None else s
    s_new = max(0.0, min(1.0, s_new))
    v_new = max(v, lift_value)
    rf, gf, bf = colorsys.hsv_to_rgb(h, s_new, v_new)
    out = (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255)))
    if specular_blend > 0.0:
        w = max(0.0, min(1.0, specular_blend))
        out = (
            int(round(out[0] + (255 - out[0]) * w)),
            int(round(out[1] + (255 - out[1]) * w)),
            int(round(out[2] + (255 - out[2]) * w)),
        )
    return out


def _select_palette_contrast_color(
    base_rgb: Tuple[int, int, int],
    candidates: List[Any],
    *,
    lift_value: float = 1.0,
    specular_blend: float = 0.30,
    min_dist: float = 110.0,
    boost_pale_sat: bool = False,
) -> Tuple[int, int, int]:
    """Pick the highest-priority palette-native color that strongly contrasts with base_rgb."""
    parsed: List[Tuple[int, int, int]] = []
    for raw in candidates:
        if raw is not None and len(raw) >= 3:
            parsed.append(
                (
                    max(0, min(255, int(raw[0]))),
                    max(0, min(255, int(raw[1]))),
                    max(0, min(255, int(raw[2]))),
                )
            )
    if not parsed:
        parsed.append(base_rgb)

    br, bg, bb = (max(0.0, min(1.0, c / 255.0)) for c in base_rgb[:3])
    _, bs, bv = colorsys.rgb_to_hsv(br, bg, bb)
    pale_base = boost_pale_sat and bv > 0.78 and bs < 0.35
    eff_specular = 0.0 if pale_base else specular_blend

    transformed: List[Tuple[int, int, int]] = []
    for c in parsed:
        if pale_base:
            cr, cg, cb = (max(0.0, min(1.0, ch / 255.0)) for ch in c)
            _, cs, _ = colorsys.rgb_to_hsv(cr, cg, cb)
            min_s = min(1.0, max(0.65, cs * 1.35))
        else:
            min_s = None
        transformed.append(
            _lift_and_specular(
                c,
                lift_value=lift_value,
                specular_blend=eff_specular,
                min_saturation=min_s,
            )
        )

    chosen = next((c for c in transformed if _rgb_distance(c, base_rgb) >= min_dist), None)
    if chosen is None:
        chosen = max(transformed, key=lambda c: _rgb_distance(c, base_rgb))

    # Monochromatic or very close palettes get a +150 deg complementary hue anchor at full value
    if _rgb_distance(chosen, base_rgb) < 85.0:
        best_raw = max(parsed, key=lambda c: _rgb_distance(c, base_rgb))
        rr, rg, rb = (max(0.0, min(1.0, ch / 255.0)) for ch in best_raw)
        rh, rs, _ = colorsys.rgb_to_hsv(rr, rg, rb)
        comp_h = (rh + 150.0 / 360.0) % 1.0
        rf, gf, bf = colorsys.hsv_to_rgb(comp_h, min(1.0, max(0.75, rs)), 1.0)
        comp_rgb = (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255)))
        if _rgb_distance(comp_rgb, base_rgb) > _rgb_distance(chosen, base_rgb):
            chosen = comp_rgb
    return chosen


# ---------------------------------------------------------------------------
# Timeline Clocks (Monotonic, Simulated, and Cider)
# ---------------------------------------------------------------------------


class TimelineClock(Protocol):
    """Protocol for time sources driving choreography playback."""

    def current_time(self) -> float:
        """Current playback position in track seconds."""
        ...

    def is_paused(self) -> bool:
        """True if playback is currently paused."""
        ...


class SimulatedClock:
    """
    Controllable test clock for deterministic timing verification without real delays.
    Allows exact stepping, pausing, and seeking in automated unit tests.
    """

    def __init__(self, start_time: float = 0.0) -> None:
        self._time = float(start_time)
        self._paused = False

    def current_time(self) -> float:
        return self._time

    def is_paused(self) -> bool:
        return self._paused

    def set_time(self, time_s: float) -> None:
        self._time = max(0.0, float(time_s))

    def advance(self, dt: float) -> float:
        if not self._paused:
            self._time += max(0.0, float(dt))
        return self._time

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False


class MonotonicClock:
    """
    Real-time clock driven by Python's monotonic high-resolution timer.
    Supports play, pause, resume, seek, and playback speed scaling.
    """

    def __init__(self, start_time: float = 0.0, speed: float = 1.0) -> None:
        self.speed = max(0.1, float(speed))
        self._anchor_track_pos = max(0.0, float(start_time))
        self._anchor_wall_time = time.monotonic()
        self._paused = False
        self._pause_track_pos = self._anchor_track_pos

    def current_time(self) -> float:
        if self._paused:
            return self._pause_track_pos
        wall_elapsed = time.monotonic() - self._anchor_wall_time
        return self._anchor_track_pos + (wall_elapsed * self.speed)

    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        if not self._paused:
            self._pause_track_pos = self.current_time()
            self._paused = True

    def resume(self) -> None:
        if self._paused:
            self._anchor_track_pos = self._pause_track_pos
            self._anchor_wall_time = time.monotonic()
            self._paused = False

    def seek(self, time_s: float) -> None:
        new_pos = max(0.0, float(time_s))
        if self._paused:
            self._pause_track_pos = new_pos
        else:
            self._anchor_track_pos = new_pos
            self._anchor_wall_time = time.monotonic()


class CiderTimelineClock:
    """
    Real-time clock synchronized directly to Apple Music / Cider playback.

    Connects ChoreographyPlayer to Cider:
      - Continuous monotonic extrapolation between discrete 1-second REST ticks
      - Steady-state drift measurement
      - Automatic seek detection and backward/forward jump handling
      - Pause and resume tracking without phantom drift
      - Track matching against expected timeline to detect track changes
      - Non-blocking background polling task via asyncio.to_thread
    """

    def __init__(
        self,
        cider_client: Optional[Any] = None,
        expected_track_id: Optional[str] = None,
        expected_title: Optional[str] = None,
        expected_artist: Optional[str] = None,
        timeline: Optional[ChoreographyTimeline] = None,
        seek_threshold_s: float = 0.5,
    ) -> None:
        self.cider_client = cider_client
        self.extrapolator = CiderPlaybackExtrapolator(seek_threshold_s=seek_threshold_s)
        self.expected_track_id = expected_track_id
        self.expected_title = expected_title
        self.expected_artist = expected_artist
        self.timeline = timeline

        if timeline and not self.expected_title:
            self.expected_title = timeline.title
        if timeline and not self.expected_artist:
            self.expected_artist = timeline.artist
        if timeline and not self.expected_track_id and timeline.metadata.get("track_id"):
            self.expected_track_id = str(timeline.metadata["track_id"])

        self.current_track: Optional[CiderTrack] = None
        self.current_clock_state: Optional[PlaybackClockState] = None
        self._seek_detected: bool = False
        self._polling_task: Optional[asyncio.Task] = None
        self._polling_stop = asyncio.Event()

    def current_time(self, now_perf: Optional[float] = None) -> float:
        """Current extrapolated playback position in track seconds."""
        return self.extrapolator.get_position(now_perf=now_perf)

    def is_paused(self) -> bool:
        """True if playback is currently paused or inactive."""
        return self.extrapolator.is_paused

    def has_seeked(self) -> bool:
        """Consume a seek/resume discontinuity requiring base-scene reconstruction."""
        val = self._seek_detected
        self._seek_detected = False
        return val

    @property
    def drift_ms(self) -> float:
        """Current drift between extrapolated clock and reported Cider REST tick."""
        return self.extrapolator.last_drift_ms

    def is_track_matched(self) -> bool:
        """
        Check if the currently playing Cider track matches the expected track / timeline.
        Returns False if no track is playing or if an unrelated song is detected.
        """
        if not self.current_track or not self.current_track.title:
            return False

        if self.timeline:
            return self.timeline.matches_track(
                track_id=self.current_track.track_id,
                title=self.current_track.title,
                artist=self.current_track.artist,
                identifier=self.current_track.identifier,
            )

        if self.expected_track_id and self.current_track.track_id:
            if str(self.expected_track_id).strip() == str(self.current_track.track_id).strip():
                return True

        if self.expected_title:
            exp_t = self.expected_title.strip().lower()
            cur_t = self.current_track.title.strip().lower()
            if exp_t in cur_t or cur_t in exp_t:
                return True

        return True

    def update_from_track(
        self,
        track: Optional[CiderTrack],
        now_perf: Optional[float] = None,
    ) -> PlaybackClockState:
        """
        Ingest a CiderTrack sample and update monotonic extrapolation state.
        Safe to call from test suites or live polling loops.
        """
        timing_on = timing.enabled()
        if timing_on:
            received = time.perf_counter() if now_perf is None else now_perf
            before = self.current_time(now_perf=received)
            previous = self.current_track
        resuming = (
            self.current_clock_state is not None
            and self.is_paused()
            and track is not None
            and track.state.lower() == "playing"
        )
        self.current_track = track
        if track:
            clock_state = self.extrapolator.update(
                track_id=track.identifier,
                state=track.state,
                reported_pos_s=track.current_time_s,
                duration_s=(track.duration_ms / 1000.0) if track.duration_ms else 0.0,
                title=track.title,
                artist=track.artist,
                album=track.album,
                now_perf=now_perf,
            )
        else:
            clock_state = self.extrapolator.update(
                track_id=None,
                state="idle",
                reported_pos_s=0.0,
                now_perf=now_perf,
            )

        self.current_clock_state = clock_state
        if clock_state.is_seek or resuming:
            # Resume reconstructs base state and skips expired/old overlays even
            # when the reported position is less than the player's jump threshold.
            self._seek_detected = True

        if timing_on:
            timing.emit(
                "playback_sample",
                sample_mono_s=received,
                reported_song_s=clock_state.reported_pos_s,
                previous_estimate_song_s=before,
                corrected_song_s=clock_state.extrapolated_pos_s,
                correction_ms=(clock_state.extrapolated_pos_s - before) * 1000,
                drift_ms=clock_state.drift_ms,
                is_seek=clock_state.is_seek,
                state=clock_state.state,
                track_id=clock_state.track_id,
                state_changed=previous is None or track is None or previous.state != track.state,
                track_changed=previous is None or track is None or previous.identifier != track.identifier,
            )
        return clock_state

    async def poll_once(self) -> Optional[PlaybackClockState]:
        """Poll Cider once asynchronously without blocking the event loop."""
        if not self.cider_client:
            return None
        try:
            request_start = time.perf_counter()
            timing.emit("playback_request")
            if timing.enabled():

                def observed_request():
                    started = time.perf_counter()
                    timing.emit("playback_http_start", worker_queue_wait_ms=(started - request_start) * 1000)
                    try:
                        return self.cider_client.get_playback()
                    finally:
                        timing.emit("playback_http_end", elapsed_ms=(time.perf_counter() - started) * 1000)

                track = await asyncio.to_thread(observed_request)
            else:
                track = await asyncio.to_thread(self.cider_client.get_playback)
            timing.emit("playback_response", request_ms=(time.perf_counter() - request_start) * 1000)
            return self.update_from_track(track)
        except CiderError as exc:
            timing.emit("playback_error", error_type=type(exc).__name__)
            logger.debug("Cider poll error: %s", exc)
            return self.update_from_track(None)

    async def _poll_loop(self, interval_s: float = 0.25) -> None:
        """Background loop to periodically query Cider and maintain extrapolation sync."""
        while not self._polling_stop.is_set():
            await self.poll_once()
            try:
                await asyncio.wait_for(self._polling_stop.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                pass

    def start_polling(self, interval_s: float = 0.25) -> None:
        """Start background polling task."""
        if self._polling_task is None or self._polling_task.done():
            self._polling_stop.clear()
            self._polling_task = asyncio.create_task(self._poll_loop(interval_s))

    def stop_polling(self) -> None:
        """Stop background polling task cleanly."""
        self._polling_stop.set()
        if self._polling_task and not self._polling_task.done():
            self._polling_task.cancel()
        self._polling_task = None


# ---------------------------------------------------------------------------
# Choreography Player / Timeline Scheduler
# ---------------------------------------------------------------------------


@dataclass
class PlayerTelemetry:
    """Real-time performance and status metrics for choreography playback."""

    elapsed_track_s: float = 0.0
    active_section: str = ""
    active_cue_label: str = ""
    cues_executed: int = 0
    cues_skipped_seek: int = 0
    frames_dispatched: int = 0
    frames_skipped_redundant: int = 0
    total_batch_dispatches: int = 0
    last_batch_latency_ms: float = 0.0
    is_transitioning: bool = False
    is_accent_active: bool = False
    is_effect_active: bool = False
    active_effect_type: str = ""
    is_paused: bool = False


@dataclass
class ActiveAccent:
    """State tracking for an active musical accent overlay in ChoreographyPlayer."""

    cue: ChoreographyCue
    start_track_time_s: float
    hold_s: float = 0.35
    decay_s: float = 0.35
    decay_easing: Callable[[float], float] = smoothstep
    accent_hz: float = 8.0
    accent_colors: Dict[str, Tuple[int, int, int]] = field(default_factory=dict)
    accent_brightness: Dict[str, int] = field(default_factory=dict)
    base_colors: Dict[str, Tuple[int, int, int]] = field(default_factory=dict)
    base_brightness: Dict[str, int] = field(default_factory=dict)
    last_decay_dispatch_wall: float = 0.0
    last_decay_dispatch_track: float = 0.0
    attack_pending: bool = True


class ChoreographyPlayer:
    """
    Executes lighting choreography against a monotonic timeline.

    Key Features:
    - Awaited fixture pipelines: serial within each device, bounded concurrency across devices.
    - Safe BLE update rate (default 4.0 Hz, 250 ms interval) during gradual transitions.
    - Stale cue skipping: on seek or jump, ignores intermediate backlog and applies active state.
    - Clean pause and resume without phantom drift.
    - Per-device color assignment: coordinates distinct roles for H6076, H617A, and ZENGGE.
    - Redundant frame skipping: avoids sending unchanged RGB integers over the air.
    - Fault isolation: device errors do not crash or abort playback.
    """

    def __init__(
        self,
        timeline: ChoreographyTimeline,
        controller: UnifiedLightingController,
        clock: Optional[TimelineClock] = None,
        transition_hz: float = 4.0,
        enable_brightness: bool = True,
        on_cue: Optional[Callable[[ChoreographyCue], None]] = None,
        on_frame: Optional[Callable[[Dict[str, Tuple[int, int, int]]], None]] = None,
    ) -> None:
        self.timeline = timeline
        self.controller = controller
        self.clock: TimelineClock = clock if clock is not None else MonotonicClock()
        self.transition_hz = max(1.0, min(10.0, float(transition_hz)))
        self.transition_interval = 1.0 / self.transition_hz
        self.enable_brightness = enable_brightness
        self.on_cue = on_cue
        self.on_frame = on_frame

        # Playback state
        self.telemetry = PlayerTelemetry()
        self._running = False
        self._stopped = False
        self._timing_step_mono = 0.0
        self._timing_transition_fields = {}
        self._last_evaluated_time: float = -1.0
        self._last_cue_idx: int = -1
        self._scene_pending = False
        self._pending_scene_brightness: Dict[str, int] = {}
        self._pending_scene_devices = set()
        self._step_time_override: Optional[float] = None
        self._step_interrupted = False
        self._refresh_song = 0.0
        self._refresh_mono = 0.0
        self._step_track = None
        self._last_track = None
        self._restored_this_step = set()
        self._strip_sent_colors = [None] * 15
        self._strip_restore_pending = False

        # Active transition state per device
        # dev_key -> current applied color
        self._current_colors: Dict[str, Tuple[int, int, int]] = {}
        # dev_key -> target color
        self._target_colors: Dict[str, Tuple[int, int, int]] = {}
        # dev_key -> start color for active transition
        self._start_colors: Dict[str, Tuple[int, int, int]] = {}
        # dev_key -> current brightness on hardware
        self._current_brightness: Dict[str, int] = {}
        # dev_key -> underlying persistent scene brightness (unaffected by temporary accent overlays)
        self._base_brightness: Dict[str, int] = {}
        # dev_key -> start brightness for active gradual transition
        self._start_brightness: Dict[str, int] = {}
        # dev_key -> devices whose brightness is actively interpolating during current transition
        self._transitioning_brightness_devices: set[str] = set()
        # dev_key -> optional sculpted segment_groups [(rgb, mask), ...] for current persistent base scene
        self._target_segment_groups: Dict[str, Optional[List[Tuple[Tuple[int, int, int], int]]]] = {}

        self._active_transition_start: float = 0.0
        self._active_transition_duration: float = 0.0
        self._active_transition_easing: Callable[[float], float] = smoothstep
        self._is_transitioning: bool = False
        self._last_dispatch_wall_time: float = 0.0
        self._last_dispatch_track_time: float = 0.0

        # Active musical accent overlay state
        self._active_accent: Optional[ActiveAccent] = None
        # Active expressive lighting effects
        self._active_effects: List[ActiveEffect] = []

        # Known device roles / keys
        self._device_keys = ["h6076", "h617a", "zengge"]

    # -----------------------------------------------------------------------
    # Step Evaluation (called by update loop or external clock)
    # -----------------------------------------------------------------------

    async def step(self, current_time_s: Optional[float] = None) -> PlayerTelemetry:
        """
        Evaluate and dispatch a single timeline step at the current clock time.
        Safe for both real-time loop execution and deterministic test stepping.
        """
        self._timing_step_mono = time.perf_counter() if timing.enabled() else 0.0
        # Explicit times are frozen deterministic steps. Live callers read the
        # existing playback clock again after awaits; no new extrapolator.
        self._step_time_override = current_time_s
        self._step_interrupted = False
        self._restored_this_step.clear()
        t = current_time_s if current_time_s is not None else self.clock.current_time()
        self._refresh_song, self._refresh_mono = t, time.perf_counter()
        self._step_track = self._track_identity()
        is_paused = self.clock.is_paused()
        self.telemetry.elapsed_track_s = t
        self.telemetry.is_paused = is_paused
        timing.emit("scheduler_step", evaluated_song_s=t, paused=is_paused)

        # Update active section label
        sec = self.timeline.get_section_at(t)
        self.telemetry.active_section = sec.name if sec else ""

        if is_paused:
            # Paused: hold lighting without sending frames
            return self.telemetry

        # Seek detection: track time jumped significantly or went backwards
        is_clock_seek = hasattr(self.clock, "has_seeked") and self.clock.has_seeked()
        track_changed = self._last_track is not None and self._last_track != self._step_track
        self._last_track = self._step_track
        if track_changed:
            self._active_effects.clear()
            self._active_accent = None
            is_clock_seek = True
        if self._step_track is not None and not self._track_matches():
            self._active_effects.clear()
            self._active_accent = None
            self.telemetry.is_effect_active = self.telemetry.is_accent_active = False
            self.telemetry.active_effect_type = ""
            return self.telemetry
        if self._last_evaluated_time >= 0.0:
            jump = t - self._last_evaluated_time
            if jump < -0.1 or jump > 1.5 or is_clock_seek:
                # Playback seek occurred! Handle immediately by skipping stale cues
                await self._handle_seek(t)
                self._last_evaluated_time = t
                return self.telemetry
        elif is_clock_seek:
            await self._handle_seek(t)
            self._last_evaluated_time = t
            return self.telemetry

        # Check for newly triggered cues between last evaluated time and current time
        await self._evaluate_cues(t)

        # Effects take precedence before any ordinary scene transmission.
        await self._update_active_effects(t)
        fresh_t = self._execution_time()
        if fresh_t is None:
            await self._finish_interrupted_step()
            return self.telemetry
        t = fresh_t

        # 1. Evaluate active musical accent overlay if active
        if self._active_accent is not None:
            self.telemetry.is_accent_active = True
            await self._update_active_accent(t)
        else:
            self.telemetry.is_accent_active = False

        # 3. Evaluate underlying gradual base scene transitions
        if self._is_transitioning or self._scene_pending:
            busy_devices = set()
            if self._active_accent is not None:
                busy_devices.update(self._device_keys)
            for eff in self._active_effects:
                for d in self._device_keys:
                    if eff.targets_device(d):
                        busy_devices.add(d)

            available_devices = [
                d for d in self._device_keys if d not in busy_devices and d not in self._restored_this_step
            ]
            if self._scene_pending:
                await self._dispatch_pending_scene(available_devices)
            fresh_t = self._execution_time()
            if self._is_transitioning and available_devices and fresh_t is not None:
                await self._dispatch_transition_frame(fresh_t, device_subset=available_devices)

        fresh_t = self._execution_time()
        if fresh_t is None:
            await self._finish_interrupted_step()
        else:
            self._last_evaluated_time = fresh_t
            if self._is_transitioning and fresh_t >= self._active_transition_start + self._active_transition_duration:
                # Fully covered transitions also finish beneath an overlay.
                self._is_transitioning = self.telemetry.is_transitioning = False
        return self.telemetry

    async def _dispatch_pending_scene(self, available_devices):
        t = self._execution_time()
        if t is None:
            return
        fields = dict(self._timing_transition_fields)
        fields.update(
            phase="scene",
            evaluated_song_s=t,
            scheduled_mono_s=time.perf_counter() + fields.get("intended_song_s", t) - t,
        )
        with timing.scope(**fields):
            # During gradual transitions, brightness interpolates smoothly per frame;
            # on instant cuts (or devices without prior brightness), apply immediately.
            levels = {
                d: b
                for d, b in self._pending_scene_brightness.items()
                if d in available_devices
                and (not self._is_transitioning or d not in self._transitioning_brightness_devices)
            }
            if self.enable_brightness and levels:
                await self.controller.set_brightness_dict(levels)
                self._current_brightness.update(levels)
            if self._execution_time() is None:
                return
            if not self._is_transitioning:
                colors = {
                    d: c
                    for d, c in self._target_colors.items()
                    if d in available_devices and d in self._pending_scene_devices
                }
                if colors:
                    await self._dispatch_target_colors(colors)
                    await self._dispatch_base_segment_groups(list(colors.keys()))
        # Covered fixtures restore from the latest base state after the overlay.
        self._scene_pending = False
        self._pending_scene_brightness.clear()
        self._pending_scene_devices.clear()

    async def _dispatch_base_segment_groups(self, devices: List[str]) -> None:
        """Apply optional sculpted base-scene segment_groups on H6076 and segment-enabled H617A."""
        for dev in devices:
            groups = self._target_segment_groups.get(dev)
            if not groups:
                continue
            if dev == "h617a" and not self._strip_segments_enabled():
                continue
            if dev not in ("h6076", "h617a"):
                continue
            for col, mask in groups[:3]:
                if self._execution_time() is None:
                    return
                res = await self.controller.set_device_color_mask(dev, *col, mask)
                if dev == "h617a" and res is not None and res.success:
                    for idx in range(15):
                        if mask & (1 << idx):
                            self._strip_sent_colors[idx] = col

    def _track_identity(self):
        track = getattr(self.clock, "current_track", None)
        return track.identifier if track is not None else None

    def _track_matches(self):
        # Generic/offline clocks have no track identity to validate.
        return not hasattr(self.clock, "is_track_matched") or self.clock.is_track_matched()

    def _execution_time(self) -> Optional[float]:
        """Fresh song time, or stop submitting work after a playback discontinuity."""
        if self._step_interrupted:
            return None
        if self._stopped or self.clock.is_paused() or self._track_identity() != self._step_track:
            self._step_interrupted = True
            return None
        if hasattr(self.clock, "has_seeked") and self.clock.has_seeked():
            self._step_interrupted = True
            return None
        t = self._step_time_override if self._step_time_override is not None else self.clock.current_time()
        now = time.perf_counter()
        if self._step_time_override is None:
            # Distinguish transport time from a seek/correction. This observes
            # the existing clock; it never corrects or offsets it.
            correction = (t - self._refresh_song) - (now - self._refresh_mono)
            if correction < -0.1 or correction > 1.5:
                self._step_interrupted = True
                return None
        self._refresh_song, self._refresh_mono = t, now
        return t

    async def _finish_interrupted_step(self):
        self.telemetry.is_paused = self.clock.is_paused()
        if self._stopped:
            self._active_effects.clear()
            self._active_accent = None
            return
        if self.telemetry.is_paused:
            return  # Hold until resume; no further writes during the pause.
        self._active_effects.clear()
        self._active_accent = None
        self.telemetry.is_effect_active = False
        self.telemetry.is_accent_active = False
        self.telemetry.active_effect_type = ""
        if self._track_matches():
            t = self.clock.current_time()
            await self._handle_seek(t)
            self._last_evaluated_time = t

    async def _evaluate_cues(self, t: float) -> None:
        """Check for cues that fire at or before t and initiate scene changes."""
        # Find all cues that should fire
        for idx, cue in enumerate(self.timeline.cues):
            if idx > self._last_cue_idx and cue.time_s <= t:
                # Cue fires!
                self._last_cue_idx = idx
                self.telemetry.cues_executed += 1
                self.telemetry.active_cue_label = cue.label
                if self.on_cue:
                    try:
                        self.on_cue(cue)
                    except Exception as exc:
                        logger.warning("on_cue callback error: %s", exc)

                with timing.cue_scope(cue, t, str(idx), self._timing_step_mono):
                    if cue.is_effect:
                        await self._trigger_effect(cue, current_t=t)
                    elif cue.is_accent:
                        await self._trigger_accent(cue, current_t=t)
                    else:
                        await self._apply_cue(cue, current_t=t)

    async def _trigger_accent(self, cue: ChoreographyCue, current_t: float) -> None:
        """
        Trigger a temporary high-contrast musical accent overlay without altering base scene targets.
        """
        # 1. Capture the underlying base scene targets at current_t
        base_colors, base_brightness = self._get_current_base_state(current_t)
        for dev in self._device_keys:
            if dev not in base_colors:
                base_colors[dev] = (0, 0, 0)
            if dev not in base_brightness:
                base_brightness[dev] = 50

        # 2. Extract or resolve accent configuration
        cfg = cue.accent_config or AccentConfig()
        hold_s = cfg.hold_s
        decay_s = cfg.decay_s
        accent_hz = cfg.accent_hz
        decay_easing = resolve_easing(cfg.decay_easing)

        # 3. Determine contrast-aware accent hit colors and brightness across all fixtures
        accent_colors, accent_brightness = generate_contrast_accent(
            base_colors=base_colors,
            base_brightness=base_brightness,
            override_devices=cue.devices if cue.devices else None,
        )

        # 4. Instantiate ActiveAccent tracking
        self._active_accent = ActiveAccent(
            cue=cue,
            start_track_time_s=cue.time_s,
            hold_s=hold_s,
            decay_s=decay_s,
            decay_easing=decay_easing,
            accent_hz=accent_hz,
            accent_colors=accent_colors,
            accent_brightness=accent_brightness,
            base_colors=base_colors,
            base_brightness=base_brightness,
            last_decay_dispatch_wall=0.0,
            last_decay_dispatch_track=cue.time_s,
        )

        # An expressive overlay owns its fixtures, including an anticipatory
        # blackout. A coincident legacy accent cannot overwrite it.
        if self._active_effects:
            self._active_accent = None
            return

        if self._strip_segments_enabled():
            # Legacy accent cues keep their exact authored hold/decay and colors,
            # while sharing the same spatial impact renderer and ownership.
            effect_cfg = EffectConfig(
                type="impact",
                params=dict(
                    blackout_duration=0.0, hold_duration=hold_s, decay_duration=decay_s, decay_easing=cfg.decay_easing
                ),
            )
            effect = create_active_effect(effect_cfg, cue.time_s, base_colors, base_brightness, cue.label)
            effect.impact_colors = accent_colors
            effect.impact_brightness = accent_brightness
            effect._runtime_dispatch = {}
            if timing.enabled():
                effect._timing_fields = timing.cue_fields(cue, str(self._last_cue_idx))
            self._active_effects.append(effect)
            self._active_accent = None

        # Dispatch during overlay evaluation after all due cues establish ownership.

    async def _update_active_accent(self, t: float) -> None:
        if not timing.enabled():
            await self._update_active_accent_inner(t)
            return
        acc = self._active_accent
        if acc is None:
            return
        fields = timing.cue_fields(acc.cue)
        fields.update(
            phase="restore" if t >= acc.start_track_time_s + acc.hold_s + acc.decay_s else "accent_decay",
            evaluated_song_s=t,
            intended_song_s=t,
            scheduled_mono_s=self._timing_step_mono,
        )
        with timing.scope(**fields):
            await self._update_active_accent_inner(t)

    async def _update_active_accent_inner(self, t: float) -> None:
        """
        Update active accent overlay: hold phase, decay interpolation, or complete scene restoration.
        """
        acc = self._active_accent
        if acc is None:
            return

        elapsed = t - acc.start_track_time_s
        if acc.attack_pending:
            acc.attack_pending = False
            if elapsed < acc.hold_s:
                if self.enable_brightness and acc.accent_brightness:
                    await self.controller.set_brightness_dict(acc.accent_brightness)
                    self._current_brightness.update(acc.accent_brightness)
                fresh_t = self._execution_time()
                if fresh_t is None:
                    return
                if fresh_t - acc.start_track_time_s >= acc.hold_s:
                    # One bounded reevaluation; never replay an expired attack.
                    await self._update_active_accent_inner(fresh_t)
                    return
                await self._dispatch_target_colors(acc.accent_colors)
        if elapsed < acc.hold_s:
            # Peak hold phase: keep lights locked at peak accent; no extra frames needed
            return

        # Decay phase: return smoothly to underlying scene
        decay_elapsed = elapsed - acc.hold_s
        decay_progress = decay_elapsed / acc.decay_s

        if decay_progress >= (1.0 - 1e-5):
            # Accent overlay complete! Restore the underlying base scene state
            restore_colors, restore_brightness = self._get_current_base_state(t)

            if self.enable_brightness and restore_brightness:
                try:
                    await self.controller.set_brightness_dict(restore_brightness)
                    self._current_brightness.update(restore_brightness)
                except Exception as exc:
                    logger.warning("Failed to restore base brightness after accent: %s", exc)

            await self._dispatch_target_colors(restore_colors)
            self._current_colors.update(restore_colors)
            self._active_accent = None
            self.telemetry.is_accent_active = False
            return

        # Mid-decay frame: evaluate rate throttling (bounded accent_hz, e.g. 8-10 Hz)
        is_sim = isinstance(self.clock, SimulatedClock)
        interval = 1.0 / acc.accent_hz

        if is_sim:
            rate_elapsed = t - acc.last_decay_dispatch_track
            if rate_elapsed < (interval * 0.90) and decay_progress < 1.0:
                timing.emit("frame_throttled", throttle="accent", interval_s=interval * 0.90)
                return
        else:
            now_wall = time.monotonic()
            rate_elapsed = now_wall - acc.last_decay_dispatch_wall
            if rate_elapsed < (interval * 0.90) and decay_progress < 1.0:
                timing.emit("frame_throttled", throttle="accent", interval_s=interval * 0.90)
                return

        # Interpolate between peak accent state and underlying base scene state
        base_colors, base_brightness = self._get_current_base_state(t)
        clamped_progress = max(0.0, min(1.0, decay_progress))
        ease_val = acc.decay_easing(clamped_progress)

        decay_colors: Dict[str, Tuple[int, int, int]] = {}
        for dev in self._device_keys:
            start_col = acc.accent_colors.get(dev, (255, 255, 255))
            target_col = base_colors.get(dev, (0, 0, 0))
            decay_colors[dev] = interpolate_color(start_col, target_col, clamped_progress, acc.decay_easing)

        decay_brightness: Dict[str, int] = {}
        if self.enable_brightness:
            for dev in self._device_keys:
                start_b = acc.accent_brightness.get(dev, 100)
                target_b = base_brightness.get(dev, 50)
                decay_brightness[dev] = int(start_b + (target_b - start_b) * ease_val)

        if self.enable_brightness and decay_brightness:
            try:
                await self.controller.set_brightness_dict(decay_brightness)
                self._current_brightness.update(decay_brightness)
            except Exception as exc:
                logger.warning("Failed to dispatch decay brightness: %s", exc)

        await self._dispatch_target_colors(decay_colors)
        acc.last_decay_dispatch_wall = time.monotonic()
        acc.last_decay_dispatch_track = t

    async def _trigger_effect(self, cue: ChoreographyCue, current_t: float) -> None:
        """
        Trigger an expressive concert lighting effect overlay without altering base scene targets.
        """
        cfg = cue.effect_config
        if cfg is None:
            cfg = EffectConfig.from_dict(
                {
                    "type": cue.cue_type,
                    "label": cue.label,
                    "easing": cue.easing,
                }
            )

        # Mirror existing lamp sweep cues onto the segment-enabled strip at runtime.
        # Copy the configuration: saved cues and generator output stay untouched.
        if (
            self._strip_segments_enabled()
            and cfg.type in ("sweep", "vertical_sweep", "color_sweep")
            and "h6076" in cfg.target_devices
            and "h617a" not in cfg.target_devices
            and not any(d in cfg.target_devices for d in ("all", "*"))
        ):
            cfg = replace(cfg, target_devices=[*cfg.target_devices, "h617a"])

        # 1. Capture current baseline state at current_t
        base_colors, base_brightness = self._get_current_base_state(current_t)
        for dev in self._device_keys:
            if dev not in base_colors:
                base_colors[dev] = (0, 0, 0)
            if dev not in base_brightness:
                base_brightness[dev] = 50

        # 2. Preemption & Overlap Resolution:
        # If any existing active effect targets overlapping devices, cleanly remove/preempt it
        targets = {d.strip().lower() for d in cfg.target_devices}
        surviving: List[ActiveEffect] = []
        for existing in self._active_effects:
            overlap = any(
                existing.targets_device(d) and ("all" in targets or "*" in targets or d in targets)
                for d in self._device_keys
            )
            if not overlap:
                surviving.append(existing)
            else:
                if existing.targets_device("h617a") and not any(d in targets for d in ("h617a", "all", "*")):
                    self._strip_restore_pending = self._strip_segments_enabled()
                timing.emit("effect_preempted", preempted_label=existing.label)
                logger.debug(
                    "Preempting active effect '%s' on overlapping devices for '%s'", existing.config.type, cfg.type
                )
        self._active_effects = surviving

        # 3. Instantiate ActiveEffect
        active_eff = create_active_effect(
            config=cfg,
            start_track_time_s=cue.time_s,
            base_colors=base_colors,
            base_brightness=base_brightness,
            label=cue.label,
        )
        # V5 stores its selected contrast colors on the cue. The shared flash
        # preset supplies white, so apply those selections only to these accents;
        # explicit effect colors and unrelated preset callers retain precedence.
        if (
            self.timeline.metadata.get("executed_director_path") == "v5"
            and cue.cue_type == "accent_flash"
            and cfg.preset == "accent_flash"
            and cue.accent_config is not None
            and cue.accent_config.mode == "contrast"
            and cfg.color is None
            and "impact_color" not in cfg.params
            and cfg.blackout_duration == 0.0
            and isinstance(active_eff, ActiveImpactEffect)
        ):
            for dev, target in cue.devices.items():
                if dev in active_eff.impact_colors and active_eff.targets_device(dev):
                    active_eff.impact_colors[dev] = target.color
        if self.timeline.metadata.get("palette_coherent_effects"):
            color_id = self.timeline.metadata.get("color_identity")
            stage_pal = color_id.get("resolved_stage_palette") if isinstance(color_id, dict) else None
            p_drop = (
                stage_pal.get("drop", stage_pal.get("energetic", stage_pal.get("verse", {})))
                if isinstance(stage_pal, dict)
                else {}
            )
            p_build = stage_pal.get("buildup", stage_pal.get("verse", {})) if isinstance(stage_pal, dict) else {}
            p_verse = stage_pal.get("verse", stage_pal.get("opening", {})) if isinstance(stage_pal, dict) else {}
            if not isinstance(p_drop, dict):
                p_drop = {}
            if not isinstance(p_build, dict):
                p_build = {}
            if not isinstance(p_verse, dict):
                p_verse = {}

            if (
                cue.cue_type == "concert_drop"
                and isinstance(active_eff, ActiveImpactEffect)
                and cfg.color is None
                and "impact_color" not in cfg.params
                and not cfg.params.get("device_impact_colors")
            ):
                if active_eff.targets_device(ROLE_PRIMARY_ATMOSPHERE):
                    lamp_base = base_colors.get(
                        ROLE_PRIMARY_ATMOSPHERE,
                        cue.devices[ROLE_PRIMARY_ATMOSPHERE].color
                        if ROLE_PRIMARY_ATMOSPHERE in cue.devices
                        else (0, 0, 0),
                    )
                    active_eff.impact_colors[ROLE_PRIMARY_ATMOSPHERE] = _select_palette_contrast_color(
                        lamp_base,
                        [
                            p_drop.get("h617a"),
                            p_build.get("h617a"),
                            p_build.get("h6076"),
                            p_verse.get("h617a"),
                        ],
                        lift_value=1.0,
                        specular_blend=0.35,
                        min_dist=110.0,
                    )
                if active_eff.targets_device(ROLE_ACCENT_MOVEMENT):
                    strip_base = base_colors.get(
                        ROLE_ACCENT_MOVEMENT,
                        cue.devices[ROLE_ACCENT_MOVEMENT].color if ROLE_ACCENT_MOVEMENT in cue.devices else (0, 0, 0),
                    )
                    active_eff.impact_colors[ROLE_ACCENT_MOVEMENT] = _select_palette_contrast_color(
                        strip_base,
                        [
                            p_drop.get("h6076"),
                            p_build.get("h6076"),
                            p_build.get("h617a"),
                            p_verse.get("h6076"),
                        ],
                        lift_value=1.0,
                        specular_blend=0.15,
                        min_dist=110.0,
                        boost_pale_sat=True,
                    )
                if active_eff.targets_device(ROLE_BACKGROUND_SCENE):
                    proj_base = base_colors.get(
                        ROLE_BACKGROUND_SCENE,
                        cue.devices[ROLE_BACKGROUND_SCENE].color if ROLE_BACKGROUND_SCENE in cue.devices else (0, 0, 0),
                    )
                    active_eff.impact_colors[ROLE_BACKGROUND_SCENE] = _select_palette_contrast_color(
                        proj_base,
                        [
                            p_build.get("zengge"),
                            p_drop.get("h6076"),
                            p_build.get("h6076"),
                            p_verse.get("zengge"),
                        ],
                        lift_value=1.0,
                        specular_blend=0.20,
                        min_dist=110.0,
                    )
                if active_eff.blackout_dur <= 1e-4:
                    active_eff.hold_dur = max(active_eff.hold_dur, 0.28)
                    active_eff.duration = active_eff.blackout_dur + active_eff.hold_dur + active_eff.decay_dur
                    for dev in ("h6076", "h617a", "zengge"):
                        if active_eff.targets_device(dev):
                            active_eff.impact_brightness[dev] = 100
            elif (
                cue.cue_type == "sweep"
                and isinstance(active_eff, ActiveSweepEffect)
                and cfg.color is None
                and "color" not in cfg.params
            ):
                lamp_base = base_colors.get(
                    ROLE_PRIMARY_ATMOSPHERE,
                    cue.devices[ROLE_PRIMARY_ATMOSPHERE].color if ROLE_PRIMARY_ATMOSPHERE in cue.devices else (0, 0, 0),
                )
                active_eff.sweep_color = _select_palette_contrast_color(
                    lamp_base,
                    [
                        p_drop.get("h6076"),
                        p_drop.get("h617a"),
                        p_build.get("h617a"),
                        p_verse.get("h617a"),
                    ],
                    lift_value=1.0,
                    specular_blend=0.25,
                    min_dist=120.0,
                )
                if active_eff.config.intensity < 100:
                    active_eff.config = replace(active_eff.config, intensity=100)
            elif (
                cue.cue_type == "bloom"
                and isinstance(active_eff, ActiveBloomEffect)
                and cfg.color is None
                and "color_shift" not in cfg.params
                and cfg.color_shift is None
            ):
                if active_eff.targets_device(ROLE_PRIMARY_ATMOSPHERE):
                    lamp_base = base_colors.get(ROLE_PRIMARY_ATMOSPHERE, (0, 0, 0))
                    active_eff.peak_colors[ROLE_PRIMARY_ATMOSPHERE] = _select_palette_contrast_color(
                        lamp_base,
                        [
                            p_drop.get("h617a"),
                            p_build.get("h617a"),
                            p_drop.get("h6076"),
                            p_build.get("h6076"),
                            p_verse.get("h617a"),
                        ],
                        lift_value=1.0,
                        specular_blend=0.20,
                        min_dist=110.0,
                    )
                if active_eff.targets_device(ROLE_ACCENT_MOVEMENT):
                    strip_base = base_colors.get(ROLE_ACCENT_MOVEMENT, (0, 0, 0))
                    active_eff.peak_colors[ROLE_ACCENT_MOVEMENT] = _select_palette_contrast_color(
                        strip_base,
                        [
                            p_drop.get("h6076"),
                            p_drop.get("h617a"),
                            p_build.get("h6076"),
                            p_build.get("h617a"),
                            p_drop.get("zengge"),
                            p_verse.get("h6076"),
                        ],
                        lift_value=1.0,
                        specular_blend=0.10,
                        min_dist=110.0,
                        boost_pale_sat=True,
                    )
                if active_eff.targets_device(ROLE_BACKGROUND_SCENE):
                    proj_base = base_colors.get(ROLE_BACKGROUND_SCENE, (0, 0, 0))
                    active_eff.peak_colors[ROLE_BACKGROUND_SCENE] = _select_palette_contrast_color(
                        proj_base,
                        [
                            p_build.get("zengge"),
                            p_drop.get("zengge"),
                            p_drop.get("h6076"),
                            p_verse.get("zengge"),
                        ],
                        lift_value=1.0,
                        specular_blend=0.20,
                        min_dist=110.0,
                    )
        if timing.enabled():
            active_eff._timing_fields = timing.cue_fields(cue, str(self._last_cue_idx))
        self._active_effects.append(active_eff)
        self._active_accent = None
        active_eff._runtime_dispatch = {}
        # The initial frame is sent once, after all due scene/overlay cues have
        # established the visible state for this step.

    @staticmethod
    def _effect_phase(eff: ActiveEffect, t: float) -> str:
        if eff.is_complete(t):
            return "restore"
        if hasattr(eff, "blackout_dur"):
            elapsed = t - eff.start_track_time_s
            if elapsed < eff.blackout_dur - 1e-4:
                return "blackout"
            if elapsed < eff.blackout_dur + eff.hold_dur:
                return "impact"
            return "decay"
        return "animation"

    def _strip_segments_enabled(self):
        strip = self.controller.get_device("h617a")
        return strip is not None and getattr(strip, "segment_control_enabled", False) is True

    def _strip_frame_at(self, eff, t, frame):
        if not self._strip_segments_enabled():
            return frame
        base_c, base_b = self._get_current_base_state(t)
        return strip_effect_frame(eff, t, base_c, base_b, frame)

    def _effect_frame_at(self, eff, t):
        base_c, base_b = self._get_current_base_state(t)
        if eff.is_complete(t):
            colors = {d: base_c.get(d, (0, 0, 0)) for d in self._device_keys if eff.targets_device(d)}
            levels = {d: base_b.get(d, 40) for d in colors}
            masks: Dict[str, List[Tuple[Tuple[int, int, int], int]]] = {}
            if "h6076" in colors:
                h6076_groups = self._target_segment_groups.get("h6076")
                masks["h6076"] = list(h6076_groups[:3]) if h6076_groups else [(colors["h6076"], 0x007F)]
            frame = EffectFrame(colors, levels, masks, is_complete=True)
            frame = self._strip_frame_at(eff, t, frame)
            if "h617a" in colors and self._strip_segments_enabled():
                h617a_groups = self._target_segment_groups.get("h617a")
                if h617a_groups:
                    frame = replace(frame, segment_masks={**frame.segment_masks, "h617a": list(h617a_groups[:3])})
            return frame
        else:
            frame = eff.evaluate(t, base_c, base_b)
        return self._strip_frame_at(eff, t, frame)

    async def _update_active_effects(self, t: float) -> None:
        """Bounded, awaited fixture pipelines; critical edges bypass animation gates."""
        jobs = []
        for eff in self._active_effects:
            fresh_t = self._execution_time()
            if fresh_t is None:
                continue
            t = fresh_t
            phase = self._effect_phase(eff, t)
            state = eff._runtime_dispatch
            due = []
            for dev in self._device_keys:
                if not eff.targets_device(dev):
                    continue
                previous = state.get(dev)
                if previous is not None:
                    last_phase, last_wall, last_track, succeeded = previous
                    # Blackout and peak hold are constant states. There is no
                    # reason to retransmit them at the animation rate.
                    if succeeded and phase in ("blackout", "impact", "restore") and phase == last_phase:
                        continue
                    elapsed = t - last_track if isinstance(self.clock, SimulatedClock) else time.monotonic() - last_wall
                    critical_edge = phase in ("blackout", "impact", "restore") and phase != last_phase
                    interval = (
                        STRIP_FRAME_INTERVAL if dev == "h617a" and self._strip_segments_enabled() else 0.125 * 0.90
                    )
                    if not critical_edge and elapsed < interval:
                        with timing.effect_scope(eff, t, time.perf_counter()):
                            timing.emit("frame_throttled", throttle="effect", interval_s=interval, device=dev)
                        continue
                due.append(dev)
            if due:
                # Evaluate mutable sweep/twinkle state once per frame. Impact
                # evaluation is refreshed separately before each device command.
                frame = self._effect_frame_at(eff, t)
                with timing.effect_scope(eff, t, time.perf_counter()):
                    timing.emit("effect_frame")
                jobs.extend(self._send_effect_device(eff, dev, frame) for dev in due)
        # Effect preemption guarantees disjoint ownership, so there are at most
        # three pipelines even when multiple effects are active.
        if jobs:
            await asyncio.gather(*jobs)
        active_remaining = []
        for eff in self._active_effects:
            state = eff._runtime_dispatch
            # Remove only after every targeted pipeline has restored its fixture.
            if not all(
                state.get(d, (None, None, None, False))[0] == "restore" and state[d][3]
                for d in self._device_keys
                if eff.targets_device(d)
            ):
                active_remaining.append(eff)
        self._active_effects = active_remaining
        if (
            self._strip_restore_pending
            and self._active_accent is None
            and not any(e.targets_device("h617a") for e in active_remaining)
        ):
            fresh = self._execution_time()
            if fresh is not None:
                colors, levels = self._get_current_base_state(fresh)
                restored = True
                if self.enable_brightness:
                    level = levels.get("h617a", 40)
                    results = await self.controller.set_brightness_dict({"h617a": level})
                    restored = bool(results) and all(r.success for r in results)
                    if restored:
                        self._current_brightness["h617a"] = level
                if self._execution_time() is not None:
                    await self._dispatch_target_colors({"h617a": colors.get("h617a", (0, 0, 0))})
                    if not restored:
                        self._strip_restore_pending = True
                    self._restored_this_step.add("h617a")
        self.telemetry.is_effect_active = bool(active_remaining)
        self.telemetry.active_effect_type = active_remaining[0].config.type if active_remaining else ""

    async def _send_effect_device(self, eff, dev, initial_frame):
        """Serial commands on one fixture, concurrent with at most two peers.

        Nothing is queued for a later step. Already submitted transport writes
        cannot be recalled; every following impact command uses fresh song time.
        """

        def current_frame():
            t = self._execution_time()
            if t is None:
                return None
            if dev == "h617a" and self._strip_segments_enabled():
                frame = self._strip_frame_at(eff, t, initial_frame)
            else:
                frame = (
                    self._effect_frame_at(eff, t)
                    if hasattr(eff, "blackout_dur") or eff.is_complete(t)
                    else initial_frame
                )
            return t, frame

        current = current_frame()
        if current is None:
            return
        t, frame = current
        sent_phase = self._effect_phase(eff, t)
        succeeded = True
        level = frame.whole_device_brightness.get(dev)
        prev_b = self._current_brightness.get(dev)
        if not hasattr(eff, "_runtime_dispatch"):
            eff._runtime_dispatch = {}
        prev_dispatch = eff._runtime_dispatch.get(dev)
        prev_failed = prev_dispatch is not None and not prev_dispatch[3]
        embedded = dev == "zengge" and dev in frame.whole_device_colors
        if self.enable_brightness and level is not None and not embedded:
            cur_b = prev_b
            if cur_b is None or abs(cur_b - level) >= 2 or (level in (0, 100) and cur_b != level):
                with timing.effect_scope(eff, t, time.perf_counter()):
                    results = await self.controller.set_brightness_dict({dev: level})
                succeeded &= all(r.success for r in results)
                if any(r.success for r in results):
                    self._current_brightness[dev] = level
            else:
                timing.emit("brightness_skipped", device=dev, reason="delta_below_2")

        current = current_frame()
        if current is None:
            return
        t, frame = current
        color_phase = self._effect_phase(eff, t)
        if (
            self.enable_brightness
            and not embedded
            and color_phase != sent_phase
            and color_phase in ("blackout", "impact", "restore")
        ):
            # A transport await can cross a critical deadline. Correct its
            # brightness immediately, once, rather than waiting another step.
            level = frame.whole_device_brightness.get(dev)
            if level is not None and level != self._current_brightness.get(dev):
                with timing.effect_scope(eff, t, time.perf_counter()):
                    results = await self.controller.set_brightness_dict({dev: level})
                succeeded &= all(r.success for r in results)
                if any(r.success for r in results):
                    self._current_brightness[dev] = level
            sent_phase = color_phase
            current = current_frame()
            if current is None:
                return
            t, frame = current
            color_phase = self._effect_phase(eff, t)
        with timing.effect_scope(eff, t, time.perf_counter()):
            if embedded and self.enable_brightness:
                level = frame.whole_device_brightness.get(dev)
                dev_obj = self.controller.get_device(dev)
                if level is not None:
                    if dev_obj is not None and hasattr(dev_obj, "current_brightness"):
                        dev_obj.current_brightness = level
                    self._current_brightness[dev] = level
                    timing.emit("brightness_embedded", device=dev, brightness=level)
            masks = frame.segment_masks.get(dev, [])
            if dev == "h617a" and self._strip_segments_enabled() and masks:
                succeeded_now, final_phase = await self._send_strip_masks(eff, frame)
                succeeded &= succeeded_now
                color_phase = final_phase
            elif masks:
                dev_light = self.controller.get_device(dev)
                dev_lease = getattr(dev_light, "lease", None)
                dev_staging = dev_lease is not None and dev_lease.owner.chill_policy.staging
                has_seg_cache = (
                    not dev_staging and not prev_failed and hasattr(dev_light, "segments") and bool(dev_light.segments)
                )
                seg_count = getattr(dev_light, "segment_count", 7)
                for col, mask in masks:
                    if (
                        has_seg_cache
                        and mask
                        and all(dev_light.segments.get(s) == col for s in range(seg_count) if mask & (1 << s))
                    ):
                        continue
                    if self._execution_time() is None:
                        return
                    result = await self.controller.set_device_color_mask(dev, *col, mask)
                    if result is None:
                        # Optional fixture absent. Keep this dispatch retryable.
                        succeeded = False
                        break
                    succeeded &= result.success
                    if result.success and mask == (STRIP_MASK if dev == "h617a" else 0x007F):
                        self._current_colors[dev] = col
            elif dev in frame.whole_device_colors:
                target_rgb = frame.whole_device_colors[dev]
                if (
                    prev_failed
                    or target_rgb != self._current_colors.get(dev)
                    or (embedded and level is not None and level != prev_b)
                ):
                    results = await self._dispatch_target_colors({dev: target_rgb})
                    succeeded &= all(r.success for r in results)
        # If brightness and color straddled a phase boundary, leave the earlier
        # phase recorded so the next step corrects brightness without throttling.
        phase = color_phase if embedded or level is None else sent_phase
        eff._runtime_dispatch[dev] = (phase, time.monotonic(), t, succeeded)
        eff.last_dispatch_wall, eff.last_dispatch_track = time.monotonic(), t
        if phase == "restore":
            self._restored_this_step.add(dev)

    async def _send_strip_masks(self, eff, initial_frame):
        """At most three awaited color writes; replan after each transport await.

        Only successfully returned authored colors enter the local cache. There
        is no queued animation backlog; late frames evaluate the current cue.
        """
        light = self.controller.get_device("h617a")
        lease = getattr(light, "lease", None)
        staging = lease is not None and lease.owner.chill_policy.staging
        if hasattr(light, "segments") and not staging:
            # Chill and Power can present a different authored frame. Reconcile
            # before diffing so leaving Chill never strands a stale strip shape.
            self._strip_sent_colors = [light.segments.get(i) for i in range(15)]

        def pending():
            t = self._execution_time()
            if t is None:
                return None
            frame = self._strip_frame_at(eff, t, initial_frame)
            desired = list(self._strip_sent_colors)
            groups = frame.segment_masks.get("h617a", [])
            for color, mask in groups:
                for index in range(15):
                    if mask & (1 << index):
                        desired[index] = color
            changes = []
            for color, mask in groups:
                changed = sum(1 << i for i in range(15) if mask & (1 << i) and self._strip_sent_colors[i] != color)
                if changed:
                    changes.append((color, changed))
            return t, desired, changes

        for _ in range(3):
            current = pending()
            if current is None:
                return False, "interrupted"
            t, desired, changes = current
            if not changes:
                break
            color, mask = changes[0]
            with timing.effect_scope(eff, t, time.perf_counter()):
                result = await self.controller.set_device_color_mask("h617a", *color, mask)
            if result is None or not result.success:
                return False, self._effect_phase(eff, t)
            for index in range(15):
                if mask & (1 << index):
                    self._strip_sent_colors[index] = color
            if mask == STRIP_MASK:
                self._current_colors["h617a"] = color
        current = pending()
        if current is None:
            return False, "interrupted"
        t, desired, changes = current
        if not changes and desired and all(color == desired[0] for color in desired):
            self._current_colors["h617a"] = desired[0]
        return not changes, self._effect_phase(eff, t)

    def _get_current_base_state(self, t: float) -> Tuple[Dict[str, Tuple[int, int, int]], Dict[str, int]]:
        """
        Return the current target RGB colors and brightness of the underlying scene at track time t.
        Preserves in-flight scene transitions without being corrupted by accent overlays.
        """
        if self._is_transitioning:
            dur = self._active_transition_duration
            elapsed = t - self._active_transition_start
            progress = max(0.0, min(1.0, elapsed / dur)) if dur > 0.0 else 1.0
            eased = max(0.0, min(1.0, float(self._active_transition_easing(progress))))
            colors: Dict[str, Tuple[int, int, int]] = {}
            brightness: Dict[str, int] = dict(self._base_brightness)
            for dev in self._device_keys:
                start_c = self._start_colors.get(dev, (0, 0, 0))
                tgt_c = self._target_colors.get(dev, start_c)
                colors[dev] = interpolate_color(start_c, tgt_c, progress, self._active_transition_easing)
                if (
                    dev in self._transitioning_brightness_devices
                    and dev in self._base_brightness
                    and dev in self._start_brightness
                ):
                    sb = self._start_brightness[dev]
                    tb = self._base_brightness[dev]
                    brightness[dev] = max(0, min(100, int(round(sb + (tb - sb) * eased))))
            return colors, brightness
        else:
            colors = {
                dev: self._target_colors.get(dev, self._current_colors.get(dev, (0, 0, 0))) for dev in self._device_keys
            }
            return colors, dict(self._base_brightness)

    async def _apply_cue(self, cue: ChoreographyCue, current_t: float) -> None:
        """Apply a choreography cue, either as an instant cut or gradual transition."""
        easing_fn = resolve_easing(cue.easing)
        transition_s = cue.transition_s

        # Determine target colors, brightness, and optional sculpted segment_groups for each role
        new_targets: Dict[str, Tuple[int, int, int]] = {}
        new_brightness: Dict[str, int] = {}
        new_segment_groups: Dict[str, Optional[List[Tuple[Tuple[int, int, int], int]]]] = {}

        # 1. Check if 'all' target is defined
        if "all" in cue.devices:
            global_target = cue.devices["all"]
            for d in self._device_keys:
                new_targets[d] = global_target.color
                if global_target.brightness is not None:
                    new_brightness[d] = global_target.brightness
                new_segment_groups[d] = list(global_target.segment_groups) if global_target.segment_groups else None

        # 2. Apply device-specific overrides
        for dev_key, target in cue.devices.items():
            if dev_key != "all":
                new_targets[dev_key] = target.color
                if target.brightness is not None:
                    new_brightness[dev_key] = target.brightness
                new_segment_groups[dev_key] = list(target.segment_groups) if target.segment_groups else None

        # Scene state progresses beneath overlays. Never redirect a transition
        # from an overlay's black/peak hardware color.
        base_colors, base_levels = self._get_current_base_state(cue.time_s)
        self._start_colors = base_colors
        if timing.enabled():
            self._timing_transition_fields = timing.cue_fields(cue, str(self._last_cue_idx))
        self._target_colors = dict(base_colors, **new_targets)
        self._target_segment_groups.update(new_segment_groups)
        self._active_transition_start = cue.time_s
        self._active_transition_duration = transition_s
        self._active_transition_easing = easing_fn

        gradual = transition_s > 0.0 and cue.easing.lower() != "instant"
        self._start_brightness = {}
        self._transitioning_brightness_devices = set()
        for dev, tgt_b in new_brightness.items():
            if gradual and dev in base_levels and base_levels[dev] != tgt_b:
                self._start_brightness[dev] = base_levels[dev]
                self._transitioning_brightness_devices.add(dev)

        self._base_brightness.update(new_brightness)
        self._pending_scene_brightness.update(new_brightness)
        self._pending_scene_devices.update(new_targets)
        self._scene_pending = True
        self._is_transitioning = gradual
        self.telemetry.is_transitioning = self._is_transitioning
        # Transmit after all due cues and active overlays determine ownership.

    async def _dispatch_transition_frame(self, t: float, device_subset: Optional[List[str]] = None) -> None:
        if not timing.enabled():
            await self._dispatch_transition_frame_inner(t, device_subset)
            return
        fields = dict(self._timing_transition_fields)
        fields.update(
            phase="transition",
            evaluated_song_s=t,
            frame_song_s=t,
            cue_start_song_s=fields.get("intended_song_s"),
            intended_song_s=t,
            scheduled_mono_s=time.perf_counter(),
        )
        with timing.scope(**fields):
            timing.emit("transition_frame_check")
            await self._dispatch_transition_frame_inner(t, device_subset)

    async def _dispatch_transition_frame_inner(self, t: float, device_subset: Optional[List[str]] = None) -> None:
        """Interpolate per-device colors at timeline time t and dispatch if interval elapsed."""
        dur = self._active_transition_duration
        if dur <= 0.0:
            progress = 1.0
        else:
            elapsed = t - self._active_transition_start
            progress = max(0.0, min(1.0, elapsed / dur))

        # Check rate throttling (4 Hz safe rate)
        now_wall = time.monotonic()
        if (now_wall - self._last_dispatch_wall_time) < (self.transition_interval * 0.90) and progress < 1.0:
            timing.emit("frame_throttled", throttle="transition", interval_s=self.transition_interval * 0.90)
            return  # Throttle frame dispatch to protect BLE radio queues

        target_devs = device_subset if device_subset is not None else self._device_keys

        # Calculate interpolated colors and smooth brightness per device
        eased_p = max(0.0, min(1.0, float(self._active_transition_easing(progress))))
        interpolated: Dict[str, Tuple[int, int, int]] = {}
        interp_brightness: Dict[str, int] = {}
        for dev_key in target_devs:
            start_col = self._start_colors.get(dev_key, (0, 0, 0))
            tgt_col = self._target_colors.get(dev_key, start_col)
            interpolated[dev_key] = interpolate_color(start_col, tgt_col, progress, self._active_transition_easing)
            if (
                self.enable_brightness
                and dev_key in self._transitioning_brightness_devices
                and dev_key in self._start_brightness
                and dev_key in self._base_brightness
            ):
                sb = self._start_brightness[dev_key]
                tb = self._base_brightness[dev_key]
                val = tb if progress >= 1.0 else max(0, min(100, int(round(sb + (tb - sb) * eased_p))))
                cur_b = self._current_brightness.get(dev_key)
                if cur_b is None or abs(cur_b - val) >= 2 or progress >= 1.0:
                    interp_brightness[dev_key] = val

        # Check for redundant frame skipping
        colors_to_send: Dict[str, Tuple[int, int, int]] = {}
        for dev_key, col in interpolated.items():
            if col != self._current_colors.get(dev_key) or progress >= 1.0:
                colors_to_send[dev_key] = col
            else:
                timing.emit(
                    "color_redundant",
                    device=dev_key,
                    reason="rounded_rgb_unchanged",
                    skip_scope="whole_frame_only; mixed frames still send all devices",
                )
                self.telemetry.frames_skipped_redundant += 1

        if interp_brightness:
            await self.controller.set_brightness_dict(interp_brightness)
            self._current_brightness.update(interp_brightness)

        if colors_to_send or progress >= 1.0:
            await self._dispatch_target_colors(interpolated)
            self._last_dispatch_wall_time = now_wall
        elif interp_brightness:
            self._last_dispatch_wall_time = now_wall
        else:
            timing.emit("frame_skipped", reason="all_rounded_colors_unchanged")

        if progress >= 1.0:
            # Transition complete! Paint sculpted base segment groups if authored.
            self._is_transitioning = False
            self._transitioning_brightness_devices.clear()
            self.telemetry.is_transitioning = False
            await self._dispatch_base_segment_groups(list(target_devs))

    async def _dispatch_target_colors(self, colors: Dict[str, Tuple[int, int, int]]) -> List[DeviceUpdateResult]:
        """Dispatch color mapping concurrently across registered devices."""
        t0 = time.perf_counter()
        results = await self.controller.set_colors(colors)
        ms = (time.perf_counter() - t0) * 1000.0

        self.telemetry.last_batch_latency_ms = ms
        self.telemetry.total_batch_dispatches += 1
        self.telemetry.frames_dispatched += len(results)

        for res in results:
            if res.success:
                # Update recorded current color
                for k in self._device_keys:
                    if self.controller.match_device(
                        type("Dev", (), {"short_name": res.short_name, "name": res.device_name, "device_id": ""})(), k
                    ):
                        self._current_colors[k] = res.color
                        if k == "h617a":
                            self._strip_sent_colors = [res.color] * 15
                            self._strip_restore_pending = False

        if self.on_frame:
            try:
                self.on_frame(dict(self._current_colors))
            except Exception as exc:
                logger.warning("on_frame callback error: %s", exc)
        return results

    async def _handle_seek(self, new_time_s: float) -> None:
        """
        Handle a seek jump cleanly:
        1. Find the active cue at new_time_s.
        2. Skip all intermediate stale cues without queueing a burst backlog.
        3. Reconstruct the complete lighting scene across all fixtures at new_time_s.
        4. Snap to the reconstructed scene state instantly in a single batch dispatch.
        """
        # Consume every cue through the seek, including simultaneous accents.
        # Only the persistent scene owns the fade that should keep running.
        active_idx = -1
        active_cue = None
        for idx, cue in enumerate(self.timeline.cues):
            if cue.time_s > new_time_s:
                break
            active_idx = idx
            if not cue.is_overlay:
                active_cue = cue

        if active_idx > self._last_cue_idx:
            skipped = max(0, active_idx - self._last_cue_idx - 1)
            self.telemetry.cues_skipped_seek += skipped
        timing.emit("seek_reconstruct", new_song_s=new_time_s, active_cue_idx=active_idx)

        self._last_cue_idx = active_idx
        self.telemetry.active_cue_label = active_cue.label if active_cue else "Before First Cue"
        self._active_accent = None
        self._active_effects.clear()
        self._scene_pending = False
        self._pending_scene_brightness.clear()
        self._pending_scene_devices.clear()
        self.telemetry.is_accent_active = False
        self.telemetry.is_effect_active = False
        self.telemetry.active_effect_type = ""

        # Reconstruct scene across all fixtures at new_time_s
        recon_colors, recon_brightness = self.timeline.reconstruct_scene_at(new_time_s, device_keys=self._device_keys)
        recon_groups = self.timeline.reconstruct_segment_groups_at(new_time_s, device_keys=self._device_keys)
        self._target_segment_groups = {d: recon_groups.get(d) for d in self._device_keys}
        self._transitioning_brightness_devices.clear()
        self._start_brightness.clear()

        # Apply brightness if enabled
        if self.enable_brightness and recon_brightness:
            try:
                await self.controller.set_brightness_dict(recon_brightness)
                self._current_brightness.update(recon_brightness)
                self._base_brightness.update(recon_brightness)
            except Exception as exc:
                logger.warning("Failed to dispatch brightness on seek: %s", exc)

        # Check if the active cue is still transitioning at new_time_s
        if active_cue and active_cue.transition_s > 0.0 and active_cue.easing.lower() != "instant":
            cue_end = active_cue.time_s + active_cue.transition_s
            if active_cue.time_s <= new_time_s < cue_end:
                self._is_transitioning = True
                self.telemetry.is_transitioning = True
                self._active_transition_start = active_cue.time_s
                self._active_transition_duration = active_cue.transition_s
                self._active_transition_easing = resolve_easing(active_cue.easing)

                # Prior start colors & brightness at cue beginning
                prior_colors, prior_b = self.timeline.reconstruct_scene_at(
                    max(0.0, active_cue.time_s - 1e-4), device_keys=self._device_keys
                )
                self._start_colors = prior_colors

                # Final target colors & brightness for this transition
                cue_targets: Dict[str, Tuple[int, int, int]] = dict(recon_colors)
                cue_target_b: Dict[str, int] = dict(recon_brightness)
                if "all" in active_cue.devices:
                    for d in self._device_keys:
                        cue_targets[d] = active_cue.devices["all"].color
                        if active_cue.devices["all"].brightness is not None:
                            cue_target_b[d] = active_cue.devices["all"].brightness
                for d, tgt in active_cue.devices.items():
                    if d != "all":
                        cue_targets[d] = tgt.color
                        if tgt.brightness is not None:
                            cue_target_b[d] = tgt.brightness
                self._target_colors = cue_targets
                self._base_brightness.update(cue_target_b)
                for d, tb in cue_target_b.items():
                    if d in prior_b and prior_b[d] != tb:
                        self._start_brightness[d] = prior_b[d]
                        self._transitioning_brightness_devices.add(d)
            else:
                self._is_transitioning = False
                self.telemetry.is_transitioning = False
                self._target_colors = recon_colors
                self._start_colors = dict(recon_colors)
        else:
            self._is_transitioning = False
            self.telemetry.is_transitioning = False
            self._target_colors = recon_colors
            self._start_colors = dict(recon_colors)

        self._current_colors.update(recon_colors)
        dispatch_colors = dict(recon_colors)
        if "h6076" in recon_colors:
            h6076_base = recon_colors["h6076"]
            try:
                res = await self.controller.set_device_color_mask(
                    "h6076", h6076_base[0], h6076_base[1], h6076_base[2], 0x007F
                )
                if res is not None and res.success:
                    dispatch_colors.pop("h6076", None)
            except Exception as exc:
                logger.warning("Failed to restore H6076 mask on seek: %s", exc)
        await self._dispatch_target_colors(dispatch_colors)
        if not self._is_transitioning:
            await self._dispatch_base_segment_groups(list(recon_colors.keys()))

    # -----------------------------------------------------------------------
    # Continuous Playback Loop
    # -----------------------------------------------------------------------

    async def play_to_completion(self, poll_interval_s: float = 0.05) -> None:
        """Run continuous real-time playback until timeline duration is reached."""
        self._running = True
        self._stopped = False
        duration = self.timeline.duration_s

        while self._running and not self._stopped:
            t = self.clock.current_time()
            await self.step()

            if t >= duration and not self._is_transitioning:
                break

            await asyncio.sleep(poll_interval_s)

        self._running = False

    def stop(self) -> None:
        """Stop playback loop cleanly."""
        self._stopped = True
        self._running = False
        self._active_effects.clear()
        self._active_accent = None
