"""one-track RAM-only boundary experiment. Never controls Cider or generates.

The retained window includes explicitly ambiguous neighboring audio. It is NOT a
certified song waveform, and no caller may save it or promote it to a profile.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import queue
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from roomsync.audio.cider import CiderClient
from roomsync.audio.continuity import TICKS_PER_SECOND, ProcessContinuityError, ProcessQpcCapture, ProcessQpcContinuity
from roomsync.audio.loopback import process_snapshot, select_cider_tree
from roomsync.engine.cache import TrackIdentity
from roomsync.engine.choreography import CiderTimelineClock

MAX_SONG_DURATION_S = 480
MAX_SONG_S = float(MAX_SONG_DURATION_S)


@dataclass(frozen=True)
class Observation:
    requested: float
    received: float
    track: object
    alternate_position_s: object = None
    rate: object = 1
    error: str | None = None


class MetadataMonitor:
    """One bounded worker, one request at a time, bounded queue and join."""

    def __init__(self, client=None, interval=0.1, *, urlopen=None):
        self.client = client or CiderClient(timeout=0.5)
        self._urlopen = urlopen if urlopen is not None else getattr(self.client, "_urlopen", None)
        self.interval = interval
        self.stop_event = threading.Event()
        self.items = queue.Queue(maxsize=16)
        self.overflow = False
        self._active_conn = None
        self.thread = threading.Thread(target=self._run, name="acquisition-metadata", daemon=True)

    def _probe_port_open(self) -> bool:
        """Fast 150ms TCP reachability check so a closed Cider never stalls HTTP polls."""
        if self._urlopen is not None or not getattr(self.client, "probe_readiness", True):
            return True
        parsed = urllib.parse.urlsplit(self.client.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=0.15):
                return True
        except OSError:
            return False

    def _fetch_playback_bytes(self, conn_box: list, req_timeout: float) -> bytes:
        """Read GET /api/v2/playback using an injected transport or persistent HTTP/1.1 connection."""
        if self._urlopen is not None:
            with self._urlopen(self.client._build_request("/api/v2/playback"), timeout=req_timeout) as response:
                return response.read(1024 * 1024 + 1)

        parsed = urllib.parse.urlsplit(self.client.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        headers = {
            "User-Agent": "RoomSync/1.0",
            "Accept": "application/json",
            "Connection": "keep-alive",
        }
        tok = getattr(self.client, "_token", None)
        if tok:
            headers["apptoken"] = tok

        for attempt in range(2):
            conn = conn_box[0]
            if conn is None:
                conn = cls(host, port, timeout=req_timeout)
                conn_box[0] = conn
                self._active_conn = conn
            else:
                conn.timeout = req_timeout
                if conn.sock is not None:
                    conn.sock.settimeout(req_timeout)
            try:
                conn.request("GET", "/api/v2/playback", headers=headers)
                resp = conn.getresponse()
                body = resp.read(1024 * 1024 + 1)
                if resp.status >= 400:
                    raise urllib.error.HTTPError(
                        f"{self.client.base_url}/api/v2/playback",
                        resp.status,
                        resp.reason,
                        resp.headers,
                        None,
                    )
                return body
            except (
                http.client.RemoteDisconnected,
                http.client.CannotSendRequest,
                http.client.ResponseNotReady,
                ConnectionResetError,
                BrokenPipeError,
            ):
                try:
                    conn.close()
                except Exception:
                    pass
                conn_box[0] = None
                self._active_conn = None
                if attempt == 0:
                    if not self._probe_port_open():
                        raise ConnectionRefusedError("Cider port closed after keep-alive reset")
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                conn_box[0] = None
                self._active_conn = None
                raise
        raise TimeoutError("Cider playback request failed")

    def _set_active_conn(self, conn):
        self._active_conn = conn

    def _run(self):
        was_connected = False
        rpc_ready = False
        consecutive_timeouts = 0
        conn_box: list = [None]
        try:
            while not self.stop_event.is_set():
                started = time.perf_counter()
                probe_readiness = self._urlopen is None and getattr(self.client, "probe_readiness", True)
                if not was_connected and not self._probe_port_open():
                    rpc_ready = False
                    item = Observation(started, time.perf_counter(), None, error="URLError")
                    try:
                        self.items.put_nowait(item)
                    except queue.Full:
                        self.overflow = True
                    self.stop_event.wait(max(0, self.interval - (time.perf_counter() - started)))
                    continue
                if probe_readiness and not rpc_ready and hasattr(self.client, "probe_rpc_ready"):
                    ready, probe_status = self.client.probe_rpc_ready(timeout=0.35, on_conn=self._set_active_conn)
                    if not ready:
                        err_name = "HTTPError" if probe_status == 403 else "URLError"
                        item = Observation(started, time.perf_counter(), None, error=err_name)
                        try:
                            self.items.put_nowait(item)
                        except queue.Full:
                            self.overflow = True
                        self.stop_event.wait(0.5 if probe_status == 403 else 0.15)
                        continue
                    rpc_ready = True
                # Once RPC readiness is verified, /api/v2/playback answers in ~1-5 ms.
                req_timeout = 1.0 if was_connected else 2.5
                try:
                    body = self._fetch_playback_bytes(conn_box, req_timeout)
                    if len(body) > 1024 * 1024:
                        raise ValueError("Metadata exceeds byte bound.")
                    payload = json.loads(body)
                    data = payload.get("data") or {}
                    track = self.client._parse_playback_payload(payload)
                    other = (data.get("nowPlaying") or {}).get("currentPlaybackTime")
                    rate = data.get("rate") if "rate" in data else 1
                    was_connected = True
                    rpc_ready = True
                    consecutive_timeouts = 0
                    item = Observation(started, time.perf_counter(), track, other, rate)
                except Exception as exc:
                    err_name = type(exc).__name__
                    # On a single transient TimeoutError while Cider was already connected,
                    # retry once immediately instead of tearing down an active concert/recording.
                    # On any subsequent TimeoutError (or non-timeout error), mark disconnected and
                    # rpc_ready=False so the non-poisoning v1 RPC gate re-engages on Cider reopen.
                    if (
                        was_connected
                        and isinstance(exc, TimeoutError)
                        and consecutive_timeouts == 0
                        and self._probe_port_open()
                    ):
                        consecutive_timeouts += 1
                        self.stop_event.wait(0.05)
                        continue
                    was_connected = False
                    rpc_ready = False
                    consecutive_timeouts += 1
                    # Auto-refresh Cider API token if Cider created/updated one after launch.
                    if getattr(exc, "code", None) == 403:
                        self.client.refresh_grants()
                    item = Observation(started, time.perf_counter(), None, error=err_name)
                    try:
                        self.items.put_nowait(item)
                    except queue.Full:
                        self.overflow = True
                    if isinstance(exc, TimeoutError):
                        self.stop_event.wait(0.25)
                    else:
                        self.stop_event.wait(max(0, self.interval - (time.perf_counter() - started)))
                    continue
                try:
                    self.items.put_nowait(item)
                except queue.Full:
                    self.overflow = True
                self.stop_event.wait(max(0, self.interval - (time.perf_counter() - started)))
        finally:
            self._active_conn = None
            if conn_box[0] is not None:
                try:
                    conn_box[0].close()
                except Exception:
                    pass

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        conn = self._active_conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self.thread.join(timeout=2)
        return not self.thread.is_alive()


class AcquisitionExperiment:
    def __init__(self, pre_roll_s=3.0, post_roll_s=2.0, max_song_s=MAX_SONG_S, pcm_limit_bytes=96 * 1024 * 1024):
        self.pre_roll_s = pre_roll_s
        self.post_roll_s = post_roll_s
        self.max_song_s = max_song_s
        self.pcm_limit_bytes = pcm_limit_bytes
        self.window = deque()
        self.pcm_bytes = 0
        self.peak_pcm_bytes = 0
        self.packet_limit = 60000
        self.validator = None
        self.clock = CiderTimelineClock()
        self.observations = []
        self.events = []
        self.previous = None
        self.identity = None
        self.start_pair = None
        self.end_pair = None
        self.failure = None
        self.terminal = None
        self.done = False
        self.end_deadline = None
        self.start_received = None
        self.last_received = None
        self.packet_count = 0

    def fail(self, reason):
        if self.failure is None:
            self.failure = reason
        self.done = True

    def disqualifying_seek(self, state, previous_position, position, received):
        """Original observer policy; experimental subclasses may differ."""
        return state.is_seek or (isinstance(previous_position, (int, float)) and position < previous_position - 0.1)

    def ingest(self, packet):
        if self.done:
            return
        if self.validator is None:
            self.validator = ProcessQpcContinuity(packet.source)
        try:
            span = self.validator.accept(packet)
        except ProcessContinuityError as exc:
            self.events.append(
                dict(
                    kind="rejected_packet",
                    qpc_100ns=packet.qpc_100ns,
                    frames=len(packet.samples),
                    flags=packet.flags,
                    reason=exc.code,
                    previous_qpc_100ns=self.validator.last_qpc,
                    previous_frames=self.validator.last_frames,
                )
            )
            self.fail(exc.code)
            return
        size = len(packet.samples) * packet.samples.itemsize
        if self.identity is None:
            cutoff = packet.qpc_100ns - self.pre_roll_s * TICKS_PER_SECOND
            while (
                self.window
                and self.window[0][1].qpc_100ns + len(self.window[0][1].samples) * TICKS_PER_SECOND / 48000 < cutoff
            ):
                _, old = self.window.popleft()
                self.pcm_bytes -= len(old.samples) * old.samples.itemsize
        if self.pcm_bytes + size > self.pcm_limit_bytes:
            self.fail("pcm_memory_bound_exceeded")
            return
        if len(self.window) >= self.packet_limit:
            self.fail("packet_object_bound_exceeded")
            return
        self.window.append((span.stream_frame_offset, packet))
        self.pcm_bytes += size
        self.peak_pcm_bytes = max(self.peak_pcm_bytes, self.pcm_bytes)
        self.packet_count += 1

    def observe(self, observation):
        if self.done:
            return
        if len(self.observations) >= 12000:
            self.fail("metadata_observation_bound_exceeded")
            return
        if (
            not all(
                isinstance(v, (int, float)) and math.isfinite(v) for v in (observation.requested, observation.received)
            )
            or observation.received < observation.requested
        ):
            self.fail("invalid_metadata_receipt_times")
            return
        track = observation.track
        identity = TrackIdentity.from_track(track)
        position = getattr(track, "current_time_s", None)
        valid = (
            identity is not None
            and isinstance(position, (int, float))
            and math.isfinite(position)
            and 0 <= position <= identity.duration_ms / 1000 + 1
        )
        row = dict(
            requested_perf_s=observation.requested,
            received_perf_s=observation.received,
            identity=asdict(identity) if identity else None,
            position_s=position if valid else None,
            reported_position_raw_s=position
            if isinstance(position, (int, float)) and math.isfinite(position)
            else None,
            alternate_position_s=observation.alternate_position_s
            if isinstance(observation.alternate_position_s, (int, float))
            and math.isfinite(observation.alternate_position_s)
            else None,
            state=getattr(track, "state", None),
            rate=observation.rate
            if isinstance(observation.rate, (int, float)) and math.isfinite(observation.rate)
            else None,
            error=observation.error,
        )
        self.observations.append(row)
        previous = self.previous
        self.last_received = observation.received
        if not valid or observation.error:
            if self.identity:
                self.fail("metadata_missing_or_invalid")
            self.previous = observation
            return
        if observation.rate != 1:
            self.fail("playback_rate_not_one")
            return
        state = self.clock.update_from_track(track, now_perf=observation.received)
        row["clock_position_s"] = self.clock.current_time(now_perf=observation.received)
        row["clock_seek"] = state.is_seek
        prev_identity = TrackIdentity.from_track(previous.track) if previous else None
        prev_position = getattr(previous.track, "current_time_s", None) if previous else None
        if self.identity is None:
            changed = previous is not None and identity != prev_identity
            armed_zero = (
                previous is not None
                and prev_identity == identity
                and previous.track is not None
                and not previous.track.is_playing()
                and isinstance(prev_position, (int, float))
                and prev_position <= 0.01
            )
            replay = (
                previous is not None
                and prev_identity == identity
                and isinstance(prev_position, (int, float))
                and prev_position > identity.duration_ms / 1000 - 2.5
                and position < 1.25
            )
            if track.is_playing() and (changed or armed_zero or replay):
                self.identity = identity
                self.start_pair = (previous, observation)
                self.start_received = observation.received
                self.events.append(
                    dict(
                        kind="candidate_selected",
                        identity=asdict(identity),
                        observed_start="track-change" if changed else "armed-zero" if armed_zero else "near-end-replay",
                        first_reported_position_s=position,
                        received_perf_s=observation.received,
                    )
                )
                if position > 1.25:
                    self.fail("candidate_first_observed_midway")
                elif identity.duration_ms / 1000 > self.max_song_s:
                    self.fail("catalog_duration_exceeds_bound")
                elif not self.window:
                    self.fail("no_audio_preroll")
        elif self.end_pair is None:
            if identity != self.identity:
                if identity.track_id == self.identity.track_id:
                    self.fail("recording_metadata_changed")
                elif prev_position is None or prev_position < self.identity.duration_ms / 1000 - 2.5:
                    self.fail("early_track_change_or_skip")
                else:
                    self.end_pair = (previous, observation)
                    self.terminal = "near-end-track-change"
            elif not track.is_playing():
                if position >= self.identity.duration_ms / 1000 - 0.01:
                    self.end_pair = (previous, observation)
                    self.terminal = "reported-catalog-end"
                else:
                    self.fail("pause_or_stop_before_end")
            elif self.disqualifying_seek(state, prev_position, position, observation.received):
                self.fail("seek_or_replay")
            if self.end_pair:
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

    def tick(self, now):
        if self.done:
            return
        if self.last_received is not None and now - self.last_received > 1.5:
            self.fail("metadata_stale")
            return
        if self.end_deadline is not None and now >= self.end_deadline:
            self.done = True
        if (
            self.identity
            and self.start_received is not None
            and now - self.start_received > self.identity.duration_ms / 1000 + 30
        ):
            self.fail("candidate_ending_timeout")

    @staticmethod
    def bracket(pair):
        if not pair:
            return None
        before, after = pair
        return dict(
            lower_perf_s=before.requested,
            upper_perf_s=after.received,
            width_s=after.received - before.requested,
            meaning="HTTP observation bracket only; source metadata age and PCM offset are unknown",
        )

    def report(self):
        rows = [
            r
            for r in self.observations
            if self.identity
            and r["identity"] == asdict(self.identity)
            and r["state"] == "playing"
            and self.start_received is not None
            and r["received_perf_s"] >= self.start_received
        ]
        changed = []
        for row in rows:
            if not changed or row["position_s"] != changed[-1]["position_s"]:
                changed.append(row)
        origins = [r["received_perf_s"] - r["position_s"] for r in changed if r["position_s"] is not None]
        update_intervals = [b["received_perf_s"] - a["received_perf_s"] for a, b in zip(changed, changed[1:])]
        frames = sum(len(p.samples) for _, p in self.window)
        first = self.window[0][1] if self.window else None
        last = self.window[-1][1] if self.window else None
        duration = (
            (last.qpc_100ns + len(last.samples) * TICKS_PER_SECOND / 48000 - first.qpc_100ns) / TICKS_PER_SECOND
            if first
            else 0
        )
        fingerprint = hashlib.sha256()
        for _, packet in self.window:
            fingerprint.update(memoryview(packet.samples).cast("B"))
        catalog_s = self.identity.duration_ms / 1000 if self.identity else None
        plausible = bool(self.identity and self.end_pair and not self.failure and duration >= catalog_s)
        verdict = "B_PARTIAL" if plausible else "C_NO_GO"
        return dict(
            experiment="milestone18.2-supervised",
            decision=verdict,
            identity=asdict(self.identity) if self.identity else None,
            failure=self.failure,
            terminal_event=self.terminal,
            levels=dict(
                continuous_packet_delivery=bool(
                    self.validator and not self.validator.failure and self.validator.packets
                ),
                plausible_complete_length_candidate=plausible,
                independently_certified_complete_song=False,
            ),
            automatic_acquisition_approved=False,
            automatic_generation_enabled=False,
            source_mode="User-selected Cider Capturable / 0.0 dB; no per-sample mode attestation",
            continuity=self.validator.evidence() if self.validator else None,
            capture_window=dict(
                frames=frames,
                duration_s=duration,
                catalog_duration_s=catalog_s,
                first_qpc_100ns=first.qpc_100ns if first else None,
                end_qpc_100ns=last.qpc_100ns + round(len(last.samples) * TICKS_PER_SECOND / 48000) if last else None,
                pcm_sha256_float32=fingerprint.hexdigest() if first else None,
                fingerprint_scope="untrimmed RAM capture window including ambiguous neighboring audio; NOT recording identity",
                pcm_bytes=self.pcm_bytes,
                peak_pcm_bytes=self.peak_pcm_bytes,
                pre_roll_bound_s=self.pre_roll_s,
                post_roll_requested_s=self.post_roll_s,
            ),
            start_observation_bracket=self.bracket(self.start_pair),
            end_observation_bracket=self.bracket(self.end_pair),
            origin_evidence=dict(
                receipt_minus_position_min_s=min(origins) if origins else None,
                receipt_minus_position_max_s=max(origins) if origins else None,
                changed_positions=len(changed),
                observed_counter_update_interval_min_s=min(update_intervals) if update_intervals else None,
                observed_counter_update_interval_max_s=max(update_intervals) if update_intervals else None,
                pre_roll_covers_receipt_position_estimates=bool(
                    first and origins and first.qpc_100ns / TICKS_PER_SECOND <= min(origins)
                ),
                exact_origin_identifiable=False,
                source_age_upper_bound_s=None,
                metadata_to_pcm_offset_bound_s=None,
                warning="Receipt-position estimates are observations, not independently justified song-zero bounds.",
            ),
            observations=self.observations,
            events=self.events,
            packet_metadata=[
                dict(
                    stream_frame_offset=offset,
                    qpc_100ns=p.qpc_100ns,
                    frames=len(p.samples),
                    flags=p.flags,
                    device_position_raw=p.device_position_raw,
                    receipt_perf_s=p.receipt_perf_s,
                    rms=math.sqrt(sum(v * v for v in p.samples) / len(p.samples)),
                )
                for offset, p in self.window
            ],
        )


def run(output, max_wait_s=600.0, deadline_s=1100.0, max_song_s=480.0):
    path = Path(output)
    if path.exists():
        raise FileExistsError("Refusing to overwrite existing evidence.")
    root, _ = select_cider_tree(process_snapshot())
    capture = ProcessQpcCapture(root)
    monitor = MetadataMonitor()
    experiment = AcquisitionExperiment(max_song_s=max_song_s)
    started = time.perf_counter()
    last_status = started
    worker_stopped = True
    try:
        capture.start()
        monitor.start()
        print("ARMED: waiting for one ordinary song start/transition; no Cider control, no audio files.", flush=True)
        while not experiment.done:
            while True:
                try:
                    observation = monitor.items.get_nowait()
                except queue.Empty:
                    break
                experiment.observe(observation)
            if monitor.overflow:
                experiment.fail("metadata_worker_queue_overflow")
            while not experiment.done and (packet := capture.read_timed_packet()) is not None:
                experiment.ingest(packet)
            now = time.perf_counter()
            experiment.tick(now)
            if now - started > deadline_s:
                experiment.fail("experiment_deadline")
            if experiment.identity is None and now - started > max_wait_s:
                experiment.fail("no_song_start_before_wait_limit")
            if now - last_status >= 15:
                print(
                    json.dumps(
                        dict(
                            state="capturing-candidate" if experiment.identity else "waiting-for-song-start",
                            identity=asdict(experiment.identity) if experiment.identity else None,
                            window_s=experiment.pcm_bytes / 4 / 48000,
                            elapsed_s=round(now - started, 1),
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
        if monitor.thread.ident is not None:
            worker_stopped = monitor.stop()
        capture.stop()
    if not worker_stopped:
        experiment.fail("metadata_worker_did_not_join")
    result = experiment.report()
    result["wall_s"] = time.perf_counter() - started
    result["metadata_worker_joined"] = worker_stopped
    with path.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
    experiment.window.clear()
    experiment.pcm_bytes = 0
    print(
        json.dumps(
            dict(
                decision=result["decision"],
                identity=result["identity"],
                failure=result["failure"],
                levels=result["levels"],
                window=result["capture_window"],
            )
        ),
        flush=True,
    )
    return result


def analyze_evidence(report):
    """Timing statistics only; no fitted origin or inferred sample boundaries."""
    identity = report.get("identity")
    observations = report.get("observations", [])
    rows = [
        row
        for row in observations
        if identity and row["identity"] == identity and row["state"] == "playing" and row.get("position_s") is not None
    ]
    changed = []
    for row in rows:
        if not changed or row["position_s"] != changed[-1]["position_s"]:
            changed.append(row)
    origins = [row["received_perf_s"] - row["position_s"] for row in changed]
    all_origins = [row["received_perf_s"] - row["position_s"] for row in rows]
    intervals = [b["received_perf_s"] - a["received_perf_s"] for a, b in zip(changed, changed[1:])]
    rtts = [row["received_perf_s"] - row["requested_perf_s"] for row in observations]
    packets = report.get("packet_metadata", [])
    residuals = [
        (b["qpc_100ns"] - a["qpc_100ns"]) * 48000 - a["frames"] * TICKS_PER_SECOND for a, b in zip(packets, packets[1:])
    ]

    def distribution(values):
        ordered = sorted(values)
        return dict(min=min(ordered), median=ordered[len(ordered) // 2], max=max(ordered)) if ordered else None

    def boundary(name):
        bracket = report.get(name)
        if not bracket:
            return None
        touching = [
            row
            for row in packets
            if row["qpc_100ns"] / TICKS_PER_SECOND < bracket["upper_perf_s"]
            and (row["qpc_100ns"] / TICKS_PER_SECOND + row["frames"] / 48000) > bracket["lower_perf_s"]
        ]
        return dict(
            http_observation_bracket=bracket,
            overlapping_packets=len(touching),
            overlapping_frames=sum(row["frames"] for row in touching),
            sample_level_boundary_proven=False,
        )

    return dict(
        identity=identity,
        decision=report["decision"],
        http_rtt_s=distribution(rtts),
        position_update_intervals_s=distribution(intervals),
        playing_observations=len(rows),
        changed_position_observations=len(changed),
        duplicate_position_observations=len(rows) - len(changed),
        changed_receipt_minus_position_s=distribution(origins),
        changed_origin_estimate_spread_s=max(origins) - min(origins) if origins else None,
        all_receipt_minus_position_s=distribution(all_origins),
        actual_origin_confidence_interval=None,
        source_timestamp_available=False,
        metadata_to_pcm_offset_known=False,
        retained_qpc=dict(
            packets=len(packets),
            frames=sum(p["frames"] for p in packets),
            nonzero_raw_device_positions=sum(p["device_position_raw"] != 0 for p in packets),
            disqualifying_flags=sum(bool(p["flags"] & 5) for p in packets),
            max_adjacent_residual_100ns=max(map(abs, residuals), default=0) / 48000,
        ),
        start=boundary("start_observation_bracket"),
        end=boundary("end_observation_bracket"),
        note="Observed distributions quantify metadata variability; none is a proven audio origin bound.",
    )


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--max-wait", type=float, default=600)
    parser.add_argument("--deadline", type=float, default=1100)
    parser.add_argument("--max-song", type=float, default=480)
    parser.add_argument("--analyze", type=Path, help="Summarize existing metadata JSON; no live acquisition.")
    args = parser.parse_args()
    for name, value, maximum in (
        ("max-wait", args.max_wait, 600),
        ("deadline", args.deadline, 1100),
        ("max-song", args.max_song, 480),
    ):
        if not math.isfinite(value) or not 0 < value <= maximum:
            parser.error(f"{name} must be positive and <= {maximum}.")
    if args.analyze:
        if args.output.exists():
            raise FileExistsError("Refusing to overwrite evidence.")
        if args.analyze.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("Evidence exceeds byte bound.")
        report = json.loads(args.analyze.read_text(encoding="utf-8"))
        result = analyze_evidence(report)
        result["input_evidence_sha256"] = hashlib.sha256(args.analyze.read_bytes()).hexdigest()
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
        print(json.dumps(result, indent=2))
    else:
        run(args.output, args.max_wait, args.deadline, args.max_song)


if __name__ == "__main__":
    main()
