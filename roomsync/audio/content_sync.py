"""standalone RAM-only, single-lock experiment. Never imported by Autopilot.

All positions are in the saved provisional fingerprint/timeline coordinate.
No source-zero, acoustic latency or optical calibration is implied.
"""

from __future__ import annotations

import hashlib
import json
import math
import queue
import time
import urllib.request
from collections import deque
from dataclasses import asdict
from pathlib import Path

import numpy as np

from roomsync.audio.approx_acquisition import PlaybackEvents
from roomsync.audio.approx_alignment import HOP, RATE, SCHEMA, fingerprint

SPAN = 600
PCM_FRAMES = (SPAN - 1) * HOP + 4096  # 600 analysis frames; 6.075333s support
CENTER_S = PCM_FRAMES / RATE / 2
POLICY = dict(
    window_words=SPAN,
    pcm_support_s=PCM_FRAMES / RATE,
    grid_s=0.01,
    local_radius_s=2.0,
    max_mismatch=0.15,
    min_margin=0.015,
    min_rms=0.0001,
    min_unique_words=50,
    min_transition_fraction=0.1,
    min_mean_bit_entropy=0.1,
    training_windows=2,
    training_spacing_s=8.0,
    max_training_origin_range_s=0.03,
    held_out_spacing_s=12.0,
    revoke_content_error_s=0.1,
    metadata_max_age_s=0.5,
    alignment_screen_s=0.1,
    drift_screen_s=0.03,
)
POP = np.array([i.bit_count() for i in range(256)], dtype=np.uint8)


class LivePlaybackEvents(PlaybackEvents):
    """Allow an idle receive-only long poll to wait for the host heartbeat.

    The existing helper's hard-coded 3s HTTP timeout can terminate a healthy
    idle Socket.IO poll. Keep its protocol, byte bound, queues and close/join.
    """

    def _request(self, path, body=None):
        request = self.client._build_request(path)
        request.data = body
        request.method = "POST" if body is not None else "GET"
        if body is not None:
            request.add_header("Content-Type", "text/plain;charset=UTF-8")
        with urllib.request.urlopen(request, timeout=30 if body is None else 3) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("event_response_too_large")
        return data.decode("utf-8")


def observed_identity(reference, duration_ms=None):
    """Explicit small metadata discrepancy, never a time correction or rewrite.

    Default remains all-field exact. An invocation may name ONE observed live
    duration within 100ms; catalog ID/title/artist/album remain byte-exact and
    that live duration must remain exact throughout the session. Audio still
    has to pass the unmodified confidence and held-out gates.
    """
    identity = dict(reference)
    if duration_ms is not None:
        if type(duration_ms) is not int or abs(duration_ms - reference["duration_ms"]) > 100:
            raise ValueError("explicit_live_duration_discrepancy_bound")
        identity["duration_ms"] = duration_ms
    return identity


def discover_bundle(directory):
    """Validate every discovered bundle; require an unambiguous reference.

    load_bundle checks the full bundle/timeline digest, exact timeline identity,
    engine, diagnostic flags and equality of saved and timeline provenance.
    """
    from roomsync.audio.approx_generation import load_bundle

    paths = sorted(Path(directory).glob("*.json"))
    if not 0 < len(paths) <= 20:
        raise ValueError("reference_bundle_count_bound")
    entries = [(p, load_bundle(p)) for p in paths]
    if len(entries) != 1:
        raise ValueError("select_one_reference_namespace_for_experiment")
    path, bundle = entries[0]
    signs = bundle["fingerprint"]
    expected = math.floor((bundle["provenance"]["selected_frames"] - 4096) / HOP) + 1
    words = signs["words"]
    if (
        signs.get("schema") != SCHEMA
        or signs.get("hop_s") != 0.01
        or signs.get("window_s") != 4096 / RATE
        or signs.get("bits") != 31
        or len(words) != expected
        or not SPAN <= len(words) <= 30000
        or any(type(w) is not int or not 0 <= w < 2**31 for w in words)
        or bundle["provenance"].get("absolute_boundary_error_bound_s") is not None
    ):
        raise ValueError("reference_fingerprint_or_boundary_contract")
    return path, bundle


def validate_prior_evidence(path, bundle, evidence_path):
    evidence = json.loads(Path(evidence_path).read_text(encoding="utf-8"))
    native_path = Path(evidence["native_capture_evidence_file"])
    if (
        hashlib.sha256(path.read_bytes()).hexdigest() != evidence["cache_file_sha256"]
        or bundle["bundle_sha256"] != evidence["bundle_checksum"]
        or bundle["timeline_sha256"] != evidence["timeline_sha256"]
        or bundle["identity"] != evidence["identity"]
        or bundle["provenance"] != evidence["approximate_boundaries"]
        or hashlib.sha256(native_path.read_bytes()).hexdigest() != evidence["native_capture_evidence_sha256"]
    ):
        raise ValueError("stored_reference_evidence_mismatch")
    native = json.loads(native_path.read_text(encoding="utf-8"))
    # Preserve all original unknown bounds and failed strict-certification flags.
    if native.get("failure") or native.get("experimental_failure"):
        raise ValueError("reference_capture_failed")
    return dict(
        cache_path=str(path.resolve()),
        cache_file_sha256=evidence["cache_file_sha256"],
        bundle_sha256=bundle["bundle_sha256"],
        timeline_sha256=bundle["timeline_sha256"],
        identity=bundle["identity"],
        native_evidence_path=str(native_path),
        native_evidence_sha256=evidence["native_capture_evidence_sha256"],
        provenance=bundle["provenance"],
        verified_cache_eligible=False,
    )


def match_window(reference, samples, approximate_start_s, *, span=SPAN):
    """Same spectral signs, XOR/popcount score and gates as approximate_alignment.

    A small local search proposes a position; a chunked full-reference scan
    checks competitors at the SAME 10ms grid. No best-only acceptance.
    """
    started = time.perf_counter()
    if type(span) is not int or not 150 <= span <= SPAN:
        raise ValueError("query_span_bound")
    pcm_frames = (span - 1) * HOP + 4096
    signal = np.asarray(samples, dtype=np.float32)
    if signal.ndim != 1 or len(signal) != pcm_frames or not np.all(np.isfinite(signal)):
        raise ValueError("query_pcm_contract")
    rms = float(np.sqrt(np.mean(signal.astype(np.float64) ** 2)))
    q = np.asarray(fingerprint(signal)["words"], dtype=np.uint32)
    unique = len(np.unique(q))
    transitions = float(np.mean(q[1:] != q[:-1]))
    probabilities = np.mean(((q[:, None] >> np.arange(31)) & 1), axis=0)
    p = np.clip(probabilities, 1e-10, 1 - 1e-10)
    entropy = float(np.mean(-p * np.log2(p) - (1 - p) * np.log2(1 - p)))
    row = dict(
        rms=rms,
        unique_words=unique,
        transition_fraction=transitions,
        mean_bit_entropy=entropy,
        approximate_start_s=approximate_start_s,
        accepted=False,
        reason=None,
    )
    if (
        rms < POLICY["min_rms"]
        or unique < POLICY["min_unique_words"]
        or transitions < POLICY["min_transition_fraction"]
        or entropy < POLICY["min_mean_bit_entropy"]
    ):
        row.update(reason="low_information", processing_wall_s=time.perf_counter() - started)
        return row
    r = np.asarray(reference["words"], dtype=np.uint32)
    windows = np.lib.stride_tricks.sliding_window_view(r, span)
    center = round(approximate_start_s / 0.01)
    lo, hi = max(0, center - 200), min(len(windows), center + 201)
    if hi - lo < 12:
        row.update(reason="outside_reference", processing_wall_s=time.perf_counter() - started)
        return row

    def scores(a, b):
        xor = np.bitwise_xor(windows[a:b], q)
        return POP[xor.view(np.uint8)].sum(axis=1) / (31 * span)

    local_started = time.perf_counter()
    local = scores(lo, hi)
    best = lo + int(np.argmin(local))
    score = float(local[best - lo])
    local_margin = min((float(s) for i, s in enumerate(local, lo) if abs(i - best) > 5), default=score) - score
    local_wall = time.perf_counter() - local_started
    scan_started = time.perf_counter()
    alternative = 1.0
    alternative_index = None
    global_best_score = score
    for a in range(0, len(windows), 256):
        values = scores(a, min(a + 256, len(windows)))
        global_best_score = min(global_best_score, float(np.min(values)))
        values[np.abs(np.arange(a, a + len(values)) - best) <= 5] = 1.0
        idx = int(np.argmin(values))
        if float(values[idx]) < alternative:
            alternative, alternative_index = float(values[idx]), a + idx
    margin = alternative - score
    reason = (
        "weak"
        if score >= 0.15
        else "local_search_edge"
        if best in (lo, hi - 1)
        else "stronger_distant_position"
        if global_best_score < score - 1e-12
        else "ambiguous"
        if min(local_margin, margin) <= 0.015
        else None
    )
    row.update(
        reference_start_s=best * 0.01,
        bit_mismatch_fraction=score,
        local_margin=local_margin,
        global_margin=margin,
        alternative_start_s=alternative_index * 0.01 if alternative_index is not None else None,
        local_search_wall_s=local_wall,
        global_scan_wall_s=time.perf_counter() - scan_started,
        processing_wall_s=time.perf_counter() - started,
        reason=reason,
        accepted=reason is None,
    )
    return row


class SessionLock:
    """Two disjoint observations fix ONE origin. Held-out rows never fit it."""

    def __init__(self):
        self.training = []
        self.origin = None  # QPC seconds at reference content coordinate zero
        self.acquired = None
        self.revoked = None

    def consider(self, row, now):
        if self.revoked or not row["accepted"]:
            return
        origin = row["query_start_qpc_s"] - row["reference_start_s"]
        row["observed_content_origin_qpc_s"] = origin
        if self.origin is None:
            row["role"] = "training"
            if self.training and row["query_start_qpc_s"] < self.training[-1]["query_end_qpc_s"]:
                row.update(accepted=False, reason="overlapping_training")
                return
            if self.training and abs(origin - self.training[0]["observed_content_origin_qpc_s"]) > 0.03:
                row.update(accepted=False, reason="inconsistent_training_origin")
                self.training.clear()
                return
            self.training.append(row)
            if len(self.training) == 2:
                self.origin = float(np.mean([r["observed_content_origin_qpc_s"] for r in self.training]))
                self.acquired = now
        else:
            row["role"] = "held_out"
            row["corrected_minus_content_s"] = row["query_start_qpc_s"] - self.origin - row["reference_start_s"]
            if abs(row["corrected_minus_content_s"]) > POLICY["revoke_content_error_s"]:
                self.revoked = "held_out_content_disagreement"


class TimingGuard:
    """Observed counter discontinuities, independent of lighting-clock reanchors."""

    def __init__(self, identity):
        self.identity = identity
        self.previous_position = None
        self.changed = None
        self.last_received = None

    def observe(self, observation):
        from roomsync.engine.cache import TrackIdentity

        track = observation.track
        identity = TrackIdentity.from_track(track)
        if identity is None or asdict(identity) != self.identity:
            return "track_changed"
        pos = track.current_time_s
        if (
            observation.error
            or observation.rate != 1
            or not isinstance(pos, (int, float))
            or not math.isfinite(pos)
            or not 0 <= pos <= identity.duration_ms / 1000 + 1
            or observation.received - observation.requested > 0.5
        ):
            return "invalid_playback_observation"
        if not track.is_playing():
            return "playback_not_playing"
        if self.previous_position is not None and pos < self.previous_position - 0.1:
            return "backward_seek_or_restart"
        if (
            self.changed
            and pos - self.changed.track.current_time_s > observation.received - self.changed.received + 0.5
        ):
            return "forward_seek"
        if (
            self.changed
            and pos == self.changed.track.current_time_s
            and observation.received - self.changed.received > 2.5
        ):
            return "stalled_counter"
        if not self.changed or pos != self.previous_position:
            self.changed = observation
        self.previous_position, self.last_received = pos, observation.received
        return None


class ContentClock:
    """Isolated QPC adapter; never changes CiderTimelineClock or its discipline."""

    def __init__(self, origin, track, now=time.perf_counter):
        self.origin, self.current_track, self.now = origin, track, now
        self._revoked = False
        self._frozen_position = None
        self.reconstruct = True

    @property
    def revoked(self):
        return self._revoked

    @revoked.setter
    def revoked(self, value):
        # A retired origin cannot be reused after a playback interruption.
        if value and not self._revoked:
            self._frozen_position = self.current_time()
            self._revoked = True

    def current_time(self):
        if self._revoked:
            return self._frozen_position
        return max(0.0, self.now() - self.origin)

    def is_paused(self):
        return self.revoked

    def has_seeked(self):
        value, self.reconstruct = self.reconstruct, False
        return value

    def is_track_matched(self):
        return not self.revoked


def qpc_domain_evidence():
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    frequency = ctypes.c_longlong()
    if not kernel.QueryPerformanceFrequency(ctypes.byref(frequency)):
        raise RuntimeError("qpc_frequency_unavailable")
    rows = []
    for _ in range(5):
        before = time.perf_counter()
        ticks = ctypes.c_longlong()
        if not kernel.QueryPerformanceCounter(ctypes.byref(ticks)):
            raise RuntimeError("qpc_unavailable")
        after = time.perf_counter()
        native = ticks.value / frequency.value
        if not before <= native <= after:
            raise RuntimeError("qpc_perf_domain_not_bracketed")
        rows.append(dict(before_perf_s=before, native_qpc_s=native, after_perf_s=after))
    return dict(
        frequency_hz=frequency.value,
        samples=rows,
        packet_conversion="WASAPI QPC 100ns / 10000000; Python perf_counter uses same Windows QPC domain",
        fitted_domain_offset_s=0,
        tap_to_audible_output_latency_s=None,
    )


def summarize(result):
    held = [r for r in result["windows"] if r.get("role") == "held_out" and r["accepted"]]

    def stats(values):
        return (
            dict(
                count=len(values),
                min_s=min(values),
                max_s=max(values),
                mean_s=float(np.mean(values)),
                max_absolute_s=max(map(abs, values)),
                range_s=max(values) - min(values),
            )
            if values
            else None
        )

    corrected = stats([r["corrected_minus_content_s"] for r in held])
    raw = stats([r["uncorrected_minus_content_s"] for r in held])
    result["held_out"] = dict(
        corrected=corrected,
        uncorrected=raw,
        first_to_last_error_change_s=(held[-1]["corrected_minus_content_s"] - held[0]["corrected_minus_content_s"])
        if held
        else None,
        windows_used_for_fit=0,
    )
    result["counts"] = dict(
        examined=len(result["windows"]),
        accepted=sum(r["accepted"] for r in result["windows"]),
        rejected=sum(not r["accepted"] for r in result["windows"]),
        ambiguous=sum(r.get("reason") in ("ambiguous", "stronger_distant_position") for r in result["windows"]),
    )


def run(output, *, directory, prior_evidence, max_wait=600.0, deadline=900.0, mock=False, observed_duration_ms=None):
    from roomsync.audio.acquisition import MetadataMonitor
    from roomsync.audio.capture_drain import EventPacketDrain
    from roomsync.audio.continuity import ProcessQpcContinuity
    from roomsync.audio.loopback import process_snapshot, select_cider_tree
    from roomsync.engine.cache import TrackIdentity
    from roomsync.engine.choreography import CiderTimelineClock

    if Path(output).exists() or not (0 < max_wait <= 600 and 0 < deadline <= 1000):
        raise ValueError("fresh_output_and_bounded_deadlines_required")
    path, bundle = discover_bundle(directory)
    expected_live = observed_identity(bundle["identity"], observed_duration_ms)
    result = dict(
        experiment="milestone18.6-single-live-lock",
        policy=POLICY,
        reference=validate_prior_evidence(path, bundle, prior_evidence),
        qpc_domain=qpc_domain_evidence(),
        windows=[],
        observations=[],
        source_events=[],
        failure=None,
        terminal=None,
        production_integration=False,
        pcm_saved=False,
    )
    result["expected_live_identity"] = expected_live
    result["explicit_duration_metadata_difference_ms"] = (
        expected_live["duration_ms"] - bundle["identity"]["duration_ms"]
    )
    root, _ = select_cider_tree(process_snapshot())
    metadata, events = MetadataMonitor(), LivePlaybackEvents()
    capture = None
    validator = None
    clock = CiderTimelineClock()
    guard = TimingGuard(expected_live)
    lock = SessionLock()
    ring = deque()
    ring_frames = peak_frames = 0
    selected = last_attempt = None
    replay = adapter = None
    recent_clock = deque(maxlen=200)
    started, cpu_start = time.perf_counter(), time.process_time()
    last_status = started
    print("ARMED LIVE SYNC: normally play " + json.dumps(expected_live) + "; no transport controls.", flush=True)
    try:
        events.start()
        metadata.start()
        while True:
            now = time.perf_counter()
            if now - started > deadline or (selected is None and now - started > max_wait):
                raise RuntimeError("bounded_deadline")
            if metadata.overflow:
                raise RuntimeError("metadata_queue_overflow")
            if events.failure:
                raise RuntimeError("event_stream_failure:" + events.failure)
            while not events.items.empty():
                received, message = events.items.get_nowait()
                kind, data = message.get("type"), message.get("data")
                if not isinstance(kind, str):
                    raise RuntimeError("malformed_source_event")
                if kind.startswith(("audioStatus.", "playbackStatus.transition")):
                    safe = {
                        k: data[k]
                        for k in ("mode", "from", "to", "gainDb", "flavor")
                        if isinstance(data, dict) and k in data
                    }
                    if len(result["source_events"]) >= 100:
                        raise RuntimeError("source_event_bound")
                    result["source_events"].append(dict(received_perf_s=received, type=kind, data=safe))
                    if selected is not None:
                        raise RuntimeError("source_or_transition_event:" + kind)
            while not metadata.items.empty():
                obs = metadata.items.get_nowait()
                ident = TrackIdentity.from_track(obs.track)
                if selected is None:
                    if ident is None or asdict(ident) != expected_live or not obs.track.is_playing():
                        continue
                    selected = obs.received
                    problem = guard.observe(obs)
                    if problem:
                        raise RuntimeError(problem)
                    capture = EventPacketDrain(root)
                    capture.start()
                    print("SELECTED exact reference recording; collecting disjoint live windows.", flush=True)
                else:
                    problem = guard.observe(obs)
                    if problem:
                        result["terminal"] = problem
                        if adapter:
                            adapter.revoked = True
                        lock.revoked = problem
                        break
                clock.update_from_track(obs.track, now_perf=obs.received)
                row = dict(
                    requested_perf_s=obs.requested,
                    received_perf_s=obs.received,
                    position_s=obs.track.current_time_s,
                    state=obs.track.state,
                    rate=obs.rate,
                    clock_position_s=clock.current_time(now_perf=obs.received),
                    clock_reanchor=clock.current_clock_state.is_seek,
                )
                if len(result["observations"]) >= 5000:
                    raise RuntimeError("observation_bound")
                result["observations"].append(row)
                recent_clock.append(row)
            if result["terminal"]:
                break
            now = time.perf_counter()
            if selected is not None:
                if now - guard.last_received > 0.5:
                    raise RuntimeError("metadata_stale")
                if capture.failure:
                    raise RuntimeError(capture.failure)
                batch_start = now
                while time.perf_counter() - batch_start < 0.02:
                    try:
                        packet = capture.items.get_nowait()
                    except queue.Empty:
                        break
                    if validator is None:
                        validator = ProcessQpcContinuity(packet.source)
                    validator.accept(packet)
                    ring.append(packet)
                    ring_frames += len(packet.samples)
                    while ring_frames - len(ring[0].samples) >= 12 * RATE:
                        ring_frames -= len(ring.popleft().samples)
                    peak_frames = max(peak_frames, ring_frames)
                if ring_frames >= PCM_FRAMES:
                    end = ring[-1].qpc_100ns / 1e7 + len(ring[-1].samples) / RATE
                    spacing = 8.0 if lock.origin is None else 12.0
                    if last_attempt is None or end - last_attempt >= spacing:
                        if len(result["windows"]) >= 50:
                            raise RuntimeError("matching_window_bound")
                        last_attempt = end
                        signal = np.concatenate([np.asarray(p.samples, dtype=np.float32) for p in ring])[-PCM_FRAMES:]
                        start = end - PCM_FRAMES / RATE
                        midpoint = start + CENTER_S
                        prior = [r for r in recent_clock if r["received_perf_s"] <= midpoint]
                        if not prior or midpoint - prior[-1]["received_perf_s"] > 0.3:
                            result["windows"].append(
                                dict(accepted=False, reason="no_fresh_midpoint_clock", query_start_qpc_s=start)
                            )
                        else:
                            clock_row = prior[-1]
                            at_midpoint = clock_row["clock_position_s"] + midpoint - clock_row["received_perf_s"]
                            cpu = time.process_time()
                            row = match_window(bundle["fingerprint"], signal, at_midpoint - CENTER_S)
                            row.update(
                                query_start_qpc_s=start,
                                query_end_qpc_s=end,
                                query_midpoint_qpc_s=midpoint,
                                uncorrected_midpoint_s=at_midpoint,
                                midpoint_clock_extrapolation_s=midpoint - clock_row["received_perf_s"],
                                matching_cpu_s=time.process_time() - cpu,
                                completion_perf_s=time.perf_counter(),
                                latest_sample_age_at_completion_s=time.perf_counter() - end,
                            )
                            if row["accepted"]:
                                row["reference_midpoint_s"] = row["reference_start_s"] + CENTER_S
                                row["uncorrected_minus_content_s"] = at_midpoint - row["reference_midpoint_s"]
                            was_locked = lock.origin is not None
                            lock.consider(row, time.perf_counter())
                            result["windows"].append(row)
                            print(
                                "MATCH "
                                + json.dumps(
                                    {
                                        k: row.get(k)
                                        for k in (
                                            "role",
                                            "accepted",
                                            "reason",
                                            "reference_start_s",
                                            "uncorrected_minus_content_s",
                                            "corrected_minus_content_s",
                                            "processing_wall_s",
                                        )
                                    }
                                ),
                                flush=True,
                            )
                            if not was_locked and lock.origin is not None:
                                result["lock"] = dict(
                                    origin_qpc_s=lock.origin,
                                    acquired_perf_s=lock.acquired,
                                    time_from_selection_s=lock.acquired - selected,
                                    corrected_minus_cider_at_lock_s=lock.acquired
                                    - lock.origin
                                    - clock.current_time(now_perf=lock.acquired),
                                    training_origin_range_s=float(
                                        np.ptp([r["observed_content_origin_qpc_s"] for r in lock.training])
                                    ),
                                    correction_held_constant=True,
                                    adapter="reference_position(t) = QPC_perf_seconds(t) - frozen_origin_qpc_s",
                                )
                                print("LOCK " + json.dumps(result["lock"]), flush=True)
                                if mock:
                                    raise RuntimeError("mock replay harness was archived to private tooling")
                            if was_locked and not row["accepted"]:
                                lock.revoked = "held_out_match_rejected:" + str(row["reason"])
                            if lock.revoked:
                                raise RuntimeError(lock.revoked)
                        del signal
            if now - last_status > 15:
                print(
                    "STATUS "
                    + json.dumps(
                        dict(
                            selected=selected is not None,
                            locked=lock.origin is not None,
                            windows=len(result["windows"]),
                        )
                    ),
                    flush=True,
                )
                last_status = now
            time.sleep(0.005)
    except Exception as exc:
        result["failure"] = getattr(exc, "code", str(exc))
        lock.revoked = result["failure"]
    finally:
        if adapter:
            adapter.revoked = True
        if replay:
            replay.stop()
            result["mock_replay"] = replay.evidence()
        if capture:
            capture.stop()
            result["native_drain"] = capture.evidence()
        result["metadata_joined"] = metadata.stop() if metadata.thread.ident is not None else True
        result["events_joined"] = events.stop() if events.thread.ident is not None else True
        result["event_worker_failure"] = events.failure
        result["metadata_worker_overflow"] = metadata.overflow
        result["continuity"] = validator.evidence() if validator else None
        result["revocation"] = lock.revoked
        ring.clear()
        result["pcm_released"] = True
        result["resources"] = dict(
            wall_s=time.perf_counter() - started,
            cpu_s=time.process_time() - cpu_start,
            peak_rolling_pcm_bytes=peak_frames * 4,
            query_pcm_bytes=PCM_FRAMES * 4,
            packet_queue_bound=400,
            rolling_limit_s=12,
        )
        from roomsync.audio.loopback import memory

        result["resources"]["process_memory"] = memory()
        summarize(result)
        with Path(output).open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
    print(
        "RESULT "
        + json.dumps({k: result.get(k) for k in ("failure", "terminal", "lock", "counts", "held_out", "resources")}),
        flush=True,
    )
    return result


def main():
    import argparse

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--accept-approximate-timing", action="store_true", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--directory", type=Path, default=Path("experimental_cache/approximate-v1"))
    p.add_argument("--prior-evidence", type=Path, default=Path("reports/cache_evidence.json"))
    p.add_argument("--max-wait", type=float, default=600)
    p.add_argument("--deadline", type=float, default=900)
    p.add_argument("--mock", action="store_true")
    p.add_argument(
        "--observed-duration-ms",
        type=int,
        help="Explicit live duration metadata (within 100ms of saved value); no timing adjustment",
    )
    args = p.parse_args()
    result = run(
        args.output,
        directory=args.directory,
        prior_evidence=args.prior_evidence,
        max_wait=args.max_wait,
        deadline=args.deadline,
        mock=args.mock,
        observed_duration_ms=args.observed_duration_ms,
    )
    return int(bool(result["failure"]))


if __name__ == "__main__":
    raise SystemExit(main())
