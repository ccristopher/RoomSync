"""Packet-driven acquisition; sample indices, not polling iterations, make frames."""

from __future__ import annotations

import math
import time

from roomsync.audio.capture import AudioPacket, AudioFeatureExtractor


class SampleTimeline:
    def __init__(self, profile, origin_perf, on_frame, on_reset=None, start_song_s=0.0):
        self.profile = profile
        self.origin = origin_perf
        self.on_frame = on_frame
        self.on_reset = on_reset or (lambda: None)
        self.sr = profile.sample_rate_hz
        self.last_device_end = None
        self.last_qpc_end = None
        self.device_anchor = None
        self.song_anchor = None
        self.pending_idx = None
        self.pending = []
        self.next_sample = None
        self.observed_end = max(0, min(len(profile.times), int(start_song_s / profile.time_step_s)))

    def error(self, message):
        errors = self.profile.integrity.setdefault("errors", [])
        if message not in errors:
            errors.append(message)

    def observe_until(self, song_s):
        p = self.profile
        end = max(0, min(len(p.observed), math.ceil(song_s / p.time_step_s)))
        # Watermark advances once; never scan the full song on every packet.
        start = getattr(self, "observed_end", 0)
        for i in range(start, end):
            p.observed[i] = True
        self.observed_end = max(start, end)

    def ingest(self, packet):
        p, sr = self.profile, self.sr
        if not packet.samples:
            return
        if not math.isfinite(packet.qpc_s) or packet.flags & 4:
            self.error("WASAPI timestamp error: packet discarded; recapture uninterrupted.")
            self.pending.clear()
            self.next_sample = None
            self.on_reset()
            return
        if self.last_device_end is not None:
            delta = packet.device_position - self.last_device_end
            if delta < 0:
                self.error("Duplicate or backward device timestamp: packet discarded.")
                return
            if delta or packet.flags & 1:
                self.error("WASAPI discontinuity or missing device samples; recapture uninterrupted.")
                self.pending.clear()
                self.next_sample = None
                self.on_reset()
            expected_qpc = self.last_qpc_end + delta / sr
            if abs(packet.qpc_s - expected_qpc) > 0.002:
                self.error("Device and QPC timestamps disagree by more than 2 ms.")
                self.pending.clear()
                self.next_sample = None
                self.on_reset()
                return
        if self.device_anchor is None:
            self.device_anchor = packet.device_position
            self.song_anchor = round((packet.qpc_s - self.origin) * sr)
        start = self.song_anchor + packet.device_position - self.device_anchor
        self.last_device_end = packet.device_position + len(packet.samples)
        self.last_qpc_end = packet.qpc_s + len(packet.samples) / sr
        end = start + len(packet.samples)
        alignment = p.integrity.setdefault("alignment", {})
        alignment.setdefault("first_packet_qpc_s", packet.qpc_s)
        alignment["last_packet_end_qpc_s"] = packet.qpc_s + len(packet.samples) / sr
        alignment["last_acquired_song_s"] = end / sr
        self.observe_until(end / sr)
        p.integrity["packets"] = p.integrity.get("packets", 0) + 1
        p.integrity["discarded_preroll_samples"] = p.integrity.get("discarded_preroll_samples", 0) + max(
            0, min(len(packet.samples), -start)
        )
        song_end = round(p.duration_s * sr)
        p.integrity["discarded_trailing_samples"] = p.integrity.get("discarded_trailing_samples", 0) + max(
            0, end - max(start, song_end)
        )
        # Only a single unfinished bin is retained in memory.
        left, right = max(0, start), min(end, song_end)
        while left < right:
            idx = min(len(p.times) - 1, int((left / sr + 1e-9) / p.time_step_s))
            bin_start = round(idx * p.time_step_s * sr)
            bin_end = min(song_end, round((idx + 1) * p.time_step_s * sr))
            take_end = min(right, bin_end)
            if self.pending_idx != idx or self.next_sample != left:
                self.pending = []
                self.pending_idx = idx
            self.pending.extend(packet.samples[left - start : take_end - start])
            self.next_sample = take_end
            if take_end == bin_end:
                if len(self.pending) == bin_end - bin_start and not p.valid[idx]:
                    self.on_frame(idx, self.pending)
                self.pending = []
            left = take_end


def process_step(recorder, track=None, mono_samples=None, now_perf=None):
    """Injected samples are a test packet starting at now_perf, never padded."""
    now = time.perf_counter() if now_perf is None else now_perf
    packets = []
    if mono_samples is not None:
        device = getattr(recorder, "_injected_device", 0)
        packets = [AudioPacket(mono_samples, device, now)] if mono_samples else []
        recorder._injected_device = device + len(mono_samples)
    elif recorder.wasapi and recorder.wasapi.is_active:
        try:
            while True:
                packet = recorder.wasapi.read_timed_packet()
                if packet is None:
                    break
                packets.append(packet)
        except Exception as exc:
            if recorder.current_profile:
                recorder.current_profile.integrity.setdefault("errors", []).append(str(exc))
            raise
    if track is None or track.current_time_s is None:
        if recorder.current_profile:
            recorder.current_profile.integrity.setdefault("errors", []).append(
                "Playback metadata unavailable; queued audio discarded."
            )
        recorder._sample_timeline = None
        return None
    previous = recorder.current_profile
    changed = track.identifier != recorder._last_track_identifier
    clock = recorder.extrapolator.update(
        track_id=track.identifier,
        state=track.state,
        reported_pos_s=track.current_time_s,
        duration_s=(track.duration_ms or 0) / 1000,
        title=track.title,
        artist=track.artist,
        album=track.album,
        now_perf=now,
    )
    if changed:
        recorder._handle_track_change(track)
        recorder._sample_timeline = None
        recorder._capture_state = None
        recorder._startup_packets = []
        recorder.current_profile.version = "2.0"
        recorder.current_profile.integrity = {
            "source": "wasapi",
            "track_id": track.track_id,
            "catalog_duration_s": (track.duration_ms or 0) / 1000,
            "alignment": {
                "method": "packet QPC + fixed Cider position anchor",
                "cider_tick_uncertainty_s": 1.0,
                "physical_alignment": "unverified",
            },
            "errors": [],
        }
        if previous is not None:
            # Boundary packet contents may include either track. Never attribute them.
            packets = []
    p = recorder.current_profile
    if p is None or p.duration_s <= 0:
        return clock
    info = p.integrity
    if (track.title, track.artist, track.album) != (p.title, p.artist, p.album):
        info.setdefault("errors", []).append("Track identity metadata changed during capture.")
        packets = []
    if abs((track.duration_ms or 0) / 1000 - p.duration_s) > 0.001:
        info.setdefault("errors", []).append("Catalog duration changed during capture.")
        packets = []
    state = getattr(recorder, "_capture_state", None)
    mapper = getattr(recorder, "_sample_timeline", None)
    info["last_playback_observation"] = dict(state=track.state, position_s=track.current_time_s, perf_s=now)
    history_seconds = getattr(recorder, "_startup_history_seconds", 0)
    if not track.is_playing():
        if state == "playing" and mapper is not None and track.current_time_s >= p.duration_s - 0.001:
            # The player has reported the catalog endpoint. Drain acquired packets
            # before classifying this as an interruption; mapper clips the tail.
            for packet in packets:
                mapper.ingest(packet)
            if all(p.valid):
                info["completion_reason"] = "catalog endpoint observed; queued audio drained"
                recorder._capture_state = track.state
                return clock
        if history_seconds and state != "playing" and track.current_time_s <= 0.01:
            history = getattr(recorder, "_startup_packets", []) + packets
            recorder._startup_packets = [
                packet
                for packet in history
                if packet.qpc_s + len(packet.samples) / p.sample_rate_hz > now - history_seconds
            ]
        if state == "playing":
            info.setdefault("errors", []).append("Playback interrupted by pause/stop.")
        recorder._capture_state = track.state
        recorder._sample_timeline = None
        if recorder.feature_extractor:
            recorder.feature_extractor.reset()
        return clock
    if clock.is_seek:
        info.setdefault("errors", []).append("Playback seek/restart interrupted the acquisition timeline.")
        mapper = None
        packets = []
    if mapper is None:
        if recorder.feature_extractor:
            recorder.feature_extractor.reset()
        if recorder.feature_extractor is None and hasattr(recorder, "n_fft"):
            from roomsync.audio.rich_feature_recorder import RichAudioFeatureExtractor

            recorder.feature_extractor = RichAudioFeatureExtractor(p.sample_rate_hz, recorder.n_fft, recorder.n_mels)
        elif recorder.feature_extractor is None:
            recorder.feature_extractor = AudioFeatureExtractor(p.sample_rate_hz)

        def on_frame(idx, samples):
            if getattr(recorder, "_frame_observer", None):
                recorder._frame_observer(idx, samples)
            # Rich FFT context is real acquired audio only; no stale-window emissions.
            if hasattr(recorder, "_ring_buffer"):
                recorder._ring_buffer.extend(samples)
                samples = list(recorder._ring_buffer)
            features = recorder.feature_extractor.process(samples)
            p.set_frame(p.times[idx], features)
            recorder._total_packets_processed += 1

        if hasattr(recorder, "_ring_buffer"):
            recorder._ring_buffer.clear()

        def reset_features():
            recorder.feature_extractor.reset()
            if hasattr(recorder, "_ring_buffer"):
                recorder._ring_buffer.clear()

        anchor_perf = getattr(recorder, "_metadata_sample_perf", now)
        mapper = SampleTimeline(
            p, anchor_perf - track.current_time_s, on_frame, reset_features, start_song_s=track.current_time_s
        )
        recorder._sample_timeline = mapper
        info["alignment"]["anchor_perf_s"] = anchor_perf
        info["alignment"]["anchor_song_s"] = track.current_time_s
        startup = getattr(recorder, "_startup_packets", [])
        recorder._startup_packets = []
        if startup and history_seconds and state != "playing":
            # Only the armed initial start can use retained packets. The fixed
            # metadata/QPC origin clips real pre-roll; no samples are synthesized.
            packets = startup + packets
        elif state is not None:
            # Exclude queued pre-resume samples and mixed transition packets.
            packets = [packet for packet in packets if packet.qpc_s + len(packet.samples) / p.sample_rate_hz > now]
    elif abs(track.current_time_s - (now - mapper.origin)) > 1.5:
        mapper.error("Cider position disagrees with fixed sample timeline by more than 1.5s.")
        packets = []
    recorder._capture_state = "playing"
    for packet in packets:
        mapper.ingest(packet)
    mapper.observe_until(now - mapper.origin)
    return clock
