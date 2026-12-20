"""Opt-in Autopilot acquisition coordinator. One native owner, no light output.

Reuse strict provisional eligibility/crop and the bounded Maestro analysis worker.
One analyzer and one active acquisition overlap; no completed-song queue.
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
from pathlib import Path
import queue
import statistics
import threading
import time
import uuid

from roomsync.audio.approx_acquisition import ProvisionalAcquisition, estimated_crop
from roomsync.audio.acquisition import MAX_SONG_S
from roomsync.audio.approx_alignment import fingerprint
from roomsync.audio.approx_generation import supervised_analysis, store_bundle, save_simulator_pair
from roomsync.engine.cache import TrackIdentity
from roomsync.engine.artwork_identity import ArtworkSnapshots
from roomsync.audio.capture_drain import IsolatedPacketDrain
from roomsync.audio.content_sync import qpc_domain_evidence
from roomsync.audio.continuity import ProcessContinuityError, ProcessQpcContinuity
from roomsync.audio.loopback import find_cider_root
from roomsync.audio.cider_compat import (
    CompatiblePlaybackEvents,
    COMPLETION,
    GAPLESS_START,
    incoming_completion,
    incoming_gapless_start,
)
from roomsync.engine.console import ConsoleReporter

logger = logging.getLogger(__name__)


def scalar_evidence(value):
    """Preserve invalid numeric metadata explicitly without emitting invalid JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return dict(raw_nonfinite=str(value))
    if isinstance(value, dict):
        return {key: scalar_evidence(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scalar_evidence(item) for item in value]
    return value


class ReadyAcquisition(ProvisionalAcquisition):
    """Observed starts with already-acquired pre-roll, never inferred missing PCM."""

    start_rejection_reason = "requires_coherent_observed_zero_and_acquired_preroll"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.boundary_history = deque(maxlen=64)
        self.start_kind = None
        self._stale_paused_handoff = False
        self.pending_start = None
        self._deferred_start = False

    def handoff_wait_limit_s(self):
        return 5.0 if self._stale_paused_handoff else 1.5

    def ending_counter_allowance(self):
        allowance = super().ending_counter_allowance()
        # The API's last counter may still be the previous one-second tick
        # when this host starts its short gapless handoff. Keep the existing
        # 1.5 s maximum, only for an attested outgoing boundary candidate.
        if self.identity and any(
            row["type"] == GAPLESS_START and row.get("outgoing_candidate_for") == self.identity.track_id
            for row in self.source_events
        ):
            return max(allowance, 1.5)
        return allowance

    def wait_observation(self, observation):
        self.previous = observation
        self.last_received = observation.received
        self.boundary_history.append(observation)

    def observe(self, observation):
        # A waiting acquisition can outlive many songs without being replaced.
        # Match the coordinator's 30-second source-history horizon so an old
        # transition cannot poison a later distinct take of the same recording.
        if (
            self.identity is None
            and isinstance(observation.received, (int, float))
            and math.isfinite(observation.received)
        ):
            self.source_events = [
                row for row in self.source_events if observation.received - row["received_perf_s"] <= 30
            ]
        incoming = TrackIdentity.from_track(observation.track)
        position = getattr(observation.track, "current_time_s", None)
        if self.identity is None and self.pending_start:
            before, expected, first_received, zero = self.pending_start
            if incoming != expected or observation.error or observation.rate != 1:
                self.fail("incoming_identity_or_rate_changed")
                return
            if observation.received - first_received > 2:
                self.fail("incoming_zero_not_observed")
                return
            if observation.track.state in ("paused", "stopped") and position == 0:
                self.pending_start = None
                super().observe(observation)
                self.boundary_history.append(observation)
                return
            if observation.track.is_playing() and isinstance(position, (int, float)):
                if zero is None and 0 <= position <= 0.05:
                    zero = observation
                elif zero is not None and (
                    0 <= position <= 1.25
                    and position - zero.track.current_time_s <= observation.received - zero.received + 0.5
                ):
                    self.pending_start = None
                    self._deferred_start = True
                    self.previous = before
                    super().observe(zero)
                    if not self.failure:
                        super().observe(observation)
                    self.boundary_history.extend((zero, observation))
                    self.check_compatible_completions()
                    return
                elif position > 1.25:
                    zero = None
            self.pending_start = (before, expected, first_received, zero)
            self.last_received = observation.received
            self.events.append(
                dict(
                    kind="incoming_counter_wait",
                    received_perf_s=observation.received,
                    raw_position_s=position,
                    state=observation.track.state,
                )
            )
            return
        if (
            self.identity is None
            and incoming
            and self.previous
            and not observation.error
            and observation.rate == 1
            and observation.track.state in ("playing", "paused")
            and TrackIdentity.from_track(self.previous.track)
            and incoming.track_id != self.previous.track.track_id
            and self.previous.track.is_playing()
        ):
            self.pending_start = (
                self.previous,
                incoming,
                observation.received,
                observation if isinstance(position, (int, float)) and 0 <= position <= 0.05 else None,
            )
            self.last_received = observation.received
            self.events.append(
                dict(
                    kind="incoming_identity_waiting_for_zero",
                    received_perf_s=observation.received,
                    raw_position_s=position,
                    identity=asdict(incoming),
                )
            )
            return
        if (
            self.identity
            and not self.end_pair
            and not self.pending_handoff
            and incoming
            and incoming.track_id != self.identity.track_id
            and self.previous
            and self.previous.track
            and getattr(observation.track, "state", None) == "paused"
            and position == self.previous.track.current_time_s
            and position is not None
            and position >= self.identity.duration_ms / 1000 - self.ending_counter_allowance()
            and self.ending_counter_interval_count >= 3
        ):
            self._stale_paused_handoff = True
            self.events.append(
                dict(
                    kind="stale_paused_next_counter_wait",
                    limit_s=5.0,
                    raw_outgoing_counter_s=position,
                    received_perf_s=observation.received,
                    meaning="wait only; original end bracket and PCM remain unchanged",
                )
            )
        if self.pending_handoff and self._stale_paused_handoff:
            outgoing = self.previous.track.current_time_s
            if position != outgoing and not (isinstance(position, (int, float)) and 0 <= position <= 1.25):
                self.fail("changed_stale_handoff_counter")
                return
            # State and counter are not an atomic source timestamp. Keep the
            # EXACT unchanged counter unassigned through a state-only update;
            # two real zero observations are still required before finalizing.
        super().observe(observation)
        self.boundary_history.append(observation)
        self.check_compatible_completions()

    def source_event(self, received, message):
        if message.get("type") not in (COMPLETION, GAPLESS_START):
            return super().source_event(received, message)
        if len(self.source_events) >= 100:
            self.fail("source_event_bound")
            return
        self.source_events.append(dict(received_perf_s=received, type=message["type"], data=message["data"]))
        self.check_compatible_completions()

    def paired_gapless_completion(self, start):
        for row in self.source_events:
            paired = row["data"].get("gapless_start") if row["type"] == COMPLETION else None
            if (
                paired
                and paired["received_perf_s"] == start["received_perf_s"]
                and paired["raw_data"] == start["data"]["raw_data"]
            ):
                return row
        return None

    def check_compatible_completions(self):
        if not self.identity or not self.start_pair or self.failure:
            return
        start = self.start_pair[1].received
        starts = [
            row for row in self.source_events if row["type"] == GAPLESS_START and row["received_perf_s"] >= start - 0.5
        ]
        for row in starts:
            received = row["received_perf_s"]
            data = row["data"]
            raw = data["raw_data"]
            if incoming_gapless_start(
                received, dict(type=GAPLESS_START, data=data), self.identity.track_id, start, self.previous
            ):
                row["incoming_candidate_for"] = self.identity.track_id
            elif row.get("outgoing_candidate_for") != self.identity.track_id:
                obs = self.end_pair[0] if self.end_pair else self.previous
                if (
                    raw.get("from") == self.identity.track_id
                    and raw.get("to") != self.identity.track_id
                    and obs
                    and obs.track
                    and obs.track.track_id == self.identity.track_id
                    and obs.track.is_playing()
                    and obs.rate == 1
                    and not obs.error
                    and obs.track.current_time_s is not None
                    and obs.track.current_time_s >= self.identity.duration_ms / 1000 - 1.5
                    and abs(received - obs.received) <= 0.5
                ):
                    row["outgoing_candidate_for"] = self.identity.track_id
                elif row.get("incoming_candidate_for") != self.identity.track_id:
                    self.fail("compatibility_gapless_start_not_at_observed_boundary")
                    return
        for row in self.source_events:
            if row["type"] != COMPLETION or row["received_perf_s"] < start - 0.5:
                continue
            received = row["received_perf_s"]
            data = row["data"]
            target = data["raw_data"]["to"]
            if row.get("boundary_accepted"):
                continue
            if incoming_completion(
                received, dict(type=COMPLETION, data=data), self.identity.track_id, start, self.previous
            ):
                row["boundary_accepted"] = "observed-incoming-zero"
                continue
            raw_data = data.get("raw_data", {})
            if (
                raw_data.get("from") is None
                and target == self.identity.track_id
                and self.previous
                and getattr(self.previous.track, "track_id", None) == self.identity.track_id
                and self.previous.track.is_playing()
                and not self.previous.error
                and not any(
                    r.get("boundary_accepted") == "observed-incoming-zero" for r in self.source_events if r is not row
                )
            ):
                row["boundary_accepted"] = "observed-incoming-zero"
                continue
            # A completion at the outgoing ending is held pending the EXISTING
            # near-end + stable incoming-identity checks. Never create an end.
            handoff = self.end_pair[1] if self.end_pair else self.pending_handoff
            if (
                target != self.identity.track_id
                and handoff
                and handoff.track.track_id == target
                and abs(received - handoff.received) <= 1.5
            ):
                if self.end_pair:
                    row["boundary_accepted"] = "coherent-observed-outgoing-end"
                continue
            position = getattr(self.previous.track, "current_time_s", None) if self.previous else None
            if (
                target != self.identity.track_id
                and position is not None
                and position >= self.identity.duration_ms / 1000 - self.ending_counter_allowance()
                and abs(received - self.previous.received) <= 0.5
            ):
                continue
            self.fail("compatibility_completion_not_at_observed_boundary")
            return
        for row in starts:
            completion = self.paired_gapless_completion(row)
            if completion and completion.get("boundary_accepted"):
                row["boundary_accepted"] = completion["boundary_accepted"]

    def start_is_eligible(self, event):
        before, after = self.start_pair
        if (
            event["first_reported_position_s"] > 0.05
            or before.error
            or before.rate != 1
            or after.received - before.received > (2.25 if self._deferred_start else 0.5)
            or after.received - after.requested > 0.5
            or not self.window
            or self.window[0][1].qpc_100ns / 1e7 > before.requested - 0.25
        ):
            return False
        previous = before.track
        if (
            previous
            and not previous.is_playing()
            and previous.current_time_s is not None
            and previous.current_time_s <= 0.01
        ):
            self.start_kind = "observed-idle-zero-to-playing-zero-with-preroll"
            return True
        outgoing = TrackIdentity.from_track(previous)
        if outgoing is None or outgoing.track_id == self.identity.track_id or not previous.is_playing():
            return False
        rows = [
            r for r in self.boundary_history if TrackIdentity.from_track(r.track) == outgoing and r.track.is_playing()
        ]
        changed = []
        for row in rows:
            if not changed or row.track.current_time_s != changed[-1].track.current_time_s:
                changed.append(row)
        intervals = [b.received - a.received for a, b in zip(changed, changed[1:])]
        allowance = min(1.5, max(0.5, statistics.median(intervals[-8:]) + 0.1)) if len(intervals) >= 3 else None
        if allowance is not None and previous.current_time_s >= outgoing.duration_ms / 1000 - allowance:
            self.start_kind = "observed-coherent-near-end-to-playing-zero-with-preroll"
            return True
        # A skip invalidates the OUTGOING incomplete recording, not a distinct
        # incoming recording whose actual zero and entire future are acquired.
        # Crossfade/source/continuity checks still apply to both recordings.
        self.start_kind = "observed-different-recording-zero-with-preroll"
        return True

    def tick(self, now):
        if self.pending_start and now - self.pending_start[2] > 2:
            self.fail("incoming_zero_not_observed")
        super().tick(now)
        self.check_compatible_completions()
        for row in self.source_events:
            if (
                self.identity
                and row["type"] == GAPLESS_START
                and not row.get("boundary_accepted")
                and self.start_pair
                and row["received_perf_s"] >= self.start_pair[1].received - 0.5
                and now - row["received_perf_s"] > 1.5
                and not (self.pending_handoff and self.paired_gapless_completion(row))
            ):
                self.fail("compatibility_gapless_transition_unresolved")
            if (
                self.identity
                and row["type"] == COMPLETION
                and not row.get("boundary_accepted")
                and self.start_pair
                and row["received_perf_s"] >= self.start_pair[1].received - 0.5
                and not self.pending_handoff
                and now - row["received_perf_s"] > 1.5
            ):
                self.fail("compatibility_completion_boundary_unresolved")


class Subscription:
    """A bounded view of one existing capture epoch, never a native client."""

    def __init__(self, owner, kind):
        self.owner, self.kind = owner, kind
        self.epoch = owner.epoch
        self.items = queue.Queue(maxsize=400 if kind == "pcm" else 64)
        self.problem = None
        self.closed = False

    @property
    def failure(self):
        return self.problem or (
            "shared_capture_epoch_retired" if self.epoch != self.owner.epoch else self.owner.failure
        )

    def start(self):
        with self.owner.lock:
            if not self.owner.ready or self.failure:
                raise RuntimeError(self.failure or "shared_capture_not_ready")
            self.owner.subscriptions.add(self)

    def stop(self):
        with self.owner.lock:
            self.owner.subscriptions.discard(self)
        self.closed = True
        with self.items.mutex:
            self.items.queue.clear()
        return True

    def evidence(self):
        return dict(
            ownership="borrowed bounded subscription; native owner remains with generation coordinator",
            capture_epoch=self.epoch,
            subscription_detached=self.closed,
            failure=self.failure,
        )


class AutomaticGeneration:
    def __init__(
        self,
        cache,
        *,
        evidence_dir,
        capture_factory=IsolatedPacketDrain,
        events_factory=CompatiblePlaybackEvents,
        root_selector=None,
        analyzer=supervised_analysis,
        domain_check=qpc_domain_evidence,
        verified_cache=None,
        reporter=None,
        max_cache_count=None,
        max_cache_bytes=None,
    ):
        self.cache = cache
        raw_max_count = getattr(cache, "max_count", 512)
        self.max_cache_count = (
            (raw_max_count if type(raw_max_count) is int else 512) if max_cache_count is None else max_cache_count
        )
        raw_max_bytes = getattr(cache, "max_bytes", 256 * 1024 * 1024)
        default_bytes = min(raw_max_bytes, 192 * 1024 * 1024) if type(raw_max_bytes) is int else 192 * 1024 * 1024
        self.max_cache_bytes = default_bytes if max_cache_bytes is None else max_cache_bytes
        self.verified_cache = verified_cache
        self.reporter = reporter or ConsoleReporter()
        self.evidence_dir = Path(evidence_dir) if evidence_dir is not None else None
        self.capture_factory, self.events_factory = capture_factory, events_factory
        self.root_selector = root_selector or find_cider_root
        self.analyzer, self.domain_check = analyzer, domain_check
        self.metadata = queue.Queue(maxsize=32)
        self.publications = queue.Queue(maxsize=8)
        self.stopped = threading.Event()
        self._wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name="autopilot-acquisition", daemon=True)
        self.lock = threading.Lock()
        self.subscriptions = set()
        self.playback_needed = False
        self.epoch = 0
        self.ready = False
        self.failure = None
        self.state = "starting"
        self.records = deque(maxlen=32)
        self.epochs = deque(maxlen=32)
        self.events = deque(maxlen=64)
        self.source_history = deque(maxlen=64)
        self.published = set()
        self.peak_pcm_bytes = 0
        self.peak_retained_capture_pcm_bytes = 0
        self.max_generation_workers = 0
        self.worker_joined = False
        self.active_identity = None
        self.generation_busy = False
        self.generation_stage = None
        self.last_observation = None
        self._capture_started = None
        self._skipped_busy_identity = None
        self.last_outcome = None
        self.last_track_outcome = None
        self.session_id = uuid.uuid4().hex
        self.transition_compatibility = None
        self.artwork_snapshots = ArtworkSnapshots()
        self.enabled = True
        self.enabled_since = 0.0
        self.control_lock = threading.Lock()
        self.acquisition_cancel = threading.Event()
        self.transition_stabilization_s = 2.0

    def set_enabled(self, enabled):
        """Revoke the entire take, including queued analysis, across off/on."""
        with self.control_lock:
            if enabled == self.enabled:
                return
            self.acquisition_cancel.set()
            self.acquisition_cancel = threading.Event()
            self.enabled = enabled
            if enabled:
                self.enabled_since = time.perf_counter()
            if not enabled:
                self.acquisition_cancel.set()

        self._wake.set()

    def set_playback_needed(self, needed):
        # Cached playback needs a ready epoch before its first subscription.
        if needed != self.playback_needed:
            self.playback_needed = needed
            self._wake.set()

    def _capture_needed(self):
        with self.lock:
            return bool(self.enabled or self.playback_needed or self.subscriptions)

    def capture_subscription(self, *args):
        return Subscription(self, "pcm")

    def events_subscription(self):
        return Subscription(self, "events")

    def feed(self, observation, eligible):
        if not self.enabled and not self.playback_needed:
            return
        if self.thread.ident is not None and not self.ready:
            return
        try:
            self.metadata.put_nowait((observation, eligible, self.acquisition_cancel))
        except queue.Full:
            self.failure = "generation_metadata_queue_overflow"

    def notify_cider_available(self):
        """Wake capture setup immediately when Cider comes online."""
        self._wake.set()

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self._wake.set()
        self.acquisition_cancel.set()
        if self.thread.ident is not None:
            self.thread.join(50)
        return not self.thread.is_alive()

    def status(self):
        return dict(
            enabled=self.enabled,
            state=self.state,
            capture_ready=self.ready,
            capture_epoch=self.epoch,
            generation_busy=self.generation_busy,
            active_identity=self.active_identity,
            generation_stage=self.generation_stage,
            published=len(self.published),
            failure=self.failure,
            peak_acquisition_pcm_bytes=self.peak_pcm_bytes,
            last_outcome=self.last_outcome,
            last_track_outcome=self.last_track_outcome,
            transition_compatibility=self.transition_compatibility,
        )

    def evidence(self):
        return dict(
            self.status(),
            records=list(self.records),
            capture_epochs=list(self.epochs),
            lifecycle_events=list(self.events),
            coordinator_joined=not self.thread.is_alive(),
            analysis_executor_joined=self.worker_joined,
            max_generation_workers=self.max_generation_workers,
            pcm_saved=False,
            whole_song_job_queue_capacity=0,
            ram_preroll_s=3,
            postroll_s=2,
            acquisition_slots=1,
            outgoing_postroll_slots=1,
            analysis_slots=1,
            peak_retained_capture_pcm_bytes=self.peak_retained_capture_pcm_bytes,
            per_take_pcm_limit_bytes=96 * 1024 * 1024,
        )

    def _broadcast(self, kind, item):
        with self.lock:
            for subscriber in self.subscriptions:
                if subscriber.kind == kind and not subscriber.problem:
                    try:
                        subscriber.items.put_nowait(item)
                    except queue.Full:
                        subscriber.problem = "shared_subscription_queue_overflow"

    def _summary(self, e):
        return dict(
            identity=asdict(e.identity) if e.identity else None,
            failure=e.failure,
            terminal=e.terminal,
            start_bracket=e.bracket(e.start_pair),
            end_bracket=e.bracket(e.end_pair),
            continuity=e.validator.evidence() if e.validator else None,
            peak_pcm_bytes=e.peak_pcm_bytes,
            events=e.events[-30:],
            source_events=e.source_events[-30:],
            tail_observations=e.observations[-32:],
        )

    def _record(self, record):
        record = scalar_evidence(record)
        record["recorded_at_utc"] = datetime.now(timezone.utc).isoformat()
        record["capture_session_id"] = self.session_id
        self.records.append(record)
        outcome = dict(
            identity=record.get("identity"),
            reason=record.get("failure") or record.get("generation_failure"),
            published_path=record.get("published_path"),
        )
        continuity = record.get("capture_continuity") or record.get("continuity") or {}
        if continuity.get("qpc_failure_diagnostic"):
            outcome["timestamp_diagnostic"] = continuity["qpc_failure_diagnostic"]
        if self.evidence_dir is not None:
            # Persist diagnostic scalar evidence as work completes, never PCM.
            # Failure receipts survive a host/terminal interruption as well.
            try:
                self.evidence_dir.mkdir(parents=True, exist_ok=True)
                path = self.evidence_dir / ("outcome-" + uuid.uuid4().hex + ".json")
                temporary = path.with_suffix(".tmp")
                try:
                    with temporary.open("x", encoding="utf-8") as stream:
                        json.dump(record, stream, allow_nan=False)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
                outcome["evidence_path"] = str(path.resolve())
            except OSError as exc:
                self.events.append(dict(kind="outcome_evidence_write_failed", reason=str(exc)))
                outcome["evidence_write_error"] = str(exc)
        if outcome["identity"]:
            self.last_track_outcome = outcome
        self.last_outcome = outcome

    def _record_capture_failure(self, experiment, validator, capture, context=None):
        # The broker validates first, so a rejected packet never reaches the
        # per-song validator. Preserve that broker's diagnostic explicitly,
        # including failures while waiting for a song beginning.
        experiment.fail(self.failure)
        self._record(
            dict(
                self._summary(experiment),
                capture_continuity=validator.evidence() if validator else None,
                native_capture=capture.evidence() if capture else None,
                pcm_released=True,
                **(context or dict(generation_stage=self.generation_stage, failed_perf_s=time.perf_counter())),
            )
        )
        if experiment.identity:
            self.reporter.event("rejected", asdict(experiment.identity), reason=self.failure)

    def _cache_full(self):
        count = getattr(self.cache, "namespace_count", 0)
        size = getattr(self.cache, "namespace_bytes", 0)
        return (type(count) is int and count >= self.max_cache_count) or (
            type(size) is int and size > self.max_cache_bytes
        )

    def _generate(self, e, artwork_snapshot=None):
        record = self._summary(e)
        cancel = getattr(e, "autopilot_cancel", self.acquisition_cancel)
        signal = None
        preparation = []

        def stage(name):
            now = time.perf_counter()
            if preparation:
                preparation[-1]["ended_perf_s"] = now
            self.generation_stage = name
            if name:
                preparation.append(dict(stage=name, started_perf_s=now))

        try:
            if cancel.is_set():
                raise RuntimeError("autopilot_disabled")
            if self.stopped.is_set():
                raise RuntimeError("analysis_cancelled")
            if self.cache.get(e.identity) is not None or e.identity in self.published:
                raise RuntimeError("recording_already_published")
            if self.verified_cache and self.verified_cache.get(e.identity) is not None:
                raise RuntimeError("verified_show_available")
            if self._cache_full():
                raise RuntimeError("provisional_cache_capacity")
            stabilization_s = getattr(self, "transition_stabilization_s", 2.0)
            if self.thread.ident is not None and stabilization_s > 0:
                stage("transition-stabilization")
                defer_deadline = time.perf_counter() + stabilization_s
                while time.perf_counter() < defer_deadline:
                    if cancel.is_set() or self.stopped.is_set():
                        break
                    time.sleep(0.02)
            # Crop/descriptor work is on this worker, never the native/broker/light owner.
            stage("crop")
            signal, provenance = estimated_crop(e)
            time.sleep(0.002)
            if isinstance(e, ReadyAcquisition):
                provenance["method"] = (
                    "midpoint(previous real request, first playing-zero receipt); acquired pre-roll; no offset fitting"
                )
                provenance["autopilot_start_kind"] = e.start_kind
                handoffs = [
                    row for row in e.source_events if row["type"] == GAPLESS_START and row.get("boundary_accepted")
                ]
                if handoffs:
                    provenance["cider_gapless_handoffs"] = dict(
                        known_host_microfade_s=0.04,
                        independently_unmixed_pcm=False,
                        observed_handoffs=len(handoffs),
                        warning="Cider gapless playback includes a brief boundary blend; boundaries remain estimated.",
                    )
            if self.evidence_dir is not None:
                stage("native-evidence")
                packets = [
                    dict(
                        qpc_100ns=p.qpc_100ns,
                        frames=len(p.samples),
                        device_position_raw=p.device_position_raw,
                        flags=p.flags,
                        receipt_perf_s=p.receipt_perf_s,
                    )
                    for _, p in e.window
                ]
                native = dict(
                    source=asdict(e.validator.source),
                    packets=packets,
                    continuity=e.validator.evidence(),
                    observations=e.observations,
                    source_events=e.source_events,
                    events=e.events,
                    approximate_boundaries=provenance,
                    pcm_saved=False,
                )
                self.evidence_dir.mkdir(parents=True, exist_ok=True)
                native_path = self.evidence_dir / ("acquisition-" + uuid.uuid4().hex + ".json")
                with native_path.open("x", encoding="utf-8") as stream:
                    json.dump(native, stream, allow_nan=False)
                provenance["autopilot_native_capture"] = dict(
                    evidence_path=str(native_path.resolve()),
                    evidence_sha256=hashlib.sha256(native_path.read_bytes()).hexdigest(),
                    source=asdict(e.validator.source),
                    first_qpc_100ns=packets[0]["qpc_100ns"],
                    last_qpc_100ns=packets[-1]["qpc_100ns"],
                    packets=len(packets),
                    selected_by="strict observed-zero provisional acquisition; not source-frame certification",
                )
                record["native_evidence"] = str(native_path.resolve())
                record["provenance"] = provenance
                del packets, native
            e.window.clear()
            e.pcm_bytes = 0
            time.sleep(0.002)
            if self.stopped.is_set():
                raise RuntimeError("analysis_cancelled")
            stage("fingerprint")
            began = time.perf_counter()
            signs = fingerprint(signal)
            record["fingerprint_wall_s"] = time.perf_counter() - began
            time.sleep(0.002)
            visual = {"artwork_snapshot": artwork_snapshot} if artwork_snapshot is not None else {}
            if cancel.is_set():
                raise RuntimeError("autopilot_disabled")
            stage("analysis")
            analyzed = self.analyzer(signal, asdict(e.identity), provenance, cancel_event=cancel, **visual)
            record.update(generation=analyzed["metrics"], analysis_worker=analyzed["worker"])
            if self.stopped.is_set():
                raise RuntimeError("analysis_cancelled")
            if cancel.is_set():
                raise RuntimeError("autopilot_disabled")
            # Recheck the validated index. The sole generation worker also owns
            # the in-flight identity, so no duplicate automatic bundle is possible.
            if self.cache.get(e.identity) is not None or e.identity in self.published:
                raise RuntimeError("recording_already_published")
            if self.verified_cache and self.verified_cache.get(e.identity) is not None:
                raise RuntimeError("verified_show_available")
            stage("publication")
            path = store_bundle(asdict(e.identity), analyzed["timeline"], signs, provenance, self.cache.directory)
            from roomsync.audio.provisional_playback import validate_reference

            try:
                validate_reference(path)
            except Exception:
                path.unlink()  # Only this job's exclusively created new bundle.
                raise
            with self.control_lock:
                cancelled = cancel.is_set() or self.stopped.is_set()
                if not cancelled:
                    record["published_path"] = str(path.resolve())
                    record["published_perf_s"] = time.perf_counter()
                    self.published.add(e.identity)
                    self.publications.put_nowait(path)
            if cancelled:
                path.unlink()
                raise RuntimeError("autopilot_disabled")
            pair_data = analyzed.get("simulator_pair")
            if isinstance(pair_data, dict) and pair_data:
                try:
                    save_simulator_pair(pair_data, self.cache.directory.parent / "simulator-pairs")
                except Exception as exc:
                    logger.warning("Failed to save simulator pair: %s", exc)
            self.reporter.event("published", asdict(e.identity), path=str(path))
        except Exception as exc:
            record["generation_failure"] = str(exc)
        finally:
            stage(None)
            record["generation_stages"] = preparation
            e.window.clear()
            e.pcm_bytes = 0
            del signal
            record["pcm_released"] = True
        return record

    def _fresh(self, preroll=(), previous=None, cancel=None):
        experiment = ReadyAcquisition(max_song_s=MAX_SONG_S)
        experiment.autopilot_cancel = cancel if cancel is not None else self.acquisition_cancel
        for packet in preroll:
            if packet.receipt_perf_s >= self.enabled_since:
                experiment.ingest(packet)
        experiment.previous = previous if previous and previous.received >= self.enabled_since else None
        experiment.source_events = [
            {k: v for k, v in r.items() if k != "boundary_accepted"}
            for r in self.source_history
            if time.perf_counter() - r["received_perf_s"] <= 30
        ]
        return experiment

    def consider(self, experiment, observation, eligible, busy, prior):
        if getattr(experiment, "autopilot_cancel", self.acquisition_cancel) is not self.acquisition_cancel:
            experiment.window.clear()
            experiment.pcm_bytes = 0
            experiment = self._fresh()
        ident = TrackIdentity.from_track(observation.track)
        if experiment.identity is None and (not eligible or ident in self.published):
            experiment.wait_observation(observation)
            return experiment
        outgoing = experiment.identity
        outgoing_observation = experiment.previous
        experiment.observe(observation)
        if outgoing and experiment.failure and eligible and ident and ident.track_id != outgoing.track_id and prior:
            self._record(dict(self._summary(experiment), pcm_released=True))
            experiment.window.clear()
            experiment.pcm_bytes = 0
            before = (
                outgoing_observation
                if outgoing_observation
                and outgoing_observation.track
                and outgoing_observation.track.track_id == outgoing.track_id
                else prior
            )
            experiment = self._fresh(
                self._roll, before, getattr(experiment, "autopilot_cancel", self.acquisition_cancel)
            )
            experiment.observe(observation)
        return experiment

    def finish_take(self, experiment, future, worker):
        """No executor backlog: discard only if analysis is STILL busy at ending."""
        if future is not None and future.done():
            self._record(future.result())
            self.generation_busy = False
            future = None
        if not self.enabled or getattr(experiment, "autopilot_cancel", self.acquisition_cancel).is_set():
            if experiment.identity:
                experiment.fail("autopilot_disabled")
                self._record(dict(self._summary(experiment), pcm_released=True))
            experiment.window.clear()
            experiment.pcm_bytes = 0
            return future
        if experiment.identity:
            if experiment.failure:
                self._record(dict(self._summary(experiment), pcm_released=True))
                self.reporter.event("rejected", asdict(experiment.identity), reason=experiment.failure)
            elif future is not None:
                self._record(
                    dict(self._summary(experiment), generation_failure="analysis_busy_backpressure", pcm_released=True)
                )
                self.reporter.event("rejected", asdict(experiment.identity), reason="analysis_busy_backpressure")
            else:
                # Freeze outgoing identity now, before the executor can run and
                # before incoming-track artwork can replace current ambience.
                snapshot = self.artwork_snapshots.freeze(asdict(experiment.identity))
                future = worker.submit(self._generate, experiment, snapshot)
                self.generation_busy = True
                self.max_generation_workers = 1
                self.reporter.event("analysis", asdict(experiment.identity))
                return future
        experiment.window.clear()
        experiment.pcm_bytes = 0
        return future

    def begin_incoming(self, outgoing, observation, eligible, prior):
        incoming = self._fresh(
            self._roll, outgoing.previous, getattr(outgoing, "autopilot_cancel", self.acquisition_cancel)
        )
        return self.consider(incoming, observation, eligible, False, prior)

    def _run(self):
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="autopilot-generation")
        future = None
        finishing = None
        capture = events = None
        experiment = self._fresh()
        roll = deque()
        self._roll = roll
        validator = None
        retry_at = 0
        capture_opened = 0
        last_packet = None
        try:
            self.domain_check()
            while not self.stopped.is_set():
                if experiment.autopilot_cancel is not self.acquisition_cancel:
                    for take in (experiment, finishing):
                        if take and take.identity:
                            take.fail("autopilot_disabled")
                            self._record(dict(self._summary(take), pcm_released=True))
                    experiment.window.clear()
                    experiment.pcm_bytes = 0
                    if finishing:
                        finishing.window.clear()
                        finishing.pcm_bytes = 0
                        finishing = None
                    roll.clear()
                    experiment = self._fresh()
                if future and future.done():
                    self._record(future.result())
                    future = None
                    self.generation_busy = False
                with self.lock:
                    idle = not (self.enabled or self.playback_needed or self.subscriptions)
                    if idle and self.ready:
                        self.ready = False
                        self.epoch += 1
                if idle:
                    if capture is not None or events is not None:
                        joined = capture.stop() if capture else True
                        events_joined = events.stop() if events else True
                        if not joined or not events_joined:
                            raise RuntimeError("shared_owner_cleanup_failed")
                        capture = events = validator = packet = None
                        roll.clear()
                        self.source_history.clear()
                        self.last_observation = self.active_identity = None
                        self._capture_started = None
                        experiment = self._fresh()
                    self.state = "idle"
                    self._wake.wait(0.05)
                    self._wake.clear()
                    retry_at = 0
                    continue
                if capture is None:
                    while not self.metadata.empty():
                        try:
                            self.metadata.get_nowait()
                        except queue.Empty:
                            break
                    if time.perf_counter() < retry_at:
                        if self._wake.wait(0.05):
                            self._wake.clear()
                            retry_at = 0
                        continue
                    self._wake.clear()
                    self.failure = None
                    try:
                        # Check for Cider host first (~0.5ms native Win32) before opening
                        # Socket.IO event streams so a closed Cider never stalls 5s or alarms UI.
                        try:
                            root = self.root_selector()
                        except Exception as root_exc:
                            if "found 0" in str(root_exc):
                                self.state = "waiting-for-cider"
                                self.failure = None
                                retry_at = time.perf_counter() + 0.4
                                continue
                            raise
                        if not self._capture_needed():
                            continue
                        events = self.events_factory()
                        events.start()
                        if not self._capture_needed():
                            if not events.stop():
                                raise RuntimeError("shared_owner_cleanup_failed")
                            events = None
                            continue
                        capture = self.capture_factory(root)
                        capture.start()
                        self.epoch += 1
                        self.ready = True
                        self.state = "prearmed"
                        capture_opened = time.perf_counter()
                        last_packet = capture_opened
                        self._capture_started = capture_opened
                        validator = None
                        roll.clear()
                        experiment = self._fresh()
                        # Observations older than the new capture readiness can
                        # never attest that this epoch acquired their opening.
                        while not self.metadata.empty():
                            self.metadata.get_nowait()
                        self.reporter.event("ready", epoch=self.epoch)
                    except Exception as exc:
                        self.failure = "capture_setup:" + str(exc)
                try:
                    if self.failure:
                        raise RuntimeError(self.failure)
                    if events.failure:
                        raise RuntimeError("source_event_stream:" + events.failure)
                    if hasattr(events, "mixing"):
                        self.transition_compatibility = dict(
                            failure=events.mixing.failure,
                            known_host=bool(events.mixing.host),
                            ready=bool(events.mixing.proof(time.perf_counter())),
                        )
                    if capture.failure:
                        raise RuntimeError(capture.failure)
                    began = time.perf_counter()
                    while time.perf_counter() - began < 0.02:
                        try:
                            packet = capture.items.get_nowait()
                        except queue.Empty:
                            break
                        if validator is None:
                            validator = ProcessQpcContinuity(packet.source)
                        try:
                            validator.accept(packet)
                        except ProcessContinuityError:
                            with self.lock:
                                has_subscribers = bool(self.subscriptions)
                            if experiment.identity is None and finishing is None and not has_subscribers:
                                # Idle WASAPI wake/silence jitter while no song is recording
                                # and no content-lock reader is attached: re-anchor cleanly
                                # without tearing down the capture process or stalling 3s.
                                validator = ProcessQpcContinuity(packet.source)
                                validator.accept(packet)
                                roll.clear()
                                experiment.window.clear()
                                experiment.pcm_bytes = 0
                                experiment = self._fresh((), self.last_observation, experiment.autopilot_cancel)
                                self.events.append(dict(kind="idle_qpc_reanchor", perf_s=time.perf_counter()))
                            else:
                                raise
                        last_packet = time.perf_counter()
                        if self.enabled and packet.receipt_perf_s >= self.enabled_since:
                            roll.append(packet)
                            while roll and packet.qpc_100ns - roll[0].qpc_100ns > 30_000_000:
                                roll.popleft()
                            experiment.ingest(packet)
                        if finishing:
                            finishing.ingest(packet)
                        self._broadcast("pcm", packet)
                    while not events.items.empty():
                        event = events.items.get_nowait()
                        self._broadcast("events", event)
                        experiment.source_event(*event)
                        if finishing:
                            finishing.source_event(*event)
                        if experiment.source_events and experiment.source_events[-1]["received_perf_s"] == event[0]:
                            self.source_history.append(experiment.source_events[-1])
                        if event[1].get("type") in (
                            "audioStatus.captureChanged",
                            "audioStatus.normalizationChanged",
                            "audioStatus.atmosChanged",
                            "audioStatus.listeningModeChanged",
                        ):
                            raise RuntimeError("capture_or_processing_configuration_changed")
                    while not self.metadata.empty():
                        observation, eligible, token = self.metadata.get_nowait()
                        if token is not self.acquisition_cancel:
                            continue
                        if observation.received < self.enabled_since:
                            continue
                        eligible = (
                            eligible and self.enabled and not (experiment.identity is None and self._cache_full())
                        )
                        prior_observation = self.last_observation
                        self.last_observation = observation
                        ident = TrackIdentity.from_track(observation.track)
                        if observation.received < capture_opened:
                            continue
                        if finishing:
                            finishing.observe(observation)
                        prior = experiment.identity
                        if self.enabled:
                            experiment = self.consider(
                                experiment, observation, eligible, bool(future), prior_observation
                            )
                        if experiment.pending_handoff and ident and ident != experiment.identity:
                            # Keep the outgoing take's original ending and tail;
                            # start observing the incoming beginning immediately.
                            if finishing:
                                finishing.fail("postroll_capacity_backpressure")
                                future = self.finish_take(finishing, future, worker)
                            finishing = experiment
                            experiment = self.begin_incoming(finishing, observation, eligible, prior_observation)
                        if experiment.identity != prior and experiment.identity and not experiment.failure:
                            self.reporter.event("selected", asdict(experiment.identity), start=experiment.start_kind)
                    now = time.perf_counter()
                    if finishing:
                        finishing.tick(now)
                        if finishing.done:
                            future = self.finish_take(finishing, future, worker)
                            finishing = None
                    experiment.tick(now)
                    self.active_identity = asdict(experiment.identity) if experiment.identity else None
                    self.peak_pcm_bytes = max(self.peak_pcm_bytes, experiment.pcm_bytes)
                    self.peak_retained_capture_pcm_bytes = max(
                        self.peak_retained_capture_pcm_bytes,
                        experiment.pcm_bytes + (finishing.pcm_bytes if finishing else 0),
                    )
                    self.state = (
                        "capturing"
                        if experiment.identity
                        else "analyzing"
                        if future
                        else "cache-full"
                        if self._cache_full()
                        else "prearmed"
                    )
                    if experiment.done:
                        if not experiment.identity and experiment.failure:
                            self.events.append(dict(kind="waiting_reset", reason=experiment.failure, perf_s=now))
                        future = self.finish_take(experiment, future, worker)
                        experiment = self._fresh(roll, self.last_observation, experiment.autopilot_cancel)
                    playing = bool(
                        self.last_observation
                        and self.last_observation.track
                        and self.last_observation.track.is_playing()
                    )
                    if playing and now - last_packet > 1.5:
                        raise RuntimeError("native_packets_stale")
                except Exception as exc:
                    self.failure = getattr(exc, "code", str(exc))
                    self.ready = False
                    self.active_identity = None
                    self.state = "recovering"
                    self.events.append(
                        dict(kind="capture_epoch_failed", reason=self.failure, perf_s=time.perf_counter())
                    )
                    context = dict(generation_stage=self.generation_stage, failed_perf_s=time.perf_counter())
                    self.epoch += 1
                    joined = capture.stop() if capture else True
                    event_joined = events.stop() if events else True
                    # Close the failed native owner before evidence writes or
                    # reporting can block this recovery path.
                    self._record_capture_failure(experiment, validator, capture, context)
                    experiment.window.clear()
                    experiment.pcm_bytes = 0
                    roll.clear()
                    if finishing:
                        finishing.fail(self.failure)
                        future = self.finish_take(finishing, future, worker)
                        finishing = None
                    self.epochs.append(
                        dict(
                            native=capture.evidence() if capture else None,
                            native_joined=joined,
                            events_joined=event_joined,
                            failure=self.failure,
                            continuity=validator.evidence() if validator else None,
                        )
                    )
                    self.source_history.clear()
                    validator = None
                    experiment = self._fresh()
                    capture = events = None
                    if not joined or not event_joined:
                        raise RuntimeError("shared_owner_cleanup_failed")
                    retry_at = time.perf_counter() + 3
                self.stopped.wait(0.003)
        except Exception as exc:
            self.failure = str(exc)
        finally:
            self.ready = False
            self.epoch += 1
            if experiment.identity and not experiment.done:
                experiment.fail("autopilot_shutdown")
                self._record(dict(self._summary(experiment), pcm_released=True))
            experiment.window.clear()
            roll.clear()
            if finishing:
                finishing.fail("autopilot_shutdown")
                future = self.finish_take(finishing, future, worker)
                finishing = None
            native_joined = capture.stop() if capture else True
            event_joined = events.stop() if events else True
            self.epochs.append(
                dict(
                    native=capture.evidence() if capture else None,
                    native_joined=native_joined,
                    events_joined=event_joined,
                    failure=self.failure,
                )
            )
            # Cancellation closes the existing bounded Windows job, including
            # the launcher/interpreter. Never publish after shutdown.
            self.stopped.set()
            self.acquisition_cancel.set()
            worker.shutdown(wait=True, cancel_futures=True)
            if future:
                self._record(future.result())
            self.worker_joined = True
            self.state = "stopped"
            self.active_identity = None
