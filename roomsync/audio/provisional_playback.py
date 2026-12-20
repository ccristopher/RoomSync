"""Read-only experimental discovery and bounded, lighting-free content sessions.

Generation is never invoked. The Autopilot render loop remains the output owner.
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import math
from pathlib import Path
import queue
import threading
import time

from roomsync.engine.cache import TrackIdentity, SUPPORTED_TIMELINES
from roomsync.engine.choreography import ChoreographyTimeline, CiderTimelineClock
from roomsync.audio.approx_alignment import RATE, HOP, SCHEMA, MAX_FINGERPRINT_WORDS
from roomsync.audio.approx_generation import load_bundle
from roomsync.audio.fast_sync import Candidate, pcm_frames, extract, clock_at, short_match, independent_validation_start
from roomsync.audio.content_sync import ContentClock, TimingGuard, qpc_domain_evidence
from roomsync.audio.capture_drain import EventPacketDrain
from roomsync.audio.continuity import ProcessQpcContinuity
from roomsync.audio.loopback import find_cider_root
from roomsync.audio.cider_compat import CompatiblePlaybackEvents


def validate_reference(path):
    bundle = load_bundle(path)
    provenance, signs = bundle["provenance"], bundle["fingerprint"]
    identity = TrackIdentity(**bundle["identity"])
    frames = provenance.get("selected_frames")
    if (
        bundle["timeline"].get("version") not in SUPPORTED_TIMELINES
        or bundle["timeline"]["metadata"].get("executed_director_path") not in ("v5", "v6")
        or not bundle["timeline"].get("cues")
        or bundle["timeline"]["metadata"].get("timing_quality") != "estimated-unverified"
        or provenance.get("schema") != "approximate-boundary-v1"
        or provenance.get("experimental") is not True
        or provenance.get("independently_certified_complete_song") is not False
        or provenance.get("absolute_boundary_error_bound_s") is not None
        or bundle["timeline"]["metadata"]["input_integrity"].get("alignment") != provenance
        or type(provenance.get("crop_start_frame_in_window")) is not int
        or provenance["crop_start_frame_in_window"] < 0
        or not isinstance(provenance.get("method"), str)
        or not provenance["method"]
        or type(frames) is not int
        or frames != round(identity.duration_ms / 1000 * RATE)
        or not isinstance(provenance.get("first_selected_sample_qpc_s"), (float, int))
        or not math.isfinite(provenance["first_selected_sample_qpc_s"])
        or signs.get("schema") != SCHEMA
        or signs.get("hop_s") != 0.01
        or signs.get("window_s") != 4096 / RATE
        or signs.get("bits") != 31
        or not isinstance(signs.get("words"), list)
        or len(signs["words"]) != (frames - 4096) // HOP + 1
        or not 600 <= len(signs["words"]) <= MAX_FINGERPRINT_WORDS
        or any(type(w) is not int or not 0 <= w < 2**31 for w in signs["words"])
    ):
        raise ValueError("invalid_provisional_fingerprint_or_capture_provenance")
    ChoreographyTimeline.from_dict(bundle["timeline"])
    return bundle


class ProvisionalCache:
    """One bounded startup scan; duplicates fail closed, never select by title.

    Exceptions name the full saved identity and ONE exact observed duration.
    No global duration tolerance, source-bundle mutation or verified eligibility change.
    """

    def __init__(self, directory, exceptions=(), *, max_count=512, max_bytes=256 * 1024 * 1024):
        self.directory = Path(directory).resolve()
        self.max_count = max_count
        self.max_bytes = max_bytes
        ALLOWED_NAMESPACES = {"approximate-v1", "dynamic-palette-v1"}
        if self.directory.name not in ALLOWED_NAMESPACES:
            raise ValueError("separate_provisional_namespace_required")
        self.entries, self.rejected, self.duplicates = {}, [], set()
        self.paths = set()
        self.exceptions = {}
        for item in exceptions:
            if set(item) != {"reference_identity", "observed_duration_ms"}:
                raise ValueError("duration_exception_requires_full_reference_identity")
            ref = TrackIdentity(**item["reference_identity"])
            observed = item["observed_duration_ms"]
            if (
                TrackIdentity.from_track(ref) != ref
                or type(observed) is not int
                or observed <= 0
                or not 0 < abs(observed - ref.duration_ms) <= 100
            ):
                raise ValueError("explicit_duration_exception_bound")
            self.exceptions[ref] = TrackIdentity(**dict(asdict(ref), duration_ms=observed))
        paths = sorted(self.directory.glob("*.json"))
        self.namespace_count = len(paths)
        self.namespace_bytes = sum(p.stat().st_size for p in paths)
        if len(paths) > self.max_count or self.namespace_bytes > self.max_bytes:
            raise ValueError("provisional_namespace_size_bound")
        for path in paths:
            try:
                if path.resolve().parent != self.directory:
                    raise ValueError("provisional_namespace_escape")
                bundle = validate_reference(path)
                self.paths.add(path.resolve())
                ref = TrackIdentity(**bundle["identity"])
                for live in set((ref, self.exceptions.get(ref, ref))):
                    if live in self.entries or live in self.duplicates:
                        self.entries.pop(live, None)
                        self.duplicates.add(live)
                    else:
                        self.entries[live] = bundle
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError) as exc:
                self.rejected.append(dict(path=str(path), reason=str(exc)))

    def get(self, identity):
        return self.entries.get(identity)

    def admit_path(self, path):
        """Validate one newly published bundle, without rescanning the directory."""
        path = Path(path).resolve()
        if path.parent != self.directory:
            raise ValueError("provisional_namespace_escape")
        if path in self.paths:
            return False
        size = path.stat().st_size
        if self.namespace_count >= self.max_count or self.namespace_bytes + size > self.max_bytes:
            raise ValueError("provisional_namespace_count_bound")
        bundle = validate_reference(path)
        ref = TrackIdentity(**bundle["identity"])
        if ref in self.entries or ref in self.duplicates:
            raise ValueError("duplicate_provisional_identity")
        self.entries[ref] = bundle
        self.paths.add(path)
        self.namespace_count += 1
        self.namespace_bytes += size
        return True


class ProvisionalSession:
    """One capture owner, one matching worker, bounded PCM/jobs/telemetry.

    Feed is called only by Autopilot's metadata owner. No device calls occur on
    this thread. Revocation is visible to every leased command immediately.
    """

    def __init__(
        self,
        bundle,
        observation,
        *,
        capture_factory=EventPacketDrain,
        events_factory=CompatiblePlaybackEvents,
        root_selector=None,
        domain_check=qpc_domain_evidence,
    ):
        self.bundle = bundle
        self.track = observation.track
        self.guard = TimingGuard(asdict(TrackIdentity.from_track(self.track)))
        self.observations = queue.Queue(maxsize=16)
        self.stopped = threading.Event()
        self.finished = threading.Event()
        self.thread = threading.Thread(target=self._run, name="autopilot-content-session", daemon=True)
        self.capture_factory, self.events_factory = capture_factory, events_factory
        self.root_selector = root_selector or find_cider_root
        self.domain_check = domain_check
        self.clock = None
        self.reason = None
        self.selected = observation.received
        self.rows = []
        self.report = dict(
            reference_identity=bundle["identity"],
            observed_identity=asdict(TrackIdentity.from_track(self.track)),
            bundle_sha256=bundle["bundle_sha256"],
            timeline_sha256=bundle["timeline_sha256"],
            selected_perf_s=self.selected,
            selected_position_s=self.track.current_time_s,
            pcm_saved=False,
            verified=False,
        )
        self.feed(observation)

    @property
    def valid(self):
        return not self.stopped.is_set() and time.perf_counter() - self.guard.last_received <= 0.5

    @property
    def active(self):
        return bool(self.clock and not self.clock.revoked and self.valid)

    def feed(self, observation):
        if self.stopped.is_set():
            return None
        self.latest_observation = observation
        problem = self.guard.observe(observation)
        if problem:
            self.report["terminal_observation"] = dict(
                reason=problem,
                received_perf_s=observation.received,
                position_s=getattr(observation.track, "current_time_s", None),
                state=getattr(observation.track, "state", None),
                rate=observation.rate,
                previous_position_s=self.guard.previous_position,
            )
            self.revoke(problem)
            return problem
        try:
            self.observations.put_nowait(observation)
        except queue.Full:
            self.revoke("metadata_queue_overflow")
        return None

    def revoke(self, reason):
        self.reason = self.reason or reason
        if self.clock:
            self.clock.revoked = True
        self.stopped.set()

    def start(self):
        self.thread.start()

    def stop(self):
        self.revoke("session_retired")
        if self.thread.ident is not None:
            self.thread.join(45)
        return not self.thread.is_alive()

    def evidence(self):
        return dict(
            self.report, reason=self.reason, rows=list(self.rows), session_worker_joined=not self.thread.is_alive()
        )

    def _run(self):
        capture = events = validator = None
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="autopilot-fingerprint")
        ring, clock_rows = deque(), deque(maxlen=200)
        jobs = {}
        candidates = {span: Candidate(span) for span in (150, 600)}
        frames = retained = peak = max_jobs = 0
        first = winner = None
        held_start, held_pending = 20 * RATE, False
        last_packet = time.perf_counter()
        clock = CiderTimelineClock()
        began = time.perf_counter()
        pending_gapless = None

        def submit(kind, span, start):
            support = pcm_frames(span)
            qpc = first + start / RATE
            raw, age = clock_at(clock_rows, qpc + support / RATE / 2)
            if raw is None:
                raise RuntimeError("no_fresh_midpoint_clock")
            signal = extract(ring, retained, start, support)
            submitted = time.perf_counter()

            def calculate():
                row = short_match(self.bundle["fingerprint"], signal, raw - support / RATE / 2, span)
                row.update(
                    kind=kind,
                    span_words=span,
                    start_frame=start,
                    query_start_qpc_s=qpc,
                    query_end_qpc_s=qpc + support / RATE,
                    uncorrected_minus_content_s=(raw - row["reference_start_s"] - support / RATE / 2)
                    if row["accepted"]
                    else None,
                    submitted_perf_s=submitted,
                    completion_perf_s=time.perf_counter(),
                    midpoint_clock_extrapolation_s=age,
                )
                return row

            jobs[worker.submit(calculate)] = (kind, span)

        try:
            self.report["qpc_domain"] = self.domain_check()
            events = self.events_factory()
            events.start()
            if self.stopped.is_set():
                return
            capture = self.capture_factory(self.root_selector())
            capture.start()
            last_packet = time.perf_counter()  # Setup is not a missing PCM interval.
            while not self.stopped.is_set():
                now = time.perf_counter()
                if now - self.guard.last_received > 0.5:
                    raise RuntimeError("metadata_stale")
                if capture.failure:
                    raise RuntimeError(capture.failure)
                if events.failure:
                    raise RuntimeError("source_event_stream_failure:" + events.failure)
                if pending_gapless is not None and now - pending_gapless > 1.5:
                    raise RuntimeError("compatibility_gapless_transition_unresolved")
                while not events.items.empty():
                    received, message = events.items.get_nowait()
                    kind = message.get("type")
                    if not isinstance(kind, str):
                        raise RuntimeError("malformed_source_event")
                    from roomsync.audio.cider_compat import (
                        COMPLETION,
                        GAPLESS_START,
                        incoming_completion,
                        incoming_gapless_start,
                    )

                    if kind == GAPLESS_START:
                        if pending_gapless is not None or not incoming_gapless_start(
                            received, message, self.track.track_id, self.selected, self.latest_observation
                        ):
                            raise RuntimeError("compatibility_gapless_start_not_at_observed_boundary")
                        pending_gapless = received
                        self.report.setdefault("compatible_gapless_starts", []).append(
                            dict(received_perf_s=received, **message)
                        )
                    if kind == COMPLETION:
                        if not incoming_completion(
                            received, message, self.track.track_id, self.selected, self.latest_observation
                        ):
                            raise RuntimeError("compatibility_completion_not_at_observed_boundary")
                        if (
                            pending_gapless is not None
                            and message["data"].get("gapless_start", {}).get("received_perf_s") != pending_gapless
                        ):
                            raise RuntimeError("compatibility_gapless_transition_unresolved")
                        pending_gapless = None
                        self.report.setdefault("compatible_transition_completions", []).append(
                            dict(received_perf_s=received, **message)
                        )
                    if kind.startswith(("audioStatus.", "playbackStatus.transition")):
                        raise RuntimeError("source_or_transition_event:" + kind)
                while not self.observations.empty():
                    obs = self.observations.get_nowait()
                    clock.update_from_track(obs.track, now_perf=obs.received)
                    clock_rows.append(
                        dict(received_perf_s=obs.received, clock_position_s=clock.current_time(now_perf=obs.received))
                    )
                drain_start = time.perf_counter()
                while time.perf_counter() - drain_start < 0.02:
                    try:
                        packet = capture.items.get_nowait()
                    except queue.Empty:
                        break
                    if validator is None:
                        validator = ProcessQpcContinuity(packet.source)
                        first = packet.qpc_100ns / 1e7
                    validator.accept(packet)
                    last_packet = now
                    frames += len(packet.samples)
                    ring.append(packet)
                    while frames - retained - len(ring[0].samples) >= 12 * RATE:
                        retained += len(ring.popleft().samples)
                    peak = max(peak, frames - retained)
                if now - last_packet > 0.5:
                    raise RuntimeError("native_packets_stale")
                for future in list(jobs):
                    if not future.done():
                        continue
                    kind, span = jobs.pop(future)
                    row = future.result()
                    consumed = time.perf_counter()
                    row["consumed_perf_s"] = consumed
                    self.rows.append(row)
                    if len(self.rows) > 100:
                        raise RuntimeError("session_window_bound")
                    if kind == "training":
                        candidate = candidates[span]
                        candidate.consider(row, consumed)
                        if winner is None and candidate.lock.origin is not None:
                            winner = candidate
                            self.report["lock"] = dict(
                                span_words=span,
                                origin_qpc_s=winner.lock.origin,
                                acquired_perf_s=consumed,
                                time_from_selection_s=consumed - self.selected,
                                time_from_first_sample_s=consumed - first,
                                fallback_used=span == 600,
                            )
                            adapter = ContentClock(winner.lock.origin, self.track)
                            self.clock = adapter  # Publish only after the complete lock report.
                            if self.stopped.is_set():
                                adapter.revoked = True
                            held_start = independent_validation_start(held_start, winner.lock.training)
                    elif kind == "held_out":
                        held_pending = False
                        winner.lock.consider(row, now)
                        if not row["accepted"] or winner.lock.revoked:
                            raise RuntimeError(winner.lock.revoked or "held_out_rejected:" + str(row["reason"]))
                if winner is None:
                    if now - began > 115 or all(not c.eligible() and not c.pending for c in candidates.values()):
                        raise RuntimeError("bounded_lock_attempts_exhausted")
                    for span, candidate in candidates.items():
                        if candidate.eligible() and frames >= candidate.next_start + pcm_frames(span):
                            submit("training", span, candidate.next_start)
                            candidate.pending = True
                elif not held_pending and frames >= held_start + pcm_frames(600):
                    submit("held_out", 600, held_start)
                    held_start += 12 * RATE
                    held_pending = True
                max_jobs = max(max_jobs, len(jobs))
                if self.clock and self.clock.current_time() >= self.bundle["identity"]["duration_ms"] / 1000:
                    raise RuntimeError("reference_ended")
                self.stopped.wait(0.003)
        except Exception as exc:
            self.revoke(getattr(exc, "code", str(exc)))
        finally:
            self.revoke("session_ended")
            if capture:
                self.report["native_joined"] = capture.stop()
                self.report["native_drain"] = capture.evidence()
            if events:
                self.report["events_joined"] = events.stop()
            for future in jobs:
                future.cancel()
            worker.shutdown(wait=True, cancel_futures=True)
            self.report.update(
                matching_worker_joined=True,
                continuity=validator.evidence() if validator else None,
                peak_rolling_pcm_bytes=peak * 4,
                max_outstanding_match_jobs=max_jobs,
                wall_s=time.perf_counter() - began,
            )
            ring.clear()
            jobs.clear()
            with self.observations.mutex:
                self.observations.queue.clear()
            self.report["pcm_released"] = True
            self.finished.set()


_CONTINUOUS_BACKGROUND_EFFECTS = frozenset({"breathing", "pulse", "twinkle", "bloom", "cascade"})


def _is_dramatic_active_effect(effect) -> bool:
    cfg = getattr(effect, "config", None)
    eff_type = getattr(cfg, "type", None)
    if not isinstance(eff_type, str) or not eff_type:
        return True
    return eff_type.lower() not in _CONTINUOUS_BACKGROUND_EFFECTS


def handoff_safety(player, content_clock, output_colors, output_levels):
    """Read-only gate before the existing player's reconstruction, never retime cues.

    No active transient dramatic overlay (impact/strobe/riser/sweep/accent) may
    be interrupted. Require the SAME consumed cue index so reconstruction cannot
    skip a new onset or rewind a consumed one. Restrict the base-scene change to
    a small bounded color/brightness difference. An aligned clock can instead
    continue the running player without a seek. Continuous background textures
    (breathing/pulse/twinkle/bloom/cascade) and sculpted segment_groups transfer
    smoothly across small phase deltas without stalling handoff into timeout.
    """
    target = content_clock.current_time()
    old = player.clock.current_time()
    active = player.timeline.get_active_cue_at(target)
    # Match ChoreographyPlayer._last_cue_idx semantics (all cues, including overlays)
    index = -1
    for i, cue in enumerate(player.timeline.cues):
        if cue.time_s <= target:
            index = i
        else:
            break
    colors, levels = player.timeline.reconstruct_scene_at(target)
    known_output = set(colors) <= output_colors.keys() and set(levels) <= output_levels.keys()

    dramatic_active = bool(player._active_accent) or any(
        _is_dramatic_active_effect(eff) for eff in player._active_effects
    )
    has_continuous_fx = bool(player._active_effects) and not dramatic_active

    # Check per-device whether the active base cue that owns that fixture used
    # multi-segment `segment_groups` (whose per-mask color intentionally differs
    # from the cue's nominal single-RGB `target.color`).
    segmented_devices = set()
    remaining_devs = set(colors.keys())
    for cue in reversed(player.timeline.cues):
        if cue.time_s > target or cue.is_overlay:
            continue
        for dev in list(remaining_devs):
            if dev in cue.devices:
                if getattr(cue.devices[dev], "segment_groups", None):
                    segmented_devices.add(dev)
                remaining_devs.discard(dev)
        if not remaining_devs:
            break

    if (has_continuous_fx or segmented_devices) and known_output:
        old_colors, old_levels = player.timeline.reconstruct_scene_at(old)
        ref_colors = {
            k: (old_colors.get(k, v) if (has_continuous_fx or k in segmented_devices) else output_colors.get(k, v))
            for k, v in colors.items()
        }
        ref_levels = old_levels if has_continuous_fx else output_levels
    else:
        ref_colors, ref_levels = output_colors, output_levels

    color_step = max((abs(a - b) for k, v in colors.items() for a, b in zip(v, ref_colors.get(k, v))), default=0)
    level_step = max((abs(v - ref_levels.get(k, v)) for k, v in levels.items()), default=0)
    upcoming = next((cue.time_s for cue in player.timeline.cues if cue.time_s > max(old, target)), None)
    identical_scene = known_output and color_step == 0 and level_step == 0
    phase_delta = target - old
    # A clock-only change preserves live segments, accents and transitions.
    # Neither clock may cross a cue or move the scheduler backwards.
    last = player._last_evaluated_time
    continuous = (
        abs(phase_delta) <= 0.1
        and last >= 0
        and 0 <= target - last <= 1.5
        and index == player._last_cue_idx
        and player.timeline.get_active_cue_at(old) is active
        and (upcoming is None or upcoming - max(old, target) >= 0.1)
        and not getattr(player.clock, "_seek_detected", False)
    )
    reason = (
        "dramatic_overlay_active"
        if dramatic_active
        else "cue_cursor_would_change"
        if index != player._last_cue_idx
        else "cue_onset_imminent"
        if upcoming is not None and upcoming - max(old, target) < 0.1
        else "large_clock_discontinuity"
        if abs(phase_delta) > 2 or (abs(phase_delta) > 0.5 and not identical_scene)
        else "unknown_output_state"
        if not known_output
        else "large_scene_discontinuity"
        if color_step > 24 or level_step > 8
        else None
    )
    return dict(
        safe=reason is None,
        continuous=continuous,
        reason=reason,
        cider_position_s=old,
        content_position_s=target,
        content_minus_cider_s=target - old,
        consumed_cue_idx=player._last_cue_idx,
        reconstructed_cue_idx=index,
        large_phase_identical_scene=abs(phase_delta) > 0.5 and identical_scene,
        maximum_color_channel_step=color_step,
        maximum_brightness_step=level_step,
    )
