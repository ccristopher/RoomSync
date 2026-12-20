"""Experimental process-loopback QPC evidence, separate from endpoint validation.

No profile certification, song-origin inference, gap filling or generation.
stream_frame_offset is a logical index of validated delivered frames, NEVER a
WASAPI device position. Raw integer outputs stay attached to every PCM packet.
"""

from __future__ import annotations

import ctypes as C
import math
import re
import threading
import time
import uuid
from array import array
from dataclasses import asdict, dataclass

from roomsync.audio.loopback import ProcessLoopbackCapture

TICKS_PER_SECOND = 10_000_000
TIMING_MODE = "process-qpc-chain-v1-experimental"
SENTINEL = 0xF1E2D3C4B5A69788


class ProcessContinuityError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ProcessSource:
    capture_epoch: str
    target_pid: int
    creation_filetime_100ns: int
    sample_rate_hz: int = 48000
    channels: int = 2
    sample_format: str = "IEEE-float32-to-mono"
    timing_mode: str = TIMING_MODE
    loopback_mode: str = "include-target-process-tree"


@dataclass(frozen=True)
class ProcessAudioPacket:
    samples: array
    source: ProcessSource
    qpc_100ns: int
    device_position_raw: int
    flags: int
    receipt_perf_s: float


@dataclass(frozen=True)
class ProcessSpan:
    packet: ProcessAudioPacket
    stream_frame_offset: int


class ProcessQpcContinuity:
    """Fail-latched delivered-PCM validation using adjacent AND cumulative QPC.

    The one-tick bound permits 100 ns integer rounding, not a musical clock offset
    or a missing frame. At 48 kHz one frame is 20.833 ticks. No jitter tuning option
    or source-approval override is exposed. This standard is not endpoint integrity.
    """

    approved_for_automatic_acquisition = False

    def __init__(self, source):
        if (
            not isinstance(source, ProcessSource)
            or source.timing_mode != TIMING_MODE
            or source.sample_rate_hz != 48000
            or source.channels != 2
            or source.sample_format != "IEEE-float32-to-mono"
            or source.loopback_mode != "include-target-process-tree"
            or not isinstance(source.capture_epoch, str)
            or not source.capture_epoch
            or type(source.target_pid) is not int
            or source.target_pid <= 0
            or type(source.creation_filetime_100ns) is not int
            or source.creation_filetime_100ns <= 0
        ):
            raise ProcessContinuityError("unsupported_source_or_format")
        self.source = source
        self.first_qpc = None
        self.last_qpc = None
        self.last_frames = 0
        self.last_receipt = None
        self.frames = 0
        self.packets = 0
        self.silent_packets = 0
        self.max_adjacent_residual_units = 0
        self.max_cumulative_residual_units = 0
        self.failure = None
        self.qpc_failure_diagnostic = None

    def reject(self, code):
        if self.failure is None:
            self.failure = code
        raise ProcessContinuityError(self.failure)

    def accept(self, packet):
        if self.failure:
            self.reject(self.failure)
        if not isinstance(packet, ProcessAudioPacket) or packet.source != self.source:
            self.reject("source_or_capture_epoch_changed")
        if (
            type(packet.qpc_100ns) is not int
            or not 0 < packet.qpc_100ns < SENTINEL
            or not isinstance(packet.receipt_perf_s, (int, float))
            or not math.isfinite(packet.receipt_perf_s)
        ):
            self.reject("invalid_timestamp")
        if type(packet.flags) is not int or packet.flags < 0 or packet.flags & ~7:
            self.reject("unknown_buffer_flags")
        if packet.flags & 4:
            self.reject("timestamp_error_flag")
        if packet.flags & 1:
            self.reject("discontinuity_flag")
        if type(packet.device_position_raw) is not int or packet.device_position_raw != 0:
            self.reject("unexpected_device_position_mode")
        frames = len(packet.samples)
        if not frames or not all(math.isfinite(value) for value in packet.samples):
            self.reject("empty_or_nonfinite_pcm")
        if packet.flags & 2 and any(value != 0 for value in packet.samples):
            self.reject("silent_flag_pcm_not_zero")
        sr = self.source.sample_rate_hz
        if self.last_qpc is not None:
            adjacent = (packet.qpc_100ns - self.last_qpc) * sr - self.last_frames * TICKS_PER_SECOND
            cumulative = (packet.qpc_100ns - self.first_qpc) * sr - self.frames * TICKS_PER_SECOND

            def record_qpc_failure(basis, residual):
                base = self.last_qpc if basis == "adjacent" else self.first_qpc
                offset = self.last_frames if basis == "adjacent" else self.frames
                res_100ns = residual / sr
                packets_equiv = res_100ns / 100_000.0
                is_exact_packet_drop = abs(packets_equiv - round(packets_equiv)) < 0.05 and round(packets_equiv) >= 1
                gap_kind = "exact_packet_drop" if is_exact_packet_drop else "fractional_render_discontinuity"
                self.qpc_failure_diagnostic = dict(
                    basis=basis,
                    expected_qpc_100ns=base + offset * TICKS_PER_SECOND / sr,
                    observed_qpc_100ns=packet.qpc_100ns,
                    signed_residual_100ns=res_100ns,
                    gap_kind=gap_kind,
                    packet_drop_equivalent=round(packets_equiv) if is_exact_packet_drop else None,
                    packet_frames=frames,
                    previous_packet_frames=self.last_frames,
                    flags=packet.flags,
                    previous_receipt_perf_s=self.last_receipt,
                    receipt_perf_s=packet.receipt_perf_s,
                    receipt_interval_s=(packet.receipt_perf_s - self.last_receipt)
                    if self.last_receipt is not None
                    else None,
                    tolerance_100ns=1,
                )

            if packet.qpc_100ns <= self.last_qpc:
                record_qpc_failure("adjacent", adjacent)
                self.reject("repeated_or_backward_qpc")
            self.max_adjacent_residual_units = max(self.max_adjacent_residual_units, abs(adjacent))
            self.max_cumulative_residual_units = max(self.max_cumulative_residual_units, abs(cumulative))
            if abs(adjacent) > sr:
                record_qpc_failure("adjacent", adjacent)
                self.reject("qpc_gap_or_overlap")
            if abs(cumulative) > sr:
                record_qpc_failure("cumulative", cumulative)
                self.reject("cumulative_qpc_drift")
        else:
            self.first_qpc = packet.qpc_100ns
        span = ProcessSpan(packet, self.frames)
        self.frames += frames
        self.packets += 1
        self.silent_packets += bool(packet.flags & 2)
        self.last_qpc = packet.qpc_100ns
        self.last_frames = frames
        self.last_receipt = packet.receipt_perf_s
        return span

    def evidence(self):
        return dict(
            timing_mode=TIMING_MODE,
            source=asdict(self.source),
            state="rejected" if self.failure else "qpc-consistent-delivery" if self.packets else "empty",
            failure=self.failure,
            qpc_failure_diagnostic=self.qpc_failure_diagnostic,
            accepted_packets=self.packets,
            accepted_frames=self.frames,
            silent_packets=self.silent_packets,
            first_qpc_100ns=self.first_qpc,
            last_qpc_100ns=self.last_qpc,
            max_adjacent_residual_100ns=self.max_adjacent_residual_units / self.source.sample_rate_hz,
            max_cumulative_residual_100ns=self.max_cumulative_residual_units / self.source.sample_rate_hz,
            tolerance_100ns=1,
            device_position_mode="raw zero/unavailable; never replaced",
            frame_offset_meaning="count of accepted delivered frames, not a device position",
            complete_song_certified=False,
            automatic_acquisition_approved=False,
            limitations=[
                "No evidence for audio lost/replaced upstream with plausible timestamps.",
                "No independent first-packet, final-tail or song-zero proof.",
                "No automatic detection of an output-mode change that preserves all source metadata.",
            ],
        )


class ProcessQpcCapture(ProcessLoopbackCapture):
    """Owns a raw-packet stream, capture epoch and native process-lifetime handle."""

    def __init__(self, root):
        super().__init__(root)
        self.source = None
        self._target_handle = None
        self._owner_thread = None
        self._read_failure = None
        self.max_native_buffer_hold_s = 0.0

    def _open_target(self):
        from ctypes import wintypes as W

        kernel = C.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        kernel.OpenProcess.restype = W.HANDLE
        self._kernel = kernel
        handle = kernel.OpenProcess(0x00100000 | 0x1000, False, self.root.pid)
        if not handle:
            raise ProcessContinuityError("target_unavailable")
        self._target_handle = handle
        kernel.GetProcessTimes.argtypes = [
            W.HANDLE,
            C.POINTER(W.FILETIME),
            C.POINTER(W.FILETIME),
            C.POINTER(W.FILETIME),
            C.POINTER(W.FILETIME),
        ]
        created, exited, kern, user = W.FILETIME(), W.FILETIME(), W.FILETIME(), W.FILETIME()
        if not kernel.GetProcessTimes(handle, C.byref(created), C.byref(exited), C.byref(kern), C.byref(user)):
            raise ProcessContinuityError("target_creation_time_unavailable")
        creation = (created.dwHighDateTime << 32) | created.dwLowDateTime
        match = re.fullmatch(r"/Date\((\d+)\)/", self.root.created)
        if not match or (creation - 116444736000000000) // 10000 != int(match.group(1)):
            raise ProcessContinuityError("target_lifetime_differs_from_snapshot")
        return creation

    def _check_target(self):
        from ctypes import wintypes as W

        if threading.get_ident() != self._owner_thread:
            raise ProcessContinuityError("capture_thread_changed")
        self._kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
        result = self._kernel.WaitForSingleObject(self._target_handle, 0)
        if result != 258:  # WAIT_TIMEOUT means this retained process is still alive.
            raise ProcessContinuityError("target_ended_or_liveness_unknown")

    def start(self):
        if self.is_active:
            self._check_target()
            return
        self._owner_thread = threading.get_ident()
        self._read_failure = None
        self.max_native_buffer_hold_s = 0.0
        try:
            creation = self._open_target()
            self._check_target()
            super().start()
            self.source = ProcessSource(str(uuid.uuid4()), self.root.pid, creation)
        except BaseException:
            self.stop()
            raise

    def read_timed_packet(self):
        """Different explicit packet type: not accepted by the endpoint mapper."""
        if self._read_failure:
            raise ProcessContinuityError(self._read_failure)
        try:
            return self._read_native_packet()
        except Exception as exc:
            self._read_failure = getattr(exc, "code", "native_read_failed")
            raise

    def _read_native_packet(self):
        if not self.is_active:
            return None
        self._check_target()
        from ctypes import wintypes as W

        size = W.UINT()
        if self._get_packet_size_fn(self._p_capture_client, C.byref(size)) < 0:
            raise ProcessContinuityError("get_packet_size_failed")
        if not size.value:
            return None
        data = C.POINTER(C.c_float)()
        frames, flags = W.UINT(), W.DWORD()
        device, qpc = C.c_uint64(SENTINEL), C.c_uint64(SENTINEL)
        acquired = time.perf_counter()
        if (
            self._get_buffer_fn(
                self._p_capture_client, C.byref(data), C.byref(frames), C.byref(flags), C.byref(device), C.byref(qpc)
            )
            < 0
        ):
            raise ProcessContinuityError("get_buffer_failed")
        received = time.perf_counter()
        if not frames.value:
            return None
        try:
            if device.value == SENTINEL or qpc.value == SENTINEL:
                raise ProcessContinuityError("native_timestamp_output_not_written")
            if not flags.value & 2 and not data:
                raise ProcessContinuityError("null_non_silent_pcm")
            # Copy native memory and return it immediately. Python decoding can
            # wait for the GIL or trigger GC; neither should hold a WASAPI buffer
            # whose processing period can be only 10 ms.
            raw = None if flags.value & 2 else C.string_at(data, frames.value * 8)
        finally:
            if self._release_buffer_fn(self._p_capture_client, frames.value) < 0:
                raise ProcessContinuityError("release_buffer_failed")
            self.max_native_buffer_hold_s = max(self.max_native_buffer_hold_s, time.perf_counter() - acquired)
        if raw is None:
            mono = array("f", [0.0]) * frames.value
        else:
            stereo = array("f")
            stereo.frombytes(raw)
            mono = array("f", ((stereo[2 * i] + stereo[2 * i + 1]) / 2 for i in range(frames.value)))
        return ProcessAudioPacket(mono, self.source, qpc.value, device.value, flags.value, received)

    def read_packet(self):
        raise ProcessContinuityError("explicit_process_packet_consumer_required")

    def stop(self):
        if self._com_initialized and threading.get_ident() != self._owner_thread:
            raise ProcessContinuityError("capture_thread_changed")
        super().stop()
        if self._target_handle:
            from ctypes import wintypes as W

            self._kernel.CloseHandle.argtypes = [W.HANDLE]
            self._kernel.CloseHandle(self._target_handle)
            self._target_handle = None
        self.source = None
