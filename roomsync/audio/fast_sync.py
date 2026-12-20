"""bounded comparison of short disjoint locks; same descriptors and gates.

Development compares four strategies on the SAME live PCM. Evaluation uses a
frozen selected span plus the original six-second fallback. No PCM is saved.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import queue
import time

import numpy as np

from roomsync.audio.approx_alignment import RATE, HOP
from roomsync.audio.content_sync import (
    POLICY as BASE_POLICY,
    SessionLock,
    TimingGuard,
    LivePlaybackEvents,
    discover_bundle,
    validate_prior_evidence,
    observed_identity,
    qpc_domain_evidence,
    match_window,
)

POLICY = dict(
    candidate_spans=[150, 200, 300, 600],
    short_min_margin=0.03,
    baseline_min_margin=0.015,
    max_mismatch=0.15,
    min_unique_words=50,
    min_rms=0.0001,
    min_transition_fraction=0.1,
    min_mean_bit_entropy=0.1,
    max_training_origin_range_s=0.03,
    independent_training_windows=2,
    maximum_training_attempts=12,
    grid_s=0.01,
    local_radius_s=2.0,
    held_out_span=600,
    held_out_first_start_s=20.0,
    held_out_spacing_s=12.0,
    alignment_screen_s=0.1,
    drift_screen_s=0.03,
    rolling_limit_s=12,
    max_live_jobs=4,
    source_frame_ownership_known=False,
    tap_to_audible_output_latency_s=None,
)


def pcm_frames(span):
    if type(span) is not int or span not in POLICY["candidate_spans"]:
        raise ValueError("candidate_span")
    return (span - 1) * HOP + 4096


def stride_frames(span):
    # Six-second control reproduces the original eight-second starts.
    # Fast supports are disjoint INCLUDING the 4096-sample FFT tail.
    return 8 * RATE if span == 600 else ((pcm_frames(span) + HOP - 1) // HOP) * HOP


def short_match(reference, samples, approximate_start_s, span):
    row = match_window(reference, samples, approximate_start_s, span=span)
    row["span_words"] = span
    row["pcm_support_s"] = pcm_frames(span) / RATE
    required = 0.03 if span < 600 else 0.015
    row["required_margin"] = required
    if row["accepted"] and min(row["local_margin"], row["global_margin"]) <= required:
        row.update(accepted=False, reason="short_margin_insufficient")
    return row


class Candidate:
    def __init__(self, span):
        self.span = span
        self.lock = SessionLock()
        self.rows = []
        self.next_start = 0
        self.pending = False
        self.attempts = 0

    def consider(self, row, now):
        self.pending = False
        self.attempts += 1
        self.rows.append(row)
        self.lock.consider(row, now)
        # Timestamp the next independent support, not last completion + delay.
        self.next_start += stride_frames(self.span)

    def eligible(self):
        return not self.pending and self.lock.origin is None and self.attempts < 12


def extract(ring, first_retained_frame, start, frames):
    """Copy acquired samples only; indexes are delivered counts, not devices."""
    end = start + frames
    offset = first_retained_frame
    chunks = []
    for packet in ring:
        n = len(packet.samples)
        lo, hi = max(0, start - offset), min(n, end - offset)
        if hi > lo:
            chunks.append(np.asarray(packet.samples, dtype=np.float32)[lo:hi])
        offset += n
        if offset >= end:
            break
    signal = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.float32)
    if len(signal) != frames:
        raise RuntimeError("requested_support_not_retained_no_repair")
    return signal


def clock_at(rows, qpc):
    prior = [r for r in rows if r["received_perf_s"] <= qpc]
    if not prior or qpc - prior[-1]["received_perf_s"] > 0.3:
        return None, None
    row = prior[-1]
    return row["clock_position_s"] + qpc - row["received_perf_s"], qpc - row["received_perf_s"]


def independent_validation_start(earliest, training_rows):
    """A late fallback lock cannot validate itself on earlier overlapping PCM."""
    end = max(r["start_frame"] + pcm_frames(r["span_words"]) for r in training_rows)
    return max(earliest, ((end + HOP - 1) // HOP) * HOP)


def result_stats(values):
    if not values:
        return None
    return dict(
        count=len(values),
        min_s=min(values),
        max_s=max(values),
        mean_s=float(np.mean(values)),
        max_absolute_s=max(map(abs, values)),
        range_s=max(values) - min(values),
    )


def candidate_evidence(candidate, held, first, selected):
    lock = candidate.lock
    rows = candidate.rows
    later = []
    if lock.origin is not None:
        for row in held:
            if row["accepted"] and row["query_start_qpc_s"] >= max(r["query_end_qpc_s"] for r in lock.training):
                later.append(
                    dict(
                        reference_start_s=row["reference_start_s"],
                        query_start_qpc_s=row["query_start_qpc_s"],
                        corrected_minus_content_s=row["query_start_qpc_s"] - lock.origin - row["reference_start_s"],
                        uncorrected_minus_content_s=row["uncorrected_minus_content_s"],
                    )
                )
    evidence = dict(
        span_words=candidate.span,
        pcm_support_s=pcm_frames(candidate.span) / RATE,
        independent_start_spacing_s=stride_frames(candidate.span) / RATE,
        training_attempts=candidate.attempts,
        accepted=sum(r["accepted"] for r in rows),
        rejected=sum(not r["accepted"] for r in rows),
        locked=lock.origin is not None,
        origin_qpc_s=lock.origin,
        acquired_perf_s=lock.acquired,
        time_from_first_sample_s=lock.acquired - first if lock.acquired else None,
        time_from_selection_s=lock.acquired - selected if lock.acquired else None,
        training_origin_range_s=float(np.ptp([r["observed_content_origin_qpc_s"] for r in lock.training]))
        if lock.training
        else None,
        training_rows=rows,
        held_out_windows=later,
        corrected=result_stats([r["corrected_minus_content_s"] for r in later]),
        uncorrected=result_stats([r["uncorrected_minus_content_s"] for r in later]),
        held_out_rows_used_for_origin=0,
    )
    return evidence


def run(
    output,
    *,
    development=False,
    primary_span=200,
    observed_duration_ms=None,
    max_wait=600.0,
    deadline=600.0,
    mock=False,
):
    from roomsync.audio.capture_drain import EventPacketDrain
    from roomsync.audio.acquisition import MetadataMonitor
    from roomsync.audio.loopback import process_snapshot, select_cider_tree
    from roomsync.audio.continuity import ProcessQpcContinuity
    from roomsync.engine.cache import TrackIdentity
    from roomsync.engine.choreography import CiderTimelineClock
    from roomsync.audio.loopback import memory

    if Path(output).exists() or not (0 < max_wait <= 600 and 0 < deadline <= 900):
        raise ValueError("fresh_output_and_bounded_deadlines_required")
    pcm_frames(primary_span)
    path, bundle = discover_bundle("experimental_cache/approximate-v1")
    live_identity = observed_identity(bundle["identity"], observed_duration_ms)
    spans = [150, 200, 300, 600] if development else sorted(set([primary_span, 600]))
    candidates = {span: Candidate(span) for span in spans}
    result = dict(
        experiment="fast-content-lock",
        development=development,
        primary_span=primary_span,
        policy=POLICY,
        original_policy=BASE_POLICY,
        reference=validate_prior_evidence(path, bundle, "reports/cache_evidence.json"),
        expected_live_identity=live_identity,
        explicit_duration_metadata_difference_ms=live_identity["duration_ms"] - bundle["identity"]["duration_ms"],
        qpc_domain=qpc_domain_evidence(),
        observations=[],
        source_events=[],
        held_out=[],
        probes=[],
        terminal=None,
        failure=None,
        production_integration=False,
        pcm_saved=False,
        source_hashes={
            name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
            for name in ("roomsync/audio/fast_sync.py", "roomsync/audio/content_sync.py")
        },
    )
    root, _ = select_cider_tree(process_snapshot())
    metadata, events = MetadataMonitor(), LivePlaybackEvents()
    capture = validator = first = selected = None
    ring = deque()
    retained_start = frames = peak_frames = 0
    clock_rows = deque(maxlen=200)
    clock = CiderTimelineClock()
    guard = TimingGuard(live_identity)
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fast-fingerprint")
    jobs = {}
    max_jobs = 0
    held_start = 20 * RATE
    held_pending = False
    # A few early/quiet, verse, chorus and closely spaced phrase probes. These
    # are development diagnostics, never origin-fitting observations.
    probe_starts = [4.0, 12.0, 23.0, 35.9, 60.0, 72.8, 95.0, 120.0, 141.0, 168.0, 191.0, 202.0]
    probes = deque((round(start * RATE), span) for start in probe_starts for span in spans) if development else deque()
    adapter = replay = winner = None
    started, cpu_start = time.perf_counter(), time.process_time()
    last_status = started
    print(
        "ARMED FAST SYNC " + json.dumps(dict(development=development, spans=spans, identity=live_identity)), flush=True
    )

    def submit(kind, span, start):
        nonlocal max_jobs
        support = pcm_frames(span)
        signal = extract(ring, retained_start, start, support)
        qpc = first + start / RATE
        midpoint = qpc + support / RATE / 2
        raw, age = clock_at(clock_rows, midpoint)
        if raw is None:
            raise RuntimeError("no_fresh_midpoint_clock")
        submitted = time.perf_counter()

        def calculate():
            began, cpu = time.perf_counter(), time.process_time()
            row = short_match(bundle["fingerprint"], signal, raw - support / RATE / 2, span)
            row.update(
                kind=kind,
                start_frame=start,
                query_start_qpc_s=qpc,
                query_end_qpc_s=qpc + support / RATE,
                query_midpoint_qpc_s=midpoint,
                uncorrected_midpoint_s=raw,
                midpoint_clock_extrapolation_s=age,
                submitted_perf_s=submitted,
                worker_started_perf_s=began,
                worker_queue_delay_s=began - submitted,
                completion_perf_s=time.perf_counter(),
                matching_process_cpu_s=time.process_time() - cpu,
            )
            if row["accepted"]:
                row["observed_content_origin_qpc_s"] = qpc - row["reference_start_s"]
                row["uncorrected_minus_content_s"] = raw - row["reference_start_s"] - support / RATE / 2
            return row

        future = worker.submit(calculate)
        jobs[future] = (kind, span)
        max_jobs = max(max_jobs, len(jobs))

    try:
        events.start()
        metadata.start()
        while True:
            now = time.perf_counter()
            if now - started > deadline or (selected is None and now - started > max_wait):
                raise RuntimeError("bounded_deadline")
            if events.failure:
                raise RuntimeError("event_stream_failure:" + events.failure)
            if metadata.overflow:
                raise RuntimeError("metadata_queue_overflow")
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
                    result["source_events"].append(dict(type=kind, data=safe, received_perf_s=received))
                    if selected is not None:
                        raise RuntimeError("source_or_transition_event:" + kind)
            while not metadata.items.empty():
                obs = metadata.items.get_nowait()
                ident = TrackIdentity.from_track(obs.track)
                if selected is None:
                    if (
                        ident is None
                        or asdict(ident) != live_identity
                        or not obs.track.is_playing()
                        or obs.track.current_time_s is None
                        or not 0 <= obs.track.current_time_s <= 0.05
                    ):
                        continue
                    selected = obs.received
                    result["selection"] = dict(
                        requested_perf_s=obs.requested,
                        received_perf_s=selected,
                        reported_position_s=obs.track.current_time_s,
                        identity=asdict(ident),
                    )
                    capture = EventPacketDrain(root)
                    capture.start()
                    print("SELECTED fresh exact-catalog start; capturing bounded RAM.", flush=True)
                problem = guard.observe(obs)
                if problem:
                    result["terminal"] = problem
                    result["terminal_observation"] = dict(
                        requested_perf_s=obs.requested,
                        received_perf_s=obs.received,
                        identity=asdict(ident) if ident else None,
                        state=obs.track.state if obs.track else None,
                        position_s=obs.track.current_time_s if obs.track else None,
                        rate=obs.rate,
                        error=obs.error,
                    )
                    if adapter:
                        adapter.revoked = True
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
                clock_rows.append(row)
            if result["terminal"]:
                break
            if selected is not None:
                if time.perf_counter() - guard.last_received > 0.5:
                    raise RuntimeError("metadata_stale")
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
                        first = packet.qpc_100ns / 1e7
                    validator.accept(packet)
                    ring.append(packet)
                    frames += len(packet.samples)
                    while frames - retained_start - len(ring[0].samples) >= 12 * RATE:
                        retained_start += len(ring.popleft().samples)
                    peak_frames = max(peak_frames, frames - retained_start)
                for future in list(jobs):
                    if not future.done():
                        continue
                    kind, span = jobs.pop(future)
                    row = future.result()
                    consumed = time.perf_counter()
                    row["result_consumed_perf_s"] = consumed
                    row["result_delivery_delay_s"] = consumed - row["completion_perf_s"]
                    if kind == "training":
                        candidate = candidates[span]
                        candidate.consider(row, consumed)
                        if candidate.lock.origin is not None and "lock_reported" not in candidate.__dict__:
                            candidate.lock_reported = True
                            print(
                                "CANDIDATE LOCK "
                                + json.dumps(
                                    dict(
                                        span=span,
                                        time_from_selection_s=consumed - selected,
                                        origin_range_s=float(
                                            np.ptp(
                                                [r["observed_content_origin_qpc_s"] for r in candidate.lock.training]
                                            )
                                        ),
                                    )
                                ),
                                flush=True,
                            )
                            if not development and winner is None:
                                winner = candidate
                                result["lock"] = dict(
                                    span_words=span,
                                    origin_qpc_s=winner.lock.origin,
                                    acquired_perf_s=consumed,
                                    time_from_selection_s=consumed - selected,
                                    time_from_first_sample_s=consumed - first,
                                    corrected_minus_cider_at_lock_s=consumed
                                    - winner.lock.origin
                                    - clock.current_time(now_perf=consumed),
                                    fallback_used=span != primary_span,
                                    correction_held_constant=True,
                                )
                                if mock:
                                    raise RuntimeError("mock replay harness was archived to private tooling")
                    elif kind == "held_out":
                        held_pending = False
                        result["held_out"].append(row)
                        if winner:
                            winner.lock.consider(row, consumed)
                            if not row["accepted"]:
                                winner.lock.revoked = "held_out_rejected:" + str(row["reason"])
                            if winner.lock.revoked:
                                raise RuntimeError(winner.lock.revoked)
                        print(
                            "HELD OUT "
                            + json.dumps(
                                {
                                    k: row.get(k)
                                    for k in (
                                        "accepted",
                                        "reason",
                                        "reference_start_s",
                                        "corrected_minus_content_s",
                                        "processing_wall_s",
                                    )
                                }
                            ),
                            flush=True,
                        )
                    else:
                        result["probes"].append(row)
                    if replay and replay.failure:
                        raise RuntimeError("mock_failure:" + replay.failure)
                # Lock requests have priority; one outstanding job per strategy.
                for span, candidate in candidates.items():
                    if len(jobs) >= 4:
                        break
                    if (
                        (winner is None or development)
                        and candidate.eligible()
                        and frames >= candidate.next_start + pcm_frames(span)
                    ):
                        submit("training", span, candidate.next_start)
                        candidate.pending = True
                if not development and winner:
                    held_start = independent_validation_start(held_start, winner.lock.training)
                if (
                    not held_pending
                    and frames >= held_start + pcm_frames(600)
                    and len(jobs) < 4
                    and (development or winner is not None)
                ):
                    if len(result["held_out"]) >= 20:
                        raise RuntimeError("held_out_bound")
                    submit("held_out", 600, held_start)
                    held_pending = True
                    held_start += 12 * RATE
                if probes and len(jobs) < 4 and not any(kind == "probe" for kind, span in jobs.values()):
                    start, span = probes[0]
                    if frames >= start + pcm_frames(span):
                        probes.popleft()
                        submit("probe", span, start)
            if now - last_status > 15:
                print(
                    "STATUS "
                    + json.dumps(
                        dict(
                            selected=selected is not None,
                            locked=[s for s, c in candidates.items() if c.lock.origin is not None],
                            held_out=len(result["held_out"]),
                            jobs=len(jobs),
                        )
                    ),
                    flush=True,
                )
                last_status = now
            time.sleep(0.003)
    except Exception as exc:
        result["failure"] = getattr(exc, "code", str(exc))
    finally:
        if adapter:
            adapter.revoked = True
        if replay:
            replay.stop()
            result["mock_replay"] = replay.evidence()
        if capture:
            capture.stop()
            result["native_drain"] = capture.evidence()
        for future in jobs:
            future.cancel()
        worker.shutdown(wait=True, cancel_futures=True)
        result["matching_worker_joined"] = True
        result["metadata_joined"] = metadata.stop() if metadata.thread.ident is not None else True
        result["events_joined"] = events.stop() if events.thread.ident is not None else True
        result["event_worker_failure"] = events.failure
        result["metadata_overflow"] = metadata.overflow
        result["continuity"] = validator.evidence() if validator else None
        result["revocation"] = result["failure"] or result["terminal"]
        result["candidates"] = {
            str(s): candidate_evidence(c, result["held_out"], first, selected) for s, c in candidates.items()
        }
        if winner:
            result["winning_span"] = winner.span
        result["resources"] = dict(
            wall_s=time.perf_counter() - started,
            cpu_s=time.process_time() - cpu_start,
            peak_rolling_pcm_bytes=peak_frames * 4,
            max_outstanding_match_jobs=max_jobs,
            match_workers=1,
            process_memory=memory(),
        )
        ring.clear()
        jobs.clear()
        result["pcm_released"] = True
        with Path(output).open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
    print(
        "RESULT "
        + json.dumps(
            dict(
                failure=result["failure"],
                terminal=result["terminal"],
                lock=result.get("lock"),
                candidates={
                    s: {k: v for k, v in c.items() if k in ("time_from_selection_s", "corrected", "rejected")}
                    for s, c in result["candidates"].items()
                },
            )
        ),
        flush=True,
    )
    return result


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accept-approximate-timing", action="store_true", required=True)
    parser.add_argument("--development", action="store_true")
    parser.add_argument("--primary-span", type=int, choices=[150, 200, 300, 600], default=200)
    parser.add_argument("--observed-duration-ms", type=int)
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--max-wait", type=float, default=600)
    parser.add_argument("--deadline", type=float, default=600)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(
        args.output,
        development=args.development,
        primary_span=args.primary_span,
        observed_duration_ms=args.observed_duration_ms,
        mock=args.mock,
        max_wait=args.max_wait,
        deadline=args.deadline,
    )
    return int(bool(result["failure"]))


if __name__ == "__main__":
    raise SystemExit(main())
