"""Opt-in acquisition. Estimated boundaries are NEVER a certificate."""

from __future__ import annotations

import json
import math
import queue
import threading
import time
import urllib.request
from array import array
from dataclasses import asdict

from roomsync.audio.acquisition import MAX_SONG_S, AcquisitionExperiment, MetadataMonitor
from roomsync.audio.cider import CiderClient
from roomsync.audio.loopback import process_snapshot, select_cider_tree
from roomsync.engine.cache import TrackIdentity


class PlaybackEvents:
    """Bounded receive-only Socket.IO polling; no application event is emitted.

    Only Engine.IO connection/heartbeat/close control packets are sent. The
    installed host advertises API:Playback in GET /api/v2/events/catalog.
    """

    def __init__(self, client=None):
        self.client = client or CiderClient()
        self.items = queue.Queue(maxsize=64)
        self.stopped = threading.Event()
        self.ready = threading.Event()
        self.failure = None
        self.path = None
        self.thread = threading.Thread(target=self._run, daemon=True, name="approximate-events")

    def _request(self, path, body=None):
        request = self.client._build_request(path)
        request.data = body
        request.method = "POST" if body is not None else "GET"
        if body is not None:
            request.add_header("Content-Type", "text/plain;charset=UTF-8")
        with urllib.request.urlopen(request, timeout=3) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("event_response_too_large")
        return data.decode("utf-8")

    def _run(self):
        try:
            base = "/socket.io/?EIO=4&transport=polling"
            raw = self._request(base)
            if not raw.startswith("0"):
                raise ValueError("event_handshake")
            sid = json.loads(raw[1:])["sid"]
            if not isinstance(sid, str) or not sid or not all(c.isalnum() or c in "-_" for c in sid):
                raise ValueError("event_session_id")
            self.path = base + "&sid=" + sid
            self._request(self.path, b"40")
            while not self.stopped.is_set():
                for packet in self._request(self.path).split("\x1e"):
                    if packet == "2":
                        self._request(self.path, b"3")
                    elif packet.startswith("40"):
                        self.ready.set()
                    elif packet.startswith("42"):
                        message = json.loads(packet[2:])
                        if message[0] == "API:Playback":
                            self.deliver(time.perf_counter(), message[1])
                    elif packet.startswith(("44", "1")):
                        raise ValueError("event_stream_disconnected")
        except Exception as exc:
            if not self.stopped.is_set():
                self.failure = type(exc).__name__
        finally:
            self.ready.set()

    def deliver(self, received, message):
        self.items.put_nowait((received, message))

    def start(self):
        self.thread.start()
        if not self.ready.wait(5) or self.failure:
            raise RuntimeError("supported_event_stream_unavailable")

    def stop(self):
        self.stopped.set()
        if self.path:
            try:
                self._request(self.path, b"41\x1e1")
            except Exception:
                pass
        if self.thread.ident is not None:
            self.thread.join(4)
        return not self.thread.is_alive()


class ProvisionalAcquisition(AcquisitionExperiment):
    """Stricter candidate eligibility; original QPC adapter remains unchanged."""

    start_rejection_reason = "requires_observed_paused_zero_to_playing_zero"

    def __init__(self, expected_identity=None, **kwargs):
        super().__init__(**kwargs)
        self.source_events = []
        self.expected_identity = expected_identity
        self.pending_handoff = None
        self.handoff_coherent_count = 0
        self.counter_anchor = None
        self.ending_counter_interval_count = 0

    def disqualifying_seek(self, state, previous_position, position, received):
        # Lighting-clock re-anchoring is not independent evidence of a user
        # seek. Preserve its raw flag, but inspect counter discontinuities using
        # time since the last CHANGED counter (duplicates are not fresh ticks).
        backwards = isinstance(previous_position, (int, float)) and position < previous_position - 0.1
        forward = bool(
            self.counter_anchor
            and position - self.counter_anchor.track.current_time_s > received - self.counter_anchor.received + 0.5
        )
        if self.observations:
            self.observations[-1]["acquisition_counter_seek"] = backwards or forward
            self.observations[-1]["clock_reanchor_is_not_source_seek_proof"] = bool(state.is_seek)
        return backwards or forward

    def start_is_eligible(self, event):
        return event["observed_start"] == "armed-zero" and event["first_reported_position_s"] <= 0.05

    def handoff_wait_limit_s(self):
        return 1.5

    def ending_counter_allowance(self):
        """Observed tick + polling eligibility, NOT a source-boundary bound."""
        import statistics

        if self.identity is None:
            return 0.5
        rows = [
            r
            for r in self.observations
            if r["identity"] == asdict(self.identity) and r["state"] == "playing" and r["position_s"] is not None
        ]
        changes = []
        for row in rows:
            if not changes or row["position_s"] != changes[-1]["position_s"]:
                changes.append(row)
        intervals = [b["received_perf_s"] - a["received_perf_s"] for a, b in zip(changes, changes[1:])]
        self.ending_counter_interval_count = len(intervals)
        polls = [
            b["received_perf_s"] - a["received_perf_s"]
            for a, b in zip(rows[-10:], rows[-10:][1:])
            if b["received_perf_s"] > a["received_perf_s"]
        ]
        if len(intervals) < 3:
            return 0.5
        tick = statistics.median(intervals[-8:])
        poll = statistics.median(polls) if polls else 0.1
        return min(1.5, max(0.5, tick + min(0.25, poll)))

    def observe(self, observation):
        if self.done:
            return
        incoming = TrackIdentity.from_track(observation.track)
        position = getattr(observation.track, "current_time_s", None)
        if self.identity and not self.end_pair and not self.pending_handoff and incoming and incoming != self.identity:
            self.events.append(
                dict(
                    kind="track_identity_change_observed",
                    identity=asdict(incoming),
                    raw_position_s=position,
                    requested_perf_s=observation.requested,
                    received_perf_s=observation.received,
                    state=observation.track.state,
                    outgoing_position_s=getattr(getattr(self.previous, "track", None), "current_time_s", None),
                )
            )
        if self.pending_handoff:
            first = self.pending_handoff
            if (
                observation.error
                or incoming != TrackIdentity.from_track(first.track)
                or observation.rate != 1
                or not isinstance(position, (int, float))
                or not math.isfinite(position)
            ):
                self.fail("handoff_identity_or_metadata_changed")
                return
            if 0 <= position <= 1.25 and observation.track.state in ("paused", "playing"):
                self.handoff_coherent_count += 1
            else:
                self.handoff_coherent_count = 0
            if len(self.observations) >= 12000:
                self.fail("metadata_observation_bound_exceeded")
                return
            self.observations.append(
                dict(
                    requested_perf_s=observation.requested,
                    received_perf_s=observation.received,
                    identity=asdict(incoming),
                    position_s=position,
                    reported_position_raw_s=position,
                    alternate_position_s=observation.alternate_position_s,
                    state=observation.track.state,
                    rate=observation.rate,
                    error=observation.error,
                    phase="next-track-handoff-observation",
                    clock_position_s=None,
                )
            )
            self.last_received = observation.received
            if self.handoff_coherent_count >= 2:
                # The bracket includes the first identity change. No raw counter
                # is overwritten and no next-track counter is assigned to target.
                self.end_pair = (self.previous, first)
                self.end_deadline = first.received + self.post_roll_s
                self.terminal = (
                    "catalog-ended-stabilized-identity-handoff"
                    if self.previous.track.current_time_s >= self.identity.duration_ms / 1000
                    else "catalog-near-end-stabilized-identity-handoff"
                )
                self.events.append(
                    dict(
                        kind="ending_observed",
                        reason=self.terminal,
                        first_handoff_perf_s=first.received,
                        stabilized_perf_s=observation.received,
                        raw_outgoing_position_s=self.previous.track.current_time_s,
                    )
                )
                self.pending_handoff = None
            elif observation.received - first.received > self.handoff_wait_limit_s():
                self.fail("next_track_metadata_did_not_stabilize")
            return
        if (
            self.identity
            and not self.end_pair
            and incoming
            and incoming != self.identity
            and incoming.track_id != self.identity.track_id
            and not observation.error
            and observation.rate == 1
            and self.previous
            and self.previous.track
            and self.previous.track.current_time_s is not None
            and self.previous.track.current_time_s >= self.identity.duration_ms / 1000 - self.ending_counter_allowance()
        ):
            valid_next_position = (
                isinstance(position, (int, float))
                and math.isfinite(position)
                and 0 <= position <= incoming.duration_ms / 1000 + 1
            )
            if not valid_next_position and position != self.previous.track.current_time_s:
                self.fail("invalid_next_track_handoff_counter")
                return
            if (
                not valid_next_position
                and self.previous.track.current_time_s < self.identity.duration_ms / 1000
                and self.ending_counter_interval_count < 3
            ):
                self.fail("metadata_missing_or_invalid")
                return
            self.pending_handoff = observation
            self.handoff_coherent_count = int(
                valid_next_position and 0 <= position <= 1.25 and observation.track.state in ("paused", "playing")
            )
            self.last_received = observation.received
            self.events.append(
                dict(
                    kind="next_identity_handoff_pending_stabilization",
                    identity=asdict(incoming),
                    raw_position_s=position,
                    requested_perf_s=observation.requested,
                    received_perf_s=observation.received,
                    state=observation.track.state,
                    rate=observation.rate,
                    observed_counter_eligibility_s=self.ending_counter_allowance(),
                    meaning="estimated ending; next counter not assigned to target; wait for coherent next metadata",
                )
            )
            return
        if (
            self.identity
            and not self.end_pair
            and not self.pending_handoff
            and incoming == self.identity
            and not observation.track.is_playing()
            and position is not None
            and position >= self.identity.duration_ms / 1000 - self.ending_counter_allowance()
        ):
            prev_position = getattr(getattr(self.previous, "track", None), "current_time_s", None)
            self.end_pair = (self.previous, observation)
            self.terminal = "reported-catalog-end"
            self.end_deadline = observation.received + self.post_roll_s
            self.events.append(
                dict(
                    kind="ending_observed",
                    reason=self.terminal,
                    previous_position_s=prev_position,
                    received_perf_s=observation.received,
                )
            )
            self.previous = observation
            return
        if (
            self.identity is None
            and self.expected_identity is not None
            and TrackIdentity.from_track(observation.track) != self.expected_identity
        ):
            self.previous = observation
            self.last_received = observation.received
            return
        before = self.identity
        super().observe(observation)
        if (
            self.identity
            and incoming == self.identity
            and isinstance(position, (int, float))
            and math.isfinite(position)
            and (self.counter_anchor is None or position != self.counter_anchor.track.current_time_s)
        ):
            self.counter_anchor = observation
        if before is None and self.identity is not None and not self.failure:
            event = next(e for e in self.events if e["kind"] == "candidate_selected")
            # Avoid assigning preloaded identity or a first mid-song observation
            # to PCM. This is an eligibility rule, not independent song zero.
            if not self.start_is_eligible(event):
                self.fail(self.start_rejection_reason)
            for previous in self.source_events:
                data = previous["data"]
                if (
                    previous["type"].startswith("playbackStatus.transition")
                    and data.get("mode") in ("crossfade", "automix")
                    and self.identity.track_id in (data.get("from"), data.get("to"))
                ):
                    self.fail("candidate_participated_in_overlapping_transition")
        if self.end_pair and not self.failure:
            previous = self.end_pair[0].track
            if previous.current_time_s < self.identity.duration_ms / 1000 - self.ending_counter_allowance():
                self.fail("ending_not_observed_close_enough_to_catalog_end")

    def tick(self, now):
        if self.pending_handoff and now - self.pending_handoff.received > self.handoff_wait_limit_s():
            self.fail("next_track_metadata_did_not_stabilize")
        super().tick(now)

    def source_event(self, received, message):
        kind = message.get("type")
        data = message.get("data")
        if not isinstance(kind, str):
            self.fail("invalid_source_event")
            return
        if kind.startswith(("audioStatus.", "playbackStatus.transition")):
            # Never store artwork/URLs/library data or arbitrary event payloads.
            safe = {
                k: data[k] for k in ("mode", "from", "to", "flavor", "gainDb") if isinstance(data, dict) and k in data
            }
            if len(self.source_events) >= 100:
                self.fail("source_event_bound")
                return
            self.source_events.append(dict(received_perf_s=received, type=kind, data=safe))
        if kind == "audioStatus.captureChanged":
            self.fail("capture_mode_or_gain_changed")
            return
        if not self.identity:
            return
        if kind in (
            "audioStatus.crossfadeChanged",
            "audioStatus.automixChanged",
            "audioStatus.normalizationChanged",
            "audioStatus.atmosChanged",
            "audioStatus.listeningModeChanged",
            "audioStatus.radioModeChanged",
        ):
            self.fail("audio_processing_configuration_changed")
            return
        if self.end_pair:
            return
        position = getattr(self.previous.track, "current_time_s", None) if self.previous else None
        near_boundary = position is not None and (position < 1.5 or position > self.identity.duration_ms / 1000 - 1.5)
        if kind.startswith("playbackStatus.transition"):
            if (
                not isinstance(data, dict)
                or data.get("mode") != "gapless"
                or not near_boundary
                or not isinstance(data.get("to"), str)
                or self.identity.track_id not in (data.get("from"), data.get("to"))
            ):
                self.fail("ambiguous_or_overlapping_transition")
        elif kind == "audioStatus.qualityChanged" and not near_boundary:
            self.fail("audio_quality_changed_during_track")


def estimated_crop(experiment):
    """Midpoint of observed start bracket, with NO fitted media-to-PCM offset."""
    if experiment.failure or not experiment.done or not experiment.end_pair or not experiment.start_pair:
        raise ValueError("candidate_not_eligible")
    if not experiment.validator or experiment.validator.failure or not experiment.window:
        raise ValueError("continuous_source_required")
    before, after = experiment.start_pair
    origin = (before.requested + after.received) / 2
    duration = experiment.identity.duration_ms / 1000
    first = experiment.window[0][1].qpc_100ns / 10_000_000
    frame_start = round((origin - first) * 48000)
    count = round(duration * 48000)
    frames = sum(len(p.samples) for _, p in experiment.window)
    if frame_start < 0 or frame_start + count > frames:
        raise ValueError("estimated_interval_not_fully_acquired")
    end_before, end_after = experiment.end_pair
    end_midpoint = (end_before.requested + end_after.received) / 2
    allowance = experiment.ending_counter_allowance() if hasattr(experiment, "ending_counter_allowance") else 0.5
    start_bracket_width = after.received - before.requested
    end_bracket_width = end_after.received - end_before.requested
    tolerance = max(1.5, min(3.0, allowance + (start_bracket_width + end_bracket_width) / 2 + 1.0))
    if abs(end_midpoint - origin - duration) > tolerance:
        raise ValueError("observed_end_inconsistent_with_estimate")
    # Copy only acquired samples. No interpolation, resampling, padding or gaps.
    cropped = array("f")
    offset = 0
    if experiment.window and hasattr(experiment.window[0][1].samples, "tobytes"):
        raw_bytes = bytearray(count * 4)
        dest = memoryview(raw_bytes)
        dest_offset = 0
        for idx, (_, packet) in enumerate(experiment.window):
            lo, hi = max(0, frame_start - offset), min(len(packet.samples), frame_start + count - offset)
            if hi > lo:
                chunk_bytes = memoryview(packet.samples)[lo:hi].tobytes()
                dest[dest_offset : dest_offset + len(chunk_bytes)] = chunk_bytes
                dest_offset += len(chunk_bytes)
            offset += len(packet.samples)
            if idx % 2000 == 0 and idx > 0:
                time.sleep(0.0001)
        cropped.frombytes(raw_bytes)
    else:
        for idx, (_, packet) in enumerate(experiment.window):
            lo, hi = max(0, frame_start - offset), min(len(packet.samples), frame_start + count - offset)
            if hi > lo:
                cropped.extend(packet.samples[lo:hi])
            offset += len(packet.samples)
            if idx % 2000 == 0 and idx > 0:
                time.sleep(0.0001)
    if len(cropped) != count:
        raise ValueError("crop_sample_count")
    if not any(abs(x) > 0.001 for x in cropped):
        raise ValueError("silent_candidate")
    origins = []
    last_position = None
    clock_origins = []
    for row in experiment.observations:
        if (
            row["identity"] == asdict(experiment.identity)
            and row["state"] == "playing"
            and row["position_s"] is not None
        ):
            if row["position_s"] != last_position:
                origins.append(row["received_perf_s"] - row["position_s"])
                last_position = row["position_s"]
            if row.get("clock_position_s") is not None:
                clock_origins.append(row["received_perf_s"] - row["clock_position_s"])

    def spread(values):
        return dict(min_s=min(values), max_s=max(values), spread_s=max(values) - min(values)) if values else None

    provenance = dict(
        schema="approximate-boundary-v1",
        experimental=True,
        method="midpoint(previous paused-zero request, first playing-zero receipt); no offset fitting",
        origin_perf_s=origin,
        first_selected_sample_qpc_s=first + frame_start / 48000,
        crop_start_frame_in_window=frame_start,
        selected_frames=count,
        context_before_s=frame_start / 48000,
        context_after_s=(frames - frame_start - count) / 48000,
        start_observation_bracket=experiment.bracket(experiment.start_pair),
        end_observation_bracket=experiment.bracket(experiment.end_pair),
        ending_counter_eligibility_s=experiment.ending_counter_allowance(),
        ending_counter_observed_intervals=experiment.ending_counter_interval_count,
        ending_policy="observed counter period plus polling, capped 1.5s; coherent next identity required; not certification",
        observed_end_minus_estimated_end_s=end_midpoint - origin - duration,
        changed_position_origin_observations=spread(origins),
        clock_origin_observations=spread(clock_origins),
        independently_certified_complete_song=False,
        absolute_boundary_error_bound_s=None,
        warning="Estimated coverage only; metadata age, authored silence and media-to-PCM delay remain unknown.",
    )
    return cropped, provenance


def can_restart_waiting_epoch(experiment, retired_count):
    return experiment.failure == "qpc_gap_or_overlap" and experiment.identity is None and retired_count < 3


def acquire(*, opt_in=False, max_wait_s=600, deadline_s=1000, replay=None, expected_identity=None):
    if opt_in is not True:
        raise ValueError("explicit_approximate_timing_opt_in_required")
    if not (0 < max_wait_s <= 600 and 0 < deadline_s <= 1100):
        raise ValueError("capture_duration_bound")
    root, _ = select_cider_tree(process_snapshot())
    from roomsync.audio.capture_drain import EventPacketDrain

    capture = EventPacketDrain(root)
    metadata = MetadataMonitor()
    events = PlaybackEvents()
    experiment = ProvisionalAcquisition(max_song_s=MAX_SONG_S, expected_identity=expected_identity)
    retired_epochs = []
    started = time.perf_counter()
    last_status = started
    try:
        events.start()
        capture.start()
        metadata.start()
        print("ARMED APPROXIMATE: waiting for one paused-zero to playing-zero track; no playback controls.", flush=True)
        while not experiment.done:
            # Delivery work precedes HTTP/event consumption. The native owner is
            # independent and can buffer up to four seconds of 10ms packets.
            batch_started = time.perf_counter()
            while not experiment.done and time.perf_counter() - batch_started < 0.02:
                try:
                    packet = capture.items.get_nowait()
                except queue.Empty:
                    break
                experiment.ingest(packet)
            if capture.failure:
                experiment.fail(capture.failure)
            if can_restart_waiting_epoch(experiment, len(retired_epochs)):
                capture.stop()
                retired_epochs.append(
                    dict(
                        continuity=experiment.validator.evidence(),
                        events=experiment.events,
                        drain=capture.evidence(),
                        reason="waiting-phase chain rejected; RAM discarded, fresh native epoch",
                    )
                )
                experiment.window.clear()
                experiment = ProvisionalAcquisition(max_song_s=MAX_SONG_S, expected_identity=expected_identity)
                capture = EventPacketDrain(root)
                capture.start()
                continue
            if experiment.done:
                break
            while not events.items.empty():
                experiment.source_event(*events.items.get_nowait())
            if events.failure:
                experiment.fail("source_event_stream_failed")
            while not metadata.items.empty():
                observation = metadata.items.get_nowait()
                experiment.observe(observation)
                if (
                    replay
                    and experiment.identity
                    and not experiment.failure
                    and not experiment.end_pair
                    and not experiment.pending_handoff
                ):
                    replay.observe(observation)
            if metadata.overflow:
                experiment.fail("metadata_worker_queue_overflow")
            now = time.perf_counter()
            experiment.tick(now)
            if replay and (experiment.failure or experiment.end_pair or experiment.pending_handoff):
                replay.stop()
            if now - started > deadline_s or (experiment.identity is None and now - started > max_wait_s):
                experiment.fail("bounded_capture_deadline")
            if now - last_status > 15:
                print(
                    json.dumps(
                        dict(
                            state="capturing" if experiment.identity else "waiting",
                            identity=asdict(experiment.identity) if experiment.identity else None,
                            elapsed_s=round(now - started),
                            failure=experiment.failure,
                        )
                    ),
                    flush=True,
                )
                last_status = now
            time.sleep(0.002)
    except KeyboardInterrupt:
        experiment.fail("cancelled")
    except Exception as exc:
        experiment.fail(getattr(exc, "code", type(exc).__name__))
    finally:
        if metadata.thread.ident is not None and not metadata.stop():
            experiment.fail("metadata_worker_did_not_join")
        if not events.stop():
            experiment.fail("event_worker_did_not_join")
        if not capture.stop():
            experiment.fail("native_drain_did_not_join")
        if replay:
            replay.stop()
    experiment.drain_evidence = capture.evidence()
    experiment.retired_waiting_epochs = retired_epochs
    return experiment
