"""Opt-in timing observations. Never schedules, calibrates, or retains audio.

The bounded buffer is serialized only after the performance stops. ContextVars
carry cue/command identities through gather, wait_for, and worker threads.
"""

from __future__ import annotations

from contextlib import contextmanager, asynccontextmanager
from contextvars import ContextVar
from functools import wraps
from itertools import count
from inspect import signature
import json
import time


_recorder = ContextVar("roomsync_timing_recorder", default=None)
_context = ContextVar("roomsync_timing_context", default={})


class TimingRecorder:
    def __init__(self, now=None, limit=200_000):
        self.now = now or time.perf_counter
        self.limit = limit
        self.events = []
        self.dropped = 0
        self.ids = count(1)
        self.song_clock = None

    @contextmanager
    def activate(self):
        token = _recorder.set(self)
        try:
            yield self
        finally:
            _recorder.reset(token)

    def record(self, event, **fields):
        if len(self.events) >= self.limit:
            self.dropped += 1
            return
        now = self.now()
        row = dict(_context.get())
        row.update(fields)
        row.update(event=event, mono_s=now)
        if self.song_clock is not None:
            row["estimated_song_s"] = self.song_clock()
        self.events.append(row)

    def write(self, stream):
        for row in self.events:
            stream.write(json.dumps(row, separators=(",", ":")) + "\n")
        stream.write(
            json.dumps(dict(event="diagnostic_end", dropped_events=self.dropped, retained_events=len(self.events)))
            + "\n"
        )
        stream.flush()


def current_recorder():
    return _recorder.get()


def enabled():
    return _recorder.get() is not None


def emit(event, **fields):
    recorder = _recorder.get()
    if recorder is not None:
        recorder.record(event, **fields)


@contextmanager
def scope(**fields):
    if not enabled():
        yield
        return
    token = _context.set(dict(_context.get(), **fields))
    try:
        yield
    finally:
        _context.reset(token)


@contextmanager
def background_scope(**fields):
    """Keep a reconnect-created heartbeat from inheriting its creator's cue ID."""
    token = _context.set(fields)
    try:
        yield
    finally:
        _context.reset(token)


def lifecycle(operation):
    def decorate(fn):
        @wraps(fn)
        async def run(self, *args, **kwargs):
            recorder = _recorder.get()
            if recorder is None:
                return await fn(self, *args, **kwargs)
            start = recorder.now()
            emit("transport_state_start", transport_device=type(self).__name__, action=operation)
            try:
                result = await fn(self, *args, **kwargs)
            except BaseException as exc:
                emit(
                    "transport_state_error",
                    transport_device=type(self).__name__,
                    action=operation,
                    elapsed_ms=(recorder.now() - start) * 1000,
                    error_type=type(exc).__name__,
                )
                raise
            emit(
                "transport_state_complete",
                transport_device=type(self).__name__,
                action=operation,
                elapsed_ms=(recorder.now() - start) * 1000,
            )
            return result

        return run

    return decorate


def cue_fields(cue, cue_id=None):
    return dict(
        cue_id=cue_id or f"{cue.time_s}:{cue.label}",
        cue_label=cue.label,
        cue_type=cue.cue_type,
        intended_song_s=cue.time_s,
        target_hit_song_s=cue.target_hit_time_s,
    )


@contextmanager
def cue_scope(cue, evaluated_song_s, cue_id=None, evaluated_mono_s=None):
    recorder = _recorder.get()
    if recorder is None:
        yield
        return
    # Observational projection from this scheduler snapshot, NOT a new deadline.
    scheduled = (recorder.now() if evaluated_mono_s is None else evaluated_mono_s) + cue.time_s - evaluated_song_s
    with scope(
        **cue_fields(cue, cue_id),
        evaluated_song_s=evaluated_song_s,
        scheduled_mono_s=scheduled,
        phase="impact" if cue.is_accent and not cue.is_effect else "cue",
    ):
        emit("cue_due", scheduler_error_ms=(recorder.now() - scheduled) * 1000)
        yield


@contextmanager
def effect_scope(effect, song_s, evaluated_mono_s):
    recorder = _recorder.get()
    if recorder is None:
        yield
        return
    start = effect.start_track_time_s
    blackout = getattr(effect, "blackout_dur", None)
    phase, intended = "animation", song_s
    if song_s >= effect.duration + start:
        phase = "restore"
    elif blackout is not None:
        hit = start + blackout
        if song_s < hit - 1e-4:
            phase, intended = "blackout", start
        elif song_s < hit + effect.hold_dur:
            phase, intended = "impact", hit
        else:
            phase = "decay"
    fields = dict(getattr(effect, "_timing_fields", {}))
    fields.update(
        phase=phase,
        intended_song_s=intended,
        evaluated_song_s=song_s,
        scheduled_mono_s=evaluated_mono_s + intended - song_s,
    )
    with scope(**fields):
        yield


def command(operation):
    """Observe coroutine creation, execution, and adapter return separately."""

    def decorate(fn):
        parameters = signature(fn)

        @wraps(fn)
        def call(self, *args, **kwargs):
            recorder = _recorder.get()
            if recorder is None:
                return fn(self, *args, **kwargs)
            created = recorder.now()
            created_context = dict(_context.get())
            command_id = next(recorder.ids)
            values = parameters.bind(self, *args, **kwargs).arguments
            dev = values["dev"] if operation != "mask" else self.get_device(values["device_key"])
            device = getattr(dev, "short_name", values.get("device_key", "unknown"))
            target = (
                dict(brightness=values["level"])
                if operation == "brightness"
                else dict(color=(values["r"], values["g"], values["b"]))
            )
            if operation == "mask":
                target["mask"] = values["mask"]
            emit(
                "command_scheduled",
                command_id=command_id,
                device=device,
                operation=operation,
                submitted_mono_s=created,
                **target,
            )

            async def run():
                fields = dict(created_context, command_id=command_id, device=device, operation=operation, **target)
                with scope(**fields):
                    emit("command_dispatch", submitted_mono_s=created, queue_wait_ms=(recorder.now() - created) * 1000)
                    try:
                        result = await fn(self, *args, **kwargs)
                    except BaseException as exc:
                        emit("command_error", error_type=type(exc).__name__)
                        raise
                    emit(
                        "command_complete",
                        success=getattr(result, "success", None),
                        error=getattr(result, "error", None),
                        elapsed_ms=(recorder.now() - created) * 1000,
                    )
                    return result

            return run()

        return call

    return decorate


@asynccontextmanager
async def observed_lock(lock):
    recorder = _recorder.get()
    if recorder is None:
        async with lock:
            yield
        return
    start = recorder.now()
    emit("lock_wait")
    async with lock:
        emit("lock_acquired", queue_wait_ms=(recorder.now() - start) * 1000)
        yield


async def ble_write(owner, client, characteristic, packet, *, response):
    recorder = _recorder.get()
    if recorder is None:
        return await client.write_gatt_char(characteristic, packet, response=response)
    write_id = next(recorder.ids)
    start = recorder.now()
    # No packet payloads, audio, tokens, or MAC addresses.
    with scope(write_id=write_id, transport_device=type(owner).__name__, response=response):
        emit("ble_dispatch")
        try:
            result = await client.write_gatt_char(characteristic, packet, response=response)
        except BaseException as exc:
            emit("ble_error", error_type=type(exc).__name__, elapsed_ms=(recorder.now() - start) * 1000)
            raise
        emit(
            "ble_complete",
            elapsed_ms=(recorder.now() - start) * 1000,
            completion_semantics="GATT response" if response else "host API return; no peripheral ACK",
        )
        return result


def wasapi_worker(recorder, stop, capture_factory=None):
    """Own COM/capture on one worker thread; discard each RAM packet immediately."""
    from roomsync.audio.capture import WasapiLoopbackCapture

    capture = (capture_factory or WasapiLoopbackCapture)()
    previous_end = previous_qpc_end = None
    with recorder.activate():
        try:
            capture.start()
            emit("wasapi_start", sample_rate_hz=capture.sample_rate)
            while not stop.is_set():
                packet = capture.read_timed_packet()
                if packet is None:
                    stop.wait(0.005)
                    continue
                size = len(packet.samples)
                now = recorder.now()
                emit(
                    "wasapi_packet",
                    first_sample_qpc_s=packet.qpc_s,
                    sample_rate_hz=capture.sample_rate,
                    device_position=packet.device_position,
                    sample_count=size,
                    flags=packet.flags,
                    first_sample_age_ms=(now - packet.qpc_s) * 1000,
                    packet_end_age_ms=(now - packet.qpc_s - size / capture.sample_rate) * 1000,
                    device_gap_samples=None if previous_end is None else packet.device_position - previous_end,
                    qpc_gap_s=None if previous_qpc_end is None else packet.qpc_s - previous_qpc_end,
                )
                previous_end = packet.device_position + size
                previous_qpc_end = packet.qpc_s + size / capture.sample_rate
                del packet
        except Exception as exc:
            emit("wasapi_error", error_type=type(exc).__name__)
        finally:
            try:
                capture.stop()
            except Exception as exc:
                emit("wasapi_error", error_type=type(exc).__name__, action="stop")
            emit("wasapi_stop")
