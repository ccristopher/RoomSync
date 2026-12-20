"""Headless exact-show playback and album-art ambience for ordinary Cider use.

Launch: py -m roomsync.engine.autopilot
Generation is disabled by default. --experimental-generation opts into RAM-only,
uncertified acquisition, Maestro analysis and provisional playback.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path

from roomsync.audio.cider import AnimatedArtworkResolver, CiderClient
from roomsync.engine.ambient import FALLBACK, AmbientScene, PaletteLoader
from roomsync.engine.cache import ShowCache, TrackIdentity
from roomsync.engine.chill import ChillPolicy
from roomsync.engine.choreography import ChoreographyPlayer, CiderTimelineClock
from roomsync.engine.console import ConsoleReporter
from roomsync.engine.fixture_lifecycle import FixtureConnectionManager
from roomsync.engine.power_control import PowerGate, StaleOutput, scale_brightness
from roomsync.hardware.discovery import create_concert_controller
from roomsync.hardware.lock import InstanceLock, hardware_session  # noqa: F401 (re-exported)
from roomsync.hardware.unified import UnifiedLightingController

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)
CAPTURE_BLOCKER = (
    "Process-loopback has zero device positions; continuity integration, "
    "source lifecycle and song origin are unverified. Capturable mode routes music through the Cider host."
)


def automatic_acquisition_allowed():
    # No CLI override or JSON "verified" flag can approve an unvalidated source.
    return False


def track_signature(track):
    return (
        tuple(getattr(track, k, None) for k in ("track_id", "title", "artist", "album", "duration_ms"))
        if track
        else None
    )


class StrictCiderClock(CiderTimelineClock):
    """Retain the production clock; tighten only Autopilot's recording match."""

    expected_identity = None

    def is_track_matched(self):
        return (
            self.expected_identity is not None
            and TrackIdentity.from_track(self.current_track) == self.expected_identity
        )


class LeasedLight:
    """Check the observation epoch immediately before EVERY device command."""

    def __init__(self, device, lease):
        self.device = device
        self.lease = lease
        self.authored_level = None
        self.sent_level = None
        self.last_brightness_attempt = -math.inf
        self.master_state = "on"
        self.last_master_power_attempt = -math.inf
        self.segments = {}

    @property
    def output_key(self):
        return next(
            (k for k in ("h6076", "h617a", "zengge") if UnifiedLightingController.match_device(self.device, k)),
            self.device.short_name,
        )

    @property
    def segment_count(self):
        return (
            7
            if self.output_key == "h6076"
            else 15
            if (self.output_key == "h617a" and getattr(self.device, "segment_control_enabled", False))
            else 1
        )

    @property
    def whole_device_mask(self):
        return (1 << self.segment_count) - 1

    def remember_scene(self, method, args):
        owner, key = self.lease.owner, self.output_key
        if method == "set_brightness":
            self.authored_level = args[0]
            owner.scene_brightness[key] = args[0]
        elif method in ("set_color", "set_color_mask"):
            rgb = tuple(args[:3])
            mask = args[3] if method == "set_color_mask" else self.whole_device_mask
            if self.segment_count > 1:
                self.segments.update({s: rgb for s in range(self.segment_count) if mask & (1 << s)})
            if method == "set_color" or mask == self.whole_device_mask or key not in owner.scene_colors:
                owner.scene_colors[key] = rgb
            if key == "zengge":
                if self.authored_level is None:
                    self.authored_level = getattr(self.device, "current_brightness", 100)
                owner.scene_brightness[key] = self.authored_level

    def record_output_segments(self, method, args):
        """Remember only returned, policy-transformed segmented color writes."""
        if self.segment_count <= 1 or method not in ("set_color", "set_color_mask"):
            return
        colors = self.lease.owner.output_segments.setdefault(self.output_key, [None] * self.segment_count)
        mask = args[3] if method == "set_color_mask" else self.whole_device_mask
        for segment in range(self.segment_count):
            if mask & (1 << segment):
                colors[segment] = tuple(args[:3])

    async def power_write(self, method, args, epoch, revision):
        """Only the render-owned power transaction uses this captured lease."""
        owner = self.lease.owner
        hardware_enabled = owner.power_gate.enabled and owner.master_brightness > 0
        master_zero_stage = (
            owner.power_gate.enabled and owner.master_brightness == 0 and method == "set_brightness" and args == (0,)
        )
        if (
            owner.closed
            or self.lease is not owner.lease
            or self.lease.epoch != epoch
            or epoch != owner.epoch
            or revision != owner.power_gate.revision
            or (method == "turn_on" and not hardware_enabled)
            or (method != "turn_off" and not (hardware_enabled or master_zero_stage))
            or (method == "turn_off" and hardware_enabled)
        ):
            raise StaleOutput("Revoked power transition.")
        if method in ("set_color", "set_color_mask"):
            args = (*owner.output_color(self.output_key, args[:3]), *args[3:])
        try:
            actual = method if method != "set_color_mask" or hasattr(self.device, method) else "set_color"
            actual_args = args if actual == method else args[:3]
            if actual == "set_color" and self.output_key == "zengge":
                self.device.current_brightness = 0
            value = await getattr(self.device, actual)(*actual_args)
        except Exception as exc:
            owner._record_output_failure(self.output_key, exc)
            raise
        self.record_output_segments(actual, actual_args)
        key = self.output_key
        owner.api_output[key] = dict(
            method=method, monotonic_s=time.perf_counter(), status="returned", confirmed=None, physically_measured=False
        )
        owner.command_successes[key] = owner.command_successes.get(key, 0) + 1
        if method == "set_brightness":
            self.sent_level = args[0]
            owner.output_brightness[key] = args[0]
        elif method in ("set_color", "set_color_mask") and (method == "set_color" or args[3] == self.whole_device_mask):
            owner.output_colors[key] = tuple(args[:3])
        return value

    def __getattr__(self, name):
        return getattr(self.device, name)

    @property
    def virtual_output(self):
        # Let _write advance the authored scene for offline fixtures. Otherwise
        # a failed restore keeps an effect in control of every other fixture.
        return self.output_key in self.lease.owner.disconnected_fixtures

    @property
    def current_brightness(self):
        # The scheduler's embedded Zengge effects speak authored coordinates.
        return self.authored_level if self.authored_level is not None else self.device.current_brightness

    @current_brightness.setter
    def current_brightness(self, level):
        # Cache only. The following leased color write validates ownership before
        # publishing the scaled value into the adapter's embedded packet cache.
        self.authored_level = max(0, min(100, int(level)))

    async def _write(self, method, *args):
        owner = self.lease.owner
        if (
            owner.closed
            or self.lease.epoch != owner.epoch
            or (self.lease.content_session is not None and not self.lease.content_session.valid)
        ):
            raise StaleOutput("Discarded command from previous playback state.")
        if owner.chill_policy.recording:
            owner.chill_policy.capture(self, method, args)
            if owner.chill_policy.staging:
                if method == "set_brightness":
                    self.authored_level = args[0]
                return 0.0
        if not owner.power_gate.allows(self):
            self.remember_scene(method, args)
            return 0.0  # Virtual renderer progress; never a physical observation.
        embedded = method == "set_color" and UnifiedLightingController.match_device(self.device, "zengge")
        ceiling = owner.fixture_trims.get(self.output_key, 100)
        constrained = owner.master_brightness != 100 or ceiling != 100
        if (
            method in ("set_color", "set_color_mask")
            and not embedded
            and constrained
            and (self.sent_level is None or self.sent_level > ceiling)
        ):
            # A legacy color-only timeline has no authored brightness coordinate.
            # Establish its nominal 100% baseline through this same lease before
            # its first color can use an unknown remembered hardware level. A
            # lowered trim also caps a held level before any new color packet.
            await self._write("set_brightness", self.authored_level if self.authored_level is not None else 100)
            if (
                owner.closed
                or self.lease.epoch != owner.epoch
                or (self.lease.content_session is not None and not self.lease.content_session.valid)
            ):
                raise StaleOutput("Discarded command from previous playback state.")
        if method == "set_brightness":
            self.authored_level = args[0]
            self.last_brightness_attempt = time.perf_counter()
            args = (owner.output_level(self.output_key, self.authored_level),)
        authored_args = args
        if method in ("set_color", "set_color_mask"):
            args = (*owner.output_color(self.output_key, args[:3]), *args[3:])
        try:
            if embedded:
                if self.authored_level is None:
                    self.authored_level = self.device.current_brightness
                self.device.current_brightness = owner.output_level(self.output_key, self.authored_level)
            value = await getattr(self.device, method)(*args)
        except Exception as exc:
            owner._record_output_failure(self.output_key, exc)
            raise
        self.record_output_segments(method, args)
        if method == "set_brightness":
            self.sent_level = args[0]
        elif embedded:
            self.sent_level = self.device.current_brightness
        key = next(
            (k for k in ("h6076", "h617a", "zengge") if UnifiedLightingController.match_device(self.device, k)), None
        )
        if key:
            owner.api_output[key] = dict(
                method=method,
                monotonic_s=time.perf_counter(),
                status="returned",
                confirmed=None,
                physically_measured=False,
            )
            owner.command_successes[key] = owner.command_successes.get(key, 0) + 1
            if method == "set_brightness":
                owner.output_brightness[key] = args[0]
                owner.authored_brightness[key] = self.authored_level
            elif method == "set_color" or (method == "set_color_mask" and args[3] == self.whole_device_mask):
                owner.output_colors[key] = tuple(args[:3])
                if embedded:
                    owner.output_brightness[key] = self.sent_level
                    owner.authored_brightness[key] = self.authored_level
        logical_args = (self.authored_level,) if method == "set_brightness" else authored_args
        if self.lease.epoch == owner.epoch:
            self.remember_scene(method, logical_args)
        if embedded and self.lease.epoch == owner.epoch:
            owner.scene_brightness[self.output_key] = self.authored_level
        return value

    async def set_color(self, r, g, b):
        return await self._write("set_color", r, g, b)

    async def turn_on(self):
        raise StaleOutput("Power writes require the render-owned transaction.")

    async def turn_off(self):
        raise StaleOutput("Power writes require the render-owned transaction.")

    async def set_brightness(self, level):
        return await self._write("set_brightness", level)

    async def set_color_mask(self, r, g, b, mask):
        if self.output_key == "h617a":
            if not getattr(self.device, "segment_control_enabled", False):
                return await self.set_color(r, g, b)
            from roomsync.hardware.govee_ble import build_segment_color_packet

            build_segment_color_packet(r, g, b, mask)  # Reject before virtual progress too.
        if hasattr(self.device, "set_color_mask"):
            return await self._write("set_color_mask", r, g, b, mask)
        return await self.set_color(r, g, b)


class OutputLease(UnifiedLightingController):
    def __init__(self, owner):
        self.owner = owner
        self.epoch = owner.epoch
        self.content_session = None
        super().__init__([LeasedLight(device, self) for device in owner.controller.devices])

    async def _update_device_color(self, dev, r, g, b):
        if isinstance(dev, LeasedLight) and not self.owner.power_gate.allows(dev):
            from roomsync.hardware.unified import DeviceUpdateResult

            try:
                ms = await dev.set_color(r, g, b)
                return DeviceUpdateResult(
                    dev.name, dev.short_name, dev.transport, (r, g, b), True, ms, None, "virtual", None
                )
            except Exception as exc:
                return DeviceUpdateResult(
                    dev.name, dev.short_name, dev.transport, (r, g, b), False, 0.0, str(exc), "failed", None
                )
        return await super()._update_device_color(dev, r, g, b)

    async def _update_device_brightness(self, dev, level):
        if isinstance(dev, LeasedLight) and not self.owner.power_gate.allows(dev):
            from roomsync.hardware.unified import DeviceUpdateResult

            lvl = max(0, min(100, int(level)))
            try:
                ms = await dev.set_brightness(lvl)
                return DeviceUpdateResult(
                    dev.name, dev.short_name, dev.transport, (0, 0, 0), True, ms, None, "virtual", None, brightness=lvl
                )
            except Exception as exc:
                return DeviceUpdateResult(
                    dev.name,
                    dev.short_name,
                    dev.transport,
                    (0, 0, 0),
                    False,
                    0.0,
                    str(exc),
                    "failed",
                    None,
                    brightness=lvl,
                )
        return await super()._update_device_brightness(dev, level)


class Autopilot:
    def __init__(
        self,
        controller,
        cache,
        client=None,
        palette_loader=None,
        *,
        provisional_cache=None,
        session_factory=None,
        provisional_startup="immediate",
        automatic_generation=None,
        preferences_file=None,
        motion_artwork_resolver=None,
    ):
        self.controller = controller
        self.cache = cache
        self.client = client or CiderClient(timeout=0.7)
        self.palette_loader = palette_loader or PaletteLoader()
        self.motion_artwork_resolver = motion_artwork_resolver or AnimatedArtworkResolver(self.client)
        self.animated_artwork_url = None
        self._motion_artwork_key = None
        self._motion_artwork_revision = 0
        self._motion_artwork_abort = None
        self.clock = StrictCiderClock()
        self.epoch = 0
        self.closed = False
        self.observed = False
        self.track = None
        self.identity = None
        self.signature = None
        self.show = None
        self.player = None
        self.player_signature = None
        self.show_starts = 0
        self.mode = "disconnected"
        self.selected_mode = "concert"
        self.chill = False
        self.chill_policy = ChillPolicy()
        self._chill_changed = False
        self.mode_commands = deque(maxlen=32)
        self.pending_mode_commands = deque()
        self.pending_connections = deque()
        self.connections = FixtureConnectionManager(self)
        self._startup_connections = self.connections.startup_tasks
        self._connection_tasks = self.connections.active_tasks
        self.disconnected_fixtures = set()
        self.master_brightness = 100
        self.fixture_trims = {}
        self.fixture_color_locks = {}
        self._color_changed = {}
        self._trim_changed = set()
        self._master_changed = False
        self.art_signature = None
        self._artwork_revision = 0
        self.palette = FALLBACK
        self.ambient = AmbientScene()
        from roomsync.engine.album_art import AlbumArtBrightness

        self.album_art_brightness = AlbumArtBrightness()
        self._last_art_palette = -math.inf
        self.lease = OutputLease(self)
        self.power_gate = PowerGate(self)
        self.api_output = {}
        self.api_metadata_observed = None
        self.api_last_output_error = None
        self.api_last_output_error_detail = None
        self.fixture_errors = {}
        self.output_colors = {}
        self.output_segments = {}
        self.output_brightness = {}
        self.authored_brightness = {}
        self.scene_colors = {}
        self.scene_brightness = {}
        self.hardware_failures = 0
        self.command_successes = {}
        self.hardware = {}
        self.last_error = None
        self._last_ambient = -math.inf
        self._ambient_epoch = -1
        self.provisional_cache = provisional_cache
        self.provisional_playback_enabled = provisional_cache is not None
        self.automatic_generation = automatic_generation
        self.generation_enabled_at_startup = bool(
            automatic_generation and getattr(automatic_generation, "enabled", True)
        )
        self.session_factory = session_factory
        self.provisional = None
        self.content_session = None
        self.content_key = None
        self.content_serial = 0
        self.latest_observation = None
        self.session_history = deque(maxlen=32)
        self.transitions = deque(maxlen=128)
        self.cue_callbacks = deque(maxlen=3000)
        self.handover = None
        self._hot_swap_fade = False
        self._player_kind = None
        self.player_content_key = None
        self._content_guard = None
        self._provisional_resume = None
        self._counter_recovery = None
        self._counter_recovery_attempts = 0
        self._capture_recovery_attempts = 0
        self._capture_recovery_ready_since = None
        self.counter_recoveries = deque(maxlen=16)
        if provisional_startup not in ("immediate", "ambient"):
            raise ValueError("invalid_provisional_startup")
        self.provisional_startup = provisional_startup
        self.preferences_file = Path(preferences_file) if preferences_file else None

    def _save_preferences(self):
        if self.preferences_file is None:
            return
        from roomsync.desktop.preferences import save_preferences, snapshot_autopilot_preferences

        save_preferences(self.preferences_file, snapshot_autopilot_preferences(self))

    def _record_output_failure(self, fixture_key, exc):
        """Record total and per-fixture output failure diagnostics for StateAPI."""
        self.hardware_failures += 1
        err_type = type(exc).__name__
        self.api_last_output_error = err_type
        self.api_last_output_error_detail = f"{fixture_key}: {err_type}: {exc}"
        entry = self.fixture_errors.setdefault(fixture_key, dict(count=0, last_error=None, monotonic_s=None))
        entry["count"] += 1
        entry["last_error"] = f"{err_type}: {exc}"
        entry["monotonic_s"] = time.perf_counter()

    def observe(self, track, now=None, observation=None):
        """One metadata owner; duplicates never restart a show or spawn work."""
        now = time.perf_counter() if now is None else now
        self.observed = True
        self.api_metadata_observed = now
        previous_state = getattr(self.track, "state", None)
        signature = track_signature(track)
        changed = signature != self.signature
        if changed or getattr(track, "artwork_url", None) != getattr(self.track, "artwork_url", None):
            self._artwork_revision += 1
            self.art_signature = None
        if changed or track is None or getattr(track, "state", None) in ("idle", "stopped"):
            self._provisional_resume = None
        elif (
            previous_state == "playing"
            and track.state == "paused"
            and self.player is not None
            and self._player_kind == "provisional"
        ):
            # Save the musical coordinate BEFORE revoking its content owner or
            # updating Cider's differently phased REST clock. No origin survives.
            self._provisional_resume = dict(
                position_s=max(self.player.clock.current_time(), self.player._last_evaluated_time),
                content_owned=self.player.clock is not self.clock,
            )
        valid_position = (
            track is not None
            and isinstance(track.current_time_s, (int, float))
            and math.isfinite(track.current_time_s)
            and track.current_time_s >= 0
        )
        resume = self._provisional_resume
        if (
            resume is not None
            and valid_position
            and self.identity is not None
            and track.current_time_s <= self.identity.duration_ms / 1000 + 1
            and (
                observation is None
                or (
                    not observation.error
                    and observation.rate == 1
                    and observation.received - observation.requested <= 0.5
                )
            )
        ):
            paused_position = resume.get("paused_position_s")
            if previous_state == "paused" and paused_position is not None:
                delta = track.current_time_s - (
                    resume["paused_anchor_position_s"] if track.state == "paused" else paused_position
                )
                # The production clock resets every paused sample and cannot
                # flag these seeks. Use raw metadata, never content/Cider phase.
                # At resume, allow ordinary progress since the last paused poll.
                if (
                    delta < -0.1
                    or (track.state == "paused" and delta > 0.1)
                    or (track.is_playing() and delta > max(0.0, now - resume["paused_received_s"]) + 0.5)
                ):
                    # A new intentional traversal may revisit consumed cues.
                    # Keep content ownership: a new fingerprint lock is required.
                    resume["position_s"] = 0.0
            if track.state == "paused":
                if paused_position is None or previous_state != "paused":
                    resume["paused_anchor_position_s"] = track.current_time_s
                resume.update(paused_position_s=track.current_time_s, paused_received_s=now)
        was_valid = self.clock.current_track is not None
        state = self.clock.update_from_track(track if valid_position else None, now_perf=now)
        if changed or previous_state != getattr(track, "state", None) or state.is_seek or was_valid != valid_position:
            self.epoch += 1
        self.track = track
        motion_key = self.motion_artwork_resolver.cache_key(track)
        if motion_key != self._motion_artwork_key:
            self._motion_artwork_key = motion_key
            self._motion_artwork_revision += 1
            if self._motion_artwork_abort is not None:
                self._motion_artwork_abort.set()
            found, cached_motion = self.motion_artwork_resolver.peek_cached(track)
            self.animated_artwork_url = cached_motion if found else None
        registry = getattr(self.automatic_generation, "artwork_snapshots", None)
        artwork_identity = TrackIdentity.from_track(track)
        if registry is not None and artwork_identity is not None:
            registry.expect(asdict(artwork_identity), getattr(track, "artwork_url", None))
        if changed:
            self._hot_swap_fade = False
            self.album_art_brightness.last_time = None
            self.album_art_brightness.levels.clear()
            if self.power_gate.revision:
                self.scene_colors.clear()
                self.scene_brightness.clear()
                for device in self.lease.devices:
                    device.segments.clear()
            self.signature = signature
            self.identity = TrackIdentity.from_track(track)
            self.show = self.cache.get(self.identity)
            self.provisional = (
                self.provisional_cache.get(self.identity)
                if self.provisional_playback_enabled and self.provisional_cache and self.show is None
                else None
            )
            self.palette = FALLBACK
            self._last_ambient = -math.inf
        elif (
            self.automatic_generation
            and track
            and track.is_playing()
            and previous_state != getattr(track, "state", None)
            and track.current_time_s is not None
            and track.current_time_s <= 0.05
        ):
            self.show = self.cache.get(self.identity)
            self.provisional = (
                self.provisional_cache.get(self.identity)
                if self.provisional_playback_enabled and self.show is None
                else None
            )
        if self.show is None and self.provisional is None and self.identity is not None:
            # Verified cache admission is independent of acquisition. A newly
            # eligible exact show may leave ambient fallback at the current clock.
            self.show = self.cache.get(self.identity)
            # If a provisional show just finished generating while the user is
            # already listening to that track, adopt it seamlessly right away.
            if self.show is None and self.provisional_playback_enabled and self.provisional_cache:
                self._adopt_published_provisional()
        if track is not None and previous_state != getattr(track, "state", None):
            self._last_ambient = -math.inf
        if (
            track is not None
            and self.automatic_generation is not None
            and not getattr(self.automatic_generation, "ready", True)
        ):
            notify = getattr(self.automatic_generation, "notify_cider_available", None)
            if callable(notify):
                notify()
        if track is None:
            self.mode = "disconnected"
        elif not track.title or track.state in ("idle", "stopped"):
            self.mode = "idle"
        elif not track.is_playing():
            self.mode = "paused"
        elif self.selected_mode == "concert" and self.show and valid_position:
            self.mode = "cached-concert"
        else:
            self.mode = "album-art-ambient"
        if self.provisional_cache is not None:
            if observation is None:
                from roomsync.audio.acquisition import Observation

                observation = Observation(now, now, track)
            self.latest_observation = observation
            if changed or previous_state != getattr(track, "state", None) or was_valid != valid_position:
                self.content_serial += 1
                self._content_guard = None
                self._counter_recovery = None
                self._counter_recovery_attempts = 0
                self._capture_recovery_attempts = 0
                self._capture_recovery_ready_since = None
                if self.content_session:
                    self.content_session.revoke("playback_lifecycle_changed")
            if self.desired_content_key():
                from roomsync.audio.content_sync import TimingGuard

                if self._content_guard is None:
                    self._content_guard = TimingGuard(asdict(self.identity))
                reason = self._content_guard.observe(observation)
                if reason in ("backward_seek_or_restart", "forward_seek"):
                    if self._provisional_resume is not None:
                        self._provisional_resume["position_s"] = 0.0
                    self.content_serial += 1
                    self._counter_recovery = None
                    self._counter_recovery_attempts = 0
                    self._capture_recovery_attempts = 0
                    self._capture_recovery_ready_since = None
                    self._content_guard = TimingGuard(asdict(self.identity))
                    self._content_guard.observe(observation)
                    if self.content_session:
                        self.content_session.revoke(reason)
                elif self.content_session and self.content_key == self.desired_content_key():
                    self.content_session.feed(observation)
                self._recover_stalled_counter(observation, reason)
                self._recover_capture_stream(observation)
            self._content_mode()
        if self.automatic_generation and observation is not None:
            self.automatic_generation.feed(
                observation, self.identity is not None and self.show is None and self.provisional is None
            )

    def apply_mode_commands(self):
        """Scoped control intents at the render boundary; no device I/O."""
        while self.pending_mode_commands:
            request, future = self.pending_mode_commands.popleft()
            if not future.set_running_or_notify_cancel():
                continue
            if request.get("intent") == "set-fixture-connection":
                self.pending_connections.append((request, future))
                continue
            result = self._dispatch_control_command(request)
            self.mode_commands.append(result)
            future.set_result(result)

    def _dispatch_control_command(self, request: dict) -> dict:
        """Route synchronous control requests to their dedicated private handlers."""
        intent = request.get("intent")
        if intent == "set-autopilot":
            return self._apply_autopilot_control(request)
        if intent == "set-chill":
            return self._apply_chill_control(request)
        if intent == "set-fixture-color":
            return self._apply_fixture_color_lock(request)
        if intent == "set-fixture-trim":
            return self._apply_fixture_trim(request)
        if intent == "set-power":
            return self._apply_power_control(request)
        if intent == "set-master":
            return self._apply_master_brightness(request)
        return self._apply_mode_selection(request)

    def _apply_autopilot_control(self, request: dict) -> dict:
        """Enable or disable background automatic choreography generation."""
        service = self.automatic_generation
        reason = "engine_stopped" if self.closed else "generation_unavailable" if service is None else None
        if reason is None:
            service.set_enabled(request["autopilot"])
            if request["autopilot"]:
                was_enabled = self.provisional_playback_enabled
                self.provisional_playback_enabled = True
                if not was_enabled and self.identity is not None and self.show is None and self.provisional_cache:
                    # Enabling during an existing listen must select its
                    # saved show without waiting for a track change.
                    self.provisional = self.provisional_cache.get(self.identity)
            self._save_preferences()
        return dict(
            request_id=request["request_id"],
            autopilot=request["autopilot"],
            status="rejected" if reason else "acknowledged",
            reason=reason,
        )

    def _apply_chill_control(self, request: dict) -> dict:
        """Toggle relaxed lighting dynamics and coordinate player overlay restoration."""
        result = dict(
            request_id=request["request_id"],
            chill=request["chill"],
            status="rejected" if self.closed else "acknowledged",
            reason="engine_stopped" if self.closed else None,
            physically_confirmed=False,
        )
        if not self.closed and request["chill"] != self.chill:
            self.chill = request["chill"]
            self._chill_changed = True
            self.epoch += 1
            self._last_ambient = -math.inf
            self._last_art_palette = -math.inf
            self.chill_policy.last_frame = -math.inf
            self.chill_policy.levels.clear()
            self.chill_policy.peaks.clear()
            self.album_art_brightness.last_time = None
            self.album_art_brightness.levels.clear()
            if not self.chill and self.player:
                # Request current overlay/fade output from the existing
                # player. No cue cursor, effect origin or clock resets.
                self.player._last_dispatch_wall_time = -math.inf
                if self.player._active_accent:
                    self.player._active_accent.attack_pending = True
                    self.player._active_accent.last_decay_dispatch_wall = -math.inf
                for effect in self.player._active_effects:
                    effect._runtime_dispatch.clear()
            self._save_preferences()
        return result

    def _apply_fixture_color_lock(self, request: dict) -> dict:
        """Lock or release a fixture to a static color override."""
        key = request["fixture"]
        color = tuple(request["color_lock"]) if request["color_lock"] is not None else None
        result = dict(
            request_id=request["request_id"],
            fixture=key,
            color_lock=color,
            status="rejected" if self.closed else "acknowledged",
            reason="engine_stopped" if self.closed else None,
            physically_confirmed=False,
        )
        unsafe = any(d.output_key == key and getattr(d.device, "double_send", False) for d in self.lease.devices)
        if unsafe:
            result.update(status="rejected", reason="deferred_adapter_output_not_color_lock_safe")
        if not self.closed and not unsafe:
            self.fixture_color_locks[key] = color
            if request.get("reset_trim"):
                self.fixture_trims[key] = 100
                self._trim_changed.add(key)
            self._color_changed[key] = -math.inf
            self.epoch += 1
            self._save_preferences()
        return result

    def _apply_fixture_trim(self, request: dict) -> dict:
        """Adjust per-fixture output level scaling factor."""
        key = request["fixture"]
        result = dict(
            request_id=request["request_id"],
            fixture=key,
            trim=request["trim"],
            status="rejected" if self.closed else "acknowledged",
            reason="engine_stopped" if self.closed else None,
            physically_confirmed=False,
        )
        if not self.closed and request["trim"] != self.fixture_trims.get(key, 100):
            self.fixture_trims[key] = request["trim"]
            self._trim_changed.add(key)
            self.epoch += 1
            self._save_preferences()
        return result

    def _apply_power_control(self, request: dict) -> dict:
        """Accept power gating requests (on/off) and record power revisions."""
        result = dict(
            request_id=request["request_id"],
            power=request["power"],
            status="rejected" if self.closed else "acknowledged",
            reason="engine_stopped" if self.closed else None,
        )
        if not self.closed:
            self.power_gate.accept(request["power"], request["request_id"])
        result.update(power_revision=self.power_gate.revision, physically_confirmed=False)
        return result

    def _apply_master_brightness(self, request: dict) -> dict:
        """Update global master brightness scaling."""
        result = dict(
            request_id=request["request_id"],
            master_brightness=request["master_brightness"],
            status="rejected" if self.closed else "acknowledged",
            reason="engine_stopped" if self.closed else None,
            physically_confirmed=False,
        )
        if not self.closed and request["master_brightness"] != self.master_brightness:
            self.master_brightness = request["master_brightness"]
            self.epoch += 1
            self._master_changed = True
            self._save_preferences()
        return result

    def _apply_mode_selection(self, request: dict) -> dict:
        """Switch overall lighting mode (album-art or concert) and handle scene reconstruction."""
        result = dict(
            request_id=request["request_id"],
            mode=request["mode"],
            status="rejected" if self.closed else "acknowledged",
            reason="engine_stopped" if self.closed else None,
        )
        if not self.closed and request["mode"] != self.selected_mode:
            if self.player and self._player_kind == "provisional":
                self._provisional_resume = dict(
                    position_s=max(self.player.clock.current_time(), self.player._last_evaluated_time),
                    content_owned=self.player.clock is not self.clock,
                )
            self.selected_mode = request["mode"]
            self.chill_policy.levels.clear()
            self.chill_policy.peaks.clear()
            self.chill_policy.last_frame = -math.inf
            self.album_art_brightness.last_time = None
            self.album_art_brightness.levels.clear()
            self.epoch += 1
            self.content_serial += 1
            self._content_guard = None
            if self.content_session:
                self.content_session.revoke("user_mode_changed")
            if self.player:
                self.player.stop()
                self.player = None
            self.handover = None
            self._ambient_epoch = -1
            self._last_ambient = -math.inf
            if self.track and self.track.is_playing():
                self.mode = (
                    "cached-concert"
                    if self.selected_mode == "concert" and self.show and self.clock.current_track
                    else "album-art-ambient"
                )
                self._content_mode()
            self._save_preferences()
        return result

    async def apply_connection_commands(self):
        """Gate the affected fixture between frames while its transport changes."""
        await self.connections.apply_commands()

    def output_color(self, key, rgb):
        lock = self.fixture_color_locks.get(key)
        if lock is None:
            return tuple(rgb)
        # Preserve RGB intensity envelopes and black spatial regions, not just
        # whole-fixture brightness. Only chromatic content is replaced.
        peak = max(rgb)
        return tuple((v * peak + 127) // 255 for v in lock)

    async def refresh_color_output(self):
        for device in self.lease.devices:
            key = device.output_key
            if (
                key not in self._color_changed
                or not self.power_gate.allows(device)
                or time.perf_counter() - self._color_changed[key] < 0.5
            ):
                continue
            if not device.device.is_connected and not getattr(device.device, "auto_reconnect", False):
                continue
            color = self.scene_colors.get(key)
            if color is None:
                continue
            self._color_changed[key] = time.perf_counter()
            try:
                if device.segments:
                    grouped = {}
                    for segment, rgb in device.segments.items():
                        grouped[rgb] = grouped.get(rgb, 0) | (1 << segment)
                    for rgb, mask in grouped.items():
                        await device.set_color_mask(*rgb, mask)
                else:
                    await device.set_color(*color)
                del self._color_changed[key]
            except Exception as exc:
                logger.debug("Deferred color update for %s (will retry at 2 Hz): %s", key, exc)

    def output_level(self, key, authored):
        """Scale once in authored coordinates, then apply the fixture ceiling."""
        return min(scale_brightness(authored, self.master_brightness), self.fixture_trims.get(key, 100))

    def virtual_fixture_state(self, device):
        """Read-only policy-scaled virtual scene for simulator mirroring (never physical)."""
        key = next(
            (k for k in ("h6076", "h617a", "zengge") if self.controller.match_device(device, k)), device.short_name
        )
        if not self.power_gate.enabled:
            return None, 0, None
        raw_col = self.scene_colors.get(key)
        raw_bri = self.scene_brightness.get(key)
        v_col = list(self.output_color(key, raw_col)) if raw_col is not None else None
        v_bri = self.output_level(key, raw_bri) if raw_bri is not None else None
        leased = next((d for d in self.lease.devices if d.device is device), None)
        seg_count = leased.segment_count if leased is not None else 1
        v_segs = None
        if seg_count > 1 and leased is not None and (leased.segments or raw_col is not None):
            v_segs = [
                list(self.output_color(key, leased.segments[i]))
                if i in leased.segments
                else (list(v_col) if v_col is not None else None)
                for i in range(seg_count)
            ]
        return v_col, v_bri, v_segs

    async def refresh_master_output(self):
        """Same producer/lease, including held scenes. Failed writes retry at 2 Hz."""
        immediate = self._master_changed
        self._master_changed = False
        trims = self._trim_changed
        self._trim_changed = set()
        for device in self.lease.devices:
            if (
                (immediate and self.master_brightness != 100)
                or device.output_key in trims
                or (
                    self.master_brightness == 0
                    and device.sent_level is None
                    and getattr(device.device, "is_connected", False)
                )
            ):
                if device.authored_level is None:
                    device.authored_level = getattr(device.device, "current_brightness", 100)
        now = time.perf_counter()
        await asyncio.gather(
            *(
                self.lease._update_device_brightness(device, device.authored_level)
                for device in self.lease.devices
                if device.authored_level is not None
                and self.power_gate.allows(device)
                and device.sent_level != self.output_level(device.output_key, device.authored_level)
                and (immediate or device.output_key in trims or now - device.last_brightness_attempt >= 0.5)
            )
        )

    def _recover_stalled_counter(self, observation, problem):
        """A recovered counter permits fresh matching, never reuse of a failed lock."""
        key = self.desired_content_key()
        session = self.content_session
        if not key or not session or self.content_key != key or session.reason != "stalled_counter":
            self._counter_recovery = None
            return
        # Capture the consumed coordinate before ambient rendering drops the
        # old player. Every recovery, including Cider-first startup, needs new
        # content evidence and must not replay already consumed cues.
        floor = 0.0
        if self.player and self._player_kind == "provisional":
            floor = max(self.player.clock.current_time(), self.player._last_evaluated_time)
        else:
            floor = session.report.get("playback_last", {}).get("corrected_song_s", 0.0)
        resume = self._provisional_resume or dict(position_s=0.0, content_owned=True)
        resume.update(position_s=max(resume["position_s"], floor), content_owned=True)
        self._provisional_resume = resume
        if self._counter_recovery_attempts >= 2:
            return
        pos = observation.track.current_time_s
        recovery = self._counter_recovery
        if problem or recovery is None:
            self._counter_recovery = dict(
                position_s=pos, started_position_s=pos, started_perf_s=observation.received, advances=0
            )
            return
        if pos <= recovery["position_s"]:
            return
        recovery["position_s"] = pos
        recovery["advances"] += 1
        if (
            recovery["advances"] < 2
            or pos - recovery["started_position_s"] < 0.5
            or observation.received - recovery["started_perf_s"] < 0.25
        ):
            return
        self._counter_recovery_attempts += 1
        self.content_serial += 1
        self.epoch += 1
        self.counter_recoveries.append(
            dict(
                reason="stalled_counter",
                serial=self.content_serial,
                attempt=self._counter_recovery_attempts,
                received_perf_s=observation.received,
                position_s=pos,
                confirmed_advances=recovery["advances"],
                fresh_content_lock_required=True,
            )
        )
        self._counter_recovery = None

    def _adopt_published_provisional(self):
        """Seamlessly adopt a newly-published provisional show for the currently playing track."""
        if (
            self.show is not None
            or self.provisional is not None
            or not self.provisional_playback_enabled
            or self.provisional_cache is None
            or self.identity is None
        ):
            return False
        bundle = self.provisional_cache.get(self.identity)
        if bundle is None:
            return False
        self.provisional = bundle
        self._hot_swap_fade = bool(self.scene_colors)
        self.epoch += 1
        self.content_serial += 1
        self._content_guard = None
        self._counter_recovery = None
        self._counter_recovery_attempts = 0
        self._capture_recovery_attempts = 0
        self._capture_recovery_ready_since = None
        self._last_ambient = -math.inf
        if self.content_session:
            self.content_session.revoke("published_show_adopted")
        self._content_mode()
        return True

    def _recover_capture_stream(self, observation):
        """Recover from transient capture, observation, or startup event hiccups when ready again."""
        key = self.desired_content_key()
        session = self.content_session
        if not key or not session or self.content_key != key:
            self._capture_recovery_ready_since = None
            return
        reason = session.reason or ""
        transient_reasons = (
            "shared_capture_epoch_retired",
            "native_packets_stale",
            "held_out_content_disagreement",
            "metadata_stale",
            "invalid_playback_observation",
            "compatibility_completion_not_at_observed_boundary",
            "compatibility_gapless_start_not_at_observed_boundary",
            "compatibility_gapless_transition_unresolved",
        )
        is_transient = (
            reason in transient_reasons
            or reason.startswith("source_event_stream_failure:")
            or reason.startswith("source_or_transition_event:playbackStatus.transition")
        )
        if not is_transient:
            self._capture_recovery_ready_since = None
            return
        if reason == "invalid_playback_observation":
            if observation.error or observation.rate != 1 or observation.received - observation.requested > 0.5:
                self._capture_recovery_ready_since = None
                return
        if self.automatic_generation is not None and not self.automatic_generation.ready:
            self._capture_recovery_ready_since = None
            return
        if self._capture_recovery_attempts >= 4:
            return
        now = observation.received
        if self._capture_recovery_ready_since is None:
            self._capture_recovery_ready_since = now
            return
        if now - self._capture_recovery_ready_since < 0.25:
            return
        self._capture_recovery_ready_since = None
        floor = 0.0
        if self.player and self._player_kind == "provisional":
            floor = max(self.player.clock.current_time(), self.player._last_evaluated_time)
        else:
            floor = session.report.get("playback_last", {}).get("corrected_song_s", 0.0)
        resume = self._provisional_resume or dict(position_s=0.0, content_owned=True)
        resume.update(position_s=max(resume["position_s"], floor), content_owned=True)
        self._provisional_resume = resume
        self._capture_recovery_attempts += 1
        self.content_serial += 1
        self.epoch += 1
        pos = getattr(getattr(observation, "track", None), "current_time_s", None)
        self.counter_recoveries.append(
            dict(
                reason=session.reason,
                serial=self.content_serial,
                attempt=self._capture_recovery_attempts,
                received_perf_s=observation.received,
                position_s=pos,
                fresh_content_lock_required=True,
            )
        )

    def desired_content_key(self):
        if (
            self.selected_mode == "concert"
            and self.provisional_cache is not None
            and self.provisional
            and self.track
            and self.track.is_playing()
            and self.clock.current_track
        ):
            return self.signature, self.content_serial
        return None

    def _content_mode(self):
        if self.selected_mode != "concert":
            return
        if self.show is None and self.mode in ("album-art-ambient", "provisional-startup", "provisional-concert"):
            ready = (
                self.content_session and self.content_key == self.desired_content_key() and self.content_session.active
            )
            resume = self._provisional_resume
            content_resume = bool(resume and resume["content_owned"])
            if ready and content_resume:
                ready = self.content_session.clock.current_time() >= resume["position_s"]
            eligible = (
                self.desired_content_key() is not None
                and self.latest_observation
                and self.latest_observation.rate == 1
                and not self.latest_observation.error
            )
            failed = (
                self.content_session
                and self.content_key == self.desired_content_key()
                and not self.content_session.valid
            )
            gen_fatal = bool(
                self.automatic_generation
                and self.automatic_generation.failure
                and self.automatic_generation.state not in ("starting", "waiting-for-cider", "recovering")
            )
            failed = failed or gen_fatal
            self.mode = (
                "provisional-concert"
                if ready
                else "provisional-startup"
                if eligible and not failed and self.provisional_startup == "immediate" and not content_resume
                else "album-art-ambient"
            )

    async def content_worker(self):
        """Serialize teardown before each playback or recovered-counter session."""
        from roomsync.audio.provisional_playback import ProvisionalSession

        if self.automatic_generation and self.session_factory is None:

            def factory(bundle, observation):
                return ProvisionalSession(
                    bundle,
                    observation,
                    capture_factory=self.automatic_generation.capture_subscription,
                    events_factory=self.automatic_generation.events_subscription,
                    root_selector=lambda: None,
                )
        else:
            factory = self.session_factory or ProvisionalSession
        try:
            while not self.closed:
                desired = self.desired_content_key()
                if self.content_session and self.content_key != desired:
                    retired = self.content_session
                    retired.revoke("playback_lifecycle_changed")
                    joined = await asyncio.to_thread(retired.stop)
                    self.session_history.append(retired.evidence())
                    if (
                        not joined
                        or retired.report.get("native_joined") is False
                        or retired.report.get("events_joined") is False
                    ):
                        # Never overlap a new capture with a worker that failed cleanup.
                        raise RuntimeError("provisional_worker_cleanup_failed")
                    self.content_session = None
                    self.content_key = None
                # Metadata may change again while the previous native/event
                # owners are joining. Select the latest key only after cleanup.
                desired = self.desired_content_key()
                obs = self.latest_observation
                obs_healthy = (
                    obs is not None and not obs.error and obs.rate == 1 and obs.received - obs.requested <= 0.5
                )
                if (
                    desired
                    and self.content_session is None
                    and obs_healthy
                    and (self.automatic_generation is None or self.automatic_generation.ready)
                ):
                    self.content_key = desired
                    self.content_session = factory(self.provisional, self.latest_observation)
                    # Cider repeats one counter value for roughly a second.
                    # A worker joining halfway through a tick must measure the
                    # next advance from the original tick, not its own start.
                    guard = getattr(self.content_session, "guard", None)
                    prior = self._content_guard
                    if (
                        guard
                        and prior
                        and guard.identity == prior.identity
                        and guard.last_received == prior.last_received
                        and guard.previous_position == prior.previous_position
                    ):
                        guard.changed = prior.changed
                    if self.counter_recoveries and self.counter_recoveries[-1]["serial"] == self.content_serial:
                        self.content_session.report["counter_recovery"] = dict(self.counter_recoveries[-1])
                    self.content_session.start()
                await asyncio.sleep(0.01)
        finally:
            if self.content_session:
                retired = self.content_session
                retired.revoke("autopilot_shutdown")
                joined = await asyncio.to_thread(retired.stop)
                self.session_history.append(retired.evidence())
                if not joined:
                    self.last_error = "provisional_worker_cleanup_failed"

    async def generation_worker(self):
        service = self.automatic_generation
        try:
            while not self.closed:
                service.set_playback_needed(bool(self.desired_content_key()))
                if service.thread.ident is None:
                    if not service.enabled and not service.playback_needed:
                        await asyncio.sleep(0.02)
                        continue
                    service.start()
                if not service.thread.is_alive():
                    self.last_error = "automatic_generation_stopped:" + str(service.failure)
                    return
                while not service.publications.empty():
                    path = service.publications.get_nowait()
                    try:
                        await asyncio.to_thread(self.provisional_cache.admit_path, path)
                        service.events.append(
                            dict(kind="published_bundle_discovered", path=str(path), perf_s=time.perf_counter())
                        )
                        if self._adopt_published_provisional():
                            service.events.append(
                                dict(kind="published_show_hot_swapped", path=str(path), perf_s=time.perf_counter())
                            )
                    except Exception as exc:
                        service.events.append(dict(kind="publication_rejected", reason=str(exc), path=str(path)))
                await asyncio.sleep(0.02)
        finally:
            joined = await asyncio.to_thread(service.stop)
            if not joined:
                self.last_error = "generation_worker_cleanup_failed"

    async def experimental_monitor(self):
        # Reuse the rate-aware bounded monitor; it is the ONLY metadata owner.
        from roomsync.audio.acquisition import MetadataMonitor

        monitor = MetadataMonitor(client=self.client)
        monitor.start()
        try:
            while not self.closed:
                if monitor.overflow or not monitor.thread.is_alive():
                    self.observe(None)
                    raise RuntimeError("provisional_metadata_worker_failed")
                while not monitor.items.empty():
                    obs = monitor.items.get_nowait()
                    self.last_error = obs.error
                    self.observe(obs.track, obs.received, observation=obs)
                await asyncio.sleep(0.01)
        finally:
            self.metadata_joined = await asyncio.to_thread(monitor.stop)

    async def monitor(self):
        while not self.closed:
            try:
                track = await asyncio.to_thread(self.client.get_playback)
                self.last_error = None
            except Exception as exc:
                track = None
                self.last_error = type(exc).__name__
            self.observe(track)
            await asyncio.sleep(0.25)

    async def artwork_worker(self):
        # At most one download/extraction. No per-track queue; stale results drop.
        while not self.closed:
            track = self.track
            signature = (self.signature, getattr(track, "artwork_url", None))
            revision = self._artwork_revision
            if track and signature != self.art_signature:
                self.art_signature = signature
                palette = await asyncio.to_thread(self.palette_loader.load, track)
                if revision == self._artwork_revision and signature == (
                    self.signature,
                    getattr(self.track, "artwork_url", None),
                ):
                    self.palette = palette
                    registry = getattr(self.automatic_generation, "artwork_snapshots", None)
                    identity = TrackIdentity.from_track(track)
                    if registry is not None and identity is not None:
                        registry.accept(asdict(identity), getattr(track, "artwork_url", None), palette)
            await asyncio.sleep(0.1)

    async def _resolve_motion_artwork(self, track, key, revision, abort_event):
        try:
            # Brief coalesce window drops intermediate lookups during rapid next/previous skipping.
            await asyncio.sleep(0.12)
            if (
                self.closed
                or abort_event.is_set()
                or revision != self._motion_artwork_revision
                or self._motion_artwork_key != key
            ):
                return
            url = await asyncio.to_thread(self.motion_artwork_resolver.resolve, track, abort_event)
            if (
                not self.closed
                and not abort_event.is_set()
                and revision == self._motion_artwork_revision
                and self._motion_artwork_key == key
            ):
                self.animated_artwork_url = url
        except asyncio.CancelledError:
            abort_event.set()
            raise
        except Exception:
            # Visual-only motion covers must never disrupt Autopilot monitoring or lighting.
            return
        finally:
            if self._motion_artwork_abort is abort_event:
                self._motion_artwork_abort = None

    async def motion_artwork_worker(self):
        last_revision = 0
        in_flight = set()
        try:
            while not self.closed:
                revision = self._motion_artwork_revision
                if revision != last_revision:
                    last_revision = revision
                    if self._motion_artwork_abort is not None:
                        self._motion_artwork_abort.set()
                    for task in list(in_flight):
                        if not task.done():
                            task.cancel()
                    track = self.track
                    key = self._motion_artwork_key
                    if track is not None and key is not None:
                        found, _ = self.motion_artwork_resolver.peek_cached(track)
                        if not found:
                            abort_event = threading.Event()
                            self._motion_artwork_abort = abort_event
                            task = asyncio.create_task(self._resolve_motion_artwork(track, key, revision, abort_event))
                            in_flight.add(task)
                            task.add_done_callback(in_flight.discard)
                await asyncio.sleep(0.05)
        finally:
            if self._motion_artwork_abort is not None:
                self._motion_artwork_abort.set()
            for task in list(in_flight):
                if not task.done():
                    task.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)

    async def render_step(self, now=None):
        """The only lighting producer. Old awaits finish before intents enter."""
        # Commands enter only between render steps: an old device await must
        # finish before its lease can be renewed for a different producer.
        self.apply_mode_commands()
        self.lease.epoch = self.epoch
        await self.apply_connection_commands()
        await self.power_gate.before_render()
        stage = self.selected_mode == "concert" and (self.chill or self._chill_changed)
        self.chill_policy.begin(self, stage)
        try:
            await self._render_output(now)
        finally:
            self.chill_policy.end(self)
        if stage and self.observed:
            await self.chill_policy.flush(
                self,
                time.perf_counter() if now is None else now,
                force=self._chill_changed or self.power_gate.restoring or self.power_gate.master_restoring,
            )
        self._chill_changed = False
        await self.power_gate.after_render()
        # Let due musical output run first: it already carries the new scale.
        # Only held/unchanged brightness needs an additional write afterward.
        if not self.closed and self.power_gate.enabled and self.lease.epoch == self.epoch:
            immediate = self._master_changed
            await self.refresh_master_output()
            if self.lease.epoch == self.epoch:
                await self.power_gate.sync_master_output(
                    immediate=immediate, now=time.perf_counter() if now is None else now
                )
            if self.lease.epoch == self.epoch:
                await self.refresh_color_output()

    def power_scene_guard(self):
        """Invalidate staged colors across lifecycle or musical phase boundaries."""
        player = self.player if self.player_signature == self.signature else None
        if player is None:
            return self.epoch, self.signature, self.selected_mode, self.mode
        t = player.clock.current_time()
        cue = player.timeline.get_active_cue_at(t)
        accent = player._active_accent
        accent_phase = (
            None
            if accent is None
            else (
                "hold"
                if t < accent.start_track_time_s + accent.hold_s
                else "decay"
                if t < accent.start_track_time_s + accent.hold_s + accent.decay_s
                else "complete"
            )
        )
        return (
            self.epoch,
            self.signature,
            self.mode,
            id(player.clock),
            id(cue),
            accent_phase,
            tuple((id(e), player._effect_phase(e, t)) for e in player._active_effects),
            bool(self.content_session and self.content_session.valid),
        )

    async def _paused_power_scene(self, player):
        # Reconstruct a paused seek without mutating the production cue cursor or
        # resuming audio. Temporary overlays are intentionally not replayed.
        colors, levels = player.timeline.reconstruct_scene_at(player.clock.current_time())
        await self.lease.set_brightness_dict(levels)
        if "h6076" in colors:
            await self.lease.set_device_color_mask("h6076", *colors["h6076"], 127)
        await self.lease.set_colors({k: v for k, v in colors.items() if k != "h6076"})

    async def _render_output(self, now=None):
        now = time.perf_counter() if now is None else now
        if not self.observed:
            return
        self._content_mode()
        kind = (
            "provisional"
            if self.mode in ("provisional-startup", "provisional-concert")
            else "verified"
            if self.mode == "cached-concert"
            else None
        )
        if kind == "provisional" and self.content_session and self.content_key != self.desired_content_key():
            # A skip/seek may arrive during an old native owner's teardown.
            # Keep ambience until that owner joins; never initialize a new
            # scheduler against its revoked output lease.
            kind = None
            self.mode = "album-art-ambient"
        if kind != "provisional":
            self.handover = None
        if self._player_kind == "provisional" and kind != "provisional":
            if self.player:
                if self._provisional_resume is None:
                    self._provisional_resume = dict(
                        position_s=max(self.player.clock.current_time(), self.player._last_evaluated_time),
                        content_owned=self.player.clock is not self.clock,
                    )
                self.player.stop()
                self.player = None
            self.handover = None
        if self.provisional_cache is not None and (not self.transitions or self.transitions[-1]["mode"] != self.mode):
            self.epoch += 1
            self._ambient_epoch = -1
            self._last_ambient = -math.inf
            self.transitions.append(dict(mode=self.mode, perf_s=now))
        self.lease.epoch = self.epoch
        self.lease.content_session = self.content_session if kind == "provisional" else None
        if (
            self.mode == "paused"
            and self._provisional_resume is not None
            and self.selected_mode == "concert"
            and not (self.power_gate.restoring or self.power_gate.master_restoring)
        ):
            # Hold the last physical scene; provisional teardown must not fall
            # through to the ambient producer while the music is paused.
            return
        if self.player and self.player_signature != self.signature:
            self.player.stop()
            self.player = None
        if (
            self.player
            and kind == "provisional"
            and self._player_kind == "provisional"
            and self.player_content_key != self.desired_content_key()
        ):
            self.player.stop()
            self.player = None
            self.handover = None
        if kind == "provisional":
            locked = bool(
                self.content_session and self.content_key == self.desired_content_key() and self.content_session.active
            )
            resume = self._provisional_resume
            conservative_start = self.provisional_startup == "ambient" or bool(resume and resume["content_owned"])
            clock = self.content_session.clock if locked and conservative_start else self.clock
            if self.player is None:
                if resume and clock.current_time() < resume["position_s"]:
                    return  # Never reconstruct behind a previously consumed cue.
                from roomsync.engine.choreography import ChoreographyTimeline

                timeline = ChoreographyTimeline.from_dict(self.provisional["timeline"])
                if conservative_start or self._hot_swap_fade:
                    if self.handover is None:
                        self.handover = (now, dict(self.scene_colors), dict(self.scene_brightness))
                    start, colors, levels = self.handover
                    alpha = min(1.0, max(0.0, (now - start) / 0.6))
                    target_colors, target_levels = timeline.reconstruct_scene_at(clock.current_time())
                    from roomsync.engine.ambient import blend

                    await self.lease.set_brightness_dict(
                        {
                            k: round(levels.get(k, 20) + (v - levels.get(k, 20)) * alpha)
                            for k, v in target_levels.items()
                        }
                    )
                    await self.lease.set_colors(
                        {k: blend(colors.get(k, FALLBACK.dominant), v, alpha) for k, v in target_colors.items()}
                    )
                    if alpha < 1 or (
                        conservative_start and (not self.content_session or not self.content_session.active)
                    ):
                        return
                    self._hot_swap_fade = False
                    self.handover = None
                self.clock.expected_identity = self.identity

                def on_cue(cue):
                    self.cue_callbacks.append(
                        dict(
                            cue_song_s=cue.time_s,
                            perf_s=time.perf_counter(),
                            corrected_song_s=self.player.clock.current_time(),
                            label=cue.label,
                            clock="content" if self.player.clock is not self.clock else "Cider",
                        )
                    )

                self.player = ChoreographyPlayer(timeline, self.lease, clock, transition_hz=20, on_cue=on_cue)
                self.player_signature = self.signature
                self.show_starts += 1
                self._player_kind = "provisional"
                self.player_content_key = self.desired_content_key()
                self.provisional_playback_start = dict(
                    perf_s=time.perf_counter(), position_s=clock.current_time(), startup=self.provisional_startup
                )
                # First contact may be mid-song, or the old player may already
                # have consumed the clock's one-shot seek. Restore the current
                # base with the existing reconstruction, never evaluate a backlog.
                await self.player._handle_seek(clock.current_time())
                if self._provisional_resume is resume:
                    self._provisional_resume = None
            if self.content_session:
                self.content_session.report.setdefault("playback_start", self.provisional_playback_start)
            if locked and self.player.clock is self.clock:
                from roomsync.audio.provisional_playback import handoff_safety

                safety = handoff_safety(
                    self.player, self.content_session.clock, self.scene_colors, self.scene_brightness
                )
                self.content_session.report["handoff_check"] = safety
                if safety["continuous"] or safety["safe"]:
                    if safety["continuous"]:
                        # Consume only the new clock's initial reconstruction.
                        # A seek would clear the effect already in progress.
                        self.content_session.clock.has_seeked()
                    self.content_session.report["handoff"] = dict(
                        safety,
                        perf_s=time.perf_counter(),
                        callback_count_before=len(self.cue_callbacks),
                        player_reused=True,
                    )
                    self.player.clock = self.content_session.clock
                elif now - self.content_session.report["lock"]["acquired_perf_s"] > 10:
                    # A persistent Cider lag can leave no identical scene for
                    # a direct swap. Fade into the current audio scene using
                    # the mid-song join path, without firing missed cues.
                    if 0.5 < safety["content_minus_cider_s"] <= 2:
                        self.content_session.report["fade_rejoin"] = dict(safety, perf_s=now)
                        self._provisional_resume = dict(
                            position_s=max(safety["cider_position_s"], self.player._last_evaluated_time),
                            content_owned=True,
                        )
                        self.player.stop()
                        self.player = None
                        self.handover = None
                        return
                    # Do not force a discontinuity through a dramatic effect or
                    # rewind a consumed cue. Quiet fallback requires a fresh lock.
                    print(f"Handoff check failed after 10s: {safety}", flush=True)
                    self.content_session.revoke("unsafe_timing_handoff")
                    return
            telemetry = await self.player.step()
            if self.content_session:
                self.content_session.report["playback_last"] = dict(
                    perf_s=time.perf_counter(),
                    corrected_song_s=self.player.clock.current_time(),
                    batch_dispatches=telemetry.total_batch_dispatches,
                    cues_skipped_seek=telemetry.cues_skipped_seek,
                    last_cue_idx=self.player._last_cue_idx,
                )
            self._ambient_epoch = -1
            return
        if self.mode == "cached-concert":
            if self.player is None:
                self.clock.expected_identity = self.identity
                # Physical three-fixture testing supports 8 Hz fades with headroom.
                self.player = ChoreographyPlayer(self.show, self.lease, self.clock, transition_hz=8)
                self.player_signature = self.signature
                self.show_starts += 1
                self._player_kind = "verified"
                # Mode re-entry and newly eligible shows can begin mid-song.
                # Reconstruct the current scene; never replay historical cues.
                if self.clock.current_time() > 0.05:
                    await self.player._handle_seek(self.clock.current_time())
            await self.player.step()
            self._ambient_epoch = -1
            return
        if self.mode == "paused" and self.player is not None:
            if self.power_gate.restoring or self.power_gate.master_restoring:
                if self.clock.current_track is not None and self.player.clock.is_track_matched():
                    await self._paused_power_scene(self.player)
                    return
                # No valid musical coordinate: stage current ambient fallback.
            else:
                # Existing clock freezes; resume follows its reconstruction behavior.
                await self.player.step()
                return
        chill_art = self.selected_mode == "album-art" and self.chill
        reactive = (
            not chill_art
            and self.selected_mode == "album-art"
            and self.show is not None
            and self.clock.current_track is not None
            and self.mode in ("album-art-ambient", "paused")
        )
        if now - self._last_ambient < (1 / 8 if reactive else 0.5):
            return
        self._last_ambient = now
        ambient_changed = self._ambient_epoch != self.epoch
        if ambient_changed:
            self.ambient.colors.update(self.scene_colors)
            self.ambient.brightness.update(self.scene_brightness)
            self.ambient.upper = self.ambient.colors["h6076"]
            self._ambient_epoch = self.epoch
        self.ambient.palette = self.palette
        # Keep the approved artwork motion at its existing 2 Hz cadence. Only
        # brightness is sampled at 8 Hz, on the existing verified playback clock.
        palette_due = not reactive or now - self._last_art_palette >= 0.5 or ambient_changed
        if palette_due:
            bright = chill_art or (self.show is None and self.mode == "album-art-ambient")
            if bright:
                frame = self.ambient.frame(now, quiet=self.mode != "album-art-ambient", bright=True)
            else:
                frame = self.ambient.frame(now, quiet=self.mode != "album-art-ambient")
            self._art_frame = frame
            self._last_art_palette = now
        colors, levels, upper = self._art_frame
        if reactive:
            levels = self.album_art_brightness.frame(
                self.show, self.clock.current_time(), now, levels, self.scene_brightness
            )
        else:
            self.album_art_brightness.last_time = None
            self.album_art_brightness.levels.clear()
        # Set a restrained level before any new color. Startup never powers fixtures
        # on at their remembered full brightness. Changed values only.
        changed = {k: v for k, v in levels.items() if self.scene_brightness.get(k) != v}
        if changed:
            await self.lease.set_brightness_dict(changed)
        if not palette_due:
            return
        normal = {k: v for k, v in colors.items() if k != "h6076" and self.scene_colors.get(k) != v}
        if normal:
            await self.lease.set_colors(normal)
        lamp = self.lease.get_device("h6076")
        if lamp and hasattr(lamp.device, "set_color_mask"):
            lower = colors["h6076"]
            missing = "h6076" not in self.scene_colors
            # Two quiet zones, not seven sequential animation writes. Skip unchanged zones.
            if missing or any(lamp.segments.get(s) != lower for s in range(3)):
                await self.lease.set_device_color_mask("h6076", *lower, 0x07)
            if missing or any(lamp.segments.get(s) != upper for s in range(3, 7)):
                await self.lease.set_device_color_mask("h6076", *upper, 0x78)
        elif self.scene_colors.get("h6076") != colors["h6076"]:
            await self.lease.set_colors({"h6076": colors["h6076"]})

    def status(self):
        return dict(
            song=(f"{self.track.artist} - {self.track.title}" if self.track else None),
            lighting_mode=self.mode,
            cache="hit" if self.show else "miss",
            show_starts=self.show_starts,
            capture_backend=(
                "process-qpc-chain-v1-experimental (bounded content matching)"
                if self.content_session and self.content_session.valid
                else "wasapi-process-tree-v1 (experimental, inactive)"
            ),
            capture_verification="not approved",
            capture_completeness=(
                "bounded RAM matching; no complete-song acquisition"
                if self.content_session and self.content_session.valid
                else "not acquiring"
            ),
            capture_blocker=(
                "Source boundaries and acoustic/optical alignment remain uncertified."
                if self.provisional_cache is not None
                else CAPTURE_BLOCKER
            ),
            generation=self.automatic_generation.status() if self.automatic_generation else "disabled-by-capture-gate",
            artwork_palette=asdict(self.palette),
            hardware=self.hardware,
            hardware_failures=self.hardware_failures,
            command_successes=self.command_successes,
            synchronization=dict(
                clock=(
                    "frozen session QPC content origin"
                    if self.player and self.player.clock is not self.clock
                    else "existing CiderTimelineClock"
                ),
                drift_ms=round(self.clock.drift_ms, 2),
                physical_alignment="unverified",
            ),
            provisional_playback=dict(
                enabled=self.provisional_cache is not None,
                eligible=self.provisional is not None,
                active=bool(self.content_session and self.content_session.active),
                reason=self.content_session.reason if self.content_session else None,
                counter_recovery_attempts=self._counter_recovery_attempts,
                capture_recovery_attempts=self._capture_recovery_attempts,
                handoff_check=self.content_session.report.get("handoff_check") if self.content_session else None,
                lock=self.content_session.report.get("lock") if self.content_session else None,
            ),
            last_error=self.last_error,
        )

    async def connect_fixtures(self):
        await self.connections.connect_startup()

    async def run(self, duration=0, status_interval=5, stop_file=None, reporter=None, state_api=None):
        reporter = reporter or ConsoleReporter()
        # Start connecting fixtures concurrently, waiting briefly so fast mocks
        # finish synchronously while real BLE connections never block Cider
        # detection or UI readiness on startup.
        connect_task = asyncio.create_task(self.connect_fixtures())
        done, _ = await asyncio.wait({connect_task}, timeout=0.25)
        if connect_task in done:
            connect_task.result()
            connect_task = None
        tasks = [
            asyncio.create_task(self.experimental_monitor() if self.provisional_cache is not None else self.monitor()),
            asyncio.create_task(self.artwork_worker()),
            asyncio.create_task(self.motion_artwork_worker()),
        ]
        if self.provisional_cache is not None:
            tasks.append(asyncio.create_task(self.content_worker()))
        generation_task = asyncio.create_task(self.generation_worker()) if self.automatic_generation else None
        api_task = asyncio.create_task(state_api.observe(self)) if state_api else None
        deadline = time.perf_counter() + duration if duration else math.inf
        last_status = -math.inf
        try:
            while time.perf_counter() < deadline:
                if stop_file is not None and Path(stop_file).exists():
                    break
                if connect_task is not None and connect_task.done():
                    try:
                        connect_task.result()
                    except Exception as exc:
                        self.last_error = type(exc).__name__
                    connect_task = None
                for task in tasks:
                    if task.done():
                        task.result()  # A dead monitor must not leave an old show running.
                        raise RuntimeError("Autopilot background worker stopped.")
                await self.render_step()
                now = time.perf_counter()
                if now - last_status >= status_interval:
                    reporter.status(self.status())
                    last_status = now
                await asyncio.sleep(0.05)
        finally:
            self.closed = True
            if connect_task is not None and not connect_task.done():
                connect_task.cancel()
                await asyncio.gather(connect_task, return_exceptions=True)
            self.apply_mode_commands()
            await self.apply_connection_commands()
            if api_task:
                api_task.cancel()
                await asyncio.gather(api_task, return_exceptions=True)
                try:
                    await state_api.publish(self)
                except Exception as exc:
                    logger.debug("Final State API publish skipped during shutdown: %s", exc)
            if self.automatic_generation:
                self.automatic_generation.stopped.set()
            self.epoch += 1
            if self.player:
                self.player.stop()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if generation_task:
                generation_task.cancel()
                await asyncio.gather(generation_task, return_exceptions=True)
            # The render step and workers have ended. A final gentle hold cannot
            # race another producer or strand a concert blackout on shutdown.
            try:
                if self.power_gate.enabled:
                    # A failed/pending ON remains gated during shutdown as well.
                    # Never wake fixtures that are darkened under 0% master brightness.
                    async def hold(device):
                        if self.master_brightness == 0:
                            if device.output_key in self.disconnected_fixtures:
                                return
                            if getattr(device, "master_state", "on") == "awaiting_scene":
                                await self.controller._update_device_brightness(device.device, 0)
                                if self.power_gate._supports_native_power(device):
                                    await device.device.turn_off()
                                device.master_state = "off"
                            elif self.power_gate.allows(device):
                                if device.sent_level != 0:
                                    await self.controller._update_device_brightness(device.device, 0)
                                if self.power_gate._supports_native_power(device):
                                    await device.device.turn_off()
                                    device.master_state = "off"
                            return
                        await self.controller._update_device_brightness(
                            device.device, self.output_level(device.output_key, 20)
                        )
                        await self.controller._update_device_color(
                            device.device, *self.output_color(device.output_key, FALLBACK.dominant)
                        )

                    await asyncio.gather(
                        *(
                            hold(d)
                            for d in self.lease.devices
                            if self.power_gate.allows(d)
                            or (self.master_brightness == 0 and getattr(d, "master_state", "on") == "awaiting_scene")
                        )
                    )
            finally:
                await self.controller.disconnect_all()


async def async_main(args):
    from roomsync.desktop.preferences import apply_preferences_to_autopilot, load_preferences

    startup = time.perf_counter()
    generation_control = getattr(args, "state_api_port", None) is not None
    preferences_file = getattr(args, "preferences_file", None)
    prefs = load_preferences(preferences_file) if preferences_file else {}
    initial_generation = bool(args.experimental_generation or prefs.get("autopilot", False))
    reporter = ConsoleReporter(json_status=getattr(args, "json_status", False))
    if args.experimental_provisional_playback or args.experimental_generation or generation_control:
        verified, experimental = args.cache_dir.resolve(), args.provisional_cache_dir.resolve()
        if verified == experimental or verified in experimental.parents or experimental in verified.parents:
            raise ValueError("verified_and_provisional_namespaces_must_be_separate")
    cache = ShowCache(args.cache_dir)
    cache.import_existing([ROOT / "timelines_auto", ROOT / "timelines"])
    if reporter.json_status:
        print(
            json.dumps(
                dict(
                    imported_existing_shows=cache.imported,
                    rejected_legacy_shows=cache.rejected,
                    automatic_acquisition=False,
                    experimental_generation=initial_generation,
                )
            ),
            flush=True,
        )
    else:
        print(
            "RoomSync Autopilot | Experimental generation " + ("ON (uncertified)" if initial_generation else "OFF"),
            flush=True,
        )
    controller = await create_concert_controller(
        dry_run=args.dry_run, scan_timeout=2.5, preview_lamps=os.environ.get("ROOMSYNC_PREVIEW_LAMPS") == "1"
    )
    provisional = None
    if args.experimental_provisional_playback or args.experimental_generation or generation_control:
        from roomsync.audio.provisional_playback import ProvisionalCache

        exceptions = (
            json.loads(args.provisional_duration_exceptions.read_text(encoding="utf-8"))
            if args.provisional_duration_exceptions
            else []
        )
        discovery_started = time.perf_counter()
        provisional = await asyncio.to_thread(ProvisionalCache, args.provisional_cache_dir, exceptions)
        discovery_s = time.perf_counter() - discovery_started
        if reporter.json_status:
            print(
                json.dumps(
                    dict(
                        experimental_provisional=True,
                        eligible_identities=len(provisional.entries),
                        rejected=provisional.rejected,
                        duration_exceptions=exceptions,
                        uncertified=True,
                    )
                ),
                flush=True,
            )
        else:
            print(
                f"Provisional cache: {len(provisional.entries)} recordings ready; {len(provisional.rejected)} rejected.",
                flush=True,
            )
    generation = None
    if args.experimental_generation or generation_control:
        from roomsync.audio.auto_generation import AutomaticGeneration

        directory = args.generation_evidence_dir or (
            args.evidence_output.parent / (args.evidence_output.stem + ".acquisitions")
            if args.evidence_output
            else None
        )
        generation = AutomaticGeneration(provisional, evidence_dir=directory, verified_cache=cache, reporter=reporter)
        generation.set_enabled(initial_generation)
    runner = Autopilot(
        controller,
        cache,
        provisional_cache=provisional,
        provisional_startup=args.provisional_startup,
        automatic_generation=generation,
        preferences_file=preferences_file,
    )
    if prefs:
        apply_preferences_to_autopilot(runner, prefs)
    # Desktop startup discovers saved shows independently of new acquisition.
    # Existing choreography can join mid-song while generation stays disabled.
    runner.provisional_playback_enabled = bool(
        args.experimental_provisional_playback or args.experimental_generation or generation_control
    )
    startup_s = time.perf_counter() - startup
    state_api = None
    if getattr(args, "state_api_port", None) is not None:
        try:
            from roomsync.desktop.state_api import StateAPI

            state_api = StateAPI(args.state_api_port)
            await state_api.publish(runner)
            state_api.thread.start()
        except Exception:
            if state_api:
                state_api.server.server_close()
            # Do not start live output without the control interface requested by the caller.
            raise
    try:
        await runner.run(duration=args.duration, stop_file=args.stop_file, reporter=reporter, state_api=state_api)
    finally:
        if state_api:
            await asyncio.to_thread(state_api.close)
        if args.evidence_output:
            from roomsync.audio.loopback import memory

            evidence = dict(
                status=runner.status(),
                sessions=list(runner.session_history),
                automatic_generation=generation.evidence() if generation else None,
                transitions=list(runner.transitions),
                cue_callbacks=list(runner.cue_callbacks),
                metadata_joined=getattr(runner, "metadata_joined", None),
                physical_hardware_test=not args.dry_run,
                resources=dict(
                    wall_s=time.perf_counter() - args.started,
                    cpu_s=time.process_time() - args.cpu_started,
                    startup_before_fixture_connect_s=startup_s,
                    provisional_discovery_s=discovery_s if provisional is not None else None,
                    process_memory=memory(),
                ),
            )
            with args.evidence_output.open("x", encoding="utf-8") as stream:
                json.dump(evidence, stream, indent=2, allow_nan=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Live Cider metadata; mock fixtures only.")
    parser.add_argument(
        "--duration", type=float, default=0, help="Bounded diagnostic run in seconds; 0 runs until Ctrl+C."
    )
    parser.add_argument("--cache-dir", type=Path, default=Path.home() / ".roomsync" / "autopilot_shows")
    parser.add_argument(
        "--experimental-provisional-playback",
        action="store_true",
        help="Opt in to uncertified existing shows with live content lock; generation stays disabled.",
    )
    parser.add_argument(
        "--experimental-generation",
        action="store_true",
        help="Opt in to RAM-only unknown-song acquisition, bounded Maestro generation and provisional playback.",
    )
    parser.add_argument(
        "--generation-evidence-dir",
        type=Path,
        help="Derived-only native packet/metadata receipts for automatic generation.",
    )
    parser.add_argument("--state-api-port", type=int, help="Opt in to loopback GET /api/v1/state on this port.")
    parser.add_argument(
        "--json-status",
        action="store_true",
        help="Print machine-readable JSON status instead of the readable terminal view.",
    )
    from roomsync.audio.approx_generation import CACHE as default_provisional_cache

    parser.add_argument("--provisional-cache-dir", type=Path, default=default_provisional_cache)
    parser.add_argument(
        "--provisional-duration-exceptions",
        type=Path,
        help="JSON list naming full saved recording identity and one exact observed duration.",
    )
    parser.add_argument(
        "--provisional-startup",
        choices=["immediate", "ambient"],
        default="immediate",
        help="Experimental Cider-first startup, or conservative ambience until content lock.",
    )
    parser.add_argument("--evidence-output", type=Path, help="Fresh derived-only diagnostic JSON; never PCM.")
    parser.add_argument(
        "--stop-file",
        type=Path,
        help="Optional fresh diagnostic stop-request path; creation requests joined shutdown without controlling Cider.",
    )
    parser.add_argument(
        "--preferences-file", type=Path, help="Optional JSON file to load and persist Autopilot UI preferences."
    )
    args = parser.parse_args()
    if args.state_api_port is not None and not 0 <= args.state_api_port <= 65535:
        parser.error("State API port must be between 0 and 65535.")
    args.started, args.cpu_started = time.perf_counter(), time.process_time()
    if not math.isfinite(args.duration) or args.duration < 0:
        parser.error("Duration must be finite and nonnegative.")
    if args.provisional_duration_exceptions and not (
        args.experimental_provisional_playback or args.experimental_generation
    ):
        parser.error("Duration exceptions require experimental playback opt-in.")
    if args.evidence_output and args.evidence_output.exists():
        parser.error("Evidence output must be a fresh path.")
    if args.stop_file and args.stop_file.exists():
        parser.error("Stop-request path must be initially absent.")
    try:
        with hardware_session(live=not args.dry_run):
            asyncio.run(async_main(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
